#!/usr/bin/env python3
"""Read-only Codex entry point for Agentic Copilot."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from learning_os.adapters.obsidian_chat import (  # noqa: E402
    PROTOCOL,
    ChatRequestError,
    model_prompt,
    read_request,
)
from learning_os.store.fingerprint import DATA_ROOTS  # noqa: E402
from learning_os.store.receipt_chain import last_writes, load_receipts, sha256_file  # noqa: E402


def codex_binary() -> str | None:
    configured = os.environ.get("LEARNINGOS_CODEX_BIN")
    candidates = [
        configured,
        shutil.which("codex"),
        "/Applications/ChatGPT.app/Contents/Resources/codex",
        "/Applications/Codex.app/Contents/Resources/codex",
    ]
    return next((candidate for candidate in candidates
                 if candidate and Path(candidate).is_file()), None)


class GitStatusError(Exception):
    """Repository status could not be established.

    Every caller must treat this as a safety failure, not as "nothing is
    dirty" — unknown is never clean.
    """


def dirty_paths() -> set[str]:
    """Every path git considers dirty, including a rename's source and destination.

    ``-z`` is not a formatting nicety here: the quoted line form the wrapper
    used to parse renders a rename as ``R  old -> new`` and gives no
    unambiguous way to split "old" from "new" when either name contains
    literal " -> " or embedded quoting, and it discarded "old" outright. NUL
    output instead gives one unquoted path per record, with rename and copy
    records carrying the source as a *second* NUL-terminated field
    immediately after the destination — both are folded into the returned
    set, so an out-of-scope source can never hide behind an in-scope
    destination.
    """
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "."],
            cwd=ROOT, capture_output=True, timeout=30,
            env={
                k: v for k, v in os.environ.items()
                if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
            } | {"GIT_OPTIONAL_LOCKS": "0"})
    except subprocess.TimeoutExpired as exc:
        raise GitStatusError(f"git status timed out: {exc}") from exc
    except OSError as exc:
        raise GitStatusError(f"git status could not be run: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip() or "no output"
        raise GitStatusError(f"git status exited {proc.returncode}: {detail}")

    raw = proc.stdout
    if raw.endswith(b"\0"):
        raw = raw[:-1]
    records = raw.split(b"\0") if raw else []

    def decoded(token: bytes) -> str:
        try:
            return token.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GitStatusError(
                f"git status produced an undecodable record: {token!r}"
            ) from exc

    paths: set[str] = set()
    index = 0
    while index < len(records):
        record = decoded(records[index])
        index += 1
        # Porcelain: two status characters, one space, then the path. Anything
        # shorter or missing that separator is not a record this wrapper
        # understands.
        if len(record) < 4 or record[2] != " ":
            raise GitStatusError(f"git status produced a record this wrapper cannot parse: {record!r}")
        status, path = record[:2], record[3:]
        if not path:
            raise GitStatusError(f"git status produced a record this wrapper cannot parse: {record!r}")
        paths.add(path)
        if "R" in status or "C" in status:
            # Rename/copy records carry their source as the next NUL-terminated
            # field. A record ending the stream with no source field left is a
            # truncated record, not an ordinary one, and must not be silently
            # treated as if it named no source at all.
            if index >= len(records):
                raise GitStatusError(
                    f"git status truncated the rename/copy source for: {record!r}"
                )
            source = decoded(records[index])
            index += 1
            if not source:
                raise GitStatusError(
                    f"git status produced an empty rename/copy source for: {record!r}"
                )
            paths.add(source)
    return paths


def file_digest(relative: str) -> str | None:
    """sha256 of a checkout file, ``None`` when absent, a marker for a symlink."""
    path = ROOT / relative
    if path.is_symlink():
        return "symlink"
    return sha256_file(path) if path.is_file() else None


def receipt_index() -> tuple[set[str], dict[str, tuple[str | None, str]]]:
    """Ids of every receipt, and each path's last committed write."""
    receipts, _malformed = load_receipts(ROOT)
    last, _skipped = last_writes(receipts)
    return {str(receipt.get("id", "")) for receipt in receipts}, last


def unreceipted_changes(changed: set[str], receipts_before: set[str]) -> set[str]:
    """Changed canonical paths no receipt committed during the run accounts for."""
    _ids, last = receipt_index()
    missing: set[str] = set()
    for relative in changed:
        if relative.split("/", 1)[0] not in DATA_ROOTS:
            continue
        entry = last.get(relative)
        if entry is None or entry[1] in receipts_before or entry[0] != file_digest(relative):
            missing.add(relative)
    return missing


def build_parser() -> argparse.ArgumentParser:
    """The tool's CLI surface (SPEC §7.4, PLAN D11)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "prompt", nargs="?",
        help="the prompt to send to the Codex CLI "
             "(pass after -- when it starts with a dash)")
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    protocol_mode = argv == ["--protocol", PROTOCOL]
    if protocol_mode:
        try:
            request = read_request(sys.stdin.buffer, root=ROOT)
        except ChatRequestError as exc:
            print(f"LearningOS: {exc}")
            return 2
        prompt = model_prompt(request)
    else:
        args = build_parser().parse_args(argv)
        if args.prompt is None or not args.prompt.strip():
            print("learningos-codex: expected one prompt argument", file=sys.stderr)
            return 2
        prompt = args.prompt
    binary = codex_binary()
    if binary is None:
        print("learningos-codex: Codex CLI not found", file=sys.stderr)
        return 2

    cmd = [binary, "exec", "--ephemeral", "--color", "never",
           "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"',
           "-C", str(ROOT), "-"]
    try:
        return subprocess.run(cmd, cwd=ROOT, timeout=600, input=prompt,
                              encoding="utf-8", errors="replace").returncode
    except subprocess.TimeoutExpired as exc:
        print(f"learningos-codex: Codex timed out after {exc.timeout}s", file=sys.stderr)
        return 124


if __name__ == "__main__":
    raise SystemExit(main())
