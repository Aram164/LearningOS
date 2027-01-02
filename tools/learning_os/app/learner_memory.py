"""One reader for private learner memory (Milestone 2).

``resume``, the first message of a chat and ``remember --show`` all read here, so a
withdrawn plan, a pause and the limits of a course mean the same everywhere. It
joins the diary (``reading-memory/diary/``), his own understood marks and the
questions he asked. Nothing recorded reads as ``absent``, a damaged diary as
``unavailable``; neither is ever filled with a guess.
"""

from __future__ import annotations

import datetime as _dt
import os
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import cast

from learning_os.domain.learner_state import reduce_diary_batches, solved_alone
from learning_os.store import chat_questions, observations
from learning_os.store.diary import DiaryClosedError, DiaryError, DiaryStore
from learning_os.store.study_store import StudyStore, StudyStoreError

STARTUP_MAX_CHARS = 480
#: Tries shown at once. The rest is counted, so a reply stays small after years.
DEFAULT_ATTEMPT_LIMIT = 12
UNAVAILABLE = "Learner memory: unavailable. `remember --recover` says why."
CLOSED = "Learner memory: closed to this session. What a chat may use stands in its instructions."

_Row = Mapping[str, object]
_PLAIN_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_HOW_WORDS = {
    "alone": "alone", "helped": "with help", "wrong": "wrong", "stuck": "got stuck",
    "self-reported": "as he tells it", "unknown": "help not recorded",
}
_BASIS_WORDS = {"said": "he says so", "seen": "seen", "checked": "checked", "inferred": "only a guess"}


def course_of_lecture(root: Path, unit_id: str) -> str | None:
    """The course a lecture lies in, read from its folder without loading the library."""
    if not _PLAIN_ID_RE.fullmatch(unit_id):
        return None
    for folder in sorted((root / "curriculum" / "modules").glob(f"*/units/{unit_id}")):
        return folder.parents[1].name
    return None


def is_course(root: Path, course_id: str) -> bool:
    return bool(_PLAIN_ID_RE.fullmatch(course_id)) and (root / "curriculum" / "modules" / course_id).is_dir()


def _scope_filter(
    root: Path, course_id: str | None, unit_id: str | None,
) -> Callable[[str, str], bool]:
    """Strict: what does not say where it belongs stays out of a course or lecture."""
    known: dict[str, str] = {}

    def inside(course: str, unit: str) -> bool:
        if unit_id is not None and unit:
            return unit == unit_id
        if course_id is None:
            return unit_id is None
        if not course and unit:
            course = known.setdefault(unit, course_of_lecture(root, unit) or "")
        return course == course_id

    return inside


def _cut(text: object, limit: int) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _place(row: _Row) -> str:
    return ", ".join(
        str(part) for part in (
            row.get("label") or row.get("exercise"), row.get("source"),
            row.get("stage"), row.get("unit") or row.get("course"),
        ) if part
    ) or "a place nobody noted"


def _try_words(row: _Row) -> str:
    """How a try went, and how we know. Help and hearsay are never left out."""
    if row.get("correction"):
        verdict = "earlier assessment corrected"
    elif row.get("source_error"):
        verdict = "the task itself has an error"
    else:
        verdict = ", ".join(filter(None, (
            str(row.get("outcome") or ""),
            _HOW_WORDS.get(str(row.get("how")), str(row.get("how") or "")),
            _BASIS_WORDS.get(str(row.get("basis")), ""),
        )))
    fix = row.get("correction")
    text = _cut(row.get("text"), 100) + (
        f" Corrected: {_cut(fix.get('text'), 80)}" if isinstance(fix, Mapping) and fix.get("text") else ""
    )
    return f"{verdict}: {text.strip()}" if text.strip() else verdict


def _startup_lines(memory: _Row) -> list[str]:
    """What matters when he comes back, most important first, each thing once."""
    stop = cast("_Row | None", memory["stop"])
    tries = cast("Sequence[_Row]", memory["recent_attempts"])
    lines = ["Noting is paused. Keep nothing unless he asks."] if memory["paused"] else []
    if stop is not None:
        last = next((row for row in tries if row["event_id"] == stop["event_id"]), None)
        said = _try_words(last) if last is not None else (
            f"still hard: {_cut(stop['summary'], 120)}" if stop["kind"] == "stuck"
            else ", ".join(filter(None, (str(stop.get("status") or ""), _cut(stop["summary"], 120))))
        )
        lines.append(f"Last worked on {_place(last or stop)} ({stop['day']})" + (f": {said}" if said else ""))
    shown = {stop["event_id"]} if stop is not None else set()
    for key, word, most in (("open_next", "He planned", 2), ("open_difficulties", "Still hard", 2)):
        for row in cast("Sequence[_Row]", memory[key])[:most]:
            if row["event_id"] not in shown:
                lines.append(f"{word} ({row['day']}): {_cut(row['text'], 120)}")
    for row in reversed([row for row in tries if row["event_id"] not in shown][-2:]):
        lines.append(f"Tried {_place(row)} ({row['day']}): {_try_words(row)}")
    for row in cast("Sequence[_Row]", memory["preferences"])[:2]:
        lines.append(f"He prefers: {_cut(row['text'], 100)}")
    return lines


def _fit(lines: Sequence[str], limit: int) -> list[str]:
    """Whole lines only: half a sentence about a try can turn its meaning round."""
    kept: list[str] = []
    for line in lines:
        used = sum(len(row) + 3 for row in kept)
        if kept and used + len(line) > limit:
            break
        kept.append(_cut(line, limit))
    return kept


def _marks(root: Path, study_root: Path | None, course_id: str | None, unit_id: str | None) -> dict[str, _Row]:
    try:
        rows = StudyStore(root, root=study_root, is_private_authority_root=study_root is not None).marks()
    except StudyStoreError:
        return {}
    return {
        target: row for target, row in rows.items()
        if (course_id is None and unit_id is None)
        or (unit_id is not None and f":{unit_id}:" in target)
        or (course_id is not None and course_id in target)
    }


def _standing_questions(
    batches: Sequence[_Row], state: _Row, state_dir: Path | None, day: _dt.date,
) -> list[dict[str, object]]:
    """Questions inside their 180 days, newest first, without the ones he took back."""
    withdrawn = set(cast("list[str]", state["withdrawn_ids"]))
    texts = {
        str(event.get("text") or "").strip().casefold()
        for batch in batches for event in cast("list[_Row]", batch["events"])
        if event.get("id") in withdrawn
    } - {""}
    # Only slots that end in a topic say something about one. A closed plan for a
    # lecture must not hide every question ever asked in that lecture.
    topics = {
        slot.split(":", 3)[-1] if slot.startswith("stuck:") else slot.split(":", 2)[-1]
        for slot, info in cast("Mapping[str, _Row]", state["slot_revisions"]).items()
        if info["closed"] and slot.startswith(("stuck:", "wants:"))
    }
    return [
        dict(row) for row in chat_questions.read_questions(state_dir, today=day)
        if row.get("topic") not in topics and str(row.get("text") or "").strip().casefold() not in texts
    ]


def read_learner_memory(
    root: Path,
    *,
    course_id: str | None = None,
    unit_id: str | None = None,
    include_admin: bool = False,
    include_questions: bool = False,
    state_dir: Path | None = None,
    study_root: Path | None = None,
    diary_authority: Path | None = None,
    today: _dt.date | None = None,
    attempt_limit: int = DEFAULT_ATTEMPT_LIMIT,
) -> dict[str, object]:
    """Everything remembered inside one lecture, one course, or anywhere."""
    pinned = os.environ.get("LOS_STUDY_SCOPE_COURSE", "").strip()
    if pinned:
        course_id, include_questions = pinned, False
        include_admin = include_admin and os.environ.get("LOS_STUDY_ALLOW_ADMIN") == "1"
        if unit_id and course_of_lecture(root, unit_id) != pinned:
            unit_id = None
    if course_id is None and unit_id is not None:
        course_id = course_of_lecture(root, unit_id)
    inside = _scope_filter(root, course_id, unit_id)
    memory: dict[str, object] = {
        "schema_version": 1, "status": "absent", "paused": False, "capture_gen": 0, "head_seq": 0,
        "scope": {"course_id": course_id, "unit_id": unit_id, "include_admin": include_admin},
        "stop": None, "open_next": [], "recent_attempts": [], "older_attempts": 0,
        "open_difficulties": [], "preferences": [], "stage_progress": {}, "records": {},
        "understood_marks": {}, "recent_questions": [], "startup_block": "", "brief_lines": [],
    }
    try:
        diary = DiaryStore(root, root=diary_authority, is_private_authority_root=diary_authority is not None)
        batches = diary.read_batches()
    except DiaryError as exc:
        closed = isinstance(exc, DiaryClosedError)
        line = CLOSED if closed else UNAVAILABLE
        return memory | {
            "status": "closed" if closed else "unavailable", "error": str(exc), "paused": True,
            "startup_block": line, "brief_lines": [line],
        }
    state = reduce_diary_batches(batches, include_admin=include_admin, stop_scope=inside)
    pause = cast("dict[str, object]", state["pause"])
    memory.update(paused=pause["paused"], capture_gen=pause["generation"], head_seq=state["head_seq"])

    def rows(bucket: str) -> list[dict[str, object]]:
        found = [
            {"slot": slot, **row}
            for slot, row in cast("Mapping[str, dict[str, object]]", state[bucket]).items()
            if inside(str(row["course"]), str(row["unit"]))
            # A wish that names no course holds in all of them.
            or (bucket == "wants" and not row["course"] and not row["unit"])
        ]
        return sorted(found, key=lambda row: (cast(int, row["seq"]), cast(int, row["ord"])), reverse=True)

    def item(row: dict[str, object]) -> dict[str, object]:
        return {
            "slot": row["slot"], "event_id": row["event_id"], "text": row["text"] or row.get("topic") or "",
            "subject": {"course": row["course"], "unit": row["unit"]}, "basis": row["basis"], "day": row["day"],
        }

    stop = cast("dict[str, object] | None", state["stop"])
    if stop is not None:
        memory["stop"] = {
            **{key: stop.get(key) or "" for key in (
                "event_id", "kind", "course", "unit", "stage", "exercise", "label", "status", "day",
            )},
            "summary": stop.get("text") or "",
        }
    tries = [
        {**row, "exercise_key": key, "attempt": row["attempt_id"], "mastered_independently": solved_alone(row)}
        for key, kept in cast("dict[str, list[dict[str, object]]]", state["attempts"]).items()
        for row in kept if inside(str(row["course"]), str(row["unit"]))
    ]
    tries.sort(key=lambda row: (str(row["day"]), cast(int, row["seq"]), cast(int, row["ord"])))
    memory["older_attempts"] = older = max(0, len(tries) - max(0, attempt_limit))
    memory["recent_attempts"] = tries[older:]
    memory["open_next"] = [item(row) for row in rows("next")]
    memory["open_difficulties"] = [item(row) for row in rows("stuck")]
    memory["preferences"] = [{**item(row), "topic": row["topic"]} for row in rows("wants")]
    memory["stage_progress"] = {str(row.pop("slot")): row for row in rows("steps")}
    memory["records"] = {str(row.pop("slot")): row for row in rows("records")}
    memory["understood_marks"] = _marks(root, study_root, course_id, unit_id)
    if any(memory[key] for key in (
        "stop", "open_next", "recent_attempts", "open_difficulties", "preferences",
        "stage_progress", "records", "understood_marks",
    )):
        memory["status"] = "ok"
    if include_questions:
        memory["recent_questions"] = _standing_questions(
            batches, state, state_dir, today if today is not None else observations.today(),
        )
    lines = _fit(_startup_lines(memory), STARTUP_MAX_CHARS)
    memory["brief_lines"] = [f"- {line}" for line in lines]
    memory["startup_block"] = "\n".join(["Learner memory", *cast("list[str]", memory["brief_lines"])]) if lines else ""
    return memory
