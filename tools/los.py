#!/usr/bin/env python3
"""Learning OS CLI — the stable machine gateway for interface layers (ADR-006).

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

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

EXPECTED_CORE_ROOT_ENV = "LOS_EXPECTED_CORE_ROOT"


def _verify_learning_os_origin_pre_import() -> Path:
    """Fail closed before importing learning_os if sys.path resolves another checkout."""
    script_pkg = (Path(__file__).resolve().parent / "learning_os").resolve()
    env_core = os.environ.get(EXPECTED_CORE_ROOT_ENV)
    if env_core:
        env_pkg = (Path(env_core).resolve() / "tools" / "learning_os").resolve()
        if not env_pkg.is_dir():
            sys.stderr.write(
                f"los: execution identity check failed before import: "
                f"{EXPECTED_CORE_ROOT_ENV} package directory missing ({env_pkg}); "
                "refusing to execute\n"
            )
            raise SystemExit(2)
        if script_pkg.is_dir() and script_pkg != env_pkg:
            sys.stderr.write(
                f"los: execution identity mismatch before import: script package "
                f"{script_pkg} differs from {EXPECTED_CORE_ROOT_ENV} {env_pkg}; "
                "refusing to execute\n"
            )
            raise SystemExit(2)
        if not script_pkg.is_dir():
            script_pkg = env_pkg
    if not script_pkg.is_dir():
        sys.stderr.write(
            f"los: execution identity check failed before import: expected package "
            f"directory missing ({script_pkg}); refusing to execute\n"
        )
        raise SystemExit(2)
    spec = importlib.util.find_spec("learning_os")
    origin = Path(spec.origin).resolve() if (spec is not None and spec.origin) else None
    if origin is None or origin.parent != script_pkg:
        sys.stderr.write(
            f"los: execution identity mismatch before import: expected {script_pkg}, "
            f"resolved {origin}; refusing to execute\n"
        )
        raise SystemExit(2)
    return script_pkg


def _audit_loaded_learning_os_modules(expected_pkg: Path) -> None:
    """Verify every loaded learning_os module resolves strictly inside expected_pkg."""
    pkg = sys.modules.get("learning_os")
    pkg_file = getattr(pkg, "__file__", None) if pkg is not None else None
    if not isinstance(pkg_file, str) or Path(pkg_file).resolve().parent != expected_pkg:
        sys.stderr.write(
            f"los: execution identity mismatch after import: expected {expected_pkg}, "
            f"loaded {pkg_file!r}; refusing to execute\n"
        )
        raise SystemExit(2)
    for name, module in list(sys.modules.items()):
        if name != "learning_os" and not name.startswith("learning_os."):
            continue
        mod_file = getattr(module, "__file__", None)
        if mod_file is None:
            continue
        resolved = Path(mod_file).resolve()
        if resolved != expected_pkg and expected_pkg not in resolved.parents:
            sys.stderr.write(
                f"los: split-module execution identity mismatch: {name} loaded from "
                f"{resolved}, expected inside {expected_pkg}; refusing to execute\n"
            )
            raise SystemExit(2)


_EXPECTED_LEARNING_OS_PKG = _verify_learning_os_origin_pre_import()


def build_parser():
    from learning_os.adapters.cli_parser import build_parser as _build_parser

    _audit_loaded_learning_os_modules(_EXPECTED_LEARNING_OS_PKG)
    return _build_parser()


def invocation_parser(argv: list[str]):
    from learning_os.adapters.cli_parser import invocation_parser as _invocation_parser

    _audit_loaded_learning_os_modules(_EXPECTED_LEARNING_OS_PKG)
    return _invocation_parser(argv)

_ROOT_VALUE_OPTIONS = ("--root", "--lock-timeout", "--as-of")
_ROOT_EQUALS_PREFIXES = tuple(f"{name}=" for name in _ROOT_VALUE_OPTIONS)


def _help_invocation(args_list: list[str]) -> bool:
    """True for a help invocation composed only of root options and one help token.

    ``--help``/``-h`` exits immediately in argparse, but ``los --root PATH
    --help`` used to build the complete parser and resolve every handler first.
    Anything outside this exact shape falls through to the real parser so error
    messages and exit codes stay unchanged.
    """
    def valid_value(option: str, value: str) -> bool:
        if option != "--lock-timeout":
            return True
        try:
            float(value)
        except ValueError:
            return False
        return True

    saw_help = False
    index = 0
    while index < len(args_list):
        token = args_list[index]
        if token in ("--help", "-h"):
            if saw_help:
                return False
            saw_help = True
            index += 1
            continue
        if token in _ROOT_VALUE_OPTIONS:
            if index + 1 >= len(args_list):
                return False
            value = args_list[index + 1]
            # argparse refuses an option-looking value after a separate
            # option (even one it would accept after ``--name=``) and converts
            # --lock-timeout before handling a later --help.  Leave those
            # shapes to the real parser so its errors and exits are unchanged.
            if value.startswith("-") or not valid_value(token, value):
                return False
            index += 2
            continue
        if token.startswith(_ROOT_EQUALS_PREFIXES):
            option, _, value = token.partition("=")
            if not valid_value(option, value):
                return False
            index += 1
            continue
        return False
    return saw_help


def main(argv: list[str] | None = None) -> int:
    expected_pkg = _verify_learning_os_origin_pre_import()
    gate_sock = os.environ.get("LOS_GATE_SOCK")
    if gate_sock:
        from learning_os.adapters.broker_client import dispatch_los_via_socket

        _audit_loaded_learning_os_modules(expected_pkg)
        args_list = list(sys.argv[1:] if argv is None else argv)
        return dispatch_los_via_socket(gate_sock, args_list)

    args_list = list(sys.argv[1:] if argv is None else argv)
    if _help_invocation(args_list):
        from learning_os.adapters.cli_parser import agent_help

        _audit_loaded_learning_os_modules(expected_pkg)
        sys.stdout.write(agent_help())
        return 0
    parser = invocation_parser(args_list)
    args = parser.parse_args() if argv is None else parser.parse_args(argv)
    operation = getattr(args, "_operation", None)
    if isinstance(operation, str):
        from learning_os.app.handlers import ensure_registered

        ensure_registered(operation)
    from learning_os.adapters.cli_entry import run

    _audit_loaded_learning_os_modules(expected_pkg)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
