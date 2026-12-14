"""Research observer's broker-internal ingress (R1-F01).

``StudyBroker(profile="research")`` invokes ``python -I -m learning_os.adapters.research_ingress``
for confined ``research-*`` operations rather than raw host CLI execution.

Reads one JSON request from a FIFO stdin pipe ``{"token", "argv", "stdin", "session_id"}``,
verifies ``hmac.compare_digest(token_digest(token), LOS_RESEARCH_INGRESS_SHA256)``,
and dispatches only registered ``research.*`` operations inside
``research_broker_context(session_id=...)``.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import secrets
import stat
import sys
from typing import cast

from learning_os.store.contracts.gateway import research_broker_context
from learning_os.store.materials.research_store import valid_session_id
from learning_os.store.strict_json import loads_strict

MODULE = "learning_os.adapters.research_ingress"
HANDSHAKE_ENV = "LOS_RESEARCH_INGRESS_SHA256"
ALLOWED_OPERATIONS = frozenset({
    "research.capture",
    "research.search",
    "research.context",
    "research.inspect",
    "research.recover",
})
MAX_REQUEST_BYTES = 8 * 1024 * 1024


def token_digest(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_handshake() -> tuple[str, str]:
    """Return a fresh one-time secret token and its digest for the child env."""
    token = secrets.token_hex(32)
    return token, token_digest(token)


def request_text(
    token: str,
    argv: list[str],
    stdin_text: str | None,
    *,
    session_id: str,
) -> str:
    """Serialize the exact FIFO request payload sent by StudyBroker."""
    return json.dumps({
        "token": token,
        "argv": list(argv),
        "stdin": stdin_text,
        "session_id": session_id,
    })


def _refuse(reason: str) -> int:
    print(f"research ingress: {reason}", file=sys.stderr)
    return 2


def _read_request() -> tuple[dict[str, object] | None, str | None]:
    try:
        mode = os.fstat(sys.stdin.fileno()).st_mode
    except (OSError, ValueError):
        return None, "stdin is not the study broker's pipe"
    if not stat.S_ISFIFO(mode):
        return None, "stdin is not the study broker's pipe"
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
        return None, "the request is larger than a research ingress request can be"
    try:
        request: object = loads_strict(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "the request is not JSON"
    if not isinstance(request, dict):
        return None, "the request is not a JSON object"
    return cast(dict[str, object], request), None


def _run_research_cli(
    argv: list[str],
    *,
    session_id: str,
    stdin_text: str | None,
) -> int:
    from learning_os.adapters.cli import invoke
    from learning_os.adapters.cli_entry import run
    from learning_os.adapters.cli_parser import build_parser

    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 2)
    if getattr(args, "func", None) is not invoke:
        return _refuse("research ingress accepts registered research operations only")
    operation = getattr(args, "_operation", None)
    if not isinstance(operation, str) or operation not in ALLOWED_OPERATIONS:
        return _refuse(f"operation {operation!r} is not admitted by research ingress")
    previous = sys.stdin
    sys.stdin = io.StringIO(stdin_text or "")
    try:
        with research_broker_context(session_id=session_id):
            return int(run(args))
    finally:
        sys.stdin = previous


def main() -> int:
    """Verify the broker handshake, then execute one research CLI operation."""
    expected = os.environ.pop(HANDSHAKE_ENV, None)
    if not expected:
        return _refuse(
            "only the study broker's research profile starts this ingress "
            "(`study_launch.py --profile research`)"
        )
    request, problem = _read_request()
    if problem is not None:
        return _refuse(problem)
    assert request is not None
    token = request.get("token")
    if not isinstance(token, str) or not hmac.compare_digest(token_digest(token), expected):
        return _refuse("the handshake does not match this research session")
    session_id = request.get("session_id")
    if not valid_session_id(session_id):
        return _refuse("research ingress requires a valid host session_id")
    argv = request.get("argv")
    stdin_text = request.get("stdin")
    if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
        return _refuse("argv must be a list of strings")
    if stdin_text is not None and not isinstance(stdin_text, str):
        return _refuse("stdin must be text")
    return _run_research_cli(
        argv,
        session_id=cast(str, session_id),
        stdin_text=stdin_text,
    )


if __name__ == "__main__":
    raise SystemExit(main())
