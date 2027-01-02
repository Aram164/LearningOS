"""His part laid over the plan, for a reader that may see him (ADR-038)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import cast

from learning_os.domain.failures import WriteRefused
from learning_os.domain.personal import (
    COORDINATION_SECTIONS,
    Personal,
    Row,
    his_sections,
    lay_over,
    lay_sections,
    personal_part,
)
from learning_os.domain.snapshot import Repo
from learning_os.store.diary import DiaryClosedError, DiaryError, DiaryStore
from learning_os.store.layout import read_bytes_inside
from learning_os.store.loader import load_repo
from learning_os.store.loading.yamlio import parse_frontmatter
from learning_os.store.materials.research_view import RESEARCH_VIEW_ENV

#: Why the reader of this request could not see him. An answer that lacks his part says so.
_UNSEEN: ContextVar[str | None] = ContextVar("his_part_unseen", default=None)


def note_unseen(why: DiaryError) -> None:
    _UNSEEN.set(CLOSED_TO_THIS_SESSION if isinstance(why, DiaryClosedError) else str(why))


def take_unseen() -> str | None:
    """Read and clear why his part is missing from what was read so far."""
    why = _UNSEEN.get()
    _UNSEEN.set(None)
    return why


CLOSED_TO_THIS_SESSION = "not included, his private diary is closed to this session"

#: The one course a study session is bound to, set by the session's own broker.
SCOPE_ENV = "LOS_STUDY_SCOPE_COURSE"

#: What one chat turn may see of him, in the turn's own private folder (M2-R07).
TURN_PART = "HIS-PART.json"


def his_part(root: Path, *, whole: bool = False) -> Personal:
    """What the diary holds about the plan's records, as far as this session may see it (M2-R07).

    A study session bound to one course sees that course; a chat's sandbox sees what its turn
    was given. ``whole`` is for a command that changes him: it works on everything or not at all.
    """
    course = None if whole else os.environ.get(SCOPE_ENV, "").strip() or None
    try:
        his = personal_part(DiaryStore(root).read_batches(), course, exams=course is None)
    except DiaryClosedError:
        given = None if whole else _given_to_this_turn()
        if given is None:
            raise
        _note_reach(cast("str | None", given["course"]), bool(given["exams"]))
        return Personal(
            cast("Mapping[str, Mapping[str, object]]", given["fields"]),
            cast("Mapping[str, Sequence[Row]]", given["rows"]),
        )
    if course is not None:
        _note_reach(course, exams=False)
    return his


def _note_reach(course: str | None, exams: bool) -> None:
    _UNSEEN.set(f"only {course or 'all courses'}{'' if exams else ', without exam and term records'}")


def part_for_turn(root: Path, course: str | None, exams: bool) -> bytes:
    """The extract a host puts into a turn's folder: the open course, and exams only if asked for."""
    his = personal_part(DiaryStore(root).read_batches(), course, exams) if course else Personal({}, {})
    return json.dumps(
        {"course": course, "exams": exams, "fields": his.fields, "rows": his.rows}, ensure_ascii=False,
    ).encode("utf-8")


def _given_to_this_turn() -> dict[str, object] | None:
    folder = os.environ.get(RESEARCH_VIEW_ENV, "").strip()
    if not folder:
        return None
    try:
        loaded = json.loads((Path(folder) / TURN_PART).read_bytes())
        return cast("dict[str, object]", loaded) if isinstance(loaded, dict) else None
    except (OSError, ValueError):
        return None


def diary_digest(root: Path) -> str:
    """Names the diary's present content, so that an answer about him is never an old one."""
    try:
        return hashlib.sha256(DiaryStore(root).log_path.read_bytes()).hexdigest()
    except (OSError, DiaryError) as exc:
        return type(exc).__name__


def joined(repo: Repo, *, whole: bool = False) -> Repo:
    """The library as he sees it. Where the diary cannot be read, the plan alone and why."""
    try:
        return lay_over(repo, his_part(repo.root, whole=whole))
    except DiaryError as exc:
        note_unseen(exc)
        return dataclasses.replace(repo, private_problem=str(exc))


def load_joined(root: Path) -> Repo:
    return joined(load_repo(root))


def coordination_page(repo: Repo) -> bytes:
    """The coordination file as he sees it: its own bytes with his sections in place."""
    raw = read_bytes_inside(repo.root, repo.root / "work" / "COORDINATION.md")
    if repo.coordination is None:
        return raw
    text = raw.decode("utf-8")
    plan = his_sections(parse_frontmatter(text, repo.coordination.path)[1], COORDINATION_SECTIONS)
    his = {name: seen for name, seen in
           his_sections(repo.coordination.body, COORDINATION_SECTIONS).items() if seen != plan.get(name)}
    return lay_sections(text, his).encode("utf-8") if his else raw


def seen_by_him(root: Path, *plans: Repo) -> list[Repo]:
    """The same plans as he sees them, for a guard that must not lose his work."""
    try:
        his = his_part(root, whole=True)
    except DiaryError as exc:
        raise WriteRefused(
            f"a plan does not change while his private notes cannot be read: {exc}") from exc
    return [lay_over(plan, his) for plan in plans]


def ledger_text(repo: Repo, path: Path) -> str:
    """A workspace's result rows: those its file holds, then his private ones.

    A private row equal to a row of the file is the same row (e.g. after an interrupted move).
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    rows = repo.private_rows.get(path.relative_to(repo.root).as_posix(), ())
    if not rows:
        return text
    in_file: set[str] = set()
    for line in text.splitlines():
        if line.strip():
            try:
                in_file.add(json.dumps(json.loads(line), sort_keys=True, ensure_ascii=False))
            except ValueError:
                pass
    extra = [
        encoded for row in rows
        if (encoded := json.dumps(row, sort_keys=True, ensure_ascii=False)) not in in_file
    ]
    if extra and text and text[-1] != "\n":
        text += "\n"
    return text + "".join(line + "\n" for line in extra)
