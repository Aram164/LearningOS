"""Thin AF_UNIX socket transport client for confined ``LOS_GATE_SOCK`` calls.

On ordinary confined CLI requests (``capabilities``, ``card-read``,
``material-search``, ``status``, etc.), this module imports only the Python
standard library, :mod:`learning_os.adapters.broker_protocol`, and
:mod:`learning_os.store.strict_json`. Server-side broker machinery,
``argparse``, ``cli_parser``, and ``study_fence`` are imported lazily only when
stdin forwarding (``capability`` / ``research-capture``) or ``--report-out``
local output writing is actually needed.
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import socket
import sys
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from learning_os.adapters.broker_protocol import (
    DEFAULT_CLIENT_DEADLINE_S,
    DEFAULT_MAX_RESPONSE_BYTES,
    GATE_SOCK_ENV,
)
from learning_os.store.strict_json import loads_strict

if TYPE_CHECKING:
    import argparse

__all__ = [
    "GATE_SOCK_ENV",
    "client_needs_parser",
    "dispatch_los_via_socket",
    "find_subcommand",
    "parse_quiet",
    "send_broker_request",
]


def _top_level_option_action(
    token: str, parser: argparse.ArgumentParser,
) -> argparse.Action | None:
    head = token.partition("=")[0]
    action = parser._option_string_actions.get(head)
    if action is not None:
        return action
    if head.startswith("--"):
        matches = [
            act
            for opt, act in parser._option_string_actions.items()
            if opt.startswith(head)
        ]
        unique = {id(act): act for act in matches}
        if len(unique) == 1:
            return next(iter(unique.values()))
    return None


def find_subcommand(
    argv: list[str], parser: argparse.ArgumentParser,
) -> tuple[int | None, str | None]:
    """Locate the first non-option subcommand token using ``parser``'s top-level options."""
    idx = 0
    while idx < len(argv):
        token = argv[idx]
        if token == "--":
            return None, None
        if token.startswith("-"):
            if "=" in token:
                idx += 1
                continue
            action = _top_level_option_action(token, parser)
            if action is not None and action.nargs != 0:
                idx += 2
                continue
            idx += 1
            continue
        return idx, token
    return None, None


def parse_quiet(
    parser: argparse.ArgumentParser, argv: list[str],
) -> tuple[argparse.Namespace | None, int | None, str, str]:
    """Parse ``argv`` with ``parser`` while capturing stdout/stderr and ``SystemExit``."""
    cap_out, cap_err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(cap_out), contextlib.redirect_stderr(cap_err):
        try:
            ns = parser.parse_args(argv)
            return ns, None, cap_out.getvalue(), cap_err.getvalue()
        except SystemExit as exc:
            raw_code = exc.code
            code = raw_code if isinstance(raw_code, int) else 2
            return None, code, cap_out.getvalue(), cap_err.getvalue()


def send_broker_request(
    sock_path: str,
    payload: dict[str, object],
    *,
    deadline_s: float = DEFAULT_CLIENT_DEADLINE_S,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
) -> dict[str, object]:
    """Send one newline-delimited JSON RPC request over LOS_GATE_SOCK.

    Two independent bounds: a monotonic deadline covers connect, send
    and receive (a timeout is an ``OSError`` every caller already fails
    closed on — it proves nothing about the server side, so request
    identity and recovery semantics are unchanged), and a maximum
    response size caps accumulation before a complete newline-delimited
    answer arrives.
    """
    wire = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    deadline = time.monotonic() + deadline_s
    total = 0
    chunks: list[bytes] = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("deadline already exceeded")
            sock.settimeout(remaining)
            sock.connect(sock_path)
            sock.sendall(wire)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"no complete response within {deadline_s:g}s"
                    )
                sock.settimeout(min(remaining, 0.25))
                try:
                    data = sock.recv(65536)
                except TimeoutError:
                    continue
                if not data:
                    break
                nl = data.find(b"\n")
                if nl != -1:
                    part = data[:nl]
                    if total + len(part) > max_response_bytes:
                        raise ValueError(
                            "study broker: response exceeds max size "
                            f"({max_response_bytes} bytes)"
                        )
                    chunks.append(part)
                    break
                total += len(data)
                if total > max_response_bytes:
                    raise ValueError(
                        "study broker: response exceeds max size "
                        f"({max_response_bytes} bytes)"
                    )
                chunks.append(data)
        except TimeoutError as exc:
            raise OSError(
                errno.ETIMEDOUT,
                f"study broker: {exc} (the request may still have committed; "
                "reconcile via request identity, never assume non-commit)",
            ) from exc
    raw = b"".join(chunks).decode("utf-8", errors="strict")
    decoded = loads_strict(raw)
    if not isinstance(decoded, dict):
        raise ValueError("study broker returned a non-object response")
    return {str(k): v for k, v in decoded.items()}


def client_needs_parser(argv: Sequence[str]) -> bool:
    """Return True iff the confined client shim needs argparse before socket RPC.

    Only ``capability`` / ``research-capture`` (for ``-`` stdin forwarding) and
    ``--report-out`` (and any unambiguous prefix abbreviation thereof) require
    client-side argument extraction; host ``StudyBroker`` performs authoritative
    parsing for every request. Scanning stops at the literal ``--`` terminator.
    """
    for token in argv:
        if token == "--":
            return False
        if token in ("capability", "research-capture"):
            return True
        head = token.partition("=")[0]
        if head.startswith("--repo") and "--report-out".startswith(head):
            return True
    return False


def dispatch_los_via_socket(
    sock_path: str,
    argv: list[str],
    *,
    send_request: Callable[[str, dict[str, object]], dict[str, object]] | None = None,
) -> int:
    """Client shim for ``tools/los.py`` when ``LOS_GATE_SOCK`` is set."""
    stdin_text: str | None = None
    report_out_target: object = None
    if client_needs_parser(argv):
        from learning_os.adapters import cli_parser

        parser = cli_parser.build_parser()
        _idx, subcmd = find_subcommand(argv, parser)
        ns, _code, _, _ = parse_quiet(parser, argv)
        report_out_target = (
            getattr(ns, "report_out", None) if ns is not None else None
        )
        if subcmd == "capability" and ns is not None:
            if getattr(ns, "payload_file", None) == "-":
                stdin_text = sys.stdin.read()
        elif subcmd == "research-capture" and ns is not None:
            if getattr(ns, "record_json", None) == "-":
                stdin_text = sys.stdin.read()
    sender = send_broker_request if send_request is None else send_request
    try:
        resp = sender(
            sock_path,
            {
                "tool": "los",
                "argv": argv,
                "cwd": os.getcwd(),
                "stdin_text": stdin_text,
            },
        )
    except (OSError, ValueError) as exc:
        print(f"los: study broker unavailable ({exc}); failing closed", file=sys.stderr)
        return 2
    report_out_text = resp.get("report_out_text")
    if isinstance(report_out_text, str):
        if not isinstance(report_out_target, str) or not report_out_target:
            print(
                "los: broker returned report output without a --report-out target",
                file=sys.stderr,
            )
            return 2
        from learning_os.store.study_fence import write_local_output_file

        try:
            write_local_output_file(report_out_target, report_out_text, exclusive=True)
        except OSError as exc:
            print(
                f"los: cannot write --report-out {report_out_target}: {exc}",
                file=sys.stderr,
            )
            return 2
    out = resp.get("stdout")
    err = resp.get("stderr")
    if isinstance(out, str) and out:
        sys.stdout.write(out)
    if isinstance(err, str) and err:
        sys.stderr.write(err)
    code_val = resp.get("exit_code")
    return int(code_val) if isinstance(code_val, int) else 2
