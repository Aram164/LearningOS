"""Deterministic tests for Gemini's typed read and result boundaries."""
from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from learning_os.adapters.obsidian_chat_core import ChatRefusal
from learning_os.adapters.obsidian_chat_gemini_read import ReadEndpoint, ReadRefusal, serve
from learning_os.adapters.obsidian_chat_provider import (
    TURN_USAGE,
    VERIFIED_PROVIDERS,
    ProviderConfigError,
    get_provider,
)
from learning_os.adapters.obsidian_chat_provider_gemini import endpoint_profile, read_gemini_events

SESSION = "abe3c690-0a17-4ca7-9cce-6d3d722efed3"
ANSWER = '{"answer_markdown":"evidence p. 1","proposal":null}'


def _events(*events: dict[str, object]) -> tuple[str, list[object]]:
    read_fd, write_fd = os.pipe()
    payload = "".join(json.dumps(event) + "\n" for event in events)
    with os.fdopen(write_fd, "wb") as writer:
        writer.write(payload.encode())
    identities: list[object] = []
    with os.fdopen(read_fd, "rb") as reader:
        return read_gemini_events(reader, time.monotonic() + 2, identities.append), identities


def test_gemini_remains_unselectable() -> None:
    assert "gemini" not in VERIFIED_PROVIDERS
    with pytest.raises(ProviderConfigError, match="not verified"):
        get_provider("gemini")


def test_stream_accepts_only_final_answer_and_turn_usage() -> None:
    token = TURN_USAGE.set(None)
    try:
        answer, identities = _events(
            {"type": "init", "session_id": SESSION},
            {"type": "message", "role": "assistant", "delta": True, "content": "Looking up evidence."},
            {"type": "tool_use", "tool_name": "mcp_learningos_los_read"},
            {"type": "tool_result", "status": "success"},
            {"type": "message", "role": "assistant", "delta": True, "content": ANSWER[:20]},
            {"type": "message", "role": "assistant", "delta": True, "content": ANSWER[20:]},
            {"type": "result", "status": "success", "stats": {"input_tokens": 364, "output_tokens": 21}},
        )
        assert (answer, identities) == (ANSWER, [SESSION])
        assert TURN_USAGE.get() == {"input_tokens": 364, "output_tokens": 21}
    finally:
        TURN_USAGE.reset(token)


@pytest.mark.parametrize("tail", [
    [],
    [{"type": "result", "status": "error"}],
    [{"type": "message", "role": "assistant", "delta": True, "content": '{"proposal":null,"proposal":{}}'},
     {"type": "result", "status": "success"}],
    [{"type": "message", "session_id": "other", "role": "assistant", "delta": True, "content": ANSWER}],
    [{"type": "tool_use", "tool_name": "run_shell_command"}],
])
def test_stream_refuses_incomplete_or_unexpected_output(tail: list[dict[str, object]]) -> None:
    with pytest.raises(ChatRefusal):
        _events({"type": "init", "session_id": SESSION}, *tail)


def test_typed_reads_bind_scope_and_span_to_verified_locators(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    invocations: list[list[str]] = []
    endpoint = ReadEndpoint(tmp_path, "module-demo", "unit-demo", "workspace-demo")
    digest = "sha256:" + "1" * 64
    material = "course/book.pdf"

    def fake_run(argv: list[str]) -> str:
        invocations.append(argv)
        return json.dumps({"hits": [{"material_reference": {
            "material": material, "pages": "pdf p. 1", "file_sha256": digest,
        }}]})

    monkeypatch.setattr(endpoint, "_invoke", fake_run)
    with pytest.raises(ReadRefusal, match="verified material"):
        endpoint.read({"operation": "material-span", "argument": "../private.pdf"})
    with pytest.raises(ReadRefusal, match="optional argument"):
        endpoint.read({"operation": "material-search", "argument": "evidence", "unit": "unit-foreign"})
    with pytest.raises(ReadRefusal, match="Unknown read operation"):
        endpoint.read({"operation": "shell", "argument": "echo fixture"})
    endpoint.read({"operation": "material-search", "argument": "--user-supplied-query"})
    assert invocations[-1][-4:] == ["--unit", "unit-demo", "--", "--user-supplied-query"]
    endpoint.read({"operation": "material-span", "argument": material})
    assert invocations[-1][-3:] == [f"--material={material}", "--pages=pdf p. 1", f"--file-sha256={digest}"]
    endpoint.read({"operation": "research-context", "argument": "evidence", "mode": "hybrid"})
    assert invocations[-1][-4:] == ["--workspace", "workspace-demo", "--", "evidence"]


def test_endpoint_lists_one_tool_and_denies_another(tmp_path: Path) -> None:
    requests = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n' \
        b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"shell"}}\n'
    results = io.StringIO()
    serve(ReadEndpoint(tmp_path, "", "", ""), io.BytesIO(requests), results)
    tools, rejected = [json.loads(line) for line in results.getvalue().splitlines()]
    assert [tool["name"] for tool in tools["result"]["tools"]] == ["los_read"]
    assert rejected["error"]["code"] == -32601


@pytest.mark.skipif(sys.platform != "darwin", reason="Gemini endpoint uses Darwin Seatbelt")
def test_read_profile_effects(tmp_path: Path) -> None:
    world = tmp_path.resolve()
    repo = world / "repository"
    materials = world / "materials"
    view = world / "view"
    model = world / "model"
    scratch = world / "scratch"
    sibling = world / "sibling-view"
    raw = world / "reading-memory"
    provider = world / "provider-home"
    other_tmp = world / "unrelated-tmp"
    allowed = (repo, materials, view, model)
    denied = (sibling, raw, provider, other_tmp)
    for folder in (*allowed, *denied, scratch):
        folder.mkdir()
        (folder / "fixture").write_text("synthetic")
    (repo / "alias").symlink_to(provider / "fixture")
    profile = world / "read.sb"
    profile.write_text(endpoint_profile(repo, (view, model), scratch))
    with (tempfile.TemporaryDirectory(prefix="los-gemini-ipc-", dir="/private/tmp") as ipc_dir,
          socket.socket() as listener, socket.socket(socket.AF_UNIX) as ipc):
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        ipc_path = str(Path(ipc_dir) / "witness.sock")
        ipc.bind(ipc_path)
        ipc.listen()
        script = """
import os, socket, sys
from pathlib import Path
w = Path(sys.argv[1])
def denied(action):
    try:
        action()
    except PermissionError:
        return
    raise AssertionError('unexpected permission')
for name in ('repository', 'materials', 'view', 'model'):
    assert (w / name / 'fixture').read_text() == 'synthetic'
    denied(lambda: (w / name / 'changed').touch())
for path in ('sibling-view/fixture', 'reading-memory/fixture', 'provider-home/fixture',
             'unrelated-tmp/fixture', 'repository/alias'):
    denied(lambda: (w / path).read_bytes())
denied(lambda: (w / 'unrelated-tmp/changed').touch())
(w / 'scratch/witness').write_text('ok')
assert 'GEMINI_API_KEY' not in os.environ
denied(lambda: socket.create_connection(('127.0.0.1', int(sys.argv[2])), timeout=1))
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as dns_socket:
    denied(lambda: dns_socket.sendto(b'synthetic DNS socket check', ('127.0.0.1', int(sys.argv[2]))))
with socket.socket(socket.AF_UNIX) as ipc_socket:
    denied(lambda: ipc_socket.connect(sys.argv[3]))
"""
        interpreter = str(Path(sys.executable).resolve())
        child = subprocess.run(
            ["/usr/bin/sandbox-exec", "-f", str(profile), interpreter, "-B", "-I", "-c",
             script, str(world), str(port), ipc_path],
            check=False, capture_output=True, timeout=8, cwd=scratch,
            env={"PATH": "/usr/bin:/bin", "HOME": str(scratch), "TMPDIR": str(scratch)},
            text=True,
        )
    assert child.returncode == 0, child.stderr
    assert (scratch / "witness").read_text() == "ok"
    assert all(not (folder / "changed").exists() for folder in (*allowed, *denied))
