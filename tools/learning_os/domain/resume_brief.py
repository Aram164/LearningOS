"""Compact "Where was I, what is new since" resume brief (H7: E08, E09, DT06).

Pure domain logic over existing LearningOS data — zero new stores, zero I/O,
zero LLM calls, zero background work:
  - Question history (``store/chat_questions.py`` 180-day window),
  - Understood marks (``store/study_store.py``),
  - Knowledge state diffs since the last visit (H1 ``domain/state_diff.py``),
  - Canonical curriculum/concept graph (``domain/snapshot.Repo``).

Product invariants enforced by construction:
  1. Strictly <= ``max_bytes`` UTF-8 (default 1,000 bytes).
  2. Relative time only ("today", "yesterday", "4 days ago"), never calendar dates.
  3. Never calls a question "not understood", and never treats "not answered"
     (``ended == "no-page"``) as "wrong".
  4. Zero statistics about the learner (no counts of times asked, percentages,
     mastery scores, or streaks).
  5. Nothing unasked: changes outside the resumed topic/lecture are excluded.
"""

from __future__ import annotations

import datetime as _dt
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from learning_os.domain.note_form import body_without_form
from learning_os.domain.snapshot import Repo
from learning_os.domain.state_diff import (
    RepoState,
    diff_op,
    diff_states,
    summarize_state_diff,
)
from learning_os.domain.topic_names import names as concept_names
from learning_os.domain.topic_names import unit_name

QUESTION_KEEP_DAYS = 180
DEFAULT_MAX_BYTES = 1000

_TOKEN_RE = re.compile(r"[a-z0-9äöüß]+", re.IGNORECASE)
_STOPWORDS: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "could",
    "das", "dass", "de", "dem", "den", "der", "des", "die", "do", "does",
    "ein", "eine", "einem", "einen", "einer", "es", "explain", "for", "from",
    "für", "geht", "gibt", "hat", "have", "here", "hier", "how", "ich", "if",
    "im", "in", "into", "is", "ist", "it", "kann", "man", "me", "mit", "noch",
    "not", "of", "on", "or", "page", "pdf", "please", "proof", "prove", "sich",
    "so", "step", "that", "the", "this", "to", "und", "uns", "von", "warum",
    "was", "we", "what", "when", "where", "which", "why", "wie", "wir", "with",
    "wo", "zu", "zum", "zur", "über",
})
_REL_PHRASES: dict[str, str] = {
    "requires": "requires",
    "builds-on": "builds on",
    "derives": "derives",
    "generalizes": "generalizes",
    "contrasts-with": "contrasts with",
    "equivalent-to": "is equivalent to",
    "applies-in": "applies in",
    "motivates": "motivates",
}


@dataclass(frozen=True)
class TopicChange:
    """One semantic change to Aram's knowledge since a prior timestamp."""

    kind: str
    summary: str
    targets: tuple[str, ...]
    unit_ids: tuple[str, ...]
    at: str = ""
    ref_id: str = ""


@dataclass(frozen=True)
class ResumeBriefResult:
    """Compiled compact return-to-study brief and its structured provenance."""

    text: str
    byte_length: int
    mode: str
    anchor_topic: str | None
    anchor_label: str
    anchor_unit_id: str | None
    anchor_unit_label: str | None
    anchor_at: str | None
    relative_age: str | None
    anchor_page: str | None
    earlier_wordings: tuple[tuple[str, str], ...]
    understood_age: str | None
    next_step_title: str | None
    changes_included: tuple[TopicChange, ...]


def format_relative_age(day: _dt.date, today: _dt.date) -> str:
    """Render ``day`` relative to ``today`` with zero calendar dates."""
    delta = (today - day).days
    if delta <= 0:
        return "today"
    if delta == 1:
        return "yesterday"
    if delta <= 27:
        return f"{delta} days ago"
    if delta < 60:
        weeks = max(4, delta // 7)
        return f"{weeks} weeks ago"
    months = max(2, delta // 30)
    return f"{months} months ago"


def _parse_iso_dt(value: object) -> _dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if len(raw) == 10 and raw[4:5] == "-" and raw[7:8] == "-":
        try:
            d = _dt.date.fromisoformat(raw)
            return _dt.datetime(d.year, d.month, d.day, tzinfo=_dt.UTC)
        except ValueError:
            return None
    try:
        parsed = _dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=_dt.UTC)
    return parsed.astimezone(_dt.UTC)


def _parse_iso_date(value: object) -> _dt.date | None:
    if isinstance(value, str) and len(value.strip()) == 10:
        try:
            return _dt.date.fromisoformat(value.strip())
        except ValueError:
            pass
    dt_val = _parse_iso_dt(value)
    return dt_val.date() if dt_val is not None else None


def _fold_text(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text.casefold())
    norm = norm.replace("ß", "ss")
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return " ".join(_TOKEN_RE.findall(stripped))


def _content_tokens(text: str) -> frozenset[str]:
    folded = _fold_text(text)
    return frozenset(t for t in folded.split() if len(t) >= 3 and t not in _STOPWORDS)


def _clip(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 1:
        return "…"
    return cleaned[: limit - 1].rstrip(" ,;:-") + "…"


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


# ---------------------------------------------------------------------------
# Repo concept / point / unit lookup index
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _RepoIndex:
    concept_to_units: dict[str, tuple[str, ...]]
    point_to_concepts: dict[str, tuple[str, ...]]
    concept_to_points: dict[str, tuple[str, ...]]
    unit_nodes: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]]
    concept_phrases: tuple[tuple[str, str, frozenset[str]], ...]
    point_phrases: tuple[tuple[str, str, str, frozenset[str]], ...]


def _build_repo_index(repo: Repo) -> _RepoIndex:
    c_units: dict[str, list[str]] = {}
    p_concepts: dict[str, tuple[str, ...]] = {}
    c_points: dict[str, list[str]] = {}
    u_nodes: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] = {}
    p_phrases: list[tuple[str, str, str, frozenset[str]]] = []

    for uid in sorted(repo.units):
        unit = repo.units[uid]
        data = unit.data if isinstance(unit.data, Mapping) else {}
        kmap = data.get("knowledge_map")
        raw_nodes = kmap.get("nodes") if isinstance(kmap, Mapping) else []
        node_rows: list[tuple[str, str, tuple[str, ...]]] = []
        for node in raw_nodes if isinstance(raw_nodes, list) else []:
            if not isinstance(node, Mapping):
                continue
            nid = str(node.get("id") or "").strip()
            if not nid:
                continue
            title = str(node.get("title") or nid).strip()
            raw_cids = node.get("concept_ids")
            cids = tuple(
                str(c) for c in (raw_cids if isinstance(raw_cids, list) else [])
                if isinstance(c, str) and c
            )
            point_key = f"point:{uid}:{nid}"
            p_concepts[point_key] = cids
            for cid in cids:
                if uid not in c_units.setdefault(cid, []):
                    c_units[cid].append(uid)
                if point_key not in c_points.setdefault(cid, []):
                    c_points[cid].append(point_key)
            node_rows.append((nid, title, cids))
            folded = _fold_text(title)
            if folded:
                p_phrases.append((point_key, uid, folded, _content_tokens(title)))
        u_nodes[uid] = tuple(node_rows)

    c_phrases: list[tuple[str, str, frozenset[str]]] = []
    for cid in sorted(repo.concepts):
        c = repo.concepts[cid]
        label, _first_alias, aliases = concept_names(c)
        for nm in (label, *aliases):
            folded = _fold_text(nm)
            if folded:
                c_phrases.append((cid, folded, _content_tokens(nm)))
        # Also match raw slug words (e.g., "gradient descent" from concept-gradient-descent)
        slug_words = cid.removeprefix("concept-").replace("-", " ")
        folded_slug = _fold_text(slug_words)
        if folded_slug:
            c_phrases.append((cid, folded_slug, _content_tokens(slug_words)))
    # Prefer longest exact phrases first
    c_phrases.sort(key=lambda row: (-len(row[1]), row[0]))
    p_phrases.sort(key=lambda row: (-len(row[2]), row[0]))

    return _RepoIndex(
        concept_to_units={k: tuple(v) for k, v in c_units.items()},
        point_to_concepts=p_concepts,
        concept_to_points={k: tuple(v) for k, v in c_points.items()},
        unit_nodes=u_nodes,
        concept_phrases=tuple(c_phrases),
        point_phrases=tuple(p_phrases),
    )


def _topics_match(a: str | None, b: str | None, idx: _RepoIndex) -> bool:
    """Return True if two topic keys refer to the same topic without conflating sibling concepts."""
    if not a or not b:
        return False
    if a == b:
        return True
    if a.startswith("point:") and not b.startswith("point:"):
        return b in idx.point_to_concepts.get(a, ())
    if b.startswith("point:") and not a.startswith("point:"):
        return a in idx.point_to_concepts.get(b, ())
    return False


def _mark_day_for_topic(
    topic: str | None,
    idx: _RepoIndex,
    marks_map: Mapping[str, Mapping[str, object]],
) -> _dt.date | None:
    if not topic:
        return None
    best: _dt.date | None = None

    def _consider(key: str) -> None:
        nonlocal best
        row = marks_map.get(key)
        if not isinstance(row, Mapping):
            return
        mday = _parse_iso_date(row.get("understood_on"))
        if mday is not None and (best is None or mday > best):
            best = mday

    _consider(topic)
    if topic.startswith("point:"):
        cids = idx.point_to_concepts.get(topic, ())
        if cids and all(c in marks_map for c in cids):
            for cid in cids:
                _consider(cid)
    else:
        for pkey in idx.concept_to_points.get(topic, ()):
            _consider(pkey)
    return best


def _units_for_topic(topic: str | None, idx: _RepoIndex) -> tuple[str, ...]:
    if not topic:
        return ()
    if topic.startswith("point:"):
        rest = topic.removeprefix("point:")
        uid, sep, _pid = rest.partition(":")
        return (uid,) if sep and uid else ()
    return idx.concept_to_units.get(topic, ())


def _match_topic_from_text(
    text: str,
    idx: _RepoIndex,
    *,
    preferred_unit: str | None = None,
) -> str | None:
    """Resolve an untagged English/German question paraphrase to a concept/point ID."""
    folded = _fold_text(text)
    if not folded:
        return None
    padded = f" {folded} "
    q_tokens = _content_tokens(text)

    # 1. Exact phrase/alias substring match on concepts (longest wins; boost preferred_unit)
    best_cid: tuple[int, int, str] | None = None
    for cid, phrase, _ptoks in idx.concept_phrases:
        if len(phrase) < 4:
            continue
        if f" {phrase} " in padded or (len(phrase) >= 7 and phrase in folded):
            in_unit = 1 if (preferred_unit and preferred_unit in idx.concept_to_units.get(cid, ())) else 0
            cand = (in_unit, len(phrase), cid)
            if best_cid is None or cand > best_cid:
                best_cid = cand
    if best_cid is not None:
        return best_cid[2]

    # 2. Exact phrase match on unit knowledge_map node titles
    best_pt: tuple[int, int, str] | None = None
    for pkey, uid, phrase, _ptoks in idx.point_phrases:
        if len(phrase) < 5:
            continue
        if f" {phrase} " in padded:
            in_unit = 1 if (preferred_unit and uid == preferred_unit) else 0
            cand = (in_unit, len(phrase), pkey)
            if best_pt is None or cand > best_pt:
                best_pt = cand
    if best_pt is not None:
        cids = idx.point_to_concepts.get(best_pt[2], ())
        return cids[0] if len(cids) == 1 else best_pt[2]

    # 3. Token overlap (handles inflected German/English compounds & paraphrases)
    if not q_tokens:
        return None
    best_score: tuple[float, int, str] | None = None
    for cid, _phrase, ptoks in idx.concept_phrases:
        if not ptoks:
            continue
        matched = 0
        for pt in ptoks:
            if pt in q_tokens or (
                len(pt) >= 6 and any(qt.startswith(pt[:6]) or pt.startswith(qt[:6]) for qt in q_tokens if len(qt) >= 6)
            ):
                matched += 1
        if matched == 0:
            continue
        coverage = matched / len(ptoks)
        if coverage < 0.65:
            continue
        if len(ptoks) == 1 and max(len(t) for t in ptoks) < 6:
            continue
        in_unit = 1 if (preferred_unit and preferred_unit in idx.concept_to_units.get(cid, ())) else 0
        score = coverage + (0.25 if in_unit else 0.0) + 0.05 * matched
        cand_s = (score, matched, cid)
        if best_score is None or cand_s > best_score:
            best_score = cand_s
    if best_score is not None:
        return best_score[2]
    return None


def resolve_question_topic(
    record: Mapping[str, object],
    repo: Repo,
    *,
    preferred_unit: str | None = None,
    _idx: _RepoIndex | None = None,
) -> tuple[str | None, tuple[str, ...]]:
    """Return ``(canonical_topic_id, owning_unit_ids)`` for one question record."""
    idx = _idx if _idx is not None else _build_repo_index(repo)
    raw_topic = record.get("topic")
    topic: str | None = raw_topic.strip() if isinstance(raw_topic, str) and raw_topic.strip() else None

    if topic is None:
        raw_found = record.get("found")
        if isinstance(raw_found, list):
            for item in raw_found:
                if isinstance(item, str) and (item in repo.concepts or item.startswith("point:")):
                    topic = item
                    break

    if topic is None:
        raw_text = record.get("text")
        if isinstance(raw_text, str) and raw_text.strip():
            topic = _match_topic_from_text(raw_text, idx, preferred_unit=preferred_unit)

    # Canonicalize a single-concept point to keep unit provenance while matching concept aliases
    units = _units_for_topic(topic, idx)
    if not units and isinstance(record.get("chat_key"), str):
        ck = str(record["chat_key"])
        for uid in repo.units:
            if uid in ck:
                units = (uid,)
                break
    return topic, units


def _topic_and_unit_display(
    repo: Repo,
    topic: str | None,
    unit_id: str | None,
    idx: _RepoIndex,
) -> tuple[str, str | None]:
    label = ""
    chosen_unit = unit_id
    if topic and topic.startswith("point:"):
        rest = topic.removeprefix("point:")
        uid, sep, pid = rest.partition(":")
        if sep and uid:
            chosen_unit = chosen_unit or uid
            for nid, title, _cids in idx.unit_nodes.get(uid, ()):
                if nid == pid:
                    label = title
                    break
            if not label:
                label = pid
    elif topic and topic in repo.concepts:
        label = concept_names(repo.concepts[topic])[0]
        if chosen_unit is None:
            teaching = idx.concept_to_units.get(topic, ())
            if len(teaching) == 1:
                chosen_unit = teaching[0]
    elif topic:
        label = topic

    u_label: str | None = None
    if chosen_unit and chosen_unit in repo.units:
        udata = repo.units[chosen_unit].data
        if isinstance(udata, Mapping):
            shown = unit_name(udata.get("title"))
            if shown and shown.casefold() != label.casefold():
                u_label = shown
    return label, u_label


# ---------------------------------------------------------------------------
# H1 state_diff -> TopicChange extraction ("what is new since")
# ---------------------------------------------------------------------------


def _concept_label(repo: Repo, cid: str) -> str:
    c = repo.concepts.get(cid)
    if c is not None:
        return concept_names(c)[0]
    return cid


def _extract_route_map(doc: Mapping[str, object]) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    sources = doc.get("sources")
    if not isinstance(sources, list):
        return out
    for src in sources:
        if not isinstance(src, Mapping):
            continue
        sid = str(src.get("source_id") or "")
        routes = src.get("unit_routes")
        if not isinstance(routes, list):
            continue
        for rt in routes:
            if isinstance(rt, Mapping) and isinstance(rt.get("id"), str):
                row = dict(rt)
                row["_source_id"] = sid
                out[str(rt["id"])] = row
    return out


def changes_from_state_diff(
    before: RepoState,
    after: RepoState,
    repo: Repo,
    *,
    at: str = "",
) -> list[TopicChange]:
    """Turn an H1 ``diff_states(before, after)`` into learner-facing ``TopicChange`` rows."""
    patch = diff_states(before, after)
    if not patch:
        return []
    report = summarize_state_diff(before, after, patch)
    idx = _build_repo_index(repo)
    changes: list[TopicChange] = []

    # 1. Concepts (renamed / meaning updated)
    c_patch = patch.get("concepts") or {}
    b_concepts = before.get("concepts") or {}
    a_concepts = after.get("concepts") or {}
    for cid in sorted(c_patch):
        entry = c_patch[cid]
        if not isinstance(entry, dict) or diff_op(entry) in ("Insert", "Delete"):
            continue
        after_c = a_concepts.get(cid) or {}
        before_c = b_concepts.get(cid) or {}
        units = idx.concept_to_units.get(cid, ())
        targets: tuple[str, ...] = (cid,)
        if "label" in entry and after_c.get("label") != before_c.get("label"):
            new_lbl = str(after_c.get("label") or cid)
            changes.append(TopicChange(
                kind="topic_renamed",
                summary=f'renamed to "{_clip(new_lbl, 60)}"',
                targets=targets,
                unit_ids=units,
                at=at,
                ref_id=cid,
            ))
        elif "description" in entry:
            lbl = _concept_label(repo, cid)
            changes.append(TopicChange(
                kind="meaning_updated",
                summary=f"meaning updated for {_clip(lbl, 50)}",
                targets=targets,
                unit_ids=units,
                at=at,
                ref_id=cid,
            ))

    # 2. Relations (added / turned round / retyped / withdrawn)
    r_patch = patch.get("relations") or {}
    b_rels = before.get("relations") or {}
    a_rels = after.get("relations") or {}
    rel_kind_summary = next((k for k in report.kinds if k.kind == "relations"), None)
    paired_before: set[str] = set()
    paired_after: set[str] = set()
    if rel_kind_summary is not None:
        for p in rel_kind_summary.paired:
            paired_before.update(p.before_ids)
            paired_after.update(p.after_ids)
            if p.kind in ("turned_round", "turned_round_and_retyped", "retyped") and p.after_ids:
                row = a_rels.get(p.after_ids[0]) or {}
                f_id = str(row.get("from") or "")
                t_id = str(row.get("to") or "")
                rtype = str(row.get("type") or "")
                phrase = _REL_PHRASES.get(rtype, rtype)
                targets = tuple(dict.fromkeys([x for x in (f_id, t_id) if x]))
                units = tuple(dict.fromkeys([
                    *idx.concept_to_units.get(f_id, ()),
                    *idx.concept_to_units.get(t_id, ()),
                ]))
                verb = "connection turned round" if "turned_round" in p.kind else "connection retyped"
                changes.append(TopicChange(
                    kind="connection_reversed" if "turned_round" in p.kind else "connection_retyped",
                    summary=f"{verb}: {_clip(_concept_label(repo, f_id), 35)} {phrase} {_clip(_concept_label(repo, t_id), 35)}",
                    targets=targets,
                    unit_ids=units,
                    at=at,
                    ref_id=p.after_ids[0],
                ))

    for rid in sorted(r_patch):
        entry = r_patch[rid]
        if not isinstance(entry, dict):
            continue
        op = diff_op(entry)
        if op == "Insert" and rid not in paired_after:
            row = a_rels.get(rid) or {}
            f_id = str(row.get("from") or "")
            t_id = str(row.get("to") or "")
            rtype = str(row.get("type") or "")
            phrase = _REL_PHRASES.get(rtype, rtype)
            targets = tuple(dict.fromkeys([x for x in (f_id, t_id) if x]))
            units = tuple(dict.fromkeys([
                *idx.concept_to_units.get(f_id, ()),
                *idx.concept_to_units.get(t_id, ()),
            ]))
            changes.append(TopicChange(
                kind="connection_added",
                summary=f"new connection: {_clip(_concept_label(repo, f_id), 35)} {phrase} {_clip(_concept_label(repo, t_id), 35)}",
                targets=targets,
                unit_ids=units,
                at=at,
                ref_id=rid,
            ))
        elif op == "Delete" and rid not in paired_before:
            row = b_rels.get(rid) or {}
            f_id = str(row.get("from") or "")
            t_id = str(row.get("to") or "")
            rtype = str(row.get("type") or "")
            phrase = _REL_PHRASES.get(rtype, rtype)
            targets = tuple(dict.fromkeys([x for x in (f_id, t_id) if x]))
            units = tuple(dict.fromkeys([
                *idx.concept_to_units.get(f_id, ()),
                *idx.concept_to_units.get(t_id, ()),
            ]))
            changes.append(TopicChange(
                kind="connection_withdrawn",
                summary=f"connection removed: {_clip(_concept_label(repo, f_id), 35)} {phrase} {_clip(_concept_label(repo, t_id), 35)}",
                targets=targets,
                unit_ids=units,
                at=at,
                ref_id=rid,
            ))
        elif op is None and "status" in entry:
            row = a_rels.get(rid) or {}
            if row.get("status") == "retracted":
                f_id = str(row.get("from") or "")
                t_id = str(row.get("to") or "")
                rtype = str(row.get("type") or "")
                phrase = _REL_PHRASES.get(rtype, rtype)
                targets = tuple(dict.fromkeys([x for x in (f_id, t_id) if x]))
                units = tuple(dict.fromkeys([
                    *idx.concept_to_units.get(f_id, ()),
                    *idx.concept_to_units.get(t_id, ()),
                ]))
                changes.append(TopicChange(
                    kind="connection_withdrawn",
                    summary=f"connection withdrawn: {_clip(_concept_label(repo, f_id), 35)} {phrase} {_clip(_concept_label(repo, t_id), 35)}",
                    targets=targets,
                    unit_ids=units,
                    at=at,
                    ref_id=rid,
                ))

    # 3. Notes (new or updated explanations; ignore header/sources-only housekeeping)
    n_patch = patch.get("notes") or {}
    b_notes = before.get("notes") or {}
    a_notes = after.get("notes") or {}
    for nid in sorted(n_patch):
        entry = n_patch[nid]
        if not isinstance(entry, dict):
            continue
        op = diff_op(entry)
        if op == "Delete":
            continue
        note_obj = a_notes.get(nid) or {}
        meta = note_obj.get("meta")
        if not isinstance(meta, Mapping):
            continue
        if meta.get("role") == "exercise-bank":
            continue
        if op != "Insert":
            before_note = b_notes.get(nid) or {}
            if body_without_form(str(before_note.get("body") or "")) == body_without_form(
                str(note_obj.get("body") or "")
            ):
                continue
        title = str(meta.get("title") or nid)
        raw_cids = meta.get("concepts")
        cids = [str(c) for c in (raw_cids if isinstance(raw_cids, list) else []) if isinstance(c, str) and c]
        units_l: list[str] = []
        for cid in cids:
            units_l.extend(idx.concept_to_units.get(cid, ()))
        is_new = op == "Insert"
        verb = "new explanation" if is_new else "updated explanation"
        changes.append(TopicChange(
            kind="explanation" if is_new else "explanation_updated",
            summary=f'{verb} "{_clip(title, 55)}" ({nid})',
            targets=tuple(dict.fromkeys(cids)),
            unit_ids=tuple(dict.fromkeys(units_l)),
            at=at,
            ref_id=nid,
        ))

    # 4. Module source maps (page/locator corrected or new lecture resource/video added)
    sm_patch = patch.get("module_source_maps") or {}
    b_smaps = before.get("module_source_maps") or {}
    a_smaps = after.get("module_source_maps") or {}
    for mid in sorted(sm_patch):
        b_routes = _extract_route_map(b_smaps.get(mid) or {})
        a_routes = _extract_route_map(a_smaps.get(mid) or {})
        for rtid in sorted(a_routes):
            after_rt = a_routes[rtid]
            before_rt = b_routes.get(rtid)
            uid = str(after_rt.get("unit_id") or "")
            raw_covers = after_rt.get("covers")
            covers = [str(c) for c in (raw_covers if isinstance(raw_covers, list) else []) if isinstance(c, str)]
            rt_targets: list[str] = []
            for cov in covers:
                pkey = f"point:{uid}:{cov}" if uid and not cov.startswith("point:") else cov
                rt_targets.append(pkey)
                rt_targets.extend(idx.point_to_concepts.get(pkey, ()))
            rt_title = str(after_rt.get("title") or rtid)
            rt_loc = str(after_rt.get("locator") or "")
            if before_rt is None:
                fmt = str(after_rt.get("format") or "resource")
                changes.append(TopicChange(
                    kind="resource_added",
                    summary=f'new {fmt} "{_clip(rt_title, 55)}"',
                    targets=tuple(dict.fromkeys(rt_targets)),
                    unit_ids=(uid,) if uid else (),
                    at=at,
                    ref_id=rtid,
                ))
            elif str(before_rt.get("locator") or "") != rt_loc and rt_loc:
                changes.append(TopicChange(
                    kind="page_corrected",
                    summary=f'page corrected on "{_clip(rt_title, 40)}" ({_clip(rt_loc, 45)})',
                    targets=tuple(dict.fromkeys(rt_targets)),
                    unit_ids=(uid,) if uid else (),
                    at=at,
                    ref_id=rtid,
                ))

    return changes


# ---------------------------------------------------------------------------
# Core resume brief builder
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ResolvedQuestion:
    record: Mapping[str, object]
    moment: _dt.datetime
    day: _dt.date
    topic: str | None
    unit_ids: tuple[str, ...]
    text: str
    page: str | None
    ended: str | None


def _next_unmarked_point(
    unit_id: str | None,
    anchor_topic: str | None,
    idx: _RepoIndex,
    marks: Mapping[str, Mapping[str, object]],
) -> str | None:
    if not unit_id:
        return None
    nodes = idx.unit_nodes.get(unit_id, ())
    if not nodes:
        return None
    start_after = -1
    for i, (nid, _title, cids) in enumerate(nodes):
        pkey = f"point:{unit_id}:{nid}"
        if pkey == anchor_topic or (anchor_topic is not None and anchor_topic in cids):
            start_after = i
            break
    # Prefer the next unmarked node after the anchor's primary introduction, then wrap around
    candidates = [*nodes[start_after + 1:], *nodes[: max(start_after, 0)]]
    for nid, title, cids in candidates:
        pkey = f"point:{unit_id}:{nid}"
        if pkey == anchor_topic:
            continue
        is_marked = pkey in marks or (bool(cids) and all(c in marks for c in cids))
        if not is_marked:
            return title
    return None


def _relevant_changes(
    changes: Sequence[TopicChange],
    *,
    anchor_moment: _dt.datetime | None,
    anchor_topic: str | None,
    anchor_unit: str | None,
    idx: _RepoIndex,
) -> tuple[TopicChange, ...]:
    matched: list[TopicChange] = []
    seen_summaries: set[str] = set()
    for ch in changes:
        if anchor_moment is not None and ch.at:
            ch_dt = _parse_iso_dt(ch.at)
            if ch_dt is not None and ch_dt <= anchor_moment:
                continue
        touches_topic = bool(anchor_topic and any(_topics_match(anchor_topic, t, idx) for t in ch.targets))
        touches_unit = bool(
            anchor_unit
            and anchor_unit in ch.unit_ids
            and (not anchor_topic or not ch.targets or ch.kind in ("resource_added", "page_corrected"))
        )
        if not (touches_topic or touches_unit):
            continue
        if ch.summary in seen_summaries:
            continue
        seen_summaries.add(ch.summary)
        matched.append(ch)
    # Priority order: new explanation, new or turned connection, corrected page,
    # renamed topic, new lecture resource, and only then changed explanations.
    order = {
        "explanation": 0,
        "connection_added": 1,
        "connection_reversed": 1,
        "connection_retyped": 1,
        "connection_withdrawn": 1,
        "page_corrected": 2,
        "topic_renamed": 3,
        "resource_added": 4,
        "explanation_updated": 5,
        "meaning_updated": 6,
    }
    matched.sort(key=lambda c: (order.get(c.kind, 9), c.at, c.ref_id))
    return tuple(matched)


def _render_under_budget(
    *,
    head_prefix: str,
    latest_quote: str | None,
    tail_note: str,
    earlier_wordings: Sequence[tuple[str, str]],
    understood_line: str | None,
    next_line: str | None,
    changes: Sequence[TopicChange],
    max_bytes: int,
) -> str:
    """Deterministic truncation ladder guaranteeing UTF-8 length <= ``max_bytes``."""
    ladders: tuple[tuple[int, int, int, int], ...] = (
        (140, 2, 95, 4),
        (110, 2, 75, 3),
        (85, 1, 65, 3),
        (65, 1, 50, 2),
        (50, 1, 40, 1),
        (40, 0, 0, 1),
    )
    best = ""
    for q_len, max_earlier, e_len, max_changes in ladders:
        lines: list[str] = []
        if latest_quote:
            line1 = f'{head_prefix}: "{_clip(latest_quote, q_len)}"'
        else:
            line1 = f"{head_prefix}."
        if tail_note:
            line1 = f"{line1} {tail_note}"
        lines.append(line1)

        if understood_line:
            lines.append(understood_line)
        if next_line:
            lines.append(next_line)
        if earlier_wordings and max_earlier > 0:
            chosen = earlier_wordings[:max_earlier]
            parts = [f'({age}) "{_clip(txt, e_len)}"' for age, txt in chosen]
            lines.append("Came up earlier: " + "; ".join(parts) + ".")
        if changes and max_changes > 0:
            shown = [c.summary for c in changes[:max_changes]]
            suffix = "; and more" if len(changes) > max_changes else ""
            lines.append("New since then: " + "; ".join(shown) + suffix + ".")

        candidate = "\n".join(lines)
        best = candidate
        if _utf8_len(candidate) <= max_bytes:
            return candidate

    # Final hard UTF-8 byte clamp (never splits a multi-byte UTF-8 character)
    encoded = best.encode("utf-8")
    if len(encoded) <= max_bytes:
        return best
    clipped = encoded[: max(0, max_bytes - 3)].decode("utf-8", errors="ignore").rstrip()
    return clipped + "…" if max_bytes >= 3 else clipped


def build_resume_brief(
    repo: Repo,
    *,
    questions: Sequence[Mapping[str, object]],
    marks: Mapping[str, Mapping[str, object]] = (),  # type: ignore[assignment]
    changes_since: Sequence[TopicChange] = (),
    today: _dt.date,
    focus_unit: str | None = None,
    focus_topic: str | None = None,
    resume_pointer: Mapping[str, object] | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> ResumeBriefResult:
    """Build a compact <= 1,000-byte "Where was I, what is new since" brief."""
    marks_map: Mapping[str, Mapping[str, object]] = marks if isinstance(marks, Mapping) else {}
    idx = _build_repo_index(repo)
    cutoff = today - _dt.timedelta(days=QUESTION_KEEP_DAYS)

    # 1. Resolve all in-window questions, newest first
    resolved: list[_ResolvedQuestion] = []
    for raw in questions:
        moment = _parse_iso_dt(raw.get("at"))
        if moment is None:
            continue
        q_day = moment.date()
        if q_day < cutoff:
            continue
        topic, unit_ids = resolve_question_topic(raw, repo, preferred_unit=focus_unit, _idx=idx)
        text = " ".join(str(raw.get("text") or "").split())
        page_raw = raw.get("page")
        page = str(page_raw).strip() if isinstance(page_raw, str) and page_raw.strip() else None
        ended_raw = raw.get("ended")
        ended = str(ended_raw).strip() if isinstance(ended_raw, str) and ended_raw.strip() else None
        resolved.append(_ResolvedQuestion(
            record=raw,
            moment=moment,
            day=q_day,
            topic=topic,
            unit_ids=unit_ids,
            text=text,
            page=page,
            ended=ended,
        ))
    resolved.sort(key=lambda r: r.moment, reverse=True)

    # 2. Scope by focus_topic or focus_unit (survives cross-lecture detours!)
    scoped: list[_ResolvedQuestion]
    if focus_topic:
        scoped = [r for r in resolved if _topics_match(focus_topic, r.topic, idx)]
    elif focus_unit:
        scoped = [r for r in resolved if focus_unit in r.unit_ids]
    else:
        scoped = resolved

    # 3. Empty / fallback pointer path
    if not scoped:
        anchor_topic = focus_topic
        anchor_unit = focus_unit
        if anchor_unit is None and isinstance(resume_pointer, Mapping):
            u_raw = resume_pointer.get("unit_id")
            if isinstance(u_raw, str) and u_raw:
                anchor_unit = u_raw
        label, u_label = _topic_and_unit_display(repo, anchor_topic, anchor_unit, idx)
        rel_changes = _relevant_changes(
            changes_since,
            anchor_moment=None,
            anchor_topic=anchor_topic,
            anchor_unit=anchor_unit,
            idx=idx,
        )
        if anchor_unit or anchor_topic:
            place = ", ".join(p for p in (label, u_label) if p) or str(anchor_unit or anchor_topic)
            head = f"No recent questions logged for {place}"
            mode = "fallback_pointer"
            text = _render_under_budget(
                head_prefix=head,
                latest_quote=None,
                tail_note="",
                earlier_wordings=(),
                understood_line=None,
                next_line=None,
                changes=rel_changes,
                max_bytes=max_bytes,
            )
        else:
            mode = "empty"
            text = ""
        return ResumeBriefResult(
            text=text,
            byte_length=_utf8_len(text),
            mode=mode,
            anchor_topic=anchor_topic,
            anchor_label=label,
            anchor_unit_id=anchor_unit,
            anchor_unit_label=u_label,
            anchor_at=None,
            relative_age=None,
            anchor_page=None,
            earlier_wordings=(),
            understood_age=None,
            next_step_title=None,
            changes_included=rel_changes,
        )

    # 4. Anchor on newest in-scope question
    anchor = scoped[0]
    anchor_topic = focus_topic or anchor.topic
    anchor_unit = focus_unit or (anchor.unit_ids[0] if anchor.unit_ids else None)
    anchor_label, anchor_unit_label = _topic_and_unit_display(repo, anchor_topic, anchor_unit, idx)
    rel_age = format_relative_age(anchor.day, today)

    # 5. Check StudyStore understood marks on anchor_topic (or its covering point)
    latest_mark_day = _mark_day_for_topic(anchor_topic, idx, marks_map)

    understood_since = latest_mark_day is not None and latest_mark_day >= anchor.day
    understood_age = format_relative_age(latest_mark_day, today) if understood_since and latest_mark_day is not None else None

    # 6. Gather earlier distinct wordings on the same topic (NOT after understood_since)
    earlier_wordings: list[tuple[str, str]] = []
    if not understood_since and anchor_topic:
        seen_folded: set[str] = {_fold_text(anchor.text)}
        for cand in resolved[1:]:
            if cand is anchor:
                continue
            if not _topics_match(anchor_topic, cand.topic, idx):
                continue
            # If Aram marked this understood earlier and then came back with a fresh question,
            # ignore questions from before that earlier understood mark.
            if latest_mark_day is not None and cand.day <= latest_mark_day:
                continue
            folded_c = _fold_text(cand.text)
            if not folded_c or folded_c in seen_folded:
                continue
            seen_folded.add(folded_c)
            earlier_wordings.append((format_relative_age(cand.day, today), cand.text))

    # 7. Filter H1 / receipt changes strictly to what touches this topic/lecture since anchor
    rel_changes = _relevant_changes(
        changes_since,
        anchor_moment=anchor.moment,
        anchor_topic=anchor_topic,
        anchor_unit=anchor_unit,
        idx=idx,
    )

    # 8. Compose crisp, non-judgmental, date-free, stats-free text <= max_bytes
    header_parts = [p for p in (anchor_label, anchor_unit_label, anchor.page) if p]
    where_clause = ", ".join(header_parts) if header_parts else "your last topic"
    head_prefix = f"Where you were ({rel_age}): {where_clause}"

    tail_note = ""
    understood_line: str | None = None
    next_step_title: str | None = None
    next_line: str | None = None

    if understood_since and understood_age is not None:
        understood_line = f"Marked understood {understood_age}."
        next_step_title = _next_unmarked_point(anchor_unit, anchor_topic, idx, marks_map)
        if next_step_title:
            where_next = f" in {anchor_unit_label}" if anchor_unit_label else ""
            next_line = f"Next{where_next}: {_clip(next_step_title, 70)}."
        latest_quote = None
        mode = "understood_since"
    else:
        latest_quote = anchor.text
        if anchor.ended == "trying":
            tail_note = "You were trying it yourself."
        mode = "active"

    text = _render_under_budget(
        head_prefix=head_prefix,
        latest_quote=latest_quote,
        tail_note=tail_note,
        earlier_wordings=earlier_wordings,
        understood_line=understood_line,
        next_line=next_line,
        changes=rel_changes,
        max_bytes=max_bytes,
    )

    return ResumeBriefResult(
        text=text,
        byte_length=_utf8_len(text),
        mode=mode,
        anchor_topic=anchor_topic,
        anchor_label=anchor_label,
        anchor_unit_id=anchor_unit,
        anchor_unit_label=anchor_unit_label,
        anchor_at=anchor.moment.isoformat(),
        relative_age=rel_age,
        anchor_page=anchor.page,
        earlier_wordings=tuple(earlier_wordings),
        understood_age=understood_age,
        next_step_title=next_step_title,
        changes_included=rel_changes,
    )
