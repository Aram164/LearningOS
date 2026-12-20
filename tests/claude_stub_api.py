"""A local stand-in for Anthropic's Messages API, for zero-credit runs of the real `claude` binary.

`claude` talks to it through ``ANTHROPIC_BASE_URL=http://127.0.0.1:<port>``. It plays a script of
assistant replies (tool calls, then the structured answer), so Claude Code's own sandbox runs the
scripted ``Bash`` commands for real. It keeps every request body (authorization headers dropped) so a
test can read the tools offered and the tool results. Nothing leaves the machine; no model runs.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class StubLog:
    def __init__(self, steps: list[dict[str, object]]) -> None:
        self.steps = list(steps)
        self.requests: list[dict[str, object]] = []
        #: Each Messages request's ``authorization`` header, kept apart from the bodies (#125).
        self.authorizations: list[str] = []
        self.lock = threading.Lock()

    def next_step(self) -> dict[str, object]:
        with self.lock:
            return self.steps.pop(0) if self.steps else {"text": "SCRIPT-EXHAUSTED"}

    def tool_results(self) -> dict[str, str]:
        """``tool_use_id`` -> the text Claude Code sent back for it (first occurrence)."""
        out: dict[str, str] = {}
        for request in self.requests:
            body = request.get("body")
            messages = body.get("messages", []) if isinstance(body, dict) else []
            for message in messages:
                content = message.get("content") if isinstance(message, dict) else None
                if not isinstance(content, list):
                    continue
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        raw = block.get("content")
                        text = raw if isinstance(raw, str) else " ".join(
                            part.get("text", "") for part in raw or [] if isinstance(part, dict))
                        out.setdefault(str(block.get("tool_use_id")), text)
        return out


def _sse(event: str, data: dict[str, object]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def _handler(log: StubLog) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        counter = 0

        def log_message(self, *_args: object) -> None:
            return

        def _json(self, code: int, body: dict[str, object]) -> None:
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            self._json(404, {"type": "error", "error": {"type": "not_found_error", "message": "stub"}})

        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("content-length", "0")))
            try:
                body = json.loads(raw)
            except ValueError:
                body = {}
            if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
                self._json(200, {"input_tokens": 100})
                return
            names = [tool.get("name") for tool in body.get("tools") or [] if isinstance(tool, dict)]
            main_loop = "Bash" in names or "StructuredOutput" in names
            step = log.next_step() if main_loop else {"text": "OK"}
            with log.lock:
                log.requests.append({"path": self.path, "main_loop": main_loop, "body": body})
                log.authorizations.append(self.headers.get("authorization") or "")
                Handler.counter += 1
                number = Handler.counter
            if "authentication_error" in step:
                self._json(401, {"type": "error", "error": {
                    "type": "authentication_error", "message": step["authentication_error"],
                }})
                return
            if "tool" in step:
                block: dict[str, object] = {"type": "tool_use", "id": f"toolu_stub{number:04d}",
                                            "name": step["tool"], "input": step.get("input", {})}
                stop = "tool_use"
            else:
                block = {"type": "text", "text": str(step.get("text", ""))}
                stop = "end_turn"
            message = {"id": f"msg_stub{number:04d}", "type": "message", "role": "assistant",
                       "model": body.get("model", "stub"), "content": [], "stop_reason": None,
                       "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 1}}
            if not body.get("stream"):
                self._json(200, message | {"content": [block], "stop_reason": stop})
                return
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            if block["type"] == "tool_use":
                start = dict(block, input={})
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            else:
                start = {"type": "text", "text": ""}
                delta = {"type": "text_delta", "text": block["text"]}
            self.wfile.write(b"".join((
                _sse("message_start", {"type": "message_start", "message": message}),
                _sse("content_block_start", {"type": "content_block_start", "index": 0, "content_block": start}),
                _sse("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}),
                _sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
                _sse("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop,
                                                                         "stop_sequence": None},
                                       "usage": {"output_tokens": 20}}),
                _sse("message_stop", {"type": "message_stop"}),
            )))

    return Handler


@contextmanager
def stub_messages_api(steps: list[dict[str, object]]) -> Iterator[tuple[int, StubLog]]:
    """Serve ``steps`` on 127.0.0.1; yields the port and the request log."""
    log = StubLog(steps)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(log))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], log
    finally:
        server.shutdown()
        server.server_close()
