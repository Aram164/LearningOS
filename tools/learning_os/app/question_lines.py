"""Reader and formatter for the chat question log (Step 4.4).

Facts only: the date, the topic (and its lecture when one is clear), the page
if the answer linked one, and Aram's question in quotes. It never says that a
question is open or answered. ``Since then, on the same topic`` names a newer
explanation computed from the study.save receipts at print time; nothing is
stored for it.
"""

from __future__ import annotations

import datetime as _dt
from collections.abc import Mapping
from pathlib import Path

from learning_os.domain.snapshot import Note, Repo
from learning_os.domain.topic_names import names, unit_name
from learning_os.store import chat_questions
from learning_os.store.loader import load_repo

_MONTHS: tuple[str, ...] = (
    "", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


def _parse_at(value: object) -> _dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _format_day(day: _dt.date) -> str:
    return f"{day.day} {_MONTHS[day.month]} {day.year}"


def _topic_display(repo: Repo, topic: str | None) -> tuple[str, str | None]:
    if not topic:
        return "", None
    if topic.startswith("point:"):
        rest = topic.removeprefix("point:")
        uid, sep, pid = rest.partition(":")
        if not sep:
            return topic, None
        unit = repo.units.get(uid)
        label = pid
        if unit is not None and isinstance(unit.data, Mapping):
            kmap = unit.data.get("knowledge_map")
            nodes = kmap.get("nodes") if isinstance(kmap, Mapping) else []
            for node in nodes if isinstance(nodes, list) else []:
                if isinstance(node, Mapping) and node.get("id") == pid:
                    label = str(node.get("title") or pid)
                    break
        unit_label = None
        if unit is not None and isinstance(unit.data, Mapping):
            unit_label = unit_name(unit.data.get("title")) or None
        return label, unit_label
    concept = repo.concepts.get(topic)
    if concept is None:
        return topic, None
    label = names(concept)[0]
    teaching: list[str] = []
    for uid in sorted(repo.units):
        unit = repo.units[uid]
        data = unit.data if isinstance(unit.data, Mapping) else {}
        kmap = data.get("knowledge_map")
        nodes = kmap.get("nodes") if isinstance(kmap, Mapping) else []
        for node in nodes if isinstance(nodes, list) else []:
            if not isinstance(node, Mapping):
                continue
            concepts = node.get("concept_ids")
            if isinstance(concepts, list) and topic in [
                str(item) for item in concepts if isinstance(item, str)
            ]:
                teaching.append(uid)
                break
    if len(teaching) == 1:
        unit = repo.units.get(teaching[0])
        if unit is not None and isinstance(unit.data, Mapping):
            shown = unit_name(unit.data.get("title"))
            if shown and shown.casefold() != label.casefold():
                return label, shown
    return label, None


def _note_matches_topic(note: Note, topic: str) -> bool:
    meta = note.meta if isinstance(note.meta, Mapping) else {}
    concepts = meta.get("concepts")
    if isinstance(concepts, list) and topic in [
        str(item) for item in concepts if isinstance(item, str)
    ]:
        return True
    binding = meta.get("material_analysis")
    if not isinstance(binding, Mapping):
        return False
    anchors = binding.get("anchors")
    if not isinstance(anchors, list) or not anchors or not isinstance(anchors[0], Mapping):
        return False
    anchor_topic = str(anchors[0].get("topic") or "")
    if topic.startswith("point:"):
        pid = topic.rsplit(":", 1)[-1]
        return anchor_topic in {pid, topic}
    return anchor_topic == topic


def _kept_after(
    root: Path, repo: Repo, *, topic: str | None, question_at: object,
) -> tuple[str, str] | None:
    if not topic:
        return None
    moment = _parse_at(question_at)
    if moment is None:
        return None
    from learning_os.store.receipt_chain import committed_receipts, load_receipts

    loaded, _malformed = load_receipts(root)
    committed, _skipped = committed_receipts(loaded)
    best: tuple[_dt.datetime, str, str, str] | None = None
    for receipt in committed:
        if receipt.get("capability") != "study.save":
            continue
        when = _parse_at(receipt.get("committed_at"))
        if when is None or when <= moment:
            continue
        metadata = receipt.get("metadata")
        meta = metadata if isinstance(metadata, Mapping) else {}
        ids: list[str] = []
        run = meta.get("run")
        if isinstance(run, Mapping):
            items = run.get("items")
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, Mapping) and isinstance(item.get("id"), str):
                        ids.append(str(item["id"]))
        created = meta.get("created_ids")
        if isinstance(created, list):
            ids.extend(str(item) for item in created if isinstance(item, str))
        for item_id in dict.fromkeys(ids):
            if not item_id.startswith("note-"):
                continue
            note = repo.notes.get(item_id)
            if note is None:
                continue
            if note.meta.get("role") == "exercise-bank":
                continue
            if not _note_matches_topic(note, topic):
                continue
            title = str(note.meta.get("title") or item_id)
            candidate = (when, str(receipt.get("id") or ""), title, item_id)
            if best is None or candidate[:2] > best[:2]:
                best = candidate
    if best is None:
        return None
    return best[2], best[3]


def format_question_line(
    root: Path, repo: Repo, record: Mapping[str, object],
) -> str:
    """Render one question line as in REPLIES section 7."""
    moment = _parse_at(record.get("at"))
    day = _format_day(moment.astimezone().date()) if moment is not None else ""
    topic_raw = record.get("topic")
    topic = topic_raw if isinstance(topic_raw, str) and topic_raw else None
    label, unit_label = _topic_display(repo, topic)
    parts = [part for part in (day, label, unit_label) if part]
    page = record.get("page")
    if isinstance(page, str) and page:
        parts.append(page)
    text = str(record.get("text") or "")
    head = ", ".join(parts)
    line = f'{head}: "{text}"' if head else f'"{text}"'
    ended = record.get("ended")
    if ended == "trying":
        line += " You were trying it yourself."
    elif ended == "no-page":
        later = _kept_after(
            root, repo, topic=topic, question_at=record.get("at"),
        )
        if later is not None:
            title, note_id = later
            line += f" Since then, on the same topic: {title} (agent) · {note_id}"
    return line


def question_lines(
    root: Path,
    *,
    state_dir: Path | None = None,
    today: _dt.date | None = None,
    limit: int = 3,
) -> list[str]:
    records = chat_questions.read_questions(state_dir, today=today, limit=limit)
    if not records:
        return []
    repo = load_repo(root)
    return [format_question_line(root, repo, record) for record in records]


def last_time_block(
    root: Path,
    *,
    state_dir: Path | None = None,
    today: _dt.date | None = None,
    limit: int = 3,
) -> str:
    lines = question_lines(
        root, state_dir=state_dir, today=today, limit=limit,
    )
    if not lines:
        return ""
    return "Last time:\n" + "\n".join(f"  {line}" for line in lines)
