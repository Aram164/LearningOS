"""Pure domain model, validation, and deterministic reducer for private learner memory.

Owns the versioned diary batch/event contract (Milestone 2, M2-R01..R05, M2-R11..R12):
- Stable exercise identity (canonical IDs preferred; unresolved local labels scoped
  to source+unit and never merged across sheets without explicit disambiguation).
- Independent attempts and non-promoting corrections.
- Epistemic provenance (`basis`, `how`, `source_error`) with zero automatic mastery
  promotion from agent explanations, self-reports, or assisted hints.
- Slot revision tracking including closed revisions so withdrawn items stay closed
  forever without reviving superseded predecessors.
- Stopping-point derivation strictly from eligible learner study activity.
- Truthful idempotent replay status without exposing suppressed content.
- Restore freshness verification against a trusted closure watermark.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast

DIARY_SCHEMA_VERSION = 1

EVENT_KINDS: frozenset[str] = frozenset({
    "went",
    "step",
    "stuck",
    "next",
    "wants",
    "record",
    "undo",
    "pause",
})

BASIS_VALUES: frozenset[str] = frozenset({
    "said",
    "seen",
    "checked",
    "inferred",
})

HOW_VALUES: frozenset[str] = frozenset({
    "alone",
    "helped",
    "wrong",
    "stuck",
    "self_reported",
    "self-reported",
})

STEP_STATUS_VALUES: frozenset[str] = frozenset({
    "pending",
    "active",
    "paused",
    "complete",
    "skipped",
    "revisit",
})

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,160}$")


class LearnerStateError(ValueError):
    """Raised when a diary batch, event, or watermark violates domain invariants."""


def canonical_diary_bytes(value: object) -> bytes:
    """Deterministic compact UTF-8 JSON bytes rejecting NaN/Infinity."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def compute_intent_sha256(
    *,
    owner: str,
    action: str,
    scope: Mapping[str, object],
    payload: Mapping[str, object],
    preconditions: Mapping[str, object],
) -> str:
    """Versioned canonical intent digest bound before first dispatch (M2-R12)."""
    doc: dict[str, object] = {
        "v": DIARY_SCHEMA_VERSION,
        "owner": owner,
        "action": action,
        "scope": dict(scope),
        "payload": dict(payload),
        "preconditions": dict(preconditions),
    }
    return hashlib.sha256(canonical_diary_bytes(doc)).hexdigest()


def normalize_local_label(label: str) -> str:
    """Normalize an unresolved exercise label without collapsing distinct sources."""
    return " ".join(label.strip().lower().split())


def exercise_identity_key(
    subject: Mapping[str, object],
    label: str = "",
) -> tuple[str, bool]:
    """Return ``(scoped_key, is_resolved)`` for an exercise reference (M2-R03).

    Prefers canonical ``exercise`` ID scoped to ``course``. When absent, scopes
    the normalized local ``label`` to ``source`` + ``unit`` and marks identity
    unresolved so bare ``"3a"`` on Sheet 1 never merges with ``"3a"`` on Sheet 2.
    """
    course = str(subject.get("course") or "").strip()
    ex_id = str(subject.get("exercise") or "").strip()
    if ex_id:
        return f"{course}:{ex_id}", True
    source = str(subject.get("source") or "").strip()
    unit = str(subject.get("unit") or "").strip()
    norm = normalize_local_label(label or str(subject.get("label") or ""))
    if not norm:
        norm = "unspecified"
    return f"unresolved:{course}:{source}:{unit}:{norm}", False


def slot_key_for_event(event: Mapping[str, object]) -> str | None:
    """Return the single-value slot key owned by ``event``, or ``None`` for append-only kinds."""
    kind = event.get("kind")
    subj_raw = event.get("subject")
    subj: Mapping[str, object] = subj_raw if isinstance(subj_raw, Mapping) else {}
    course = str(subj.get("course") or "")
    if kind == "next":
        unit = str(subj.get("unit") or "")
        return f"next:{course}:{unit}"
    if kind == "step":
        stage = str(subj.get("stage") or "")
        return f"step:{course}:{stage}"
    if kind == "stuck":
        unit = str(subj.get("unit") or "")
        topic = str(event.get("topic") or event.get("label") or event.get("id") or "general")
        return f"stuck:{course}:{unit}:{topic}"
    if kind == "wants":
        topic = str(event.get("topic") or "general")
        return f"wants:{course}:{topic}"
    if kind == "record":
        field = str(event.get("field") or "")
        return f"record:{course}:{field}"
    if kind == "pause":
        return "control:pause"
    return None


def validate_diary_event(event: Mapping[str, object]) -> None:
    """Validate one diary event dict against Milestone 2 invariants."""
    eid = event.get("id")
    if not isinstance(eid, str) or not _SAFE_ID_RE.match(eid):
        raise LearnerStateError(f"invalid event id: {eid!r}")
    kind = event.get("kind")
    if not isinstance(kind, str) or kind not in EVENT_KINDS:
        raise LearnerStateError(f"invalid event kind: {kind!r}")
    basis = event.get("basis")
    if not isinstance(basis, str) or basis not in BASIS_VALUES:
        raise LearnerStateError(f"invalid epistemic basis: {basis!r}")
    subj = event.get("subject")
    if subj is not None and not isinstance(subj, Mapping):
        raise LearnerStateError("event subject must be a mapping when present")
    if kind == "went":
        how = event.get("how")
        if how is not None and (not isinstance(how, str) or how not in HOW_VALUES):
            raise LearnerStateError(f"invalid went.how: {how!r}")
        if "corrects_attempt" in event and event["corrects_attempt"] is not None:
            if not isinstance(event["corrects_attempt"], str) or not event["corrects_attempt"]:
                raise LearnerStateError("corrects_attempt must be a non-empty string")
    elif kind == "step":
        status = event.get("status")
        if not isinstance(status, str) or status not in STEP_STATUS_VALUES:
            raise LearnerStateError(f"invalid step.status: {status!r}")
        if not isinstance(subj, Mapping) or not str(subj.get("stage") or "").strip():
            raise LearnerStateError("step event requires subject.stage")
    elif kind == "record":
        if not isinstance(event.get("field"), str) or not str(event["field"]).strip():
            raise LearnerStateError("record event requires field")
    elif kind == "undo":
        tid = event.get("target_id")
        tslot = event.get("target_slot")
        if not (isinstance(tid, str) and tid) and not (isinstance(tslot, str) and tslot):
            raise LearnerStateError("undo event requires target_id or target_slot")
    elif kind == "pause":
        if not isinstance(event.get("paused"), bool):
            raise LearnerStateError("pause event requires boolean paused")


def validate_diary_batch(batch: Mapping[str, object], *, require_seq: bool = False) -> None:
    """Validate one diary batch (pre-commit input or committed frame)."""
    if batch.get("v") != DIARY_SCHEMA_VERSION:
        raise LearnerStateError(f"unsupported diary schema version: {batch.get('v')!r}")
    op_id = batch.get("op_id")
    if not isinstance(op_id, str) or not _SAFE_ID_RE.match(op_id):
        raise LearnerStateError(f"invalid batch op_id: {op_id!r}")
    intent = batch.get("intent_sha256")
    if not isinstance(intent, str) or not _HEX64_RE.match(intent):
        raise LearnerStateError("batch intent_sha256 must be 64 lowercase hex chars")
    source = batch.get("source")
    if not isinstance(source, str) or not source.strip():
        raise LearnerStateError("batch source must be a non-empty string")
    if require_seq:
        seq = batch.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise LearnerStateError(f"committed batch requires positive int seq: {seq!r}")
    exp_vers = batch.get("expected_versions")
    if exp_vers is not None:
        if not isinstance(exp_vers, Mapping):
            raise LearnerStateError("expected_versions must be a mapping")
        for k, v in exp_vers.items():
            if not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise LearnerStateError(f"invalid expected_versions entry: {k!r}: {v!r}")
    events = batch.get("events")
    if not isinstance(events, list) or not events:
        raise LearnerStateError("batch must contain at least one event")
    seen_eids: set[str] = set()
    for item in events:
        if not isinstance(item, Mapping):
            raise LearnerStateError("each batch event must be a mapping")
        validate_diary_event(item)
        eid = str(item["id"])
        if eid in seen_eids:
            raise LearnerStateError(f"duplicate event id inside batch: {eid!r}")
        seen_eids.add(eid)


@dataclass(frozen=True)
class ReplayDisposition:
    """Truthful disposition returned on idempotent op_id replay (M2-R12)."""

    status: str
    replayed: bool
    op_id: str
    seq: int
    current_state: str  # "active" | "superseded" | "withdrawn"

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "replayed": self.replayed,
            "op_id": self.op_id,
            "seq": self.seq,
            "current_state": self.current_state,
        }


@dataclass(frozen=True)
class RestoreFreshness:
    """Outcome of comparing a restored diary against a trusted closure watermark (M2-R05)."""

    freshness: str  # "verified_current" | "stale" | "unknown"
    allow_personalization: bool
    allow_auto_capture: bool
    snapshot_max_seq: int
    watermark_max_seq: int | None
    missing_closures: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "freshness": self.freshness,
            "allow_personalization": self.allow_personalization,
            "allow_auto_capture": self.allow_auto_capture,
            "snapshot_max_seq": self.snapshot_max_seq,
            "watermark_max_seq": self.watermark_max_seq,
            "missing_closures": list(self.missing_closures),
            "reason": self.reason,
        }


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def reduce_diary_batches(
    batches: Sequence[Mapping[str, object]],
    *,
    scope_course: str | None = None,
    include_admin: bool = False,
) -> dict[str, object]:
    """Deterministically reduce committed batches into scoped current learner state.

    Orders strictly by ``(seq, event_ordinal)``, independent of wall clock.
    """
    sorted_batches = sorted(batches, key=lambda b: _as_int(b.get("seq")))
    events_by_id: dict[str, dict[str, object]] = {}
    slots: dict[str, dict[str, object]] = {}
    attempts: dict[str, list[dict[str, object]]] = {}
    attempt_by_id: dict[str, dict[str, object]] = {}
    withdrawn_ids: set[str] = set()
    pause_paused = False
    pause_gen = 0
    explicit_stops: list[tuple[int, int, dict[str, object]]] = []

    for batch in sorted_batches:
        seq = _as_int(batch.get("seq"))
        raw_events = batch.get("events")
        if not isinstance(raw_events, list):
            continue
        for ordinal, raw_ev in enumerate(raw_events):
            if not isinstance(raw_ev, Mapping):
                continue
            ev: dict[str, object] = dict(raw_ev)
            ev["_seq"] = seq
            ev["_ord"] = ordinal
            eid = str(ev["id"])
            kind = str(ev["kind"])
            events_by_id[eid] = ev

            if kind == "pause":
                req_gen = _as_int(ev.get("generation"), pause_gen + 1)
                pause_gen = max(pause_gen + 1, req_gen)
                pause_paused = bool(ev.get("paused", True))
                prev_rev = _as_int(slots.get("control:pause", {}).get("rev"))
                slots["control:pause"] = {
                    "rev": prev_rev + 1,
                    "closed": False,
                    "event": ev,
                    "seq": seq,
                }
                continue

            if kind == "undo":
                target_id = ev.get("target_id")
                target_slot = ev.get("target_slot")
                if isinstance(target_id, str) and target_id:
                    withdrawn_ids.add(target_id)
                    orig = events_by_id.get(target_id)
                    if orig is not None:
                        sk = slot_key_for_event(orig)
                        if sk is not None and sk in slots:
                            cur = slots[sk]
                            cur_ev = cur.get("event")
                            if (
                                not bool(cur.get("closed"))
                                and isinstance(cur_ev, Mapping)
                                and str(cur_ev.get("id")) == target_id
                            ):
                                slots[sk] = {
                                    "rev": _as_int(cur.get("rev")) + 1,
                                    "closed": True,
                                    "event": None,
                                    "closed_by": eid,
                                    "seq": seq,
                                }
                    if target_id in attempt_by_id:
                        attempt_by_id[target_id]["_withdrawn"] = True
                if isinstance(target_slot, str) and target_slot:
                    prev_rev = _as_int(slots.get(target_slot, {}).get("rev"))
                    slots[target_slot] = {
                        "rev": prev_rev + 1,
                        "closed": True,
                        "event": None,
                        "closed_by": eid,
                        "seq": seq,
                    }
                continue

            if kind == "went":
                subj_raw = ev.get("subject")
                subj: Mapping[str, object] = subj_raw if isinstance(subj_raw, Mapping) else {}
                course = str(subj.get("course") or "")
                unit = str(subj.get("unit") or "")
                stage = str(subj.get("stage") or "")
                label = str(ev.get("label") or "")
                ex_key, is_resolved = exercise_identity_key(subj, label)

                corrects = ev.get("corrects_attempt")
                if isinstance(corrects, str) and corrects in attempt_by_id:
                    tgt = attempt_by_id[corrects]
                    tgt["correction"] = {
                        "event_id": eid,
                        "text": str(ev.get("text") or ""),
                        "basis": str(ev["basis"]),
                        "verified_by": str(ev.get("verified_by") or "unresolved"),
                        "source_error": bool(ev.get("source_error", False)),
                    }
                    continue

                att_id = str(ev.get("attempt") or eid)
                att: dict[str, object] = {
                    "event_id": eid,
                    "attempt_id": att_id,
                    "course": course,
                    "unit": unit,
                    "stage": stage,
                    "exercise_key": ex_key,
                    "exercise_resolved": is_resolved,
                    "exercise": str(subj.get("exercise") or ""),
                    "source": str(subj.get("source") or ""),
                    "label": label,
                    "how": str(ev.get("how") or "alone"),
                    "basis": str(ev["basis"]),
                    "outcome": str(ev.get("outcome") or ""),
                    "verified_by": str(ev.get("verified_by") or ""),
                    "source_error": bool(ev.get("source_error", False)),
                    "activity": bool(ev.get("activity", True)),
                    "at": str(ev.get("at") or ""),
                    "text": str(ev.get("text") or ""),
                    "seq": seq,
                    "ord": ordinal,
                    "_withdrawn": False,
                }
                attempts.setdefault(ex_key, []).append(att)
                attempt_by_id[att_id] = att
                attempt_by_id[eid] = att
                if bool(ev.get("explicit_stop", False)) and bool(att["activity"]):
                    explicit_stops.append((seq, ordinal, att))
                continue

            sk = slot_key_for_event(ev)
            if sk is not None:
                prev_rev = _as_int(slots.get(sk, {}).get("rev"))
                if kind == "next" and not str(ev.get("text") or "").strip():
                    slots[sk] = {
                        "rev": prev_rev + 1,
                        "closed": True,
                        "event": None,
                        "closed_by": eid,
                        "seq": seq,
                    }
                else:
                    slots[sk] = {
                        "rev": prev_rev + 1,
                        "closed": False,
                        "event": ev,
                        "seq": seq,
                    }

    # Derive stopping point strictly from eligible non-withdrawn study activity (M2-R04)
    stop_candidates: list[tuple[int, int, dict[str, object]]] = []
    for ex_list in attempts.values():
        for att in ex_list:
            if bool(att.get("_withdrawn")) or not bool(att.get("activity")):
                continue
            if bool(att.get("source_error")):
                continue
            att_course = str(att.get("course") or "")
            if scope_course is not None and att_course != scope_course:
                continue
            stop_candidates.append((
                _as_int(att.get("seq")),
                _as_int(att.get("ord")),
                {
                    "kind": "went",
                    "event_id": str(att["event_id"]),
                    "course": att_course,
                    "unit": str(att["unit"]),
                    "stage": str(att["stage"]),
                    "exercise_key": str(att["exercise_key"]),
                    "exercise": str(att["exercise"]),
                    "label": str(att["label"]),
                    "how": str(att["how"]),
                    "basis": str(att["basis"]),
                },
            ))
    for sk, sdata in slots.items():
        if not sk.startswith("step:") or bool(sdata.get("closed")):
            continue
        ev_raw = sdata.get("event")
        if not isinstance(ev_raw, Mapping):
            continue
        if str(ev_raw.get("id")) in withdrawn_ids or not bool(ev_raw.get("activity", True)):
            continue
        subj_raw = ev_raw.get("subject")
        subj = subj_raw if isinstance(subj_raw, Mapping) else {}
        st_course = str(subj.get("course") or "")
        if scope_course is not None and st_course != scope_course:
            continue
        stop_candidates.append((
            _as_int(ev_raw.get("_seq")),
            _as_int(ev_raw.get("_ord")),
            {
                "kind": "step",
                "event_id": str(ev_raw["id"]),
                "course": st_course,
                "unit": str(subj.get("unit") or ""),
                "stage": str(subj.get("stage") or ""),
                "status": str(ev_raw.get("status") or ""),
                "text": str(ev_raw.get("text") or ""),
                "basis": str(ev_raw["basis"]),
            },
        ))
    stop_candidates.sort(key=lambda item: (item[0], item[1]))
    stop: dict[str, object] | None = stop_candidates[-1][2] if stop_candidates else None

    active_next: dict[str, dict[str, object]] = {}
    active_steps: dict[str, dict[str, object]] = {}
    active_stuck: dict[str, dict[str, object]] = {}
    active_wants: dict[str, dict[str, object]] = {}
    active_records: dict[str, dict[str, object]] = {}
    for sk, sdata in sorted(slots.items()):
        if bool(sdata.get("closed")):
            continue
        ev_raw = sdata.get("event")
        if not isinstance(ev_raw, Mapping):
            continue
        subj_raw = ev_raw.get("subject")
        subj = subj_raw if isinstance(subj_raw, Mapping) else {}
        course = str(subj.get("course") or "")
        if scope_course is not None and course and course != scope_course:
            continue
        rev = _as_int(sdata.get("rev"))
        if sk.startswith("next:"):
            active_next[sk] = {
                "rev": rev,
                "event_id": str(ev_raw["id"]),
                "text": str(ev_raw.get("text") or ""),
                "course": course,
                "unit": str(subj.get("unit") or ""),
                "basis": str(ev_raw["basis"]),
                "seq": _as_int(ev_raw.get("_seq")),
            }
        elif sk.startswith("stuck:"):
            active_stuck[sk] = {
                "rev": rev,
                "event_id": str(ev_raw["id"]),
                "text": str(ev_raw.get("text") or ""),
                "course": course,
                "unit": str(subj.get("unit") or ""),
                "basis": str(ev_raw["basis"]),
                "seq": _as_int(ev_raw.get("_seq")),
            }
        elif sk.startswith("step:"):
            active_steps[sk] = {
                "rev": rev,
                "event_id": str(ev_raw["id"]),
                "status": str(ev_raw.get("status") or ""),
                "text": str(ev_raw.get("text") or ""),
                "course": course,
                "unit": str(subj.get("unit") or ""),
                "stage": str(subj.get("stage") or ""),
                "basis": str(ev_raw["basis"]),
            }
        elif sk.startswith("wants:"):
            active_wants[sk] = {
                "rev": rev,
                "event_id": str(ev_raw["id"]),
                "topic": str(ev_raw.get("topic") or "general"),
                "text": str(ev_raw.get("text") or ""),
                "course": course,
                "basis": str(ev_raw["basis"]),
            }
        elif sk.startswith("record:") and include_admin:
            active_records[sk] = {
                "rev": rev,
                "event_id": str(ev_raw["id"]),
                "field": str(ev_raw.get("field") or ""),
                "value": ev_raw.get("value"),
                "course": course,
                "basis": str(ev_raw["basis"]),
            }

    visible_attempts: dict[str, list[dict[str, object]]] = {}
    for ex_key, lst in sorted(attempts.items()):
        kept: list[dict[str, object]] = []
        for att in lst:
            if bool(att.get("_withdrawn")):
                continue
            if scope_course is not None and str(att.get("course") or "") != scope_course:
                continue
            kept.append({k: v for k, v in att.items() if not k.startswith("_")})
        if kept:
            visible_attempts[ex_key] = kept

    slot_revisions: dict[str, dict[str, object]] = {
        sk: {"rev": _as_int(s.get("rev")), "closed": bool(s.get("closed"))}
        for sk, s in sorted(slots.items())
    }
    head_seq = _as_int(sorted_batches[-1].get("seq")) if sorted_batches else 0
    return {
        "head_seq": head_seq,
        "pause": {"paused": pause_paused, "generation": pause_gen},
        "stop": stop,
        "next": active_next,
        "stuck": active_stuck,
        "steps": active_steps,
        "wants": active_wants,
        "records": active_records,
        "attempts": visible_attempts,
        "slot_revisions": slot_revisions,
        "withdrawn_ids": sorted(withdrawn_ids),
    }


def replay_status_for_op(
    op_id: str,
    batches: Sequence[Mapping[str, object]],
    reduced: Mapping[str, object],
) -> ReplayDisposition:
    """Compute truthful replay disposition without exposing suppressed content."""
    target_batch: Mapping[str, object] | None = None
    for b in batches:
        if str(b.get("op_id")) == op_id:
            target_batch = b
            break
    if target_batch is None:
        raise LearnerStateError(f"cannot compute replay status for unknown op_id: {op_id!r}")

    withdrawn_raw = reduced.get("withdrawn_ids")
    withdrawn_ids: set[str] = (
        {str(x) for x in withdrawn_raw} if isinstance(withdrawn_raw, list) else set()
    )
    events_raw = target_batch.get("events")
    events_list = cast(list[Mapping[str, object]], events_raw) if isinstance(events_raw, list) else []
    eids = [str(ev.get("id")) for ev in events_list]
    any_withdrawn = any(eid in withdrawn_ids for eid in eids)

    superseded = False
    for ev in events_list:
        sk = slot_key_for_event(ev)
        if sk is None:
            continue
        bucket_name = (
            "next" if sk.startswith("next:") else
            "steps" if sk.startswith("step:") else
            "wants" if sk.startswith("wants:") else
            "records" if sk.startswith("record:") else
            None
        )
        if bucket_name is None:
            continue
        bucket = reduced.get(bucket_name)
        if not isinstance(bucket, Mapping):
            superseded = True
            continue
        cur = bucket.get(sk)
        if not isinstance(cur, Mapping) or str(cur.get("event_id")) != str(ev.get("id")):
            superseded = True

    state = "withdrawn" if any_withdrawn else ("superseded" if superseded else "active")
    return ReplayDisposition(
        status="committed",
        replayed=True,
        op_id=op_id,
        seq=_as_int(target_batch.get("seq")),
        current_state=state,
    )


def build_closure_watermark(
    batches: Sequence[Mapping[str, object]],
    reduced: Mapping[str, object],
) -> dict[str, object]:
    """Build a compact trusted watermark of max sequence, pause generation, closures, and op IDs."""
    max_seq = max((_as_int(b.get("seq")) for b in batches), default=0)
    pause_raw = reduced.get("pause")
    pause_gen = _as_int(pause_raw.get("generation")) if isinstance(pause_raw, Mapping) else 0
    withdrawn_raw = reduced.get("withdrawn_ids")
    withdrawn_ids = sorted({str(x) for x in withdrawn_raw}) if isinstance(withdrawn_raw, list) else []
    op_ids = sorted({str(b.get("op_id")) for b in batches if isinstance(b.get("op_id"), str)})
    return {
        "v": DIARY_SCHEMA_VERSION,
        "max_seq": max_seq,
        "pause_gen": pause_gen,
        "withdrawn_ids": withdrawn_ids,
        "op_id_count": len(op_ids),
        "op_ids_sha256": hashlib.sha256(canonical_diary_bytes(op_ids)).hexdigest(),
    }


def verify_restore_freshness(
    restored_batches: Sequence[Mapping[str, object]],
    watermark: Mapping[str, object] | None,
) -> RestoreFreshness:
    """Compare restored diary snapshot against trusted post-backup closure evidence (M2-R05)."""
    snap_max_seq = max((_as_int(b.get("seq")) for b in restored_batches), default=0)
    if watermark is None:
        return RestoreFreshness(
            freshness="unknown",
            allow_personalization=False,
            allow_auto_capture=False,
            snapshot_max_seq=snap_max_seq,
            watermark_max_seq=None,
            missing_closures=(),
            reason=(
                "No trusted post-backup closure watermark supplied; restored personalization "
                "and automatic capture remain disabled until safely reconciled."
            ),
        )
    wm_max_seq = _as_int(watermark.get("max_seq"))
    wm_withdrawn_raw = watermark.get("withdrawn_ids")
    wm_withdrawn: set[str] = (
        {str(x) for x in wm_withdrawn_raw} if isinstance(wm_withdrawn_raw, list) else set()
    )
    snap_withdrawn: set[str] = set()
    for b in restored_batches:
        evs = b.get("events")
        if not isinstance(evs, list):
            continue
        for ev in evs:
            if isinstance(ev, Mapping) and ev.get("kind") == "undo":
                tid = ev.get("target_id")
                if isinstance(tid, str) and tid:
                    snap_withdrawn.add(tid)
    missing = tuple(sorted(wm_withdrawn - snap_withdrawn))
    if missing or snap_max_seq < wm_max_seq:
        return RestoreFreshness(
            freshness="stale",
            allow_personalization=False,
            allow_auto_capture=False,
            snapshot_max_seq=snap_max_seq,
            watermark_max_seq=wm_max_seq,
            missing_closures=missing,
            reason=(
                "Restored snapshot predates later commits or withdrawals; refusing silent "
                "promotion and disabling personalization/auto-capture until reconciled."
            ),
        )
    return RestoreFreshness(
        freshness="verified_current",
        allow_personalization=True,
        allow_auto_capture=True,
        snapshot_max_seq=snap_max_seq,
        watermark_max_seq=wm_max_seq,
        missing_closures=(),
        reason="Restored snapshot satisfies trusted closure watermark.",
    )
