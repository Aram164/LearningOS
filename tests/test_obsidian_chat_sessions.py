"""Use disposable git roots and a Codex stand-in for chat session tests."""

import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from repo_builders import add_curriculum, curriculum_mini, run_los

from learning_os.adapters import obsidian_chat
from learning_os.adapters.obsidian_chat import (
    PROTOCOL,
    ChatContext,
    ChatMap,
    ChatRequest,
    GitStatusError,
    Scope,
    _brief_inputs,
    brief_delta,
    chat_lock,
    render_brief,
    resolve_scope,
    run_session_turn,
    save_map,
    write_private,
)
from learning_os.adapters.obsidian_chat_provider_claude import compose_claude_prompt
from learning_os.domain.snapshot import StudyMap, Unit
from learning_os.store.contracts.gateway import intent_sha256

TOOLS = Path(__file__).resolve().parents[1] / "tools"


@pytest.fixture
def standin(tmp_path):
    binary = tmp_path / "codex-fixture"
    log = tmp_path / "child-calls.jsonl"
    state = tmp_path / "state"
    source = f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys, time, uuid
argv = sys.argv[1:]
if argv == ["--version"]:
    print("codex-cli 0.177.4")
    sys.exit(0)
prompt = sys.stdin.read()
thread = argv[-2] if argv[1] == "resume" else str(uuid.uuid4())
with open({str(log)!r}, "a") as out:
    out.write(json.dumps({{"argv": argv, "env": sorted(os.environ), "thread": thread, "prompt": prompt}}) + "\\n")
print(json.dumps({{"type": "thread.started", "thread_id": thread}}), flush=True)
if "with progress" in prompt:
    exec_item = {{"type": "command_execution", "command": "los research-context expected value"}}
    print(json.dumps({{"type": "item.started", "item": exec_item}}), flush=True)
if "wait for the test" in prompt:
    time.sleep(1.0)
if "modify fixture" in prompt:
    pathlib.Path("protected.md").write_text("changed")
if "make git unavailable" in prompt:
    pathlib.Path(".git").rename(".git-fixture-offline")
if "start sleeper" in prompt:
    descendant = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    pathlib.Path({str(tmp_path / "sleeper.pid")!r}).write_text(str(descendant.pid))
    time.sleep(30)
item = {{"type": "agent_message", "text": json.dumps({{"answer_markdown": "Answer", "proposal": None}})}}
print(json.dumps({{"type": "item.completed", "item": item}}), flush=True)
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 1}}}}), flush=True)
if "exit with failure" in prompt:
    sys.exit(7)
"""
    binary.write_text(source)
    binary.chmod(0o700)
    env = os.environ | {
        "PYTHONPATH": str(TOOLS), "LEARNINGOS_CODEX_BIN": str(binary),
        "LEARNINGOS_CHAT_STATE_DIR": str(state), "CODEX_HOME": "should-not-pass",
        "OPENAI_CONFIG_MARKER": "should-not-pass",
    }

    def invoke(request, *, model_timeout=None, cancel=False, wait_for_stdout=None):
        context_payload = {"vault_path": str(request.context.vault_path)}
        if request.context.active_file_path is not None:
            context_payload["active_file_path"] = request.context.active_file_path
        if request.context.active_file_text is not None:
            context_payload["active_file_text"] = request.context.active_file_text
        if request.context.selection is not None:
            context_payload["selection"] = request.context.selection
        payload = {
            "protocol": PROTOCOL, "chat_id": request.chat_id, "resume": request.resume,
            "nonce": request.nonce, "user_message": request.user_message,
            "context": context_payload,
            "plugin": {"version": "1.5.3", "patch": "learningos-chat-patch/1"},
        }
        code = ("import sys; from pathlib import Path; import codex_obsidian; "
                "from learning_os.adapters import obsidian_chat; "
                f"obsidian_chat._TURN_TIMEOUT = {model_timeout or 600!r}; "
                "codex_obsidian.ROOT = Path(sys.argv[1]); "
                "sys.exit(codex_obsidian.main(['--protocol', 'learningos-chat/1']))")
        cmd = [sys.executable, "-B", "-c", code, str(request.context.vault_path)]
        raw = json.dumps(payload) + "\n"
        if not cancel:
            return subprocess.run(cmd, text=True, input=raw, env=env, capture_output=True, timeout=15)
        with subprocess.Popen(cmd, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env) as controller:
            assert controller.stdin is not None
            controller.stdin.write(raw)
            controller.stdin.close()
            controller.stdin = None
            pre_out = ""
            if wait_for_stdout is not None and controller.stdout is not None:
                while wait_for_stdout not in pre_out:
                    chunk = controller.stdout.readline()
                    if not chunk:
                        break
                    pre_out += chunk
            deadline = time.monotonic() + 5
            while not (tmp_path / "sleeper.pid").is_file() and time.monotonic() < deadline:
                time.sleep(0.01)
            try:
                assert (tmp_path / "sleeper.pid").is_file()
                controller.send_signal(signal.SIGTERM)
                out, err = controller.communicate(timeout=10)
            finally:
                if controller.poll() is None:
                    controller.kill()
            if wait_for_stdout is not None:
                assert out == "", f"unexpected stdout emitted after cancellation: {out!r}"
            return subprocess.CompletedProcess(cmd, controller.returncode, pre_out + out, err)

    return invoke, log, state


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    config = root / ".codex"
    config.mkdir(parents=True)
    (config / "config.toml").write_text('model = "fixture"\nmodel_reasoning_effort = "high"\n')
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root.resolve()


def _request(vault, chat_id=None, *, resume=False, message="Explain this"):
    return ChatRequest(
        chat_id or str(uuid4()), resume, "n" * 43, message,
        ChatContext(vault, None, None, None, None),
    )


def _map(state, request):
    return json.loads((state / "chats" / f"{request.key}.json").read_bytes())


def _calls(log):
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_first_then_resumed_argv(vault, standin):
    invoke, log, state = standin
    first = _request(vault)
    assert invoke(first).returncode == 0
    chat = _map(state, first)
    assert chat["state"] == "ready"
    assert invoke(_request(vault, first.chat_id, resume=True)).returncode == 0
    a, b = _calls(log)
    assert a["argv"][:2] == ["exec", "--json"]
    assert b["argv"][:3] == ["exec", "resume", "--json"]
    assert a["thread"] == b["thread"] == chat["thread_id"]
    assert b["argv"][-2:] == [chat["thread_id"], "-"]
    from learning_os.adapters.obsidian_chat_provider import chat_write_paths
    from learning_os.store.materials.semantic_model import model_dir

    # Of the private folder only its study part is readable (STEP-4, decision 5).
    roots = {":minimal", str(vault), str(vault.parent / "materials"),
             str(vault.parent / "reading-memory" / "study"),
             "/opt/homebrew", "/usr", "/System", "/Library", "/bin", "/dev"}
    semantic_dir = model_dir()
    if not semantic_dir.is_symlink() and semantic_dir.is_dir():
        roots.add(str(semantic_dir.resolve()))
    expected_fs = dict.fromkeys(roots, "read") | dict.fromkeys(chat_write_paths(vault), "write") | {
        "/private/tmp": "none",
        "/private/var/tmp": "none",
        str(vault / ".git/learningos/sealed-requests"): "none",
    }
    view_prefix = str((state / "research-view" / first.key).resolve()) + "/turn-"
    turn_leaves = []
    for call in (a, b):
        argv = call["argv"]
        settings = tomllib.loads("\n".join(argv[i + 1] for i, a in enumerate(argv) if a == "-c"))
        assert "sandbox_mode" not in settings
        assert settings["default_permissions"] == "phase-a"
        assert settings["permissions"]["phase-a"]["network"] == {"enabled": False}
        fs_map = dict(settings["permissions"]["phase-a"]["filesystem"])
        leaf_entries = [k for k in fs_map if k.startswith(view_prefix)]
        assert len(leaf_entries) == 1
        assert re.fullmatch(r"turn-[0-9a-f]{32}", Path(leaf_entries[0]).name)
        assert fs_map.pop(leaf_entries[0]) == "read"
        turn_leaves.append(leaf_entries[0])
        assert fs_map == expected_fs
        assert not Path(leaf_entries[0]).exists()
        assert 'approval_policy="never"' in call["argv"]
        assert "--last" not in call["argv"]
        assert "--ignore-user-config" in call["argv"]
        assert "--ignore-rules" in call["argv"]
        assert 'web_search="disabled"' in call["argv"]
        assert set(obsidian_chat.DEPUTY_FEATURES) <= set(call["argv"])
        # macOS may add this locale marker during exec.
        assert set(call["env"]) - {"__CF_USER_TEXT_ENCODING"} <= {
            "HOME", "PATH", "LANG", "TERM", "TMPDIR", "USER", "LOGNAME", "LOS_RESEARCH_VIEW",
        }
        assert "LOS_RESEARCH_VIEW" in call["env"]
    assert len(set(turn_leaves)) == 2


def test_resume_unknown_or_creating_is_refused(vault, standin):
    invoke, log, state = standin
    request = _request(vault, resume=True)
    unknown = invoke(request)
    assert unknown.returncode == 0
    assert "don't know this chat" in unknown.stdout
    save_map(state, request.key, ChatMap.new(request))
    interrupted = invoke(request)
    assert interrupted.returncode == 0
    assert "first message did not finish" in interrupted.stdout
    assert not _calls(log)


@pytest.mark.parametrize(("config", "expected"), [
    (None, "disabled"), ('{"schema":"learningos-chat-config/1","web_search":false}', "disabled"),
    ('{"schema":"learningos-chat-config/1","web_search":true}', "live"), ("invalid", "refused"),
])
def test_web_switch_and_resumed_brief(vault, standin, config, expected):
    invoke, log, state = standin
    if config is not None:
        state.mkdir(mode=0o700)
        (state / "config.json").write_text(config)
    first = _request(vault)
    if expected == "refused":
        # #119: an unreadable config starts no model, rather than silently dropping its settings.
        refused = invoke(first)
        assert refused.returncode == 0
        assert "chat configuration could not be read" in refused.stdout
        assert not _calls(log)
        assert "config-refused" in (state / "log.jsonl").read_text()
        return
    assert invoke(first).returncode == 0
    assert invoke(_request(vault, first.chat_id, resume=True)).returncode == 0
    a, b = _calls(log)
    assert f'web_search="{expected}"' in a["argv"]
    assert f'web_search="{expected}"' in b["argv"]
    assert f"Web search is {'ON' if expected == 'live' else 'OFF'}" in a["prompt"]
    assert "Web search is" not in b["prompt"]


def test_brief_size_commands_delta_and_scope_cases(mini_repo):
    add_curriculum(mini_repo)
    unit_dir = "curriculum/modules/module-demo/units/unit-demo-l01"
    note = unit_dir + "/stages/stage-demo/notes.md"
    result = run_los(mini_repo, "capabilities", "--compact", "--json")
    assert result.returncode == 0, result.stderr
    verbs = json.loads(result.stdout)["verbs"]
    prior = None
    for path, kind in [(None, "none"), (note, "stage"), (unit_dir + "/a.md", "unit"),
                       ("unrelated.md", "note")]:
        scope = resolve_scope(mini_repo, path)
        assert scope.kind == kind
        inputs = _brief_inputs(scope, path, False, "")
        brief = render_brief(mini_repo, inputs)
        assert len(brief.encode()) <= obsidian_chat.BRIEF_MAX_BYTES
        assert "set `page=N` to the physical page cited" in brief
        commands = {
            "practice-context", "material-search", "inspect", "resume", "search",
            "note-read", "material-span", "research-context", "research-inspect", "capabilities",
        }
        assert all(cmd in brief for cmd in commands)
        assert commands <= set(verbs)
        assert brief_delta(inputs, inputs) == ""
        if prior is not None:
            assert brief_delta(prior, inputs) == "Scope: " + inputs["scope"]
        if path:
            assert "If you are reading a PDF, name it" in inputs["scope"]
        prior = inputs


@pytest.mark.parametrize(("message", "expected", "ambiguity"), [
    ("Explain module-probability", ("module-probability", None, None), None),
    ("Explain unit-bayes", ("module-probability", "unit-bayes", None), None),
    ("Explain stage-priors", ("module-probability", "unit-bayes", "stage-priors"), None),
    ("Explain module-analysis unit-bayes", (None, None, None), "belongs to module-probability"),
    ("Explain unit-derivatives stage-priors", (None, None, None), "lacks stage-priors"),
    ("Explain stage-missing", (None, None, None), "No current study map"),
    ("Explain module-missing", (None, None, None), "Unknown module"),
    ("Explain unit-missing", (None, None, None), "Unknown unit"),
    ("Compare unit-derivatives and unit-bayes", (None, None, None), "Several unit ids"),
    ("Explain stage-shared", (None, None, None), "several current owners"),
])
def test_explicit_scope_uses_current_owners(tmp_path, monkeypatch, message, expected, ambiguity):
    note = "curriculum/modules/module-analysis/units/unit-derivatives/stages/stage-chain/notes.md"
    records = [
        ("module-analysis", "unit-derivatives", "map-first", "stage-chain", note),
        ("module-probability", "unit-bayes", "map-second", "stage-priors", "other.md"),
    ]
    repo = SimpleNamespace(modules={module: object() for module, *_ in records}, units={}, study_maps={})
    for module, unit, map_id, stage, path in records:
        repo.units[unit] = Unit(unit, tmp_path, {"current_study_map": map_id}, module)
        repo.study_maps[map_id] = StudyMap(map_id, tmp_path, {"stages": [
            {"id": stage, "working_note": path}, {"id": "stage-shared"},
        ]}, module, unit)
    monkeypatch.setattr(obsidian_chat, "load_joined", lambda root: repo)
    scope = resolve_scope(tmp_path, note, message)
    assert scope.source == "message"
    assert (scope.module_id, scope.unit_id, scope.stage_id) == expected
    if ambiguity:
        assert ambiguity in " ".join(scope.ambiguities)
    else:
        assert scope.ambiguities == ()


def test_same_chat_id_other_vault_is_unknown(vault, standin, tmp_path):
    invoke, log, _ = standin
    request = _request(vault)
    assert invoke(request).returncode == 0
    other_vault = tmp_path / "other"
    other_vault.mkdir()
    result = invoke(_request(other_vault.resolve(), request.chat_id, resume=True))
    assert "don't know this chat" in result.stdout
    assert len(_calls(log)) == 1


@pytest.mark.parametrize("exit_message", ["", " exit with failure"])
def test_real_protocol_withholds_answer_after_fixture_change(vault, standin, exit_message):
    invoke, _, state = standin
    (vault / "protected.md").write_text("original")
    result = invoke(_request(vault, message="modify fixture" + exit_message))
    assert result.returncode == 2, result.stderr
    assert "files changed while the agent ran: protected.md" in result.stderr
    assert "Answer" not in result.stdout
    assert not (state / "proposals").exists()


def test_real_protocol_withholds_answer_when_post_status_is_unavailable(vault, standin):
    invoke, _, state = standin
    result = invoke(_request(vault, message="make git unavailable"))
    assert result.returncode == 2
    assert "git status exited" in result.stderr
    assert "Answer" not in result.stdout
    assert not (state / "proposals").exists()


@pytest.mark.parametrize(("cancel", "mutated", "exit_code"), [
    (False, False, 124), (True, False, 143), (False, True, 2), (True, True, 2),
])
def test_protocol_cleans_up_descendants_on_timeout_or_cancellation(
    vault, standin, tmp_path, cancel, mutated, exit_code,
):
    invoke, _, _ = standin
    (vault / "protected.md").write_text("original")
    request = _request(vault, message="start sleeper" + (" and modify fixture" if mutated else ""))
    result = invoke(request, model_timeout=1.5 if not cancel else None, cancel=cancel)
    pid = int((tmp_path / "sleeper.pid").read_text())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        status = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], text=True,
                                capture_output=True, timeout=2).stdout.strip()
        if not status or status.startswith("Z"):
            break
        time.sleep(0.05)
    else:
        os.kill(pid, signal.SIGKILL)
        pytest.fail("the fixture descendant was still running after the protocol turn")
    assert result.returncode == exit_code, result.stderr
    if mutated:
        assert "files changed while the agent ran: protected.md" in result.stderr


def test_concurrent_message_refused_and_dead_lock_taken_over(vault, standin):
    invoke, log, state = standin
    request = _request(vault)
    with chat_lock(state, request.key):
        result = invoke(request)
        assert "chat is busy" in result.stdout
        assert not _calls(log)
    lock = state / "locks" / f"{request.key}.lock"
    lock.write_text('{"pid":4194311,"started_at":"crashed"}')
    assert invoke(request).returncode == 0
    assert len(_calls(log)) == 1
    assert "lock-takeover" in (state / "log.jsonl").read_text()


def test_separate_chats_and_reset(vault, standin):
    invoke, log, state = standin
    a = _request(vault, message="wait for the test")
    b = _request(vault)
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(invoke, a)
        deadline = time.monotonic() + 5
        while not log.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert invoke(b).returncode == 0
        assert not running.done()
        assert running.result().returncode == 0
    assert _map(state, a)["thread_id"] != _map(state, b)["thread_id"]
    for folder in (state, state / "chats", state / "locks", state / "turns", state / "turns" / a.key):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    for path in (state / "chats" / f"{a.key}.json", *list((state / "turns" / a.key).iterdir())):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    proposal_id = "prop-reset"
    proposals = state / "proposals"
    proposal_file = proposals / f"{proposal_id}.json"
    write_private(proposal_file, json.dumps({"chat_key": a.key, "state": "presented", "history": []}).encode())
    assert stat.S_IMODE(proposals.stat().st_mode) == 0o700
    assert stat.S_IMODE(proposal_file.stat().st_mode) == 0o600
    save_map(state, a.key, replace(ChatMap(**_map(state, a)), pending_proposal_id=proposal_id))
    assert invoke(_request(vault, a.chat_id, resume=True, message="/reset")).returncode == 0
    reset = _map(state, a)
    assert reset["state"] == "reset"
    assert reset["thread_id"] is None
    assert reset["pending_proposal_id"] is None
    assert json.loads(proposal_file.read_bytes())["state"] == "reset"
    assert "no checked change" in invoke(_request(vault, a.chat_id, resume=True, message="yes")).stdout
    assert len(_calls(log)) == 2
    assert invoke(_request(vault, a.chat_id, resume=True)).returncode == 0
    assert _calls(log)[-1]["argv"][1] == "--json"



def test_reset_accepts_the_same_spellings_as_the_trusted_command_filter(vault, standin):
    """Every spelling controller_message() treats as /reset must actually reset, never fall through."""
    invoke, log, state = standin
    a = _request(vault)
    assert invoke(a).returncode == 0
    reset = invoke(_request(vault, a.chat_id, resume=True, message="  /Reset! "))
    assert reset.returncode == 0
    assert "Reset." in reset.stdout
    assert _map(state, a)["state"] == "reset"
    assert len(_calls(log)) == 1

def test_cancelled_turn_emits_no_later_progress_and_resumes_cleanly(vault, standin, tmp_path):
    invoke, log, state = standin
    first = _request(vault, message="with progress and start sleeper")
    cancelled = invoke(first, cancel=True, wait_for_stdout="*· searching the library")
    assert cancelled.returncode == 143, cancelled.stderr
    assert "*· searching the library" in cancelled.stdout
    assert "Answer" not in cancelled.stdout
    assert not (state / "proposals").exists()

    pid = int((tmp_path / "sleeper.pid").read_text())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        status = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], text=True,
                                capture_output=True, timeout=2).stdout.strip()
        if not status or status.startswith("Z"):
            break
        time.sleep(0.05)
    else:
        os.kill(pid, signal.SIGKILL)
        pytest.fail("the fixture descendant was still running after cancellation")

    resumed = invoke(_request(vault, first.chat_id, resume=True, message="with progress continue"))
    assert resumed.returncode == 0, resumed.stderr
    assert "*· searching the library" in resumed.stdout
    assert "Answer" in resumed.stdout
    assert resumed.stdout.index("*· searching the library") < resumed.stdout.index("Answer")
    calls = _calls(log)
    assert len(calls) == 2
    assert calls[1]["argv"][1] == "resume"
    assert calls[0]["thread"] == calls[1]["thread"]


def test_managed_pdf_is_opt_in_and_switches_on_resume(vault, standin, monkeypatch):
    invoke, log, state = standin
    request = _request(vault)
    assert invoke(request).returncode == 0
    config = state / "config.json"
    for enabled in (True, False):
        config.write_text(
            json.dumps({"schema": "learningos-chat-config/2", "managed_pdf": enabled})
        )
        response = invoke(_request(vault, request.chat_id, resume=True))
        assert response.returncode == 0, response.stderr
    native, managed, restored = _calls(log)
    base_brief = render_brief(vault, _brief_inputs(resolve_scope(vault, None), None, False, ""))
    assert base_brief in native["prompt"] and base_brief in restored["prompt"]
    assert "`material-span FILE:PAGE`" in native["prompt"]
    assert "`material_span`" in managed["prompt"] and "`material-span FILE:PAGE`" not in managed["prompt"]
    for call in (native, restored):
        assert "LOS_CHAT_MANAGED_PDF" not in call["env"]
        assert "learningos_research" not in str(call["argv"])
    argv = managed["argv"]
    settings = tomllib.loads("\n".join(argv[i + 1] for i, key in enumerate(argv) if key == "-c"))
    server = settings["mcp_servers"]["learningos_research"]
    assert server["required"] and server["enabled_tools"] == ["material_span", "page_card"]
    assert server["command"] == str(vault / ".venv/bin/python")
    args = server["args"]
    assert args[2] == str(vault / "tools/research_confined_server.py")
    assert args[args.index("--response-format") + 1] == "evidence-v1"
    assert args[args.index("--max-concurrent") + 1] == "8"
    assert not Path(args[args.index("--scratch-dir") + 1]).exists()
    marker = settings["shell_environment_policy"]["set"]
    assert marker == {"LOS_CHAT_MANAGED_PDF": "1", "LOS_REPLY": "text"} and "LOS_CHAT_MANAGED_PDF" in managed["env"]
    refusal = subprocess.run(
        [
            sys.executable,
            str(TOOLS / "los.py"),
            "--root",
            str(vault),
            "material-span",
            "--material",
            "doc.pdf",
            "--pages",
            "pdf p. 1",
            "--extract",
        ],
        capture_output=True,
        text=True,
        env=os.environ | marker,
    )
    assert refusal.returncode == 2 and "material_span" in refusal.stderr
    config.write_text(json.dumps({"schema": "learningos-chat-config/2", "managed_pdf": "false"}))
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    assert obsidian_chat.load_chat_config(state).error


def test_unremovable_scratch_still_releases_the_research_view(vault, tmp_path, monkeypatch, capsys):
    """Each end-of-turn cleanup runs even when an earlier one fails."""
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(
        json.dumps({"schema": "learningos-chat-config/2", "managed_pdf": True})
    )
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")

    class UnremovableScratch(tempfile.TemporaryDirectory):
        def cleanup(self) -> None:
            super().cleanup()
            if Path(self.name).name.startswith("los-mre-"):
                raise OSError("scratch folder could not be removed")

    released = []
    release = obsidian_chat.cleanup_research_view_leaf

    def recording_release(leaf, owner_fd):
        released.append(leaf)
        release(leaf, owner_fd)

    def fake_turn(_root, _cmd, _env, _prompt, _stderr, on_thread, *, provider=None, recorder=None):
        del provider, recorder
        on_thread("33333333-3333-4333-8333-333333333333")
        return 0, "Answer"

    monkeypatch.setattr(obsidian_chat.tempfile, "TemporaryDirectory", UnremovableScratch)
    monkeypatch.setattr(obsidian_chat, "cleanup_research_view_leaf", recording_release)
    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)
    assert obsidian_chat.handle_chat(vault, _request(vault), lambda: "/fake/codex") != 0
    assert "scratch folder could not be removed" in capsys.readouterr().err
    assert len(released) == 1
    leaf = released[0]
    assert not leaf.exists() and not (leaf.parent / f"{leaf.name}.owner").exists()


def test_research_guidance_is_opt_in_and_replaced_on_resume(vault, standin, monkeypatch):
    invoke, log, state = standin
    request = _request(vault)
    assert invoke(request).returncode == 0
    config = state / "config.json"
    for enabled in (True, True, False):
        config.write_text(json.dumps({"schema": "learningos-chat-config/2", "codex_research": enabled}))
        response = invoke(_request(vault, request.chat_id, resume=True))
        assert response.returncode == 0, response.stderr
    native, enabled_call, unchanged, restored = _calls(log)
    base_brief = render_brief(vault, _brief_inputs(resolve_scope(vault, None), None, False, ""))
    assert base_brief in native["prompt"] and base_brief in restored["prompt"]
    assert "KNOWLEDGE" not in unchanged["prompt"] and "YOU ARE" not in unchanged["prompt"].upper()
    assert len(enabled_call["prompt"]) > len(unchanged["prompt"])
    for token in ("research-context", "research-inspect", "search \"words\" --type note --content",
                  "120 for a command", "research.capture"):
        assert token in enabled_call["prompt"] and token not in unchanged["prompt"]
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    for schema, value in [(1, True), (2, 1), (2, "false")]:
        config.write_text(json.dumps({"schema": f"learningos-chat-config/{schema}", "codex_research": value}))
        assert obsidian_chat.load_chat_config(state).error


def test_research_guidance_fits_long_vault_path():
    root = Path("/" + "d" * 203) / "LearningOS" / "repository"
    inputs = {"scope": "界" * 420, "web": "Web search is OFF.", "preflight": "long" * 60,
              "research": "1"}
    brief = render_brief(root, inputs)
    assert len(brief.encode()) <= obsidian_chat.BRIEF_MAX_BYTES
    assert "research-context" in brief and "research.capture" in brief and "after his yes" in brief


def test_codex_fixture_requests_remain_unchanged_after_claude_integration(vault, standin):
    """Phase 6 non-regression: Codex prompts, argv, and state stay aligned across turns."""
    invoke, log, state = standin
    first = _request(vault, message="Explain theorem A")
    assert invoke(first).returncode == 0
    second = _request(vault, first.chat_id, resume=True, message="Follow up")
    assert invoke(second).returncode == 0
    call1, call2 = _calls(log)
    expected_inputs = _brief_inputs(
        resolve_scope(vault, None, "Explain theorem A"),
        None,
        False,
        "LearningOS preflight is unavailable in this vault.",
    )
    msg_ctx = brief_delta({}, {"scope": expected_inputs["scope"], "preflight": expected_inputs["preflight"]})
    expected_first_prompt = (
        render_brief(vault, expected_inputs)
        + "\n\n"
        + msg_ctx
        + "\n\n"
        + obsidian_chat.model_prompt(first)
    )
    expected_second_prompt = obsidian_chat.model_prompt(second)
    assert call1["prompt"] == expected_first_prompt
    assert call2["prompt"] == expected_second_prompt
    for call in (call1, call2):
        assert "--system-prompt-file" not in call["argv"]
        assert "<turn_context>" not in call["prompt"]
        assert "<open_note_" not in call["prompt"]
    assert not (state / "claude").exists()


def _commit_curriculum_repo(tmp_path: Path) -> Path:
    root = curriculum_mini(tmp_path / "repo")
    (root / ".gitignore").write_text(
        "generated/*\noperations/diagnostics/\noperations/transactions/.inflight/\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-q", "-m", "init"],
        check=True,
    )
    return root


def _capture_envelope(root: Path, key: str, title: str) -> str:
    ctx = json.loads(run_los(root, "plan-edit-context", "unit-demo-l01", "--brief").stdout)
    env = {
        "schema_version": 2,
        "request_id": f"req-{key}",
        "idempotency_key": key,
        "capability": "capture.create",
        "channel": "operator",
        "expected_snapshot": ctx["snapshot_id"],
        "expected_revisions": {f"capture-request:{key}": 0},
        "payload": {"title": title, "text": "Captured concurrently"},
        "approval": {"kind": "operator-approval", "subject_sha256": ""},
    }
    env["approval"]["subject_sha256"] = intent_sha256(env)
    return json.dumps(env)


def test_run_session_turn_keeps_answer_when_receipted_transaction_commits(tmp_path: Path) -> None:
    root = _commit_curriculum_repo(tmp_path)
    binary = tmp_path / "concurrent-tx-standin"
    binary.write_text(
        f"""#!{sys.executable}
import json, os, subprocess, sys
payload = sys.stdin.read()
proc = subprocess.run(
    [sys.executable, {str(TOOLS / "los.py")!r}, "--root", {str(root)!r},
     "capability", "capture.create", "--payload-file", "-"],
    input=os.environ["ENVELOPE"], text=True, capture_output=True, check=True,
)
assert json.loads(proc.stdout)["ok"] is True
print(json.dumps({{"type": "thread.started", "thread_id": "11111111-1111-4111-8111-111111111111"}}))
item = {{"type": "agent_message", "text": json.dumps({{"answer_markdown": "Answer", "proposal": None}})}}
print(json.dumps({{"type": "item.completed", "item": item}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 1}}}}))
""",
        encoding="utf-8",
    )
    binary.chmod(0o700)

    for step, key, title in ((1, "idem-concurrent-1", "First save"), (2, "idem-concurrent-2", "Second save")):
        stderr_path = tmp_path / f"turn-{step}.stderr.txt"
        env = dict(os.environ) | {"ENVELOPE": _capture_envelope(root, key, title)}
        status, answer = run_session_turn(
            root, [str(binary)], env, "Explain", stderr_path, lambda _t: None,
        )
        assert status == 0
        assert json.loads(answer)["answer_markdown"] == "Answer"


def test_run_session_turn_still_refuses_unreceipted_data_or_mixed_changes(tmp_path: Path) -> None:
    root = _commit_curriculum_repo(tmp_path)
    binary = tmp_path / "dirty-standin"
    binary.write_text(
        f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys
mode = sys.stdin.read().strip()
root = pathlib.Path({str(root)!r})
if mode in ("unreceipted-data", "mixed"):
    (root / "work/inbox/rogue.md").write_text("rogue\\n", encoding="utf-8")
if mode == "mixed":
    (root / "protected.md").write_text("rogue\\n", encoding="utf-8")
    subprocess.run(
        [sys.executable, {str(TOOLS / "los.py")!r}, "--root", str(root),
         "capability", "capture.create", "--payload-file", "-"],
        input=os.environ["ENVELOPE"], text=True, capture_output=True, check=True,
    )
if mode == "rogue-tx":
    (root / "operations/transactions").mkdir(parents=True, exist_ok=True)
    (root / "operations/transactions/rogue.yaml").write_text("bogus: true\\n", encoding="utf-8")
print(json.dumps({{"type": "thread.started", "thread_id": "11111111-1111-4111-8111-111111111111"}}))
item = {{"type": "agent_message", "text": json.dumps({{"answer_markdown": "Answer", "proposal": None}})}}
print(json.dumps({{"type": "item.completed", "item": item}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 1}}}}))
""",
        encoding="utf-8",
    )
    binary.chmod(0o700)

    with pytest.raises(GitStatusError) as exc1:
        run_session_turn(root, [str(binary)], dict(os.environ), "unreceipted-data", tmp_path / "1.err", lambda _t: None)
    assert "work/inbox/rogue.md" in str(exc1.value)
    (root / "work/inbox/rogue.md").unlink()

    with pytest.raises(GitStatusError) as exc2:
        run_session_turn(root, [str(binary)], dict(os.environ), "rogue-tx", tmp_path / "2.err", lambda _t: None)
    assert "operations/transactions/rogue.yaml" in str(exc2.value)
    (root / "operations/transactions/rogue.yaml").unlink()

    env = dict(os.environ) | {"ENVELOPE": _capture_envelope(root, "idem-mixed-1", "Valid concurrent")}
    with pytest.raises(GitStatusError) as exc3:
        run_session_turn(root, [str(binary)], env, "mixed", tmp_path / "3.err", lambda _t: None)
    message = str(exc3.value)
    assert "protected.md" in message
    assert "work/inbox/rogue.md" in message
    assert "idempotency.yaml" not in message
    assert "valid-concurrent" not in message


def _commit_capture(root: Path, key: str, title: str) -> dict[str, object]:
    proc = subprocess.run(
        [sys.executable, "-B", str(TOOLS / "los.py"), "--root", str(root),
         "capability", "capture.create", "--payload-file", "-"],
        input=_capture_envelope(root, key, title),
        text=True, capture_output=True, check=True,
    )
    return json.loads(proc.stdout)


def _unreceipted_after(root: Path, before: dict[str, str | None], receipts_before: set[str]) -> set[str]:
    from learning_os.adapters.obsidian_chat_core import snapshot_tree, tree_diff

    changed = tree_diff(before, snapshot_tree(root))
    return obsidian_chat._unreceipted_turn_changes(root, before, changed, receipts_before)


def _begin_turn(root: Path) -> tuple[dict[str, str | None], set[str]]:
    from learning_os.adapters.obsidian_chat_core import snapshot_tree

    return snapshot_tree(root), obsidian_chat.receipt_index(root)[0]


def test_unreceipted_turn_changes_excuses_one_and_multiple_real_commits(tmp_path: Path) -> None:
    root = _commit_curriculum_repo(tmp_path)
    before, receipts_before = _begin_turn(root)
    _commit_capture(root, "idem-batch-1", "First save")
    assert _unreceipted_after(root, before, receipts_before) == set()

    before, receipts_before = _begin_turn(root)
    _commit_capture(root, "idem-batch-2", "Second save")
    _commit_capture(root, "idem-batch-3", "Third save")
    assert _unreceipted_after(root, before, receipts_before) == set()


@pytest.mark.parametrize("status", ["pending", "prepared"])
def test_unreceipted_turn_changes_refuses_uncommitted_receipt_and_ledgers(
    tmp_path: Path, status: str,
) -> None:
    root = _commit_curriculum_repo(tmp_path)
    before, receipts_before = _begin_turn(root)
    result = _commit_capture(root, f"idem-{status}-1", "Interrupted")
    rid = str(result["transaction_id"])
    receipt_path = root / "operations/transactions" / f"{rid}.yaml"
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["status"] = status
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")
    missing = _unreceipted_after(root, before, receipts_before)
    assert f"operations/transactions/{rid}.yaml" in missing
    assert "operations/transactions/idempotency.yaml" in missing
    assert "operations/transactions/revisions.yaml" in missing
    assert any(path.startswith("work/inbox/") for path in missing)


def test_unreceipted_turn_changes_refuses_tampered_writes_and_missing_idempotency_row(
    tmp_path: Path,
) -> None:
    for case in ("tampered-sha", "missing-row"):
        root = _commit_curriculum_repo(tmp_path / case)
        before, receipts_before = _begin_turn(root)
        result = _commit_capture(root, f"idem-{case}", "Tamper target")
        rid = str(result["transaction_id"])
        receipt_path = root / "operations/transactions" / f"{rid}.yaml"
        if case == "tampered-sha":
            receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
            receipt["writes"][0]["sha256_after"] = "0" * 64
            receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")
        else:
            ledger = root / "operations/transactions/idempotency.yaml"
            data = yaml.safe_load(ledger.read_text(encoding="utf-8"))
            data["entries"] = {}
            ledger.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        missing = _unreceipted_after(root, before, receipts_before)
        assert f"operations/transactions/{rid}.yaml" in missing, case
        assert "operations/transactions/idempotency.yaml" in missing, case
        assert "operations/transactions/revisions.yaml" in missing, case
        assert any(path.startswith("work/inbox/") for path in missing), case


def test_unreceipted_turn_changes_refuses_malformed_receipt_file(tmp_path: Path) -> None:
    root = _commit_curriculum_repo(tmp_path)
    before, receipts_before = _begin_turn(root)
    _commit_capture(root, "idem-malformed-1", "Valid save")
    bad = root / "operations/transactions/rogue.yaml"
    bad.write_text("bogus: true\n", encoding="utf-8")
    missing = _unreceipted_after(root, before, receipts_before)
    assert "operations/transactions/rogue.yaml" in missing


def test_unreceipted_turn_changes_excuses_lineage_only_when_a_receipt_explains_it(
    tmp_path: Path,
) -> None:
    root = _commit_curriculum_repo(tmp_path)
    before, receipts_before = _begin_turn(root)
    _commit_capture(root, "idem-lineage-1", "Valid save")
    lineage = root / "operations/transactions/lineage.yaml"
    lineage.write_text("schema_version: 1\ntype: transaction-lineage-ledger\nrows: forged\n", encoding="utf-8")
    missing = _unreceipted_after(root, before, receipts_before)
    assert missing == {"operations/transactions/lineage.yaml"}


def test_codex_sends_open_note_once_resends_on_change_or_ten_turns_while_claude_resends(vault, standin) -> None:
    invoke, log, state = standin
    note_a = ("Backpropagation updates weights via the chain rule.\n" * 600)
    note_b = ("Gradient descent steps opposite to the gradient.\n" * 600)
    assert len(note_a.encode("utf-8")) > 30_000
    cid = str(uuid4())

    def send(message: str, *, resume: bool, path: str, text: str, selection: str | None = None):
        req = ChatRequest(
            cid, resume, "n" * 43, message,
            ChatContext(vault, path, text, selection, None),
        )
        assert invoke(req).returncode == 0
        return req

    r1 = send("First question", resume=False, path="notes/aml-l09.md", text=note_a)
    send("Second question", resume=True, path="notes/aml-l09.md", text=note_a, selection="chain rule")
    send("Third question", resume=True, path="notes/aml-l09.md", text=note_a)
    send("After edit", resume=True, path="notes/aml-l09.md", text=note_b)
    send("After switch", resume=True, path="notes/aml-l10.md", text=note_b)
    for idx in range(6, 15):
        send(f"Follow-up {idx}", resume=True, path="notes/aml-l10.md", text=note_b)
    send("Turn 15 resend", resume=True, path="notes/aml-l10.md", text=note_b)

    calls = _calls(log)
    assert len(calls) == 15
    assert "Backpropagation updates weights" in calls[0]["prompt"]
    for idx in (1, 2):
        assert "The open note is unchanged: notes/aml-l09.md" in calls[idx]["prompt"]
        assert "Backpropagation updates weights" not in calls[idx]["prompt"]
    assert "Selection from the open note:\nchain rule" in calls[1]["prompt"]
    assert "Gradient descent steps" in calls[3]["prompt"]
    assert "notes/aml-l10.md" in calls[4]["prompt"]
    assert "Gradient descent steps" in calls[4]["prompt"]
    for idx in range(5, 14):
        assert "The open note is unchanged: notes/aml-l10.md" in calls[idx]["prompt"]
        assert "Gradient descent steps" not in calls[idx]["prompt"]
    assert "Gradient descent steps" in calls[14]["prompt"]
    assert "The open note is unchanged" not in calls[14]["prompt"]

    saved = _map(state, r1)
    assert saved["shown"]["note"][1] == "15"

    claude_inputs = _brief_inputs(Scope(), "notes/aml-l10.md", False, "") | {
        "research_memory": "",
        "semantic_retrieval": "",
    }
    claude_prompt = compose_claude_prompt(
        ChatRequest(cid, True, "n" * 43, "Claude resend", ChatContext(vault, "notes/aml-l10.md", note_b, None, None)),
        claude_inputs,
    )
    assert "Gradient descent steps" in claude_prompt
    assert "The open note is unchanged" not in claude_prompt


def test_unreceipted_turn_changes_refuses_unrelated_ledger_modification_with_valid_save(
    tmp_path: Path,
) -> None:
    for case in ("revisions-extra", "idempotency-tampered"):
        root = _commit_curriculum_repo(tmp_path / case)
        before, receipts_before = _begin_turn(root)
        result = _commit_capture(root, f"idem-ledger-{case}", "Valid save")
        if case == "revisions-extra":
            from learning_os.store.revisions import (
                dump_revisions,
                load_revisions,
                revision_ledger_path,
            )

            revisions = load_revisions(root)
            revisions["rogue-artifact"] = 7
            revision_ledger_path(root).write_text(dump_revisions(revisions), encoding="utf-8")
            expected = "operations/transactions/revisions.yaml"
        else:
            from learning_os.store.evidence import (
                dump_idempotency_entries,
                idempotency_ledger_path,
                load_idempotency_entries,
            )

            entries = load_idempotency_entries(root)
            key = f"idem-ledger-{case}"
            entries[key]["snapshot_after"] = "sha256:" + "0" * 64
            idempotency_ledger_path(root).write_text(
                dump_idempotency_entries(entries), encoding="utf-8",
            )
            expected = "operations/transactions/idempotency.yaml"
        missing = _unreceipted_after(root, before, receipts_before)
        assert expected in missing, (case, result, missing)


def test_unreceipted_turn_changes_refuses_forged_before_image(tmp_path: Path) -> None:
    root = _commit_curriculum_repo(tmp_path)
    before, receipts_before = _begin_turn(root)
    result = _commit_capture(root, "idem-before-image", "Valid save")
    rid = str(result["transaction_id"])
    receipt_path = root / "operations/transactions" / f"{rid}.yaml"
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    assert receipt["writes"][0]["created"] is True
    receipt["writes"][0]["sha256_before"] = "0" * 64
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")
    missing = _unreceipted_after(root, before, receipts_before)
    assert f"operations/transactions/{rid}.yaml" in missing
    assert "operations/transactions/idempotency.yaml" in missing
    assert "operations/transactions/revisions.yaml" in missing


def test_unreceipted_turn_changes_excuses_two_saves_to_the_same_file(
    tmp_path: Path,
) -> None:
    from gateway_helpers import approved_v2_call

    root = _commit_curriculum_repo(tmp_path)
    before, receipts_before = _begin_turn(root)
    for number in (1, 2):
        result = approved_v2_call(
            root,
            capability="unit.note.append",
            payload={
                "unit_id": "unit-demo-l01",
                "stage_id": ["stage-demo"],
                "text": f"Unit note save {number}.",
            },
            artifact_ids=["unit-demo-l01"],
            idempotency_key=f"idem-same-file-{number}",
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
    assert _unreceipted_after(root, before, receipts_before) == set()
