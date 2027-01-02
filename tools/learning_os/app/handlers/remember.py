"""Private learner memory in one command: ``los remember`` (`learner.remember`).

One action per call, for Claude Code, Codex and a plain terminal:

- ``--show`` what is known inside a course or lecture,
- ``--kind`` or ``--batch-json`` note what happened,
- ``--withdraw`` take one saved item back for good,
- ``--pause`` / ``--resume`` stop or restart noting,
- ``--reconcile`` / ``--recover`` settle an interrupted write.

Nothing here touches Git, a canonical record or the projection. What an agent
notes on its own stops while noting is paused; ``--asked`` marks a save the
learner asked for himself.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import secrets
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NoReturn, cast

from learning_os.app.context import OpContext
from learning_os.app.learner_memory import (
    DEFAULT_ATTEMPT_LIMIT,
    course_of_lecture,
    is_course,
    read_learner_memory,
)
from learning_os.app.proposal import Result
from learning_os.app.registry import OperationEffects, register
from learning_os.domain.failures import WriteRefused
from learning_os.domain.learner_state import (
    BASIS_VALUES,
    DIARY_SCHEMA_VERSION,
    HOW_VALUES,
    LearnerStateError,
    compute_intent_sha256,
    normalize_how,
    validate_diary_event,
)
from learning_os.store import observations
from learning_os.store.diary import (
    DiaryBehindError,
    DiaryConflictError,
    DiaryCorruptError,
    DiaryError,
    DiaryStore,
    DiaryUncertainError,
)

#: All three are set on the host side (`study_launch.py --course`), where the agent cannot change them.
SCOPE_COURSE_ENV = "LOS_STUDY_SCOPE_COURSE"
ALLOW_ADMIN_ENV = "LOS_STUDY_ALLOW_ADMIN"
BROKER_ENV = "LOS_BROKER_PROFILE"

NOTED_KINDS = ("step", "went", "stuck", "next", "wants", "record")
_SUBJECT_FIELDS = ("course", "unit", "stage", "exercise", "source")
_TEXT_FIELDS = (
    "text", "label", "attempt", "outcome", "status", "topic", "field", "value",
    "corrects_attempt", "verified_by",
)
_ITEM_FIELDS = frozenset({
    "kind", "basis", "how", "on", "source_error", "subject", *_SUBJECT_FIELDS, *_TEXT_FIELDS,
})


def _refuse(message: str, site: str, *, exit_code: int = 2, cause: BaseException | None = None) -> NoReturn:
    raise WriteRefused(
        message, site=f"learner.remember.{site}", prefixed=True, exit_code=exit_code,
    ) from cause


def _word(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _in_scope(course: str | None, *, admin: bool) -> str | None:
    """Keep a study session inside the course it was started for (M2-R07)."""
    pinned = _word(os.environ.get(SCOPE_COURSE_ENV))
    if pinned is not None and course not in (None, pinned):
        _refuse(f"this session belongs to the course {pinned}, not {course}", "out-of-scope")
    if admin and (pinned or os.environ.get(BROKER_ENV)) and os.environ.get(ALLOW_ADMIN_ENV) != "1":
        _refuse("administrative records are closed in a study session", "out-of-scope")
    return pinned or course


def _event_id(op_id: str, index: int) -> str:
    return f"ev-{hashlib.sha256(f'{op_id}\0{index}'.encode()).hexdigest()[:16]}"


def _activity_day(value: object, today: _dt.date) -> str:
    raw = _word(value)
    if raw is None:
        return today.isoformat()
    try:
        day = _dt.date.fromisoformat(raw)
    except ValueError as exc:
        _refuse(f"--on needs a date like 2027-01-31, not {raw!r}", "bad-request", cause=exc)
    if day > today:
        _refuse(f"--on {raw} lies in the future", "bad-request")
    return day.isoformat()


def _place(
    root: Path, course: str | None, unit: str | None, *, kind: str,
) -> tuple[str | None, str | None]:
    """A note under a mistyped lecture would never be found again, so it is refused."""
    if unit is not None:
        home = course_of_lecture(root, unit)
        if home is None:
            _refuse(f"no lecture has the ID {unit}; `inspect \"NAME\"` shows it", "bad-request")
        _in_scope(home, admin=kind == "record")
        if course is not None and course != home:
            _refuse(f"{unit} belongs to {home}, not to {course}", "bad-request")
        return home, unit
    if course is None:
        if kind != "wants":
            _refuse("say where: --unit LECTURE-ID, or --course COURSE-ID", "bad-request")
    elif not is_course(root, course):
        _refuse(f"no course has the ID {course}; `inspect \"NAME\"` shows it", "bad-request")
    return course, None


def _build_event(
    root: Path,
    item: Mapping[str, object],
    *,
    op_id: str,
    index: int,
    course: str | None,
    unit: str | None,
    today: _dt.date,
) -> dict[str, object]:
    """One noted event. Core gives the id, the day and the scope; the caller the facts."""
    nested = item.get("subject")
    flat: dict[str, object] = {**(dict(nested) if isinstance(nested, Mapping) else {}), **item}
    unknown = sorted(set(flat) - _ITEM_FIELDS)
    if unknown:
        _refuse(f"unknown field(s) {', '.join(unknown)}; use {', '.join(sorted(_ITEM_FIELDS))}", "bad-request")
    kind = _word(flat.get("kind"))
    if kind not in NOTED_KINDS:
        _refuse(f"kind {kind!r} is none of {', '.join(NOTED_KINDS)}", "bad-request")
    basis = _word(flat.get("basis")) or "said"
    if basis not in BASIS_VALUES:
        _refuse(f"basis {basis!r} is none of {', '.join(sorted(BASIS_VALUES))}", "bad-request")
    ev_course = _in_scope(_word(flat.get("course")) or course, admin=kind == "record")
    ev_course, ev_unit = _place(root, ev_course, _word(flat.get("unit")) or unit, kind=kind)
    subject: dict[str, object] = {
        key: value for key, value in (
            ("course", ev_course), ("unit", ev_unit),
            *((key, _word(flat.get(key))) for key in ("stage", "exercise", "source")),
        ) if value
    }
    event: dict[str, object] = {
        "id": _event_id(op_id, index),
        "kind": kind,
        "subject": subject,
        "basis": basis,
        "at": _activity_day(flat.get("on"), today),
        # A correction or an exam date never moves the place where he stopped.
        "activity": kind in ("step", "went", "stuck") and _word(flat.get("corrects_attempt")) is None,
    }
    for key in _TEXT_FIELDS:
        value = _word(flat.get(key))
        if value is not None:
            event[key] = value
    how = _word(flat.get("how"))
    if how is not None:
        if how not in HOW_VALUES:
            _refuse(f"how {how!r} is none of alone, helped, self-reported", "bad-request")
        event["how"] = normalize_how(how)
    if flat.get("source_error") is True:
        event["source_error"] = True
    try:
        validate_diary_event(event)
    except LearnerStateError as exc:
        _refuse(str(exc), "bad-request", cause=exc)
    return event


def _items(req: Mapping[str, object]) -> list[Mapping[str, object]]:
    if req.get("batch_json") is None:
        return [{key: value for key, value in req.items() if key in _ITEM_FIELDS and value is not None}]
    try:
        parsed: object = json.loads(str(req["batch_json"]))
    except ValueError as exc:
        _refuse(f"--batch-json is not valid JSON: {exc}", "bad-request", cause=exc)
    rows = parsed.get("events") if isinstance(parsed, dict) else parsed
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        _refuse('--batch-json needs a list of objects, or {"events": [...]}', "bad-request")
    return cast("list[Mapping[str, object]]", rows)


def _saved_event(batches: Sequence[Mapping[str, object]], target: str) -> Mapping[str, object] | None:
    """The saved item with this id; a try may also be named by its attempt id."""
    for batch in reversed(batches):
        for event in cast("list[Mapping[str, object]]", batch.get("events") or []):
            if event.get("kind") not in ("undo", "pause", "field", "row") and target in (event.get("id"), event.get("attempt")):
                return event
    return None


def _require_saved(batches: Sequence[Mapping[str, object]], target: str) -> Mapping[str, object]:
    event = _saved_event(batches, target)
    if event is None:
        _refuse(f"nothing saved has the id {target}; `remember --show` lists the ids", "unknown-item")
    subject = cast("Mapping[str, object]", event.get("subject") or {})
    _in_scope(_word(subject.get("course")), admin=event.get("kind") == "record")
    return event


@register(
    "learner.remember",
    kind="tool",
    lock="none",
    effects=OperationEffects.DERIVED_WRITE,
)
def learner_remember(ctx: OpContext, req: dict[str, object]) -> Result:
    """Read, note, withdraw, pause or settle private learner memory."""
    store = DiaryStore(ctx.root)
    chosen = [
        name for name in ("show", "pause", "resume", "recover", "reconcile") if req.get(name) is True
    ] + [name for name in ("withdraw", "batch_json", "kind") if req.get(name) is not None]
    if len(chosen) > 1:
        _refuse(f"one action per call, not {', '.join(chosen)}", "bad-request")
    action = chosen[0] if chosen else "show"
    try:
        if action == "show":
            return _show(ctx, req)
        if action == "recover":
            return _recover(req, store)
        if action == "reconcile":
            return _reconcile(req, store)
        return _commit(ctx, req, store)
    except DiaryConflictError as exc:
        _refuse(str(exc), "conflict", exit_code=3, cause=exc)
    except DiaryUncertainError as exc:
        _refuse(f"whether this was saved is unknown: {exc}", "uncertain", cause=exc)
    except (DiaryCorruptError, DiaryBehindError) as exc:
        _refuse(
            f"his private notes cannot be used: {exc}. Restore the verified current diary and mark together",
            "unreadable", cause=exc,
        )
    except DiaryError as exc:
        _refuse(f"his private notes cannot be used: {exc}", "unreadable", cause=exc)


def _reply(action: str, **fields: object) -> dict[str, object]:
    return {"schema_version": 1, "contract": "learner-remember-v1", "action": action, **fields}


def _show(ctx: OpContext, req: Mapping[str, object]) -> Result:
    admin = req.get("include_admin") is True
    course, unit = _in_scope(_word(req.get("course")), admin=admin), _word(req.get("unit"))
    if unit is not None:
        course, unit = _place(ctx.root, course, unit, kind="show")
    limit = req.get("limit")
    memory = read_learner_memory(
        ctx.root,
        course_id=course,
        unit_id=unit,
        include_admin=admin,
        attempt_limit=limit if isinstance(limit, int) and limit > 0 else DEFAULT_ATTEMPT_LIMIT,
    )
    # The questions he asked are `resume`'s; its lines repeat what stands here with ids.
    for key in ("recent_questions", "startup_block", "brief_lines"):
        memory.pop(key)
    return Result(_reply("show", memory=memory))


def _recover(req: Mapping[str, object], store: DiaryStore) -> Result:
    accept = req.get("accept") is True
    if accept and os.environ.get(BROKER_ENV):
        _refuse("only he gives up damaged or missing notes, in his own terminal", "out-of-scope")
    report = store.recover(accept=accept)
    return Result(_reply(
        "recover", status=report.status, recovered_batches=report.recovered_batches,
        quarantined_files=list(report.quarantined_files), detail=report.detail,
    ), private_writes=True)


def _reconcile(req: Mapping[str, object], store: DiaryStore) -> Result:
    op_id = _word(req.get("idempotency_key"))
    if op_id is None:
        _refuse("--reconcile needs the --idempotency-key of the interrupted save", "bad-request")
    return Result(_reply("reconcile", reconcile=store.reconcile(op_id)), private_writes=True)


def _commit(ctx: OpContext, req: Mapping[str, object], store: DiaryStore) -> Result:
    today = observations.today()
    op_id = _word(req.get("idempotency_key")) or f"op-{today:%Y%m%d}-{secrets.token_hex(8)}"
    course, unit = _in_scope(_word(req.get("course")), admin=False), _word(req.get("unit"))
    base: dict[str, object] = {"id": _event_id(op_id, 0), "basis": "said", "at": today.isoformat(), "activity": False}
    target = _word(req.get("withdraw"))
    pausing = req.get("pause") is True or req.get("resume") is True
    said: str | None = None
    events: list[dict[str, object]] = []

    def prepare(batches: Sequence[Mapping[str, object]], generation: int) -> Mapping[str, object]:
        nonlocal events, said, today
        prior = next((b for b in batches if b["op_id"] == op_id), None)
        if prior:
            original = cast("list[Mapping[str, object]]", prior["events"])[0].get("at")
            if isinstance(original, str):
                today = _dt.date.fromisoformat(original[:10])
                base["at"] = today.isoformat()
        if pausing:
            events = [{**base, "kind": "pause", "paused": req.get("pause") is True, "generation": generation + 1}]
        elif req.get("withdraw") is not None:
            if target is None:
                _refuse("--withdraw needs the id of a saved item", "bad-request")
            event = _require_saved(batches, target)
            said = str(event.get("text") or event.get("label") or event.get("kind"))
            events = [{**base, "kind": "undo", "target_id": str(event["id"])}]
        else:
            events = [
                _build_event(ctx.root, item, op_id=op_id, index=index, course=course, unit=unit, today=today)
                for index, item in enumerate(_items(req))
            ]
            fresh: dict[str, Mapping[str, object]] = {}
            for event in events:
                corrected = event.get("corrects_attempt")
                if isinstance(corrected, str):
                    old = fresh.get(corrected) or _require_saved(batches, corrected)
                    subject = cast("Mapping[str, object]", old.get("subject") or {})
                    here = cast("Mapping[str, object]", event.get("subject") or {})
                    if (old.get("kind") != "went" or old.get("corrects_attempt")
                            or event.get("kind") != "went"
                            or any(subject.get(k) != here.get(k) for k in ("course", "unit"))):
                        _refuse("correction needs a try in the same lecture", "bad-request")
                if event.get("attempt"):
                    fresh[str(event["attempt"])] = event
        asked = pausing or target is not None or req.get("asked") is True
        return {
            "v": DIARY_SCHEMA_VERSION,
            "op_id": op_id,
            "intent_sha256": compute_intent_sha256(
                owner="learner",
                action="learner.remember",
                scope={"course": course, "unit": unit},
                # A pause counts itself up. A repeat of the same one is still the same wish.
                payload={"events": [{k: v for k, v in e.items() if k != "generation"} for e in events]},
                preconditions={},
            ),
            "source": str(ctx.channel or "cli"),
            "auto_capture": not asked,
            "capture_gen": generation,
            "expected_versions": {},
            "events": events,
        }

    disposition = store.commit_batch(prepare)
    reply = _reply(
        "commit", status=disposition.status, idempotency_key=disposition.op_id,
        replayed=disposition.replayed, current_state=disposition.current_state,
        event_ids=[str(event["id"]) for event in events],
    )
    if said is not None and not disposition.replayed:
        reply["withdrawn"] = said
    return Result(reply, private_writes=True)
