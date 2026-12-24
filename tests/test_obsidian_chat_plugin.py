"""Tests for the digest-pinned Agentic Copilot plugin patch and installer (P-1..P-6)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import obsidian_chat_plugin as ocp
import pytest

ROOT = Path(__file__).resolve().parents[1]
LIVE_MAIN_JS = ROOT / ".obsidian/plugins/agentic-copilot/main.js"
RUNNER = ROOT / "tests/fixtures/run_patched_adapter.mjs"
SYNTHETIC_PRISTINE = (
    b"var GenericCliAdapter = class {\n"
    b"  constructor(binaryName) {\n"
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
    b'var SessionManager = class {\n'
    b'  async sendPrompt(sessionId) {\n'
    b'    const session = this.sessions.get(sessionId);\n'
    b'    await this.killProcess(session);\n'
    b'    const resolvedBinary = await whichBinary(spawnArgs.command) || spawnArgs.command;\n'
    b'  }\n'
    b'  probe(session, spawnArgs, stderrBuffer) {\n'
    b'    const sessionId = "fixture", errMsg = stderrBuffer.trim() || "fallback";\n'
    b'      session.sessionInitialized = true;\n'
    b'        session.messageQueue.flush();\n'
    b'          this.emit({\n'
    b'            sessionId,\n'
    b'            type: "error",\n'
    b'            error: errMsg\n'
    b'          });\n'
    b'  }\n'
    b'};\n'
    b'var ChatView = class {\n'
    b'  stopGeneration() {\n'
    b'    this.sessionManager.stopSession(this.sessionId);\n'
    b'    this.onGenerationComplete();\n'
    b'  }\n'
    b'  copySessionId() {\n'
    b'    const session = this.sessionManager.getSession(this.sessionId);\n'
    b'    const cmd = `${session.adapter.binaryName} --resume ${session.cliSessionId}`;\n'
    b'    void navigator.clipboard.writeText(cmd);\n'
    b'    this.notice = "Resume command copied to clipboard";\n'
    b'    this.label = `click to copy resume command`;\n'
    b'  }\n'
    b'  async sendMessage() {\n'
    b'    const imagePaths = this.pendingImages.map((img) => img.tempPath);\n'
    b'    this.inputEl.value = "";\n'
    b'    const context = {};\n'
    b'    context.vaultPath = this.computeCwd();\n'
    b'  }\n'
    b'};\n'
)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _real_pristine() -> bytes | None:
    for path in (LIVE_MAIN_JS, LIVE_MAIN_JS.with_name("main.js.learningos-pristine")):
        if path.is_file() and not path.is_symlink():
            data = path.read_bytes()
            if _digest(data) == ocp.PRISTINE_SHA256:
                return data
    return None


@pytest.fixture
def plugin_fixture(tmp_path, monkeypatch):
    """Use the verified real bundle when available, otherwise a minimal host."""
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    pristine = _real_pristine()
    if pristine is None:
        pristine = SYNTHETIC_PRISTINE
        monkeypatch.setattr(ocp, "PRISTINE_SHA256", _digest(pristine))
        monkeypatch.setattr(ocp, "PATCHED_SHA256", _digest(ocp.patch_bytes(pristine)))
    pristine_sha, patched_sha = ocp.PRISTINE_SHA256, ocp.PATCHED_SHA256
    (plugin_dir / "main.js").write_bytes(pristine)
    return plugin_dir, pristine, pristine_sha, patched_sha


def test_pinned_digests_are_valid_sha256_and_match_real_bundle(tmp_path):
    """B1: pinned digests are 64 lowercase hex chars and match real 1.5.3 bytes when present."""
    assert re.fullmatch(r"[0-9a-f]{64}", ocp.PRISTINE_SHA256)
    assert re.fullmatch(r"[0-9a-f]{64}", ocp.PATCHED_SHA256)
    assert ocp.PRISTINE_SHA256 != ocp.PATCHED_SHA256
    assert re.fullmatch(r"[0-9a-f]{64}", ocp.PREVIOUS_SHA256)
    pristine = _real_pristine()
    if pristine is not None:
        plugin_dir = tmp_path / "real-plugin"
        plugin_dir.mkdir()
        (plugin_dir / "main.js").write_bytes(pristine)
        assert _digest(ocp.patch_bytes((plugin_dir / "main.js").read_bytes())) == ocp.PATCHED_SHA256
        assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
        assert ocp.main(["status", "--plugin-dir", str(plugin_dir)]) == 0
        assert _digest((plugin_dir / "main.js").read_bytes()) == ocp.PATCHED_SHA256
        assert ocp.main(["remove", "--plugin-dir", str(plugin_dir)]) == 0
        assert _digest((plugin_dir / "main.js").read_bytes()) == ocp.PRISTINE_SHA256


def test_patch_line_budget_under_60(tmp_path, plugin_fixture):
    """3.1 line-budget check: additions + deletions <= 60."""
    pristine = tmp_path / "pristine.js"
    patched = tmp_path / "patched.js"
    pristine.write_bytes(plugin_fixture[1])
    patched.write_bytes(ocp.patch_bytes(plugin_fixture[1]))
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


def test_upgrade_requires_verified_original_and_preserves_rollback(plugin_fixture, monkeypatch, capsys):
    plugin_dir, pristine, _, patched_sha = plugin_fixture
    path = plugin_dir / "main.js"
    args = ["--plugin-dir", str(plugin_dir)]
    previous = pristine + b"// previous"
    monkeypatch.setattr(ocp, "PREVIOUS_SHA256", _digest(previous))
    assert ocp.main(["install", *args]) == 0
    path.write_bytes(previous)
    capsys.readouterr()
    assert ocp.main(["status", *args]) == 0
    assert capsys.readouterr().out.startswith("previous ")
    backup = plugin_dir / "main.js.learningos-pristine"
    backup.write_bytes(b"corrupt")
    assert ocp.main(["install", *args]) != 0
    assert path.read_bytes() == previous
    backup.write_bytes(pristine)
    assert ocp.main(["install", *args]) == 0
    assert _digest(path.read_bytes()) == patched_sha
    assert backup.read_bytes() == pristine
    assert ocp.main(["remove", *args]) == 0
    assert path.read_bytes() == pristine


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
    assert "open_view" in payload["context"]
    assert len(payload["nonce"]) == 43


def test_patched_adapter_leaves_python_selection_to_launcher(plugin_fixture, tmp_path):
    """P-6: the plugin invokes the launcher directly even when a venv exists."""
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
    assert spawned["command"] == str(binary)
    assert spawned["args"] == ["--protocol", "learningos-chat/1"]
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


def _run_adapter(plugin_dir: Path, mode: str, payload: object) -> list:
    if shutil.which("node") is None:
        pytest.skip("node executable unavailable")
    assert ocp.main(["install", "--plugin-dir", str(plugin_dir)]) == 0
    proc = subprocess.run(
        ["node", str(RUNNER), str(plugin_dir / "main.js"), mode],
        input=json.dumps(payload), capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(proc.stdout)


def test_stream_preserves_split_multibyte_text_and_blank_lines(plugin_fixture):
    expected = "∑ Über\n\nشرح 🧠"
    chunks = [[byte] for byte in expected.encode()]
    messages = _run_adapter(plugin_fixture[0], "stream", chunks)
    assert all(m["role"] == "assistant" and m["content"] for m in messages)
    assert "".join(m["content"] for m in messages) == expected


def test_status_preserves_resume_and_only_duplicate_exit_notices_are_hidden(tmp_path, monkeypatch):
    # The probe exercises the patched lifecycle lines without starting a subprocess in Obsidian.
    monkeypatch.setattr(ocp, "PRISTINE_SHA256", _digest(SYNTHETIC_PRISTINE))
    monkeypatch.setattr(ocp, "PATCHED_SHA256", _digest(ocp.patch_bytes(SYNTHETIC_PRISTINE)))
    (tmp_path / "main.js").write_bytes(SYNTHETIC_PRISTINE)
    diagnostic = "*· working*\n\nLearningOS: Claude declined this request.\n"
    rows = _run_adapter(tmp_path, "host", [
        ["/status", False, diagnostic, ""],
        [" /STATUS! ", True, diagnostic, ""],
        ["/use claude", False, diagnostic, "real failure"],
        ["question", False, "*· working*\n\n", ""],
        ["question", True, "", ""],
        ["/status", False, diagnostic, "", "other-cli"],
    ])
    assert rows == [
        [False, []], [True, []], [True, ["real failure"]],
        [True, ["fallback"]], [True, ["fallback"]], [True, ["fallback"]],
    ]

def test_stop_waits_for_close_and_cancels_pending_lookup(plugin_fixture):
    # The old process's close callback clears the active process. Keep Send
    # disabled until that callback runs, even on a second click on Stop.
    assert _run_adapter(plugin_fixture[0], "stop", None) == [1, 0, True, True]


def test_resume_copies_chat_id_and_images_are_refused_before_clearing_draft(plugin_fixture):
    copied, draft, error = _run_adapter(plugin_fixture[0], "view", None)
    assert copied == "5f9f9572-864a-475c-ac32-3fc083ec4e7b"
    assert draft == "Explain this"
    assert "Remove the image" in error


_STUB_CONTROLLER = """
import json, os, sys, time
request = json.loads(sys.stdin.readline())
with open(os.environ["LEARNINGOS_TEST_LOG"], "a") as log:
    log.write(json.dumps(request["resume"]) + "\\n")
message, out = request["user_message"], sys.stdout.buffer
def write(data, pause=0.03):
    out.write(data); out.flush(); time.sleep(pause)
if message == "declined":
    write("*\\u00b7 working*\\n\\nLearningOS: Claude declined this request.\\n".encode()); sys.exit(2)
if message == "stderr failure":
    sys.stderr.write("real detail\\n"); sys.exit(1)
if message == "silent failure":
    sys.exit(3)
if message == "split text":
    for byte in "\\u00dcber \\u2211 \\U0001f9e0".encode():
        write(bytes([byte]), 0.004)
    sys.exit(0)
if message == "paragraphs":
    for part in (b"First.", b"\\n\\n", b"Second."):
        write(part, 0.08)
    sys.exit(0)
write(b"ok\\n")
"""


def test_real_host_lifecycle_against_a_stub_controller(tmp_path, monkeypatch):
    """Drive the verified 1.5.3 SessionManager itself; CI lacks the third-party bundle and skips."""
    pristine = _real_pristine()
    if pristine is None:
        pytest.skip("the real Agentic Copilot 1.5.3 bundle is not installed here")
    plugin_dir, vault = tmp_path / "plugin", tmp_path / "vault"
    plugin_dir.mkdir()
    vault.mkdir()
    (plugin_dir / "main.js").write_bytes(pristine)
    controller = vault / "codex_obsidian.py"
    controller.write_text(f"#!{sys.executable}\n{_STUB_CONTROLLER}")
    controller.chmod(0o700)
    log = tmp_path / "resume.log"
    monkeypatch.setenv("LEARNINGOS_TEST_LOG", str(log))
    prompts = ["/status", "question", "declined", "stderr failure", "silent failure", "split text", "paragraphs"]
    rows = _run_adapter(plugin_dir, "session", [str(controller), str(vault), prompts])
    # The first real question after /status still starts the chat.
    assert [json.loads(line) for line in log.read_text().splitlines()] == [False, False, True, True, True, True, True]
    declined, stderr_failure, silent_failure, split_text, paragraphs = rows[2:]
    assert declined == ["error", "*\u00b7 working*\n\nLearningOS: Claude declined this request.\n", []]
    assert stderr_failure == ["error", "", ["real detail"]]
    assert silent_failure == ["error", "", ["Process exited with code 3"]]
    assert split_text == ["idle", "\u00dcber \u2211 \U0001f9e0", []]
    assert paragraphs == ["idle", "First.\n\nSecond.", []]


def test_put_back_restores_after_obsidian_update_from_checked_copy(plugin_fixture):
    """1.11: install --put-back rewrites the adjusted add-on after Obsidian replaced it."""
    plugin_dir, pristine, _pristine_sha, patched_sha = plugin_fixture
    args = ["--plugin-dir", str(plugin_dir)]
    assert ocp.main(["install", *args]) == 0
    updated = pristine + b"\n// obsidian update\n"
    (plugin_dir / "main.js").write_bytes(updated)
    assert ocp.main(["status", *args]) == 3
    assert ocp.main(["install", "--put-back", *args]) == 0
    assert _digest((plugin_dir / "main.js").read_bytes()) == patched_sha

    # The checked copy is enough even without its sidecar proof file.
    (plugin_dir / "main.js").write_bytes(updated)
    (plugin_dir / "main.js.learningos-pristine.sha256").unlink()
    assert ocp.main(["install", "--put-back", *args]) == 0
    assert _digest((plugin_dir / "main.js").read_bytes()) == patched_sha

    # Without the checked copy it refuses and leaves the updated file untouched.
    (plugin_dir / "main.js").write_bytes(updated)
    (plugin_dir / "main.js.learningos-pristine").unlink()
    before = (plugin_dir / "main.js").read_bytes()
    assert ocp.main(["install", "--put-back", *args]) != 0
    assert (plugin_dir / "main.js").read_bytes() == before


def test_plugin_tool_writes_exact_files_inside_core_shaped_folder(tmp_path, monkeypatch):
    """1.11: a Core-shaped folder (.obsidian/plugins/agentic-copilot inside a repo) is writable
    only for main.js and its two pristine backup files."""
    from learning_os.store.contracts.write_scopes import WriteScopeError

    pristine = SYNTHETIC_PRISTINE
    monkeypatch.setattr(ocp, "PRISTINE_SHA256", _digest(pristine))
    monkeypatch.setattr(ocp, "PATCHED_SHA256", _digest(ocp.patch_bytes(pristine)))
    core = tmp_path / "Core"
    (core / "system/contracts").mkdir(parents=True)
    (core / "system/contracts/capabilities.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    plugin_dir = core / ".obsidian/plugins/agentic-copilot"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "main.js").write_bytes(pristine)
    args = ["--plugin-dir", str(plugin_dir)]

    assert ocp.main(["install", *args]) == 0
    assert _digest((plugin_dir / "main.js").read_bytes()) == ocp.PATCHED_SHA256
    assert (plugin_dir / "main.js.learningos-pristine").read_bytes() == pristine
    assert (plugin_dir / "main.js.learningos-pristine.sha256").is_file()

    (plugin_dir / "main.js").write_bytes(pristine + b"\n// updated\n")
    assert ocp.main(["install", "--put-back", *args]) == 0
    assert _digest((plugin_dir / "main.js").read_bytes()) == ocp.PATCHED_SHA256

    with pytest.raises(WriteScopeError):
        ocp._guard_plugin_file(plugin_dir / "other.js", plugin_dir)
    with pytest.raises(WriteScopeError):
        other_dir = core / "notes"
        other_dir.mkdir()
        ocp._guard_plugin_file(other_dir / "main.js", other_dir)
