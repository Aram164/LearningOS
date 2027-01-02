"""Loader and consistency checks for ``system/contracts/capabilities.yaml``."""

from __future__ import annotations

import copy
import os
import re
from collections import OrderedDict
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import yaml

from learning_os.store.contracts.gateway import GATEWAY_CHANNELS
from learning_os.store.contracts.write_scopes import (
    WriteScopeError,
    normalize_relative_path,
    normalize_scope_pattern,
    scope_matches,
)
from learning_os.store.derived.cache_registry import (
    register_cache_clear as _register_cache_clear,
)
from learning_os.store.loading.yamlio import safe_load


class CapabilityCatalogError(Exception):
    pass


#: Operations retired once a single successor owns their job (STEP-6.md 6.1).
#: Maps the closed capability/operation name to its replacement guidance so
#: every gateway, sealer, and CLI refusal names the new door.
CLOSED_OPERATIONS: dict[str, str] = {
    "note.analysis.save": "note.analysis.save_batch (with one note) or study.save (for explanations)",
    "material.context": "practice-context (for a topic), or inspect, material-search, and material-span",
    "stage.note.write": "unit.note.append (with stage_id as a list) or study.save (for explanations)",
}

#: Retired CLI subcommands corresponding to ``CLOSED_OPERATIONS``.
CLOSED_CLI_COMMANDS: dict[str, str] = {
    "note-analysis-save": "note-analysis-save-batch (or study-save for explanations)",
    "material-context": "practice-context (for a topic), or inspect, material-search, and material-span",
    "stage-note": "unit-note (with --stage-id) or study-save (for explanations)",
}


def unknown_capability_message(name: str) -> str:
    """Refusal message for an unknown or closed capability name."""
    replacement = CLOSED_OPERATIONS.get(name)
    if replacement is not None:
        return f"capability {name} is closed; use {replacement} instead"
    return f"unknown or non-public capability: {name}"


#: Keys a ``payload_records`` entry may carry (#93). The loader checks
#: structure only; ``contracts.payload_records`` resolves each entry to
#: its generated fragment and owns the deep validation.
PAYLOAD_RECORD_KEYS = frozenset({
    "description",
    "nullable",
    "accepted",
    "required",
    "types",
    "fields",
    "min_properties",
    "record_schema",
    "freeform",
})


@dataclass(frozen=True)
class CapabilityDefinition:
    name: str
    handler: str
    cli_command: str | None
    writes: tuple[str, ...]
    invariants: tuple[str, ...]
    internal: bool = False
    #: ``direct-user-gesture`` when the learner's own action is sufficient
    #: authority for this write; ``None`` when it is not. This is the declared
    #: mirror of ``commands.capability.GESTURE_ALLOWLIST``, which stays the
    #: enforcing copy — the contract describes the policy, it does not grant it.
    admission: str | None = None
    #: Channels that admission accepts, when it is narrower than "any". The
    #: four reviewed-UI workflows declare ``("ui",)``: the same approval kind,
    #: available only to the application that shows the exact change first.
    admission_channels: tuple[str, ...] = ()


@dataclass(frozen=True)
class QueryDefinition:
    name: str
    handler: str
    result: str
    schema: str | None
    invariants: tuple[str, ...]


@dataclass(frozen=True)
class DomainCapabilityDefinition:
    name: str
    writes: tuple[str, ...]
    invariants: tuple[str, ...]
    allowed_fields: tuple[str, ...]


def _string_list(value, *, label: str, required: bool = False) -> tuple[str, ...]:
    if value is None:
        value = []
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise CapabilityCatalogError(f"{label} must be a list of non-empty strings")
    if required and not value:
        raise CapabilityCatalogError(f"{label} must not be empty")
    return tuple(item.strip() for item in value)


def _validate_private_write_scopes(
    writes: tuple[str, ...], *, label: str, allowed_roots: tuple[str, ...] = ("research", "study", "diary"),
) -> None:
    """Validate private-memory write scopes under ``../reading-memory/``."""
    allowed_prefixes = tuple(f"../reading-memory/{root}" for root in allowed_roots)
    for value in writes:
        if not value or "\\" in value or "\x00" in value or any(ch.isspace() for ch in value):
            raise CapabilityCatalogError(f"{label} has an invalid private write scope: {value!r}")
        prefix = next(
            (candidate for candidate in allowed_prefixes
             if value == candidate or value.startswith(f"{candidate}/")),
            None,
        )
        if prefix is None:
            raise CapabilityCatalogError(
                f"{label} private write scope must remain inside "
                f"{' or '.join(p + '/**' for p in allowed_prefixes)}: {value!r}"
            )
        suffix = value[len("../reading-memory/"):]
        try:
            normalize_scope_pattern(suffix)
        except WriteScopeError as exc:
            raise CapabilityCatalogError(
                f"{label} has an invalid private write scope: {exc}"
            ) from exc


def _validate_write_scopes(writes: tuple[str, ...], *, label: str) -> None:
    """Every declared scope uses the repository-relative grammar or a private study/diary scope."""
    for value in writes:
        if value.startswith("../reading-memory/"):
            _validate_private_write_scopes((value,), label=label, allowed_roots=("study", "diary"))
            continue
        try:
            normalize_scope_pattern(value)
        except WriteScopeError as exc:
            raise CapabilityCatalogError(f"{label} has an invalid write scope: {exc}") from exc


_CATALOG_CACHE: OrderedDict[str, tuple[dict, tuple[tuple[str, str], ...]]] = OrderedDict()
_CATALOG_CACHE_MAXSIZE = 8


def clear_capability_catalog_cache() -> None:
    """Clear cached parsed capability catalogue entries."""
    _CATALOG_CACHE.clear()


_register_cache_clear("capability_catalog", clear_capability_catalog_cache)


def load_capability_catalog(root: Path) -> dict:
    path = root / "system" / "contracts" / "capabilities.yaml"
    if not path.is_file():
        raise CapabilityCatalogError(f"capability catalogue not found: {path}")
    raw = path.read_text(encoding="utf-8")
    no_cache = os.environ.get("LOS_NO_CACHE") == "1"
    cached_entry = None if no_cache else _CATALOG_CACHE.get(raw)
    if cached_entry is not None:
        _CATALOG_CACHE.move_to_end(raw)
        cached_data, query_schemas = cached_entry
        resolved_root = root.resolve()
        for qname, schema in query_schemas:
            schema_path = (root / schema).resolve()
            try:
                schema_path.relative_to(resolved_root)
            except ValueError as exc:
                raise CapabilityCatalogError(
                    f"query {qname} schema escapes the repository"
                ) from exc
            if not schema_path.is_file():
                raise CapabilityCatalogError(
                    f"query {qname} schema does not exist: {schema}"
                )
        return copy.deepcopy(cached_data)
    try:
        data = safe_load(raw) or {}
    except yaml.YAMLError as exc:
        raise CapabilityCatalogError(f"invalid capability catalogue: {exc}") from exc
    if not isinstance(data, dict) or type(data.get("contract_version")) is not int or data.get("contract_version") != 2:
        raise CapabilityCatalogError("capability catalogue contract_version must be 2")
    if data.get("contract") != "learningos-capabilities" or type(data.get("schema_version")) is not int or data.get("schema_version") != 1:
        raise CapabilityCatalogError(
            "capability catalogue must declare contract learningos-capabilities schema_version 1"
        )
    for section in ("queries", "commands", "internal_commands", "private_commands"):
        rows = data.get(section, {}) or {}
        if not isinstance(rows, dict):
            raise CapabilityCatalogError(f"capability catalogue {section} must be a mapping")
        for name, row in rows.items():
            if not isinstance(name, str) or not isinstance(row, dict):
                raise CapabilityCatalogError(f"invalid capability declaration in {section}")
            if not isinstance(row.get("handler"), str) or not row["handler"].strip():
                raise CapabilityCatalogError(f"capability {name} has no handler")
            _string_list(row.get("invariants"), label=f"capability {name} invariants")
            if section == "queries":
                if not isinstance(row.get("result"), str) or not row["result"].strip():
                    raise CapabilityCatalogError(f"query {name} has no result contract")
                schema = row.get("schema")
                if re.search(r"-v\d+$", row["result"].strip()) and schema is None:
                    raise CapabilityCatalogError(
                        f"versioned query {name} has no producer-owned schema"
                    )
                if schema is not None:
                    if not isinstance(schema, str) or not schema.strip():
                        raise CapabilityCatalogError(f"query {name} has an invalid schema path")
                    schema_path = (root / schema).resolve()
                    try:
                        schema_path.relative_to(root.resolve())
                    except ValueError as exc:
                        raise CapabilityCatalogError(
                            f"query {name} schema escapes the repository"
                        ) from exc
                    if not schema_path.is_file():
                        raise CapabilityCatalogError(
                            f"query {name} schema does not exist: {schema}"
                        )
            elif section == "private_commands":
                writes = _string_list(
                    row.get("writes"), label=f"capability {name} writes", required=True
                )
                _validate_private_write_scopes(writes, label=f"capability {name}")
                admission = row.get("admission")
                if admission is not None and admission not in (
                    "direct-user-gesture",
                    "standing-delegation",
                ):
                    raise CapabilityCatalogError(
                        f"private command {name} declares unknown admission {admission!r}"
                    )
                channels = row.get("admission_channels")
                if channels is not None:
                    if admission is None:
                        raise CapabilityCatalogError(
                            f"private command {name} restricts admission channels "
                            "without declaring an admission"
                        )
                    channels = _string_list(
                        channels, label=f"private command {name} admission_channels",
                        required=True,
                    )
                    unknown = sorted(set(channels) - GATEWAY_CHANNELS)
                    if unknown:
                        raise CapabilityCatalogError(
                            f"private command {name} restricts admission to unknown "
                            f"channel(s): {', '.join(unknown)}"
                        )
                cli_command = row.get("cli_command")
                if not isinstance(cli_command, str) or not cli_command.strip():
                    raise CapabilityCatalogError(
                        f"private command {name} has no CLI command"
                    )
                schema = row.get("schema")
                if schema is not None:
                    if not isinstance(schema, str) or not schema.strip():
                        raise CapabilityCatalogError(
                            f"private command {name} has an invalid schema path"
                        )
                    schema_path = (root / schema).resolve()
                    try:
                        schema_path.relative_to(root.resolve())
                    except ValueError as exc:
                        raise CapabilityCatalogError(
                            f"private command {name} schema escapes the repository"
                        ) from exc
                    if not schema_path.is_file():
                        raise CapabilityCatalogError(
                            f"private command {name} schema does not exist: {schema}"
                        )
            else:
                writes = _string_list(
                    row.get("writes"), label=f"capability {name} writes", required=True
                )
                _validate_write_scopes(writes, label=f"capability {name}")
                admission = row.get("admission")
                if admission is not None and admission != "direct-user-gesture":
                    # The only admission a capability may declare is the one
                    # that widens authority; a typo here would otherwise read
                    # as "no gesture admitted" and silently stay closed, or
                    # read as a second approval kind the gateway never checks.
                    raise CapabilityCatalogError(
                        f"capability {name} declares an unknown admission "
                        f"{admission!r}; the only declarable value is "
                        f"direct-user-gesture"
                    )
                channels = row.get("admission_channels")
                if channels is not None:
                    if admission is None:
                        raise CapabilityCatalogError(
                            f"capability {name} restricts admission channels "
                            f"without declaring an admission"
                        )
                    channels = _string_list(
                        channels, label=f"capability {name} admission_channels",
                        required=True)
                    unknown = sorted(set(channels) - GATEWAY_CHANNELS)
                    if unknown:
                        raise CapabilityCatalogError(
                            f"capability {name} restricts admission to unknown "
                            f"channel(s): {', '.join(unknown)}"
                        )
                cli_command = row.get("cli_command")
                if section == "commands" and (
                    not isinstance(cli_command, str) or not cli_command.strip()
                ):
                    raise CapabilityCatalogError(
                        f"public command {name} has no CLI command"
                    )
                records = row.get("payload_records")
                if records is not None:
                    if not isinstance(records, dict) or not all(
                        isinstance(field, str) and isinstance(entry, dict)
                        for field, entry in records.items()
                    ):
                        raise CapabilityCatalogError(
                            f"capability {name} payload_records must map "
                            "field names to mappings"
                        )
                    for field, entry in records.items():
                        unknown = sorted(set(entry) - PAYLOAD_RECORD_KEYS)
                        if unknown:
                            raise CapabilityCatalogError(
                                f"capability {name} payload_records.{field} "
                                f"has unknown keys: {', '.join(unknown)}"
                            )
                        sources = sum(
                            key in entry
                            for key in ("accepted", "record_schema", "freeform")
                        )
                        if sources != 1:
                            raise CapabilityCatalogError(
                                f"capability {name} payload_records.{field} "
                                "needs exactly one of accepted, record_schema, "
                                "freeform"
                            )

    rows = data.get("domain_capabilities", {}) or {}
    if not isinstance(rows, dict):
        raise CapabilityCatalogError(
            "capability catalogue domain_capabilities must be a mapping"
        )
    for name, row in rows.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(row, dict):
            raise CapabilityCatalogError("invalid domain capability declaration")
        writes = _string_list(
            row.get("writes"), label=f"domain capability {name} writes", required=True
        )
        _validate_write_scopes(writes, label=f"domain capability {name}")
        _string_list(
            row.get("invariants"), label=f"domain capability {name} invariants"
        )
        _string_list(
            row.get("allowed_fields"), label=f"domain capability {name} allowed_fields"
        )
    query_schemas = tuple(
        (qname, str(qrow["schema"]))
        for qname, qrow in (data.get("queries", {}) or {}).items()
        if isinstance(qrow, dict) and isinstance(qrow.get("schema"), str)
    )
    if not no_cache:
        _CATALOG_CACHE[raw] = (copy.deepcopy(data), query_schemas)
        _CATALOG_CACHE.move_to_end(raw)
        while len(_CATALOG_CACHE) > _CATALOG_CACHE_MAXSIZE:
            _CATALOG_CACHE.popitem(last=False)
    return data


def command_definitions(
    root: Path,
    *,
    include_internal: bool = False,
    include_private: bool = False,
    include_private_ui: bool = False,
) -> dict[str, CapabilityDefinition]:
    data = load_capability_catalog(root)
    definitions: dict[str, CapabilityDefinition] = {}
    sections = [("commands", False)]
    if include_internal:
        sections.append(("internal_commands", True))
    if include_private:
        sections.append(("private_commands", False))
    for section, internal in sections:
        for name, row in (data.get(section, {}) or {}).items():
            definitions[name] = CapabilityDefinition(
                name=name,
                handler=row["handler"],
                cli_command=row.get("cli_command"),
                writes=tuple(row.get("writes", []) or []),
                invariants=tuple(row.get("invariants", []) or []),
                internal=internal,
                admission=row.get("admission"),
                admission_channels=tuple(row.get("admission_channels") or ()),
            )
    if include_private and include_private_ui:
        raise CapabilityCatalogError("choose include_private or include_private_ui, not both")
    if include_private_ui:
        for name, row in (data.get("private_commands", {}) or {}).items():
            if row.get("admission") != "direct-user-gesture":
                continue
            definitions[name] = CapabilityDefinition(
                name=name,
                handler=row["handler"],
                cli_command=row.get("cli_command"),
                writes=tuple(row.get("writes", []) or []),
                invariants=tuple(row.get("invariants", []) or []),
                internal=False,
                admission=row.get("admission"),
                admission_channels=tuple(row.get("admission_channels") or ()),
            )
    return definitions


def gesture_admitted_capabilities(root: Path) -> frozenset[str]:
    """Capabilities the contract admits to a user gesture from any channel."""
    return frozenset(
        name
        for name, definition in command_definitions(
            root, include_internal=True, include_private=True
        ).items()
        if definition.admission == "direct-user-gesture"
        and not definition.admission_channels
    )


def ui_reviewed_capabilities(root: Path) -> frozenset[str]:
    """Capabilities the contract admits to a gesture only over the UI channel."""
    return frozenset(
        name
        for name, definition in command_definitions(
            root, include_internal=True, include_private=True
        ).items()
        if definition.admission == "direct-user-gesture"
        and definition.admission_channels == ("ui",)
    )


def query_definitions(root: Path) -> dict[str, QueryDefinition]:
    data = load_capability_catalog(root)
    return {
        name: QueryDefinition(
            name=name,
            handler=row["handler"],
            result=row["result"].strip(),
            schema=str(row["schema"]).strip() if row.get("schema") else None,
            invariants=tuple(row.get("invariants", []) or []),
        )
        for name, row in (data.get("queries", {}) or {}).items()
    }


def domain_capability_definitions(root: Path) -> dict[str, DomainCapabilityDefinition]:
    data = load_capability_catalog(root)
    return {
        name: DomainCapabilityDefinition(
            name=name,
            writes=_string_list(
                row.get("writes"), label=f"domain capability {name} writes", required=True
            ),
            invariants=_string_list(
                row.get("invariants"), label=f"domain capability {name} invariants"
            ),
            allowed_fields=_string_list(
                row.get("allowed_fields"),
                label=f"domain capability {name} allowed_fields",
            ),
        )
        for name, row in (data.get("domain_capabilities", {}) or {}).items()
    }


# Owned territory (2A, N-1) lives beside the catalogue it reads, so the
# write-scope primitives above stay free of a catalogue import.
_CORE_ROOT = Path(__file__).resolve().parents[4]


def capability_write_scopes(root: Path | None = None) -> tuple[str, ...]:
    """Every normalized write scope the capability catalogue grants."""
    return _capability_write_scopes((root or _CORE_ROOT).resolve())


@cache
def _capability_write_scopes(base: Path) -> tuple[str, ...]:
    scopes: set[str] = set()
    for definition in command_definitions(base, include_internal=True).values():
        scopes.update(
            normalize_scope_pattern(scope) for scope in definition.writes
            if not scope.startswith("../")
        )
    for definition in domain_capability_definitions(base).values():
        scopes.update(normalize_scope_pattern(scope) for scope in definition.writes)
    return tuple(sorted(scopes))


def owned_territory(root: Path | None = None) -> tuple[str, ...]:
    """Repository scopes that belong to an owner other than a declaring tool (2A, N-1).

    Built from production contracts only: the canonical fingerprint roots,
    ``operations/``, every capability write scope, and the tree-contract roots
    whose owner is ``interface``. A tree-contract owner marks a root as owned;
    it never authorizes a module. The output guard is stricter than this set
    (generic output reaches only the ``.venv/`` scratch; ``generated/``
    children admit only their contracted producer via scopes), so it refuses
    all of it.
    """
    return _owned_territory((root or _CORE_ROOT).resolve())


@cache
def _owned_territory(base: Path) -> tuple[str, ...]:
    from learning_os.store.contracts import tree_contract
    from learning_os.store.fingerprint import CANONICAL_ROOTS

    patterns = {f"{name}/**" for name in CANONICAL_ROOTS}
    patterns.add("operations/**")
    patterns.update(_capability_write_scopes(base))
    patterns.update(
        f"{entry.path}/**"
        for entry in tree_contract.load(base).directories
        if entry.path and entry.owner == "interface"
    )
    return tuple(sorted(normalize_scope_pattern(pattern) for pattern in patterns))


def in_owned_territory(relative: str, root: Path | None = None) -> bool:
    """True when a safe repository-relative path lies in owned territory."""
    normalized = normalize_relative_path(relative)
    return any(scope_matches(normalized, pattern) for pattern in owned_territory(root))
