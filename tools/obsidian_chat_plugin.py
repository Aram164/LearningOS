#!/usr/bin/env python3
"""Verify or patch a disposable copy of Agentic Copilot."""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

from learning_os.store.contracts.write_scopes import guard_tool_output_path
from learning_os.store.fs import atomic_write_bytes_exclusive
from learning_os.store.transactions import atomic_write_bytes

PRISTINE_SHA256 = "76aeb229b1cf2551dcdeac517a383c380a25476c3e463b89dcf09cae871b0ee4"
PREVIOUS_SHA256 = "6333623945987d8540bd20d59a5ee1b2b7a62d987e31a041cad5b6d846843d4d"
PATCHED_SHA256 = "b2cbdab3568a236959cd959da516e4b9bd9ab1bc47bad8c48e115d7a8506f0b4"
ROOT = Path(__file__).resolve().parent.parent
_ADAPTER = b"var GenericCliAdapter = class {"
_SPAWN = b"\n  buildSpawnArgs(opts) {\n"
_STREAM = b"\n  async *parseOutputStream(stdout) {\n"
_BEFORE_SEND = b"    await this.killProcess(session);"
_LOOKUP = b"    const resolvedBinary = await whichBinary(spawnArgs.command) || spawnArgs.command;"
_STOP = b"  stopGeneration() {\n"
_INIT = b"      session.sessionInitialized = true;"
_FLUSH = b"        session.messageQueue.flush();"
_ERROR = b'          this.emit({\n            sessionId,\n            type: "error",\n            error: errMsg'
_COPY = b'    const cmd = `${session.adapter.binaryName} --resume ${session.cliSessionId}`;'
_NOTICE = b'"Resume command copied to clipboard"'
_LABEL = b'click to copy resume command`'
_CWD = b"    context.vaultPath = this.computeCwd();"
_IMAGES = b'    const imagePaths = this.pendingImages.map((img) => img.tempPath);'


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def patch_bytes(pristine: bytes) -> bytes:
    if digest(pristine) != PRISTINE_SHA256 or pristine.count(_ADAPTER) != 1:
        raise ValueError("the Agentic Copilot bundle does not match the pinned original")
    before, adapter = pristine.split(_ADAPTER)
    patch = Path(__file__).with_suffix(".patch.js").read_bytes()
    getter, patch = patch.split(b"// @spawn\n")
    spawn, patch = patch.split(b"// @stream\n")
    stream, images = patch.split(b"// @images\n")
    images, stop = images.split(b"// @stop\n")
    stop, view = stop.split(b"// @view\n")
    # Keep /status observational. The controller refuses an unknown chat on resume.
    # Capture the current turn before flush clears it. Suppress only the redundant
    # fallback notice, never a real stderr message or the failed session status.
    edits = (
        (_SPAWN, b"\n" + getter + _SPAWN.lstrip(b"\n") + spawn),
        (_STREAM, _STREAM + stream),
        # Stop must leave Send disabled until the old close callback has cleared
        # session.process. A stop during binary lookup instead completes here, before spawn.
        (_STOP, _STOP + stop),
        (_BEFORE_SEND, b"    if (session.adapter.learningOSChat) session.learningOSCancelled = false;\n" + _BEFORE_SEND),
        (_LOOKUP, _LOOKUP + b"\n    if (session.adapter.learningOSChat && "
         + b"(session.learningOSCancelled || !this.sessions.has(sessionId)))\n"
         + b'      return this.emit({ sessionId, type: "complete" });'),
        (_INIT, b"      if (!spawnArgs.learningOSStatusOnly) session.sessionInitialized = true;"),
        (_FLUSH, b"        const reported = spawnArgs.learningOSDiagnostic?.(session.messageQueue.currentBuffer);\n"
                 + _FLUSH),
        (_ERROR, b"          if (!reported || stderrBuffer.trim()) " + _ERROR.lstrip()),
        # The LearningOS resume field takes the chat ID. Only native CLIs accept --resume.
        (_COPY, _COPY.replace(b" = ", b" = session.adapter.learningOSChat ? session.cliSessionId : ")),
        (_NOTICE, b'this.adapter.learningOSChat ? "Chat ID copied to clipboard" : ' + _NOTICE),
        (_LABEL, b'click to copy ${this.adapter.learningOSChat ? "chat ID" : "resume command"}`'),
        (_IMAGES, images + _IMAGES),
        (_CWD, _CWD + b"\n" + view.rstrip(b"\n")),
    )
    for anchor, replacement in edits:
        if anchor not in adapter:
            raise ValueError("the pinned Agentic Copilot adapter is incomplete")
        adapter = adapter.replace(anchor, replacement, 1)
    return before + _ADAPTER + adapter


def _read(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected regular plugin file: {path.name}")
    return path.read_bytes()


def _backup(target: Path, data: bytes) -> None:
    try:
        atomic_write_bytes_exclusive(target, data, error_factory=FileExistsError)
    except FileExistsError:
        if _read(target) != data:
            raise ValueError(f"the existing backup does not match: {target.name}") from None


def change_plugin(action: str, directory: Path) -> int:
    path = directory / "main.js"
    original = _read(path)
    current = digest(original)
    state = {
        PRISTINE_SHA256: "pristine", PREVIOUS_SHA256: "previous", PATCHED_SHA256: "patched",
    }.get(current, "unknown")
    if action == "status":
        print(f"{state} {current}")
        return 3 if state == "unknown" else 0
    if state == "unknown":
        raise ValueError("refusing an unknown Agentic Copilot digest")
    target = guard_tool_output_path(path)
    backup = guard_tool_output_path(directory / "main.js.learningos-pristine")
    proof = guard_tool_output_path(directory / "main.js.learningos-pristine.sha256")
    expected = (PRISTINE_SHA256 + "\n").encode()
    if action == "install" and state == "patched":
        return 0
    pristine = original
    if state != "pristine":
        pristine = _read(backup)
        if _read(proof) != expected or digest(pristine) != PRISTINE_SHA256:
            raise ValueError("the pristine backup could not be verified")
    if action == "install":
        replacement = patch_bytes(pristine)
        if digest(replacement) != PATCHED_SHA256:
            raise ValueError("the patch does not produce the pinned replacement")
        _backup(backup, pristine)
        _backup(proof, expected)
    else:
        if state == "pristine":
            raise ValueError("the plugin does not contain the LearningOS patch")
        replacement = pristine
    if _read(target) != original:
        raise ValueError("the plugin changed during verification")
    atomic_write_bytes(target, replacement)
    if _read(target) != replacement:
        raise ValueError("the installed bytes did not match the verified replacement")
    print(f"{'patched' if action == 'install' else 'pristine'} {digest(replacement)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """The tool's CLI surface (SPEC §7.4, PLAN D11)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "install", "remove"))
    parser.add_argument("--plugin-dir", type=Path,
                        default=ROOT / ".obsidian/plugins/agentic-copilot")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return change_plugin(args.action, args.plugin_dir)
    except (OSError, ValueError) as exc:
        print(f"LearningOS: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
