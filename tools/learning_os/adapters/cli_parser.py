"""Generated CLI parser from request schemas (PLAN D2)."""

from __future__ import annotations

import argparse
import copy
import functools
import importlib
import json
import os
import shlex
import sys
import threading
from collections import OrderedDict
from pathlib import Path

from learning_os.adapters.cli_types import CONVERTERS
from learning_os.store.derived.cache_registry import register_cache_clear as _register_cache_clear

_LOS_DESCRIPTION = """Learning OS CLI — the stable machine gateway for interface layers (ADR-006).

Agents start here (system/OPERATOR.md):

    .venv/bin/python tools/los.py capabilities --compact --json  # what exists
    .venv/bin/python tools/los.py bootstrap --brief              # session entry, one page
    .venv/bin/python tools/los.py capabilities NAME --json       # one capability + payload schema
    .venv/bin/python tools/los.py inspect ID [ID ...]            # records, one fresh projection
    .venv/bin/python tools/los.py status                         # one-screen repository state

`bootstrap` without --brief/--compact prints the complete projection
(megabytes): a bulk read, never a session start.

Every canonical write is a capability applied as a GatewayEnvelopeV2 through
`capability NAME --payload-file ENVELOPE.json` (WORKFLOWS §25c). Run bare, a
named write command only preflights (`--check`) or refuses. `validate` and
`generate` delegate to tools/validate.py and tools/generate.py, so there is
exactly one implementation of every rule.

Interface layers (the Obsidian UI project, scripts, agents) call THESE
commands instead of parsing YAML or reimplementing rules. Exit codes: 0 ok ·
1 validation errors · 2 usage/environment error · 3 optimistic-concurrency
conflict.
"""

# Physical subparser order of the old parser, preserved so `los --help`
# lists subcommands identically. Request schemas carry no order.
_SUBCOMMAND_ORDER = (
    "status",
    "capabilities",
    "bootstrap",
    "material-search",
    "ability-context",
    "material-span",
    "material-study-span",
    "material-card",
    "material-cards",
    "material-card-settle",
    "page-card",
    "remember",
    "search",
    "intelligence-scan",
    "goal",
    "resume",
    "dossier",
    "semantic",
    "note-read",
    "inbox-read",
    "inbox-list",
    "inspect",
    "projection-observe",
    "related",
    "program-list",
    "private-overview",
    "plan-template",
    "module-list",
    "unit-list",
    "capability",
    "ui-capability",
    "validate",
    "generate",
    "ai-action-list",
    "ai-action-prepare",
    "ai-action-append-slices",
    "ai-action-import-delivery",
    "ai-action-validate-delivery",
    "ai-action-apply-preview",
    "ai-action-apply-delivery",
    "ai-action-status",
    "unit-material-synthesis-publish",
    "legacy-archive-inspect",
    "legacy-archive-status",
    "legacy-archive-lock-publish",
    "masters-planning-dashboard",
    "masters-planning-catalog-update",
    "masters-planning-comparison-publish",
    "health-report",
    "backup-manifest",
    "backup-verify",
    "capture",
    "inbox-resolve",
    "garden-seed-create",
    "atlas-context",
    "concept-relations-change",
    "atlas-question-save",
    "practice-context",
    "practice-verification-record",
    "note-analysis-save-batch",
    "note-analysis-prepare",
    "plan-edit-context",
    "route-patch",
    "module-materials-compact",
    "unit-map-import",
    "unit-map-import-preview",
    "module-plan-import",
    "module-attempt",
    "module-sitting",
    "module-status-update",
    "unit-plan-revise",
    "lineage-restamp",
    "note-create",
    "note-revise",
    "note-evidence",
    "runtime-session",
    "study-sequence",
    "study-save",
    "study-take-back",
    "study-kept",
    "understood-set",
    "observation-append",
    "stage-result",
    "ability-observation-append",
    "ability-candidate-append",
    "observe",
    "unit-note",
    "unit-source-selection",
    "stage-progress",
    "stage-attach",
    "source-feedback",
    "source-intake",
    "collection-entry-revise",
    "collection-create",
    "module-create",
    "program-semester-update",
    "source-revise",
    "detour-create",
    "detour-resolve",
    "shelving-prepare",
    "shelving-apply",
    "session-end",
    "coordination-section-revise",
    "workspace-next-action",
    "workspace-complete",
    "materials-manifest-sync",
    "operations",
    "concept-create",
    "concept-topics-revise",
    "source-topics-revise",
    "research-capture",
    "research-search",
    "research-context",
    "research-inspect",
    "research-recover",
    "claim-check",
    "claim-review-record",
)

_PLACEHOLDER_MARK = "(no description in the parser yet)"


def _first_positional_token() -> str | None:
    """First non-flag command token from ``sys.argv[1:]``, skipping root value options."""
    argv = sys.argv[1:]
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in ("--root", "--lock-timeout", "--as-of"):
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token
    return None


def _first_subcommand(choices) -> str | None:
    """The valid subcommand this command line names, if any.

    Skips the root value options (`--root X`, `--lock-timeout X`, in either
    spelling) and every other dash-led token; the first remaining token is
    what argparse itself took as the subcommand position.
    """
    token = _first_positional_token()
    return token if token in choices else None


def agent_help(allowed: frozenset[str] | None = None) -> str:
    """Catalog metadata only. Authorization remains in the broker and pipeline."""
    schemas = _load_request_schemas(_repository_root() / "system/schema/requests")
    groups: dict[str, list[str]] = {}
    for name, (_, schema) in sorted(schemas.items()):
        if allowed is None or name in allowed:
            groups.setdefault(schema["x-los-help"]["category"], []).append(name)
    return "\n".join([
        "usage: los [--root PATH] [--lock-timeout SECONDS] [--as-of DATE_OR_RECEIPT] COMMAND ...",
        "Use los COMMAND --help for options and an example.",
        *(f"\n{category}\n  " + "  ".join(names) for category, names in sorted(groups.items())),
    ]) + "\n"


def operation_summary(name: str) -> str:
    schemas = _load_request_schemas(_repository_root() / "system/schema/requests")
    return str(schemas[name][1]["x-los-cli-command"]["help"])


class _LosArgumentParser(argparse.ArgumentParser):
    """Root parser that blames the subcommand, not the 95-command list.

    Argparse reports unrecognized arguments at the parser owning the
    subparsers action — the root — so ``los inspect X --bogus`` dumped the
    whole command list before the error. When the command line names a
    valid subcommand, its own usage plus the error is the answer; anything
    else keeps the root usage. Exit code stays 2 either way.
    """

    def format_help(self) -> str:
        if self.prog == "los":
            return agent_help()
        return super().format_help()

    def error(self, message):
        for action in self._actions:
            if isinstance(action, argparse._SubParsersAction):
                name = _first_subcommand(action.choices)
                if name is not None:
                    action.choices[name].error(message)
                break
        from learning_os.store.contracts.capability_catalog import CLOSED_CLI_COMMANDS

        token = _first_positional_token()
        if token is not None and token in CLOSED_CLI_COMMANDS:
            message = f"{message}\n'{token}' is closed; use {CLOSED_CLI_COMMANDS[token]} instead."
        super().error(message)


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _help_for(description: str | None):
    if description == "==SUPPRESS==":
        return argparse.SUPPRESS
    if description is None or _PLACEHOLDER_MARK in description:
        return None
    return description


def _resolve_handler(dotted: str):
    # Converted operations (SPEC 12 step 4) bind to the invoke adapter.
    if dotted.startswith("learning_os.adapters.cli.invoke:"):
        from learning_os.adapters import cli as cli_adapter

        return cli_adapter.invoke
    module_name, _, qualname = dotted.rpartition(".")
    module = importlib.import_module(module_name)
    target = module
    for part in qualname.split("."):
        target = getattr(target, part)
    return target


def _add_property(target, dest: str, schema: dict) -> None:
    cli = schema["x-los-cli"]
    flags = list(cli["flags"])
    action = cli["action"]
    default = copy.deepcopy(cli["default"])
    if default == "__SUPPRESS__":
        default = argparse.SUPPRESS
    help_value = _help_for(schema.get("description"))
    metavar = cli.get("metavar")
    if isinstance(metavar, list):
        metavar = tuple(metavar)
    kwargs = {"action": action, "default": default, "help": help_value}
    if flags:
        kwargs.update(dest=dest, required=bool(cli["required"]))
    if action in ("store_const", "append_const"):
        kwargs["const"] = copy.deepcopy(cli.get("const"))
    elif action not in ("store_true", "store_false", "count"):
        type_name = cli.get("type")
        kwargs.update(nargs=cli.get("nargs"), const=copy.deepcopy(cli.get("const")),
                      type=CONVERTERS[type_name] if type_name is not None else None,
                      choices=copy.deepcopy(cli.get("choices")), metavar=metavar)
    target.add_argument(*(flags or [dest]), **kwargs)


_STAT_SCHEMAS_LOCK = threading.Lock()
_STAT_SCHEMAS_CACHE: OrderedDict[
    tuple[str, tuple[tuple[object, ...], ...]],
    dict[str, tuple[str, dict]],
] = OrderedDict()
_STAT_SCHEMAS_MAXSIZE = 8


def _requests_dir_stat_signature(
    requests_dir: Path,
) -> tuple[str, tuple[tuple[object, ...], ...]] | None:
    """Return a complete stat key for ``*.schema.json`` in ``requests_dir``, or None on OSError."""
    try:
        resolved_dir = os.path.realpath(requests_dir)
        rows: list[tuple[object, ...]] = []
        with os.scandir(resolved_dir) as scan:
            entries = sorted(
                (e for e in scan if e.name.endswith(".schema.json")),
                key=lambda e: e.name,
            )
            for entry in entries:
                lst = entry.stat(follow_symlinks=False)
                if entry.is_symlink():
                    target = os.readlink(entry.path)
                    tst = os.stat(entry.path)
                    rows.append((
                        entry.name,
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
                    ))
                else:
                    rows.append((
                        entry.name,
                        "file",
                        lst.st_dev,
                        lst.st_ino,
                        lst.st_size,
                        lst.st_mtime_ns,
                        lst.st_ctime_ns,
                    ))
    except OSError:
        return None
    return (resolved_dir, tuple(rows))


def _load_request_schemas(requests_dir: Path) -> dict[str, tuple[str, dict]]:
    no_cache = os.environ.get("LOS_NO_CACHE") == "1"
    stat_key = None if no_cache else _requests_dir_stat_signature(requests_dir)
    if stat_key is not None:
        with _STAT_SCHEMAS_LOCK:
            cached = _STAT_SCHEMAS_CACHE.get(stat_key)
            if cached is not None:
                _STAT_SCHEMAS_CACHE.move_to_end(stat_key)
                return cached
    sources = tuple((path.name, path.read_text(encoding="utf-8"))
                    for path in sorted(requests_dir.glob("*.schema.json")))
    parsed = _parse_request_schemas_uncached(sources) if no_cache else _parsed_request_schemas(sources)
    if stat_key is not None:
        with _STAT_SCHEMAS_LOCK:
            _STAT_SCHEMAS_CACHE[stat_key] = parsed
            _STAT_SCHEMAS_CACHE.move_to_end(stat_key)
            while len(_STAT_SCHEMAS_CACHE) > _STAT_SCHEMAS_MAXSIZE:
                _STAT_SCHEMAS_CACHE.popitem(last=False)
    return parsed


def _parse_request_schemas_uncached(
    sources: tuple[tuple[str, str], ...],
) -> dict[str, tuple[str, dict]]:
    by_name: dict[str, tuple[str, dict]] = {}
    for filename, raw in sources:
        data = json.loads(raw)
        cmd = data.get("x-los-cli-command")
        if cmd is None:
            continue
        if cmd["name"] in by_name:
            raise ValueError(f"duplicate CLI binding: {cmd['name']}")
        by_name[cmd["name"]] = (filename[: -len(".schema.json")], data)
    if set(by_name) != set(_SUBCOMMAND_ORDER):
        missing = sorted(set(_SUBCOMMAND_ORDER) - set(by_name))
        extra = sorted(set(by_name) - set(_SUBCOMMAND_ORDER))
        raise ValueError(f"subcommand order mismatch: missing={missing} extra={extra}")
    return by_name


@functools.lru_cache(maxsize=4)
def _parsed_request_schemas(sources: tuple[tuple[str, str], ...]
                            ) -> dict[str, tuple[str, dict]]:
    return _parse_request_schemas_uncached(sources)


def clear_parser_caches() -> None:
    """Clear cached parsed request schemas and stat-keyed schema snapshots."""
    _parsed_request_schemas.cache_clear()
    with _STAT_SCHEMAS_LOCK:
        _STAT_SCHEMAS_CACHE.clear()


_register_cache_clear("cli_parser", clear_parser_caches)


def invocation_parser(argv: list[str]) -> argparse.ArgumentParser:
    """Only specialize exact commands with unambiguous root options."""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--root", "--lock-timeout", "--as-of"):
            i += 2
        elif arg.startswith(("--root=", "--lock-timeout=", "--as-of=")):
            i += 1
        elif arg in _SUBCOMMAND_ORDER:
            return build_parser(selected=arg)
        else:
            break
    return build_parser()


def build_parser(*, selected: str | None = None) -> argparse.ArgumentParser:
    """The complete CLI surface, generated from request schemas."""
    parser = _LosArgumentParser(
        prog="los", description=_LOS_DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=None,
                        help="repository root (default: parent of tools/)")
    parser.add_argument("--lock-timeout", type=float, default=None,
                        metavar="SECONDS",
                        help="bound the operator-lock wait; on expiry exit 2 "
                             "naming the holder (same as LOS_LOCK_TIMEOUT; "
                             "default: wait as long as needed, announced)")
    parser.add_argument("--as-of", default=None, metavar="DATE_OR_RECEIPT",
                        help="read-only historical lookup at a date (YYYY-MM-DD), "
                             "ISO timestamp, or committed receipt ID (transaction-...)")
    sub = parser.add_subparsers(dest="command", required=True)
    requests_dir = _repository_root() / "system/schema/requests"
    by_name = _load_request_schemas(requests_dir)
    for name in _SUBCOMMAND_ORDER:
        if selected and name != selected:
            continue
        operation, data = by_name[name]
        cmd = data["x-los-cli-command"]
        epilog = cmd["epilog"]
        if "x-los-help" in data:
            example = "Example  los " + shlex.join(data["x-los-help"]["example"])
            epilog = " ".join(filter(None, (epilog, example)))
        p = sub.add_parser(cmd["name"], help=cmd["help"],
                           description=cmd["description"], epilog=epilog)
        group_for: dict[str, argparse._MutuallyExclusiveGroup] = {}
        for group in cmd.get("mutually_exclusive", []):
            created = p.add_mutually_exclusive_group(required=bool(group["required"]))
            for dest in group["dests"]:
                group_for[dest] = created
        properties = data.get("properties", {})
        # File order is the old code order (bootstrap preserves _actions
        # order), so adding in file order reproduces usage/help order.
        # Converted operations carry _operation (SPEC 12 step 4); it is a
        # parser default, never a request property.
        for dest, schema in properties.items():
            _add_property(group_for.get(dest, p), dest, schema)
        p.set_defaults(**copy.deepcopy(cmd.get("defaults", {})))
        if "operation_kind" in cmd:
            p.set_defaults(_operation_kind=cmd["operation_kind"])
        handler = cmd["handler"]
        if selected:
            def invoke_selected(args, target=handler):
                return _resolve_handler(target)(args)

            func = invoke_selected
        else:
            func = _resolve_handler(handler)
        if handler.startswith("learning_os.adapters.cli.invoke:"):
            invoked = handler.split(":", 1)[1]
            if cmd.get("parser_factory"):
                p.set_defaults(func=func, _operation=invoked,
                               _parser_factory=build_parser)
            else:
                p.set_defaults(func=func, _operation=invoked)
        elif cmd.get("parser_factory"):
            p.set_defaults(func=func, _parser_factory=build_parser)
        else:
            p.set_defaults(func=func)
    return parser
