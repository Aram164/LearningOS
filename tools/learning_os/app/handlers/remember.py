"""Scoped private learner-memory command: ``los remember`` (`learner.remember`).

Provides one unified, fast, private action for Claude Code, Codex, terminal
agents, and Obsidian UI controls without canonical validation, canonical
projections, or Git writes:

- Record structured learner-memory events (``step``, ``went``, ``stuck``,
  ``next``, ``wants``, ``record``) or atomic JSON batches via ``DiaryStore``.
- Withdraw prior events/intentions durably (``--withdraw``).
- Pause or resume automatic capture (``--pause`` / ``--resume``).
- Query scoped memory state (``--show``) with strict course/unit/admin fencing.
- Reconcile uncertain operations by ``--op-id --reconcile`` or run
  non-destructive recovery (``--recover [--quarantine]``).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from collections.abc import Mapping
from typing import cast

from learning_os.app.context import OpContext
from learning_os.app.learner_memory import read_learner_memory
from learning_os.app.proposal import Result
from learning_os.app.registry import OperationEffects, register
from learning_os.domain.failures import WriteRefused
from learning_os.domain.learner_state import (
    BASIS_VALUES,
    DIARY_SCHEMA_VERSION,
    EVENT_KINDS,
    HOW_VALUES,
    compute_intent_sha256,
)
from learning_os.store import observations
from learning_os.store.diary import (
    DiaryConflictError,
    DiaryCorruptError,
    DiaryError,
    DiaryStore,
    DiaryUncertainError,
)

SCOPE_COURSE_ENV = "LOS_STUDY_SCOPE_COURSE"
SCOPE_UNIT_ENV = "LOS_STUDY_SCOPE_UNIT"
ALLOW_ADMIN_ENV = "LOS_STUDY_ALLOW_ADMIN"


def _parse_json_object_or_list(raw: str, label: str) -> object:
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise WriteRefused(
            f"{label} must be valid JSON: {exc}",
            site="learner.remember.bad-json",
            prefixed=True,
            exit_code=2,
        ) from exc


def _enforce_broker_scope(
    *,
    requested_course: str | None,
    requested_unit: str | None,
    include_admin: bool,
    is_admin_write: bool,
) -> tuple[str | None, str | None]:
    """Enforce session scope pins supplied by the study broker (M2-R07)."""
    pinned_course = os.environ.get(SCOPE_COURSE_ENV, "").strip() or None
    pinned_unit = os.environ.get(SCOPE_UNIT_ENV, "").strip() or None
    allow_admin = os.environ.get(ALLOW_ADMIN_ENV, "").strip() == "1"

    if pinned_course is not None:
        if requested_course is not None and requested_course != pinned_course:
            raise WriteRefused(
                f"cross-course access refused: session is scoped to {pinned_course}, "
                f"not {requested_course}",
                site="learner.remember.out-of-scope",
                prefixed=True,
                exit_code=2,
            )
        effective_course: str | None = pinned_course
    else:
        effective_course = requested_course

    if pinned_unit is not None:
        if requested_unit is not None and requested_unit != pinned_unit:
            raise WriteRefused(
                f"cross-unit access refused: session is scoped to {pinned_unit}, "
                f"not {requested_unit}",
                site="learner.remember.out-of-scope",
                prefixed=True,
                exit_code=2,
            )
        effective_unit: str | None = pinned_unit
    else:
        effective_unit = requested_unit

    if (include_admin or is_admin_write) and (pinned_course is not None or pinned_unit is not None):
        if not allow_admin:
            raise WriteRefused(
                "administrative records require an explicit authorized administrative scope",
                site="learner.remember.admin-scope-refused",
                prefixed=True,
                exit_code=2,
            )

    return effective_course, effective_unit


def _deterministic_event_id(op_id: str, index: int) -> str:
    digest = hashlib.sha256(f"{op_id}\0{index}".encode()).hexdigest()[:16]
    return f"ev-{digest}"


def _build_single_event(
    req: Mapping[str, object],
    *,
    op_id: str,
    course_id: str | None,
    unit_id: str | None,
    today_iso: str,
) -> dict[str, object]:
    kind = str(req.get("kind") or "")
    if kind not in EVENT_KINDS or kind in ("undo", "pause"):
        raise WriteRefused(
            f"unsupported --kind {kind!r}; use one of step, went, stuck, next, wants, record "
            "(or --withdraw / --pause / --resume)",
            site="learner.remember.bad-kind",
            prefixed=True,
            exit_code=2,
        )
    subject: dict[str, object] = {}
    if course_id:
        subject["course"] = course_id
    if unit_id:
        subject["unit"] = unit_id
    for key in ("stage", "exercise", "source"):
        val = req.get(key)
        if isinstance(val, str) and val.strip():
            subject[key] = val.strip()

    basis = str(req.get("basis") or "said").strip()
    if basis not in BASIS_VALUES:
        raise WriteRefused(
            f"invalid --basis {basis!r}; choose from {', '.join(sorted(BASIS_VALUES))}",
            site="learner.remember.bad-basis",
            prefixed=True,
            exit_code=2,
        )
    ev: dict[str, object] = {
        "id": _deterministic_event_id(op_id, 0),
        "kind": kind,
        "subject": subject,
        "basis": basis,
        "at": today_iso,
        "activity": kind in ("step", "went", "stuck"),
    }
    if req.get("text") is not None:
        ev["text"] = str(req["text"]).strip()
    if req.get("label") is not None:
        ev["label"] = str(req["label"]).strip()
    if req.get("attempt") is not None:
        ev["attempt"] = str(req["attempt"]).strip()
    if req.get("how") is not None:
        how = str(req["how"]).strip()
        if how not in HOW_VALUES:
            raise WriteRefused(
                f"invalid --how {how!r}; choose from {', '.join(sorted(HOW_VALUES))}",
                site="learner.remember.bad-how",
                prefixed=True,
                exit_code=2,
            )
        ev["how"] = how
    if req.get("outcome") is not None:
        ev["outcome"] = str(req["outcome"]).strip()
    if req.get("status") is not None:
        ev["status"] = str(req["status"]).strip()
    if req.get("topic") is not None:
        ev["topic"] = str(req["topic"]).strip()
    if req.get("field") is not None:
        ev["field"] = str(req["field"]).strip()
    if req.get("value") is not None:
        ev["value"] = str(req["value"]).strip()
    if req.get("corrects_attempt") is not None:
        ev["corrects_attempt"] = str(req["corrects_attempt"]).strip()
        ev["activity"] = False
    if req.get("verified_by") is not None:
        ev["verified_by"] = str(req["verified_by"]).strip()
    if req.get("source_error") is True:
        ev["source_error"] = True
    if kind == "record":
        ev["activity"] = False
    return ev


@register(
    "learner.remember",
    kind="tool",
    lock="none",
    effects=OperationEffects.DERIVED_WRITE,
)
def learner_remember(ctx: OpContext, req: dict[str, object]) -> Result:
    """Scoped private learner memory read/write/control via DiaryStore."""
    root = ctx.root
    store = DiaryStore(root)

    show = req.get("show") is True
    pause = req.get("pause") is True
    resume_flag = req.get("resume") is True
    withdraw = req.get("withdraw")
    recover = req.get("recover") is True
    reconcile = req.get("reconcile") is True
    batch_json = req.get("batch_json")
    kind = req.get("kind")

    actions = sum(
        bool(flag)
        for flag in (show, pause, resume_flag, withdraw is not None, recover, reconcile, batch_json is not None, kind is not None)
    )
    if actions == 0:
        show = True
    elif actions > 1:
        raise WriteRefused(
            "choose exactly one action: --show, --kind, --batch-json, --withdraw, "
            "--pause, --resume, --reconcile, or --recover",
            site="learner.remember.bad-action",
            prefixed=True,
            exit_code=2,
        )

    req_course = str(req["course"]).strip() if isinstance(req.get("course"), str) and str(req["course"]).strip() else None
    req_unit = str(req["unit"]).strip() if isinstance(req.get("unit"), str) and str(req["unit"]).strip() else None
    include_admin = req.get("include_admin") is True
    is_admin_write = kind == "record"

    if recover:
        quarantine = req.get("quarantine") is True
        try:
            report = store.recover(quarantine_corrupt_log=quarantine)
        except (DiaryCorruptError, DiaryError) as exc:
            raise WriteRefused(
                f"diary recovery refused: {exc}",
                site="learner.remember.recover-failed",
                prefixed=True,
                exit_code=2,
            ) from exc
        return Result({
            "schema_version": 1,
            "contract": "learner-remember-v1",
            "action": "recover",
            "status": report.status,
            "recovered_batches": report.recovered_batches,
            "quarantined_files": list(report.quarantined_files),
            "detail": report.detail,
        }, private_writes=True)

    course_id, unit_id = _enforce_broker_scope(
        requested_course=req_course,
        requested_unit=req_unit,
        include_admin=include_admin,
        is_admin_write=is_admin_write,
    )

    if show:
        repo = None
        if unit_id is not None and course_id is None:
            repo = ctx.repo()
        mem = read_learner_memory(
            root,
            repo,
            course_id=course_id,
            unit_id=unit_id,
            include_admin=include_admin,
            include_questions=True,
        )
        return Result({
            "schema_version": 1,
            "contract": "learner-remember-v1",
            "action": "show",
            "memory": mem,
        })

    if reconcile:
        op_id_raw = req.get("op_id")
        intent_raw = req.get("intent_sha256")
        if not isinstance(op_id_raw, str) or not op_id_raw.strip():
            raise WriteRefused(
                "--reconcile requires --op-id",
                site="learner.remember.bad-reconcile",
                prefixed=True,
                exit_code=2,
            )
        try:
            rec = store.reconcile(
                op_id_raw.strip(),
                str(intent_raw).strip() if isinstance(intent_raw, str) and intent_raw.strip() else None,
            )
        except (DiaryConflictError, DiaryCorruptError, DiaryError) as exc:
            raise WriteRefused(
                f"reconcile failed: {exc}",
                site="learner.remember.reconcile-failed",
                prefixed=True,
                exit_code=2,
            ) from exc
        return Result({
            "schema_version": 1,
            "contract": "learner-remember-v1",
            "action": "reconcile",
            "reconcile": rec,
        }, private_writes=True)

    op_id_val = req.get("op_id")
    op_id = (
        str(op_id_val).strip()
        if isinstance(op_id_val, str) and str(op_id_val).strip()
        else f"op-{observations.today().strftime('%Y%m%d')}-{secrets.token_hex(8)}"
    )
    today_iso = observations.today().isoformat()
    source = str(req.get("source_surface") or ctx.channel or "cli")
    auto_capture = req.get("auto_capture") is True
    capture_gen_raw = req.get("capture_gen")
    capture_gen = int(capture_gen_raw) if isinstance(capture_gen_raw, int) and not isinstance(capture_gen_raw, bool) else 0

    events: list[dict[str, object]] = []
    if pause or resume_flag:
        try:
            cur_state = store.read_state() if store.exists() else {"pause": {"generation": 0}}
        except (DiaryCorruptError, DiaryError) as exc:
            raise WriteRefused(
                f"cannot change pause state while diary is corrupt: {exc}",
                site="learner.remember.corrupt",
                prefixed=True,
                exit_code=2,
            ) from exc
        pause_info = cast(Mapping[str, object], cur_state.get("pause") or {})
        next_gen = int(cast(int, pause_info.get("generation") or 0)) + 1
        events.append({
            "id": _deterministic_event_id(op_id, 0),
            "kind": "pause",
            "paused": pause,
            "generation": next_gen,
            "basis": "said",
            "at": today_iso,
            "activity": False,
        })
    elif withdraw is not None:
        target = str(withdraw).strip()
        if not target:
            raise WriteRefused(
                "--withdraw requires a non-empty target event ID",
                site="learner.remember.bad-withdraw",
                prefixed=True,
                exit_code=2,
            )
        events.append({
            "id": _deterministic_event_id(op_id, 0),
            "kind": "undo",
            "target_id": target,
            "basis": "said",
            "at": today_iso,
            "activity": False,
        })
    elif batch_json is not None:
        parsed = _parse_json_object_or_list(str(batch_json), "--batch-json")
        if isinstance(parsed, dict) and isinstance(parsed.get("events"), list):
            raw_list = parsed["events"]
        elif isinstance(parsed, list):
            raw_list = parsed
        else:
            raise WriteRefused(
                "--batch-json must be a JSON array of events or {\"events\": [...]}",
                site="learner.remember.bad-batch",
                prefixed=True,
                exit_code=2,
            )
        for idx, item in enumerate(raw_list):
            if not isinstance(item, dict):
                raise WriteRefused(
                    f"batch event {idx} must be a JSON object",
                    site="learner.remember.bad-batch",
                    prefixed=True,
                    exit_code=2,
                )
            ev = dict(item)
            ev.setdefault("id", _deterministic_event_id(op_id, idx))
            ev.setdefault("at", today_iso)
            raw_subj = ev.get("subject")
            subj: dict[str, object] = dict(raw_subj) if isinstance(raw_subj, Mapping) else {}
            ev_course = str(subj.get("course") or "") or None
            ev_unit = str(subj.get("unit") or "") or None
            eff_c, eff_u = _enforce_broker_scope(
                requested_course=ev_course or course_id,
                requested_unit=ev_unit or unit_id,
                include_admin=False,
                is_admin_write=ev.get("kind") == "record",
            )
            if eff_c:
                subj["course"] = eff_c
            if eff_u:
                subj["unit"] = eff_u
            ev["subject"] = subj
            events.append(ev)
    else:
        events.append(_build_single_event(
            req, op_id=op_id, course_id=course_id, unit_id=unit_id, today_iso=today_iso,
        ))

    intent = compute_intent_sha256(
        owner=source,
        action="learner.remember",
        scope={"course": course_id, "unit": unit_id},
        payload={"events": events},
        preconditions={},
    )
    batch: dict[str, object] = {
        "v": DIARY_SCHEMA_VERSION,
        "op_id": op_id,
        "intent_sha256": intent,
        "source": source,
        "auto_capture": auto_capture,
        "capture_gen": capture_gen,
        "expected_versions": {},
        "events": events,
    }
    try:
        disp = store.commit_batch(batch)
    except DiaryConflictError as exc:
        raise WriteRefused(
            str(exc),
            site="learner.remember.conflict",
            prefixed=True,
            exit_code=3,
        ) from exc
    except DiaryUncertainError as exc:
        raise WriteRefused(
            f"uncertain write outcome (reconcile with --reconcile --op-id {op_id}): {exc}",
            site="learner.remember.uncertain",
            prefixed=True,
            exit_code=2,
        ) from exc
    except (DiaryCorruptError, DiaryError) as exc:
        raise WriteRefused(
            f"diary write refused: {exc}",
            site="learner.remember.failed",
            prefixed=True,
            exit_code=2,
        ) from exc

    return Result({
        "schema_version": 1,
        "contract": "learner-remember-v1",
        "action": "commit",
        "status": disp.status,
        "op_id": disp.op_id,
        "intent_sha256": intent,
        "seq": disp.seq,
        "replayed": disp.replayed,
        "current_state": disp.current_state,
        "event_ids": [str(ev["id"]) for ev in events],
    }, private_writes=True)
