"""Surrounding context for topics and lectures (places, relations, exercises, steps).

Computes plain JSON-safe view dicts over loaded canonical state so CLI replies,
the chat helper, and later the Obsidian UI read one shared truth without coupling
to any renderer or output format.
"""

from __future__ import annotations

import collections
import math
import re
import urllib.parse
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from learning_os.domain import note_form
from learning_os.domain.curriculum.stages import stage_concepts, stage_node
from learning_os.domain.material_refs import unit_routes
from learning_os.domain.practice import (
    PracticeItem,
    exercise_title,
    extract_items,
    private_practice_item,
)
from learning_os.domain.relations import stands_on
from learning_os.domain.snapshot import Note, Repo
from learning_os.domain.topic_names import (
    ANGLES,
    KIND,
    OTHER,
    TopicNameIndex,
    build_topic_index,
    cut,
    find,
    fold,
    named_lecture,
    names,
    names_topic,
    nearest,
    recognise,
    unit_name,
)
from learning_os.store.materials.presentation import material_open_url
from learning_os.store.materials.resolution import resolve_route_material_files
from learning_os.store.materials.search_index import GenerationError, open_index
from learning_os.store.materials.slices import parse_locator_page_ranges
from learning_os.store.receipt_chain import sha256_file

WHO: dict[str, str] = {
    "operator-drafted": "agent",
    "user": "yours",
    "mixed": "yours and agent",
    "external": "someone else",
}

_PAGE_NUM_RE = re.compile(r"(?:pp?\.|slides?|pages?)\s*(\d+)", re.I)
_PAGE_RANGE_RE = re.compile(r"(?:pp?\.|slides?|pages?)\s*(\d+)\s*[-–]\s*(\d+)", re.I)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_LINKED_NOTE_RE = re.compile(r"\]\([^)]*?(note-[a-z0-9-]+)\.md\)")
_PATH_PREFIX_RE = re.compile(r"^(?:[\w.\- ]+/)+")


def _as_data(item: object) -> dict[str, object]:
    data = getattr(item, "data", None)
    if isinstance(data, dict):
        return data
    if isinstance(item, dict):
        return item
    return {}


def _str_list(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [x for x in raw if isinstance(x, str)]


def pages(loc: str | None) -> int:
    """Span length heuristic in pages for place ordering."""
    locator = loc or ""
    rng = _PAGE_RANGE_RE.search(locator)
    if rng:
        return int(rng.group(2)) - int(rng.group(1)) + 1
    nums = _PAGE_NUM_RE.findall(locator)
    return 1 if nums else 999


def where(route: Mapping[str, object]) -> str:
    """Short locator display with leading folder prefixes stripped."""
    loc = " ".join(str(route.get("locator") or "").split())
    return cut(_PATH_PREFIX_RE.sub("", loc), 70)


def task_line(prompt: str, label: str) -> str:
    """Prompt-safe one-line summary of an exercise item (never solutions)."""
    first_para = prompt.split("\n\n")[0]
    cleaned = re.sub(r"[*_`#>]", "", first_para).replace(label + ".", "", 1)
    return cut(cleaned, 90)


def _task_sort_key(item: PracticeItem) -> tuple[str, int]:
    digits = re.sub(r"\D", "", item.label)
    return re.sub(r"\d", "", item.label), int(digits) if digits else 0


def _private_practice_line(item: PracticeItem) -> str:
    return f"{task_line(item.prompt, item.label)} · solution unchecked"


def _private_record_topics(s: Surroundings, about: str) -> set[str]:
    if about in s.concepts:
        return {about}
    for nodes in s.points.values():
        for node in nodes:
            if node.get("id") == about:
                return set(_str_list(node.get("concept_ids")))
    return set()


def _private_record_lecture(s: Surroundings, record: Mapping[str, object], uid: str) -> bool:
    about = str(record.get("about") or "")
    if about == uid:
        return True
    unit = s.units.get(uid) or {}
    kmap = unit.get("knowledge_map")
    nodes = kmap.get("nodes") if isinstance(kmap, Mapping) else []
    node_ids: set[str] = set()
    node_concepts: set[str] = set()
    for node in nodes if isinstance(nodes, list) else []:
        if not isinstance(node, Mapping):
            continue
        node_id = node.get("id")
        if isinstance(node_id, str):
            node_ids.add(node_id)
        node_concepts.update(_str_list(node.get("concept_ids")))
    if about in node_ids:
        return True
    return about in s.concepts and about in node_concepts


def _private_practice_blocks(
    s: Surroundings,
    records: Sequence[Mapping[str, object]],
    *,
    topic: str | None = None,
    lecture: str | None = None,
) -> list[dict[str, object]]:
    blocks: list[dict[str, object]] = []
    for raw in sorted(records, key=lambda row: str(row.get("id") or "")):
        record = dict(raw)
        if record.get("status") != "active":
            continue
        about = str(record.get("about") or "")
        if topic is not None and topic not in _private_record_topics(s, about):
            continue
        if lecture is not None and not _private_record_lecture(s, record, lecture):
            continue
        item = private_practice_item(record)
        record_id = str(record.get("id") or "")
        blocks.append({
            "title": exercise_title(
                record.get("number"), str(record.get("task") or ""),
            ),
            "private": True,
            "id": record_id,
            "items": [{
                "label": item.label,
                "line": _private_practice_line(item),
            }],
        })
    return blocks


@dataclass
class Surroundings:
    """Shared indexed view over one immutable repository snapshot."""

    repo: Repo
    concepts: dict[str, dict[str, object]]
    index: TopicNameIndex
    units: dict[str, dict[str, object]]
    places: dict[str, dict[str, object]]
    unit_places: dict[str, list[str]]
    steps: dict[str, list[dict[str, object]]]
    points: dict[str, list[dict[str, object]]]
    module_order: dict[str, tuple[str, int]]
    prepare: set[str]
    steps_of: dict[str, list[tuple[str, dict[str, object]]]]
    place_text: dict[str, str]
    tasks: dict[str, tuple[Note, list[PracticeItem]]]
    _named_cache: dict[str, set[str]] = field(default_factory=dict)


def build_surroundings(repo: Repo) -> Surroundings:
    """Construct indexed lookup structures from a loaded ``Repo``."""
    concepts: dict[str, dict[str, object]] = {
        cid: dict(cdata) for cid, cdata in repo.concepts.items() if not cdata.get("deprecated")
    }
    index = build_topic_index(concepts)
    units: dict[str, dict[str, object]] = {uid: dict(u.data) for uid, u in repo.units.items()}
    maps = getattr(repo, "source_maps", None)
    if not isinstance(maps, Mapping):
        maps = getattr(repo, "module_source_maps", {})
    places: dict[str, dict[str, object]] = {}
    unit_places: dict[str, list[str]] = collections.defaultdict(list)
    for uid, u in repo.units.items():
        sm = maps.get(u.module_id) if isinstance(maps, Mapping) else None
        if sm is None:
            continue
        for route in unit_routes(_as_data(sm), u.module_id, uid):
            rid = str(route["id"])
            places[rid] = {**route, "unit": uid}
            unit_places[uid].append(rid)

    steps: dict[str, list[dict[str, object]]] = collections.defaultdict(list)
    for sm in repo.study_maps.values():
        data = _as_data(sm)
        raw_uid = data.get("unit_id")
        if not isinstance(raw_uid, str):
            continue
        raw_stages = data.get("stages")
        unit_data = units.get(raw_uid)
        normalized: list[dict[str, object]] = []
        for stage in raw_stages if isinstance(raw_stages, list) else []:
            if not isinstance(stage, dict):
                continue
            stage_copy = dict(stage)
            effective = stage_concepts(stage_copy, unit_data)
            if effective is not None:
                stage_copy["concepts"] = effective
            normalized.append(stage_copy)
        steps[raw_uid] = normalized

    points: dict[str, list[dict[str, object]]] = {}
    for uid, unit in units.items():
        kmap = unit.get("knowledge_map")
        raw_nodes = kmap.get("nodes") if isinstance(kmap, Mapping) else []
        points[uid] = [node for node in (raw_nodes or []) if isinstance(node, dict)]

    module_order: dict[str, tuple[str, int]] = {}
    for uid, unit in units.items():
        raw_order = unit.get("order")
        order_val = raw_order if isinstance(raw_order, int) else 0
        module_order[uid] = (str(unit.get("module_id") or ""), order_val)

    teaching = {
        unit.get("module_id") for unit in units.values() if unit.get("kind") in ("lecture", "topic")
    }
    prepare = {
        uid
        for uid, unit in units.items()
        if unit.get("kind") == "exam-block" and unit.get("module_id") in teaching
    }

    steps_of: dict[str, list[tuple[str, dict[str, object]]]] = collections.defaultdict(list)
    for uid in units:
        for stage in steps.get(uid, []):
            for cid in _str_list(stage.get("concepts")):
                steps_of[cid].append((uid, stage))

    place_text: dict[str, str] = {
        rid: " ".join(str(r.get(k) or "") for k in ("title", "angle", "angle_detail"))
        for rid, r in places.items()
    }

    tasks: dict[str, tuple[Note, list[PracticeItem]]] = {}
    for nid, note in repo.notes.items():
        if note.meta.get("state") == "deprecated":
            continue
        role = note.meta.get("role")
        if role in ("exercise-bank", "mock-exam"):
            extracted = extract_items(nid, str(role), note.body).items
            tasks[nid] = (note, sorted(extracted, key=_task_sort_key))

    return Surroundings(
        repo=repo,
        concepts=concepts,
        index=index,
        units=units,
        places=places,
        unit_places=dict(unit_places),
        steps=dict(steps),
        points=points,
        module_order=module_order,
        prepare=prepare,
        steps_of=dict(steps_of),
        place_text=place_text,
        tasks=tasks,
    )


def _step_places(s: Surroundings, stage: Mapping[str, object]) -> list[str]:
    out: list[str] = []
    raw_resources = stage.get("resources")
    for res in raw_resources if isinstance(raw_resources, list) else []:
        if not isinstance(res, dict):
            continue
        rid = res.get("route_id")
        if rid is None and isinstance(res.get("material_ref"), dict):
            rid = res["material_ref"].get("route_id")
        if isinstance(rid, str) and rid in s.places:
            out.append(rid)
    return out


def linked_points(s: Surroundings, cid: str) -> list[tuple[str, str, bool, str | None]]:
    """Return ``(unit_id, point_title, certain, point_id)`` tuples for ``cid``."""
    out: list[tuple[str, str, bool, str | None]] = []
    for uid in s.units:
        if uid in s.prepare:
            continue
        unit_pts = s.points.get(uid, [])
        for node in unit_pts:
            if cid in _str_list(node.get("concept_ids")):
                out.append((uid, str(node["title"]), True, str(node["id"])))
        done = {point_id for u2, _, _, point_id in out if u2 == uid and point_id is not None}
        unit_data = s.units.get(uid)
        for stage in s.steps.get(uid, []):
            if cid not in _str_list(stage.get("concepts")):
                continue
            st_title = str(stage.get("title") or "")
            hit = stage_node(stage, unit_data)
            if (
                hit is not None
                and hit.get("concept_ids") is None
                and str(hit.get("id")) not in done
            ):
                out.append((uid, str(hit.get("title") or ""), False, str(hit.get("id"))))
                done.add(str(hit.get("id")))
            elif hit is None:
                out.append((uid, st_title, False, None))
    return out


def named_places(s: Surroundings, cid: str) -> set[str]:
    """Return route IDs whose metadata text explicitly names ``cid``."""
    if cid not in s._named_cache:
        there = {uid for uid, *_ in linked_points(s, cid)}
        pats = s.index.patterns.get(cid, ())
        s._named_cache[cid] = {
            rid
            for rid, text in s.place_text.items()
            if names_topic(pats, text, taught=(s.places[rid]["unit"] in there))
        }
    return s._named_cache[cid]


def place_rows(
    s: Surroundings, cid: str, open_unit: str | None
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Return sorted ``(direct_places, indirect_places)`` for ``cid``."""
    links = linked_points(s, cid)
    sure = {pid for _, _, ok, pid in links if ok and pid}
    maybe = {pid for _, _, ok, pid in links if not ok and pid}
    teaches = {uid for uid, *_ in links}
    cls: dict[str, int] = {}
    for rid in named_places(s, cid):
        cls[rid] = 0 if s.places[rid]["unit"] in teaches else 2
    for rid, route in s.places.items():
        covers = set(_str_list(route.get("covers")))
        if covers & sure:
            cls[rid] = 0
        elif covers & maybe:
            cls[rid] = min(cls.get(rid, 1), 1)

    def sort_key(rid: str) -> tuple[bool, int, bool, int, str]:
        route = s.places[rid]
        span = pages(str(route.get("locator") or "") if route.get("locator") else None)
        return (route["unit"] != open_unit, cls[rid], span >= 999, span, rid)

    indirect = {
        rid for _, stage in s.steps_of.get(cid, []) for rid in _step_places(s, stage)
    } - set(cls)
    return (
        [s.places[rid] for rid in sorted(cls, key=sort_key)],
        [s.places[rid] for rid in sorted(indirect)],
    )


def banks_of(s: Surroundings, uid: str) -> list[str]:
    """Return linked exercise banks / mock exams owned by ``uid``."""
    unit = s.units.get(uid) or {}
    artifacts = unit.get("artifacts")
    art = artifacts if isinstance(artifacts, Mapping) else {}
    other = art.get("other")
    raw: list[object] = [
        art.get("exercise_bank"),
        art.get("mock_exam"),
        *(other if isinstance(other, list) else []),
    ]
    return [nid for nid in dict.fromkeys(x for x in raw if isinstance(x, str)) if nid in s.tasks]


def own_slides(s: Surroundings, uid: str) -> str:
    """Return display text for the unit's own primary source."""
    unit = s.units.get(uid) or {}
    raw_rows = unit.get("scope_sources")
    rows = raw_rows if isinstance(raw_rows, list) else []
    for kind in ("slides", "brief", "reference"):
        got = [
            " ".join(str(r.get("locator") or "").split())
            for r in rows
            if isinstance(r, Mapping) and r.get("authority") == kind and r.get("locator")
        ]
        if got:
            return cut(_PATH_PREFIX_RE.sub("", got[0]), 90)
    return "none recorded"


def tasks_naming(s: Surroundings, cid: str) -> list[tuple[str, list[str], str]]:
    """Return ``(note_title, item_labels, note_id)`` for tasks naming ``cid``."""
    out: list[tuple[str, list[str], str]] = []
    there = {bid for uid, *_ in linked_points(s, cid) for bid in banks_of(s, uid)}
    pats = s.index.patterns.get(cid, ())
    for nid, (note, items) in sorted(s.tasks.items()):
        hits = [
            item.label for item in items if names_topic(pats, item.prompt, taught=(nid in there))
        ]
        if len(items) == 1 and cid in _str_list(note.meta.get("concepts")):
            hits = [items[0].label]
        if hits:
            out.append((str(note.meta["title"]), hits, nid))
    return out


def relations(
    s: Surroundings, cid: str, open_unit: str | None
) -> list[tuple[str, str, object, object, str]]:
    """Return sorted active relation tuples ``(phrase, other_label, context, origin, pages)``."""
    near = {
        c for stage in s.steps.get(open_unit or "", []) for c in _str_list(stage.get("concepts"))
    }
    rows: list[tuple[int, bool, str, str, str, object, object, str]] = []
    for rel in s.repo.relations:
        if rel.get("status", "active") in ("retracted", "vetoed"):
            continue
        if cid not in (rel.get("from"), rel.get("to")):
            continue
        is_from = rel.get("from") == cid
        other_obj = rel.get("to") if is_from else rel.get("from")
        if not isinstance(other_obj, str) or other_obj not in s.concepts:
            continue
        rel_type = str(rel.get("type") or "")
        from_phrase, to_phrase, rank = KIND[rel_type]
        other_label = str(s.concepts[other_obj]["label"])
        rows.append(
            (
                rank,
                other_obj not in near,
                fold(other_label),
                from_phrase if is_from else to_phrase,
                other_label,
                rel.get("context"),
                rel.get("origin"),
                stands_on(rel),
            )
        )
    rows.sort(
        key=lambda row: (
            row[0],
            row[1],
            row[2],
            row[3],
            row[4],
            str(row[5] or ""),
            str(row[6] or ""),
        )
    )
    return [row[3:] for row in rows]


def where_you_are(s: Surroundings, uid: str) -> dict[str, object]:
    """Return plain status facts about marked steps in ``uid``."""
    stages = s.steps.get(uid, [])
    cur = next(
        (
            (idx, st)
            for idx, st in enumerate(stages, 1)
            if st.get("status") in ("in-progress", "active")
        ),
        None,
    )
    done = sum(1 for st in stages if st.get("status") in ("done", "completed"))
    if cur is not None:
        return {
            "state": "active",
            "active_step": cur[0],
            "total_steps": len(stages),
            "title": str(cur[1].get("title") or ""),
            "done_count": done,
        }
    return {
        "state": "done" if done else "none",
        "active_step": None,
        "total_steps": len(stages),
        "title": None,
        "done_count": done,
    }


def topic_view(
    s: Surroundings,
    cid: str,
    *,
    open_unit: str | None = None,
    word: str | None = None,
) -> dict[str, object]:
    """Build plain JSON-safe view data for a topic."""
    label, first, _ = names(s.concepts[cid])
    concept = s.concepts[cid]
    by: collections.OrderedDict[str, list[dict[str, object]]] = collections.OrderedDict()
    sorted_links = sorted(
        linked_points(s, cid),
        key=lambda row: (row[0] != open_unit, s.module_order[row[0]]),
    )
    for uid, title, ok, _ in sorted_links:
        by.setdefault(uid, []).append({"title": title, "certain": ok})

    taught_in = [
        {
            "unit_id": uid,
            "unit_name": unit_name(s.units[uid]["title"]),
            "open_now": uid == open_unit,
            "points": pts,
        }
        for uid, pts in by.items()
    ]

    rels = [
        {
            "phrase": phrase,
            "other": other,
            "reason": str(why) if why is not None else None,
            "origin": str(origin) if origin is not None else None,
            "is_guess": origin == "aram" and str(why).startswith("Guess"),
            "pages": pages,
        }
        for phrase, other, why, origin, pages in relations(s, cid, open_unit)
    ]

    direct, indirect = place_rows(s, cid, open_unit)
    direct_rows = [
        {
            "id": str(r["id"]),
            "depth": r.get("depth"),
            "title": str(r.get("title") or ""),
            "where": where(r),
            "angle": str(r.get("angle") or "") if r.get("angle") is not None else None,
        }
        for r in direct
    ]
    direct_counts = collections.Counter(r.get("depth") for r in direct)
    indirect_counts = collections.Counter(r.get("depth") for r in indirect)
    missing_angles = [a for a in ANGLES if not direct_counts[a] and not indirect_counts[a]]
    unassessed = int(direct_counts["unassessed"] + indirect_counts["unassessed"])
    indirect_by_angle = [
        {"angle": a, "count": int(indirect_counts[a])}
        for a in (*ANGLES, *OTHER)
        if indirect_counts[a]
    ]

    open_unit_data = s.units.get(open_unit or "") or {}
    artifacts = open_unit_data.get("artifacts")
    own_notes: set[str] = set()
    if isinstance(artifacts, Mapping):
        for val in artifacts.values():
            if isinstance(val, list):
                own_notes.update(x for x in val if isinstance(x, str))
            elif isinstance(val, str):
                own_notes.add(val)

    def _note_sort_key(
        entry: tuple[str, Note],
    ) -> tuple[bool, bool, bool, str]:
        nid, note = entry
        cids = _str_list(note.meta.get("concepts"))
        first_cid = cids[0] if cids else None
        return (
            nid not in own_notes,
            note.meta.get("role") == "crosswalk",
            first_cid != cid,
            nid,
        )

    ordered_notes = sorted(s.repo.notes.items(), key=_note_sort_key)
    notes_rows = [
        {
            "title": str(note.meta["title"]),
            "authorship": WHO.get(str(note.meta.get("authorship") or ""), "?"),
            "id": nid,
        }
        for nid, note in ordered_notes
        if cid in _str_list(note.meta.get("concepts"))
        and note.meta.get("role") not in ("exercise-bank", "mock-exam")
        and note.meta.get("state") != "deprecated"
    ]

    exercises = [
        {"title": title, "labels": labels, "id": nid} for title, labels, nid in tasks_naming(s, cid)
    ]
    disagreements: list[dict[str, str]] = []
    for nid, note in ordered_notes:
        if note.meta.get("state") == "deprecated":
            continue
        for line in note_form.disagreements(note.body or ""):
            named = [s.repo.notes[other] for other in _LINKED_NOTE_RE.findall(line) if other in s.repo.notes]
            if any(side.meta.get("state") == "deprecated" for side in named):
                continue  # He took the other side back: nothing is left to disagree with.
            # Shown from both sides, under the topics the reason names: a lecture note has twenty.
            said = _MARKDOWN_LINK_RE.sub("", line)
            for side in (note, *named):
                topics = _str_list(side.meta.get("concepts"))
                about = [
                    topic for topic in topics
                    if names_topic(s.index.patterns.get(topic, ()), said, taught=True)
                ]
                if cid in (about or topics[:1]):
                    disagreements.append({
                        "id": nid, "title": str(note.meta["title"]),
                        "text": _MARKDOWN_LINK_RE.sub(r"\1", line),
                    })
                    break

    meaning_val = concept.get("description")
    return {
        "kind": "topic",
        "id": cid,
        "label": label,
        "first": first,
        "word": word,
        "meaning": str(meaning_val) if meaning_val is not None else None,
        "taught_in": taught_in,
        "connections": rels,
        "direct_places": direct_rows,
        "missing_angles": missing_angles,
        "unassessed_count": unassessed,
        "indirect_count": len(indirect),
        "indirect_by_angle": indirect_by_angle,
        "notes": notes_rows,
        "exercises": exercises,
        "disagreements": disagreements,
        "practice_place_count": int(direct_counts["practice"]),
    }


def lecture_view(s: Surroundings, uid: str) -> dict[str, object]:
    """Build plain JSON-safe view data for a lecture unit."""
    unit = s.units[uid]
    up_ids = s.unit_places.get(uid, [])
    pt_rows: list[dict[str, object]] = []
    for node in s.points.get(uid, []):
        raw_ids = node.get("concept_ids")
        explicit_empty = raw_ids == []
        mark = ""
        if raw_ids is None:
            node_id = str(node.get("id") or "")
            stage = next(
                (
                    st
                    for st in s.steps.get(uid, [])
                    if (hit := stage_node(st, unit)) is not None
                    and str(hit.get("id") or "") == node_id
                ),
                None,
            )
            ids = _str_list(stage.get("concepts")) if stage is not None else []
            mark = "?"
        else:
            ids = _str_list(raw_ids)
        topic_labels = [f"{s.concepts[cid]['label']}{mark}" for cid in ids[:3] if cid in s.concepts]
        nid = str(node["id"])
        cnt = collections.Counter(
            s.places[rid].get("depth")
            for rid in up_ids
            if nid in _str_list(s.places[rid].get("covers"))
        )
        pt_rows.append(
            {
                "title": str(node["title"]),
                "topics": topic_labels,
                "explicit_empty": explicit_empty,
                "counts": [int(cnt[a]) for a in ANGLES],
            }
        )

    banks = [
        {
            "title": str(s.tasks[bid][0].meta["title"]),
            "id": bid,
            "task_count": len(s.tasks[bid][1]),
        }
        for bid in banks_of(s, uid)
    ]
    practice_places = sum(1 for rid in up_ids if s.places[rid].get("depth") == "practice")
    return {
        "kind": "lecture",
        "id": uid,
        "title": str(unit["title"]),
        "unit_name": unit_name(unit["title"]),
        "own_slides": own_slides(s, uid),
        "points": pt_rows,
        "banks": banks,
        "practice_places": practice_places,
        "where_you_are": where_you_are(s, uid),
    }


def practice_view(
    s: Surroundings, cid: str, *, open_unit: str | None = None,
    private_exercises: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    """Build plain JSON-safe view data for exercises on a topic."""
    label = names(s.concepts[cid])[0]
    named = tasks_naming(s, cid)
    here = set(banks_of(s, open_unit)) if open_unit else set()
    named.sort(key=lambda row: (row[2] not in here, row[2]))

    named_blocks: list[dict[str, object]] = []
    for title, labels, nid in named:
        by_label = {item.label: item for item in s.tasks[nid][1]}
        named_blocks.append(
            {
                "title": title,
                "id": nid,
                "items": [
                    {
                        "label": lab,
                        "line": task_line(by_label[lab].prompt, lab),
                    }
                    for lab in labels
                ],
            }
        )
    named_blocks.extend(_private_practice_blocks(s, private_exercises, topic=cid))

    direct, _ = place_rows(s, cid, open_unit)
    pr_places = [
        {
            "id": str(r["id"]),
            "title": str(r.get("title") or ""),
            "where": where(r),
            "angle": str(r.get("angle") or "") if r.get("angle") is not None else None,
        }
        for r in direct
        if r.get("depth") == "practice"
    ]

    teach = list(collections.OrderedDict.fromkeys(u for u, *_ in linked_points(s, cid)))
    rest_items: list[dict[str, object]] = []
    if open_unit in teach and open_unit is not None:
        matched_pairs = {(row[2], lab) for row in named for lab in row[1]}
        for bid in banks_of(s, open_unit):
            note, items = s.tasks[bid]
            if note.meta.get("role") != "exercise-bank":
                continue
            for item in items:
                if (bid, item.label) not in matched_pairs:
                    rest_items.append(
                        {
                            "note_id": bid,
                            "label": item.label,
                            "line": task_line(item.prompt, item.label),
                        }
                    )

    others = []
    for uid in teach:
        if uid == open_unit:
            continue
        cnt = sum(len(s.tasks[bid][1]) for bid in banks_of(s, uid))
        if cnt:
            others.append(
                {
                    "unit_id": uid,
                    "unit_name": unit_name(s.units[uid]["title"]),
                    "count": cnt,
                }
            )

    whole = [
        {"title": str(note.meta["title"]), "id": nid}
        for nid, (note, items) in sorted(s.tasks.items())
        if not items and cid in _str_list(note.meta.get("concepts"))
    ]
    return {
        "kind": "practice_topic",
        "id": cid,
        "label": label,
        "named": named_blocks,
        "practice_places": pr_places,
        "open_lecture_rest": rest_items,
        "other_lectures": others,
        "whole": whole,
    }


def practice_lecture_view(
    s: Surroundings, uid: str, *, most: int = 40,
    private_exercises: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    """Build plain JSON-safe view data for exercises owned by a lecture."""
    banks: list[dict[str, object]] = []
    for bid in banks_of(s, uid):
        note, items = s.tasks[bid]
        banks.append(
            {
                "title": str(note.meta["title"]),
                "id": bid,
                "items": [
                    {"label": item.label, "line": task_line(item.prompt, item.label)}
                    for item in items
                ],
            }
        )
    banks.extend(_private_practice_blocks(s, private_exercises, lecture=uid))

    pr_raw = sorted(
        (
            s.places[rid]
            for rid in s.unit_places.get(uid, [])
            if s.places[rid].get("depth") == "practice"
        ),
        key=lambda r: (
            pages(str(r.get("locator") or "") if r.get("locator") else None),
            str(r["id"]),
        ),
    )
    pr_places = [
        {
            "id": str(r["id"]),
            "title": str(r.get("title") or ""),
            "where": where(r),
            "angle": str(r.get("angle") or "") if r.get("angle") is not None else None,
        }
        for r in pr_raw
    ]
    return {
        "kind": "practice_lecture",
        "id": uid,
        "title": str(s.units[uid]["title"]),
        "most": most,
        "banks": banks,
        "practice_places": pr_places,
    }


def nearest_topics(
    root: Path, asked: Sequence[Sequence[str]], index: TopicNameIndex
) -> list[list[str]]:
    """For each group of names the nearest topics, by spelling and by the pages of his files."""
    try:
        with open_index(root) as reader:
            pages = {
                cid: reader.pages_naming((label, *aliases))
                for cid, (label, _, aliases) in index.concepts.items()
            }
            mine = [reader.pages_naming(words) for words in asked]
    except GenerationError:
        pages, mine = {}, [frozenset() for _ in asked]
    return [
        nearest(words, index, {
            cid: len(own & have) / math.sqrt((len(own) + 5) * (len(have) + 5))
            for cid, have in pages.items()
        })
        for words, own in zip(asked, mine, strict=True)
    ]


def resolve_ask(
    s: Surroundings, word: str, *, open_unit: str | None = None
) -> tuple[str | None, str | None, str | None, list[str]]:
    """Resolve ``word`` as ID -> topic name -> lecture name -> nearest labels.

    Returns ``(kind, resolved_id, lookup_word, nearest_labels)``.
    ``lookup_word`` is ``None`` when resolved directly by canonical ID so
    ``Found through the word`` is only printed for non-ID lookups.
    """
    if word in s.concepts:
        return "topic", word, None, []
    if word in s.units:
        return "lecture", word, None, []
    cid = find(word, s.concepts, index=s.index)
    if cid is not None:
        return "topic", cid, word, []
    uid = named_lecture(word, s.units, open_unit)
    if uid is not None:
        return "lecture", uid, None, []
    near_ids = nearest_topics(s.repo.root, [[word]], s.index)[0]
    near_labels = [names(s.concepts[nid])[0] for nid in near_ids]
    return None, None, None, near_labels


def ask_inspect_view(
    s: Surroundings, word: str, *, open_unit: str | None = None
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """Return ``(item_view, None)`` or ``(None, refusal_info)`` for ``word``."""
    kind, resolved_id, lookup_word, near_labels = resolve_ask(s, word, open_unit=open_unit)
    if kind == "topic" and resolved_id is not None:
        return topic_view(s, resolved_id, open_unit=open_unit, word=lookup_word), None
    if kind == "lecture" and resolved_id is not None:
        return lecture_view(s, resolved_id), None
    return None, {"word": word, "nearest": near_labels}


def ask_practice_view(
    s: Surroundings, word: str, *, open_unit: str | None = None,
    private_exercises: Sequence[Mapping[str, object]] = (),
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """Return readable practice ``(item_view, None)`` or ``(None, refusal_info)``."""
    kind, resolved_id, _lookup_word, near_labels = resolve_ask(s, word, open_unit=open_unit)
    if kind == "topic" and resolved_id is not None:
        return practice_view(
            s, resolved_id, open_unit=open_unit,
            private_exercises=private_exercises,
        ), None
    if kind == "lecture" and resolved_id is not None:
        return practice_lecture_view(
            s, resolved_id, private_exercises=private_exercises,
        ), None
    return None, {"word": word, "nearest": near_labels}


def ordered_unit_points(s: Surroundings, uid: str) -> Sequence[Mapping[str, object]]:
    """Expose knowledge nodes of ``uid`` in canonical order."""
    return s.points.get(uid, ())


def lookup(
    s: Surroundings,
    message: str,
    *,
    open_unit: str | None = None,
    open_concept: str | None = None,
    explicit_unit: str | None = None,
    lecture_shown: str | None = None,
    topics_shown: Collection[str] = (),
) -> dict[str, object]:
    """Build pre-turn lookup view data (lecture and up to two recognised topics)."""
    fallback_unit = open_unit if isinstance(open_unit, str) and open_unit in s.units else None
    named = (
        explicit_unit
        if isinstance(explicit_unit, str) and explicit_unit in s.units
        else named_lecture(message, s.units, fallback_unit)
    )
    effective_unit = named or fallback_unit
    show_lecture = bool(effective_unit and effective_unit != lecture_shown)

    taught: set[str] = set()
    if effective_unit is not None:
        taught.update(
            cid
            for stage in s.steps.get(effective_unit, [])
            for cid in _str_list(stage.get("concepts"))
        )
        taught.update(
            cid
            for node in s.points.get(effective_unit, [])
            for cid in _str_list(node.get("concept_ids"))
        )

    recognised = recognise(message, s.concepts, taught=taught, index=s.index)
    found = [cid for cid, _word in recognised]
    if recognised:
        candidates: list[tuple[str, str | None]] = list(recognised)
    elif isinstance(open_concept, str) and open_concept in s.concepts:
        candidates = [(open_concept, None)]
    else:
        candidates = []

    already = set(topics_shown)
    topics = [
        topic_view(s, cid, open_unit=effective_unit, word=word)
        for cid, word in candidates
        if cid not in already
    ]
    return {
        "lecture_id": effective_unit,
        "show_lecture": show_lecture,
        "lecture": (
            lecture_view(s, effective_unit)
            if show_lecture and effective_unit is not None
            else None
        ),
        "topics": topics,
        "found": found,
    }


def _place_link(s: Surroundings, route: Mapping[str, object]) -> str | None:
    files = resolve_route_material_files(s.repo, dict(route))
    got = parse_locator_page_ranges(str(route.get("locator") or ""))
    first = min((a for a, _ in got), default=None) if got else None
    if len(files) == 1 and str(files[0].path).endswith(".pdf"):
        try:
            digest = sha256_file(files[0].path)
            return material_open_url(digest, first or 1)
        except OSError:
            pass
    url = route.get("url")
    return str(url) if isinstance(url, str) and url else None


def _note_link(s: Surroundings, nid: str) -> str:
    core = s.repo.root.resolve()
    rel = s.repo.notes[nid].path.resolve().relative_to(core).as_posix().removesuffix(".md")
    return "obsidian://open?" + urllib.parse.urlencode(
        {"vault": core.name, "file": rel}, quote_via=urllib.parse.quote
    )


def point_for_about(
    s: Surroundings, about: str, open_unit: str | None = None
) -> tuple[str, dict[str, object]] | None:
    """Resolve a lecture knowledge-map point by ID or title."""
    needle_fold = fold(about)
    units_order = (
        [open_unit, *(uid for uid in sorted(s.points) if uid != open_unit)]
        if open_unit is not None
        else sorted(s.points)
    )
    for uid in units_order:
        if open_unit is not None and uid != open_unit:
            continue
        for node in s.points.get(uid, ()):
            if node.get("id") == about or fold(str(node.get("title") or "")) == needle_fold:
                return uid, node
    return None


def point_by_key(s: Surroundings, key: str) -> tuple[str, dict[str, object]] | None:
    """Resolve a serialized ``point:<unit_id>:<point_id>`` key stored in ``shown``."""
    if not key.startswith("point:"):
        return None
    rest = key.removeprefix("point:")
    uid, sep, pid = rest.partition(":")
    if not sep:
        return None
    for node in s.points.get(uid, ()):
        if node.get("id") == pid:
            return uid, node
    return None


def unit_is_academic(s: Surroundings, uid: str) -> bool:
    """Return True when ``uid`` belongs to a module with ``kind == 'academic'``."""
    unit = s.units.get(uid)
    if unit is None:
        return False
    mid = str(unit.get("module_id") or "")
    mod = s.repo.modules.get(mid)
    mod_data = getattr(mod, "data", mod)
    return isinstance(mod_data, Mapping) and mod_data.get("kind") == "academic"


def topic_is_academic(s: Surroundings, cid: str) -> bool:
    """Return True when ``cid`` is taught in at least one ``academic`` module."""
    return any(unit_is_academic(s, uid) for uid, *_ in linked_points(s, cid))


def resolve_four_lines_target(
    s: Surroundings,
    *,
    about: str | None,
    skip: str | None,
    open_unit: str | None,
    looked_topics: Sequence[str],
) -> tuple[str | None, tuple[str, dict[str, object]] | None, bool, bool]:
    """Return ``(cid, point, is_academic, suppressed_by_skip)`` per REPLIES §9.2 and §9.3."""
    if skip in ("trying", "only-this"):
        return None, None, False, True

    cid: str | None = None
    point: tuple[str, dict[str, object]] | None = None
    clean_about = about.strip() if isinstance(about, str) and about.strip() else None

    if skip == "no-topic":
        fallback = next((c for c in looked_topics if c in s.concepts), None)
        if fallback is None:
            return None, None, False, True
        cid = fallback
    else:
        if clean_about is not None:
            cid = find(clean_about, s.concepts, index=s.index)
            if cid is None:
                point = point_for_about(s, clean_about, open_unit)
        if cid is None and point is None:
            cid = next((c for c in looked_topics if c in s.concepts), None)

    if cid is not None:
        return cid, None, topic_is_academic(s, cid), False
    if point is not None:
        uid, node = point
        academic = unit_is_academic(s, uid) or any(
            topic_is_academic(s, c) for c in _str_list(node.get("concept_ids")) if c in s.concepts
        )
        return None, point, academic, False
    return None, None, False, False


def four_lines_view(
    s: Surroundings,
    *,
    cid: str | None = None,
    point: tuple[str, dict[str, object]] | None = None,
    open_unit: str | None = None,
    worth: str | None = None,
    lang: str = "en",
    first_names: bool = False,
) -> dict[str, object]:
    """Build plain JSON-safe view data for the four answer lines."""
    near = open_unit
    if point is not None:
        uid, node = point
        pid = str(node["id"])
        direct = [
            s.places[rid]
            for rid in s.unit_places.get(uid, [])
            if pid in _str_list(s.places[rid].get("covers"))
        ]
        indirect: list[dict[str, object]] = []
        topics = [c for c in _str_list(node.get("concept_ids")) if c in s.concepts]
        title = str(node["title"])
        near = uid
        naming: set[str] = set()
        key = f"point:{uid}:{pid}"
    else:
        assert cid is not None
        direct, indirect = place_rows(s, cid, open_unit)
        topics = [cid]
        label, first, _ = names(s.concepts[cid])
        title = (first or label) if (lang == "de" and first_names) else label
        naming = named_places(s, cid)
        key = cid

    topic_labels = {str(s.concepts[t]["label"]) for t in topics}
    rel_rows = [
        row
        for c in topics
        for row in relations(s, c, open_unit)
        if row[1] not in topic_labels
    ]
    by_label = {str(s.concepts[c]["label"]): c for c in s.concepts}
    connects_rows: list[dict[str, object]] = []
    for phrase, other, why, *_ in rel_rows[:3]:
        other_cid = by_label[other]
        german = names(s.concepts[other_cid])[1]
        connects_rows.append(
            {
                "phrase": phrase,
                "other": other,
                "german": german,
                "why": str(why) if why else None,
            }
        )

    pr = [r for r in direct if r.get("depth") == "practice"]
    here = banks_of(s, near) if near else []
    named = [item for c in topics for item in tasks_naming(s, c)]
    named.sort(key=lambda item: (item[2] not in here, item[2]))

    practise_named: dict[str, object] | None = None
    practise_here_bank: dict[str, object] | None = None
    if named:
        bank_title, labels, nid = named[0]
        practise_named = {
            "title": bank_title,
            "labels": labels,
            "url": _note_link(s, nid),
        }
    elif here and (point is not None or (cid is not None and near in {u for u, *_ in linked_points(s, cid)})):
        first_bank = here[0]
        practise_here_bank = {
            "title": str(s.tasks[first_bank][0].meta["title"]),
            "url": _note_link(s, first_bank),
        }

    practise_first_place: dict[str, object] | None = None
    if pr and not (practise_named or practise_here_bank):
        practise_first_place = {
            "title": str(pr[0].get("title") or ""),
            "url": _place_link(s, pr[0]),
        }

    order = ("intuition", "derivation", "implementation", "practice", "course-aligned")
    pick = s.places.get(worth) if isinstance(worth, str) else None
    if pick is None:
        pick = next(
            (
                r
                for ok in (True, False)
                for angle in order
                for r in direct
                if r.get("depth") == angle and (r["id"] in naming) == ok
            ),
            None,
        )
    worth_place: dict[str, object] | None = None
    if pick is not None:
        worth_place = {
            "title": str(pick.get("title") or ""),
            "url": _place_link(s, pick),
            "where": where(pick),
            "angle": str(pick.get("angle") or "") if pick.get("angle") is not None else "",
        }

    cnt = collections.Counter(r.get("depth") for r in direct)
    ind = collections.Counter(r.get("depth") for r in indirect)
    have = [{"angle": angle, "count": int(cnt[angle])} for angle in ANGLES if cnt[angle]]
    miss = [angle for angle in ANGLES if not cnt[angle] and not ind[angle]]
    unassessed = int(cnt["unassessed"] + ind["unassessed"])

    return {
        "key": key,
        "title": title,
        "lang": lang,
        "first_names": first_names,
        "connects": connects_rows,
        "connects_more": max(0, len(rel_rows) - 3),
        "practise_named": practise_named,
        "practise_here_bank": practise_here_bank,
        "practise_places_count": len(pr),
        "practise_first_place": practise_first_place,
        "worth_place": worth_place,
        "angles_have": have,
        "angles_missing": miss,
        "angles_unassessed": unassessed,
    }
