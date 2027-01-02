"""Noting in the Obsidian chat (M2-R06): his orders first, then what the answer proposes.

An order ("don't save that", "vergiss 3b") is read from his own message before any
model runs, so an empty, broken or cancelled answer cannot lose it. While noting is
paused, or the diary cannot be read, neither notes nor questions are kept.

The answer may propose up to three notes. Core gives them their place, day and id,
leaves out what does not hold, and says in one line what it kept.
"""

from __future__ import annotations

import functools
import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from learning_os.adapters.obsidian_chat_core import Scope
from learning_os.app.learner_memory import course_of_lecture
from learning_os.domain.learner_state import (
    BASIS_VALUES,
    DIARY_SCHEMA_VERSION,
    HOW_VALUES,
    LearnerStateError,
    compute_intent_sha256,
    exercise_identity_key,
    normalize_how,
    validate_diary_event,
)
from learning_os.domain.topic_names import language
from learning_os.store import observations
from learning_os.store.diary import DiaryConflictError, DiaryError, DiaryStore, DiaryUncertainError
from learning_os.store.strict_json import loads_strict

MAX_NOTED_ITEMS = 3
SOURCE = "obsidian-chat"
#: The model notes what happened in the conversation. Plan steps change by an
#: explicit action of his, and administration is never picked up on the side.
_AUTO_ALLOWED_KINDS = frozenset({"went", "stuck", "next", "wants"})

_SAY: Mapping[str, Mapping[str, str]] = {
    "en": {
        "paused": "Noting is paused. I keep nothing until you say “resume saving”.",
        "still": "Noting is already paused. Say “resume saving” to start it again.",
        "resumed": "I am noting again, from here on.",
        "back": "Taken back: {what}.",
        "failed": "I could not write that down, so I keep nothing from this message. Please say it again.",
        "damaged": "I keep nothing: the private diary cannot be used. `remember --recover` says why.",
        "noted": "Noted: {what}.",
        "unsure": "I am not sure this was noted: {what}.",
        "went": "tried", "stuck": "still hard", "next": "next", "wants": "you prefer",
        "alone": "alone", "helped": "with help",
    },
    "de": {
        "paused": "Ich notiere nichts mehr, bis du „wieder speichern“ sagst.",
        "still": "Ich notiere schon nichts mehr. Mit „wieder speichern“ geht es weiter.",
        "resumed": "Ich notiere wieder, ab jetzt.",
        "back": "Zurückgenommen: {what}.",
        "failed": "Das konnte ich nicht festhalten, darum behalte ich aus dieser Nachricht nichts. Sag es bitte noch einmal.",
        "damaged": "Ich behalte nichts: Das private Tagebuch ist nicht benutzbar. `remember --recover` sagt, warum.",
        "noted": "Notiert: {what}.",
        "unsure": "Ich bin nicht sicher, ob das notiert ist: {what}.",
        "went": "versucht", "stuck": "noch schwer", "next": "als Nächstes", "wants": "du möchtest",
        "alone": "allein", "helped": "mit Hilfe",
    },
}

# An order opens its clause. "I don't remember what a martingale is", "stop tracking
# the bias term" and "lass uns 3b rechnen" are study, and must change nothing.
_OPENS = r"(?:^|[.!?;:,\n]\s*|\b(?:ok|okay|now|and|but|then|so|also|und|aber|jetzt|dann)\s+)(?:(?:please|bitte)\s+)?"
_ENDS = r"\s*(?=$|[.!;,\n]|\s(?:and|but|then|und|aber|dann)\b)"
_ASKED = r"(?:(?:can|could|would|will)\s+you|(?:kannst|könntest|würdest)\s+du)\s+(?:(?:please|bitte)\s+)?"
_TAIL = (
    r"(?:\s+(?:please|now|for\s+now|here|today|from\s+(?:now|here)\s+on|any\s?more|for\s+(?:today|a\s+while)"
    r"|bitte|jetzt|hier|heute|ab\s+jetzt|erstmal|mehr))*"
)
_OBJECT = (
    r"\s+(?:this|that|it|anything|any\s+of\s+(?:this|that|it)|everything|things|notes|me|about\s+me"
    r"|my\s+(?:answers?|questions?|mistakes?|progress|results?|attempts?)"
    r"|(?:this|the)\s+(?:conversation|chat|session|one))"
)
_WHAT = r"(?:" + _OBJECT + r")?" + _TAIL
_KEEP = r"(?:save|store|record|note|write\s+(?:(?:this|that|it|anything)\s+)?down|keep\s+track\s+of)"
#: "Stop recording" and "stop tracking" alone are also said about gradients.
_KEEPING = (
    r"(?:(?:saving|noting|remembering)|(?:storing|recording|logging|tracking)(?=" + _OBJECT + r")"
    r"|(?:taking|making)\s+notes|(?:the\s+|my\s+)?(?:memory|diary|note-?taking))"
)
_SPEICHERN = r"(?:speichern|notieren|merken|mitschreiben|aufschreiben|protokollieren|festhalten)"
_DAS = r"(?:(?:dir|das|dies|es|hier|jetzt|davon|bitte|ab\s+jetzt|alles)\s+)*"
_MEMORY = r"(?:the\s+|my\s+)?(?:memory|diary|saving|noting|note-?taking)"
_PAUSE_ORDER = (
    r"(?:stop|pause)\s+" + _KEEPING + _WHAT
    + r"|(?:turn|switch)\s+(?:off\s+" + _MEMORY + r"|" + _MEMORY + r"\s+off)" + _TAIL
    + r"|(?:don['’]?t|do\s+not|not)\s+" + _KEEP + _WHAT
    # "log" alone is mathematics: "don't log this, take the root".
    + r"|(?:don['’]?t|do\s+not)\s+(?:log|track)\s+(?:anything|me|my\s+\w+|this\s+(?:conversation|chat|session))" + _TAIL
    + r"|i\s+don['’]?t\s+want\s+(?:you\s+to\s+" + _KEEP + _WHAT
    + r"|(?:this|that|it|anything)\s+(?:to\s+be\s+)?(?:saved|stored|recorded|noted|logged))" + _TAIL
    + r"|(?:speicher[en]?|notier(?:e|en)?|merke?|protokollier(?:e|en)?)\s+" + _DAS
    + r"nichts?(?:\s+(?:mehr|davon|bitte|hier|jetzt))*"
    # "Schreib das nicht" may only be about the form of an answer.
    + r"|(?:schreibe?|halte?)\s+" + _DAS + r"nichts?\s+(?:(?:mehr|davon|hier|bitte)\s+)*(?:mit|auf|fest)"
    + r"|(?:h(?:ö|oe)re?\s+(?:bitte\s+)?auf,?|aufh(?:ö|oe)ren)\s+(?:\w+\s+){0,2}"
    + r"(?:zu\s+(?:speichern|notieren|protokollieren)|mitzuschreiben|aufzuschreiben)"
    + r"|" + _DAS + r"nichts?\s+(?:mehr\s+)?" + _SPEICHERN
    + r"|ich\s+(?:will|möchte|moechte)\s+nicht,?\s+dass\s+(?:du\s+)?(?:dir\s+)?(?:(?:das|dies|es|etwas|was|hier)\s+)+"
    + r"(?:speicherst|notierst|merkst|aufschreibst|mitschreibst|gespeichert\s+wird|notiert\s+wird)"
    + r"|(?:speichern|ged(?:ä|ae)chtnis|mitschreiben|notieren)\s+(?:pausieren|aus|ausschalten|stoppen|anhalten)"
)
_PAUSE_RE = re.compile(
    _OPENS + r"(?:(?:" + _PAUSE_ORDER + r")" + _ENDS
    + r"|" + _ASKED + r"(?:" + _PAUSE_ORDER + r")\s*(?=$|[.!?;,\n]))"
    # "don't remember …" alone is also how he says he forgot, so it must be a whole sentence.
    + r"|(?:^|[.!?\n]\s*)(?:please\s+)?(?:don['’]?t|do\s+not)\s+remember\s+"
    r"(?:this|that|anything|any\s+of\s+(?:this|that|it))(?:\s+(?:please|conversation|chat|session))*" + _ENDS,
    re.IGNORECASE,
)
_RESUME_RE = re.compile(
    _OPENS + r"(?:" + _ASKED + r")?(?:"
    r"(?:resume|start|continue|restart)\s+" + _KEEPING + r"(?:\s+(?:things|again|now|please))*"
    r"|(?:you\s+(?:can|may)\s+)?" + _KEEP + r"(?:\s+(?:this|that|it|things|everything|notes))?\s+again"
    r"|(?:turn|switch)\s+(?:on\s+" + _MEMORY + r"|" + _MEMORY + r"\s+(?:back\s+)?on)(?:\s+again)?"
    r"|" + _SPEICHERN + r"\s+(?:fortsetzen|wieder\s+(?:an|ein|einschalten))"
    r"|ged(?:ä|ae)chtnis\s+(?:fortsetzen|wieder\s+(?:an|ein|einschalten)|einschalten|an)"
    r"|(?:du\s+)?(?:(?:kannst|darfst)\s+)?" + _DAS + r"wieder\s+(?:(?:alles|etwas)\s+)?" + _SPEICHERN
    + r"|(?:speicher[en]?|merke?|notier(?:e|en)?|schreibe?)\s+" + _DAS + r"wieder(?:\s+(?:mit|alles|auf))*"
    r")\s*(?=$|[.!?;,\n])",
    re.IGNORECASE,
)
_WITHDRAW_RE = re.compile(
    _OPENS + r"(?:(?:" + _ASKED + r")?(?:forget(?:\s+about)?|never\s?mind|scratch|vergiss|streiche?)\s+"
    r"(?P<what>[^.!?;,\n]{1,120}?)"
    r"|i\s+no\s+longer\s+(?:want|plan)\s+(?:to\s+\w+\s+)?(?P<plan>[^.!?;,\n]{1,120}?)"
    r"|ich\s+(?:will|möchte|moechte)\s+(?P<will>[^.!?;,\n]{1,120}?)\s+(?:doch\s+nicht|nicht\s+mehr)(?:\s+\w+)?)"
    r"(?=\s+(?:and|instead|und|stattdessen|lieber)\b|\s*(?:$|[.!?;,\n]))",
    re.IGNORECASE,
)
#: An order of two words has no function word to tell its language by.
_GERMAN_ORDER = re.compile(r"\b(?:vergiss|streich|speicher|notier|merk|schreib|ged(?:ä|ae)chtnis)", re.IGNORECASE)
_BARE = frozenset({"that", "this", "it", "das", "dies", "es"})
_STOPWORDS = frozenset({
    "that", "this", "the", "about", "plan", "note", "please", "with", "from", "for", "and", "again",
    "das", "die", "der", "den", "dem", "ein", "eine", "bitte", "mit", "von", "und", "mal",
})
#: Left over from an order, these words ask for nothing.
_FILLERS = _STOPWORDS | frozenset({
    "ok", "okay", "thanks", "thank", "you", "danke", "now", "jetzt", "so", "but", "aber", "instead",
    "stattdessen", "then", "dann", "also", "yes", "no", "ja", "nein",
})


@dataclass(frozen=True)
class ControlOutcome:
    """What his message ordered, and what may be kept of this turn."""

    block_capture: bool
    paused: bool
    capture_gen: int
    #: The question as it may be logged: without the order, and nothing while paused.
    question: str | None
    notice: str = ""
    uncertain: bool = False
    control_action: str | None = None
    withdrawn_ids: tuple[str, ...] = ()
    #: The message held nothing but the order, so no model needs to answer it.
    only_order: bool = False


@dataclass(frozen=True)
class NotedOutcome:
    """What became of the notes an answer proposed."""

    status: str  # "none" | "committed" | "blocked" | "refused" | "uncertain"
    notice: str = ""
    committed_ids: tuple[str, ...] = ()


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9äöüß]+", text.casefold())


def _tokens(text: str) -> set[str]:
    """Words that carry meaning. Short ones count only with a digit, as in "3b"."""
    return {
        word for word in _words(text)
        if word not in _STOPWORDS and (len(word) >= 3 or any(ch.isdigit() for ch in word))
    }


def _meant(state: Mapping[str, object], phrase: str, scope: Scope) -> tuple[str, str] | None:
    """The one open item he means, as ``(event id, its text)``, or nothing.

    Every word of his phrase must occur in the saved item. One shared word is not
    enough: "forget the bias term for a moment" is mathematics.
    """
    wanted = _tokens(phrase)
    bare = set(_words(phrase)) <= _BARE
    found: list[tuple[float, int, str, str]] = []
    for bucket in ("next", "stuck", "wants"):
        for row in cast("Mapping[str, Mapping[str, object]]", state[bucket]).values():
            course, seq = str(row["course"]), cast(int, row["seq"])
            text = str(row["text"] or row.get("topic") or "")
            if scope.module_id and course and course != scope.module_id:
                continue
            if bare:
                # "Forget that" means what was noted a moment ago, never an older plan.
                if seq == state["head_seq"]:
                    found.append((1.0, seq, str(row["event_id"]), text))
                continue
            stored = _tokens(f"{text} {row.get('topic') or ''}")
            if not wanted or not wanted <= stored:
                continue
            share = len(wanted) / len(stored)
            if len(wanted) >= 2 or share >= 0.5 or any(ch.isdigit() for word in wanted for ch in word):
                found.append((share, seq, str(row["event_id"]), text))
    return max(found)[2:] if found else None


def _order_language(order: str) -> str:
    return language(order, "de" if _GERMAN_ORDER.search(order) else "en")


def _op_id(action: str, turn_key: str, payload: object) -> str:
    return f"chat-{action}-{hashlib.sha256(f'{action}\0{turn_key}\0{payload!r}'.encode()).hexdigest()[:20]}"


def _commit(
    store: DiaryStore, *, op_id: str, action: str, scope: Scope,
    events: Sequence[Mapping[str, object]], auto_capture: bool, capture_gen: int,
) -> None:
    store.commit_batch({
        "v": DIARY_SCHEMA_VERSION,
        "op_id": op_id,
        "intent_sha256": compute_intent_sha256(
            owner=SOURCE, action=action, scope={"course": scope.module_id, "unit": scope.unit_id},
            payload={"events": list(events)}, preconditions={},
        ),
        "source": SOURCE,
        "auto_capture": auto_capture,
        "capture_gen": capture_gen,
        "expected_versions": {},
        "events": list(events),
    })


def apply_pre_capture_controls(
    root: Path, *, message: str, scope: Scope, turn_key: str,
) -> ControlOutcome:
    """Carry out a pause, a resume or a withdrawal he wrote, before anything is kept."""
    say = _SAY[_order_language(message)]
    try:
        store = DiaryStore(root)
        state = store.read_state()
    except DiaryError:
        return ControlOutcome(
            block_capture=True, paused=True, capture_gen=0, question=None,
            notice=say["damaged"], uncertain=True, control_action="unreadable",
        )
    pause = cast("Mapping[str, int]", state["pause"])
    paused, generation = bool(pause["paused"]), pause["generation"]
    stop = _PAUSE_RE.search(message)
    start = _RESUME_RE.search(message) if paused and stop is None else None
    drop = _WITHDRAW_RE.search(message)
    target = _meant(
        state, next(filter(None, drop.group("what", "plan", "will")), ""), scope,
    ) if drop is not None else None

    actions: list[str] = []
    events: list[dict[str, object]] = []
    notices: list[str] = []
    if target is not None:
        actions.append("withdraw")
        events.append({"kind": "undo", "target_id": target[0]})
        notices.append(say["back"].format(what=f"“{target[1][:120]}”"))
    if stop is not None and paused:
        notices.append(say["still"])
    elif stop is not None or start is not None:
        actions.append("pause" if stop is not None else "resume")
        paused, generation = stop is not None, generation + 1
        events.append({"kind": "pause", "paused": paused, "generation": generation})
        notices.append(say["paused" if paused else "resumed"])

    rest = message
    for match in sorted(
        (m for m in (stop, start, drop if target is not None else None) if m is not None),
        key=lambda m: m.start(), reverse=True,
    ):
        rest = rest[: match.start()] + " " + rest[match.end():]
    rest = rest.strip(" \t\n,;:.!?")
    only_order = bool(notices) and not set(_words(rest)) - _FILLERS
    question = None if paused or only_order else (rest if notices else message)
    if not events:
        return ControlOutcome(
            block_capture=paused, paused=paused, capture_gen=generation, question=question,
            notice=" ".join(notices), only_order=only_order,
        )

    action = "+".join(actions)
    op_id = _op_id(action.replace("+", "-"), turn_key, [generation, target])
    today = observations.today().isoformat()
    for index, event in enumerate(events):
        event.update(
            id=f"ev-{hashlib.sha256(f'{op_id}:{index}'.encode()).hexdigest()[:16]}",
            basis="said", at=today, activity=False,
        )
    try:
        _commit(
            store, op_id=op_id, action=f"control.{action}", scope=scope,
            events=events, auto_capture=False, capture_gen=generation,
        )
    except DiaryError as exc:
        return ControlOutcome(
            block_capture=True, paused=True, capture_gen=generation, question=None,
            notice=say["failed"], control_action=f"{action}-failed", only_order=only_order,
            uncertain=isinstance(exc, DiaryUncertainError),
        )
    return ControlOutcome(
        block_capture=paused, paused=paused, capture_gen=generation, question=question,
        notice=" ".join(notices), control_action=action, only_order=only_order,
        withdrawn_ids=(target[0],) if target is not None else (),
    )


@functools.cache
def _note_form() -> Callable[[object], bool]:
    form = cast(
        "dict[str, dict[str, dict[str, list[dict[str, dict[str, object]]]]]]",
        loads_strict(Path(__file__).with_name("obsidian_chat_answer.schema.json").read_bytes()),
    )
    return cast("Callable[[object], bool]", Draft202012Validator(
        form["properties"]["noted"]["anyOf"][1]["items"]).is_valid)


def settle_noted(structured: Mapping[str, object]) -> dict[str, object]:
    """A missing or misshapen note never costs the answer: keep the ones that fit the form."""
    rows = structured.get("noted")
    kept = [row for row in rows if _note_form()(row)] if isinstance(rows, list) else []
    return {**structured, "noted": kept or None}


def _proposed(raw_answer: str) -> list[Mapping[str, object]]:
    try:
        parsed: object = loads_strict(raw_answer)
    except (ValueError, RecursionError):
        return []
    rows = parsed.get("noted") if isinstance(parsed, dict) else None
    return [row for row in rows[:MAX_NOTED_ITEMS] if isinstance(row, dict)] if isinstance(rows, list) else []


def _text(item: Mapping[str, object], key: str, limit: int) -> str:
    value = item.get(key)
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _noted_event(
    root: Path, item: Mapping[str, object], *, scope: Scope, lecture: str | None, event_id: str, day: str,
) -> dict[str, object] | None:
    """One proposed note as Core keeps it, or ``None`` when it does not hold."""
    kind, basis = item.get("kind"), item.get("basis") or "inferred"
    if kind not in _AUTO_ALLOWED_KINDS or basis not in BASIS_VALUES:
        return None
    unit = lecture or scope.unit_id
    named = _text(item, "lecture", 120)
    if named and course_of_lecture(root, named) is not None:
        unit = named
    course = (course_of_lecture(root, unit) if unit and unit != scope.unit_id else None) or scope.module_id
    text, label = _text(item, "text", 240), _text(item, "label", 60)
    if not (text or label) or not (course or kind == "wants"):
        return None
    stage = _text(item, "stage", 120) or (scope.stage_id or "" if unit == scope.unit_id else "")
    subject = {"course": course, "unit": unit, "stage": stage, "source": _text(item, "source", 120)}
    event: dict[str, object] = {
        "id": event_id, "kind": kind, "subject": {key: value for key, value in subject.items() if value},
        "basis": basis, "at": day, "activity": kind in ("went", "stuck"),
    }
    event.update({key: value for key, value in (("text", text), ("label", label)) if value})
    if kind == "went":
        how = normalize_how(item.get("how"))
        # A guess of the model never becomes something he did alone.
        event["how"] = "unknown" if how not in HOW_VALUES or (basis == "inferred" and how == "alone") else how
        outcome = _text(item, "outcome", 40)
        if outcome == "source-error":
            event["source_error"] = True
        elif outcome:
            event["outcome"] = outcome
    try:
        validate_diary_event(event)
    except LearnerStateError:
        return None
    return event


def _already_noted(state: Mapping[str, object], event: Mapping[str, object]) -> bool:
    """The model often names the same thing again one message later."""
    subject = cast("Mapping[str, str]", event["subject"])
    if event["kind"] == "went":
        key, _resolved = exercise_identity_key(subject, str(event.get("label") or ""))
        tries = cast("Mapping[str, Sequence[Mapping[str, object]]]", state["attempts"]).get(key, ())
        return bool(tries) and bool(event.get("label")) and (
            tries[-1]["day"], tries[-1]["how"], tries[-1]["outcome"], tries[-1]["source_error"],
        ) == (event["at"], event["how"], event.get("outcome") or "", bool(event.get("source_error")))
    said = str(event.get("text") or event.get("label")).casefold()
    return any(
        said in (str(row["text"]).casefold(), str(row.get("topic") or "").casefold())
        and (row["course"], row["unit"]) == (subject.get("course", ""), subject.get("unit", ""))
        for row in cast("Mapping[str, Mapping[str, object]]", state[str(event["kind"])]).values()
    )


def commit_noted_candidates(
    root: Path, *, raw_answer: str, scope: Scope, turn_key: str, control: ControlOutcome,
    lecture: str | None = None, lang: str = "en",
) -> NotedOutcome:
    """Keep what the answer proposed to note, all of it in one write or none."""
    items = _proposed(raw_answer)
    if not items:
        return NotedOutcome("none")
    if control.block_capture:
        return NotedOutcome("blocked")
    say = _SAY[lang if lang in _SAY else "en"]
    day = observations.today().isoformat()
    op_id = _op_id("noted", turn_key, items)
    store = DiaryStore(root)
    try:
        state = store.read_state()
        events = [
            event for event in (
                _noted_event(
                    root, item, scope=scope, lecture=lecture, day=day,
                    event_id=f"ev-{hashlib.sha256(f'{op_id}:{index}'.encode()).hexdigest()[:16]}",
                ) for index, item in enumerate(items)
            ) if event is not None
        ]
        new = [event for event in events if not _already_noted(state, event)]
        if not new:
            return NotedOutcome("none" if events else "refused")
        what = "; ".join(
            f"{say[str(event['kind'])]} " + " ".join(filter(None, (
                str(event.get("label") or "") if event["kind"] == "went" else "",
                f"({say[str(event['how'])]})" if event.get("how") in ("alone", "helped") else "",
                str(event.get("text") or event.get("label"))[:90],
            ))) for event in new
        ).rstrip(".")
        _commit(
            store, op_id=op_id, action="chat.noted", scope=scope,
            events=new, auto_capture=True, capture_gen=control.capture_gen,
        )
    except DiaryConflictError:
        return NotedOutcome("blocked")
    except DiaryUncertainError:
        return NotedOutcome("uncertain", notice=say["unsure"].format(what=what))
    except DiaryError:
        return NotedOutcome("refused")
    return NotedOutcome(
        "committed", notice=say["noted"].format(what=what),
        committed_ids=tuple(str(event["id"]) for event in new),
    )
