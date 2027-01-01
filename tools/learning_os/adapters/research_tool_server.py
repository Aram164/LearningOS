"""Minimal stdio MCP server exposing the managed ``material_span`` operation.

Read-only adapter for the Managed Research Executor. It speaks newline-delimited
JSON-RPC 2.0 over stdin/stdout (the MCP stdio transport) without a third-party
dependency. By default it exposes only ``material_span``. Study chat also enables
the separate page_card operation. The server runs each material_span
call through :class:`learning_os.adapters.research_executor.ResearchExecutor`.

Concurrent ``tools/call`` requests are accepted and answered independently while
sharing one bounded execution budget. A tool result is written only once the
managed execution has a terminal outcome; there is no session handle for the
model to poll, store or lose.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import select
import signal
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import IO

from learning_os.adapters.research_executor import (
    DEFAULT_MAX_CONCURRENT,
    DEFAULT_MAX_STDERR,
    DEFAULT_MAX_STDOUT,
    DEFAULT_TIMEOUT_S,
    ExecutionBudget,
    ExecutionLimits,
    ExecutionOutcome,
    FailureKind,
    OutcomeState,
    ResearchExecutor,
)
from learning_os.store.contracts.json_schema import validate_contract
from learning_os.store.strict_json import StrictJSONError, loads_strict

SERVER_NAME = "learningos-research-tool"
SERVER_VERSION = "0.1.0"
RESPONSE_FORMAT_LEGACY = "legacy"
RESPONSE_FORMAT_EVIDENCE_V1 = "evidence-v1"
RESPONSE_FORMATS = (RESPONSE_FORMAT_LEGACY, RESPONSE_FORMAT_EVIDENCE_V1)
DEFAULT_RESPONSE_FORMAT = RESPONSE_FORMAT_LEGACY
SUPPORTED_PROTOCOL_VERSIONS = frozenset({
    "2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25",
})
FALLBACK_PROTOCOL_VERSION = "2025-06-18"
TOOL_NAME = "material_span"
MAX_MESSAGE_BYTES = 1024 * 1024
#: Default cap on queued + running tool calls, bounding worker threads beyond
#: the executor's active-process budget. 64 holds the 52-operation workload
#: without refusal at the default concurrency of 8.
DEFAULT_MAX_PENDING = 64
#: Wall-clock budget for the server's final cancel-and-join sequence.
DEFAULT_SHUTDOWN_DEADLINE_S = 10.0

TOOL_DESCRIPTION = (
    "Extract verified PDF page excerpts from one registered LearningOS material "
    "(the read-only material.span capability). The call blocks until the complete "
    "result or an explicit failure is available; there is no session to poll and "
    "no shell command to write. Returns JSON: state completed with result "
    "(material-span-compact-v1 unless compact=false), or state failed/cancelled "
    "with failure, reason and bounded diagnostics. Supply place, material + pages, "
    "or unit + route. With picture=true and one FILE:PAGE the answer is the page itself "
    "as an image."
)

EVIDENCE_V1_TOOL_DESCRIPTION = (
    "Extract verified PDF page excerpts from one registered LearningOS material "
    "(the read-only material.span capability). The call blocks until the complete "
    "result or an explicit failure is available; there is no session to poll and "
    "no shell command to write. Returns one JSON text item with format "
    "\"evidence-v1\": state completed carries exactly format, state and result "
    "(material-span-compact-v1 unless compact=false); state failed or cancelled "
    "carries exactly format, state, failure and reason (a bounded machine reason "
    "string or null). Supply place, material + pages, or unit + route. With picture=true "
    "and one FILE:PAGE the answer is the page itself as an image instead."
)

TOOL_DESCRIPTIONS = {
    RESPONSE_FORMAT_LEGACY: TOOL_DESCRIPTION,
    RESPONSE_FORMAT_EVIDENCE_V1: EVIDENCE_V1_TOOL_DESCRIPTION,
}

TOOL_INPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "place": {
            "type": "string",
            "description": (
                "Short page handle (FILE:PAGE or FILE:PAGE-PAGE from inspect/material-search) "
                "or exact route ID, instead of material + pages or unit + route."
            ),
        },
        "material": {
            "type": "string",
            "description": (
                "PDF path relative to the materials root, exactly as a material-search "
                "hit's material_reference names it (for example papers/foo.pdf or "
                "_unsorted/foo.pdf). Use this form with pages instead of unit + route."
            ),
        },
        "unit": {
            "type": "string",
            "description": "Unit id of the route form; requires route and omits material.",
        },
        "route": {
            "type": "string",
            "description": "Exact route id of the route form; requires unit and omits material.",
        },
        "pages": {
            "type": "string",
            "description": (
                'Page selection in the locator house style, e.g. "pdf p. 14" or '
                '"pdf pp. 3-5". Required with material; optional with unit + route.'
            ),
        },
        "file_sha256": {
            "type": "string",
            "description": (
                "Optional sha256:<64 hex> digest from a search hit; the read refuses "
                "if the opened file's bytes no longer match."
            ),
        },
        "compact": {
            "type": "boolean",
            "default": True,
            "description": "Return the compact evidence-reading projection (default true).",
        },
        "picture": {
            "type": "boolean",
            "default": False,
            "description": (
                "True where a reply says `material-span FILE:PAGE --picture`: the page as an image, "
                "for a scan, a figure or a formula its text lost. Needs place = FILE:PAGE. It "
                "delivers no text, so quote only what a text read shows."
            ),
        },
    },
    "additionalProperties": False,
}


class _SignalShutdown(BaseException):
    """Raised in the main thread so ``serve``'s finally block cancels children."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"signal {signum}")
        self.signum = signum


def _jsonrpc_result(request_id: object, result: dict[str, object]) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _jsonrpc_error(
    request_id: object,
    code: int,
    message: str,
) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class EvidenceRenderError(ValueError):
    """An outcome cannot be rendered as evidence-v1 without inventing or leaking data."""


# Only machine reasons from the executor belong on the evidence channel.
# Unknown request keys can contain arbitrary caller-controlled text.
_EVIDENCE_REASONS: dict[FailureKind, frozenset[str]] = {
    FailureKind.INVALID_REQUEST: frozenset({
        "request:not_an_object", "compact:not_a_boolean", "file_sha256:invalid_digest",
        "material:conflicting_form", "material:not_relative_materials_path",
        "pages:required_with_material", "pages:conflicting_form",
        "place:conflicting_form", "place:invalid_format",
        "unit:required", "route:required",
        "picture:not_a_boolean", "picture:needs_one_page",
    }) | frozenset(
        f"{field}:{reason}"
        for field in ("place", "material", "pages", "unit", "route", "file_sha256")
        for reason in ("not_a_string", "empty_or_too_long", "control_character", "leading_dash")
    ),
    FailureKind.SPAWN_FAILED: frozenset({"oserror"}),
    FailureKind.OUTPUT_LIMIT: frozenset({"stdout", "stderr"}),
    FailureKind.MALFORMED_RESULT: frozenset({"json", "not_an_object", "picture"}),
    FailureKind.CONTRACT_MISMATCH: frozenset({
        "material-span.schema.json", "material-span-compact.schema.json",
    }),
    FailureKind.UNCERTAIN_TERMINATION: frozenset({"cleanup"}),
    FailureKind.CANCELLED: frozenset({"queued"}),
}


def _evidence_reason(failure: FailureKind, reason: str | None) -> str | None:
    if reason is None:
        return None
    if failure is FailureKind.INVALID_REQUEST and reason.endswith(":unknown_field"):
        return "request:unknown_field"
    if len(reason) > 64 or reason not in _EVIDENCE_REASONS.get(failure, frozenset()):
        raise EvidenceRenderError("unexpected failure reason")
    return reason


def render_evidence_v1(outcome: ExecutionOutcome) -> tuple[dict[str, object], bool]:
    """Render one terminal outcome as ``(model-visible payload, isError)``.

    Pure and explicit: only the evidence-v1 contract fields are selected. The
    completed result object is preserved exactly. An impossible outcome raises
    :class:`EvidenceRenderError` so the caller fails closed on its existing
    JSON-RPC internal-error path.
    """
    state = outcome.state
    if not isinstance(state, OutcomeState):
        raise EvidenceRenderError("unrecognized outcome state")
    if outcome.reason is not None and not isinstance(outcome.reason, str):
        raise EvidenceRenderError("reason must be a string or null")
    if state is OutcomeState.COMPLETED:
        if (
            outcome.failure is not None
            or outcome.reason is not None
            or outcome.cleanup_ok is not True
            or type(outcome.exit_code) is not int
            or outcome.exit_code != 0
            or not isinstance(outcome.result, dict)
        ):
            raise EvidenceRenderError("completed outcome violates evidence-v1 invariants")
        return (
            {
                "format": RESPONSE_FORMAT_EVIDENCE_V1,
                "state": state.value,
                "result": outcome.result,
            },
            False,
        )
    failure = outcome.failure
    if not isinstance(failure, FailureKind):
        raise EvidenceRenderError("failed or cancelled outcome lacks a typed failure")
    if outcome.result is not None:
        raise EvidenceRenderError("failed or cancelled outcome must not carry a result")
    if state is OutcomeState.CANCELLED:
        if failure is not FailureKind.CANCELLED or outcome.cleanup_ok is not True:
            raise EvidenceRenderError("cancelled outcome violates evidence-v1 invariants")
    elif state is OutcomeState.FAILED:
        if failure is FailureKind.CANCELLED:
            raise EvidenceRenderError("failed outcome carries a cancelled failure")
        if outcome.cleanup_ok is not True and failure is not FailureKind.UNCERTAIN_TERMINATION:
            raise EvidenceRenderError("unconfirmed cleanup requires uncertain_termination")
    else:
        raise EvidenceRenderError("unrecognized outcome state")
    return (
        {
            "format": RESPONSE_FORMAT_EVIDENCE_V1,
            "state": state.value,
            "failure": failure.value,
            "reason": _evidence_reason(failure, outcome.reason),
        },
        True,
    )


PAGE_CARD_TOOL = {
    "name": "page_card",
    "description": "Keep a private reading of one PDF page. Inspect the picture first. Use the exact FILE:PAGE.",
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["page", "says"],
        "properties": {
            "page": {"type": "string", "pattern": "^[0-9a-f]{12}:[1-9][0-9]{0,4}$"},
            "says": {"type": "string", "minLength": 1, "maxLength": 12000},
        },
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
}


def page_card_reply(root: Path, arguments: object) -> dict[str, object]:
    """Both typed study chats use the registered CLI operation and its lock."""
    import re

    from learning_os.app.pipeline import run_cli

    error = True
    message = "Use page (FILE:PAGE) and says (1–12000 characters from the picture)."
    if isinstance(arguments, dict) and set(arguments) == {"page", "says"}:
        page, says = arguments["page"], arguments["says"]
        if (isinstance(page, str) and re.fullmatch(r"[a-f0-9]{12}:[1-9][0-9]{0,4}", page)
                and isinstance(says, str) and 0 < len(says.strip()) <= 12_000 and len(says) <= 12_000):
            result = run_cli(root, "material.page.card", argparse.Namespace(page=page, says=says, json=True))
            error = not result.ok
            message = "Page card was not saved. Check the page handle and store." if error else result.stdout.strip()
    return {"content": [{"type": "text", "text": message}], "isError": error}


class ResearchToolServer:
    """One connection: read requests, run tool calls concurrently, answer each."""

    def __init__(
        self,
        executor: ResearchExecutor,
        *,
        input_stream: IO[bytes],
        output_stream: IO[bytes],
        max_pending: int | None = None,
        shutdown_deadline_s: float = DEFAULT_SHUTDOWN_DEADLINE_S,
        page_cards: bool = False,
        response_format: str = DEFAULT_RESPONSE_FORMAT,
    ) -> None:
        if max_pending is not None and (type(max_pending) is not int or max_pending < 1):
            raise ValueError("max_pending must be a positive integer")
        if not math.isfinite(shutdown_deadline_s) or shutdown_deadline_s <= 0:
            raise ValueError("shutdown_deadline_s must be finite and positive")
        if response_format not in RESPONSE_FORMATS:
            raise ValueError(
                f"response_format must be one of: {', '.join(RESPONSE_FORMATS)}"
            )
        self.executor = executor
        self.page_cards = page_cards
        self._input = input_stream
        self._output = output_stream
        self.response_format = response_format
        self.tool_description = TOOL_DESCRIPTIONS[response_format]
        self._max_pending = (
            max(DEFAULT_MAX_PENDING, executor.budget.max_concurrent)
            if max_pending is None
            else max_pending
        )
        self._shutdown_deadline_s = shutdown_deadline_s
        self._write_lock = threading.Lock()
        self._workers_lock = threading.Lock()
        self._workers: set[threading.Thread] = set()
        self._pending_lock = threading.Lock()
        self._pending: dict[object, threading.Event] = {}
        self._shutdown = threading.Event()

        self._output_failed = False
        self._incoming = bytearray()

    def _readline(self, limit: int) -> bytes:
        if self._input is not getattr(sys.stdin, "buffer", None):
            return self._input.readline(limit)
        # A writer can fail while stdin is idle, even halfway through a frame.
        fd = self._input.fileno()
        while not self._shutdown.is_set():
            end = self._incoming.find(b"\n", 0, limit) + 1
            if end or len(self._incoming) >= limit:
                break
            if not select.select([fd], [], [], min(0.1, self._shutdown_deadline_s / 10))[0]:
                continue
            block = os.read(fd, 65536)
            if not block:
                break
            self._incoming.extend(block)
        else:
            return b""
        size = end or min(limit, len(self._incoming))
        line = bytes(self._incoming[:size])
        del self._incoming[:size]
        return line

    def _send(self, message: dict[str, object]) -> None:
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        data = line.encode("utf-8")
        with self._write_lock:
            if self._output_failed:
                return
            try:
                if self._output is not getattr(sys.stdout, "buffer", None):
                    self._output.write(data)
                    self._output.flush()
                    return
                # No worker may hold the interpreter's buffered stdout lock at exit.
                fd = self._output.fileno()
                os.set_blocking(fd, False)
                deadline = time.monotonic() + min(2.0, self._shutdown_deadline_s / 4)
                pending = memoryview(data)
                while pending:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                        raise TimeoutError("research client stopped reading")
                    try:
                        count = os.write(fd, pending)
                    except BlockingIOError:
                        continue
                    if not count:
                        raise BrokenPipeError
                    pending = pending[count:]
            except OSError:
                # After a partial frame the connection cannot carry another reply.
                self._output_failed = True
                self._shutdown.set()

    def _cancel(self, request_id: object) -> None:
        if request_id is not None and (
            isinstance(request_id, bool) or not isinstance(request_id, (str, int))
        ):
            return
        with self._pending_lock:
            event = self._pending.get(request_id)
        if event is not None:
            event.set()

    def _start_tool_call(self, request_id: object, arguments: dict[str, object], *, save: bool = False) -> None:
        cancel_event = threading.Event()
        with self._pending_lock:
            if request_id in self._pending:
                refusal = "duplicate live request id"
            elif len(self._pending) >= self._max_pending:
                refusal = "server busy: pending tool-call limit reached"
            else:
                refusal = None
                self._pending[request_id] = cancel_event
        if refusal == "duplicate live request id":
            self._send(_jsonrpc_error(request_id, -32600, refusal))
            return
        if refusal is not None:
            self._send(_jsonrpc_error(request_id, -32000, refusal))
            return

        def run() -> None:
            try:
                if self._shutdown.is_set():
                    cancel_event.set()
                if save:
                    if not cancel_event.is_set():
                        self._send(_jsonrpc_result(request_id, page_card_reply(self.executor.data_root, arguments)))
                    return
                outcome = self.executor.execute(arguments, cancel_event=cancel_event)
                picture = (outcome.result or {}).get("picture")
                if picture is not None:
                    self._send(_jsonrpc_result(request_id, {
                        "content": [{"type": "image", "mimeType": "image/jpeg", "data": picture}],
                        "isError": False,
                    }))
                    return
                if self.response_format == RESPONSE_FORMAT_EVIDENCE_V1:
                    payload_dict, is_error = render_evidence_v1(outcome)
                    validate_contract(
                        self.executor.core_root, "research-evidence-v1.schema.json", payload_dict
                    )
                else:
                    payload_dict = outcome.to_dict()
                    is_error = outcome.state is not OutcomeState.COMPLETED
                payload = json.dumps(payload_dict, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                result: dict[str, object] = {
                    "content": [{"type": "text", "text": payload}],
                    "isError": is_error,
                }
                self._send(_jsonrpc_result(request_id, result))
            except Exception:  # noqa: BLE001 - a failed tool call must still answer its request
                self._send(_jsonrpc_error(request_id, -32603, "internal error"))
            finally:
                with self._pending_lock:
                    if self._pending.get(request_id) is cancel_event:
                        self._pending.pop(request_id, None)
                with self._workers_lock:
                    self._workers.discard(threading.current_thread())

        worker = threading.Thread(target=run, name=f"tool-call-{request_id}", daemon=True)
        with self._workers_lock:
            self._workers.add(worker)
        try:
            worker.start()
        except RuntimeError:
            with self._pending_lock:
                if self._pending.get(request_id) is cancel_event:
                    self._pending.pop(request_id, None)
            with self._workers_lock:
                self._workers.discard(worker)
            self._send(_jsonrpc_error(request_id, -32603, "internal error"))

    def _handle(self, frame: object) -> None:
        if not isinstance(frame, dict):
            self._send(_jsonrpc_error(None, -32600, "invalid request"))
            return
        method = frame.get("method")
        if not isinstance(method, str):
            # A client response to a server request (never sent here) or garbage.
            return
        request_id = frame.get("id")
        is_notification = "id" not in frame
        if not is_notification and request_id is not None and (
            isinstance(request_id, bool) or not isinstance(request_id, (str, int))
        ):
            self._send(_jsonrpc_error(None, -32600, "invalid request id"))
            return
        if frame.get("jsonrpc") != "2.0":
            response_id = None if is_notification else request_id
            self._send(_jsonrpc_error(response_id, -32600, "invalid jsonrpc version"))
            return
        params = frame.get("params")
        if method == "notifications/cancelled":
            if isinstance(params, dict):
                self._cancel(params.get("requestId"))
            return
        if is_notification:
            return
        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            negotiated = (
                requested
                if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS
                else FALLBACK_PROTOCOL_VERSION
            )
            self._send(_jsonrpc_result(request_id, {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": self.tool_description,
            }))
            return
        if method == "ping":
            self._send(_jsonrpc_result(request_id, {}))
            return
        if method == "tools/list":
            self._send(_jsonrpc_result(request_id, {
                "tools": [{
                    "name": TOOL_NAME,
                    "description": self.tool_description,
                    "inputSchema": TOOL_INPUT_SCHEMA,
                    "annotations": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "openWorldHint": False,
                    },
                }] + ([PAGE_CARD_TOOL] if self.page_cards else []),
            }))
            return
        if method == "tools/call":
            save = self.page_cards and isinstance(params, dict) and params.get("name") == "page_card"
            if not isinstance(params, dict) or (not save and params.get("name") != TOOL_NAME):
                self._send(_jsonrpc_error(request_id, -32602, "unknown tool"))
                return
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                self._send(_jsonrpc_error(request_id, -32602, "arguments must be an object"))
                return
            self._start_tool_call(request_id, arguments, save=save)
            return
        self._send(_jsonrpc_error(request_id, -32601, "method not found"))

    def serve(self) -> int:
        """Read until EOF, then cancel and reap every outstanding call.

        The finalizer has one overall deadline: it cancels all active process
        groups (in parallel inside the executor), joins every worker against the
        shared deadline, and reports exit 1 if a worker could not be reaped.
        """
        incomplete = False
        try:
            while not self._shutdown.is_set():
                line = self._readline(MAX_MESSAGE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_MESSAGE_BYTES:
                    # Discard the remainder of the oversized line so its tail is
                    # never parsed as a fresh JSON-RPC message.
                    while not self._shutdown.is_set() and line and not line.endswith(b"\n"):
                        line = self._readline(MAX_MESSAGE_BYTES + 1)
                    self._send(_jsonrpc_error(None, -32600, "message too large"))
                    continue
                if not line.strip():
                    continue
                try:
                    message = loads_strict(line)
                except StrictJSONError:
                    self._send(_jsonrpc_error(None, -32700, "parse error"))
                    continue
                self._handle(message)
        finally:
            deadline = time.monotonic() + self._shutdown_deadline_s
            self._shutdown.set()
            with self._pending_lock:
                pending = list(self._pending.values())
            for event in pending:
                event.set()
            cancel_incomplete = not self.executor.cancel_all(
                deadline_s=max(0.0, deadline - time.monotonic())
            )
            with self._workers_lock:
                workers = [worker for worker in self._workers if worker.ident is not None]
            for worker in workers:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                worker.join(timeout=remaining)
            incomplete = cancel_incomplete or any(worker.is_alive() for worker in workers)
        return 1 if incomplete or self._output_failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="research_tool_server",
        description=__doc__,
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="LearningOS repository root to read (default: the Core checkout holding this module).",
    )
    parser.add_argument(
        "--core-root",
        type=Path,
        default=None,
        help="Checkout whose tools/los.py and schemas are used (default: derived from this module).",
    )
    parser.add_argument(
        "--max-concurrent", type=int, default=DEFAULT_MAX_CONCURRENT,
        help=f"Active managed-process budget shared by all calls (default {DEFAULT_MAX_CONCURRENT}).",
    )
    parser.add_argument(
        "--max-pending", type=int, default=None,
        help=(
            "Cap on queued plus running tool calls, bounding worker threads "
            f"(default max({DEFAULT_MAX_PENDING}, --max-concurrent))."
        ),
    )
    parser.add_argument(
        "--timeout-s",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Per-call queue and child deadline in seconds (default {DEFAULT_TIMEOUT_S:g}).",
    )
    parser.add_argument(
        "--max-stdout", type=int, default=DEFAULT_MAX_STDOUT,
        help=f"Per-call stdout byte budget (default {DEFAULT_MAX_STDOUT}).",
    )
    parser.add_argument(
        "--max-stderr", type=int, default=DEFAULT_MAX_STDERR,
        help=f"Per-call stderr byte budget (default {DEFAULT_MAX_STDERR}).",
    )
    parser.add_argument(
        "--response-format",
        choices=RESPONSE_FORMATS,
        default=DEFAULT_RESPONSE_FORMAT,
        help=(
            "Model-visible tool response format selected at startup "
            f"(default {DEFAULT_RESPONSE_FORMAT})."
        ),
    )
    parser.add_argument("--page-cards", action="store_true", help="Enable the private study chat page tool.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    core_root = args.core_root if args.core_root is not None else Path(__file__).resolve().parents[3]
    data_root = args.root if args.root is not None else core_root
    try:
        limits = ExecutionLimits(
            timeout_s=args.timeout_s,
            max_stdout=args.max_stdout,
            max_stderr=args.max_stderr,
        )
        budget = ExecutionBudget(args.max_concurrent)
        max_pending = (
            max(DEFAULT_MAX_PENDING, args.max_concurrent)
            if args.max_pending is None
            else args.max_pending
        )
        if max_pending < 1:
            raise ValueError("max_pending must be a positive integer")
    except ValueError as exc:
        parser.error(str(exc))
    executor = ResearchExecutor(
        data_root,
        core_root=core_root,
        limits=limits,
        budget=budget,
        env=dict(os.environ, LOS_PAGE_READINGS="1" if args.page_cards else "0"),
    )
    server = ResearchToolServer(
        executor,
        input_stream=sys.stdin.buffer,
        output_stream=sys.stdout.buffer,
        max_pending=max_pending,
        response_format=args.response_format,
        page_cards=args.page_cards,
    )
    handled = False

    def _on_signal(signum: int, _frame: object) -> None:
        nonlocal handled
        if handled or server._shutdown.is_set():
            return
        handled = True
        server._shutdown.set()
        raise _SignalShutdown(signum)

    previous_term = None
    previous_int = None
    term_installed = False
    int_installed = False
    try:
        try:
            previous_term = signal.signal(signal.SIGTERM, _on_signal)
            term_installed = True
        except ValueError:
            pass
        try:
            previous_int = signal.signal(signal.SIGINT, _on_signal)
            int_installed = True
        except ValueError:
            pass
        return server.serve()
    except _SignalShutdown as exc:
        return 128 + exc.signum
    finally:
        if term_installed:
            signal.signal(signal.SIGTERM, previous_term)
        if int_installed:
            signal.signal(signal.SIGINT, previous_int)


if __name__ == "__main__":
    raise SystemExit(main())
