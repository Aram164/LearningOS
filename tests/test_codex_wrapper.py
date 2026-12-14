"""Agentic Copilot → Codex safety-wrapper permission tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import codex_obsidian
import pytest
from conftest import route_legacy_turn_through_run

from learning_os.adapters import obsidian_chat


@pytest.mark.parametrize("version", [(3, 10), (3, 14)])
def test_reexec_preserves_venv_symlink_and_args(tmp_path, monkeypatch, version):
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    monkeypatch.setattr(codex_obsidian, "ROOT", tmp_path)
    monkeypatch.setattr(codex_obsidian, "sys", SimpleNamespace(
        version_info=version, prefix="/elsewhere", stderr=sys.stderr, argv=["wrapper", "--", "a b"]))
    monkeypatch.delenv("LEARNINGOS_CHAT_REEXEC", raising=False)

    def check_exec(path, args):
        assert path == python
        assert args == [str(python), codex_obsidian.__file__, "--", "a b"]
        assert os.environ["LEARNINGOS_CHAT_REEXEC"] == "1"
        raise OSError("exec failed")

    calls = []
    monkeypatch.setattr(os, "execv", lambda *args: calls.append(args) or check_exec(*args))
    with pytest.raises(SystemExit) as exc:
        codex_obsidian._ensure_repo_python()
    assert exc.value.code == 2 and len(calls) == 1
    assert "LEARNINGOS_CHAT_REEXEC" not in os.environ


@pytest.mark.parametrize("case", ["missing", "not-executable", "retry", "ready"])
def test_repo_python_guard(tmp_path, monkeypatch, capsys, case):
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    if case != "missing":
        python.touch(mode=0o600 if case == "not-executable" else 0o700)
    monkeypatch.setattr(codex_obsidian, "ROOT", tmp_path)
    monkeypatch.setattr(codex_obsidian, "sys", SimpleNamespace(
        version_info=(3, 14) if case == "ready" else (3, 10),
        prefix=str(tmp_path / ".venv"), stderr=sys.stderr))
    monkeypatch.setattr(os, "execv", lambda *args: pytest.fail("unexpected exec"))
    monkeypatch.delenv("LEARNINGOS_CHAT_REEXEC", raising=False)
    if case in {"retry", "ready"}:
        monkeypatch.setenv("LEARNINGOS_CHAT_REEXEC", "1")
    if case == "ready":
        codex_obsidian._ensure_repo_python()
        assert not capsys.readouterr().err
    else:
        with pytest.raises(SystemExit) as exc:
            codex_obsidian._ensure_repo_python()
        lines = capsys.readouterr().err.splitlines()
        assert exc.value.code == 2 and len(lines) == 1
        assert str(python) in lines[0] and "make setup" in lines[0]
    assert "LEARNINGOS_CHAT_REEXEC" not in os.environ


def test_gui_launcher_protocol_and_legacy(mini_repo, tmp_path):
    """Exercise the system shebang, forwarding stdin and a legacy prompt, with no paid CLI."""
    root = mini_repo.resolve()
    wrapper = root / "tools/codex_obsidian.py"
    shutil.copy2(codex_obsidian.__file__, wrapper)
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / ".codex").mkdir(exist_ok=True)
    (root / ".codex/config.toml").write_text('model = "test"\nmodel_reasoning_effort = "high"\n')
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    stub = tmp_path / "fake-codex"
    stub.write_text('#!/bin/sh\nif [ "$1" = --version ]; then echo "codex-cli 0.177.4"; exit 0; fi\n'
                    'test -z "$LEARNINGOS_CHAT_REEXEC" || exit 1\ncat\n')
    stub.chmod(0o700)
    env = {
        "PATH": "/usr/local/bin:/opt/homebrew/bin:" + os.environ["PATH"],
        "LEARNINGOS_CHAT_STATE_DIR": str(tmp_path / "chat-state"),
        "LEARNINGOS_CODEX_BIN": str(stub),
        "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
    }
    request = {
        "protocol": obsidian_chat.PROTOCOL, "chat_id": "182dae00-bb5d-4c79-8a22-f09918f1613f",
        "nonce": "n" * 43, "resume": False, "user_message": "log: GUI test",
        "context": {"vault_path": str(root), "active_file_path": None,
                    "active_file_text": None, "selection": None, "cursor": None},
        "plugin": {"version": "1.5.3", "patch": "learningos-chat-patch/1"},
    }
    before = obsidian_chat.receipt_index(root)[0]
    proc = subprocess.run([str(wrapper), "--protocol", obsidian_chat.PROTOCOL],
                          input=json.dumps(request) + "\n", cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0 and not proc.stderr, proc
    assert "Logged to your inbox: GUI test (receipt " in proc.stdout
    assert len(obsidian_chat.receipt_index(root)[0] - before) == 1
    legacy = subprocess.run([str(wrapper), "test prompt"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=20)
    assert legacy.returncode == 0 and not legacy.stderr, legacy
    assert "patch not installed" in legacy.stdout and "test prompt" in legacy.stdout


class Result:
    returncode = 0
    stdout = ""
    stderr = ""


@pytest.mark.parametrize("prompt", [
    "Explain this stage.",
    "[LearningOS approved operational write] Create the approved path.",
    "[LearningOS approved shelving apply] Apply shelving.",
    "[LearningOS capability:stage-note module=module-demo unit=unit-demo-l01 stage=stage-demo] Save the note.",
])
def test_legacy_prompt_always_uses_read_only_codex(monkeypatch, prompt):
    calls = []
    monkeypatch.setattr(obsidian_chat, "snapshot_tree", lambda root: {})
    monkeypatch.setattr(codex_obsidian, "codex_binary", lambda: "/fake/codex")
    monkeypatch.setattr(obsidian_chat.subprocess, "run",
                        lambda cmd, **kwargs: calls.append((cmd, kwargs)) or Result())
    route_legacy_turn_through_run(monkeypatch)
    assert codex_obsidian.main([prompt]) == 0
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert 'default_permissions="phase-a"' in cmd
    assert "permissions.phase-a.network.enabled=false" in cmd
    assert not any(arg.startswith("sandbox_mode=") for arg in cmd)
    assert 'approval_policy="never"' in cmd
    assert 'web_search="disabled"' in cmd
    assert set(obsidian_chat.DEPUTY_FEATURES) <= set(cmd)
    assert "--ephemeral" in cmd
    assert "--output-schema" not in cmd
    assert kwargs["input"] == prompt
    assert set(kwargs["env"]) == {"HOME", "PATH", "LANG", "TERM", "TMPDIR", "USER", "LOGNAME"}


class _FakeCompleted:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _run_git_status_only(returncode=0, stdout=b"", stderr=b""):
    """A fake ``subprocess.run`` that only understands the git-status call."""
    def fake_run(cmd, **kwargs):
        assert cmd[:2] == ["git", "status"], f"unexpected command: {cmd}"
        return _FakeCompleted(returncode=returncode, stdout=stdout, stderr=stderr)
    return fake_run


def test_dirty_paths_raises_on_nonzero_git_exit(monkeypatch, tmp_path):
    monkeypatch.setattr(obsidian_chat.subprocess, "run",
                        _run_git_status_only(returncode=128, stderr=b"fatal: not a git repository"))
    with pytest.raises(obsidian_chat.GitStatusError):
        obsidian_chat.dirty_paths(tmp_path)


def test_dirty_paths_raises_on_git_timeout(monkeypatch, tmp_path):

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)
    monkeypatch.setattr(obsidian_chat.subprocess, "run", fake_run)
    with pytest.raises(obsidian_chat.GitStatusError):
        obsidian_chat.dirty_paths(tmp_path)


def test_dirty_paths_raises_on_os_error(monkeypatch, tmp_path):

    def fake_run(cmd, **kwargs):
        raise OSError("git executable not found")
    monkeypatch.setattr(obsidian_chat.subprocess, "run", fake_run)
    with pytest.raises(obsidian_chat.GitStatusError):
        obsidian_chat.dirty_paths(tmp_path)


def test_dirty_paths_raises_on_malformed_status_line(monkeypatch, tmp_path):
    monkeypatch.setattr(obsidian_chat.subprocess, "run",
                        _run_git_status_only(stdout=b"not a real status line\n"))
    with pytest.raises(obsidian_chat.GitStatusError):
        obsidian_chat.dirty_paths(tmp_path)


def test_dirty_paths_reports_both_sides_of_a_rename(tmp_path):
    """A rename's source must never hide behind its destination.

    Reproduces the 2026-08-29 audit finding directly against real git output:
    the old quoted-line parser kept only a rename's destination, so the
    wrapper's scope check never saw the source leave.
    """
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    source = tmp_path / "records" / "critical.yaml"
    source.parent.mkdir(parents=True)
    source.write_text("critical\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True)

    destination = (
        tmp_path / "curriculum" / "modules" / "module-demo" / "units"
        / "unit-demo-l01" / "critical.yaml"
    )
    destination.parent.mkdir(parents=True)
    subprocess.run(["git", "mv", str(source), str(destination)], cwd=tmp_path, check=True)

    paths = obsidian_chat.dirty_paths(tmp_path)
    assert "records/critical.yaml" in paths
    assert "curriculum/modules/module-demo/units/unit-demo-l01/critical.yaml" in paths


def test_new_receipt_can_cover_both_sides_of_a_rename(monkeypatch, tmp_path):
    base = "curriculum/modules/module-demo/units/unit-demo-l01"
    old, new = f"{base}/old.yaml", f"{base}/new.yaml"
    monkeypatch.setattr(obsidian_chat, "receipt_index", lambda root: (
        {"transaction-a", "transaction-b"},
        {old: (None, "transaction-b"), new: ("ab" * 32, "transaction-b")},
    ))
    monkeypatch.setattr(obsidian_chat, "file_digest", lambda root, path: {old: None, new: "ab" * 32}[path])
    assert obsidian_chat.unreceipted_changes(tmp_path, {old, new}, {"transaction-a"}) == set()


@pytest.mark.parametrize("last_write", [
    None,
    ("cd" * 32, "transaction-a"),
    ("ee" * 32, "transaction-b"),
])
def test_direct_canonical_edit_without_a_matching_new_receipt_is_uncovered(monkeypatch, tmp_path, last_write):
    path = "curriculum/modules/module-demo/units/unit-demo-l01/note.md"
    ledger = {} if last_write is None else {path: last_write}
    monkeypatch.setattr(obsidian_chat, "receipt_index", lambda root: ({"transaction-a", "transaction-b"}, ledger))
    monkeypatch.setattr(obsidian_chat, "file_digest", lambda root, relative: "cd" * 32)
    assert obsidian_chat.unreceipted_changes(tmp_path, {path}, {"transaction-a"}) == {path}
