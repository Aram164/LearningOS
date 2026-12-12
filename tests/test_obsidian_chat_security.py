"""Obsidian chat markers carry hints and never grant model write access."""

import io
import json
import subprocess
import sys
from types import SimpleNamespace

import codex_obsidian

from learning_os.adapters.obsidian_chat import (
    PROTOCOL,
    CapabilityHint,
    parse_capability_hint,
    read_request,
)

MARKER = "[LearningOS capability:stage-progress module=module-x unit=unit-y stage=stage-z]"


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


def _record_fake_codex(monkeypatch):
    calls = []
    monkeypatch.setattr(codex_obsidian, "codex_binary", lambda: "/fake/codex")

    def run(argv, **kwargs):
        calls.append((argv, kwargs["input"]))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(codex_obsidian.subprocess, "run", run)
    return calls


def _assert_read_only(argv):
    assert argv[:2] == ["/fake/codex", "exec"]
    assert argv[argv.index('-c') + 1] == 'sandbox_mode="read-only"'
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
    assert list(tmp_path.iterdir()) == []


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
    assert list(tmp_path.iterdir()) == []
