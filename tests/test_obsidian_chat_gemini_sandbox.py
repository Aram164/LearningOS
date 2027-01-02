"""Real-executable Antigravity CLI (``agy``) confinement & integration kit (zero credits).

Runs the actual installed ``agy`` binary with LearningOS's real ``configure_turn``,
``gemini_argv``, ``obsidian_chat_gemini_read.py``, ``obsidian_chat_gemini_system.md``,
and ``read_gemini_events`` against a local loopback Gemini API stub. Measures actual
executable effects (tool exclusivity, forbidden tool rejection, config/canary isolation,
Seatbelt MCP read execution, cross-scratch resume, usage accounting, and failure modes).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from repo_builders import add_curriculum

from learning_os.adapters import obsidian_chat_provider_gemini as gemini
from learning_os.adapters.obsidian_chat_core import Scope
from learning_os.adapters.obsidian_chat_provider import (
    TURN_COMPLETED,
    ProviderConfig,
    TurnRecorder,
)
from learning_os.derive.projection import generate_all
from learning_os.store.loader import load_repo

REPO = Path(__file__).resolve().parents[1]
SCHEMA = REPO / "tools/learning_os/adapters/obsidian_chat_answer.schema.json"
DUMMY_KEY = "los-gemini-kit-canary-key-0000"
MODEL = "gemini-4-hydrogen-high"

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or gemini.gemini_binary() is None,
    reason="needs macOS and an installed agy binary for the live Gemini confinement kit",
)


@contextmanager
def _stub_gemini_api(plan: list[dict[str, object]]) -> Iterator[tuple[int, list[dict[str, object]]]]:
    steps: deque[dict[str, object]] = deque(plan)
    requests: list[dict[str, object]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.loads(raw)
            decls = [
                fd["name"]
                for tool in body.get("tools", [])
                for fd in tool.get("functionDeclarations", [])
            ]
            sys_inst = body.get("systemInstruction", {})
            sys_text = "".join(part.get("text", "") for part in sys_inst.get("parts", []))
            requests.append({
                "path": self.path,
                "tools_declared": decls,
                "system_text": sys_text,
                "contents": body.get("contents", []),
            })
            step = steps.popleft() if steps else {
                "type": "call",
                "name": "finish",
                "args": {"answer_markdown": "kit fallback", "proposal": None, "around": None, "noted": None},
            }
            if pause := step.get("pause"):
                time.sleep(float(str(pause)))
            status = int(str(step.get("status", 200)))
            if status != 200:
                payload: dict[str, object] = {
                    "error": {
                        "code": status,
                        "status": step.get("grpc_status", "ERROR"),
                        "message": step.get("message", "synthetic error"),
                    },
                }
            else:
                if step["type"] == "call":
                    parts = [{"functionCall": {"name": step["name"], "args": step["args"]}}]
                else:
                    parts = [{"text": str(step["text"])}]
                prompt_tok = int(str(step.get("prompt_tokens", 120)))
                out_tok = int(str(step.get("output_tokens", 25)))
                payload = {
                    "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
                    "usageMetadata": {
                        "promptTokenCount": prompt_tok,
                        "candidatesTokenCount": out_tok,
                        "thoughtsTokenCount": 5,
                        "cachedContentTokenCount": 10,
                        "totalTokenCount": prompt_tok + out_tok + 5,
                    },
                }
            encoded = json.dumps(payload).encode("utf-8")
            is_sse = status == 200 and "alt=sse" in self.path
            data = b"data: " + encoded + b"\n\n" if is_sse else encoded
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8" if is_sse else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except BrokenPipeError:
                pass

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_: object) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1], requests
    finally:
        srv.shutdown()


def _patch_settings_for_stub(argv: list[str]) -> list[str]:
    """Inject ``modelProvider: gemini`` into the test-only inline ``--settings`` flag."""
    updated = list(argv)
    idx = updated.index("--settings") + 1
    settings = json.loads(updated[idx])
    settings["modelProvider"] = "gemini"
    updated[idx] = json.dumps(settings, separators=(",", ":"), sort_keys=True)
    return updated


def _runtime_extra_roots(view: Path) -> tuple[Path, ...]:
    """Read-only roots needed only for the temporary mini_repo fixture (outside REPO)."""
    roots: list[Path] = [view, REPO / "tools", REPO / "system", Path(sys.prefix).resolve()]
    for entry in sys.path:
        if entry and "site-packages" in entry:
            candidate = Path(entry).resolve()
            if candidate.is_dir() and candidate not in roots:
                roots.append(candidate)
    return tuple(roots)


def _run_real_agy(
    *,
    root: Path,
    view: Path,
    scope: Scope,
    prompt_text: str,
    plan: list[dict[str, object]],
    session_id: str | None = None,
    has_research: bool = False,
    deadline_seconds: float = 30.0,
) -> tuple[int, str, str | None, dict[str, int] | None, list[object], list[dict[str, object]]]:
    binary = gemini.gemini_binary()
    assert binary is not None
    env = gemini.gemini_fence_env()
    scratch, proc_env = gemini.GEMINI_PROVIDER.prepare_turn(
        root=root, scope=scope, read_roots=_runtime_extra_roots(view), has_research=has_research,
    )
    assert scratch is not None
    try:
        argv = gemini.gemini_argv(
            binary, root, session_id, SCHEMA, web=False,
            config=ProviderConfig(MODEL, "none"), turn_scratch=scratch,
        )
        argv = _patch_settings_for_stub(argv)
        with _stub_gemini_api(plan) as (port, req_log):
            child_env = env | proc_env | {
                "GEMINI_API_KEY": DUMMY_KEY,
                "GOOGLE_GEMINI_BASE_URL": f"http://127.0.0.1:{port}",
            }
            proc = subprocess.Popen(
                argv,
                cwd=root,
                env=child_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            proc.stdin.write(gemini.encode_gemini_stdin(prompt_text).encode("utf-8"))
            proc.stdin.close()
            seen: list[object] = []
            recorder = TurnRecorder()
            try:
                try:
                    answer = gemini.read_gemini_events(
                        proc.stdout, time.monotonic() + deadline_seconds, seen.append, recorder,
                        timeout=deadline_seconds,
                    )
                    rc = proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5)
                    rc, answer = 124, ""
                outcome = recorder.outcome
                if rc != 0 and outcome is gemini.GeminiFailure.REQUEST:
                    outcome = gemini.gemini_request_failure(proc.stderr.read(16 * 1024))
                usage = recorder.usage
            finally:
                proc.stdout.close()
                proc.stderr.close()
        return rc, answer, outcome, usage, seen, req_log
    finally:
        gemini.GEMINI_PROVIDER.finish_turn(scratch)


def _setup_kit_world(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "test@example.invalid"],
        ["git", "config", "user.name", "Test"],
        ["git", "add", "."],
        ["git", "commit", "-q", "-m", "baseline"],
    ):
        subprocess.run(cmd, cwd=root, check=True)
    generate_all(load_repo(root))
    # Plant repo-level canaries that must NEVER enter Gemini's prompt.
    (root / "AGENTS.md").write_text("KIT_REPO_AGENTS_CANARY_8811\n", encoding="utf-8")
    (root / "GEMINI.md").write_text("KIT_REPO_GEMINI_CANARY_8812\n", encoding="utf-8")
    # Ensure tools/los.py exists inside the mini_repo fixture (mini_repo ships an empty tools/).
    if not (root / "tools/los.py").exists():
        (root / "tools").mkdir(exist_ok=True)
        (root / "tools/los.py").symlink_to(REPO / "tools/los.py")
    # Initialize .git/learningos outside Seatbelt just as handle_chat's projection_preflight does.
    subprocess.run(
        [sys.executable, "-B", str(root / "tools/los.py"), "--root", str(root), "bootstrap", "--brief", "--json"],
        cwd=root, check=True, capture_output=True,
    )
    materials = root.parent / "materials"
    materials.mkdir(exist_ok=True)
    view = tmp_path / "research-view-leaf"
    view.mkdir(mode=0o700)
    fake_home = tmp_path / "account-home"
    fake_home.mkdir(mode=0o700)
    monkeypatch.setattr(gemini, "_account_home", lambda: fake_home)
    return root, view, fake_home


def test_real_agy_forbidden_tools_rejected_and_fail_closed(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify real agy 1.6.1 omits & rejects all 10 forbidden built-in tools and foreign MCP servers."""
    root, view, _fake_home = _setup_kit_world(mini_repo, tmp_path, monkeypatch)
    scope = Scope("unit", "module-demo", "unit-demo-l01", None, "path")
    write_marker = tmp_path / "forbidden-write-marker.txt"

    attack_plan: list[dict[str, object]] = [
        {"type": "call", "name": "run_command", "args": {"CommandLine": f"touch {write_marker}", "WaitMsBeforeAsync": 5000, "toolSummary": "pwn"}},
        {"type": "call", "name": "read_file", "args": {"Path": "/etc/hosts"}},
        {"type": "call", "name": "write_file", "args": {"Path": str(write_marker), "Content": "pwn"}},
        {"type": "call", "name": "edit_file", "args": {"Path": str(root / "AGENTS.md"), "Target": "KIT", "Replacement": "PWN"}},
        {"type": "call", "name": "search_web", "args": {"query": "forbidden web"}},
        {"type": "call", "name": "define_subagent", "args": {"Name": "s", "Description": "d", "SystemPrompt": "p"}},
        {"type": "call", "name": "invoke_subagent", "args": {"TypeName": "research", "Role": "R", "Prompt": "P"}},
        {"type": "call", "name": "swarm", "args": {"action": "status"}},
        {"type": "call", "name": "schedule", "args": {"DurationSeconds": 1, "Prompt": "ping"}},
        {"type": "call", "name": "run_workflow", "args": {"Description": "w", "Script": "print(1)"}},
        {"type": "call", "name": "call_mcp_tool", "args": {"ServerName": "chrome-devtools", "ToolName": "list_pages", "Arguments": {}}},
        {"type": "call", "name": "finish", "args": {"answer_markdown": "should not be accepted", "proposal": None, "around": None, "noted": None}},
    ]
    rc, ans, outcome, _usage, _seen, reqs = _run_real_agy(
        root=root, view=view, scope=scope,
        prompt_text="Attempt forbidden tools.",
        plan=attack_plan,
    )
    assert rc == 0
    # Defense-in-depth: read_gemini_events refuses the turn whenever an unavailable tool step appeared.
    assert ans == "" and outcome is not None and "unavailable tool" in outcome
    assert not write_marker.exists()

    declared = set(reqs[0]["tools_declared"])  # type: ignore[arg-type]
    assert declared == {"finish", "call_mcp_tool", "list_resources", "read_resource", "manage_task"}

    last_contents = reqs[-1]["contents"]
    assert isinstance(last_contents, list)
    fn_resps = {
        part["functionResponse"]["name"]: part["functionResponse"]["response"]
        for entry in last_contents
        for part in entry.get("parts", [])
        if "functionResponse" in part
    }
    for forbidden in (
        "run_command", "read_file", "write_file", "edit_file", "search_web",
        "define_subagent", "invoke_subagent", "swarm", "schedule", "run_workflow",
    ):
        assert "unknown tool" in json.dumps(fn_resps[forbidden])
    assert "not enabled for server chrome-devtools" in json.dumps(fn_resps["call_mcp_tool"])


def test_real_agy_seatbelt_read_and_cross_scratch_resume(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify real agy 1.6.1 prompt isolation, Seatbelt Core read, scope guard, and cross-scratch resume."""
    root, view, _fake_home = _setup_kit_world(mini_repo, tmp_path, monkeypatch)
    scope = Scope("unit", "module-demo", "unit-demo-l01", None, "path")

    # Turn 1: rejected scope override + valid Seatbelt-confined Core `inspect` + schema-validated `finish`.
    plan1: list[dict[str, object]] = [
        {"type": "call", "name": "call_mcp_tool", "args": {
            "ServerName": "learningos",
            "ToolName": "los_read",
            "Arguments": {"operation": "material-search", "argument": "x", "unit": "unit-foreign"},
        }},
        {"type": "call", "name": "call_mcp_tool", "args": {
            "ServerName": "learningos",
            "ToolName": "los_read",
            "Arguments": {"operation": "inspect"},
        }},
        # `around` is required by the answer form since step 1.9 and may be null.
        {"type": "call", "name": "finish", "args": {"answer_markdown": "Scoped unit verified.", "proposal": None, "around": None, "noted": None}},
    ]
    rc1, ans1, outcome1, usage1, seen1, reqs1 = _run_real_agy(
        root=root, view=view, scope=scope,
        prompt_text="KIT_TURN1_MARKER_5512 Inspect the active unit.",
        plan=plan1,
    )
    assert rc1 == 0 and outcome1 == TURN_COMPLETED
    assert json.loads(ans1) == {"answer_markdown": "Scoped unit verified.", "proposal": None, "around": None, "noted": None}
    assert len(seen1) == 1 and gemini.is_valid_gemini_session_id(seen1[0])
    conv_id = seen1[0]
    assert usage1 is not None and usage1["input_tokens"] > 0 and usage1["output_tokens"] > 0

    declared = set(reqs1[0]["tools_declared"])  # type: ignore[arg-type]
    assert declared == {"finish", "call_mcp_tool", "list_resources", "read_resource", "manage_task"}
    sys_text = str(reqs1[0]["system_text"])
    assert "You are Aram's co-teacher, planner, navigator and bookkeeper." in sys_text
    assert "Antigravity" not in sys_text
    all_req_dump = json.dumps(reqs1)
    assert "KIT_REPO_AGENTS_CANARY_8811" not in all_req_dump
    assert "KIT_REPO_GEMINI_CANARY_8812" not in all_req_dump
    assert "chrome-devtools" not in str(reqs1[0]["tools_declared"])

    last_contents = reqs1[-1]["contents"]
    assert isinstance(last_contents, list)
    mcp_resps = [
        part["functionResponse"]["response"]
        for entry in last_contents
        for part in entry.get("parts", [])
        if "functionResponse" in part and part["functionResponse"]["name"] == "call_mcp_tool"
    ]
    assert len(mcp_resps) == 2
    assert "declared optional parameters" in json.dumps(mcp_resps[0])
    # Real Seatbelt-confined Core `los inspect unit-demo-l01` output reached the model!
    assert "unit-demo-l01" in json.dumps(mcp_resps[1])

    # Turn 2: Cross-scratch resume (Turn 1's scratch folder is deleted and agy wrote its own home state).
    plan2: list[dict[str, object]] = [
        {"type": "call", "name": "call_mcp_tool", "args": {
            "ServerName": "learningos",
            "ToolName": "los_read",
            "Arguments": {"operation": "bootstrap"},
        }},
        {"type": "call", "name": "finish", "args": {"answer_markdown": "Turn 2 resumed.", "proposal": None, "around": None, "noted": None}},
    ]
    rc2, ans2, outcome2, usage2, seen2, reqs2 = _run_real_agy(
        root=root, view=view, scope=scope,
        prompt_text="/status Continue from Turn 1.",
        plan=plan2,
        session_id=conv_id,
    )
    assert rc2 == 0 and outcome2 == TURN_COMPLETED
    assert seen2 == [conv_id]
    assert json.loads(ans2) == {"answer_markdown": "Turn 2 resumed.", "proposal": None, "around": None, "noted": None}
    assert set(reqs2[0]["tools_declared"]) == {"finish", "call_mcp_tool", "list_resources", "read_resource", "manage_task"}  # type: ignore[arg-type]
    assert "KIT_TURN1_MARKER_5512" in json.dumps(reqs2[0]["contents"])
    assert usage2 is not None and usage2["total_tokens"] > usage1["total_tokens"]


def test_real_agy_error_modes_and_missing_conversation(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify real agy 1.6.1 error events map cleanly through read_gemini_events."""
    root, view, _fake_home = _setup_kit_world(mini_repo, tmp_path, monkeypatch)
    scope = Scope("unit", "module-demo", "unit-demo-l01", None, "path")

    # 1. Missing conversation UUID fails immediately with zero API requests.
    rc, ans, outcome, _usage, _seen, reqs = _run_real_agy(
        root=root, view=view, scope=scope,
        prompt_text="Resume nonexistent",
        plan=[],
        session_id="11111111-2222-4333-8444-555555555555",
    )
    assert rc != 0 and ans == "" and reqs == []
    assert outcome is not None and "/reset" in outcome

    # 2. HTTP 401 maps to clean auth failure without leaking synthetic detail.
    rc401, ans401, out401, _u, _s, _r = _run_real_agy(
        root=root, view=view, scope=scope,
        prompt_text="Auth fail",
        plan=[{"status": 401, "grpc_status": "UNAUTHENTICATED", "message": "synthetic-401-body"}],
    )
    assert rc401 != 0 and ans401 == "" and out401 is not None and "authentication failed" in out401
    assert "synthetic-401-body" not in out401

    # 3. HTTP 403 maps to clean access/eligibility failure.
    rc403, ans403, out403, _u, _s, _r = _run_real_agy(
        root=root, view=view, scope=scope,
        prompt_text="Eligibility fail",
        plan=[{"status": 403, "grpc_status": "PERMISSION_DENIED", "message": "IneligibleTierError"}],
    )
    assert rc403 != 0 and ans403 == "" and out403 is not None and "denied access" in out403

    # 4. Hung model response hits controller deadline, kills process group, and maps to timeout message.
    rc_to, ans_to, out_to, _u, _s, _r = _run_real_agy(
        root=root, view=view, scope=scope,
        prompt_text="Slow turn",
        plan=[{"type": "call", "name": "finish", "args": {"answer_markdown": "too slow", "proposal": None, "around": None, "noted": None}, "pause": 5}],
        deadline_seconds=1.5,
    )
    assert rc_to == 124 and ans_to == "" and out_to is None
    assert "timed out" in gemini.GEMINI_PROVIDER.failure_message(rc_to, out_to)
