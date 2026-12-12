#!/usr/bin/env python3
"""Scoped safety wrapper for Agentic Copilot's generic CLI adapter.

General conversation is read-only. A write sandbox is available only to a
named LearningOS gateway capability carrying explicit module/unit context.
Before and after the action the wrapper verifies that no unrelated authored
path is dirty; shelving additionally permits the two approval-gated knowledge
destinations. The old broad markers remain exported but fail closed.

The workspace-write sandbox cannot stop Codex from editing canonical files
directly, so after the run every changed canonical path must be covered by a
transaction receipt committed during the run, with matching bytes; otherwise
the wrapper refuses to validate or publish. This detects an unmediated edit;
confining the sandbox so it cannot happen is Package 2B's (Seatbelt/broker).
"""

from __future__ import annotations

import argparse
import os
import re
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

# v1 compatibility constants: these strings no longer grant write access.
OPERATIONAL = "[LearningOS approved operational write]"
SHELVING = "[LearningOS approved shelving apply]"

CAPABILITY_RE = re.compile(
    r"\[LearningOS capability:(?P<action>[a-z-]+)\s+"
    r"module=(?P<module>module-[a-z0-9-]+)\s+"
    r"unit=(?P<unit>unit-[a-z0-9-]+)"
    r"(?:\s+stage=(?P<stage>stage-[a-z0-9-]+))?\]"
)
WRITE_CAPABILITIES = {
    "unit-map-import", "unit-source-selection", "stage-note", "stage-progress", "stage-attach",
    "source-feedback", "detour-create", "detour-resolve",
    "shelving-prepare", "shelving-apply",
}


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


def python_binary() -> str:
    venv = ROOT / ".venv" / "bin" / "python"
    return str(venv) if venv.is_file() else sys.executable


def parse_capability(prompt: str) -> dict | None:
    match = CAPABILITY_RE.search(prompt)
    if not match or match.group("action") not in WRITE_CAPABILITIES:
        return None
    data = match.groupdict()
    if data["action"].startswith("stage-") and not data.get("stage"):
        return None
    return data


def allowed_prefixes(capability: dict) -> tuple[str, ...]:
    unit_prefix = (f"curriculum/modules/{capability['module']}/units/"
                   f"{capability['unit']}/")
    if capability["action"] == "shelving-apply":
        return unit_prefix, "knowledge/notes/", "knowledge/garden/"
    return (unit_prefix,)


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


def outside_scope(paths: set[str], prefixes: tuple[str, ...]) -> set[str]:
    return {path for path in paths
            if Path(path).suffix.lower() != ".canvas"
            and not any(path.startswith(prefix) for prefix in prefixes)}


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
        capability = None
    else:
        args = build_parser().parse_args(argv)
        if args.prompt is None or not args.prompt.strip():
            print("learningos-codex: expected one prompt argument", file=sys.stderr)
            return 2
        prompt = args.prompt
        capability = parse_capability(prompt)
    binary = codex_binary()
    if binary is None:
        print("learningos-codex: Codex CLI not found", file=sys.stderr)
        return 2

    approved_write = capability is not None
    prefixes = allowed_prefixes(capability) if capability else ()
    if capability:
        try:
            before = dirty_paths()
        except GitStatusError as exc:
            print(f"learningos-codex: cannot establish repository status before "
                  f"launching Codex ({exc}); refusing to start — review the working "
                  "tree manually", file=sys.stderr)
            return 2
        unrelated = outside_scope(before, prefixes)
        if unrelated:
            print("learningos-codex: refusing scoped write while unrelated changes exist: "
                  + ", ".join(sorted(unrelated)), file=sys.stderr)
            return 2
        before_digests = {path: file_digest(path) for path in before}
        receipts_before, _last = receipt_index()

    cmd = [binary, "exec", "--ephemeral", "--color", "never",
           "--sandbox", "workspace-write" if approved_write else "read-only",
           "-C", str(ROOT)]
    guarded_prompt = prompt
    if capability:
        guarded_prompt += ("\n\nUse only tools/los.py capability '" + capability["action"]
                           + "' for module " + capability["module"]
                           + ", unit " + capability["unit"]
                           + (", stage " + capability["stage"] if capability.get("stage") else "")
                           + ". Do not write any other path.")
    cmd.append("-" if protocol_mode else guarded_prompt)

    try:
        result = subprocess.run(cmd, cwd=ROOT, timeout=600,
                                input=guarded_prompt if protocol_mode else None,
                                encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        print(f"learningos-codex: Codex timed out after {exc.timeout}s", file=sys.stderr)
        return 124
    if result.returncode != 0 or not approved_write:
        return result.returncode

    try:
        after = dirty_paths()
    except GitStatusError as exc:
        print(f"learningos-codex: cannot establish repository status after Codex ran "
              f"({exc}); refusing to validate or publish — the diff cannot be proven "
              "bounded, review the working tree manually", file=sys.stderr)
        return 2

    escaped = outside_scope(after, prefixes)
    if escaped:
        print("learningos-codex: scoped action changed files outside its capability: "
              + ", ".join(sorted(escaped)), file=sys.stderr)
        return 1

    changed = {path for path in after
               if path not in before_digests or before_digests[path] != file_digest(path)}
    direct = unreceipted_changes(changed, receipts_before)
    if direct:
        print("learningos-codex: Codex changed canonical files without a transaction "
              "receipt (direct edits bypass the gateway); refusing to validate or "
              "publish — review or revert: " + ", ".join(sorted(direct)), file=sys.stderr)
        return 1

    try:
        validate = subprocess.run(
            [python_binary(), str(ROOT / "tools" / "los.py"), "validate"],
            cwd=ROOT, timeout=300)
    except subprocess.TimeoutExpired as exc:
        print(f"learningos-codex: validation timed out after {exc.timeout}s", file=sys.stderr)
        return 124
    if validate.returncode != 0:
        print("learningos-codex: authored changes remain for review; validation failed",
              file=sys.stderr)
        return validate.returncode
    try:
        return subprocess.run(
            [python_binary(), str(ROOT / "tools" / "los.py"), "generate"],
            cwd=ROOT, timeout=300).returncode
    except subprocess.TimeoutExpired as exc:
        print(f"learningos-codex: generation timed out after {exc.timeout}s", file=sys.stderr)
        return 124


if __name__ == "__main__":
    raise SystemExit(main())
