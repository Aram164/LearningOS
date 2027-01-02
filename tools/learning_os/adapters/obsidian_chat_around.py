"""Validation, fallback resolution, and printing of the four lines under an answer."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NamedTuple

from learning_os.adapters.obsidian_chat_memory import ControlOutcome
from learning_os.app.study_replies import render_four_lines, render_line
from learning_os.derive.surroundings import (
    Surroundings,
    build_surroundings,
    four_lines_view,
    point_by_key,
    point_for_about,
    resolve_four_lines_target,
    unit_is_academic,
)
from learning_os.domain.topic_names import find, language
from learning_os.store.personal import load_joined
from learning_os.store.strict_json import loads_strict

_LOG = logging.getLogger(__name__)
_SKIP_VALUES = frozenset({"trying", "only-this", "no-topic"})
_AROUND_KEYS = frozenset({"about", "worth", "skip"})
_MATERIAL_LINK_PREFIX = "obsidian://learningos-material"


@dataclass(frozen=True)
class AroundNote:
    about: str | None = None
    worth: str | None = None
    skip: str | None = None


@dataclass(frozen=True)
class AroundTurn:
    open_unit: str | None = None
    looked_topics: tuple[str, ...] = ()
    lines_mode: Literal["once", "asked", "off"] = "once"
    found: tuple[str, ...] = ()
    control: ControlOutcome | None = None


#: Per-turn controller metadata passed across the unchanged ``finish_answer`` signature.
TURN_AROUND: ContextVar[AroundTurn | None] = ContextVar("learningos_turn_around", default=None)


class AroundRenderResult(NamedTuple):
    lines_text: str
    no_page_text: str
    target_key: str | None
    lang: str
    lines_printed: bool
    settled_reason: str | None
    question_topic: str | None = None
    ended: str | None = None


def _question_topic(
    surroundings: Surroundings,
    around: AroundNote | None,
    open_unit: str | None,
    looked_topics: Sequence[str],
) -> str | None:
    about = around.about.strip() if around is not None and isinstance(around.about, str) else None
    if about:
        cid = find(about, surroundings.concepts, index=surroundings.index)
        if cid is not None:
            return cid
        point = point_for_about(surroundings, about, open_unit)
        if point is not None:
            uid, node = point
            return f"point:{uid}:{node['id']}"
    for cid in looked_topics:
        if cid in surroundings.concepts:
            return cid
    return None


def _valid_around_dict(raw: object) -> AroundNote | None:
    if not isinstance(raw, Mapping) or set(raw) != _AROUND_KEYS:
        return None
    about = raw.get("about")
    worth = raw.get("worth")
    skip = raw.get("skip")
    if about is not None and not isinstance(about, str):
        return None
    if worth is not None and not isinstance(worth, str):
        return None
    if skip is not None and (not isinstance(skip, str) or skip not in _SKIP_VALUES):
        return None
    return AroundNote(about=about, worth=worth, skip=skip)


def settle_around(structured: Mapping[str, object]) -> tuple[dict[str, object], str | None]:
    """Return a shallow copy of ``structured`` whose missing or invalid ``around`` is ``None``."""
    out = dict(structured)
    if "around" not in out:
        out["around"] = None
        _LOG.info("obsidian_chat.around: missing around field reset to null")
        return out, "missing"
    raw_around = out.get("around")
    if raw_around is None:
        return out, None
    if _valid_around_dict(raw_around) is not None:
        return out, None
    out["around"] = None
    _LOG.info("obsidian_chat.around: invalid around field reset to null")
    return out, "invalid"


def read_around(raw: str) -> tuple[AroundNote | None, str | None]:
    """Extract a validated ``AroundNote`` from raw JSON answer text."""
    try:
        parsed: object = loads_strict(raw)
    except (ValueError, RecursionError):
        return None, None
    if not isinstance(parsed, dict):
        return None, None
    if "around" not in parsed:
        return None, "missing"
    raw_around = parsed.get("around")
    if raw_around is None:
        return None, None
    note = _valid_around_dict(raw_around)
    if note is None:
        return None, "invalid"
    return note, None


def render_answer_around(
    root: Path,
    *,
    message: str,
    raw_answer: str,
    shown_answer: str,
    open_unit: str | None,
    looked_topics: Sequence[str],
    shown: Mapping[str, list[str]] | None,
    lines_mode: Literal["once", "asked", "off"] = "once",
) -> AroundRenderResult:
    """Compute the four lines and optional ``no-page`` notice after an answer."""
    last_list = (shown or {}).get("last") or []
    last_lang = last_list[1] if len(last_list) >= 2 and last_list[1] in ("de", "en") else "en"
    lang = language(message, last=last_lang)
    around, raw_reason = read_around(raw_answer)

    repo = load_joined(root)
    surroundings = build_surroundings(repo)
    skip = around.skip if around is not None else None
    question_topic = _question_topic(surroundings, around, open_unit, looked_topics)
    cid, point, is_academic, suppressed = resolve_four_lines_target(
        surroundings,
        about=around.about if around is not None else None,
        skip=skip,
        open_unit=open_unit,
        looked_topics=looked_topics,
    )
    if cid is None and point is None:
        return AroundRenderResult(
            lines_text="",
            no_page_text="",
            target_key=None,
            lang=lang,
            lines_printed=False,
            settled_reason=raw_reason,
            question_topic=question_topic,
            ended="trying" if skip == "trying" else None,
        )

    view = four_lines_view(
        surroundings,
        cid=cid,
        point=point,
        open_unit=open_unit,
        worth=around.worth if around is not None else None,
        lang=lang,
        first_names=True,
    )
    target_key = str(view["key"])
    already_lines = set((shown or {}).get("lines") or ())
    lines_text = ""
    lines_printed = False
    if lines_mode == "once" and target_key not in already_lines:
        lines_text = render_four_lines(view)
        lines_printed = True

    no_page_text = ""
    if is_academic and not suppressed and _MATERIAL_LINK_PREFIX not in shown_answer:
        no_page_text = render_line(lang, "no-page")

    ended = "trying" if skip == "trying" else ("no-page" if no_page_text else None)
    return AroundRenderResult(
        lines_text=lines_text,
        no_page_text=no_page_text,
        target_key=target_key,
        lang=lang,
        lines_printed=lines_printed,
        settled_reason=raw_reason,
        question_topic=question_topic,
        ended=ended,
    )


def question_context(
    root: Path,
    *,
    raw_answer: str,
    open_unit: str | None,
    looked_topics: Sequence[str],
) -> tuple[str | None, str | None]:
    """Best-effort topic/ended facts for a turn that ended without an answer."""
    around, _reason = read_around(raw_answer or "")
    repo = load_joined(root)
    surroundings = build_surroundings(repo)
    topic = _question_topic(surroundings, around, open_unit, looked_topics)
    ended = (
        "trying"
        if around is not None and around.skip == "trying"
        else None
    )
    return topic, ended


def render_last_topic_lines(
    root: Path,
    shown: Mapping[str, list[str]] | None,
    *,
    message: str = "",
) -> str:
    """Render the four lines for the chat's last topic (used by ``/lines``)."""
    last_list = (shown or {}).get("last") or []
    if not last_list:
        return ""
    target_key = last_list[0]
    last_lang = last_list[1] if len(last_list) >= 2 and last_list[1] in ("de", "en") else "en"
    lang = language(message, last=last_lang) if message else last_lang
    lecture_list = (shown or {}).get("lecture") or []
    open_unit = lecture_list[0] if lecture_list else None

    repo = load_joined(root)
    surroundings = build_surroundings(repo)
    point = point_by_key(surroundings, target_key)
    if point is not None:
        unit_exists = unit_is_academic(surroundings, point[0]) or point[0] in surroundings.units
        if not unit_exists:
            return ""
        view = four_lines_view(
            surroundings,
            point=point,
            open_unit=open_unit,
            lang=lang,
            first_names=True,
        )
        return render_four_lines(view)
    if target_key not in surroundings.concepts:
        return ""
    view = four_lines_view(
        surroundings,
        cid=target_key,
        open_unit=open_unit,
        lang=lang,
        first_names=True,
    )
    return render_four_lines(view)
