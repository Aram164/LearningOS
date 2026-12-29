"""The merged verb catalogue: every CLI verb, once, with what it needs.

Three files used to answer "what does this command do, and how do I find it"
between them, and none of them said which question they answered. The
capability catalogue named the capabilities and, for most of them, the CLI
command that runs them. The CLI operation contract named the remaining
commands and, for those, a kind. The request schemas named all of the
commands and the operation behind each one. An operator who read the
declared entry point was told to read ``capabilities --compact --json`` and
then ``capabilities NAME --json``, and the second call rejected every name
the first contract used, because it wanted the dotted capability id while
every other document used the command.

This module joins the three into one row per verb: the command, the
operation behind it, the capability that serves it, the kind the runtime
gives it, and the tasks whose entry read starts there. It is derived, not
declared, so it cannot drift from the files it reads; the checks that the
declared kind matches the runtime registry live in the test suite, where
the registry is importable.
"""

from __future__ import annotations

import copy
import json
import os
import stat
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from learning_os.store.contracts.capability_catalog import (
    CapabilityCatalogError,
    load_capability_catalog,
)
from learning_os.store.contracts.cli_operations import (
    CliOperationsError,
    load_cli_operations,
)
from learning_os.store.contracts.task_scope import (
    TaskScopeError,
    entry_read_expansions,
    entry_read_verbs,
    load_task_scope,
)
from learning_os.store.derived.cache_registry import (
    register_cache_clear as _register_cache_clear,
)

REQUESTS_RELATIVE = "system/schema/requests"


class VerbCatalogueError(Exception):
    """The declared surfaces do not join into one catalogue."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class VerbRow:
    verb: str
    operation: str
    capability: str | None
    kind: str
    surface: str
    writes: bool | None
    tasks: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "verb": self.verb,
            "operation": self.operation,
            "capability": self.capability,
            "kind": self.kind,
            "surface": self.surface,
            "writes": self.writes,
            "tasks": list(self.tasks),
        }


@dataclass(frozen=True)
class TaskRow:
    id: str
    task: str
    entry_read: str
    procedures: tuple[str, ...]
    procedure_text: str | None
    scope: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "task": self.task,
            "entry_read": self.entry_read,
            "procedures": list(self.procedures),
            "procedure_text": self.procedure_text,
            "scope": list(self.scope),
        }


@dataclass(frozen=True)
class VerbCatalogue:
    verbs: tuple[VerbRow, ...]
    tasks: tuple[TaskRow, ...]
    #: Findings that a synthetic repository may produce and the real one may
    #: not: a command it declares that the parser does not have. The real
    #: repository's CLI parity test refuses that; here it is a warning, so a
    #: fixture that registers a test-only capability is not a validation
    #: error.
    warnings: tuple[str, ...] = ()
    #: (name, task id) for every ``capabilities NAME`` an entry read expands:
    #: the task starts at NAME, so reading NAME is reading the task (#22).
    expansions: tuple[tuple[str, str], ...] = ()
    invocations: dict[str, dict[str, object]] = field(default_factory=dict)

    def entered_at(self, *names: str | None) -> list[TaskRow]:
        """The tasks whose entry read is ``capabilities NAME`` for one of ``names``."""
        ids = dict.fromkeys(task_id for name, task_id in self.expansions
                            if name in names)
        return [row for task_id in ids if (row := self.task(task_id)) is not None]

    def verb(self, name: str) -> VerbRow | None:
        for row in self.verbs:
            if row.verb == name:
                return row
        return None

    def capability(self, name: str) -> VerbRow | None:
        for row in self.verbs:
            if row.capability == name:
                return row
        return None

    def operation(self, name: str) -> VerbRow | None:
        for row in self.verbs:
            if row.operation == name:
                return row
        return None

    def task(self, name: str) -> TaskRow | None:
        for row in self.tasks:
            if row.id == name:
                return row
        return None


def _invocation(data: dict[str, object], relative: str) -> dict[str, object]:
    """Derive argument guidance from the same metadata that builds argparse."""
    command = cast(dict[str, object], data["x-los-cli-command"])
    arguments: list[dict[str, object]] = []
    usage = ["los", cast(str, command["name"])]
    properties = cast(dict[str, dict[str, object]], data.get("properties", {}))
    for name, prop in properties.items():
        cli = cast(dict[str, object] | None, prop.get("x-los-cli"))
        if cli is None:
            continue
        flags = cast(list[str], cli["flags"])
        token = flags[0] if flags else ""
        if cli["action"] not in ("store_true", "store_false", "count", "store_const", "append_const"):
            metavar = cli.get("metavar")
            value = (" ".join(cast(list[str], metavar)) if isinstance(metavar, list)
                     else metavar if isinstance(metavar, str) else name.upper())
            if cli.get("nargs") in ("*", "+"):
                value += " ..."
            elif cli.get("nargs") == "?" and flags:
                value = "[" + value + "]"
            token = (token + " " + value).strip()
        if not cli["required"]:
            token = "[" + token + "]"
        usage.append(token)
        arguments.append({"name": name, "flags": flags, "required": cli["required"],
                          "action": cli["action"], "nargs": cli.get("nargs"),
                          "choices": cli.get("choices"), "default": cli.get("default"),
                          "description": prop.get("description")})
    return {"command": command["name"], "schema_path": relative,
            "usage": " ".join(usage), "arguments": arguments,
            "mutually_exclusive": command.get("mutually_exclusive", [])}


def _request_operations(root: Path, invocations: dict[str, dict[str, object]] | None = None) -> dict[str, str]:
    requests = root / REQUESTS_RELATIVE
    if not requests.is_dir():
        raise VerbCatalogueError([f"request-schema directory is missing: {REQUESTS_RELATIVE}"])
    operations: dict[str, str] = {}
    for path in sorted(requests.glob("*.schema.json")):
        operation = path.name[: -len(".schema.json")]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise VerbCatalogueError([f"cannot read request schema {path.name}: {exc}"]) from exc
        binding = data.get("x-los-cli-command")
        if not isinstance(binding, dict) or not isinstance(binding.get("name"), str):
            continue
        verb = binding["name"]
        if verb in operations:
            raise VerbCatalogueError([f"CLI command {verb!r} is declared twice"])
        operations[verb] = operation
        if invocations is not None:
            invocations[verb] = _invocation(data, f"{REQUESTS_RELATIVE}/{path.name}")
    if not operations:
        raise VerbCatalogueError(["no CLI command is declared by the request schemas"])
    return operations


def _catalog_capabilities(
    catalogue: Mapping[str, object],
) -> tuple[
    dict[str, dict[str, object]],
    dict[str, dict[str, object]],
    dict[str, dict[str, object]],
    dict[str, dict[str, object]],
]:
    """Capability rows by id, split into queries, commands, internal, and private commands."""
    def section(name: str) -> dict[str, dict[str, object]]:
        rows = catalogue.get(name)
        if not isinstance(rows, dict):
            return {}
        out: dict[str, dict[str, object]] = {}
        for key, value in rows.items():
            if isinstance(key, str) and isinstance(value, dict):
                out[key] = {str(k): v for k, v in value.items()}
        return out

    return (
        section("queries"),
        section("commands"),
        section("internal_commands"),
        section("private_commands"),
    )


_FIXED_CONTRACT_FILES: tuple[str, ...] = (
    "system/contracts/capabilities.yaml",
    "system/contracts/cli-operations.yaml",
    "system/contracts/task-scope.yaml",
    "system/contracts/normative-corpus.yaml",
    "system/contracts/normative-corpus.schema.json",
)
_PROCEDURES_RELATIVE = "system/procedures"


@dataclass(frozen=True)
class _CachedVerbCatalogue:
    catalogue: VerbCatalogue
    extra_rel_files: tuple[str, ...]
    fingerprint: tuple[object, ...]


_VERB_CATALOGUE_LOCK = threading.Lock()
_VERB_CATALOGUE_CACHE: OrderedDict[str, _CachedVerbCatalogue] = OrderedDict()
_VERB_CATALOGUE_MAXSIZE = 8


def clear_verb_catalogue_cache() -> None:
    """Clear the stat-keyed in-memory verb catalogue cache."""
    with _VERB_CATALOGUE_LOCK:
        _VERB_CATALOGUE_CACHE.clear()


_register_cache_clear("verb_catalogue", clear_verb_catalogue_cache)


def _stat_file_token(path: Path) -> tuple[object, ...]:
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return ("absent",)
    except OSError:
        return ("error",)
    if stat.S_ISLNK(lst.st_mode):
        try:
            target = os.readlink(path)
            tst = os.stat(path)
        except OSError:
            return ("symlink-broken", lst.st_dev, lst.st_ino, lst.st_mtime_ns, lst.st_ctime_ns)
        return (
            "symlink",
            lst.st_dev,
            lst.st_ino,
            lst.st_mtime_ns,
            lst.st_ctime_ns,
            target,
            tst.st_dev,
            tst.st_ino,
            tst.st_size,
            tst.st_mtime_ns,
            tst.st_ctime_ns,
        )
    if not stat.S_ISREG(lst.st_mode):
        return ("nonreg", lst.st_mode, lst.st_dev, lst.st_ino)
    return ("file", lst.st_dev, lst.st_ino, lst.st_size, lst.st_mtime_ns, lst.st_ctime_ns)


def _stat_dir_token(directory: Path, suffix: str) -> tuple[object, ...]:
    try:
        dst = os.lstat(directory)
    except FileNotFoundError:
        return ("absent",)
    except OSError:
        return ("error",)
    if stat.S_ISLNK(dst.st_mode):
        try:
            target = os.readlink(directory)
            tst = os.stat(directory)
        except OSError:
            return ("symlink-broken", dst.st_dev, dst.st_ino)
        if not stat.S_ISDIR(tst.st_mode):
            return ("symlink-nondir", target)
        header: tuple[object, ...] = ("symlink-dir", target, tst.st_dev, tst.st_ino)
    elif not stat.S_ISDIR(dst.st_mode):
        return ("nondir", dst.st_mode)
    else:
        header = ("dir", dst.st_dev, dst.st_ino)
    entries: list[tuple[object, ...]] = []
    try:
        with os.scandir(directory) as scan:
            matched = sorted(
                (e for e in scan if e.name.endswith(suffix)),
                key=lambda e: e.name,
            )
            for entry in matched:
                entries.append((entry.name, _stat_file_token(Path(entry.path))))
    except OSError:
        return ("scan-error",)
    return (header, tuple(entries))


def _verb_catalogue_fingerprint(
    resolved_root: Path,
    extra_rel_files: Sequence[str],
) -> tuple[object, ...]:
    fixed = tuple(
        (rel, _stat_file_token(resolved_root / rel))
        for rel in _FIXED_CONTRACT_FILES
    )
    requests_tok = _stat_dir_token(resolved_root / REQUESTS_RELATIVE, ".schema.json")
    procedures_tok = _stat_dir_token(resolved_root / _PROCEDURES_RELATIVE, ".md")
    extras = tuple(
        (rel, _stat_file_token(resolved_root / rel))
        for rel in extra_rel_files
    )
    return (fixed, requests_tok, procedures_tok, extras)


def _clone_catalogue(cat: VerbCatalogue) -> VerbCatalogue:
    return VerbCatalogue(
        verbs=cat.verbs,
        tasks=cat.tasks,
        warnings=cat.warnings,
        expansions=cat.expansions,
        invocations=copy.deepcopy(cat.invocations),
    )


def build_verb_catalogue(root: Path) -> VerbCatalogue:
    root = Path(root)
    no_cache = os.environ.get("LOS_NO_CACHE") == "1"
    resolved_root = root.resolve()
    root_key = str(resolved_root)
    if not no_cache:
        with _VERB_CATALOGUE_LOCK:
            cached = _VERB_CATALOGUE_CACHE.get(root_key)
        if cached is not None:
            current_fp = _verb_catalogue_fingerprint(resolved_root, cached.extra_rel_files)
            if current_fp == cached.fingerprint:
                with _VERB_CATALOGUE_LOCK:
                    if _VERB_CATALOGUE_CACHE.get(root_key) is cached:
                        _VERB_CATALOGUE_CACHE.move_to_end(root_key)
                return _clone_catalogue(cached.catalogue)

    problems: list[str] = []
    try:
        catalogue = load_capability_catalog(root)
    except CapabilityCatalogError as exc:
        raise VerbCatalogueError([str(exc)]) from exc
    try:
        operations = load_cli_operations(root)
    except CliOperationsError as exc:
        raise VerbCatalogueError([str(exc)]) from exc
    try:
        tasks = load_task_scope(root)
    except TaskScopeError as exc:
        raise VerbCatalogueError([str(exc)]) from exc

    invocations: dict[str, dict[str, object]] = {}
    request_operations = _request_operations(root, invocations)
    parser_commands = set(request_operations)
    queries, commands, internal, private = _catalog_capabilities(catalogue)
    public = {**queries, **commands}
    warnings: list[str] = []

    # verb -> (capability id, declared kind) from the capability catalogue.
    catalog_verbs: dict[str, tuple[str, str]] = {}
    for name, row in {**public, **internal, **private}.items():
        command = row.get("cli_command")
        if not isinstance(command, str) or not command:
            continue
        kind = row.get("kind")
        if not isinstance(kind, str) or not kind:
            if command in parser_commands:
                problems.append(
                    f"capability {name} declares the CLI command {command!r} "
                    f"but no kind")
            else:
                warnings.append(
                    f"capability {name} declares the CLI command {command!r}, "
                    f"which the parser does not have, and no kind for it")
            continue
        if command in catalog_verbs:
            problems.append(
                f"CLI command {command!r} is declared by both "
                f"{catalog_verbs[command][0]} and {name}")
            continue
        catalog_verbs[command] = (name, kind)

    # verb -> (operation id, declared kind) from the CLI operation contract.
    operation_verbs: dict[str, tuple[str, str]] = {}
    for operation in operations.values():
        command = operation.cli_command
        if command in operation_verbs:
            problems.append(
                f"CLI command {command!r} is declared twice by the operation contract")
            continue
        operation_verbs[command] = (operation.name, operation.kind)

    for command in set(catalog_verbs) & set(operation_verbs):
        problems.append(
            f"CLI command {command!r} is declared by both the capability "
            f"catalogue and the operation contract")

    declared = {**catalog_verbs, **operation_verbs}
    missing = sorted(set(request_operations) - set(declared))
    extra = sorted(set(declared) - set(request_operations))
    if missing:
        problems.append(
            "no contract declares the CLI command(s): " + ", ".join(missing))
    if extra:
        warnings.append(
            "a contract declares the CLI command(s) the parser does not have: "
            + ", ".join(extra))

    # Which task starts where: at the verb its entry read runs, and at the
    # name a `capabilities NAME` entry read expands.
    task_verbs: dict[str, list[str]] = {}
    expansions: list[tuple[str, str]] = []
    known = {*public, *internal, *private, *request_operations, *tasks}
    for task in tasks.values():
        for verb in entry_read_verbs(task.entry_read):
            task_verbs.setdefault(verb, []).append(task.id)
        for name in entry_read_expansions(task.entry_read):
            if name not in known:
                problems.append(
                    f"task scope {task.id} expands {name!r}, which is no "
                    f"capability, CLI command or task")
                continue
            expansions.append((name, task.id))
    expanded: dict[str, set[str]] = {}
    for name, task_id in expansions:
        expanded.setdefault(name, set()).add(task_id)

    rows: list[VerbRow] = []
    for verb in sorted(request_operations):
        operation_id = request_operations[verb]
        capability: str | None
        surface: str
        writes: bool | None
        if verb in catalog_verbs:
            capability, kind = catalog_verbs[verb]
            if capability in internal:
                surface = "internal"
                writes = True
            elif capability in private:
                surface = "private"
                writes = False
            elif capability in commands:
                surface = "catalog"
                writes = True
            else:
                surface = "catalog"
                writes = False
        elif verb in operation_verbs:
            operation_name, kind = operation_verbs[verb]
            capability = operations[operation_name].capability
            if capability is None and operation_name in public:
                capability = operation_name
            surface = "catalog" if capability in public else (
                "internal" if capability in internal else "cli-only")
            writes = True if capability in commands or capability in internal else (
                False if capability in public else None)
        else:
            continue
        rows.append(VerbRow(
            verb=verb,
            operation=operation_id,
            capability=capability,
            kind=kind,
            surface=surface,
            writes=writes,
            tasks=tuple(sorted(
                set(task_verbs.get(verb, [])) | expanded.get(verb, set())
                | (expanded.get(capability, set()) if capability else set()))),
        ))

    task_rows = tuple(
        TaskRow(
            id=task.id,
            task=task.task,
            entry_read=task.entry_read,
            procedures=tuple(link.target for link in task.procedures),
            procedure_text=task.procedure_text,
            scope=task.scope,
        )
        for task in tasks.values()
    )

    if problems:
        raise VerbCatalogueError(problems)
    built = VerbCatalogue(verbs=tuple(rows), tasks=task_rows, invocations=invocations,
                          warnings=tuple(warnings), expansions=tuple(expansions))
    if not no_cache:
        extra_files: set[str] = set()
        for qrow in queries.values():
            schema_rel = qrow.get("schema")
            if isinstance(schema_rel, str) and schema_rel.strip():
                extra_files.add(schema_rel.strip())
        for task in tasks.values():
            for scope_entry in task.scope:
                rel_doc = scope_entry.partition("#")[0]
                if rel_doc:
                    extra_files.add(rel_doc)
        extra_tuple = tuple(sorted(extra_files))
        fp = _verb_catalogue_fingerprint(resolved_root, extra_tuple)
        entry = _CachedVerbCatalogue(
            catalogue=_clone_catalogue(built),
            extra_rel_files=extra_tuple,
            fingerprint=fp,
        )
        with _VERB_CATALOGUE_LOCK:
            _VERB_CATALOGUE_CACHE[root_key] = entry
            _VERB_CATALOGUE_CACHE.move_to_end(root_key)
            while len(_VERB_CATALOGUE_CACHE) > _VERB_CATALOGUE_MAXSIZE:
                _VERB_CATALOGUE_CACHE.popitem(last=False)
    return built
