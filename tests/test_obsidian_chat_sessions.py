"""Use disposable git roots and a Codex stand-in for chat session tests."""

import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from repo_builders import add_curriculum, run_los

from learning_os.adapters import obsidian_chat
from learning_os.adapters.obsidian_chat import (
    PROTOCOL,
    ChatContext,
    ChatMap,
    ChatRequest,
    _brief_inputs,
    brief_delta,
    chat_lock,
    render_brief,
    resolve_scope,
    save_map,
)
from learning_os.domain.snapshot import StudyMap, Unit

TOOLS = Path(__file__).resolve().parents[1] / "tools"


@pytest.fixture
def standin(tmp_path):
    binary = tmp_path / "codex-fixture"
    log = tmp_path / "child-calls.jsonl"
    state = tmp_path / "state"
    source = f"""#!{sys.executable}
import json, os, sys, time, uuid
argv = sys.argv[1:]
prompt = sys.stdin.read()
thread = argv[-2] if argv[1] == "resume" else str(uuid.uuid4())
with open({str(log)!r}, "a") as out:
    out.write(json.dumps({{"argv": argv, "env": sorted(os.environ), "thread": thread, "prompt": prompt}}) + "\\n")
print(json.dumps({{"type": "thread.started", "thread_id": thread}}), flush=True)
if "wait for the test" in prompt:
    time.sleep(1.0)
item = {{"type": "agent_message", "text": json.dumps({{"answer_markdown": "Answer", "proposal": None}})}}
print(json.dumps({{"type": "item.completed", "item": item}}), flush=True)
"""
    binary.write_text(source)
    binary.chmod(0o700)
    env = os.environ | {
        "PYTHONPATH": str(TOOLS), "LEARNINGOS_CODEX_BIN": str(binary),
        "LEARNINGOS_CHAT_STATE_DIR": str(state), "CODEX_HOME": "should-not-pass",
        "OPENAI_CONFIG_MARKER": "should-not-pass",
    }

    def invoke(request):
        payload = {
            "protocol": PROTOCOL, "chat_id": request.chat_id, "resume": request.resume,
            "nonce": request.nonce, "user_message": request.user_message,
            "context": {"vault_path": str(request.context.vault_path)},
            "plugin": {"version": "1.5.3", "patch": "learningos-chat-patch/1"},
        }
        code = ("import sys; from pathlib import Path; import codex_obsidian; "
                "codex_obsidian.ROOT = Path(sys.argv[1]); "
                "sys.exit(codex_obsidian.main(['--protocol', 'learningos-chat/1']))")
        return subprocess.run(
            [sys.executable, "-B", "-c", code, str(request.context.vault_path)],
            text=True, input=json.dumps(payload) + "\n", env=env, capture_output=True, timeout=15,
        )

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
    for call in (a, b):
        assert 'sandbox_mode="read-only"' in call["argv"]
        assert 'approval_policy="never"' in call["argv"]
        assert "--last" not in call["argv"]
        # macOS may add this locale marker during exec.
        assert set(call["env"]) - {"__CF_USER_TEXT_ENCODING"} <= {
            "HOME", "PATH", "LANG", "TERM", "TMPDIR", "USER", "LOGNAME",
        }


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
    ('{"schema":"learningos-chat-config/1","web_search":true}', "live"), ("invalid", "disabled"),
])
def test_web_switch_and_resumed_brief(vault, standin, config, expected):
    invoke, log, state = standin
    if config is not None:
        state.mkdir()
        (state / "config.json").write_text(config)
    first = _request(vault)
    assert invoke(first).returncode == 0
    assert invoke(_request(vault, first.chat_id, resume=True)).returncode == 0
    a, b = _calls(log)
    assert f'web_search="{expected}"' in a["argv"]
    assert f'web_search="{expected}"' in b["argv"]
    assert f"Web search is {'ON' if expected == 'live' else 'OFF'}" in a["prompt"]
    assert "Web search is" not in b["prompt"]
    if config == "invalid":
        assert "config-refused" in (state / "log.jsonl").read_text()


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
        assert len(brief.encode()) <= 4096
        commands = set(re.findall(r"\.venv/bin/los['\"]? ([a-z-]+)", brief))
        assert commands == {"material-search", "research-context", "material-span", "inspect", "bootstrap"}
        assert commands <= set(verbs)
        assert brief_delta(inputs, inputs) == ""
        if prior is not None:
            assert brief_delta(prior, inputs) == "Scope: " + inputs["scope"]
        if path:
            assert "If you are reading a PDF, name it" in brief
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
    monkeypatch.setattr(obsidian_chat, "load_repo", lambda root: repo)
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
    proposal_id = "prop-reset"
    proposals = state / "proposals"
    proposals.mkdir()
    proposal_file = proposals / f"{proposal_id}.json"
    proposal_file.write_text(json.dumps({"chat_key": a.key, "state": "presented", "history": []}))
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
