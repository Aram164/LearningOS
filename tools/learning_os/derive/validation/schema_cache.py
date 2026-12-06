"""Memoized JSON-Schema checks for loaded repository records (F3).

``check_schemas`` validates every loaded record against ``system/schema/`` on
every validation run (~1.0 s). Because every schema check is a pure function of
the canonical JSON representation of the instance (plus partition origins for
merged concept/source registries), the target schema, the schema registry
closure, the Core code identity, and the validator runtime digests, each
verdict can be memoized as one derived node under ``generated/derived-state/``.

A cold node (absent state, corrupt blob, or any changed schema/code/runtime/
instance input) falls back to the fresh ``Validator._schema_check_fresh`` pass.
Instances that cannot be serialized as strict JSON (for example YAML dates or
non-string keys) stay uncached and also run fresh.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from learning_os.domain.failures import TransactionFailure
from learning_os.domain.validation import Issue
from learning_os.store.derived.engine import (
    BuildContext,
    BuildFn,
    Evaluation,
    evaluate,
    evaluate_many,
)
from learning_os.store.derived.identity import (
    digest_code_identity,
    runtime_digest,
    validator_runtime_digest,
)
from learning_os.store.derived.model import DERIVED_SUBSTRATE_FILES, DerivedError, NodeSpec
from learning_os.store.derived.store import invalidate

if TYPE_CHECKING:
    from learning_os.domain.snapshot import Repo


class SchemaValidator(Protocol):
    """Input surface needed by the schema cache without importing ``core``."""

    repo: Repo
    schemas: dict[str, dict[str, object]]
    issues: list[Issue]

    def _schema_check_fresh(self, name: str, instance: object, where: str) -> None: ...

    def _schema_registry_contents(self) -> dict[str, object]: ...

    def _origin_for(self, family: str, rec_id: str) -> str: ...


SCHEMA_NODE_VERSION = 1
SCHEMA_PRODUCER_FILES: tuple[str, ...] = (
    "tools/learning_os/derive/validation/schema_cache.py",
    *DERIVED_SUBSTRATE_FILES,
)

_SCHEMA_GLOBAL_INPUT_IDS = {
    "code_identity": "cache.schema.code_identity",
    "runtime_digest": "cache.schema.runtime_digest",
    "validator_runtime_digest": "cache.schema.validator_runtime_digest",
}

_MERGED_REGISTRY_FAMILIES: dict[str, str] = {"concepts": "concept", "sources": "source"}


def _json_safe(value: object) -> bool:
    """Whether ``value`` round-trips faithfully through strict JSON."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return True
    if isinstance(value, list):
        return all(_json_safe(item) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and _json_safe(item)
            for key, item in value.items()
        )
    return False


def _producers_present(root: Path) -> bool:
    return all((root / rel).is_file() for rel in SCHEMA_PRODUCER_FILES)


def _schema_node_id(name: str, where: str, occurrence: int) -> str:
    return f"cache.schema:{name}:{where}#{occurrence}"


def _schema_input_id(node_id: str) -> str:
    return f"cache.schema.instance:{node_id}"


def _schema_pin_input_id(name: str) -> str:
    return f"cache.schema.pin:{name}"


def _schema_spec(node_id: str, schema_name: str) -> NodeSpec:
    return NodeSpec(
        id=node_id,
        version=SCHEMA_NODE_VERSION,
        producer_files=SCHEMA_PRODUCER_FILES,
        direct_inputs=(
            *_SCHEMA_GLOBAL_INPUT_IDS.values(),
            _schema_pin_input_id(schema_name),
            _schema_input_id(node_id),
        ),
    )


def _freeze(issues: list[Issue]) -> list[dict[str, str]]:
    return [
        {
            "severity": issue.severity,
            "code": issue.code,
            "message": issue.message,
            "path": issue.path,
        }
        for issue in issues
    ]


def _restore(raw_issues: object) -> list[Issue]:
    assert isinstance(raw_issues, list)
    restored: list[Issue] = []
    for entry in raw_issues:
        assert isinstance(entry, dict)
        restored.append(
            Issue(
                severity=str(entry["severity"]),
                code=str(entry["code"]),
                message=str(entry["message"]),
                path=str(entry["path"]),
            )
        )
    return restored


def _valid_verdict(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    if not isinstance(value.get("sha256"), str):
        return False
    issues = value.get("issues")
    if not isinstance(issues, list):
        return False
    for issue in issues:
        if (
            not isinstance(issue, dict)
            or issue.get("severity") not in ("E", "W")
            or not isinstance(issue.get("code"), str)
            or not isinstance(issue.get("message"), str)
            or not isinstance(issue.get("path"), str)
        ):
            return False
    return True


def _origin_map(validator: SchemaValidator, name: str, instance: object) -> dict[str, str] | None:
    family = _MERGED_REGISTRY_FAMILIES.get(name)
    if family is None or not isinstance(instance, dict):
        return None
    origins: dict[str, str] = {}
    for rows in instance.values():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict):
                rec_id = row.get("id")
                if isinstance(rec_id, str) and rec_id:
                    origins[rec_id] = validator._origin_for(family, rec_id)
    return origins


def _instance_digest(
    validator: SchemaValidator,
    name: str,
    instance: object,
    where: str,
) -> str | None:
    if not _json_safe(instance):
        return None
    try:
        raw = json.dumps(
            instance,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None
    digest = hashlib.sha256()
    digest.update(name.encode("utf-8"))
    digest.update(b"\0")
    digest.update(where.encode("utf-8"))
    digest.update(b"\0")
    digest.update(raw)
    origins = _origin_map(validator, name, instance)
    if origins is not None:
        digest.update(b"\0")
        digest.update(
            json.dumps(origins, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            .encode("utf-8")
        )
    return digest.hexdigest()


def _schema_closure_pins(
    validator: SchemaValidator,
    schema_names: set[str],
) -> dict[str, str]:
    registry_raw = json.dumps(
        validator._schema_registry_contents(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    registry_digest = hashlib.sha256(registry_raw).hexdigest()
    pins: dict[str, str] = {}
    for name in sorted(schema_names):
        schema = validator.schemas.get(name)
        if schema is None:
            continue
        payload = json.dumps(
            {"registry": registry_digest, "schema": schema},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        pins[name] = "sha256:" + hashlib.sha256(payload).hexdigest()
    return pins


def _make_pure_build(
    validator: SchemaValidator,
    name: str,
    instance: object,
    where: str,
    instance_digest: str,
) -> BuildFn:
    def build(_ctx: BuildContext) -> dict[str, object]:
        mark = len(validator.issues)
        try:
            validator._schema_check_fresh(name, instance, where)
            fresh = list(validator.issues[mark:])
        finally:
            del validator.issues[mark:]
        return {
            "sha256": instance_digest,
            "issues": _freeze(fresh),
        }

    return build


def evaluate_schema_checks(
    validator: SchemaValidator,
    checks: list[tuple[str, object, str]],
) -> None:
    """Run queued schema checks using per-instance derived nodes when cacheable."""
    if not checks:
        return
    root = validator.repo.root
    if not _producers_present(root):
        for name, instance, where in checks:
            validator._schema_check_fresh(name, instance, where)
        return

    counts: dict[tuple[str, str], int] = {}
    items: list[tuple[str, object, str, str | None, str | None]] = []
    cacheable: list[tuple[str, object, str, str, str]] = []
    cacheable_names: set[str] = set()
    for name, instance, where in checks:
        occ = counts.get((name, where), 0)
        counts[(name, where)] = occ + 1
        if validator.schemas.get(name) is None:
            items.append((name, instance, where, None, None))
            continue
        digest = _instance_digest(validator, name, instance, where)
        if digest is None:
            items.append((name, instance, where, None, None))
            continue
        node_id = _schema_node_id(name, where, occ)
        cacheable_names.add(name)
        items.append((name, instance, where, node_id, digest))
        cacheable.append((name, instance, where, node_id, digest))

    verdicts: dict[str, Mapping[str, object]] = {}
    if cacheable:
        schema_pins = _schema_closure_pins(validator, cacheable_names)
        global_inputs = {
            _SCHEMA_GLOBAL_INPUT_IDS["code_identity"]: digest_code_identity(root),
            _SCHEMA_GLOBAL_INPUT_IDS["runtime_digest"]: runtime_digest(),
            _SCHEMA_GLOBAL_INPUT_IDS["validator_runtime_digest"]: validator_runtime_digest(),
        }
        registry: dict[str, tuple[NodeSpec, BuildFn]] = {}
        inputs: dict[str, str] = dict(global_inputs)
        for name in cacheable_names:
            inputs[_schema_pin_input_id(name)] = schema_pins[name]
        node_ids: list[str] = []
        for name, instance, where, node_id, digest in cacheable:
            registry[node_id] = (
                _schema_spec(node_id, name),
                _make_pure_build(validator, name, instance, where, digest),
            )
            inputs[_schema_input_id(node_id)] = digest
            node_ids.append(node_id)

        evaluations: dict[str, Evaluation] | None
        try:
            evaluations = evaluate_many(root, node_ids, registry=registry, inputs=inputs)
        except (OSError, TransactionFailure, ValueError):
            evaluations = None
        except DerivedError:
            evaluations = {}
            for name, instance, where, node_id, digest in cacheable:
                single_inputs = {
                    **global_inputs,
                    _schema_pin_input_id(name): schema_pins[name],
                    _schema_input_id(node_id): digest,
                }
                try:
                    evaluations[node_id] = evaluate(
                        root,
                        node_id,
                        registry={
                            node_id: (
                                _schema_spec(node_id, name),
                                _make_pure_build(validator, name, instance, where, digest),
                            )
                        },
                        inputs=single_inputs,
                    )
                except (OSError, DerivedError, TransactionFailure, ValueError):
                    continue

        if evaluations is not None:
            live = {node_id: digest for _, _, _, node_id, digest in cacheable}
            for node_id in node_ids:
                evaluation = evaluations.get(node_id)
                if evaluation is None:
                    continue
                value = evaluation.value
                if not isinstance(value, dict) or not _valid_verdict(value) \
                        or value.get("sha256") != live[node_id]:
                    try:
                        invalidate(root, node_id)
                    except (OSError, TransactionFailure):
                        pass
                    continue
                verdicts[node_id] = value

    for entry_name, entry_instance, entry_where, entry_node_id, _digest in items:
        verdict = verdicts.get(entry_node_id) if entry_node_id is not None else None
        if verdict is not None:
            validator.issues.extend(_restore(verdict["issues"]))
        else:
            validator._schema_check_fresh(entry_name, entry_instance, entry_where)
