"""Minimal stdio MCP server for the managed material_span tool."""

from __future__ import annotations

import base64
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml
from repo_builders import (
    _add_material_overview,
    add_curriculum,
    write_minimal_pdf,
    write_yaml,
)

from learning_os.adapters.research_executor import (
    ExecutionBudget,
    ExecutionLimits,
    ExecutionOutcome,
    FailureKind,
    MaterialSpanRequest,
    OutcomeState,
    ResearchExecutor,
)
from learning_os.adapters.research_tool_server import (
    DEFAULT_RESPONSE_FORMAT,
    EVIDENCE_V1_TOOL_DESCRIPTION,
    MAX_MESSAGE_BYTES,
    RESPONSE_FORMAT_EVIDENCE_V1,
    RESPONSE_FORMAT_LEGACY,
    RESPONSE_FORMATS,
    TOOL_DESCRIPTION,
    EvidenceRenderError,
    ResearchToolServer,
    build_parser,
    main,
    render_evidence_v1,
)
from learning_os.domain.material_refs import unit_routes
from learning_os.store.loader import load_repo

REPO_ROOT = Path(__file__).resolve().parent.parent
VALID_COMPACT = {
    "schema_version": 1,
    "snapshot_id": "sha256:" + "a" * 64,
    "contract": "material-span-compact-v1",
    "unit_id": None,
    "module_id": None,
    "route_id": None,
    "source_id": None,
    "material": "x.pdf",
    "locator": None,
    "url": None,
    "availability": "local-observed",
    "next_action": None,
    "spans": [
        {
            "material": "x.pdf",
            "format": "pdf",
            "file_sha256": "sha256:" + "b" * 64,
            "extraction": "complete",
            "pages": [1],
            "page_total": 3,
        }
    ],
}


def _write_fake_cli(tmp_path: Path) -> Path:
    script = tmp_path / "fake_los.py"
    script.write_text(
        "import json, sys, time\n"
        f"VALID = {VALID_COMPACT!r}\n"
        "mode = sys.argv[1]\n"
        "if mode == 'bounded':\n"
        "    time.sleep(0.20)\n"
        "    sys.stdout.write(json.dumps(VALID))\n"
        "elif mode == 'ok':\n"
        "    sys.stdout.write(json.dumps(VALID))\n"
        "elif mode == 'nonzero':\n"
        "    sys.stderr.write('no span\\n'); raise SystemExit(3)\n"
        "elif mode == 'slow':\n"
        "    open(sys.argv[2], 'w').write(str(__import__('os').getpid()))\n"
        "    time.sleep(60)\n"
        "else:\n"
        "    raise SystemExit('unknown mode')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    return script


class _ScriptedExecutor(ResearchExecutor):
    def __init__(
        self,
        tmp_path: Path,
        *,
        extra_args: list[str] | None = None,
        **kwargs: object,
    ) -> None:
        self._script = _write_fake_cli(tmp_path)
        self._extra_args = extra_args or []
        super().__init__(
            tmp_path / "unused-data-root",
            core_root=REPO_ROOT,
            python=Path(sys.executable),
            **kwargs,  # type: ignore[arg-type]
        )

    def build_argv(self, request: MaterialSpanRequest) -> list[str]:
        return [
            str(self.python),
            "-I",
            str(self._script),
            {"pdf pp. 1-1": "bounded", "pdf p. 1": "ok"}.get(request.pages, request.pages or "ok"),
            *self._extra_args,
        ]


class _ChannelInput:
    """A byte input stream fed message by message, with a blocking readline."""

    def __init__(self) -> None:
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._buffer = b""

    def feed(self, data: bytes) -> None:
        self._queue.put(data)

    def send(self, message: dict[str, object]) -> None:
        self.feed(json.dumps(message).encode("utf-8") + b"\n")

    def send_raw(self, data: bytes) -> None:
        self.feed(data)

    def close(self) -> None:
        self._queue.put(None)

    def readline(self, limit: int = -1) -> bytes:
        while True:
            newline = self._buffer.find(b"\n")
            if newline != -1:
                cut = newline + 1
                if limit >= 0 and cut > limit:
                    cut = limit
                line, self._buffer = self._buffer[:cut], self._buffer[cut:]
                return line
            if limit >= 0 and len(self._buffer) >= limit:
                line, self._buffer = self._buffer[:limit], self._buffer[limit:]
                return line
            chunk = self._queue.get()
            if chunk is None:
                line, self._buffer = self._buffer, b""
                return line
            self._buffer += chunk


class _CaptureOutput:
    """A byte output stream that splits and records JSON-RPC messages."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._buffer = b""
        self._messages: list[dict[str, object]] = []

    def write(self, data: bytes) -> int:
        with self._condition:
            self._buffer += data
            while b"\n" in self._buffer:
                line, self._buffer = self._buffer.split(b"\n", 1)
                self._messages.append(json.loads(line))
            self._condition.notify_all()
        return len(data)

    def flush(self) -> None:
        pass

    @property
    def messages(self) -> list[dict[str, object]]:
        with self._condition:
            return list(self._messages)

    def wait_for_count(self, count: int, timeout: float = 10.0) -> list[dict[str, object]]:
        with self._condition:
            ok = self._condition.wait_for(
                lambda: len(self._messages) >= count, timeout
            )
            assert ok, f"expected {count} responses, got {self._messages!r}"
            return list(self._messages)

    def wait_for_id(self, request_id: object, timeout: float = 10.0) -> dict[str, object]:
        with self._condition:
            ok = self._condition.wait_for(
                lambda: any(
                    message.get("id") == request_id for message in self._messages
                ),
                timeout,
            )
            assert ok, f"no response for id {request_id!r}: {self._messages!r}"
            return next(
                message for message in self._messages
                if message.get("id") == request_id
            )


def _start_server(
    executor: ResearchExecutor,
    *,
    response_format: str = RESPONSE_FORMAT_LEGACY,
) -> tuple[_ChannelInput, _CaptureOutput, threading.Thread]:
    input_stream = _ChannelInput()
    output_stream = _CaptureOutput()
    server = ResearchToolServer(
        executor,
        input_stream=input_stream,  # type: ignore[arg-type]
        output_stream=output_stream,  # type: ignore[arg-type]
        response_format=response_format,
    )
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    return input_stream, output_stream, thread


def _stop_server(
    input_stream: _ChannelInput, thread: threading.Thread
) -> None:
    input_stream.close()
    thread.join(timeout=10)
    assert not thread.is_alive(), "server did not stop after EOF"


def _wait_dead(pid: int, timeout: float = 5.0) -> None:
    import os

    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        assert time.monotonic() < deadline, f"process {pid} survived cleanup"
        time.sleep(0.05)


def _setup_demo_material(root: Path) -> None:
    add_curriculum(root)
    _add_material_overview(root)
    sources_path = root / "sources/sources.yaml"
    sources = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(sources_path, sources)
    write_minimal_pdf(
        root.parent / "materials/demo/lecture-01.pdf",
        ["Managed research span evidence"],
    )


def test_protocol_lists_only_material_span_and_runs_real_capability(
    mini_repo: Path,
) -> None:
    _setup_demo_material(mini_repo)
    executor = ResearchExecutor(
        mini_repo,
        core_root=REPO_ROOT,
        python=Path(sys.executable),
        limits=ExecutionLimits(timeout_s=30.0),
        budget=ExecutionBudget(2),
    )
    input_stream, output, thread = _start_server(executor)
    try:
        input_stream.send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        })
        init = output.wait_for_id(1)
        result = init["result"]
        assert isinstance(result, dict)
        assert result["protocolVersion"] == "2025-06-18"
        assert result["capabilities"] == {"tools": {"listChanged": False}}
        assert result["serverInfo"]["name"] == "learningos-research-tool"

        input_stream.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        input_stream.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools_response = output.wait_for_id(2)
        tools = tools_response["result"]["tools"]
        assert len(tools) == 1
        tool = tools[0]
        assert tool["name"] == "material_span"
        assert tool["annotations"] == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        }
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema["properties"]) == {
            "material", "unit", "route", "pages", "file_sha256", "place", "compact", "picture",
        }

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {
                    "material": "demo/lecture-01.pdf",
                    "pages": "pdf p. 1",
                },
            },
        })
        call = output.wait_for_id(3)
        call_result = call["result"]
        assert isinstance(call_result, dict)
        assert call_result["isError"] is False
        content = call_result["content"]
        assert isinstance(content, list) and len(content) == 1
        assert content[0]["type"] == "text"
        payload = json.loads(content[0]["text"])
        assert payload["state"] == "completed"
        assert payload["failure"] is None
        assert payload["cleanup_ok"] is True
        span_result = payload["result"]
        assert span_result["contract"] == "material-span-compact-v1"
        assert "Managed research span evidence" in span_result["spans"][0]["excerpt"]
    finally:
        _stop_server(input_stream, thread)
    assert executor.budget.active == 0


def test_protocol_errors_and_invalid_tool_request_are_explicit(tmp_path: Path) -> None:
    executor = _ScriptedExecutor(
        tmp_path, limits=ExecutionLimits(timeout_s=5.0), budget=ExecutionBudget(2)
    )
    input_stream, output, thread = _start_server(executor)
    try:
        input_stream.send({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "run_shell", "arguments": {"command": "ls"}},
        })
        unknown_tool = output.wait_for_id(10)
        assert unknown_tool["error"]["code"] == -32602
        assert "unknown tool" in unknown_tool["error"]["message"]

        input_stream.send({"jsonrpc": "2.0", "id": 11, "method": "resources/read"})
        unknown_method = output.wait_for_id(11)
        assert unknown_method["error"]["code"] == -32601

        input_stream.send_raw(b"{not-json}\n")
        deadline = time.monotonic() + 10
        parse_error = None
        while time.monotonic() < deadline:
            for message in output.messages:
                if message.get("id") is None and "error" in message:
                    parse_error = message
                    break
            if parse_error is not None:
                break
            time.sleep(0.02)
        assert parse_error is not None
        assert parse_error["error"]["code"] == -32700

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "../secret.pdf", "pages": "pdf p. 1"},
            },
        })
        invalid = output.wait_for_id(12)
        invalid_result = invalid["result"]
        assert invalid_result["isError"] is True
        payload = json.loads(invalid_result["content"][0]["text"])
        assert payload["state"] == "failed"
        assert payload["failure"] == "invalid_request"
        assert payload["reason"] == "material:not_relative_materials_path"
        assert payload["cleanup_ok"] is True
    finally:
        _stop_server(input_stream, thread)
    assert executor.budget.active == 0


def test_concurrent_tool_calls_share_the_budget_and_each_gets_one_response(
    tmp_path: Path,
) -> None:
    executor = _ScriptedExecutor(
        tmp_path,
        limits=ExecutionLimits(timeout_s=10.0),
        budget=ExecutionBudget(2),
    )
    input_stream, output, thread = _start_server(executor)
    try:
        ids = list(range(100, 106))
        for request_id in ids:
            input_stream.send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {
                        "name": "material_span",
                        "arguments": {"material": "x.pdf", "pages": "pdf pp. 1-1"},
                    },
                }
            )
        responses = output.wait_for_count(len(ids))
        assert sorted(response["id"] for response in responses) == ids
        for response in responses:
            result = response["result"]
            assert result["isError"] is False
            payload = json.loads(result["content"][0]["text"])
            assert payload["state"] == "completed"
            assert payload["request"]["pages"] == "pdf pp. 1-1"
            assert payload["result"]["contract"] == "material-span-compact-v1"
        assert executor.budget.peak_active == 2
        assert executor.budget.active == 0
    finally:
        _stop_server(input_stream, thread)
    assert len(output.messages) == len(ids)
    assert executor.budget.active == 0


def test_cancellation_notification_cancels_inflight_call_and_cleans_child(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "ready"
    executor = _ScriptedExecutor(
        tmp_path,
        extra_args=[str(ready)],
        limits=ExecutionLimits(timeout_s=30.0),
        budget=ExecutionBudget(2),
    )
    input_stream, output, thread = _start_server(executor)
    try:
        input_stream.send({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "x.pdf", "pages": "slow"},
            },
        })
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert time.monotonic() < deadline, "child never started"
            time.sleep(0.02)
        leader_pid = int(ready.read_text(encoding="utf-8").strip())
        input_stream.send({
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 7, "reason": "test"},
        })
        response = output.wait_for_id(7)
        result = response["result"]
        assert result["isError"] is True
        payload = json.loads(result["content"][0]["text"])
        assert payload["state"] == "cancelled"
        assert payload["failure"] == "cancelled"
        assert payload["result"] is None
        assert payload["cleanup_ok"] is True
        _wait_dead(leader_pid)
        assert executor.budget.active == 0
    finally:
        _stop_server(input_stream, thread)
    assert executor.budget.active == 0


def test_server_eof_cancels_outstanding_call_and_stops_cleanly(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    executor = _ScriptedExecutor(
        tmp_path,
        extra_args=[str(ready)],
        limits=ExecutionLimits(timeout_s=30.0),
        budget=ExecutionBudget(2),
    )
    input_stream, output, thread = _start_server(executor)
    input_stream.send({
        "jsonrpc": "2.0",
        "id": 8,
        "method": "tools/call",
        "params": {
            "name": "material_span",
            "arguments": {"material": "x.pdf", "pages": "slow"},
        },
    })
    deadline = time.monotonic() + 10
    while not ready.exists():
        assert time.monotonic() < deadline, "child never started"
        time.sleep(0.02)
    leader_pid = int(ready.read_text(encoding="utf-8").strip())
    _stop_server(input_stream, thread)
    _wait_dead(leader_pid)
    assert executor.budget.active == 0
    responses = output.wait_for_id(8)
    payload = json.loads(responses["result"]["content"][0]["text"])
    assert payload["state"] == "cancelled"


def test_cli_rejects_invalid_limits_before_serving() -> None:
    parser = build_parser()
    assert parser.parse_args([]).max_concurrent == 8
    assert parser.parse_args([]).max_pending is None
    with pytest.raises(SystemExit) as excinfo:
        main(["--max-concurrent", "0"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        main(["--max-pending", "0"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        main(["--timeout-s", "0"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0


def test_duplicate_live_request_id_and_pending_limit_are_refused_explicitly(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "ready"
    executor = _ScriptedExecutor(
        tmp_path,
        extra_args=[str(ready)],
        limits=ExecutionLimits(timeout_s=30.0),
        budget=ExecutionBudget(1),
    )
    input_stream = _ChannelInput()
    output = _CaptureOutput()
    server = ResearchToolServer(
        executor,
        input_stream=input_stream,  # type: ignore[arg-type]
        output_stream=output,  # type: ignore[arg-type]
        max_pending=1,
    )
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    try:
        call = {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "x.pdf", "pages": "slow"},
            },
        }
        input_stream.send(call)
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        input_stream.send(call)
        wait_deadline = time.monotonic() + 5
        duplicate_response = None
        while time.monotonic() < wait_deadline:
            for message in output.messages:
                if message.get("id") == 20 and "error" in message:
                    duplicate_response = message
                    break
            if duplicate_response is not None:
                break
            time.sleep(0.02)
        assert duplicate_response is not None
        assert duplicate_response["error"]["code"] == -32600
        assert "duplicate" in duplicate_response["error"]["message"]

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "x.pdf", "pages": "slow"},
            },
        })
        busy = output.wait_for_id(21)
        assert busy["error"]["code"] == -32000
        assert "busy" in busy["error"]["message"]

        input_stream.send({
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 20},
        })
        response = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            for message in output.messages:
                if message.get("id") == 20 and "result" in message:
                    response = message
                    break
            if response is not None:
                break
            time.sleep(0.02)
        assert response is not None
        payload = json.loads(response["result"]["content"][0]["text"])
        assert payload["state"] == "cancelled"
        assert executor.budget.active == 0
    finally:
        _stop_server(input_stream, thread)
    assert executor.budget.active == 0


def test_oversized_message_is_discarded_without_parsing_its_tail(tmp_path: Path) -> None:
    executor = _ScriptedExecutor(
        tmp_path, limits=ExecutionLimits(timeout_s=5.0), budget=ExecutionBudget(1)
    )
    input_stream, output, thread = _start_server(executor)
    try:
        oversized = (
            b"x" * (MAX_MESSAGE_BYTES + 10)
            + b'{"jsonrpc":"2.0","id":99,"method":"ping"}\n'
        )
        input_stream.feed(oversized)
        input_stream.send({"jsonrpc": "2.0", "id": 30, "method": "ping"})
        output.wait_for_id(30)
        messages = output.messages
        assert any(
            message.get("error", {}).get("code") == -32600
            and message.get("error", {}).get("message") == "message too large"
            for message in messages
        )
        assert not any(message.get("id") == 99 for message in messages)
    finally:
        _stop_server(input_stream, thread)


def test_invalid_jsonrpc_version_and_unsupported_protocol_are_explicit(tmp_path: Path) -> None:
    executor = _ScriptedExecutor(
        tmp_path, limits=ExecutionLimits(timeout_s=5.0), budget=ExecutionBudget(1)
    )
    input_stream, output, thread = _start_server(executor)
    try:
        input_stream.send({"jsonrpc": "1.0", "id": 40, "method": "ping"})
        bad = output.wait_for_id(40)
        assert bad["error"]["code"] == -32600

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 41,
            "method": "initialize",
            "params": {"protocolVersion": "not-a-real-version"},
        })
        init = output.wait_for_id(41)
        assert init["result"]["protocolVersion"] == "2025-06-18"
    finally:
        _stop_server(input_stream, thread)


def test_shutdown_has_one_overall_deadline(tmp_path: Path) -> None:
    release = threading.Event()

    class _StuckExecutor(_ScriptedExecutor):
        def execute(
            self,
            payload: object,
            *,
            cancel_event: threading.Event | None = None,
        ) -> ExecutionOutcome:
            release.wait(timeout=5.0)
            return ExecutionOutcome(
                state=OutcomeState.CANCELLED,
                failure=FailureKind.CANCELLED,
                reason="test",
                request={},
                exit_code=None,
                result=None,
                stdout_bytes=0,
                stderr_bytes=0,
                stderr_excerpt="",
                duration_s=0.0,
                cleanup_ok=True,
            )

    executor = _StuckExecutor(
        tmp_path, limits=ExecutionLimits(timeout_s=5.0), budget=ExecutionBudget(1)
    )
    input_stream = _ChannelInput()
    output = _CaptureOutput()
    server = ResearchToolServer(
        executor,
        input_stream=input_stream,  # type: ignore[arg-type]
        output_stream=output,  # type: ignore[arg-type]
        shutdown_deadline_s=0.2,
    )
    results: list[int] = []
    thread = threading.Thread(target=lambda: results.append(server.serve()), daemon=True)
    thread.start()
    input_stream.send(
        {
            "jsonrpc": "2.0",
            "id": 50,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "x.pdf", "pages": "pdf p. 1"},
            },
        }
    )
    time.sleep(0.05)
    started = time.monotonic()
    input_stream.close()
    thread.join(timeout=2.0)
    elapsed = time.monotonic() - started
    assert not thread.is_alive()
    assert elapsed < 1.0
    assert results == [1]
    release.set()


def test_sigterm_to_server_process_reaps_active_child(tmp_path: Path) -> None:
    core = tmp_path / "fake_core"
    (core / "tools").mkdir(parents=True)
    (core / "system").mkdir(parents=True)
    (core / "system" / "schema").symlink_to(REPO_ROOT / "system" / "schema")
    ready = tmp_path / "child.pid"
    (core / "tools" / "los.py").write_text(
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"open({str(ready)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "research_tool_server.py"),
            "--root",
            str(tmp_path / "data"),
            "--core-root",
            str(core),
            "--timeout-s",
            "30",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path),
            "PYTHONDONTWRITEBYTECODE": "1",
            # Tests run outside a sandbox but the dev-path .pth must resolve
            # worktree tools; the venv interpreter supplies that.
            "LOS_TRACE_STORE_DENY": str(tmp_path),
        },
    )
    try:
        assert process.stdin is not None
        message = {
            "jsonrpc": "2.0",
            "id": 60,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "x.pdf", "pages": "pdf p. 1"},
            },
        }
        process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        process.stdin.flush()
        deadline = time.monotonic() + 15
        while not ready.exists():
            assert process.poll() is None, process.stderr.read().decode()
            assert time.monotonic() < deadline, "child never started"
            time.sleep(0.05)
        child_pid = int(ready.read_text(encoding="utf-8").strip())
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 143
        _wait_dead(child_pid)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def _outcome(
    *,
    state: OutcomeState = OutcomeState.COMPLETED,
    failure: FailureKind | None = None,
    reason: str | None = None,
    request: dict[str, object] | None = None,
    exit_code: int | None = 0,
    result: dict[str, object] | None = None,
    stdout_bytes: int = 0,
    stderr_bytes: int = 0,
    stderr_excerpt: str = "",
    cleanup_ok: bool = True,
) -> ExecutionOutcome:
    return ExecutionOutcome(
        state=state,
        failure=failure,
        reason=reason,
        request=request if request is not None else {},
        exit_code=exit_code,
        result=result,
        stdout_bytes=stdout_bytes,
        stderr_bytes=stderr_bytes,
        stderr_excerpt=stderr_excerpt,
        duration_s=0.0,
        cleanup_ok=cleanup_ok,
    )


def test_render_evidence_v1_completed_selects_only_contract_fields() -> None:
    result: dict[str, object] = {
        **VALID_COMPACT,
        "unicode": "café — 研究",
        "nested": {"disclosures": ["partial", None, 4]},
        "spans": [{"extraction": "partial", "excerpt": "TOKEN-X\n"}],
    }
    outcome = _outcome(
        result=result,
        request={"material": "x.pdf", "pages": "pdf p. 1"},
        stdout_bytes=1234,
        stderr_bytes=56,
        stderr_excerpt="SECRET STDERR DIAGNOSTIC",
    )
    payload, is_error = render_evidence_v1(outcome)
    assert is_error is False
    assert set(payload) == {"format", "state", "result"}
    assert payload == {"format": "evidence-v1", "state": "completed", "result": result}
    assert payload["result"] is result
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "SECRET STDERR" not in serialized
    assert "exit_code" not in payload and "cleanup_ok" not in payload


@pytest.mark.parametrize(
    ("failure", "reason", "cleanup_ok"),
    [
        (FailureKind.INVALID_REQUEST, "material:not_relative_materials_path", True),
        (FailureKind.INVALID_REQUEST, "request:not_an_object", True),
        (FailureKind.INVALID_REQUEST, "pages:empty_or_too_long", True),
        (FailureKind.SPAWN_FAILED, "oserror", True),
        (FailureKind.EXIT_NONZERO, None, True),
        (FailureKind.TIMEOUT, None, True),
        (FailureKind.OUTPUT_LIMIT, "stdout", True),
        (FailureKind.OUTPUT_LIMIT, "stderr", True),
        (FailureKind.MALFORMED_RESULT, "json", True),
        (FailureKind.MALFORMED_RESULT, "not_an_object", True),
        (FailureKind.CONTRACT_MISMATCH, "material-span-compact.schema.json", True),
        (FailureKind.CONTRACT_MISMATCH, "material-span.schema.json", True),
        (FailureKind.UNCERTAIN_TERMINATION, "cleanup", False),
    ],
)
def test_render_evidence_v1_failed_keeps_only_typed_cause_and_reason(
    failure: FailureKind, reason: str | None, cleanup_ok: bool
) -> None:
    outcome = _outcome(
        state=OutcomeState.FAILED,
        failure=failure,
        reason=reason,
        request={"material": "SECRET-REQUEST.pdf", "pages": "pdf p. 1"},
        exit_code=17,
        result=None,
        stdout_bytes=99,
        stderr_bytes=99,
        stderr_excerpt="SECRET STDERR EXCERPT",
        cleanup_ok=cleanup_ok,
    )
    payload, is_error = render_evidence_v1(outcome)
    assert is_error is True
    assert payload == {
        "format": "evidence-v1",
        "state": "failed",
        "failure": failure.value,
        "reason": reason,
    }
    assert set(payload) == {"format", "state", "failure", "reason"}
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "SECRET" not in serialized
    assert reason is None or payload["reason"] == reason


@pytest.mark.parametrize("field", ["shell", "exit=0:private", "x" * 10_000, "a\n日本語"])
def test_evidence_v1_hides_unknown_request_keys(tmp_path: Path, field: str) -> None:
    executor = ResearchExecutor(core_root=REPO_ROOT, data_root=tmp_path)
    outcome = executor.execute({field: 1})
    payload, is_error = render_evidence_v1(outcome)
    assert is_error
    assert payload["failure"] == "invalid_request"
    assert payload["reason"] == "request:unknown_field"
    assert outcome.to_dict()["reason"] == f"{field}:unknown_field"


@pytest.mark.parametrize("reason", ["private text", "x" * 100, "stderr"])
def test_evidence_v1_rejects_unexpected_reason_for_failure(reason: str) -> None:
    outcome = _outcome(state=OutcomeState.FAILED, failure=FailureKind.TIMEOUT, reason=reason)
    with pytest.raises(EvidenceRenderError):
        render_evidence_v1(outcome)


@pytest.mark.parametrize("reason", [None, "queued"])
def test_render_evidence_v1_cancelled_is_separate_failure(reason: str | None) -> None:
    outcome = _outcome(
        state=OutcomeState.CANCELLED,
        failure=FailureKind.CANCELLED,
        reason=reason,
        exit_code=None,
        result=None,
        stderr_excerpt="SECRET PARTIAL STDERR",
    )
    payload, is_error = render_evidence_v1(outcome)
    assert is_error is True
    assert payload == {
        "format": "evidence-v1",
        "state": "cancelled",
        "failure": "cancelled",
        "reason": reason,
    }
    assert set(payload) == {"format", "state", "failure", "reason"}
    assert "SECRET" not in json.dumps(payload)


@pytest.mark.parametrize(
    "overrides",
    [
        {"result": None},
        {"result": ["not", "a", "dict"]},
        {"failure": FailureKind.TIMEOUT},
        {"cleanup_ok": False},
        {"exit_code": 1},
        {"exit_code": None},
        {"reason": 7},
        {"reason": "unexpected"},
    ],
)
def test_render_evidence_v1_rejects_impossible_completed(overrides: dict[str, object]) -> None:
    base: dict[str, object] = {"result": {"ok": True}}
    base.update(overrides)
    with pytest.raises(EvidenceRenderError):
        render_evidence_v1(_outcome(**base))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "overrides",
    [
        {"failure": None},
        {"failure": FailureKind.CANCELLED},
        {"cleanup_ok": False},
        {"result": {"partial": True}},
    ],
)
def test_render_evidence_v1_rejects_impossible_failed(overrides: dict[str, object]) -> None:
    base: dict[str, object] = {
        "state": OutcomeState.FAILED,
        "failure": FailureKind.TIMEOUT,
        "reason": None,
        "exit_code": None,
    }
    base.update(overrides)
    with pytest.raises(EvidenceRenderError):
        render_evidence_v1(_outcome(**base))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "overrides",
    [
        {"failure": FailureKind.TIMEOUT},
        {"failure": None},
        {"cleanup_ok": False},
        {"result": {"partial": True}},
        {"reason": 9},
    ],
)
def test_render_evidence_v1_rejects_impossible_cancelled(overrides: dict[str, object]) -> None:
    base: dict[str, object] = {
        "state": OutcomeState.CANCELLED,
        "failure": FailureKind.CANCELLED,
        "reason": None,
        "exit_code": None,
    }
    base.update(overrides)
    with pytest.raises(EvidenceRenderError):
        render_evidence_v1(_outcome(**base))  # type: ignore[arg-type]


def test_render_evidence_v1_rejects_unknown_state() -> None:
    with pytest.raises(EvidenceRenderError):
        render_evidence_v1(_outcome(state="unexpected"))  # type: ignore[arg-type]


def test_response_format_cli_and_server_reject_unknown(tmp_path: Path) -> None:
    assert DEFAULT_RESPONSE_FORMAT == RESPONSE_FORMAT_LEGACY == "legacy"
    assert RESPONSE_FORMATS == (RESPONSE_FORMAT_LEGACY, RESPONSE_FORMAT_EVIDENCE_V1)
    parser = build_parser()
    assert parser.parse_args([]).response_format == RESPONSE_FORMAT_LEGACY
    assert parser.parse_args(
        ["--response-format", RESPONSE_FORMAT_LEGACY]
    ).response_format == RESPONSE_FORMAT_LEGACY
    assert parser.parse_args(
        ["--response-format", RESPONSE_FORMAT_EVIDENCE_V1]
    ).response_format == RESPONSE_FORMAT_EVIDENCE_V1
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["--response-format", "unknown"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        main(["--response-format", "unknown"])
    assert excinfo.value.code == 2

    executor = _ScriptedExecutor(
        tmp_path, limits=ExecutionLimits(timeout_s=5.0), budget=ExecutionBudget(1)
    )
    with pytest.raises(ValueError, match="response_format"):
        ResearchToolServer(
            executor,
            input_stream=_ChannelInput(),  # type: ignore[arg-type]
            output_stream=_CaptureOutput(),  # type: ignore[arg-type]
            response_format="unknown",
        )


def test_initialization_and_discovery_describe_selected_format(tmp_path: Path) -> None:
    assert TOOL_DESCRIPTION != EVIDENCE_V1_TOOL_DESCRIPTION
    schemas: dict[str, object] = {}
    annotations: dict[str, object] = {}
    for response_format, expected_description in (
        (RESPONSE_FORMAT_LEGACY, TOOL_DESCRIPTION),
        (RESPONSE_FORMAT_EVIDENCE_V1, EVIDENCE_V1_TOOL_DESCRIPTION),
    ):
        executor = _ScriptedExecutor(
            tmp_path, limits=ExecutionLimits(timeout_s=5.0), budget=ExecutionBudget(1)
        )
        input_stream, output, thread = _start_server(
            executor, response_format=response_format
        )
        try:
            input_stream.send({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            })
            init = output.wait_for_id(1)
            assert init["result"]["instructions"] == expected_description
            assert init["result"]["protocolVersion"] == "2025-06-18"

            input_stream.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            input_stream.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tools = output.wait_for_id(2)["result"]["tools"]
            assert len(tools) == 1
            assert tools[0]["name"] == "material_span"
            assert tools[0]["description"] == expected_description
            schemas[response_format] = tools[0]["inputSchema"]
            annotations[response_format] = tools[0]["annotations"]
            assert tools[0]["annotations"] == {
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            }
        finally:
            _stop_server(input_stream, thread)
    assert schemas[RESPONSE_FORMAT_LEGACY] == schemas[RESPONSE_FORMAT_EVIDENCE_V1]
    assert annotations[RESPONSE_FORMAT_LEGACY] == annotations[RESPONSE_FORMAT_EVIDENCE_V1]


def test_evidence_v1_server_completed_failure_and_cancellation(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    executor = _ScriptedExecutor(
        tmp_path,
        extra_args=[str(ready)],
        limits=ExecutionLimits(timeout_s=30.0),
        budget=ExecutionBudget(2),
    )
    input_stream, output, thread = _start_server(
        executor, response_format=RESPONSE_FORMAT_EVIDENCE_V1
    )
    try:
        input_stream.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "material_span",
                    "arguments": {"material": "x.pdf", "pages": "pdf p. 1"},
                },
            }
        )
        completed = output.wait_for_id(1)["result"]
        assert completed["isError"] is False
        assert set(completed) == {"content", "isError"}
        assert len(completed["content"]) == 1
        assert completed["content"][0]["type"] == "text"
        payload = json.loads(completed["content"][0]["text"])
        assert set(payload) == {"format", "state", "result"}
        assert completed["content"][0]["text"] == json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        assert payload == {
            "format": "evidence-v1",
            "state": "completed",
            "result": VALID_COMPACT,
        }

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "x.pdf", "pages": "nonzero"},
            },
        })
        failed = output.wait_for_id(2)["result"]
        assert failed["isError"] is True
        failed_text = failed["content"][0]["text"]
        assert "no span" not in failed_text
        failed_payload = json.loads(failed_text)
        assert set(failed_payload) == {"format", "state", "failure", "reason"}
        assert failed_payload == {
            "format": "evidence-v1",
            "state": "failed",
            "failure": "exit_nonzero",
            "reason": None,
        }

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "../secret.pdf", "pages": "pdf p. 1"},
            },
        })
        invalid = output.wait_for_id(3)["result"]
        assert invalid["isError"] is True
        invalid_text = invalid["content"][0]["text"]
        assert "../secret.pdf" not in invalid_text
        invalid_payload = json.loads(invalid_text)
        assert set(invalid_payload) == {"format", "state", "failure", "reason"}
        assert invalid_payload == {
            "format": "evidence-v1",
            "state": "failed",
            "failure": "invalid_request",
            "reason": "material:not_relative_materials_path",
        }

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "x.pdf", "pages": "slow"},
            },
        })
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert time.monotonic() < deadline, "child never started"
            time.sleep(0.02)
        leader_pid = int(ready.read_text(encoding="utf-8").strip())
        input_stream.send({
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 4, "reason": "test"},
        })
        cancelled = output.wait_for_id(4)["result"]
        assert cancelled["isError"] is True
        cancelled_payload = json.loads(cancelled["content"][0]["text"])
        assert set(cancelled_payload) == {"format", "state", "failure", "reason"}
        assert cancelled_payload == {
            "format": "evidence-v1",
            "state": "cancelled",
            "failure": "cancelled",
            "reason": None,
        }
        _wait_dead(leader_pid)
    finally:
        _stop_server(input_stream, thread)
    assert executor.budget.active == 0


def test_evidence_v1_impossible_outcome_returns_single_internal_error(tmp_path: Path) -> None:
    class _ImpossibleExecutor(_ScriptedExecutor):
        def execute(
            self,
            payload: object,
            *,
            cancel_event: threading.Event | None = None,
        ) -> ExecutionOutcome:
            del payload, cancel_event
            return _outcome(state=OutcomeState.COMPLETED, result=None)

    executor = _ImpossibleExecutor(
        tmp_path, limits=ExecutionLimits(timeout_s=5.0), budget=ExecutionBudget(1)
    )
    input_stream, output, thread = _start_server(
        executor, response_format=RESPONSE_FORMAT_EVIDENCE_V1
    )
    try:
        input_stream.send(
            {
                "jsonrpc": "2.0",
                "id": 70,
                "method": "tools/call",
                "params": {
                    "name": "material_span",
                    "arguments": {"material": "x.pdf", "pages": "pdf p. 1"},
                },
            }
        )
        response = output.wait_for_id(70)
        assert response == {
            "jsonrpc": "2.0",
            "id": 70,
            "error": {"code": -32603, "message": "internal error"},
        }
        input_stream.send({"jsonrpc": "2.0", "id": 71, "method": "ping"})
        output.wait_for_id(71)
        messages = output.messages
        assert [message for message in messages if message.get("id") == 70] == [response]
        assert "EvidenceRenderError" not in json.dumps(messages)
        assert "result" not in response
    finally:
        _stop_server(input_stream, thread)


def test_evidence_v1_preserves_protocol_rejections_and_pending_limits(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    executor = _ScriptedExecutor(
        tmp_path,
        extra_args=[str(ready)],
        limits=ExecutionLimits(timeout_s=30.0),
        budget=ExecutionBudget(1),
    )
    input_stream = _ChannelInput()
    output = _CaptureOutput()
    server = ResearchToolServer(
        executor,
        input_stream=input_stream,  # type: ignore[arg-type]
        output_stream=output,  # type: ignore[arg-type]
        max_pending=1,
        response_format=RESPONSE_FORMAT_EVIDENCE_V1,
    )
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    try:
        input_stream.send({
            "jsonrpc": "2.0",
            "id": 80,
            "method": "tools/call",
            "params": {"name": "run_shell", "arguments": {"command": "ls"}},
        })
        unknown_tool = output.wait_for_id(80)
        assert unknown_tool["error"]["code"] == -32602
        assert "unknown tool" in unknown_tool["error"]["message"]

        input_stream.send({"jsonrpc": "2.0", "id": 81, "method": "resources/read"})
        assert output.wait_for_id(81)["error"]["code"] == -32601

        input_stream.send({"jsonrpc": "1.0", "id": 82, "method": "ping"})
        assert output.wait_for_id(82)["error"]["code"] == -32600

        input_stream.send_raw(b"{not-json}\n")
        deadline = time.monotonic() + 10
        parse_error = None
        while time.monotonic() < deadline:
            for message in output.messages:
                if message.get("id") is None and "error" in message:
                    parse_error = message
                    break
            if parse_error is not None:
                break
            time.sleep(0.02)
        assert parse_error is not None
        assert parse_error["error"]["code"] == -32700

        call = {
            "jsonrpc": "2.0",
            "id": 83,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "x.pdf", "pages": "slow"},
            },
        }
        input_stream.send(call)
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        input_stream.send(call)
        deadline = time.monotonic() + 5
        duplicate = None
        while time.monotonic() < deadline:
            for message in output.messages:
                if message.get("id") == 83 and "error" in message:
                    duplicate = message
                    break
            if duplicate is not None:
                break
            time.sleep(0.02)
        assert duplicate is not None
        assert duplicate["error"]["code"] == -32600
        assert "duplicate" in duplicate["error"]["message"]

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 84,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {"material": "x.pdf", "pages": "slow"},
            },
        })
        busy = output.wait_for_id(84)
        assert busy["error"]["code"] == -32000
        assert "busy" in busy["error"]["message"]

        input_stream.send({
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 83},
        })
        deadlined = time.monotonic() + 10
        response = None
        while time.monotonic() < deadlined:
            for message in output.messages:
                if message.get("id") == 83 and "result" in message:
                    response = message
                    break
            if response is not None:
                break
            time.sleep(0.02)
        assert response is not None
        payload = json.loads(response["result"]["content"][0]["text"])
        assert set(payload) == {"format", "state", "failure", "reason"}
        assert payload["state"] == "cancelled"
        assert payload["failure"] == "cancelled"
        assert payload["reason"] is None
        assert executor.budget.active == 0
    finally:
        _stop_server(input_stream, thread)
    assert executor.budget.active == 0


def test_evidence_v1_each_admitted_call_gets_one_response(tmp_path: Path) -> None:
    executor = _ScriptedExecutor(
        tmp_path,
        limits=ExecutionLimits(timeout_s=10.0),
        budget=ExecutionBudget(2),
    )
    input_stream, output, thread = _start_server(
        executor, response_format=RESPONSE_FORMAT_EVIDENCE_V1
    )
    try:
        ids = list(range(100, 105))
        for request_id in ids:
            input_stream.send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {
                        "name": "material_span",
                        "arguments": {"material": "x.pdf", "pages": "pdf pp. 1-1"},
                    },
                }
            )
        responses = output.wait_for_count(len(ids))
        assert sorted(response["id"] for response in responses) == ids
        for response in responses:
            result = response["result"]
            assert result["isError"] is False
            payload = json.loads(result["content"][0]["text"])
            assert set(payload) == {"format", "state", "result"}
            assert payload["format"] == "evidence-v1"
            assert payload["state"] == "completed"
            assert payload["result"] == VALID_COMPACT
        assert executor.budget.peak_active == 2
        assert executor.budget.active == 0
    finally:
        _stop_server(input_stream, thread)
    assert len(output.messages) == len(ids)
    assert executor.budget.active == 0


def _demo_route(root: Path) -> str:
    repo = load_repo(root)
    routes = unit_routes(
        repo.module_source_maps["module-demo"], "module-demo", "unit-demo-l01"
    )
    assert len(routes) == 1
    return str(routes[0]["id"])


def test_evidence_v1_real_capability_preserves_result_and_disclosures(
    mini_repo: Path,
) -> None:
    _setup_demo_material(mini_repo)
    route_id = _demo_route(mini_repo)
    executor = ResearchExecutor(
        mini_repo,
        core_root=REPO_ROOT,
        python=Path(sys.executable),
        limits=ExecutionLimits(timeout_s=30.0),
        budget=ExecutionBudget(2),
    )
    input_stream, output, thread = _start_server(
        executor, response_format=RESPONSE_FORMAT_EVIDENCE_V1
    )
    try:
        input_stream.send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        })
        init_result = output.wait_for_id(1)["result"]
        assert init_result["instructions"] == EVIDENCE_V1_TOOL_DESCRIPTION
        input_stream.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        input_stream.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = output.wait_for_id(2)["result"]["tools"]
        assert tools[0]["description"] == EVIDENCE_V1_TOOL_DESCRIPTION

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {
                    "material": "demo/lecture-01.pdf",
                    "pages": "pdf p. 1",
                },
            },
        })
        compact_result = output.wait_for_id(3)["result"]
        assert compact_result["isError"] is False
        compact_payload = json.loads(compact_result["content"][0]["text"])
        assert set(compact_payload) == {"format", "state", "result"}
        assert compact_payload["format"] == "evidence-v1"
        assert compact_payload["state"] == "completed"
        compact_spans = compact_payload["result"]["spans"]
        assert compact_payload["result"]["contract"] == "material-span-compact-v1"
        assert compact_spans[0]["extraction"] == "complete"
        assert compact_spans[0]["file_sha256"].startswith("sha256:")
        assert "Managed research span evidence" in compact_spans[0]["excerpt"]

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {
                    "material": "demo/lecture-01.pdf",
                    "pages": "pdf p. 1",
                    "compact": False,
                },
            },
        })
        full_result = output.wait_for_id(4)["result"]
        assert full_result["isError"] is False
        full_payload = json.loads(full_result["content"][0]["text"])
        assert set(full_payload) == {"format", "state", "result"}
        assert full_payload["result"]["contract"] == "material-span-v1"
        assert "Managed research span evidence" in full_payload["result"]["spans"][0]["excerpt"]

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {
                    "unit": "unit-demo-l01",
                    "route": route_id,
                    "pages": "pdf p. 1",
                },
            },
        })
        route_result = output.wait_for_id(5)["result"]
        assert route_result["isError"] is False
        route_payload = json.loads(route_result["content"][0]["text"])
        assert set(route_payload) == {"format", "state", "result"}
        assert route_payload["result"]["contract"] == "material-span-compact-v1"
        assert "Managed research span evidence" in route_payload["result"]["spans"][0]["excerpt"]

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {
                    "material": "demo/lecture-01.pdf",
                    "pages": "pdf p. 99",
                },
            },
        })
        unreadable_result = output.wait_for_id(6)["result"]
        assert unreadable_result["isError"] is False
        unreadable_payload = json.loads(unreadable_result["content"][0]["text"])
        assert set(unreadable_payload) == {"format", "state", "result"}
        assert unreadable_payload["state"] == "completed"
        unreadable_span = unreadable_payload["result"]["spans"][0]
        assert unreadable_span["extraction"] == "unreadable"
        assert "outside this 1-page file" in unreadable_span["reason"]

        input_stream.send({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "material_span",
                "arguments": {
                    "material": "demo/lecture-01.pdf",
                    "pages": "pdf p. 1",
                    "file_sha256": "sha256:" + "0" * 64,
                },
            },
        })
        mismatch_result = output.wait_for_id(7)["result"]
        assert mismatch_result["isError"] is True
        mismatch_text = mismatch_result["content"][0]["text"]
        assert "changed since" not in mismatch_text
        mismatch_payload = json.loads(mismatch_text)
        assert set(mismatch_payload) == {"format", "state", "failure", "reason"}
        assert mismatch_payload == {
            "format": "evidence-v1",
            "state": "failed",
            "failure": "exit_nonzero",
            "reason": None,
        }
    finally:
        _stop_server(input_stream, thread)
    assert executor.budget.active == 0


@pytest.mark.parametrize("method", ["tools/list", "tools/call"])
def test_stalled_stdout_ends_connection_within_shutdown_budget(tmp_path, method):
    """Fill the pipe with one reply. Leave both client descriptors open and idle."""
    import select

    script = """
import sys
from pathlib import Path
from learning_os.adapters.research_executor import ResearchExecutor
from learning_os.adapters.research_tool_server import ResearchToolServer
server = ResearchToolServer(ResearchExecutor(Path.cwd()), input_stream=sys.stdin.buffer,
    output_stream=sys.stdout.buffer, shutdown_deadline_s=2.0)
sys.exit(server.serve())
"""
    msg = {
        "jsonrpc": "2.0",
        "id": "r" * (MAX_MESSAGE_BYTES // 2),
        "method": method,
        "params": {"name": "material_span", "arguments": {"material": "../refused.pdf"}},
    }
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=tmp_path,
    ) as child:
        try:
            child.stdin.write(json.dumps(msg).encode() + b"\n")
            child.stdin.flush()
            assert select.select([child.stdout], [], [], 5)[0]
            assert child.wait(timeout=2.0) == 1
            assert b"Fatal Python error" not in child.stderr.read()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


def test_registered_evidence_contract_binds_states_and_forbids_diagnostics():
    from learning_os.store.contracts.json_schema import ContractValidationError, validate_contract

    def check(payload):
        validate_contract(REPO_ROOT, "research-evidence-v1.schema.json", payload)

    good = {"format": "evidence-v1", "state": "completed", "result": VALID_COMPACT}
    check(good)
    failure = {"format": "evidence-v1", "state": "failed", "failure": "timeout", "reason": None}
    check(failure)
    check(dict(failure, state="cancelled", failure="cancelled", reason="queued"))
    for bad in (
        dict(good, exit_code=0),
        dict(good, result={}),
        dict(failure, stderr_excerpt="text"),
        dict(failure, reason="queued"),
        dict(failure, state="cancelled"),
        dict(failure, result=VALID_COMPACT),
    ):
        with pytest.raises(ContractValidationError):
            check(bad)


def test_place_argument_schema_argv_and_conflicting_forms():
    from learning_os.adapters.research_executor import (
        RequestRefused,
        material_span_argv,
        parse_material_span_request,
    )
    from learning_os.adapters.research_tool_server import TOOL_INPUT_SCHEMA

    assert "place" in TOOL_INPUT_SCHEMA["properties"]

    req_handle = parse_material_span_request({"place": "0123456789ab:14"})
    assert material_span_argv(
        Path("/venv/python"), Path("/repo/tools/los.py"), Path("/data"), req_handle
    ) == [
        "/venv/python", "-I", "-B", "/repo/tools/los.py", "--root", "/data",
        "material-span", "0123456789ab:14", "--extract", "--compact",
    ]

    req_route = parse_material_span_request({"place": "route-abc123", "pages": "pdf p. 3"})
    assert material_span_argv(
        Path("/venv/python"), Path("/repo/tools/los.py"), Path("/data"), req_route
    ) == [
        "/venv/python", "-I", "-B", "/repo/tools/los.py", "--root", "/data",
        "material-span", "route-abc123", "--extract", "--pages", "pdf p. 3", "--compact",
    ]

    for bad in (
        {"place": "not-valid"},
        {"place": "0123456789ab:5-2"},
        {"place": "0123456789ab:3", "material": "a.pdf"},
        {"place": "0123456789ab:3", "pages": "pdf p. 3"},
    ):
        with pytest.raises(RequestRefused):
            parse_material_span_request(bad)


@pytest.mark.skipif(shutil.which("pdftoppm") is None, reason="needs pdftoppm")
def test_a_page_picture_is_one_image_item(mini_repo: Path) -> None:
    """Codex sees the page itself, never 170 KB of letters; anything but one page is refused."""
    _setup_demo_material(mini_repo)
    handle = "0123456789ab"

    class ByPath(ResearchExecutor):
        """The small world has no page index, so the handle is opened by its path."""

        def build_argv(self, request: MaterialSpanRequest) -> list[str]:
            argv = super().build_argv(request)
            at = argv.index(str(request.place))
            page = str(request.place).split(":")[1]
            return [*argv[:at], "--material", "demo/lecture-01.pdf", "--pages", f"pdf p. {page}", *argv[at + 1:]]

    executor = ByPath(
        mini_repo, core_root=REPO_ROOT, python=Path(sys.executable),
        limits=ExecutionLimits(timeout_s=30.0, max_stdout=1024), budget=ExecutionBudget(5),
    )
    input_stream, output, thread = _start_server(executor, response_format=RESPONSE_FORMAT_EVIDENCE_V1)
    asked = {
        "one": {"place": f"{handle}:1", "picture": True},
        "two pages": {"place": f"{handle}:1-2", "picture": True},
        "a route": {"place": _demo_route(mini_repo), "picture": True},
        "no such page": {"place": f"{handle}:9", "picture": True},
        "not a boolean": {"place": f"{handle}:1", "picture": "yes"},
    }
    try:
        for name, arguments in asked.items():
            input_stream.send({"jsonrpc": "2.0", "id": name, "method": "tools/call",
                               "params": {"name": "material_span", "arguments": arguments}})
        answers = {name: output.wait_for_id(name, timeout=40.0) for name in asked}
        assert not [answer["error"] for answer in answers.values() if "error" in answer]
        answers = {name: answer["result"] for name, answer in answers.items()}
    finally:
        _stop_server(input_stream, thread)
    drawn = answers.pop("one")
    assert drawn["isError"] is False, drawn
    assert [item["type"] for item in drawn["content"]] == ["image"]
    assert drawn["content"][0]["mimeType"] == "image/jpeg"
    assert base64.b64decode(drawn["content"][0]["data"]).startswith(b"\xff\xd8")
    said = {name: json.loads(answer["content"][0]["text"]) for name, answer in answers.items()}
    assert all(answer["isError"] for answer in answers.values())
    assert said["two pages"]["reason"] == said["a route"]["reason"] == "picture:needs_one_page"
    assert said["not a boolean"]["reason"] == "picture:not_a_boolean"
    assert said["no such page"]["failure"] == "exit_nonzero"


def test_every_reason_the_page_tool_can_give_fits_the_reply_schema() -> None:
    """A reason missing there reached Codex as "internal error": seen for page handles."""
    from learning_os.adapters.research_tool_server import _EVIDENCE_REASONS
    from learning_os.store.contracts.json_schema import validate_contract

    for failure, reasons in _EVIDENCE_REASONS.items():
        state = "cancelled" if failure.value == "cancelled" else "failed"
        for reason in sorted(reasons):
            validate_contract(REPO_ROOT, "research-evidence-v1.schema.json", {
                "format": "evidence-v1", "state": state, "failure": failure.value, "reason": reason,
            })
