"""Small shared helpers: headers, slugs, git state, generation timestamps."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from learning_os import __version__
from learning_os.domain.failures import TransactionFailure
from learning_os.store.fingerprint import CANONICAL_ROOTS
from learning_os.store.fs import iter_non_symlink_files
from learning_os.store.session.githistory import GitHistoryError, last_commit_date, read_history
from learning_os.store.session.githistory import lookup as _lookup

LECTURE_KEY_RE = re.compile(r"^(?:VL\s*)?L?\d{1,2}\b")


SELECTOR_ROLES = ("first-learning", "review", "implementation")


def mermaid_node_ids(ids) -> dict[str, str]:
    """Map concept IDs to unique, Mermaid-safe node identifiers.

    Sanitizing an ID to Mermaid's allowed character set can map distinct IDs to
    the same token (e.g. 'concept-a-b' and 'concept-a.b' both collapse to
    'concept_a_b'). Emitting two nodes with an identical identifier silently
    merges them in the rendered graph. Assigning a disambiguating suffix on
    collision guarantees every input ID gets its own node. Deterministic:
    inputs are processed in sorted order.
    """
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for cid in sorted(ids):
        base = re.sub(r"[^0-9A-Za-z_]", "_", cid)
        if not base or not (base[0].isalpha() or base[0] == "_"):
            base = "n_" + base
        name = base
        i = 2
        while name in used:
            name = f"{base}__{i}"
            i += 1
        used.add(name)
        mapping[cid] = name
    return mapping


def md_header(title: str, generated_at: str) -> list[str]:
    return [
        f"# {title}",
        "",
        "> ⚠️ GENERATED file — a disposable VIEW over the canonical records, not "
        "part of the canonical architecture. Never edit; edit canonical inputs "
        f"instead. Rebuilt by `python tools/generate.py` (learning_os v{__version__}) "
        "from: knowledge/, sources/, curriculum/, records/, work/.",
        f"> Generated: {generated_at}",
        "",
    ]


#: For a page that once showed him: generated pages are the plan alone (ADR-038).
NOT_ABOUT_HIM = ("> The plan alone. Exam attempts, grades, terms, next steps and results are private: "
                 "`los status`, `los resume` or the app.")


def json_header(generated_at: str) -> dict:
    return {
        "warning": "GENERATED file - do not edit; rebuilt by python tools/generate.py",
        "generator": f"learning_os v{__version__}",
        "generated_at": generated_at,
    }


def slug(heading: str) -> str:
    """GitHub-style anchor for a Markdown heading."""
    s = heading.lower()
    s = "".join(ch for ch in s if ch.isalnum() or ch in " -")
    return s.replace(" ", "-")


def letter_toc(entries: list[tuple[str, str]]) -> list[str]:
    """Compact letter-grouped table of contents.

    entries: (display text, heading text used for the anchor), pre-sorted.
    Returns one line per starting letter: 'A: [x](#x) · [y](#y)'.
    """
    lines: list[str] = []
    by_letter: dict[str, list[str]] = {}
    for display, heading in entries:
        letter = display[:1].upper() if display else "#"
        if not letter.isalpha():
            letter = "#"
        by_letter.setdefault(letter, []).append(f"[{display}](#{slug(heading)})")
    for letter in sorted(by_letter):
        lines.append(f"**{letter}:** " + " · ".join(by_letter[letter]))
        lines.append("")
    return lines


def git_last_commit(
    root: Path, rel: str, git_table: dict[str, str] | None = None
) -> str:
    """Last-commit date for one path, from an attempt table or the live cache.

    A snapshot transaction passes its attempt table (G1a) so every builder
    observes the same history the input digests pinned; ``None`` keeps the
    legacy cached read for one-shot callers. Same lookup either way, so an
    injected table matching the live history yields byte-identical values.
    """
    if git_table is not None:
        return _lookup(git_table, rel) or ""
    try:
        return last_commit_date(root, rel)
    except GitHistoryError as exc:
        raise TransactionFailure(f"failed to read git history: {exc}") from exc


def stable_generated_at(root: Path) -> str:
    """Reproducible generation timestamp: the repository's last-commit time.

    Regenerating without new commits yields byte-for-byte identical output
    (improvement: no wall-clock noise in generated files). Falls back to a
    fixed marker for a tree without history (e.g. synthetic test repos).

    A tree with uncommitted canonical changes stamps
    "(last commit, uncommitted changes)" instead of the bare commit time,
    so the README's human-fallback freshness check can see what the
    validator's hygiene warning already reports. The marker is a pure
    function of tree state — identical trees still rebuild
    byte-identically — and clean trees stamp exactly as before.

    A UTC commit time is always spelled ``+00:00``. Git's ``%cI`` spelling
    of UTC differs by version (observed: 2.42 prints ``+00:00``; 2.54 and
    2.55 print ``Z``), so without this one normalisation the same history
    stamps different view bytes on different machines.
    """
    try:
        ts = read_history(root, "-1", "--format=%cI").strip()
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        if ts:
            _, dirty = git_state(root)
            if dirty:
                return f"{ts} (last commit, uncommitted changes)"
            return f"{ts} (last commit)"
    except GitHistoryError as exc:
        raise TransactionFailure(f"failed to read git history: {exc}") from exc
    return "(no Git history available)"


def git_state(root: Path) -> tuple[str | None, bool]:
    """Publish cleanliness only after successful Git queries.

    An explicit non-repository response is the sole no-history exception.
    Keep Git diagnostics in English so that exception is independent of locale.
    """
    from learning_os.store.session.githistory import discover_git_dir

    git_dir = discover_git_dir(root)
    if git_dir is None and not any(
        name in os.environ for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")
    ):
        return None, False

    try:
        env = {
            **os.environ,
            "LC_ALL": "C",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_GLOBAL": os.environ.get("GIT_CONFIG_GLOBAL", os.devnull),
            "GIT_CONFIG_NOSYSTEM": os.environ.get("GIT_CONFIG_NOSYSTEM", "1"),
        }
        if git_dir and "GIT_DIR" not in env:
            env["GIT_DIR"] = git_dir

        rev = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=root,
                             capture_output=True, text=True, timeout=30, env=env)
        
        if rev.returncode == 1:
            rev_str = None
        elif rev.returncode != 0:
            if "fatal: not a git repository" in rev.stderr:
                return None, False
            raise TransactionFailure(f"Git failed to read revision:\n{rev.stderr.strip()}")
        else:
            rev_str = rev.stdout.strip()
            if not rev_str:
                raise TransactionFailure("Git returned an empty revision")
                
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all", "--",
             *CANONICAL_ROOTS],
            cwd=root, capture_output=True, text=True, timeout=30, env=env)
        if status.returncode != 0:
            if "fatal: not a git repository" in status.stderr:
                return None, False
            raise TransactionFailure(f"Git failed to check status:\n{status.stderr.strip()}")
            
        return rev_str, bool(status.stdout.strip())
    except subprocess.TimeoutExpired as exc:
        raise TransactionFailure("Git timed out while checking repository state") from exc
    except OSError as exc:
        raise TransactionFailure(f"Git failed to execute: {exc}") from exc


LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def strip_headings(text: str | None) -> str:
    """Prefer prose after dropping headings, callouts, tables, rules and comments.

    HTML comment blocks (``<!-- … -->``, including multi-line) are dropped
    the same way headings are: generator banners are not prose, and a
    leading banner must never become the note's summary (#88). Non-greedy
    so adjacent comments each match; an unclosed ``<!--`` is left alone.

    Recognised list forms: -, *, +, 1. and 1) (with or without indentation).
    Skip list items and their continuations (indented or unindented) when prose exists. 
    Unindented continuations are only valid if no blank line has occurred since the list item.
    For list-only notes, retain item text without markers so summaries remain useful.
    """
    if not text:
        return ""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    keep = []
    fallback = []
    in_list = False
    saw_blank = False
    for line in text.split("\n"):
        stripped = line.strip()
        if (stripped.startswith("#") or stripped.startswith(">")
                or stripped.startswith("|") or stripped.startswith("```")
                or re.fullmatch(r"(?:[-*_]\s*){3,}", stripped)):
            continue
        marker = LIST_MARKER.match(line)
        if marker:
            in_list = True
            saw_blank = False
            fallback.append(line[marker.end():])
        elif in_list and stripped:
            if saw_blank and not line[0].isspace():
                in_list = False
                keep.append(line)
            else:
                fallback.append(stripped)
                saw_blank = False
        else:
            keep.append(line)
            if stripped:
                in_list = False
            else:
                saw_blank = True
                fallback.append("")
    prose = "\n".join(keep)
    return prose if prose.strip() else "\n".join(fallback)


def first_para(text: str | None) -> str:
    if not text:
        return ""
    for block in text.split("\n\n"):
        block = " ".join(block.split())
        if block:
            return block
    return ""


def excerpt(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` codepoints including the marker.

    Cuts at the last sentence boundary inside the limit when one lands past
    half of it, else at the last word boundary, and always appends ``…`` when
    anything is dropped. The marker is the contract: a reader of a projected
    field can tell a cut happened, so no surface ever loses text silently.
    Text at or under the limit passes through unchanged.
    """
    if len(text) <= limit:
        return text
    prefix = text[:limit - 1]
    sentences = [match.end() for match in re.finditer(r"[.!?](?:\s|$)", prefix)
                 if match.end() >= limit // 2]
    return (prefix[:sentences[-1]].rstrip() if sentences else
            prefix.rsplit(" ", 1)[0]) + "…"


def count_inbox_items(root: Path) -> int:
    """Count non-hidden regular files under ``work/inbox/``, skipping symlinks."""
    inbox_dir = root / "work" / "inbox"
    if not inbox_dir.is_dir():
        return 0
    return sum(
        1
        for candidate in iter_non_symlink_files(inbox_dir)
        if not any(part.startswith(".") for part in candidate.relative_to(inbox_dir).parts)
    )


def git_reference_date(root: Path, generated_at: str) -> str:
    """Return a deterministic YYYY-MM-DD date from ``generated_at`` or Git HEAD.

    Never falls back to ``observations.today()`` or wall-clock time so
    static Git-deterministic views remain reproducible without committing to
    wall-clock drift across midnights or test environments.
    """
    match = re.match(r"^(\d{4}-\d{2}-\d{2})(?:$|[T ])", generated_at)
    if match:
        return match.group(1)
    try:
        ts = read_history(root, "-1", "--format=%cI").strip()
    except GitHistoryError as exc:
        raise TransactionFailure(f"failed to read git history: {exc}") from exc
    if len(ts) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}$", ts[:10]):
        return ts[:10]
    return "1970-01-01"
