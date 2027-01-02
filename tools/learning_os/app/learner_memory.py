"""Unified, scoped private learner-memory reader (Milestone 2, Phase 2).

Joins ``DiaryStore`` (``reading-memory/diary/``), ``StudyStore`` marks and
private exercises (``reading-memory/study/``), and bounded ``chat_questions``
against the canonical plan structure in memory.

Every read surface — ``resume`` (default text, ``--text``, and ``--json``),
``last_time_block`` / chat startup context, and ``remember --show`` — reads
learner state through this single module so withdrawals, epistemic provenance,
pause state, course scoping, and honest abstention never diverge across
interfaces.
"""

from __future__ import annotations

import datetime as _dt
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from learning_os.domain.snapshot import Repo
from learning_os.store import chat_questions, observations
from learning_os.store.diary import DiaryCorruptError, DiaryError, DiaryStore
from learning_os.store.study_store import StudyStore, StudyStoreError

DEFAULT_STARTUP_MAX_CHARS = 480


def _subject_matches_scope(
    subject: Mapping[str, object],
    *,
    course_id: str | None,
    unit_id: str | None,
    unit_to_course: Mapping[str, str],
) -> bool:
    """Strict scope predicate: never leak cross-course memory."""
    ev_course = str(subject.get("course") or "")
    ev_unit = str(subject.get("unit") or "")
    if not ev_course and ev_unit and ev_unit in unit_to_course:
        ev_course = unit_to_course[ev_unit]
    if unit_id is not None:
        if ev_unit:
            return ev_unit == unit_id
        if course_id is not None and ev_course:
            return ev_course == course_id
        return not ev_course
    if course_id is not None:
        if ev_course:
            return ev_course == course_id
        return False
    return True


def _unit_to_course_map(repo: Repo | None) -> dict[str, str]:
    if repo is None:
        return {}
    return {uid: unit.module_id for uid, unit in repo.units.items()}


def _is_mastered_independently(attempt_row: Mapping[str, object]) -> bool:
    """Strict epistemic rule (06 rule 7 / M2-R03): zero false promotion.

    Only an independently completed ('alone'), directly observed or checked
    ('seen' or 'checked') attempt without a source error and with an explicit
    correct/solved outcome counts as independent mastery. Assisted ('helped'),
    self-reported, or inferred attempts are NEVER promoted.
    """
    how = str(attempt_row.get("how") or "")
    basis = str(attempt_row.get("basis") or "")
    outcome = str(attempt_row.get("outcome") or attempt_row.get("result") or "").casefold()
    source_error = bool(attempt_row.get("source_error"))
    if source_error:
        return False
    if how != "alone":
        return False
    if basis not in ("seen", "checked"):
        return False
    return outcome in ("correct", "solved", "verified", "passed")


def _question_withdrawn(
    q_row: Mapping[str, object],
    withdrawn_ids: set[str],
    closed_slots: set[str],
    withdrawn_texts: set[str],
) -> bool:
    """True when a legacy question row was explicitly withdrawn in the diary."""
    qid = str(q_row.get("id") or "")
    if qid and qid in withdrawn_ids:
        return True
    topic = str(q_row.get("topic") or "")
    text = str(q_row.get("text") or "").strip().casefold()
    if text and text in withdrawn_texts:
        return True
    if topic:
        for slot in closed_slots:
            if slot.endswith(f":{topic}") or topic in slot:
                return True
    return False


def _render_startup_block(
    *,
    status: str,
    paused: bool,
    stop: Mapping[str, object] | None,
    open_next: Sequence[Mapping[str, object]],
    recent_attempts: Sequence[Mapping[str, object]],
    open_difficulties: Sequence[Mapping[str, object]],
    preferences: Sequence[Mapping[str, object]],
    max_chars: int = DEFAULT_STARTUP_MAX_CHARS,
) -> str:
    """Compact Arm-3 pre-scoped startup block (~80–120 tokens, 0 extra calls)."""
    if status == "unavailable":
        return "Learner memory: unavailable (private diary requires recovery)."
    if status == "absent" and not paused:
        return ""
    lines: list[str] = []
    if paused:
        lines.append("Memory saving: paused (explicit controls only; no auto-capture).")
    if stop is not None:
        loc_parts = [
            str(stop.get(k))
            for k in ("course", "unit", "stage", "label")
            if stop.get(k)
        ]
        loc = " · ".join(loc_parts) or "recorded activity"
        summary = str(stop.get("summary") or "").strip()
        lines.append(f"Last study stop: {loc}" + (f" — {summary}" if summary else ""))
    for row in open_next[:2]:
        txt = str(row.get("text") or "").strip()
        if txt:
            lines.append(f"Planned next: {txt[:120]}")
    for diff in open_difficulties[:2]:
        txt = str(diff.get("text") or "").strip()
        if txt:
            lines.append(f"Open difficulty: {txt[:120]}")
    for att in recent_attempts[-2:]:
        lbl = str(att.get("label") or att.get("exercise_key") or "exercise")
        how = str(att.get("how") or "unknown")
        basis = str(att.get("basis") or "unknown")
        tag = "source-error" if att.get("source_error") else (
            "independent" if att.get("mastered_independently") else f"{how}/{basis}"
        )
        note = str(att.get("text") or att.get("outcome") or "").strip()
        lines.append(f"Attempt ({lbl}, {tag})" + (f": {note[:100]}" if note else ""))
    for pref in preferences[:2]:
        txt = str(pref.get("text") or "").strip()
        if txt:
            lines.append(f"Preference: {txt[:100]}")
    if not lines:
        return ""
    joined = "Learner memory (scoped)\n" + "\n".join(f"- {ln}" for ln in lines)
    if len(joined) > max_chars:
        return joined[: max_chars - 1].rstrip() + "…"
    return joined


def read_learner_memory(
    root: Path,
    repo: Repo | None = None,
    *,
    course_id: str | None = None,
    unit_id: str | None = None,
    include_admin: bool = False,
    include_questions: bool = True,
    state_dir: Path | None = None,
    study_root: Path | None = None,
    diary_authority: Path | None = None,
    today: _dt.date | None = None,
) -> dict[str, object]:
    """Read unified, scoped private learner memory across all private stores.

    Never fabricates stops or mastery when nothing is recorded (``status == "absent"``).
    Never hides corruption behind empty defaults (``status == "unavailable"``).
    """
    resolved_root = Path(root).resolve()
    day = today if today is not None else observations.today()
    unit_to_course = _unit_to_course_map(repo)
    effective_course = course_id
    if effective_course is None and unit_id is not None and unit_id in unit_to_course:
        effective_course = unit_to_course[unit_id]

    diary = DiaryStore(
        resolved_root,
        root=diary_authority,
        is_private_authority_root=diary_authority is not None,
    )
    diary_unavailable: str | None = None
    state: dict[str, object] = {}
    diary_present = False
    try:
        if diary.exists():
            diary_present = True
            state = diary.read_state(include_admin=include_admin)
    except (DiaryCorruptError, DiaryError) as exc:
        diary_unavailable = str(exc)

    if diary_unavailable is not None:
        startup = _render_startup_block(
            status="unavailable",
            paused=True,
            stop=None,
            open_next=(),
            recent_attempts=(),
            open_difficulties=(),
            preferences=(),
        )
        return {
            "schema_version": 1,
            "status": "unavailable",
            "error": diary_unavailable,
            "paused": True,
            "capture_gen": 0,
            "head_seq": 0,
            "scope": {
                "course_id": effective_course,
                "unit_id": unit_id,
                "include_admin": include_admin,
            },
            "stop": None,
            "open_next": [],
            "recent_attempts": [],
            "open_difficulties": [],
            "preferences": [],
            "stage_progress": {},
            "records": {},
            "understood_marks": {},
            "recent_questions": [],
            "startup_block": startup,
            "brief_lines": [startup],
        }

    # StudyStore marks (fail-safe: surface empty if not present yet)
    marks: dict[str, dict[str, object]] = {}
    try:
        st_store = StudyStore(
            resolved_root,
            root=study_root,
            is_private_authority_root=study_root is not None,
        )
        raw_marks = st_store.marks()
        if effective_course is None and unit_id is None:
            marks = raw_marks
        else:
            for target, mrow in raw_marks.items():
                if unit_id is not None and f":{unit_id}:" in target:
                    marks[target] = mrow
                elif effective_course is not None and effective_course in target:
                    marks[target] = mrow
    except StudyStoreError:
        marks = {}

    if not diary_present:
        raw_questions: list[dict[str, object]] = []
        if include_questions:
            raw_questions = [
                dict(q) for q in chat_questions.read_questions(state_dir, today=day)
            ]
        has_any = bool(marks or raw_questions)
        return {
            "schema_version": 1,
            "status": "ok" if has_any else "absent",
            "paused": False,
            "capture_gen": 0,
            "head_seq": 0,
            "scope": {
                "course_id": effective_course,
                "unit_id": unit_id,
                "include_admin": include_admin,
            },
            "stop": None,
            "open_next": [],
            "recent_attempts": [],
            "open_difficulties": [],
            "preferences": [],
            "stage_progress": {},
            "records": {},
            "understood_marks": marks,
            "recent_questions": raw_questions[:10],
            "startup_block": "",
            "brief_lines": [],
        }

    # Filter reduced diary state strictly to the requested scope
    withdrawn_ids = set(cast(list[str], state.get("withdrawn_ids") or []))
    slot_revs = cast(dict[str, dict[str, object]], state.get("slot_revisions") or {})
    closed_slots = {
        slot for slot, info in slot_revs.items()
        if isinstance(info, Mapping) and info.get("closed") is True
    }
    withdrawn_texts: set[str] = set()
    # Collect withdrawn event texts so legacy chat_questions can never revive them
    for batch in diary.read_batches():
        for ev in cast(list[Mapping[str, object]], batch.get("events") or []):
            if str(ev.get("id") or "") in withdrawn_ids:
                txt = str(ev.get("text") or "").strip().casefold()
                if txt:
                    withdrawn_texts.add(txt)

    # Stop (only if in scope)
    raw_stop = state.get("stop")
    stop: dict[str, object] | None = None
    if isinstance(raw_stop, Mapping):
        stop_subj = {"course": raw_stop.get("course"), "unit": raw_stop.get("unit")}
        if _subject_matches_scope(
            stop_subj,
            course_id=effective_course,
            unit_id=unit_id,
            unit_to_course=unit_to_course,
        ):
            stop = {
                "event_id": raw_stop.get("event_id"),
                "course": raw_stop.get("course") or effective_course,
                "unit": raw_stop.get("unit"),
                "stage": raw_stop.get("stage"),
                "exercise": raw_stop.get("exercise"),
                "label": raw_stop.get("label"),
                "summary": raw_stop.get("text") or "",
                "kind": raw_stop.get("kind"),
            }

    # Active open intentions (`next`)
    open_next: list[dict[str, object]] = []
    for slot, row in sorted(cast(dict[str, Mapping[str, object]], state.get("next") or {}).items()):
        subj = {"course": row.get("course"), "unit": row.get("unit")}
        if _subject_matches_scope(
            subj, course_id=effective_course, unit_id=unit_id, unit_to_course=unit_to_course,
        ):
            open_next.append({
                "slot": slot,
                "event_id": row.get("event_id"),
                "text": row.get("text"),
                "subject": subj,
                "basis": row.get("basis"),
            })

    # Attempts with strict epistemic attribution (no false promotion!)
    recent_attempts: list[dict[str, object]] = []
    attempts_map = cast(dict[str, list[Mapping[str, object]]], state.get("attempts") or {})
    for ex_key, rows in sorted(attempts_map.items()):
        for row in rows:
            subj = {"course": row.get("course"), "unit": row.get("unit")}
            if not _subject_matches_scope(
                subj, course_id=effective_course, unit_id=unit_id, unit_to_course=unit_to_course,
            ):
                continue
            enriched = dict(row)
            enriched["exercise_key"] = ex_key
            enriched["attempt"] = str(row.get("attempt_id") or row.get("event_id") or "")
            enriched["mastered_independently"] = _is_mastered_independently(row)
            recent_attempts.append(enriched)
    recent_attempts.sort(key=lambda r: (int(cast(int, r.get("seq") or 0)), str(r.get("event_id") or "")))

    # Open difficulties (`stuck`)
    open_difficulties: list[dict[str, object]] = []
    for slot, row in sorted(cast(dict[str, Mapping[str, object]], state.get("stuck") or {}).items()):
        subj = {"course": row.get("course"), "unit": row.get("unit")}
        if _subject_matches_scope(
            subj, course_id=effective_course, unit_id=unit_id, unit_to_course=unit_to_course,
        ):
            open_difficulties.append({
                "slot": slot,
                "event_id": row.get("event_id"),
                "text": row.get("text"),
                "subject": subj,
                "basis": row.get("basis"),
            })

    # Active preferences (`wants`)
    preferences: list[dict[str, object]] = []
    for slot, row in sorted(cast(dict[str, Mapping[str, object]], state.get("wants") or {}).items()):
        subj = {"course": row.get("course"), "unit": row.get("unit")}
        if _subject_matches_scope(
            subj, course_id=effective_course, unit_id=unit_id, unit_to_course=unit_to_course,
        ):
            preferences.append({
                "slot": slot,
                "event_id": row.get("event_id"),
                "topic": row.get("topic"),
                "text": row.get("text"),
                "subject": subj,
            })

    # Stage progress overlays (`step`)
    stage_progress: dict[str, dict[str, object]] = {}
    for slot, row in sorted(cast(dict[str, Mapping[str, object]], state.get("steps") or {}).items()):
        subj = {"course": row.get("course"), "unit": row.get("unit")}
        if _subject_matches_scope(
            subj, course_id=effective_course, unit_id=unit_id, unit_to_course=unit_to_course,
        ):
            stage_progress[slot] = dict(row)

    # Admin records ONLY when explicitly requested AND in scope
    records: dict[str, dict[str, object]] = {}
    if include_admin:
        for slot, row in sorted(cast(dict[str, Mapping[str, object]], state.get("records") or {}).items()):
            subj = {"course": row.get("course"), "unit": row.get("unit")}
            if _subject_matches_scope(
                subj, course_id=effective_course, unit_id=unit_id, unit_to_course=unit_to_course,
            ):
                records[slot] = dict(row)

    # Filter legacy chat_questions through diary withdrawal closure (holds past day 180)
    filtered_questions: list[dict[str, object]] = []
    if include_questions:
        for q in chat_questions.read_questions(state_dir, today=day):
            if _question_withdrawn(q, withdrawn_ids, closed_slots, withdrawn_texts):
                continue
            filtered_questions.append(dict(q))

    pause_obj = cast(Mapping[str, object], state.get("pause") or {})
    paused = bool(pause_obj.get("paused"))
    capture_gen = int(cast(int, pause_obj.get("generation") or 0))
    has_scoped_facts = bool(
        stop or open_next or recent_attempts or open_difficulties
        or preferences or stage_progress or records or marks or filtered_questions
    )
    status = "ok" if has_scoped_facts else "absent"
    startup = _render_startup_block(
        status=status,
        paused=paused,
        stop=stop,
        open_next=open_next,
        recent_attempts=recent_attempts,
        open_difficulties=open_difficulties,
        preferences=preferences,
    )
    brief_lines = [ln for ln in startup.splitlines()[1:]] if startup.startswith("Learner memory") else (
        [startup] if startup else []
    )
    return {
        "schema_version": 1,
        "status": status,
        "paused": paused,
        "capture_gen": capture_gen,
        "head_seq": int(cast(int, state.get("head_seq") or 0)),
        "scope": {
            "course_id": effective_course,
            "unit_id": unit_id,
            "include_admin": include_admin,
        },
        "stop": stop,
        "open_next": open_next,
        "recent_attempts": recent_attempts,
        "open_difficulties": open_difficulties,
        "preferences": preferences,
        "stage_progress": stage_progress,
        "records": records,
        "understood_marks": marks,
        "recent_questions": filtered_questions[:10],
        "startup_block": startup,
        "brief_lines": brief_lines,
    }
