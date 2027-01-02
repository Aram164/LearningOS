"""Deterministic pre-capture controls and selective ``noted`` capture for Obsidian chat (M2-R06).

Runs inside the unsandboxed Obsidian chat controller:
1. Before any candidate capture or question logging — even if the model
   returns empty or malformed output — detects explicit EN/DE stop, pause,
   resume, and withdrawal utterances and commits them durably to ``DiaryStore``.
2. When paused (or when the diary control state is unreadable/corrupt), hard-
   blocks BOTH automatic ``noted`` candidate capture AND ``chat_question()``
   question logging. Resuming never backfills paused turns.
3. Validates 0–3 ``noted`` candidate items proposed inside the existing model
   answer JSON (schema, scope, capture generation, epistemic honesty — zero
   false promotion, zero admin auto-capture), commits them atomically, and
   prints a concise acknowledgment ONLY on verified commit while preserving
   the answer on refusal or uncertainty.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from learning_os.adapters.obsidian_chat_core import Scope
from learning_os.domain.learner_state import (
    BASIS_VALUES,
    DIARY_SCHEMA_VERSION,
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
from learning_os.store.strict_json import loads_strict

MAX_NOTED_ITEMS = 3
_AUTO_ALLOWED_KINDS = frozenset({"step", "went", "stuck", "next", "wants"})

_PAUSE_RE = re.compile(
    r"\b(?:don'?t|do\s+not|stop|pause)\s+(?:save|saving|remember|remembering|log|logging|note|noting)\b"
    r"|\b(?:pause|stop)\s+(?:my\s+)?memory\b"
    r"|\b(?:nicht\s+(?:mehr\s+)?speichern|merk\s+dir\s+das\s+nicht|speichern\s+pausieren)\b",
    re.IGNORECASE,
)
_RESUME_RE = re.compile(
    r"\b(?:resume|start)\s+(?:saving|remembering|memory)(?:\s+again)?\b"
    r"|\byou\s+can\s+(?:save|remember)\s+again\b"
    r"|\b(?:wieder\s+speichern|speichern\s+fortsetzen)\b",
    re.IGNORECASE,
)
_WITHDRAW_RE = re.compile(
    r"\b(?:forget|scratch|drop|cancel|never\s+mind|nevermind|remove)\s+(?:that|the\s+)?([^.!?\n;]{2,120})"
    r"|\b(?:vergiss|streich|lass)\s+(?:das\s+|die\s+|den\s+)?([^.!?\n;]{2,120})",
    re.IGNORECASE,
)
_STOPWORDS = frozenset({
    "that", "this", "the", "about", "plan", "note", "please", "instead",
    "explain", "show", "me", "my", "to", "for", "of", "in", "on", "a", "an",
    "das", "die", "der", "den", "bitte", "lieber", "stattdessen", "erkläre",
})


@dataclass(frozen=True)
class ControlOutcome:
    """Result of deterministic pre-capture control handling for one chat turn."""

    block_capture: bool
    block_question_log: bool
    paused: bool
    capture_gen: int
    notice: str = ""
    uncertain: bool = False
    control_action: str | None = None
    withdrawn_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class NotedOutcome:
    """Result of validating and committing 0–3 model-proposed ``noted`` items."""

    status: str  # "none" | "committed" | "blocked" | "refused" | "uncertain"
    notice: str = ""
    committed_ids: tuple[str, ...] = ()


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9äöüß]{3,}", text.casefold())
    return {w for w in words if w not in _STOPWORDS}


def _match_withdraw_targets(
    state: Mapping[str, object],
    phrase: str,
    *,
    scope: Scope,
) -> list[str]:
    """Find active event IDs in scope matching a natural-language withdrawal phrase."""
    wanted = _tokens(phrase)
    # Match explicit event IDs first
    explicit = re.findall(r"\bev-[a-f0-9]{8,24}\b", phrase.casefold())
    candidates: list[tuple[int, str]] = []
    for bucket in ("next", "stuck", "wants"):
        slots = cast(Mapping[str, Mapping[str, object]], state.get(bucket) or {})
        for _slot, row in slots.items():
            ev_id = str(row.get("event_id") or "")
            if not ev_id:
                continue
            ev_course = str(row.get("course") or "")
            if scope.module_id and ev_course and ev_course != scope.module_id:
                continue
            if ev_id.casefold() in explicit:
                candidates.append((100, ev_id))
                continue
            hay = " ".join(str(row.get(k) or "") for k in ("text", "topic", "label"))
            overlap = len(wanted & _tokens(hay))
            if overlap > 0:
                candidates.append((overlap, ev_id))
    # If phrase is bare "that" / "the last one" with no content tokens, target the most recent open next
    if not candidates and not wanted:
        next_slots = cast(Mapping[str, Mapping[str, object]], state.get("next") or {})
        in_scope = [
            row for row in next_slots.values()
            if not scope.module_id or not str(row.get("course") or "")
            or str(row.get("course") or "") == scope.module_id
        ]
        if in_scope:
            in_scope.sort(key=lambda r: int(cast(int, r.get("seq") or 0)))
            ev_id = str(in_scope[-1].get("event_id") or "")
            if ev_id:
                candidates.append((1, ev_id))
    candidates.sort(key=lambda pair: (-pair[0], pair[1]))
    return list(dict.fromkeys(ev_id for _score, ev_id in candidates[:3]))


def _turn_op_id(prefix: str, turn_key: str, payload: object) -> str:
    digest = hashlib.sha256(
        f"{prefix}\0{turn_key}\0{repr(payload)}".encode()
    ).hexdigest()[:20]
    return f"chat-{prefix}-{digest}"


def apply_pre_capture_controls(
    root: Path,
    *,
    message: str,
    scope: Scope,
    turn_key: str,
) -> ControlOutcome:
    """Apply explicit pause, resume, or withdrawal controls BEFORE capture or question logging.

    Works deterministically even if the model returns empty or malformed output.
    Fails closed (blocks capture and question logging) if the diary is corrupt.
    """
    store = DiaryStore(root)
    try:
        state = store.read_state() if store.exists() else {
            "pause": {"paused": False, "generation": 0},
            "next": {},
            "stuck": {},
            "wants": {},
        }
    except (DiaryCorruptError, DiaryError) as exc:
        return ControlOutcome(
            block_capture=True,
            block_question_log=True,
            paused=True,
            capture_gen=0,
            notice=f"Memory paused (private diary needs recovery: {exc}).",
            uncertain=True,
            control_action="corrupt-blocked",
        )

    pause_info = cast(Mapping[str, object], state.get("pause") or {})
    paused = bool(pause_info.get("paused"))
    capture_gen = int(cast(int, pause_info.get("generation") or 0))
    today_iso = observations.today().isoformat()

    # 1. Pause / stop saving takes precedence over resume or capture
    if _PAUSE_RE.search(message):
        next_gen = capture_gen + 1
        op_id = _turn_op_id("pause", turn_key, next_gen)
        events = [{
            "id": f"ev-{hashlib.sha256(op_id.encode()).hexdigest()[:16]}",
            "kind": "pause",
            "paused": True,
            "generation": next_gen,
            "basis": "said",
            "at": today_iso,
            "activity": False,
        }]
        batch = {
            "v": DIARY_SCHEMA_VERSION,
            "op_id": op_id,
            "intent_sha256": compute_intent_sha256(
                owner="obsidian-chat",
                action="control.pause",
                scope={"course": scope.module_id},
                payload={"events": events},
                preconditions={},
            ),
            "source": "obsidian-chat",
            "auto_capture": False,
            "capture_gen": next_gen,
            "expected_versions": {},
            "events": events,
        }
        try:
            store.commit_batch(batch)
        except (DiaryUncertainError, DiaryError):
            return ControlOutcome(
                block_capture=True,
                block_question_log=True,
                paused=True,
                capture_gen=capture_gen,
                notice="Memory pause could not be confirmed; saving is blocked for this turn.",
                uncertain=True,
                control_action="pause-uncertain",
            )
        return ControlOutcome(
            block_capture=True,
            block_question_log=True,
            paused=True,
            capture_gen=next_gen,
            notice="Memory saving paused. Nothing will be auto-saved or logged until you resume.",
            control_action="pause",
        )

    # 2. Resume saving (never backfills paused turns; capture stays off on the resume turn itself if no other content)
    if _RESUME_RE.search(message):
        next_gen = capture_gen + 1
        op_id = _turn_op_id("resume", turn_key, next_gen)
        events = [{
            "id": f"ev-{hashlib.sha256(op_id.encode()).hexdigest()[:16]}",
            "kind": "pause",
            "paused": False,
            "generation": next_gen,
            "basis": "said",
            "at": today_iso,
            "activity": False,
        }]
        batch = {
            "v": DIARY_SCHEMA_VERSION,
            "op_id": op_id,
            "intent_sha256": compute_intent_sha256(
                owner="obsidian-chat",
                action="control.resume",
                scope={"course": scope.module_id},
                payload={"events": events},
                preconditions={},
            ),
            "source": "obsidian-chat",
            "auto_capture": False,
            "capture_gen": next_gen,
            "expected_versions": {},
            "events": events,
        }
        try:
            store.commit_batch(batch)
        except (DiaryUncertainError, DiaryError):
            return ControlOutcome(
                block_capture=True,
                block_question_log=True,
                paused=paused,
                capture_gen=capture_gen,
                notice="Memory resume could not be confirmed; saving stays paused.",
                uncertain=True,
                control_action="resume-uncertain",
            )
        return ControlOutcome(
            block_capture=False,
            block_question_log=False,
            paused=False,
            capture_gen=next_gen,
            notice="Memory saving resumed (earlier paused turns are not backfilled).",
            control_action="resume",
        )

    # 3. Explicit withdrawal (allowed even while paused per M2-R06!)
    w_match = _WITHDRAW_RE.search(message)
    if w_match is not None:
        phrase = (w_match.group(1) or w_match.group(2) or "").strip()
        targets = _match_withdraw_targets(state, phrase, scope=scope)
        if targets:
            op_id = _turn_op_id("withdraw", turn_key, targets)
            events = [
                {
                    "id": f"ev-{hashlib.sha256(f'{op_id}:{idx}'.encode()).hexdigest()[:16]}",
                    "kind": "undo",
                    "target_id": target_id,
                    "basis": "said",
                    "at": today_iso,
                    "activity": False,
                }
                for idx, target_id in enumerate(targets)
            ]
            batch = {
                "v": DIARY_SCHEMA_VERSION,
                "op_id": op_id,
                "intent_sha256": compute_intent_sha256(
                    owner="obsidian-chat",
                    action="control.withdraw",
                    scope={"course": scope.module_id},
                    payload={"events": events},
                    preconditions={},
                ),
                "source": "obsidian-chat",
                "auto_capture": False,
                "capture_gen": capture_gen,
                "expected_versions": {},
                "events": events,
            }
            try:
                store.commit_batch(batch)
            except (DiaryUncertainError, DiaryError):
                return ControlOutcome(
                    block_capture=True,
                    block_question_log=paused,
                    paused=paused,
                    capture_gen=capture_gen,
                    notice="Withdrawal outcome is unconfirmed; auto-capture blocked.",
                    uncertain=True,
                    control_action="withdraw-uncertain",
                )
            return ControlOutcome(
                block_capture=paused,
                block_question_log=paused,
                paused=paused,
                capture_gen=capture_gen,
                notice=f"Withdrew prior memory item(s): {', '.join(targets)}.",
                control_action="withdraw",
                withdrawn_ids=tuple(targets),
            )

    return ControlOutcome(
        block_capture=paused,
        block_question_log=paused,
        paused=paused,
        capture_gen=capture_gen,
    )


def _extract_noted(raw_answer: str) -> list[dict[str, object]] | None:
    try:
        parsed: object = loads_strict(raw_answer)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    raw_noted = parsed.get("noted")
    if not isinstance(raw_noted, list) or not raw_noted:
        return None
    out: list[dict[str, object]] = []
    for item in raw_noted[:MAX_NOTED_ITEMS]:
        if isinstance(item, dict):
            out.append(dict(item))
    return out or None


def commit_noted_candidates(
    root: Path,
    *,
    raw_answer: str,
    scope: Scope,
    turn_key: str,
    control: ControlOutcome,
) -> NotedOutcome:
    """Validate and atomically commit 0–3 ``noted`` items proposed in the model's answer."""
    candidates = _extract_noted(raw_answer)
    if not candidates:
        return NotedOutcome(status="none")
    if control.block_capture or control.paused or control.uncertain:
        return NotedOutcome(status="blocked")

    today_iso = observations.today().isoformat()
    op_id = _turn_op_id("noted", turn_key, candidates)
    events: list[dict[str, object]] = []
    summaries: list[str] = []

    for idx, item in enumerate(candidates):
        kind = str(item.get("kind") or "").strip()
        if kind not in _AUTO_ALLOWED_KINDS:
            # Never auto-capture administrative `record` or unknown kinds
            continue
        basis = str(item.get("basis") or "inferred").strip()
        if basis not in BASIS_VALUES:
            continue
        # Enforce scope: candidate cannot target a different course than active scope
        cand_course = str(item.get("course") or scope.module_id or "").strip()
        cand_unit = str(item.get("unit") or scope.unit_id or "").strip()
        if scope.module_id and cand_course and cand_course != scope.module_id:
            continue
        if not cand_course and not cand_unit:
            continue

        subj: dict[str, object] = {}
        if cand_course:
            subj["course"] = cand_course
        if cand_unit:
            subj["unit"] = cand_unit
        for k in ("stage", "exercise", "source"):
            val = item.get(k)
            if isinstance(val, str) and val.strip():
                subj[k] = val.strip()

        ev: dict[str, object] = {
            "id": f"ev-{hashlib.sha256(f'{op_id}:{idx}'.encode()).hexdigest()[:16]}",
            "kind": kind,
            "subject": subj,
            "basis": basis,
            "at": today_iso,
            "activity": kind in ("step", "went", "stuck"),
        }
        text = str(item.get("text") or "").strip()
        if text:
            ev["text"] = text[:240]
        label = item.get("label")
        if isinstance(label, str) and label.strip():
            ev["label"] = label.strip()[:60]
        if kind == "went":
            how = str(item.get("how") or "helped").strip()
            if how not in HOW_VALUES:
                how = "helped"
            # Epistemic guard: inferred observations can never claim independent mastery
            if basis == "inferred" and how == "alone":
                how = "self-reported"
            ev["how"] = how
            attempt = item.get("attempt")
            ev_id_str = str(ev["id"])
            ev["attempt"] = (
                str(attempt).strip()
                if isinstance(attempt, str) and attempt.strip()
                else f"att-{ev_id_str[-8:]}"
            )
            outcome = item.get("outcome")
            if isinstance(outcome, str) and outcome.strip():
                ev["outcome"] = outcome.strip()[:40]
            if item.get("source_error") is True:
                ev["source_error"] = True
        elif kind == "step":
            status = item.get("status")
            ev["status"] = str(status).strip() if isinstance(status, str) and status.strip() else "active"
        elif kind == "wants":
            topic = item.get("topic")
            ev["topic"] = str(topic).strip() if isinstance(topic, str) and topic.strip() else "general"

        events.append(ev)
        summaries.append(f"{kind}: {text[:50] or ev.get('label') or ev.get('status') or 'updated'}")

    if not events:
        return NotedOutcome(status="refused")

    batch: dict[str, object] = {
        "v": DIARY_SCHEMA_VERSION,
        "op_id": op_id,
        "intent_sha256": compute_intent_sha256(
            owner="obsidian-chat",
            action="chat.noted",
            scope={"course": scope.module_id, "unit": scope.unit_id},
            payload={"events": events},
            preconditions={"capture_gen": control.capture_gen},
        ),
        "source": "obsidian-chat",
        "auto_capture": True,
        "capture_gen": control.capture_gen,
        "expected_versions": {},
        "events": events,
    }
    store = DiaryStore(root)
    try:
        disp = store.commit_batch(batch)
    except DiaryConflictError:
        return NotedOutcome(status="blocked")
    except DiaryUncertainError:
        return NotedOutcome(
            status="uncertain",
            notice="Memory update unconfirmed; will reconcile before retrying.",
        )
    except (DiaryCorruptError, DiaryError):
        return NotedOutcome(status="refused")

    if disp.status != "committed":
        return NotedOutcome(status="refused")
    return NotedOutcome(
        status="committed",
        notice="Noted: " + "; ".join(summaries),
        committed_ids=tuple(str(ev["id"]) for ev in events),
    )
