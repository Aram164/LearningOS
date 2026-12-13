"""Tests for the digest-pinned Agentic Copilot plugin patch and installer (P-1..P-6)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import obsidian_chat_plugin as ocp
import pytest

ROOT = Path(__file__).resolve().parents[1]
LIVE_MAIN_JS = ROOT / ".obsidian/plugins/agentic-copilot/main.js"
RUNNER = ROOT / "tests/fixtures/run_patched_adapter.mjs"
SYNTHETIC_PRISTINE = (
    b"var GenericCliAdapter = class {\n"
    b"  constructor(id, binaryName) {\n"
    b"    this.id = id;\n"
    b"    this.binaryName = binaryName;\n"
    b"  }\n"
    b"  buildSpawnArgs(opts) {\n"
    b"    return { command: this.binaryName, args: [opts.prompt] };\n"
    b"  }\n"
    b"  async *parseOutputStream(stdout) {\n"
    b"    for await (const chunk of stdout) {\n"
    b"      const text = chunk.toString();\n"
    b'      if (text.trim()) yield { role: "assistant", content: text, timestamp: Date.now() };\n'
    b"    }\n"
    b"  }\n"
    b"};\n"
)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _synthetic_patched() -> bytes:
    start = SYNTHETIC_PRISTINE.index(ocp._SPAWN, SYNTHETIC_PRISTINE.index(ocp._ADAPTER)) + len(ocp._SPAWN)
    insertion = Path(ocp.__file__).with_suffix(".patch.js").read_bytes()
    return SYNTHETIC_PRISTINE[:start] + insertion + SYNTHETIC_PRISTINE[start:]


@pytest.fixture
def plugin_fixture(tmp_path, monkeypatch):
    """Provide an isolated disposable plugin copy and pinned digests."""
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    if LIVE_MAIN_JS.is_file() and _digest(LIVE_MAIN_JS.read_bytes()) == ocp.PRISTINE_SHA256:
        pristine = LIVE_MAIN_JS.read_bytes()
        pristine_sha = ocp.PRISTINE_SHA256
        patched_sha = ocp.PATCHED_SHA256
    else:
        pristine = SYNTHETIC_PRISTINE
        pristine_sha = _digest(pristine)
        patched_sha = _digest(_synthetic_patched())
        monkeypatch.setattr(ocp, "PRISTINE_SHA256", pristine_sha)
        monkeypatch.setattr(ocp, "PATCHED_SHA256", patched_sha)
    (plugin_dir / "main.js").write_bytes(pristine)
    return plugin_dir, pristine, pristine_sha, patched_sha


def test_pinned_digests_are_valid_sha256_and_match_real_bundle(tmp_path):
    """B1: pinned digests are 64 lowercase hex chars and match real 1.5.3 bytes when present."""
    assert re.fullmatch(r"[0-9a-f]{64}", ocp.PRISTINE_SHA256)
    assert re.fullmatch(r"[0-9a-f]{64}", ocp.PATCHED_SHA256)
    assert ocp.PRISTINE_SHA256 != ocp.PATCHED_SHA256
    if LIVE_MAIN_JS.is_file() and _digest(LIVE_MAIN_JS.read_bytes()) == ocp.PRISTINE_SHA256:
        plugin_dir = tmp_path / "real-plugin"
        plugin_dir.mkdir()
        (plugin_dir / "main.js").write_bytes(LIVE_MAIN_JS.read_bytes())
        assert _digest(ocp.patch_bytes((plugin_dir / "main.js").read_bytes())) == ocp.PATCHED_SHA256
        assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
        assert ocp.main(["status", "--plugin-dir", str(plugin_dir)]) == 0
        assert _digest((plugin_dir / "main.js").read_bytes()) == ocp.PATCHED_SHA256
        assert ocp.main(["remove", "--plugin-dir", str(plugin_dir)]) == 0
        assert _digest((plugin_dir / "main.js").read_bytes()) == ocp.PRISTINE_SHA256


def test_patch_line_budget_under_60(tmp_path):
    """3.1 line-budget check: additions + deletions <= 60."""
    pristine = tmp_path / "pristine.js"
    patched = tmp_path / "patched.js"
    pristine.write_bytes(SYNTHETIC_PRISTINE)
    patched.write_bytes(_synthetic_patched())
    diff = subprocess.run(
        ["git", "diff", "--no-index", "--numstat", str(pristine), str(patched)],
        capture_output=True, text=True, check=False,
    )
    added, deleted, _ = diff.stdout.strip().split("\t", 2)
    assert int(added) + int(deleted) <= 60


def test_status_reports_three_states(plugin_fixture, capsys):
    """P-1: pristine, patched, and unknown states report exact status and exit code."""
    plugin_dir, pristine, pristine_sha, patched_sha = plugin_fixture
    assert ocp.main(["status", "--plugin-dir", str(plugin_dir)]) == 0
    assert capsys.readouterr().out.strip() == f"pristine {pristine_sha}"

    assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
    capsys.readouterr()
    assert ocp.main(["status", "--plugin-dir", str(plugin_dir)]) == 0
    assert capsys.readouterr().out.strip() == f"patched {patched_sha}"

    (plugin_dir / "main.js").write_bytes(pristine + b"\n")
    assert ocp.main(["status", "--plugin-dir", str(plugin_dir)]) == 3
    assert capsys.readouterr().out.strip().startswith("unknown ")


def test_install_twice_is_idempotent(plugin_fixture):
    """P-2: two installs yield PATCHED_SHA256 and preserve the verified pristine backup."""
    plugin_dir, pristine, pristine_sha, patched_sha = plugin_fixture
    assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
    first_bytes = (plugin_dir / "main.js").read_bytes()
    assert _digest(first_bytes) == patched_sha
    assert _digest((plugin_dir / "main.js.learningos-pristine").read_bytes()) == pristine_sha
    assert (plugin_dir / "main.js.learningos-pristine.sha256").read_text() == pristine_sha + "\n"

    assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
    assert (plugin_dir / "main.js").read_bytes() == first_bytes
    assert (plugin_dir / "main.js.learningos-pristine").read_bytes() == pristine


def test_install_refuses_unknown_digest(plugin_fixture):
    """P-3: install on unknown digest exits nonzero and touches nothing."""
    plugin_dir, pristine, _, _ = plugin_fixture
    unknown = pristine + b"!"
    (plugin_dir / "main.js").write_bytes(unknown)
    before = sorted(p.name for p in plugin_dir.iterdir())
    assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) != 0
    assert sorted(p.name for p in plugin_dir.iterdir()) == before
    assert (plugin_dir / "main.js").read_bytes() == unknown


def test_kill_between_temp_write_and_rename(plugin_fixture, monkeypatch):
    """P-4: SystemExit during atomic replace leaves pristine/patched intact and no leftover temps."""
    plugin_dir, _, pristine_sha, patched_sha = plugin_fixture
    import learning_os.store.transactions as transactions

    def crash(_src, _dst):
        raise SystemExit(99)

    real_replace = transactions.os.replace
    monkeypatch.setattr(transactions.os, "replace", crash)
    with pytest.raises(SystemExit):
        ocp.main(["install", "--plugin-dir", str(plugin_dir)])
    assert _digest((plugin_dir / "main.js").read_bytes()) in {pristine_sha, patched_sha}
    assert not list(plugin_dir.glob("*tmp*"))

    monkeypatch.setattr(transactions.os, "replace", real_replace)
    assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
    assert _digest((plugin_dir / "main.js").read_bytes()) == patched_sha
    assert not list(plugin_dir.glob("*tmp*"))


def test_remove_restores_and_refuses_unknown(plugin_fixture):
    """P-5: remove restores pristine bytes from patched, and refuses pristine or unknown."""
    plugin_dir, pristine, _, _ = plugin_fixture
    assert ocp.main(["remove", "--plugin-dir", str(plugin_dir)]) != 0

    assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
    assert ocp.main(["remove", "--plugin-dir", str(plugin_dir)]) == 0
    assert (plugin_dir / "main.js").read_bytes() == pristine
    assert (plugin_dir / "main.js.learningos-pristine").read_bytes() == pristine

    (plugin_dir / "main.js").write_bytes(pristine + b"?")
    assert ocp.main(["remove", "--plugin-dir", str(plugin_dir)]) != 0


def test_patched_adapter_emits_protocol(plugin_fixture):
    """P-6: patched GenericCliAdapter emits learningos-chat/1 on stdin for codex_obsidian.py only."""
    if shutil.which("node") is None:
        pytest.skip("node executable unavailable")
    plugin_dir, _, _, _ = plugin_fixture
    assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
    proc = subprocess.run(
        ["node", str(RUNNER), str(plugin_dir / "main.js"), "spawn"],
        env=os.environ | {"LEARNINGOS_TEST_BINARY": "/vault/tools/codex_obsidian.py"},
        capture_output=True, text=True, check=True, timeout=15,
    )
    spawned = json.loads(proc.stdout)
    assert spawned["args"] == ["--protocol", "learningos-chat/1"]
    assert all("hi" not in str(arg) for arg in spawned["args"])
    payload = json.loads(spawned["stdinData"])
    assert payload["protocol"] == "learningos-chat/1"
    assert payload["chat_id"] == "5f9f9572-864a-475c-ac32-3fc083ec4e7b"
    assert payload["resume"] is True
    assert payload["user_message"] == "hi"
    assert payload["context"]["active_file_text"] == "x"
    assert len(payload["nonce"]) == 43


def test_patched_adapter_prefers_repo_venv_python(plugin_fixture, tmp_path):
    """P-6/macOS: spawn <repo>/.venv/bin/python when present so Obsidian skips system Python."""
    if shutil.which("node") is None:
        pytest.skip("node executable unavailable")
    plugin_dir, _, _, _ = plugin_fixture
    assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
    repo_root = tmp_path / "vault"
    venv_py = repo_root / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    venv_py.chmod(0o755)
    binary = repo_root / "tools" / "codex_obsidian.py"
    proc = subprocess.run(
        ["node", str(RUNNER), str(plugin_dir / "main.js"), "spawn"],
        env=os.environ | {"LEARNINGOS_TEST_BINARY": str(binary)},
        capture_output=True, text=True, check=True, timeout=15,
    )
    spawned = json.loads(proc.stdout)
    assert spawned["command"] == str(venv_py)
    assert spawned["args"] == [str(binary), "--protocol", "learningos-chat/1"]
    payload = json.loads(spawned["stdinData"])
    assert payload["protocol"] == "learningos-chat/1"


@pytest.mark.parametrize("binary", [
    "/vault/tools/claude_obsidian.py",
    "/vault/tools/gemini_obsidian.py",
    "/vault/tools/learningos_chat.py",
])
def test_patched_adapter_leaves_unimplemented_binaries_generic(plugin_fixture, binary):
    """Q2 / §3.3: only codex_obsidian.py enters learningos-chat/1; other names stay generic."""
    if shutil.which("node") is None:
        pytest.skip("node executable unavailable")
    plugin_dir, _, _, _ = plugin_fixture
    assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
    proc = subprocess.run(
        ["node", str(RUNNER), str(plugin_dir / "main.js"), "spawn"],
        env=os.environ | {"LEARNINGOS_TEST_BINARY": binary},
        capture_output=True, text=True, check=True, timeout=15,
    )
    spawned = json.loads(proc.stdout)
    assert "--protocol" not in spawned["args"]
    assert "stdinData" not in spawned
