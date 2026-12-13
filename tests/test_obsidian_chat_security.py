"""Obsidian chat markers carry hints and never grant model write access."""

import io
import json
import signal
import subprocess
import sys
import tomllib
from types import SimpleNamespace

import codex_obsidian
import pytest

from learning_os.adapters import obsidian_chat
from learning_os.adapters.obsidian_chat import (
    PROTOCOL,
    CapabilityHint,
    parse_capability_hint,
    read_request,
)

MARKER = "[LearningOS capability:stage-progress module=module-x unit=unit-y stage=stage-z]"


@pytest.fixture(autouse=True)
def isolate_chat(monkeypatch, tmp_path):
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(tmp_path / "chat-state"))
    config = tmp_path / ".codex"
    config.mkdir()
    (config / "config.toml").write_text('model = "test"\nmodel_reasoning_effort = "high"\n')


def _request(root, *, message, note=None, selection=None, resume=False):
    return json.dumps({
        "protocol": PROTOCOL,
        "chat_id": "5f9f9572-864a-475c-ac32-3fc083ec4e7b",
        "resume": resume,
        "nonce": "n" * 43,
        "user_message": message,
        "context": {"vault_path": str(root), "active_file_path": None,
                    "active_file_text": note, "selection": selection, "cursor": None},
        "plugin": {"version": "1.5.3", "patch": "learningos-chat-patch/1"},
    }).encode() + b"\n"


def _run_protocol(monkeypatch, root, raw):
    monkeypatch.setattr(codex_obsidian, "ROOT", root)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    return codex_obsidian.main(["--protocol", PROTOCOL])


def _record_fake_codex(monkeypatch, *, result=0):
    calls = []
    monkeypatch.setattr(codex_obsidian, "codex_binary", lambda: "/fake/codex")
    monkeypatch.setattr(obsidian_chat, "snapshot_tree", lambda root: {})

    def run(argv, **kwargs):
        calls.append((argv, kwargs["input"]))
        return subprocess.CompletedProcess(argv, result)

    def run_session(root, argv, env, prompt, stderr_path, on_thread, *, provider=None):
        calls.append((argv, prompt))
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.touch()
        on_thread("83fecf57-abe3-4662-aba2-78cf843114f1")
        return result, "Answer"

    monkeypatch.setattr(obsidian_chat.subprocess, "run", run)
    monkeypatch.setattr(obsidian_chat, "run_session_turn", run_session)
    monkeypatch.setattr(obsidian_chat, "gateway_result", lambda *args: (2, {"error": {"message": "refused"}}))
    return calls


def _assert_read_only(argv):
    assert argv[:2] == ["/fake/codex", "exec"]
    config = tomllib.loads("\n".join(argv[i + 1] for i, a in enumerate(argv) if a == "-c"))
    assert config["default_permissions"] == "phase-a" and "sandbox_mode" not in config
    profile = config["permissions"]["phase-a"]
    assert set(profile["filesystem"].values()) == {"read"}
    assert profile["network"] == {"enabled": False}
    assert config["approval_policy"] == "never" and config["web_search"] == "disabled"
    assert not {"--sandbox", "workspace-write", "danger-full-access", "--add-dir", "--last",
                "--dangerously-bypass-approvals-and-sandbox"}.intersection(argv)


def test_marker_in_note_text_or_selection_is_ignored(monkeypatch, tmp_path):
    calls = _record_fake_codex(monkeypatch)
    raw = _request(tmp_path, message="explain this", note=MARKER, selection=MARKER)
    request = read_request(io.BytesIO(raw), root=tmp_path)
    assert parse_capability_hint(request.user_message) is None
    assert _run_protocol(monkeypatch, tmp_path, raw) == 0
    [(argv, prompt)] = calls
    _assert_read_only(argv)
    assert prompt.count(MARKER) == 2


def test_marker_in_user_message_is_hint_only(monkeypatch, tmp_path):
    calls = _record_fake_codex(monkeypatch)
    raw = _request(tmp_path, message=MARKER)
    request = read_request(io.BytesIO(raw), root=tmp_path)
    assert parse_capability_hint(request.user_message) == CapabilityHint(
        "stage-progress", "module-x", "unit-y", "stage-z",
    )
    assert _run_protocol(monkeypatch, tmp_path, raw) == 0
    [(argv, prompt)] = calls
    _assert_read_only(argv)
    assert MARKER in prompt


@pytest.mark.parametrize(("kind", "message", "expected"), [
    ("first", "explain the definition", 0),
    ("resume", "give another example", 0),
    ("first", "log: finished exercise 4", 0),
    ("first", "Ja!", 0),
    ("legacy", MARKER, 0),
])
def test_every_turn_kind_is_read_only(monkeypatch, tmp_path, kind, message, expected):
    calls = _record_fake_codex(monkeypatch)
    if kind == "legacy":
        assert codex_obsidian.main([message]) == expected
    else:
        raw = _request(tmp_path, message=message, resume=kind == "resume")
        assert _run_protocol(monkeypatch, tmp_path, raw) == expected
    if kind == "legacy" or message == "explain the definition":
        [(argv, _)] = calls
        _assert_read_only(argv)
    else:
        assert calls == []


@pytest.mark.parametrize("model_exit", [0, 1])
def test_canonical_change_is_reported_on_exit_0_and_exit_1(
    monkeypatch, mini_repo, tmp_path, capsys, model_exit,
):
    subprocess.run(["git", "init", "-q"], cwd=mini_repo, check=True)
    fake = tmp_path / "fake-codex"
    log = tmp_path / "codex.jsonl"
    fake.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "with Path('records/modules.yaml').open('a') as target:\n"
        "    target.write('\\n')\n"
        f"Path({str(log)!r}).write_text('fixture turn\\n')\n"
        f"raise SystemExit({model_exit})\n",
    )
    fake.chmod(0o700)
    monkeypatch.setenv("LEARNINGOS_CODEX_BIN", str(fake))
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(tmp_path / "chat-state"))
    calls = []
    run = subprocess.run

    def record(argv, **kwargs):
        calls.append(argv)
        return run(argv, **kwargs)

    monkeypatch.setattr(obsidian_chat.subprocess, "run", record)
    config = mini_repo / ".codex"
    config.mkdir(exist_ok=True)
    (config / "config.toml").write_text('model = "test"\nmodel_reasoning_effort = "high"\n')
    monkeypatch.setattr(codex_obsidian, "ROOT", mini_repo)
    assert codex_obsidian.main(["explain"]) == (model_exit or 2)
    output = capsys.readouterr()
    for channel in (output.out, output.err):
        assert "LearningOS: files changed while the agent ran: records/modules.yaml" in channel
    assert [argv[0] for argv in calls] == ["git", str(fake), "git"]
    assert len(log.read_text().splitlines()) == 1
    assert not (tmp_path / "chat-state").exists()


@pytest.mark.parametrize(("interruption", "expected"), [
    ("timeout", 124), ("keyboard", 130), ("terminate", 143),
])
def test_interrupted_model_turn_still_checks_tree(monkeypatch, tmp_path, interruption, expected):
    calls = []

    def snapshot(root):
        calls.append(root)
        return {}

    def interrupted(argv, **kwargs):
        if interruption == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if interruption == "terminate":
            signal.raise_signal(signal.SIGTERM)
        raise KeyboardInterrupt

    previous_handler = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(obsidian_chat, "snapshot_tree", snapshot)
    monkeypatch.setattr(obsidian_chat.subprocess, "run", interrupted)
    assert obsidian_chat.run_model_turn(tmp_path, ["fake-codex"], "explain") == expected
    assert calls == [tmp_path, tmp_path]
    assert signal.getsignal(signal.SIGTERM) is previous_handler


@pytest.mark.parametrize("fail_before", [True, False])
def test_unknown_git_status_fails_closed(monkeypatch, tmp_path, capsys, fail_before):
    calls = _record_fake_codex(monkeypatch)
    observations = iter([fail_before, True])

    def snapshot(root):
        if next(observations):
            raise obsidian_chat.GitStatusError("unknown")
        return {}

    monkeypatch.setattr(obsidian_chat, "snapshot_tree", snapshot)
    monkeypatch.setattr(codex_obsidian, "ROOT", tmp_path)
    assert codex_obsidian.main(["explain"]) == 2
    output = capsys.readouterr()
    if fail_before:
        assert calls == []
        assert "cannot establish repository status before launching" in output.err
    else:
        assert len(calls) == 1
        assert "cannot prove the turn wrote nothing" in output.out
