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

import os
import sys

from learning_os.adapters.cli_parser import agent_help, invocation_parser
from learning_os.adapters.cli_parser import build_parser as build_parser  # noqa: E402

_ROOT_VALUE_OPTIONS = ("--root", "--lock-timeout", "--as-of")
_ROOT_EQUALS_PREFIXES = tuple(f"{name}=" for name in _ROOT_VALUE_OPTIONS)


def _help_invocation(args_list: list[str]) -> bool:
    """True for a help invocation composed only of root options and one help token.

    ``--help``/``-h`` exits immediately in argparse, but ``los --root PATH
    --help`` used to build the complete parser and resolve every handler first.
    Anything outside this exact shape falls through to the real parser so error
    messages and exit codes stay unchanged.
    """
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
            if index + 1 >= len(args_list) or args_list[index + 1] in ("--help", "-h"):
                return False
            index += 2
            continue
        if token.startswith(_ROOT_EQUALS_PREFIXES):
            if token.endswith("="):
                return False
            index += 1
            continue
        return False
    return saw_help


def main(argv: list[str] | None = None) -> int:
    gate_sock = os.environ.get("LOS_GATE_SOCK")
    if gate_sock:
        from learning_os.adapters.study_broker import dispatch_los_via_socket

        args_list = list(sys.argv[1:] if argv is None else argv)
        return dispatch_los_via_socket(gate_sock, args_list)

    args_list = list(sys.argv[1:] if argv is None else argv)
    if _help_invocation(args_list):
        sys.stdout.write(agent_help())
        return 0
    parser = invocation_parser(args_list)
    args = parser.parse_args() if argv is None else parser.parse_args(argv)
    from learning_os.adapters.cli_entry import run

    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
