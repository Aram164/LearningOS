"""Read-only app assembly for "Where was I, what is new since" (H7).

Replaces the older "Last time" lines on the two existing doors:
  - ``adapters/obsidian_chat.py`` (first message of a chat, via ``last_time_block``),
  - ``app/handlers/resume.py`` (``los resume --reply text``, via ``question_lines``).

Reads only existing LearningOS stores — zero new database, zero second store:
  - Question log (``store/chat_questions.py``),
  - Private understood marks (``store/study_store.py``),
  - Committed transaction receipts (``store/receipt_chain.py``) and/or Git
    snapshot before the anchor timestamp, compared via H1 ``domain/state_diff.py``.
"""

from __future__ import annotations

import datetime as _dt
import io
import subprocess
import tarfile
import tempfile
from collections.abc import Mapping
from pathlib import Path

from learning_os.app.learner_memory import read_learner_memory
from learning_os.domain.resume_brief import (
    DEFAULT_MAX_BYTES,
    ResumeBriefResult,
    TopicChange,
    build_resume_brief,
    changes_from_state_diff,
)
from learning_os.domain.snapshot import Repo
from learning_os.domain.state_diff import state_from_repo
from learning_os.store import observations
from learning_os.store.fs import clean_git_env
from learning_os.store.loader import load_repo
from learning_os.store.receipt_chain import committed_receipts, load_receipts
from learning_os.store.study_store import StudyStore, StudyStoreError


def _parse_iso(value: object) -> _dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=_dt.UTC)
    return parsed.astimezone(_dt.UTC)


def _read_study_marks(root: Path, study_root: Path | None = None) -> dict[str, dict[str, object]]:
    try:
        store = StudyStore(root, root=study_root, is_private_authority_root=study_root is not None)
        return store.marks()
    except StudyStoreError:
        return {}


def _changes_from_receipts(
    root: Path,
    repo: Repo,
    *,
    since_at: _dt.datetime,
) -> list[TopicChange]:
    """Fast receipt-derived changes since ``since_at`` (no Git checkout needed)."""
    loaded, _malformed = load_receipts(root)
    committed, _skipped = committed_receipts(loaded)
    out: list[TopicChange] = []
    for receipt in committed:
        when = _parse_iso(receipt.get("committed_at"))
        if when is None or when <= since_at:
            continue
        when_iso = when.isoformat()
        cap = str(receipt.get("capability") or "")
        meta_raw = receipt.get("metadata")
        meta: Mapping[str, object] = meta_raw if isinstance(meta_raw, Mapping) else {}
        created_ids: list[str] = []
        raw_created = meta.get("created_ids")
        if isinstance(raw_created, list):
            created_ids.extend(str(x) for x in raw_created if isinstance(x, str))
        run_raw = meta.get("run")
        if isinstance(run_raw, Mapping) and isinstance(run_raw.get("items"), list):
            for item in run_raw["items"]:
                if isinstance(item, Mapping) and isinstance(item.get("id"), str):
                    created_ids.append(str(item["id"]))
        for cid in dict.fromkeys(created_ids):
            if cid.startswith("note-") and cid in repo.notes:
                note = repo.notes[cid]
                if note.meta.get("role") == "exercise-bank":
                    continue
                title = str(note.meta.get("title") or cid)
                cids = [
                    str(c) for c in (note.meta.get("concepts") or [])
                    if isinstance(c, str)
                ]
                out.append(TopicChange(
                    kind="explanation",
                    summary=f'new explanation "{title[:55]}" ({cid})',
                    targets=tuple(cids),
                    unit_ids=(),
                    at=when_iso,
                    ref_id=cid,
                ))
        if cap == "route.patch":
            rid = str(meta.get("route_id") or "")
            uid = str(meta.get("unit_id") or "")
            if rid or uid:
                out.append(TopicChange(
                    kind="page_corrected",
                    summary=f"page corrected on {rid or uid}",
                    targets=(),
                    unit_ids=(uid,) if uid else (),
                    at=when_iso,
                    ref_id=rid,
                ))
    return out


def _changes_from_git_h1(
    root: Path,
    repo: Repo,
    *,
    since_at: _dt.datetime,
) -> list[TopicChange] | None:
    """Compare Git state at/before ``since_at`` against ``repo`` via H1 ``diff_states``."""
    env = clean_git_env()
    try:
        rev_proc = subprocess.run(
            ["git", "rev-list", "-n", "1", "--before", since_at.isoformat(), "HEAD"],
            cwd=root, capture_output=True, text=True, check=False, env=env, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    base_sha = rev_proc.stdout.strip()
    if rev_proc.returncode != 0 or not base_sha:
        return None

    # Quick exit when no knowledge/sources files changed since base_sha (including worktree)
    diff_proc = subprocess.run(
        ["git", "diff", "--name-only", base_sha, "--", "knowledge", "sources"],
        cwd=root, capture_output=True, text=True, check=False, env=env, timeout=10,
    )
    if diff_proc.returncode == 0 and not diff_proc.stdout.strip():
        return []

    # Export only knowledge/ and sources/ (the subtrees read by changes_from_state_diff)
    with tempfile.TemporaryDirectory(prefix="los-h7-base-") as tmp_dir:
        base_root = Path(tmp_dir).resolve()
        arch = subprocess.run(
            ["git", "archive", base_sha, "knowledge", "sources"],
            cwd=root, capture_output=True, check=False, env=env, timeout=20,
        )
        if arch.returncode != 0 or not arch.stdout:
            return None
        with tarfile.open(fileobj=io.BytesIO(arch.stdout), mode="r:") as tf:
            tf.extractall(base_root, filter="data")
        before_repo = load_repo(base_root)
        before_state = state_from_repo(before_repo)
        after_state = state_from_repo(repo)
        return changes_from_state_diff(before_state, after_state, repo, at="")


def _assemble_brief(
    root: Path,
    *,
    state_dir: Path | None = None,
    study_root: Path | None = None,
    today: _dt.date | None = None,
    unit_id: str | None = None,
    topic: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    use_git_diff: bool = True,
) -> ResumeBriefResult | None:
    """Compile the compact brief from live stores, or None when nothing is recorded."""
    day = today if today is not None else observations.today()
    resolved_root = Path(root).resolve()
    repo = load_repo(resolved_root)
    memory = read_learner_memory(
        resolved_root,
        repo,
        unit_id=unit_id,
        include_admin=False,
        include_questions=True,
        state_dir=state_dir,
        study_root=study_root,
        today=day,
    )
    questions = memory.get("recent_questions")
    q_rows = [dict(q) for q in questions] if isinstance(questions, list) else []
    if not q_rows:
        return None
    marks_raw = memory.get("understood_marks")
    marks = (
        dict(marks_raw)
        if isinstance(marks_raw, Mapping)
        else _read_study_marks(resolved_root, study_root=study_root)
    )

    prelim = build_resume_brief(
        repo,
        questions=q_rows,
        marks=marks,
        changes_since=(),
        today=day,
        focus_unit=unit_id,
        focus_topic=topic,
        resume_pointer=None,
        max_bytes=max_bytes,
    )
    changes: list[TopicChange] = []
    anchor_dt = _parse_iso(prelim.anchor_at)
    if anchor_dt is not None:
        # Prefer fast receipt scanning over expensive `git archive` + second `load_repo`
        # unless no receipts cover the anchor window.
        receipt_changes = _changes_from_receipts(resolved_root, repo, since_at=anchor_dt)
        if receipt_changes or not use_git_diff:
            changes.extend(receipt_changes)
        else:
            git_changes = _changes_from_git_h1(resolved_root, repo, since_at=anchor_dt)
            if git_changes is not None:
                changes.extend(git_changes)

    return build_resume_brief(
        repo,
        questions=q_rows,
        marks=marks,
        changes_since=changes,
        today=day,
        focus_unit=unit_id,
        focus_topic=topic,
        resume_pointer=None,
        max_bytes=max_bytes,
    )


def last_time_block(
    root: Path,
    *,
    state_dir: Path | None = None,
    study_root: Path | None = None,
    today: _dt.date | None = None,
    unit_id: str | None = None,
    topic: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    use_git_diff: bool = True,
) -> str:
    """Render the <= 1,000-byte "Where you were" block, or ``""`` when nothing is recorded."""
    resolved_root = Path(root).resolve()
    day = today if today is not None else observations.today()
    memory = read_learner_memory(
        resolved_root,
        None,
        unit_id=unit_id,
        include_admin=False,
        include_questions=False,
        state_dir=state_dir,
        study_root=study_root,
        today=day,
    )
    startup = str(memory.get("startup_block") or "").strip()
    result = _assemble_brief(
        root,
        state_dir=state_dir,
        study_root=study_root,
        today=today,
        unit_id=unit_id,
        topic=topic,
        max_bytes=max_bytes,
        use_git_diff=use_git_diff,
    )
    q_text = ""
    if result is not None and result.mode != "empty":
        if not (result.mode == "fallback_pointer" and not result.changes_included):
            q_text = result.text
    if startup and q_text:
        combined = f"{startup}\n\n{q_text}"
        return combined[:max_bytes].rstrip() if len(combined.encode("utf-8")) > max_bytes else combined
    return startup or q_text


def question_lines(
    root: Path,
    *,
    state_dir: Path | None = None,
    study_root: Path | None = None,
    today: _dt.date | None = None,
    unit_id: str | None = None,
    topic: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    use_git_diff: bool = True,
) -> list[str]:
    """Return the rendered brief lines for ``los resume --reply text``, or ``[]``."""
    block = last_time_block(
        root,
        state_dir=state_dir,
        study_root=study_root,
        today=today,
        unit_id=unit_id,
        topic=topic,
        max_bytes=max_bytes,
        use_git_diff=use_git_diff,
    )
    if not block:
        return []
    return [line for line in block.splitlines() if line.strip()]
