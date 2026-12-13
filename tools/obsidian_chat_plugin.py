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
PATCHED_SHA256 = "3273ee37cdbf5fe73e570bd63b29c6060a07f8bd35475299e56ccee8aacaddb5"
ROOT = Path(__file__).resolve().parent.parent
_ADAPTER = b"var GenericCliAdapter = class {"
_SPAWN = b"\n  buildSpawnArgs(opts) {\n"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def patch_bytes(pristine: bytes) -> bytes:
    if digest(pristine) != PRISTINE_SHA256 or pristine.count(_ADAPTER) != 1:
        raise ValueError("the Agentic Copilot bundle does not match the pinned original")
    start = pristine.index(_SPAWN, pristine.index(_ADAPTER)) + len(_SPAWN)
    insertion = Path(__file__).with_suffix(".patch.js").read_bytes()
    return pristine[:start] + insertion + pristine[start:]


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
    state = {PRISTINE_SHA256: "pristine", PATCHED_SHA256: "patched"}.get(current, "unknown")
    if action == "status":
        print(f"{state} {current}")
        return 3 if state == "unknown" else 0
    if state == "unknown":
        raise ValueError("refusing an unknown Agentic Copilot digest")
    target = guard_tool_output_path(path)
    backup = guard_tool_output_path(directory / "main.js.learningos-pristine")
    proof = guard_tool_output_path(directory / "main.js.learningos-pristine.sha256")
    expected = (PRISTINE_SHA256 + "\n").encode()
    if action == "install":
        if state == "patched":
            return 0
        replacement = patch_bytes(original)
        if digest(replacement) != PATCHED_SHA256:
            raise ValueError("the patch does not produce the pinned replacement")
        _backup(backup, original)
        _backup(proof, expected)
    else:
        if state != "patched":
            raise ValueError("the plugin does not contain the LearningOS patch")
        replacement = _read(backup)
        if _read(proof) != expected or digest(replacement) != PRISTINE_SHA256:
            raise ValueError("the pristine backup could not be verified")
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
