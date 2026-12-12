"""Agentic Copilot → Codex safety-wrapper permission tests."""

from __future__ import annotations

import subprocess

import codex_obsidian
import pytest

from learning_os.adapters import obsidian_chat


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
    assert codex_obsidian.main([prompt]) == 0
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert 'sandbox_mode="read-only"' in cmd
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
