"""The manifest/projection contract — producer-side ownership of the public shape.

``system/contracts/manifest-contract.yaml`` declares the version and the exact
key sets of the manifest Core publishes. :func:`enforce` is called by
``build_manifest`` on every build, so a change to the published shape cannot
reach a consumer without a deliberate bump.

This is deliberately separate from ``tools/schema_contract.py``. That one
governs *stored records*; this one governs *what Core publishes*. Conflating
them is what allowed Core to add a top-level ``topics`` collection while still
announcing ``contract_version: 2`` — the interface changed, the canonical
records did not, and only the consumer's CI noticed.

Why the producer enforces rather than the consumer:

    A consumer that fails closed on an unknown version is correct but late.
    It discovers the breakage after the producer has already committed and
    pushed. Enforcing here means the same mistake fails in the producer's own
    test run, which is the only place it can still be cheap to fix.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from learning_os.store import observations
from learning_os.store.contracts.bundle import BundleError, build_bundle, digest_of
from learning_os.store.contracts.by_parts import satisfies
from learning_os.store.contracts.json_schema import (
    ContractValidationError,
    core_format_checker,
    schema_registry,
)
from learning_os.store.derived.remembered import remembered
from learning_os.store.loading.yamlio import safe_load

CONTRACT_RELATIVE = "system/contracts/manifest-contract.yaml"


class ManifestContractError(Exception):
    """The built manifest does not match the declared projection contract."""


def contract_path(root: Path) -> Path:
    return root / "system" / "contracts" / "manifest-contract.yaml"


def load_contract(root: Path) -> dict:
    path = contract_path(root)
    if not path.is_file():
        raise ManifestContractError(
            f"no {CONTRACT_RELATIVE} — the published manifest shape has no declared "
            "version, so an interface change cannot be told apart from the shape it "
            "replaced; declare it with `.venv/bin/python tools/manifest_contract.py --bump "
            "--note 'baseline'`")
    try:
        data = safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:  # pragma: no cover - malformed checked-in file
        raise ManifestContractError(f"invalid {CONTRACT_RELATIVE}: {exc}") from exc
    version = data.get("contract_version") if isinstance(data, dict) else None
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise ManifestContractError(
            f"{CONTRACT_RELATIVE} must declare an integer contract_version")
    return data


def declared_version(root: Path) -> int:
    """The version ``build_manifest`` stamps into ``_generated``.

    Read rather than hardcoded: one source of truth means the emitted version
    and the declared shape can never disagree, which is exactly the failure
    this module exists to prevent.
    """
    return int(load_contract(root)["contract_version"])


def _schema_path(root: Path, contract: dict) -> Path:
    relative = contract.get("schema_path")
    if not isinstance(relative, str) or not relative:
        raise ManifestContractError(
            f"{CONTRACT_RELATIVE} must declare schema_path for the complete "
            "producer-owned manifest schema"
        )
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ManifestContractError(
            f"{CONTRACT_RELATIVE} schema_path must be repository-relative"
        )
    path = (root / candidate).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as exc:
        raise ManifestContractError(
            f"{CONTRACT_RELATIVE} schema_path escapes the repository"
        ) from exc
    return path


def _schema_sha256(path: Path) -> str:
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ManifestContractError(f"cannot read manifest schema {path}: {exc}") from exc
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


def _closure_sha256(path: Path, root: Path) -> str:
    """Compute the digest over the schema and its transitive ``system/schema/`` closure."""
    try:
        return digest_of(build_bundle(path, root / "system" / "schema"))
    except (BundleError, OSError, ValueError) as exc:
        raise ManifestContractError(
            f"cannot compute manifest schema closure for {path}: {exc}"
        ) from exc


def declared_schema_sha256(root: Path) -> str:
    """The exact schema hash stamped into every v6 manifest."""

    contract = load_contract(root)
    value = contract.get("schema_sha256")
    if not isinstance(value, str):
        raise ManifestContractError(
            f"{CONTRACT_RELATIVE} must declare schema_sha256"
        )
    return value


def declared_closure_sha256(root: Path) -> str:
    """The declared closure digest over the manifest schema and its ``$ref`` targets."""

    contract = load_contract(root)
    value = contract.get("closure_sha256")
    if not isinstance(value, str):
        raise ManifestContractError(
            f"{CONTRACT_RELATIVE} must declare closure_sha256"
        )
    return value


def _pointer(parts) -> str:
    """Render one standards-compliant RFC 6901 JSON Pointer."""

    escaped = [str(part).replace("~", "~0").replace("/", "~1") for part in parts]
    return "" if not escaped else "/" + "/".join(escaped)


def _schema_problems(manifest: dict, root: Path, contract: dict) -> list[str]:
    try:
        path = _schema_path(root, contract)
    except ManifestContractError as exc:
        return [f"  schema: {exc}"]
    if not path.is_file():
        return [f"  schema: declared schema does not exist: {path.relative_to(root)}"]
    declared_hash = contract.get("schema_sha256")
    actual_hash = _schema_sha256(path)
    problems: list[str] = []
    if declared_hash != actual_hash:
        problems.append(
            f"  schema hash: declared {declared_hash!r}, exact file is {actual_hash}"
        )
        return problems
    declared_closure = contract.get("closure_sha256")
    try:
        actual_closure = _closure_sha256(path, root)
    except ManifestContractError as exc:
        problems.append(f"  schema closure: {exc}")
        return problems
    if declared_closure != actual_closure:
        problems.append(
            f"  schema closure: declared {declared_closure!r}, "
            f"exact closure is {actual_closure}"
        )
        return problems
    stamped_hash = (manifest.get("_generated") or {}).get("schema_sha256")
    if stamped_hash != declared_hash:
        problems.append(
            f"  _generated.schema_sha256 is {stamped_hash!r} but "
            f"{CONTRACT_RELATIVE} declares {declared_hash!r}"
        )
    stamped_closure = (manifest.get("_generated") or {}).get("closure_sha256")
    if stamped_closure != declared_closure:
        problems.append(
            f"  _generated.closure_sha256 is {stamped_closure!r} but "
            f"{CONTRACT_RELATIVE} declares {declared_closure!r}"
        )
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
        validator = Draft202012Validator(
            schema,
            registry=schema_registry(root / "system" / "schema"),
            format_checker=core_format_checker(),
        )
        # Every publication stamps a new view, but nearly all of its records
        # are the ones the last view already had.
        if satisfies(validator, manifest, schema_key=actual_closure,
                     memory=remembered("satisfied-view", root), always_new=True):
            return problems
        errors = sorted(
            validator.iter_errors(manifest),
            key=lambda error: [str(part) for part in error.absolute_path],
        )
    except (OSError, json.JSONDecodeError, ContractValidationError, ValueError) as exc:
        problems.append(f"  schema: cannot validate manifest: {exc}")
        return problems
    for error in errors[:12]:
        pointer = _pointer(error.absolute_path)
        location = pointer or "<root> (RFC6901 '')"
        problems.append(f"  schema at {location}: {error.message}")
    if len(errors) > 12:
        problems.append(f"  schema: {len(errors) - 12} further violation(s) omitted")
    return problems


def shape_of(manifest: dict) -> dict:
    """The three key sets that make up the public projection shape."""
    generated = manifest.get("_generated")
    indexes = manifest.get("indexes")
    return {
        "top_level_keys": sorted(manifest),
        "generated_keys": sorted(generated if isinstance(generated, dict) else {}),
        "index_keys": sorted(indexes if isinstance(indexes, dict) else {}),
    }


def _diff(label: str, actual: list[str], expected: list[str]) -> str | None:
    if actual == sorted(expected):
        return None
    added = [k for k in actual if k not in expected]
    missing = [k for k in expected if k not in actual]
    return (f"  {label}: added {added or 'none'}, missing {missing or 'none'}")


def check(manifest: dict, root: Path) -> tuple[bool, str]:
    """Return ``(ok, message)`` for a built manifest against the declared contract."""
    contract = load_contract(root)
    version = int(contract["contract_version"])
    shape = shape_of(manifest)
    problems: list[str] = []

    stamped = (manifest.get("_generated") or {}).get("contract_version")
    if stamped != version:
        problems.append(
            f"  _generated.contract_version is {stamped!r} but "
            f"{CONTRACT_RELATIVE} declares {version}")

    for key in ("top_level_keys", "generated_keys", "index_keys"):
        line = _diff(key, shape[key], list(contract.get(key) or []))
        if line:
            problems.append(line)

    returned = [k for k in (contract.get("forbidden_top_level_keys") or [])
                if k in manifest]
    if returned:
        problems.append(f"  retired keys published again: {returned}")

    problems.extend(_schema_problems(manifest, root, contract))

    if not problems:
        return True, (f"manifest contract v{version} matches "
                      f"{len(shape['top_level_keys'])} top-level keys")

    return False, (
        f"the published manifest no longer matches {CONTRACT_RELATIVE} "
        f"(declared v{version}).\n"
        + "\n".join(problems)
        + "\nA change to the published shape is an interface change, even when it "
          "only adds a key: consumers declare an exact version and fail closed.\n"
        "  1. .venv/bin/python tools/manifest_contract.py --bump --note \"<what changed>\"\n"
        "  2. mirror the new version into the UI in the same change — "
        "contracts/manifest-v<N>.lock.json, MANIFEST_CONTRACT_VERSION, "
        "ManifestV<N>, fixture-vault/generated/manifest.json")


def enforce(manifest: dict, root: Path) -> None:
    """Raise unless the manifest matches the declared contract."""
    ok, message = check(manifest, root)
    if not ok:
        raise ManifestContractError(message)


def bump(manifest: dict, root: Path, note: str) -> dict:
    """Declare the shape of ``manifest`` as the next projection version."""
    path = contract_path(root)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    header = "".join(line for line in text.splitlines(keepends=True)
                     if line.startswith("#"))
    current = load_contract(root) if path.is_file() else {"contract_version": 1}
    version = int(current.get("contract_version", 1)) + 1
    schema_relative = f"system/contracts/manifest-v{version}.schema.json"
    if not (root / schema_relative).is_file():
        raise ManifestContractError(
            f"cannot bump to v{version}: {schema_relative} does not exist. "
            "Write the new version's JSON Schema first — the contract declares "
            "a schema path and its hash, and a bump that inherits the previous "
            "version's schema validates the new shape against the old one."
        )
    shape = shape_of(manifest)
    updated = {
        "contract_version": version,
        **shape,
        # The new version's schema, hashed now. Until 2026-08-28 both lines
        # read `current.get(...) or <new>`, and `current` always has them — so
        # the `or` never fired and every bump silently kept the PREVIOUS
        # version's schema path and hash. A v8 contract would have declared
        # manifest-v7.schema.json, the producer would have validated v8 output
        # against the v7 shape, and the mismatch would have surfaced as a
        # confusing UI lock failure rather than here.
        "schema_path": schema_relative,
        "schema_sha256": _schema_sha256(root / schema_relative),
        "closure_sha256": _closure_sha256(root / schema_relative, root),
        "forbidden_top_level_keys": list(current.get("forbidden_top_level_keys") or []),
        "history": list(current.get("history") or []) + [{
            "version": version,
            "adopted": observations.today().isoformat(),
            "note": note,
            "mirrored_in_ui": f"contracts/manifest-v{version}.lock.json",
        }],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + yaml.safe_dump(updated, sort_keys=False, allow_unicode=True),
                    encoding="utf-8")
    return updated
