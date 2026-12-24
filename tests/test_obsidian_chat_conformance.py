"""Cross-provider conformance characterization driven through the real registry and synthetic executables.

Every scenario exercises ``handle_chat`` (or ``codex_obsidian.main``) without provider injection so
admission, config validation, binary discovery, environment/home checks, preparation, event reading,
usage persistence, research exposure, proposal governance, and resource cleanup are verified together.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import codex_obsidian
import pytest
import test_research_memory as trm
import yaml
from repo_builders import add_curriculum

from learning_os.adapters import (
    obsidian_chat,
    obsidian_chat_evidence,
    obsidian_chat_provider,
    obsidian_chat_provider_claude,
    obsidian_chat_provider_gemini,
)
from learning_os.adapters.obsidian_chat import ChatRequest, handle_chat, receipt_index
from learning_os.adapters.obsidian_chat_core import (
    ChatContext,
    chat_lock,
    write_private,
)
from learning_os.adapters.obsidian_chat_core import (
    load_map as core_load_map,
)
from learning_os.adapters.obsidian_chat_provider import (
    TURN_COMPLETED,
    TURN_EVIDENCE,
    TURN_PROGRESS,
    TurnRecorder,
)
from learning_os.store.materials.research_store import DELEGATION_RELPATH
from learning_os.store.receipt_chain import load_receipts

PROVIDERS = ("codex", "claude", "gemini")
SYNTHETIC_CLAUDE_TOKEN = "sk-ant-oat01-SYNTHETIC-CONFORMANCE-ONLY"
NONCE = "c" * 43
UUID_1 = "11111111-1111-4111-8111-111111111111"
UUID_2 = "22222222-2222-4222-8222-222222222222"
UUID_3 = "33333333-3333-4333-8333-333333333333"
UUID_OTHER = "99999999-9999-4999-8999-999999999999"


def _make_modern_study_map(root: Path) -> None:
    path = root / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    for stage in data["stages"]:
        if stage["id"] == "stage-demo":
            stage["status"] = "active"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _request(
    root: Path,
    message: str,
    *,
    chat_id: str,
    resume: bool = False,
    active_file_path: str | None = None,
    active_file_text: str | None = None,
    selection: str | None = None,
) -> ChatRequest:
    return ChatRequest(
        chat_id=chat_id,
        resume=resume,
        nonce=NONCE,
        user_message=message,
        context=ChatContext(
            vault_path=root.resolve(),
            active_file_path=active_file_path,
            active_file_text=active_file_text,
            selection=selection,
            cursor=None,
        ),
    )


def _write_synthetic_cli(
    bin_dir: Path,
    provider: str,
    control_path: Path,
    log_path: Path,
) -> Path:
    """Create a credential-blind synthetic executable speaking one provider's wire format."""
    script_path = bin_dir / f"fake-{provider}"
    body = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import json, os, signal, sys, time
        from pathlib import Path

        PROVIDER = {provider!r}
        CONTROL = Path({str(control_path)!r})
        LOG = Path({str(log_path)!r})
        argv = sys.argv[1:]

        if argv == ["--version"]:
            if PROVIDER == "codex":
                print("codex-cli 0.179.0")
            elif PROVIDER == "claude":
                print("2.1.283 (Claude Code)")
            else:
                print("1.6.1")
            sys.exit(0)
        if PROVIDER == "gemini" and argv == ["--no-server", "login", "--status"]:
            cfg = json.loads(CONTROL.read_text(encoding="utf-8")) if CONTROL.exists() else {{}}
            sys.exit(int(cfg.get("gemini_login_rc", 0)))

        # Credential-blind: close Claude's inherited token pipe without reading or logging it.
        fd_raw = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR")
        if fd_raw and fd_raw.isdigit():
            try:
                os.close(int(fd_raw))
            except OSError:
                pass

        stdin_text = sys.stdin.read()
        cfg = json.loads(CONTROL.read_text(encoding="utf-8")) if CONTROL.exists() else {{}}
        queue = cfg.get("queue", [])
        scenario = queue.pop(0) if queue else cfg.get("default", {{}})
        if "queue" in cfg:
            CONTROL.write_text(json.dumps(cfg), encoding="utf-8")

        scratch = os.environ.get("CLAUDE_CODE_TMPDIR") or (os.environ.get("TMPDIR") if PROVIDER == "gemini" else None)
        entry = {{
            "provider": PROVIDER,
            "argv": argv,
            "cwd": os.getcwd(),
            "stdin": stdin_text,
            "scratch": scratch,
            "research_view": os.environ.get("LOS_RESEARCH_VIEW"),
            "has_gemini_agent": (Path(os.getcwd()) / ".agents/agents/learningos/agent.md").is_file(),
            "has_gemini_mcp": (Path(os.getcwd()) / ".agents/mcp_config.json").is_file(),
        }}
        with LOG.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\\n")

        def emit(obj):
            if isinstance(obj, str):
                sys.stdout.write(obj)
            else:
                sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()

        session_id = scenario.get("session_id", {UUID_1!r})
        answer_md = scenario.get("answer_markdown", f"Answer from {{PROVIDER}}")
        proposal = scenario.get("proposal")
        structured = {{"answer_markdown": answer_md, "proposal": proposal}}
        usage = scenario.get("usage", {{"input_tokens": 100, "output_tokens": 20}})
        mode = scenario.get("mode", "ok")

        if scenario.get("mutate_file"):
            target = Path(scenario["mutate_file"])
            target.write_text("UNAUTHORIZED MUTATION\\n", encoding="utf-8")

        if mode == "interrupt_before_init":
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
            sys.exit(143)

        if mode == "oversize_with_newline":
            emit("x" * (int(scenario.get("oversize_bytes", 1024)) + 16) + "\\n")
            sys.exit(0)

        if mode == "oversize_no_newline":
            emit("x" * (int(scenario.get("oversize_bytes", 1024)) + 16))
            sys.exit(0)

        # Emit session init
        if PROVIDER == "codex":
            emit({{"type": "thread.started", "thread_id": session_id}})
            emit({{"type": "turn.started"}})
            if scenario.get("progress"):
                emit({{"type": "item.started", "item": {{"type": "command_execution", "command": "los inspect unit-demo-l01"}}}})
            if scenario.get("mcp_evidence"):
                emit({{"type": "item.started", "item": {{"id": "m1", "type": "mcp_tool_call", "server": "learningos_research", "tool": "material_span", "arguments": {{}}}}}})
        elif PROVIDER == "claude":
            emit({{"type": "system", "subtype": "init", "session_id": session_id, "tools": ["Bash", "StructuredOutput"]}})
            if scenario.get("progress"):
                emit({{"type": "assistant", "session_id": session_id, "message": {{"content": [{{"type": "tool_use", "name": "Bash", "input": {{"command": "los inspect unit-demo-l01"}}}}]}}}})
        else:
            emit({{"event": "init", "conversation_id": session_id, "init": {{}}}})
            if scenario.get("progress"):
                emit({{"event": "step_update", "step_update": {{"conversation_id": session_id, "state": "ACTIVE", "step_type": "tool", "tool_name": "call_mcp_tool", "tool_info": {{"parameters": {{"ServerName": "learningos", "ToolName": "los_read", "Arguments": {{"operation": "inspect"}}}}}}}}}})

        if mode == "interrupt_after_init":
            sys.exit(143)

        if mode == "eof_no_terminal":
            if PROVIDER == "codex":
                emit({{"type": "item.completed", "item": {{"type": "agent_message", "text": json.dumps(structured)}}}})
            sys.exit(0)

        if mode == "error_after_usage":
            if PROVIDER == "codex":
                emit({{"type": "item.completed", "item": {{"type": "agent_message", "text": json.dumps(structured)}}}})
                emit({{"type": "turn.failed", "error": {{"message": "synthetic failure"}}}})
                emit({{"type": "turn.completed", "usage": usage}})
            elif PROVIDER == "claude":
                emit({{"type": "result", "subtype": "error_during_execution", "is_error": True,
                       "terminal_reason": "api_error", "api_error_status": 503,
                       "session_id": session_id, "usage": usage}})
            else:
                emit({{"event": "result", "result": {{"conversation_id": session_id, "status": "ERROR",
                       "finished_reason": "error", "usage": usage}}}})
            sys.exit(1)

        if mode == "late_completion":
            if PROVIDER == "codex":
                emit({{"type": "turn.failed", "error": {{"message": "earlier failure"}}}})
                emit({{"type": "item.completed", "item": {{"type": "agent_message", "text": json.dumps(structured)}}}})
                emit({{"type": "turn.completed", "usage": usage}})
            elif PROVIDER == "claude":
                emit({{"type": "result", "subtype": "success", "is_error": False, "session_id": session_id,
                       "structured_output": structured, "usage": usage}})
                emit({{"type": "assistant", "session_id": session_id, "message": {{"content": []}}}})
            else:
                emit({{"event": "result", "result": {{"conversation_id": session_id, "status": "SUCCESS",
                       "structured_output": structured, "usage": usage}}}})
                emit({{"event": "step_update", "step_update": {{"conversation_id": session_id, "step_type": "agent_response"}}}})
            sys.exit(0)

        if mode == "zero_usage_ok":
            usage = {{"input_tokens": 0, "output_tokens": 0}}
        elif mode == "missing_usage_ok":
            usage = None

        # Normal completion
        if PROVIDER == "codex":
            emit({{"type": "item.completed", "item": {{"type": "agent_message", "text": json.dumps(structured)}}}})
            tc = {{"type": "turn.completed"}}
            if usage is not None:
                tc["usage"] = usage
            emit(tc)
        elif PROVIDER == "claude":
            res = {{
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "session_id": session_id,
                "structured_output": structured,
            }}
            if usage is not None:
                res["usage"] = usage
            emit(res)
        else:
            res = {{
                "conversation_id": session_id,
                "status": "SUCCESS",
                "structured_output": structured,
            }}
            if usage is not None:
                res["usage"] = usage
            emit({{"event": "result", "result": res}})
        sys.exit(int(scenario.get("exit_code", 0)))
        """
    )
    script_path.write_text(body, encoding="utf-8")
    script_path.chmod(0o700)
    return script_path


class ConformanceWorld:
    def __init__(
        self,
        root: Path,
        state_dir: Path,
        account_home: Path,
        control_path: Path,
        log_path: Path,
        binaries: dict[str, Path],
    ) -> None:
        self.root = root
        self.state_dir = state_dir
        self.account_home = account_home
        self.control_path = control_path
        self.log_path = log_path
        self.binaries = binaries

    def set_config(self, payload: dict[str, object] | str) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        text = payload if isinstance(payload, str) else json.dumps(payload)
        (self.state_dir / "config.json").write_text(text, encoding="utf-8")

    def set_scenarios(self, *scenarios: dict[str, object], default: dict[str, object] | None = None) -> None:
        data: dict[str, object] = {"queue": list(scenarios)}
        if default is not None:
            data["default"] = default
        self.control_path.write_text(json.dumps(data), encoding="utf-8")

    def launches(self) -> list[dict[str, object]]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def request(
        self,
        message: str,
        *,
        chat_id: str,
        resume: bool = False,
        active_file_path: str | None = None,
        active_file_text: str | None = None,
        selection: str | None = None,
    ) -> ChatRequest:
        return _request(
            self.root,
            message,
            chat_id=chat_id,
            resume=resume,
            active_file_path=active_file_path,
            active_file_text=active_file_text,
            selection=selection,
        )


def _setup_conformance_world(
    mini_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_research: bool = False,
) -> ConformanceWorld:
    if with_research:
        world = trm._setup_world(mini_repo)
    else:
        add_curriculum(mini_repo)
        world = mini_repo.resolve()
    _make_modern_study_map(world)
    codex_dir = world / ".codex"
    codex_dir.mkdir(exist_ok=True)
    (codex_dir / "config.toml").write_text(
        'model = "fixture-codex"\nmodel_reasoning_effort = "high"\n', encoding="utf-8",
    )
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "test@example.invalid"],
        ["git", "config", "user.name", "Test"],
        ["git", "add", "."],
        ["git", "commit", "-q", "-m", "baseline"],
    ):
        subprocess.run(cmd, cwd=world, check=True)

    state_dir = tmp_path / "chat-state"
    state_dir.mkdir(mode=0o700)
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state_dir))

    account_home = tmp_path / "account-home"
    account_home.mkdir(mode=0o700)
    secrets_dir = account_home / ".config/learningos"
    secrets_dir.mkdir(parents=True)
    secrets_dir.chmod(0o700)
    token_file = secrets_dir / "claude_study_token"
    token_file.write_text(SYNTHETIC_CLAUDE_TOKEN + "\n", encoding="utf-8")
    token_file.chmod(0o600)

    monkeypatch.setattr(obsidian_chat_provider_claude, "_account_home", lambda: account_home)
    monkeypatch.setattr(obsidian_chat_provider_gemini, "_account_home", lambda: account_home)
    obsidian_chat_provider._CODEX_VERSION_CACHE.clear()
    obsidian_chat_provider_claude._VERSION_CACHE.clear()
    obsidian_chat_provider_gemini._VERSION_CACHE.clear()
    if sys.platform != "darwin":
        # Portable CI shards run on Ubuntu: keep global sys untouched while letting Gemini
        # materialize its workspace/profile config so cross-provider scenarios execute without skips.
        monkeypatch.setattr(
            obsidian_chat_provider_gemini,
            "sys",
            SimpleNamespace(platform="darwin", base_prefix=sys.base_prefix, executable=sys.executable),
        )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(mode=0o700)
    control_path = tmp_path / "control.json"
    log_path = tmp_path / "launches.jsonl"
    binaries = {
        name: _write_synthetic_cli(bin_dir, name, control_path, log_path)
        for name in PROVIDERS
    }
    monkeypatch.setenv("LEARNINGOS_CODEX_BIN", str(binaries["codex"]))
    monkeypatch.setenv("LEARNINGOS_CLAUDE_BIN", str(binaries["claude"]))
    monkeypatch.setenv("LEARNINGOS_GEMINI_BIN", str(binaries["gemini"]))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    return ConformanceWorld(world, state_dir, account_home, control_path, log_path, binaries)


def _assert_no_leftover_views(state_dir: Path) -> None:
    rv = state_dir / "research-view"
    if rv.exists():
        assert not list(rv.rglob("VIEW.json"))


def test_provider_admission_config_revocation_and_legacy_launcher(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify v1/v2/invalid configs, Gemini default-off, opt-in revocation on active chats, and legacy launcher."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch)

    # 1. Default config (absent): Gemini /use is refused; /status leaves Gemini home uncreated.
    cid_off = str(uuid4())
    assert handle_chat(world.root, world.request("/use gemini", chat_id=cid_off)) == 0
    assert "Gemini is not verified for this chat yet." in capsys.readouterr().out
    assert not (world.account_home / obsidian_chat_provider_gemini.GEMINI_HOME_REL).exists()
    assert world.launches() == []

    # 2. v1 config works for Codex and rejects unknown fields.
    world.set_config({"schema": "learningos-chat-config/1", "web_search": False})
    world.set_scenarios({"session_id": UUID_1, "answer_markdown": "v1 codex ok"})
    cid_v1 = str(uuid4())
    assert handle_chat(world.root, world.request("Hello v1", chat_id=cid_v1)) == 0
    assert "v1 codex ok" in capsys.readouterr().out
    assert len(world.launches()) == 1 and world.launches()[-1]["provider"] == "codex"

    # 3. Invalid config refuses model turn & /use gemini while /status and log: continue working.
    world.set_config('{"schema":"learningos-chat-config/2","experimental_gemini":true,"experimental_gemini":false}')
    cid_bad = str(uuid4())
    assert handle_chat(world.root, world.request("Model blocked", chat_id=cid_bad)) == 0
    assert "chat configuration could not be read" in capsys.readouterr().out
    assert handle_chat(world.root, world.request("/status", chat_id=cid_bad, resume=True)) == 0
    assert "Chat configuration: refused" in capsys.readouterr().out
    assert handle_chat(world.root, world.request("/use gemini", chat_id=cid_bad, resume=True)) == 0
    assert "Gemini is not verified for this chat yet." in capsys.readouterr().out
    assert handle_chat(world.root, world.request("log: offline works", chat_id=cid_bad, resume=True)) == 0
    assert "Logged to your inbox:" in capsys.readouterr().out
    assert len(world.launches()) == 1

    # 4. Enable experimental Gemini, start a session, then revoke opt-in: active Gemini session refuses with no fallback.
    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": "codex",
        "experimental_gemini": True,
    })
    world.set_scenarios({"session_id": UUID_1, "answer_markdown": "Gemini active"})
    cid_gem = str(uuid4())
    assert handle_chat(world.root, world.request("/use gemini", chat_id=cid_gem)) == 0
    assert "Using gemini (experimental)" in capsys.readouterr().out
    assert handle_chat(world.root, world.request("Start Gemini", chat_id=cid_gem, resume=True)) == 0
    assert "Gemini active" in capsys.readouterr().out
    assert len(world.launches()) == 2 and world.launches()[-1]["provider"] == "gemini"

    # Revoke experimental_gemini -> resumed turn refuses without launching any provider.
    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": "codex",
        "experimental_gemini": False,
    })
    assert handle_chat(world.root, world.request("After revocation", chat_id=cid_gem, resume=True)) == 0
    assert "Gemini is not verified for this chat yet." in capsys.readouterr().out
    assert len(world.launches()) == 2
    assert handle_chat(world.root, world.request("/status", chat_id=cid_gem, resume=True)) == 0
    status_out = capsys.readouterr().out
    assert "- Provider: gemini; conversation" in status_out
    assert "experimental (disabled" in status_out
    assert len(world.launches()) == 2

    # 5. Legacy launcher (tools/codex_obsidian.py without --protocol) refuses Claude and Gemini before launch.
    monkeypatch.setattr(codex_obsidian, "ROOT", world.root)
    for blocked_provider, extra in (("claude", {}), ("gemini", {"experimental_gemini": True})):
        world.set_config({"schema": "learningos-chat-config/2", "provider": blocked_provider, **extra})
        assert codex_obsidian.main(["Explain"]) == 2
        err = capsys.readouterr().err
        assert "LearningOS:" in err
    assert len(world.launches()) == 2


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_provider_lifecycle_status_selection_resume_switch_and_reset(
    mini_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider_name: str,
) -> None:
    """Cross every provider through /status, /use, first & resumed turns, switch refusal, changed default, cross-provider ID, and /reset!."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch)
    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": "codex",
        "experimental_gemini": True,
    })
    other_provider = "claude" if provider_name != "claude" else "codex"
    cid = str(uuid4())

    # 1. First /status: zero launches, no map, no usage, no Gemini home initialized if absent.
    assert handle_chat(world.root, world.request("/status", chat_id=cid)) == 0
    fresh_status = capsys.readouterr().out
    assert "no model ran" in fresh_status
    assert "no conversation yet" in fresh_status
    assert world.launches() == []
    assert not (world.state_dir / "chats" / f"{world.request('', chat_id=cid).key}.json").exists()
    assert not (world.account_home / obsidian_chat_provider_gemini.GEMINI_HOME_REL).exists()

    # 2. Select provider via /use.
    assert handle_chat(world.root, world.request(f"/use {provider_name}", chat_id=cid)) == 0
    assert f"Using {provider_name}" in capsys.readouterr().out
    assert world.launches() == []

    # 3. First question (resume=True after /use) with Unicode note + selection.
    note_a = "Über ∑ 🧠 body A"
    world.set_scenarios(
        {
            "session_id": UUID_1,
            "answer_markdown": f"{provider_name} turn 1",
            "usage": {"input_tokens": 120, "output_tokens": 30},
        },
        {
            "session_id": UUID_1,
            "answer_markdown": f"{provider_name} turn 2",
            "usage": {"input_tokens": 260, "output_tokens": 55},
        },
        {
            "session_id": UUID_2,
            "answer_markdown": f"{other_provider} fresh turn",
            "usage": {"input_tokens": 80, "output_tokens": 15},
        },
    )
    req1 = world.request(
        "Question 1", chat_id=cid, resume=True,
        active_file_path="notes/a.md", active_file_text=note_a, selection="Sel 1",
    )
    assert handle_chat(world.root, req1) == 0
    out1 = capsys.readouterr().out
    assert f"Chat id: {cid}" in out1 and f"{provider_name} turn 1" in out1
    assert len(world.launches()) == 1
    first_launch = world.launches()[0]
    assert first_launch["provider"] == provider_name
    assert note_a in first_launch["stdin"] and "Sel 1" in first_launch["stdin"]
    if provider_name == "gemini":
        assert first_launch["has_gemini_agent"] is True and first_launch["has_gemini_mcp"] is True
    if first_launch["scratch"]:
        assert not Path(str(first_launch["scratch"])).exists()
    _assert_no_leftover_views(world.state_dir)

    saved = core_load_map(world.state_dir, req1)
    assert saved is not None and saved.state == "ready" and saved.provider == provider_name and saved.thread_id == UUID_1
    if provider_name == "claude":
        sidecar = world.state_dir / "claude" / f"{req1.key}.json"
        assert sidecar.is_file() and stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    elif provider_name == "gemini":
        sidecar = world.state_dir / "gemini" / f"{req1.key}.json"
        assert sidecar.is_file() and stat.S_IMODE(sidecar.stat().st_mode) == 0o600

    # 4. Change default provider in config.json; active conversation MUST stay bound to provider_name.
    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": other_provider,
        "experimental_gemini": True,
    })
    req2 = world.request(
        "Question 2", chat_id=cid, resume=True,
        active_file_path="notes/a.md", active_file_text=note_a, selection="Sel 2",
    )
    assert handle_chat(world.root, req2) == 0
    assert f"{provider_name} turn 2" in capsys.readouterr().out
    assert len(world.launches()) == 2 and world.launches()[-1]["provider"] == provider_name
    if provider_name == "codex":
        assert "The open note is unchanged: notes/a.md" in world.launches()[-1]["stdin"]
        assert note_a not in world.launches()[-1]["stdin"]
    else:
        # Open note is sent in full again for Claude and Gemini (no open-note deduplication).
        assert note_a in world.launches()[-1]["stdin"]
    assert "Sel 2" in world.launches()[-1]["stdin"]

    # 5. Active /status verifies provider, turns, and cumulative vs per-turn usage wording with zero launches.
    assert handle_chat(world.root, world.request("/status", chat_id=cid, resume=True)) == 0
    active_status = capsys.readouterr().out
    assert len(world.launches()) == 2
    assert f"- Provider: {provider_name}; conversation {UUID_1[:8]}, 2 turn(s)" in active_status
    if provider_name == "claude":
        assert "for the last turn, summed over all its calls" in active_status
    else:
        assert "cumulative for this conversation" in active_status
        assert "the last turn added 140 input tokens" in active_status

    # 6. Active /use refusal without launching or mutating map.
    assert handle_chat(world.root, world.request(f"/use {other_provider}", chat_id=cid, resume=True)) == 0
    assert "Cannot switch provider" in capsys.readouterr().out
    assert len(world.launches()) == 2
    assert core_load_map(world.state_dir, req2).provider == provider_name  # type: ignore[union-attr]

    # 7. Cross-provider identity isolation: same UUID cannot masquerade across Claude/Gemini sidecars.
    if provider_name in ("claude", "gemini"):
        other_sidecar_provider = "gemini" if provider_name == "claude" else "claude"
        map_path = world.state_dir / "chats" / f"{req1.key}.json"
        original_map = map_path.read_bytes()
        hijacked = json.loads(original_map)
        hijacked["provider"] = other_sidecar_provider
        map_path.write_bytes(json.dumps(hijacked).encode())
        assert handle_chat(world.root, world.request("Cross-provider hijack", chat_id=cid, resume=True)) == 0
        hijack_out = capsys.readouterr().out
        assert "session state is missing" in hijack_out
        assert len(world.launches()) == 2
        map_path.write_bytes(original_map)

    # 8. /reset! (with punctuation) clears map, usage, sidecars, and any legacy claude-notes marker.
    legacy_marker = world.state_dir / "claude-notes" / f"{req1.key}.json"
    write_private(legacy_marker, b'{"schema":"learningos-chat-claude-note/1"}\n')
    assert handle_chat(world.root, world.request("/reset!", chat_id=cid, resume=True)) == 0
    assert "Reset." in capsys.readouterr().out
    assert not (world.state_dir / "usage" / f"{req1.key}.json").exists()
    assert not (world.state_dir / "claude" / f"{req1.key}.json").exists()
    assert not (world.state_dir / "gemini" / f"{req1.key}.json").exists()
    assert not legacy_marker.exists()

    # 9. Fresh retry after /reset! switches to other_provider cleanly.
    assert handle_chat(world.root, world.request(f"/use {other_provider}", chat_id=cid, resume=True)) == 0
    capsys.readouterr()
    assert handle_chat(world.root, world.request("Fresh after reset", chat_id=cid, resume=True)) == 0
    assert f"{other_provider} fresh turn" in capsys.readouterr().out
    assert len(world.launches()) == 3 and world.launches()[-1]["provider"] == other_provider


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_interruption_corrupt_sidecar_and_concurrent_lock(
    mini_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider_name: str,
) -> None:
    """Verify interruption before/after init, fresh retry, corrupt sidecar/map refusal, and concurrent chat_lock refusal."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch)
    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": provider_name,
        "experimental_gemini": True,
    })

    # 1. Interruption BEFORE init leaves creating map + incomplete usage; next turn refuses until /reset!.
    cid_pre = str(uuid4())
    world.set_scenarios(
        {"mode": "interrupt_before_init"},
        {"session_id": UUID_1, "answer_markdown": "Recovered after reset"},
    )
    rc = handle_chat(world.root, world.request("Interrupted before init", chat_id=cid_pre))
    assert rc != 0
    capsys.readouterr()
    req_pre = world.request("Retry without reset", chat_id=cid_pre, resume=True)
    saved_pre = core_load_map(world.state_dir, req_pre)
    assert saved_pre is not None and saved_pre.state == "creating" and saved_pre.thread_id is None
    usage_pre = json.loads((world.state_dir / "usage" / f"{req_pre.key}.json").read_text(encoding="utf-8"))
    assert usage_pre["incomplete"] is True and usage_pre["reported"] is None

    assert handle_chat(world.root, req_pre) == 0
    assert "first message did not finish. Type /reset" in capsys.readouterr().out
    assert len(world.launches()) == 1

    assert handle_chat(world.root, world.request("/reset!", chat_id=cid_pre, resume=True)) == 0
    capsys.readouterr()
    assert handle_chat(world.root, world.request("Fresh retry", chat_id=cid_pre, resume=True)) == 0
    assert "Recovered after reset" in capsys.readouterr().out
    assert len(world.launches()) == 2

    # 2. Interruption AFTER init binds thread/sidecar, leaves brief unadvanced and usage incomplete; resume recovers.
    cid_post = str(uuid4())
    world.set_scenarios(
        {"mode": "interrupt_after_init", "session_id": UUID_2},
        {"session_id": UUID_2, "answer_markdown": "Resumed cleanly"},
    )
    rc_post = handle_chat(world.root, world.request("Interrupted after init", chat_id=cid_post))
    assert rc_post != 0
    capsys.readouterr()
    req_post = world.request("Continue after interrupt", chat_id=cid_post, resume=True)
    saved_post = core_load_map(world.state_dir, req_post)
    assert saved_post is not None and saved_post.state == "ready" and saved_post.thread_id == UUID_2
    assert saved_post.last_brief_inputs is None and saved_post.brief_sha256 is None
    usage_post = json.loads((world.state_dir / "usage" / f"{req_post.key}.json").read_text(encoding="utf-8"))
    assert usage_post["incomplete"] is True

    assert handle_chat(world.root, req_post) == 0
    assert "Resumed cleanly" in capsys.readouterr().out
    assert len(world.launches()) == 4

    # 3. Corrupt sidecar (Claude/Gemini) and corrupt map JSON (all providers) refuse before launching.
    if provider_name in ("claude", "gemini"):
        sidecar = world.state_dir / provider_name / f"{req_post.key}.json"
        sidecar.write_text("{not valid json", encoding="utf-8")
        assert handle_chat(world.root, world.request("Corrupt sidecar", chat_id=cid_post, resume=True)) == 0
        assert "session state" in capsys.readouterr().out
        assert len(world.launches()) == 4

    cid_corrupt = str(uuid4())
    req_corrupt = world.request("Corrupt map", chat_id=cid_corrupt)
    write_private(world.state_dir / "chats" / f"{req_corrupt.key}.json", b"{corrupt")
    assert handle_chat(world.root, req_corrupt) == 0
    assert "unreadable. Type /reset" in capsys.readouterr().out
    assert len(world.launches()) == 4

    # 4. Concurrent lock refusal: a locked chat refuses immediately with zero launches.
    cid_lock = str(uuid4())
    req_lock = world.request("Busy turn", chat_id=cid_lock)
    with chat_lock(world.state_dir, req_lock.key):
        assert handle_chat(world.root, req_lock) == 0
        assert "This chat is busy." in capsys.readouterr().out
    assert len(world.launches()) == 4
    _assert_no_leftover_views(world.state_dir)


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_prompt_drift_note_truncation_research_narrowing_and_evidence_gating(
    mini_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider_name: str,
) -> None:
    """Verify prompt drift refusal, bounded note truncation, two-workspace narrowing, and Codex-only citation gating."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch, with_research=True)
    del_path = world.root / DELEGATION_RELPATH
    delegation = yaml.safe_load(del_path.read_text(encoding="utf-8"))
    delegation["allowed_workspaces"] = [trm.WS_DELEGATED, trm.WS_OTHER]
    del_path.write_text(yaml.safe_dump(delegation, sort_keys=False), encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=world.root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "delegate two workspaces"], cwd=world.root, check=True)

    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": provider_name,
        "experimental_gemini": True,
        "managed_pdf": True,
        "codex_research": True,
    })

    # 1. Two delegated workspaces narrowed to one refuses before launching.
    cid = str(uuid4())
    unchecked_cite = f"[Claim](obsidian://learningos-material?sha256={'a' * 64}&page=7)"
    world.set_scenarios(
        {"session_id": UUID_1, "answer_markdown": f"Workspace A {unchecked_cite}"},
        {"session_id": UUID_1, "answer_markdown": "Should never launch"},
    )
    # Turn 1 names WS_DELEGATED -> records exposure [WS_DELEGATED] and bounded oversized note truncation.
    big_note = "x" * 200_100
    req1 = world.request(
        f"Inspect {trm.WS_DELEGATED}",
        chat_id=cid,
        active_file_path="notes/big.md",
        active_file_text=big_note,
    )
    assert handle_chat(world.root, req1) == 0
    out1 = capsys.readouterr().out
    assert len(world.launches()) == 1
    assert "[Open note truncated. 100 bytes omitted.]" in world.launches()[0]["stdin"]
    saved = core_load_map(world.state_dir, req1)
    assert saved is not None and saved.research_workspaces == [trm.WS_DELEGATED]
    # Citation checking is Codex-only: Claude and Gemini keep unchecked links untouched and emit no citation-evidence.
    if provider_name in ("claude", "gemini"):
        assert unchecked_cite in out1 and "page not verified" not in out1
    else:
        # Codex with managed_pdf + codex_research + admitted 0.179.0 checks citations against empty turn evidence.
        assert "page not verified" in out1

    # Turn 2 narrows to WS_OTHER (dropping WS_DELEGATED) -> refused before launch!
    req2 = world.request(f"Now check {trm.WS_OTHER}", chat_id=cid, resume=True)
    assert handle_chat(world.root, req2) == 0
    out2 = capsys.readouterr().out
    assert f"already used private research from {trm.WS_DELEGATED}" in out2
    assert len(world.launches()) == 1
    _assert_no_leftover_views(world.state_dir)

    # Unknown legacy research_workspaces (None) also refuses before launch.
    map_path = world.state_dir / "chats" / f"{req1.key}.json"
    orig_map_bytes = map_path.read_bytes()
    legacy_map = json.loads(orig_map_bytes)
    legacy_map["research_workspaces"] = None
    map_path.write_bytes(json.dumps(legacy_map).encode())
    assert handle_chat(world.root, world.request(f"Legacy scope {trm.WS_DELEGATED}", chat_id=cid, resume=True)) == 0
    assert "predates research-scope tracking" in capsys.readouterr().out
    assert len(world.launches()) == 1
    map_path.write_bytes(orig_map_bytes)

    # 2. Prompt hash drift on resume (Claude & Gemini) refuses before launching.
    if provider_name in ("claude", "gemini"):
        req_same_ws = world.request(f"Follow up on {trm.WS_DELEGATED}", chat_id=cid, resume=True)
        sidecar_path = world.state_dir / provider_name / f"{req_same_ws.key}.json"
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        sidecar["system_prompt_sha256"] = "0" * 64
        sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
        assert handle_chat(world.root, req_same_ws) == 0
        assert "study prompt changed" in capsys.readouterr().out
        assert len(world.launches()) == 1


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_governance_proposals_attempted_mutation_and_recovery(
    mini_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider_name: str,
) -> None:
    """Verify attempted tree mutation withholding, proposal approval/decline/stale-reply, provenance, and log recovery."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch)
    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": provider_name,
        "experimental_gemini": True,
    })

    # 1. Attempted unauthorized file change during a turn withholds answer and exits 2.
    cid_mut = str(uuid4())
    rogue_file = world.root / "rogue-touch.txt"
    world.set_scenarios({
        "session_id": UUID_1,
        "answer_markdown": "LEAKED-MUTATED-ANSWER",
        "mutate_file": str(rogue_file),
    })
    assert handle_chat(world.root, world.request("Touch repo", chat_id=cid_mut)) == 2
    captured = capsys.readouterr()
    assert "LEAKED-MUTATED-ANSWER" not in captured.out
    assert "files changed while the agent ran" in captured.err
    rogue_file.unlink()
    _assert_no_leftover_views(world.state_dir)

    # 2. Proposal governance: present -> plain yes refused -> decline -> re-propose -> approve -> stale reply no dup.
    cid_prop = str(uuid4())
    proposal_payload = {
        "capability": "stage.progress.update",
        "payload_json": json.dumps({
            "unit_id": "unit-demo-l01",
            "stage_id": "stage-demo",
            "status": "complete",
        }),
        "rationale": f"Conformance proposal for {provider_name}.",
    }
    world.set_scenarios(
        {"session_id": UUID_2, "answer_markdown": "Draft 1", "proposal": proposal_payload},
        {"session_id": UUID_2, "answer_markdown": "Draft 2", "proposal": proposal_payload},
    )
    receipts_before, _ = receipt_index(world.root)
    assert handle_chat(world.root, world.request("Mark stage-demo complete", chat_id=cid_prop)) == 0
    out_p1 = capsys.readouterr().out
    m1 = re.search(r"Reply `yes ([A-Z2-9]{4})` to apply", out_p1)
    assert m1, out_p1
    code1 = m1.group(1)
    assert receipt_index(world.root)[0] == receipts_before

    # Plain "yes" without code must refuse with zero receipts.
    assert handle_chat(world.root, world.request("yes", chat_id=cid_prop, resume=True)) == 0
    assert "needs its code" in capsys.readouterr().out
    assert receipt_index(world.root)[0] == receipts_before

    # Decline with "no"; then stale affirmative reply with old code must refuse.
    assert handle_chat(world.root, world.request("no", chat_id=cid_prop, resume=True)) == 0
    assert "Dropped the checked change." in capsys.readouterr().out
    assert handle_chat(world.root, world.request(f"yes {code1}", chat_id=cid_prop, resume=True)) == 0
    assert "no checked change" in capsys.readouterr().out.lower()
    assert receipt_index(world.root)[0] == receipts_before

    # Second proposal -> approve -> exactly one receipt with channel="codex" and provider prefix.
    assert handle_chat(world.root, world.request("Propose stage-demo complete again", chat_id=cid_prop, resume=True)) == 0
    out_p2 = capsys.readouterr().out
    m2 = re.search(r"Reply `yes ([A-Z2-9]{4})` to apply", out_p2)
    assert m2, out_p2
    code2 = m2.group(1)
    launches_before_approve = len(world.launches())

    assert handle_chat(world.root, world.request(f"yes {code2}", chat_id=cid_prop, resume=True)) == 0
    assert "Applied the checked change" in capsys.readouterr().out
    assert len(world.launches()) == launches_before_approve
    receipts_after, _ = receipt_index(world.root)
    new_receipts = receipts_after - receipts_before
    assert len(new_receipts) == 1
    tx_id = next(iter(new_receipts))
    all_receipts, _ = load_receipts(world.root)
    receipt = next(item for item in all_receipts if item.get("id") == tx_id)
    req_meta = receipt["request"]
    assert isinstance(req_meta, dict)
    assert req_meta["channel"] == "codex"
    expected_prefix = "" if provider_name == "codex" else f"{provider_name}-"
    assert str(req_meta["request_id"]).startswith(f"{expected_prefix}request-")

    # Stale repeat of committed code produces zero additional receipts.
    assert handle_chat(world.root, world.request(f"yes {code2}", chat_id=cid_prop, resume=True)) == 0
    assert "already applied" in capsys.readouterr().out
    assert receipt_index(world.root)[0] == receipts_after

    # 3. Recovery of pending log: an already-committed inbox receipt reconciles without duplicating writes.
    cid_log = str(uuid4())
    assert handle_chat(world.root, world.request(f"/use {provider_name}", chat_id=cid_log)) == 0
    capsys.readouterr()
    req_log = world.request("log: recovered line", chat_id=cid_log, resume=True)
    assert handle_chat(world.root, req_log) == 0
    log_out = capsys.readouterr().out
    assert "Logged to your inbox:" in log_out
    receipts_after_log, _ = receipt_index(world.root)
    log_tx = next(iter(receipts_after_log - receipts_after))
    all_receipts_log, _ = load_receipts(world.root)
    log_rec = next(item for item in all_receipts_log if item.get("id") == log_tx)
    log_req_meta = log_rec["request"]
    assert isinstance(log_req_meta, dict)
    # Simulate a crash right before pending_log was cleared from the chat map.
    saved_log = core_load_map(world.state_dir, req_log)
    assert saved_log is not None
    obsidian_chat.save_map(
        world.state_dir,
        req_log.key,
        replace(
            saved_log,
            pending_log={
                "key": log_req_meta["idempotency_key"],
                "request_id": log_req_meta["request_id"],
                "turn": saved_log.turns,
                "text": "recovered line",
            },
        ),
    )
    assert handle_chat(world.root, req_log) == 0
    rec_out = capsys.readouterr().out
    assert "Logged to your inbox:" in rec_out and log_tx in rec_out
    assert receipt_index(world.root)[0] == receipts_after_log


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_usage_accounting_anomalies_and_failure_cleanup(
    mini_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider_name: str,
) -> None:
    """Verify failed usage persistence, unknown vs zero, dirty progress sink, oversize lines, late completion, and cleanup."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch)
    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": provider_name,
        "experimental_gemini": True,
    })

    # 1. Failed turn AFTER a usage event preserves reported usage with incomplete=True.
    cid_fail = str(uuid4())
    world.set_scenarios({
        "mode": "error_after_usage",
        "session_id": UUID_1,
        "usage": {"input_tokens": 77, "output_tokens": 11},
    })
    assert handle_chat(world.root, world.request("Fail after usage", chat_id=cid_fail)) != 0
    capsys.readouterr()
    req_fail = world.request("", chat_id=cid_fail)
    usage_fail = json.loads((world.state_dir / "usage" / f"{req_fail.key}.json").read_text(encoding="utf-8"))
    assert usage_fail["incomplete"] is True
    assert usage_fail["reported"] == {"input_tokens": 77, "output_tokens": 11}
    assert handle_chat(world.root, world.request("/status", chat_id=cid_fail, resume=True)) == 0
    assert "incomplete turn, last known usage" in capsys.readouterr().out

    # 2. Known ZERO usage stays distinct from UNKNOWN (None).
    cid_zero = str(uuid4())
    world.set_scenarios(
        {"mode": "zero_usage_ok", "session_id": UUID_2, "answer_markdown": "Zero ok"},
        {"mode": "missing_usage_ok", "session_id": UUID_2, "answer_markdown": "Missing usage ok"},
    )
    req_zero = world.request("Zero tokens", chat_id=cid_zero)
    assert handle_chat(world.root, req_zero) == 0
    capsys.readouterr()
    usage_zero = json.loads((world.state_dir / "usage" / f"{req_zero.key}.json").read_text(encoding="utf-8"))
    assert usage_zero["incomplete"] is False and usage_zero["reported"] == {"input_tokens": 0, "output_tokens": 0}
    assert handle_chat(world.root, world.request("/status", chat_id=cid_zero, resume=True)) == 0
    status_zero = capsys.readouterr().out
    assert "input_tokens 0" in status_zero and "unavailable" not in status_zero

    assert handle_chat(world.root, world.request("Unknown tokens", chat_id=cid_zero, resume=True)) == 0
    capsys.readouterr()
    usage_unk = json.loads((world.state_dir / "usage" / f"{req_zero.key}.json").read_text(encoding="utf-8"))
    assert usage_unk["incomplete"] is False and usage_unk["reported"] is None
    assert handle_chat(world.root, world.request("/status", chat_id=cid_zero, resume=True)) == 0
    assert "unavailable" in capsys.readouterr().out

    # 3. Dirty progress sink raises on first label; turn still completes and resets TURN_PROGRESS.
    class BrokenActivityLines:
        def __call__(self, _label: str) -> None:
            raise RuntimeError("broken progress sink")

    real_activity = obsidian_chat.ActivityLines
    monkeypatch.setattr(obsidian_chat, "ActivityLines", BrokenActivityLines)
    cid_prog = str(uuid4())
    world.set_scenarios({"session_id": UUID_3, "answer_markdown": "Progress resilient", "progress": True})
    assert handle_chat(world.root, world.request("Dirty progress", chat_id=cid_prog)) == 0
    assert "Progress resilient" in capsys.readouterr().out
    assert TURN_PROGRESS.get() is None
    monkeypatch.setattr(obsidian_chat, "ActivityLines", real_activity)

    # 4. Oversize events (with and without newline) refuse with timeout status 124 and clean up scratch/views.
    real_read_jsonl = obsidian_chat_provider.read_jsonl_events

    def bounded_read_jsonl(stdout, deadline, on_event, *, provider, timeout=600.0, max_line=512):  # type: ignore[no-untyped-def]
        return real_read_jsonl(stdout, deadline, on_event, provider=provider, timeout=timeout, max_line=512)

    monkeypatch.setattr(obsidian_chat_provider, "read_jsonl_events", bounded_read_jsonl)
    monkeypatch.setattr(obsidian_chat_provider_claude, "read_jsonl_events", bounded_read_jsonl)
    monkeypatch.setattr(obsidian_chat_provider_gemini, "read_jsonl_events", bounded_read_jsonl)
    for ov_mode in ("oversize_with_newline", "oversize_no_newline"):
        cid_ov = str(uuid4())
        world.set_scenarios({"mode": ov_mode, "oversize_bytes": 512})
        assert handle_chat(world.root, world.request("Oversize", chat_id=cid_ov)) == 124
        capsys.readouterr()
        last = world.launches()[-1]
        if last["scratch"]:
            assert not Path(str(last["scratch"])).exists()
        _assert_no_leftover_views(world.state_dir)
    monkeypatch.setattr(obsidian_chat_provider, "read_jsonl_events", real_read_jsonl)
    monkeypatch.setattr(obsidian_chat_provider_claude, "read_jsonl_events", real_read_jsonl)
    monkeypatch.setattr(obsidian_chat_provider_gemini, "read_jsonl_events", real_read_jsonl)

    # 5. Late completion / EOF without terminal / zero exit without completion withhold answer.
    for bad_mode in ("late_completion", "eof_no_terminal"):
        cid_bad = str(uuid4())
        world.set_scenarios({"mode": bad_mode, "session_id": UUID_1, "answer_markdown": "WITHHELD-ANSWER"})
        assert handle_chat(world.root, world.request("Bad terminal", chat_id=cid_bad)) != 0
        out_bad = capsys.readouterr().out
        assert "WITHHELD-ANSWER" not in out_bad
        saved_bad = core_load_map(world.state_dir, world.request("", chat_id=cid_bad))
        assert saved_bad is not None and saved_bad.last_brief_inputs is None
        _assert_no_leftover_views(world.state_dir)

    # 6. Cleanup on allocation/configuration failure (build_argv refuses after prepare_turn) leaves zero residue.
    cid_alloc_err = str(uuid4())
    active_obj = obsidian_chat_provider.get_provider(provider_name, allow_experimental=True)
    real_build_argv = active_obj.build_argv

    def fail_argv(*args: object, **kwargs: object) -> list[str]:
        raise obsidian_chat_provider.ProviderConfigError("synthetic argv configuration failure")

    monkeypatch.setattr(active_obj, "build_argv", fail_argv)
    assert handle_chat(world.root, world.request("Config fails", chat_id=cid_alloc_err)) == 0
    assert "synthetic argv configuration failure" in capsys.readouterr().out
    monkeypatch.setattr(active_obj, "build_argv", real_build_argv)
    _assert_no_leftover_views(world.state_dir)
    if provider_name == "claude":
        assert obsidian_chat_provider_claude._TURN_TOKEN_FDS == {}

    # 7. Cleanup on launch failure (spawn raises after build_env/prepare) leaves zero scratch or research leaves.
    cid_launch_err = str(uuid4())
    real_popen = subprocess.Popen

    def fail_model_popen(cmd, *args: object, **kwargs: object) -> object:  # type: ignore[no-untyped-def]
        if isinstance(cmd, list) and ("--version" in cmd or "login" in cmd):
            return real_popen(cmd, *args, **kwargs)
        raise OSError("synthetic spawn failure")

    monkeypatch.setattr(subprocess, "Popen", fail_model_popen)
    assert handle_chat(world.root, world.request("Spawn fails", chat_id=cid_launch_err)) == 2
    capsys.readouterr()
    monkeypatch.setattr(subprocess, "Popen", real_popen)
    _assert_no_leftover_views(world.state_dir)
    if provider_name == "claude":
        assert obsidian_chat_provider_claude._TURN_TOKEN_FDS == {}


def test_codex_evidence_observer_failure_cleans_up_and_records_incomplete_usage(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """When TURN_EVIDENCE raises mid-stream, controller fails closed, cleans up MRE scratch/view, and records incomplete usage."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch)
    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": "codex",
        "managed_pdf": True,
        "codex_research": True,
    })

    def boom_observe(self: object, kind: str, item: object) -> None:
        raise ValueError("synthetic evidence observer failure")

    monkeypatch.setattr(obsidian_chat_evidence.ManagedReadCollector, "observe", boom_observe)
    cid = str(uuid4())
    world.set_scenarios({"session_id": UUID_1, "answer_markdown": "WITHHELD", "mcp_evidence": True})
    assert handle_chat(world.root, world.request("Trigger evidence error", chat_id=cid)) == 2
    captured = capsys.readouterr()
    assert "WITHHELD" not in captured.out
    assert "synthetic evidence observer failure" in captured.err
    req = world.request("", chat_id=cid)
    usage = json.loads((world.state_dir / "usage" / f"{req.key}.json").read_text(encoding="utf-8"))
    assert usage["incomplete"] is True
    _assert_no_leftover_views(world.state_dir)


def test_cleanup_teardown_failure_still_releases_sibling_resources(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """If research view cleanup fails, provider scratch/FD cleanup still executes."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch)
    world.set_config({"schema": "learningos-chat-config/2", "provider": "claude"})
    real_cleanup = obsidian_chat.cleanup_research_view_leaf
    cleaned_leaves: list[Path] = []

    def fail_then_clean(leaf: Path, fd: int) -> None:
        cleaned_leaves.append(leaf)
        real_cleanup(leaf, fd)
        raise OSError("synthetic leaf cleanup failure")

    monkeypatch.setattr(obsidian_chat, "cleanup_research_view_leaf", fail_then_clean)
    cid = str(uuid4())
    world.set_scenarios({"session_id": UUID_1, "answer_markdown": "Ok"})
    assert handle_chat(world.root, world.request("Cleanup error", chat_id=cid)) == 2
    capsys.readouterr()
    assert len(cleaned_leaves) == 1
    assert obsidian_chat_provider_claude._TURN_TOKEN_FDS == {}
    assert not Path(str(world.launches()[-1]["scratch"])).exists()


def test_explicit_provider_lifecycle_contract_and_no_dynamic_discovery() -> None:
    """Phase 4: all production providers satisfy ChatProvider explicitly and H uses no dynamic lifecycle discovery."""
    from learning_os.adapters.obsidian_chat_core import Scope
    from learning_os.adapters.obsidian_chat_provider import CODEX_PROVIDER, ChatProvider
    from learning_os.adapters.obsidian_chat_provider_claude import CLAUDE_PROVIDER
    from learning_os.adapters.obsidian_chat_provider_gemini import GEMINI_PROVIDER

    providers: tuple[ChatProvider, ...] = (CODEX_PROVIDER, CLAUDE_PROVIDER, GEMINI_PROVIDER)
    assert [p.usage_scope for p in providers] == ["conversation", "turn", "conversation"]
    assert CODEX_PROVIDER.prepare_turn(root=Path("."), scope=Scope(), read_roots=(), has_research=False) == (None, {})
    CODEX_PROVIDER.finish_turn(None)
    assert not hasattr(GEMINI_PROVIDER, "prepare_context")

    source = Path(obsidian_chat.__file__).read_text(encoding="utf-8")
    assert "inspect.signature" not in source
    for attr in ("prepare_turn", "prepare_context", "finish_turn", "usage_scope"):
        assert f'getattr(active_provider, "{attr}"' not in source
        assert f"getattr(active_provider, '{attr}'" not in source


def test_pre_guard_leaf_cleanup_gemini_prepare_rollback_and_prepare_time_prompt_drift(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Phase 4: failure right after leaf acquisition cleans up leaf; Gemini prepare failure rolls back scratch; prepare-time drift refuses."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch)

    # 1. Failure right after prepare_turn_research_view (inside model_dir) still releases leaf & owner lock.
    world.set_config({"schema": "learningos-chat-config/2", "provider": "codex"})
    real_model_dir = obsidian_chat.model_dir
    monkeypatch.setattr(obsidian_chat, "model_dir", lambda: (_ for _ in ()).throw(OSError("synthetic model_dir error")))
    assert handle_chat(world.root, world.request("Model dir boom", chat_id=str(uuid4()))) == 2
    capsys.readouterr()
    monkeypatch.setattr(obsidian_chat, "model_dir", real_model_dir)
    _assert_no_leftover_views(world.state_dir)

    # 2. Gemini prepare_turn failure inside configure_turn cleans up its allocated scratch folder immediately.
    from learning_os.adapters.obsidian_chat_core import Scope
    from learning_os.adapters.obsidian_chat_provider import ProviderConfigError
    from learning_os.adapters.obsidian_chat_provider_gemini import GEMINI_PROVIDER

    scratch_parent = obsidian_chat_provider_gemini._SCRATCH_PARENT
    before_scratch = set(scratch_parent.glob("los-g-*"))
    real_configure = obsidian_chat_provider_gemini.configure_turn

    def fail_configure(*args: object, **kwargs: object) -> Path:
        raise ProviderConfigError("synthetic configure_turn failure")

    monkeypatch.setattr(obsidian_chat_provider_gemini, "configure_turn", fail_configure)
    with pytest.raises(ProviderConfigError, match="synthetic configure_turn failure"):
        GEMINI_PROVIDER.prepare_turn(root=world.root, scope=Scope(), read_roots=(tmp_path,), has_research=False)
    monkeypatch.setattr(obsidian_chat_provider_gemini, "configure_turn", real_configure)
    assert set(scratch_parent.glob("los-g-*")) == before_scratch

    # 3. Prepare-time study prompt drift (prompt changes between initial digest read and post-prepare check) refuses before launch.
    for provider_name, loader_name in (
        ("claude", "load_claude_study_prompt"),
        ("gemini", "load_gemini_study_prompt"),
    ):
        world.set_config({
            "schema": "learningos-chat-config/2",
            "provider": provider_name,
            "experimental_gemini": True,
        })
        real_loader = getattr(obsidian_chat, loader_name)
        calls = [0]

        def drifting_loader(_real=real_loader, _calls=calls) -> tuple[Path, bytes]:
            path, data = _real()
            _calls[0] += 1
            return (path, data) if _calls[0] == 1 else (path, data + b"\n# drifted\n")

        monkeypatch.setattr(obsidian_chat, loader_name, drifting_loader)
        launches_before = len(world.launches())
        assert handle_chat(world.root, world.request("Prompt drift", chat_id=str(uuid4()))) == 0
        assert "study prompt changed during turn preparation" in capsys.readouterr().out
        assert len(world.launches()) == launches_before
        monkeypatch.setattr(obsidian_chat, loader_name, real_loader)
        _assert_no_leftover_views(world.state_dir)
    assert obsidian_chat_provider_claude._TURN_TOKEN_FDS == {}


def test_turn_recorder_contract_and_no_ambient_terminal_vars() -> None:
    """Phase 5: TurnRecorder has exact 4 slotted fields and ambient terminal ContextVars are removed."""
    for removed in ("TURN_USAGE", "TURN_OUTCOME", "TURN_CONTEXT"):
        assert not hasattr(obsidian_chat_provider, removed)
    assert TurnRecorder.__slots__ == ("usage", "outcome", "compacted", "largest_input_tokens")
    rec = TurnRecorder()
    assert (rec.usage, rec.outcome, rec.compacted, rec.largest_input_tokens) == (None, None, None, None)
    for mod in (
        obsidian_chat,
        obsidian_chat_provider,
        obsidian_chat_provider_claude,
        obsidian_chat_provider_gemini,
    ):
        src = Path(mod.__file__).read_text(encoding="utf-8")
        for removed in ("TURN_USAGE", "TURN_OUTCOME", "TURN_CONTEXT"):
            assert removed not in src, (mod.__name__, removed)


@pytest.mark.parametrize("provider_name", PROVIDERS)
def test_turn_recorder_preserves_usage_across_reader_exception_and_unknown_vs_zero(
    mini_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider_name: str,
) -> None:
    """Phase 5: usage observed before a reader exception is preserved with incomplete=True, and zero stays distinct from None."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch)
    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": provider_name,
        "experimental_gemini": True,
    })

    real_read_jsonl = obsidian_chat_provider.read_jsonl_events

    def boom_after_usage(stdout, deadline, on_event, *, provider, timeout=600.0, max_line=8 * 1024 * 1024):  # type: ignore[no-untyped-def]
        def wrapped(event: dict[str, object]) -> None:
            on_event(event)
            if event.get("type") in ("turn.completed", "result") or event.get("event") == "result":
                raise ValueError("synthetic reader boom after usage")

        return real_read_jsonl(stdout, deadline, wrapped, provider=provider, timeout=timeout, max_line=max_line)

    monkeypatch.setattr(obsidian_chat_provider, "read_jsonl_events", boom_after_usage)
    monkeypatch.setattr(obsidian_chat_provider_claude, "read_jsonl_events", boom_after_usage)
    monkeypatch.setattr(obsidian_chat_provider_gemini, "read_jsonl_events", boom_after_usage)

    # 1. Non-zero spend observed before reader throws -> preserved with incomplete=True and answer withheld.
    cid_spend = str(uuid4())
    world.set_scenarios({
        "session_id": UUID_1,
        "answer_markdown": "MUST-NOT-SHOW",
        "usage": {"input_tokens": 321, "output_tokens": 45},
    })
    assert handle_chat(world.root, world.request("Spend before boom", chat_id=cid_spend)) == 2
    captured = capsys.readouterr()
    assert "MUST-NOT-SHOW" not in captured.out
    assert "synthetic reader boom after usage" in captured.err
    assert TURN_PROGRESS.get() is None and TURN_EVIDENCE.get() is None
    req_spend = world.request("", chat_id=cid_spend)
    saved_spend = json.loads((world.state_dir / "usage" / f"{req_spend.key}.json").read_text(encoding="utf-8"))
    assert saved_spend["incomplete"] is True
    assert saved_spend["reported"] == {"input_tokens": 321, "output_tokens": 45}
    expected_scope = "turn" if provider_name == "claude" else "conversation"
    assert saved_spend["scope"] == expected_scope
    _assert_no_leftover_views(world.state_dir)

    # 2. Zero usage observed before reader throws stays zero (never collapsed to None).
    cid_zero = str(uuid4())
    world.set_scenarios({"mode": "zero_usage_ok", "session_id": UUID_2, "answer_markdown": "WITHHELD"})
    assert handle_chat(world.root, world.request("Zero before boom", chat_id=cid_zero)) == 2
    capsys.readouterr()
    req_zero = world.request("", chat_id=cid_zero)
    saved_zero = json.loads((world.state_dir / "usage" / f"{req_zero.key}.json").read_text(encoding="utf-8"))
    assert saved_zero["incomplete"] is True
    assert saved_zero["reported"] == {"input_tokens": 0, "output_tokens": 0}

    # 3. Missing usage before reader throws stays unknown (None), with zero leakage from prior chats.
    cid_unk = str(uuid4())
    world.set_scenarios({"mode": "missing_usage_ok", "session_id": UUID_3, "answer_markdown": "WITHHELD"})
    assert handle_chat(world.root, world.request("Unknown before boom", chat_id=cid_unk)) == 2
    capsys.readouterr()
    req_unk = world.request("", chat_id=cid_unk)
    saved_unk = json.loads((world.state_dir / "usage" / f"{req_unk.key}.json").read_text(encoding="utf-8"))
    assert saved_unk["incomplete"] is True
    assert saved_unk["reported"] is None
    _assert_no_leftover_views(world.state_dir)
    if provider_name == "claude":
        assert obsidian_chat_provider_claude._TURN_TOKEN_FDS == {}


def test_evidence_snapshot_failure_resets_sinks_records_incomplete_usage_cleans_up_and_propagates(
    mini_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Phase 5: snapshot() failure resets sinks, records incomplete usage, cleans up scratch/views, and propagates."""
    world = _setup_conformance_world(mini_repo, tmp_path, monkeypatch)
    world.set_config({
        "schema": "learningos-chat-config/2",
        "provider": "codex",
        "managed_pdf": True,
        "codex_research": True,
        "progress": True,
    })

    scratches: list[Path] = []
    real_tmpdir = tempfile.TemporaryDirectory

    class TrackedTmpDir(real_tmpdir):  # type: ignore[misc,valid-type]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            scratches.append(Path(self.name))

    monkeypatch.setattr(obsidian_chat.tempfile, "TemporaryDirectory", TrackedTmpDir)

    def boom_snapshot(self: object) -> object:
        raise RuntimeError("synthetic snapshot failure")

    monkeypatch.setattr(obsidian_chat_evidence.ManagedReadCollector, "snapshot", boom_snapshot)

    # 1. On an incomplete turn, snapshot() must NEVER be called.
    cid_inc = str(uuid4())
    world.set_scenarios({"mode": "eof_no_terminal", "session_id": UUID_1, "answer_markdown": "PARTIAL"})
    assert handle_chat(world.root, world.request("Incomplete turn skips snapshot", chat_id=cid_inc)) == 2
    capsys.readouterr()
    assert TURN_PROGRESS.get() is None and TURN_EVIDENCE.get() is None
    assert len(scratches) == 1 and not scratches[0].exists()
    _assert_no_leftover_views(world.state_dir)

    # 2. On a completed turn where snapshot() raises, error propagates, sinks reset, usage saved incomplete=True, cleanup runs.
    cid_snap = str(uuid4())
    world.set_scenarios({
        "session_id": UUID_2,
        "answer_markdown": "MUST-NOT-LEAK",
        "usage": {"input_tokens": 88, "output_tokens": 12},
        "progress": True,
    })
    with pytest.raises(RuntimeError, match="synthetic snapshot failure"):
        handle_chat(world.root, world.request("Completed turn fails snapshot", chat_id=cid_snap))
    captured = capsys.readouterr()
    assert "MUST-NOT-LEAK" not in captured.out
    assert TURN_PROGRESS.get() is None and TURN_EVIDENCE.get() is None
    req_snap = world.request("", chat_id=cid_snap)
    usage_snap = json.loads((world.state_dir / "usage" / f"{req_snap.key}.json").read_text(encoding="utf-8"))
    assert usage_snap["incomplete"] is True
    assert usage_snap["reported"] == {"input_tokens": 88, "output_tokens": 12}
    assert len(scratches) == 2 and not scratches[1].exists()
    _assert_no_leftover_views(world.state_dir)


def test_simultaneous_and_successive_recorders_never_leak_across_turns() -> None:
    """Phase 5: concurrent and sequential provider reads keep TurnRecorder metadata strictly isolated."""
    codex_events = [
        {"type": "thread.started", "thread_id": UUID_1},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "codex-a"}},
        {"type": "turn.completed", "usage": {"input_tokens": 111, "output_tokens": 11}},
    ]
    claude_events = [
        {"type": "system", "subtype": "init", "session_id": UUID_2},
        {"type": "system", "subtype": "compact_boundary", "session_id": UUID_2},
        {"type": "assistant", "session_id": UUID_2, "message": {
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 5},
        }},
        {"type": "result", "subtype": "success", "is_error": False, "session_id": UUID_2,
         "structured_output": {"answer_markdown": "claude-b", "proposal": None},
         "usage": {"input_tokens": 222, "output_tokens": 22}},
    ]
    gemini_events = [
        {"event": "init", "conversation_id": UUID_3, "init": {}},
        {"event": "result", "result": {
            "conversation_id": UUID_3,
            "status": "ERROR",
            "finished_reason": "error",
            "usage": {"input_tokens": 333, "output_tokens": 33},
        }},
    ]

    def make_pipe(events: list[dict[str, object]]) -> int:
        r_fd, w_fd = os.pipe()
        with os.fdopen(w_fd, "wb") as writer:
            writer.write("".join(json.dumps(e) + "\n" for e in events).encode("utf-8"))
        return r_fd

    recorders = {"codex": TurnRecorder(), "claude": TurnRecorder(), "gemini": TurnRecorder()}
    answers: dict[str, str] = {}
    barrier = threading.Barrier(3)

    def run_reader(name: str, fd: int) -> None:
        barrier.wait()
        with os.fdopen(fd, "rb", buffering=0) as stream:
            deadline = time.monotonic() + 10
            if name == "codex":
                answers[name] = obsidian_chat_provider.read_codex_events(stream, deadline, lambda _: None, recorders[name])
            elif name == "claude":
                answers[name] = obsidian_chat_provider_claude.read_claude_events(stream, deadline, lambda _: None, recorders[name])
            else:
                answers[name] = obsidian_chat_provider_gemini.read_gemini_events(stream, deadline, lambda _: None, recorders[name])

    fds = {
        "codex": make_pipe(codex_events),
        "claude": make_pipe(claude_events),
        "gemini": make_pipe(gemini_events),
    }
    threads = [threading.Thread(target=run_reader, args=(name, fd)) for name, fd in fds.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert answers["codex"] == "codex-a"
    assert recorders["codex"].outcome == TURN_COMPLETED
    assert recorders["codex"].usage == {"input_tokens": 111, "output_tokens": 11}
    assert recorders["codex"].compacted is None and recorders["codex"].largest_input_tokens is None

    assert json.loads(answers["claude"])["answer_markdown"] == "claude-b"
    assert recorders["claude"].outcome == TURN_COMPLETED
    assert recorders["claude"].usage == {"input_tokens": 222, "output_tokens": 22}
    assert recorders["claude"].compacted is True and recorders["claude"].largest_input_tokens == 515

    assert answers["gemini"] == ""
    assert recorders["gemini"].outcome is obsidian_chat_provider_gemini.GeminiFailure.REQUEST
    assert recorders["gemini"].usage == {"input_tokens": 333, "output_tokens": 33}
    assert recorders["gemini"].compacted is None and recorders["gemini"].largest_input_tokens is None
