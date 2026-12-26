"""Deterministic JSON Canvas board templates (P2, ADR-024, ADR-025).

Core publishes templates under ``generated/atlas/`` and the board catalog in
the manifest. Core never writes the editable ``boards/`` namespace; the UI
owns working copies there (P3).

- ``global`` (`global/atlas.canvas`) lays out every active non-deprecated
  concept and active relation, initially grouped by layout-only domain boxes.
- ``domain`` (`domain/<id>.canvas`) provides overlapping per-domain lenses
  with bounded 1-hop cross-scope neighbours.
- ``module`` boards put the concepts of each main area into one box.
- ``semester`` and ``module`` boards include active scoped concepts, bounded
  1-hop external neighbours (`los-external-`), overflow links, and in-scope
  units' lecture knowledge maps (``unit.yaml`` ``knowledge_map``).
- The catalog's ``concept_count`` and ``relation_count`` count in-scope Atlas
  records only.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TypedDict, cast
from urllib.parse import urlencode

from learning_os.derive.projection.atlas import (
    ATLAS_COLLECTION_DOMAIN,
    ATLAS_DOMAINS,
    DOMAIN_LABELS,
    THEMATIC_GROUP_DOMAINS,
    build_domain_catalog,
    concept_topic_domains,
    concept_topics_of,
    fallback_domain_label,
    note_domain_bucket,
    resolve_domain_id,
    resolve_topic_domains,
)
from learning_os.derive.projection.canvas import CANVAS_EDGE_COLORS, concept_depths
from learning_os.derive.projection.common import json_header as _json_header
from learning_os.derive.projection.concepts import LECTURE_MAP_TYPES, PREREQ_TYPES
from learning_os.domain.relations import RelationRow, enriched_relation, is_active
from learning_os.domain.snapshot import Note, Repo, Unit
from learning_os.domain.vocabulary import DOMAIN_ID_RE
from learning_os.store.practice import (
    checked_practice_by_note,
    relation_evidence_state,
)

CARD_W, CARD_H, STEP_X, STEP_Y = 320, 160, 520, 200
# Lecture knowledge maps sit in one labelled group per unit, to the right
# of every concept, evidence and child-board node.
GROUP_PAD, GROUP_GAP = 40, 100
MAX_EXTERNAL_NEIGHBORS = 12
MAX_OVERFLOW_PREVIEW = 5
MAX_CARD_RELATIONS = 8
MAX_CARD_TEXT_BYTES = 2048
MAX_LAYER_ROWS = 8
GLOBAL_GROUP_COLS = 2
#: A main area gets its own box on a course map from this many topics of the course on.
MIN_AREA_TOPICS = 3
EXTERNAL_NEIGHBOR_SCOPES = frozenset({"semester", "module", "domain"})

TEMPLATE_PREFIX = "generated/atlas/templates"
CARD_PREFIX = "generated/atlas/cards"
_SCOPE_KINDS = frozenset({"global", "domain", "semester", "module", "lecture", "exam"})
_UI_SCOPE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_UI_RESERVED_PREFIXES = (
    "los-concept-", "los-rel-", "los-evidence-",
    "los-scope-", "los-group-", "los-external-",
)


def _validate_scope_identity(scope: BoardScope) -> None:
    kind, sid = scope["kind"], scope["id"]
    if kind not in _SCOPE_KINDS:
        raise ValueError(f"Unsupported Atlas board scope kind: {kind!r}")
    if not isinstance(sid, str) or not _UI_SCOPE_ID_RE.fullmatch(sid):
        raise ValueError(
            f"Atlas board scope id {sid!r} ({kind}) violates UI SCOPE_ID grammar"
        )
    if kind == "domain" and sid != "ungrouped" and not DOMAIN_ID_RE.fullmatch(sid):
        raise ValueError(f"Atlas domain board id {sid!r} violates DOMAIN_ID_RE")


def _validate_board_template_invariants(
    nodes: Sequence[Mapping[str, object]],
    edges: Sequence[Mapping[str, object]],
    scope: BoardScope,
) -> None:
    label = f"{scope['kind']}/{scope['id']}"
    node_ids: set[str] = set()
    for node in nodes:
        nid = node.get("id")
        if not isinstance(nid, str) or not nid:
            raise ValueError(f"Atlas board {label} emitted a node without a valid id")
        if not nid.startswith(_UI_RESERVED_PREFIXES):
            raise ValueError(f"Atlas board {label} node id {nid!r} lacks a reserved UI prefix")
        if nid in node_ids:
            raise ValueError(f"Atlas board {label} emitted duplicate node id {nid!r}")
        node_ids.add(nid)
    edge_ids: set[str] = set()
    for edge in edges:
        eid = edge.get("id")
        if not isinstance(eid, str) or not eid:
            raise ValueError(f"Atlas board {label} emitted an edge without a valid id")
        if not eid.startswith(_UI_RESERVED_PREFIXES):
            raise ValueError(f"Atlas board {label} edge id {eid!r} lacks a reserved UI prefix")
        if eid in edge_ids:
            raise ValueError(f"Atlas board {label} emitted duplicate edge id {eid!r}")
        if eid in node_ids:
            raise ValueError(f"Atlas board {label} object id {eid!r} overlaps node and edge ids")
        from_node, to_node = edge.get("fromNode"), edge.get("toNode")
        if not isinstance(from_node, str) or from_node not in node_ids:
            raise ValueError(f"Atlas board {label} edge {eid!r} references missing fromNode {from_node!r}")
        if not isinstance(to_node, str) or to_node not in node_ids:
            raise ValueError(f"Atlas board {label} edge {eid!r} references missing toNode {to_node!r}")
        edge_ids.add(eid)


class BoardScope(TypedDict):
    kind: str
    id: str
    title: str
    parent_kind: str | None
    parent_id: str | None
    concept_ids: list[str]


class BoardCatalogEntry(TypedDict):
    kind: str
    id: str
    title: str
    parent_kind: str | None
    parent_id: str | None
    template_path: str
    working_path: str
    sha256: str
    concept_count: int
    relation_count: int


def _canvas_bytes(canvas: Mapping[str, object]) -> bytes:
    return (json.dumps(canvas, separators=(",", ":"), sort_keys=True,
                       ensure_ascii=False) + "\n").encode("utf-8")


def _active_relations(repo: Repo) -> list[RelationRow]:
    return [enriched_relation(cast(RelationRow, r)) for r in repo.relations
            if is_active(r)]


@dataclass
class _BoardIndexContext:
    """Precomputed indices shared across all boards and concept cards in one build."""

    active_concepts: set[str]
    active_relations: list[RelationRow]
    rel_evidence: dict[tuple[str, str, str], str]
    rels_by_cid: dict[str, list[RelationRow]]
    rels_indexed_by_cid: dict[str, list[tuple[int, RelationRow]]]
    notes_by_cid: dict[str, list[Note]]
    note_buckets_by_cid: dict[str, set[str]]
    module_domains_by_cid: dict[str, set[str]]
    all_note_buckets: set[str]
    shelf_domains: set[str]
    topic_domains: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


def _build_context(repo: Repo, module_to_concepts: Mapping[str, Sequence[str]]) -> _BoardIndexContext:
    active_concepts = {cid for cid, rec in repo.concepts.items() if not rec.get("deprecated")}
    active_relations = _active_relations(repo)
    rel_evidence: dict[tuple[str, str, str], str] = {}
    rels_by_cid: dict[str, list[RelationRow]] = {}
    rels_indexed_by_cid: dict[str, list[tuple[int, RelationRow]]] = {}
    for rel_idx, rel in enumerate(active_relations):
        key = (rel["from"], rel["type"], rel["to"])
        rel_evidence[key] = relation_evidence_state(repo, rel)
        rels_by_cid.setdefault(rel["from"], []).append(rel)
        rels_indexed_by_cid.setdefault(rel["from"], []).append((rel_idx, rel))
        if rel["to"] != rel["from"]:
            rels_by_cid.setdefault(rel["to"], []).append(rel)
            rels_indexed_by_cid.setdefault(rel["to"], []).append((rel_idx, rel))

    notes_dir = repo.root / "knowledge/notes"
    notes_by_cid: dict[str, list[Note]] = {}
    note_buckets_by_cid: dict[str, set[str]] = {}
    all_note_buckets: set[str] = set()
    for note in sorted(repo.notes.values(), key=lambda n: n.id):
        bucket = note_domain_bucket(note.path, notes_dir)
        all_note_buckets.add(bucket)
        for cid in note.meta.get("concepts") or []:
            if cid in repo.concepts:
                notes_by_cid.setdefault(cid, []).append(note)
                if cid in active_concepts:
                    note_buckets_by_cid.setdefault(cid, set()).add(bucket)

    module_domains_by_cid: dict[str, set[str]] = {}
    for mid, cids in module_to_concepts.items():
        mod = repo.modules.get(mid, {})
        mod_domains = {
            dom
            for gid in (mod.get("thematic_group_ids") or [])
            for dom in THEMATIC_GROUP_DOMAINS.get(str(gid), ())
        }
        if not mod_domains:
            continue
        for cid in cids:
            if cid in active_concepts:
                module_domains_by_cid.setdefault(cid, set()).update(mod_domains)

    shelf_domains = {
        ATLAS_COLLECTION_DOMAIN.get(col_id, "cross-domain")
        for col_id, col in repo.collections.items()
    }
    return _BoardIndexContext(
        active_concepts=active_concepts,
        active_relations=active_relations,
        rel_evidence=rel_evidence,
        rels_by_cid=rels_by_cid,
        rels_indexed_by_cid=rels_indexed_by_cid,
        notes_by_cid=notes_by_cid,
        note_buckets_by_cid=note_buckets_by_cid,
        module_domains_by_cid=module_domains_by_cid,
        all_note_buckets=all_note_buckets,
        shelf_domains=shelf_domains,
        topic_domains=resolve_topic_domains(repo),
    )


def _domain_title(domain_id: str) -> str:
    if domain_id == "ungrouped":
        return "Ungrouped"
    return DOMAIN_LABELS.get(domain_id, fallback_domain_label(domain_id))


def _resolved_concept_hints(rec: Mapping[str, object]) -> list[str]:
    raw_hints = cast(Sequence[object], rec.get("domain_hints") or ())
    seen: set[str] = set()
    resolved_list: list[str] = []
    for raw in raw_hints:
        dom = resolve_domain_id(raw)
        if dom is not None and dom not in seen:
            seen.add(dom)
            resolved_list.append(dom)
    return resolved_list


def _concept_domains(cid: str, rec: Mapping[str, object], ctx: _BoardIndexContext) -> set[str]:
    """Overlapping domain memberships without canonical taxonomy claims."""
    domains: set[str] = concept_topic_domains(rec, ctx.topic_domains)
    domains |= set(_resolved_concept_hints(rec))
    domains |= ctx.note_buckets_by_cid.get(cid, set())
    domains |= ctx.module_domains_by_cid.get(cid, set())
    return domains if domains else {"ungrouped"}


def _global_layout_domain(cid: str, rec: Mapping[str, object], ctx: _BoardIndexContext) -> str:
    """Deterministic single group on Global board (strictly initial layout)."""
    topics = concept_topics_of(rec)
    if topics:
        primary = ctx.topic_domains.get(topics[0], ())
        if len(primary) == 1:
            return primary[0]
    hints = _resolved_concept_hints(rec)
    if hints:
        return hints[0]
    buckets = ctx.note_buckets_by_cid.get(cid, set())
    if len(buckets) == 1:
        return next(iter(buckets))
    if len(buckets) > 1:
        return "cross-domain"
    mod_domains = ctx.module_domains_by_cid.get(cid, set())
    if len(mod_domains) == 1:
        return next(iter(mod_domains))
    if len(mod_domains) > 1:
        return "cross-domain"
    return "ungrouped"


def _scopes_from_context(
    repo: Repo,
    module_to_concepts: dict[str, list[str]],
    unit_to_concepts: dict[str, list[str]],
    exam_concepts: dict[str, set[str]],
    ctx: _BoardIndexContext,
) -> list[BoardScope]:
    """All six board scopes: global, domain, semester, module, lecture, exam."""
    scopes: list[BoardScope] = []
    sorted_active = sorted(ctx.active_concepts)
    scopes.append({
        "kind": "global", "id": "atlas",
        "title": "Full Knowledge Atlas",
        "parent_kind": None, "parent_id": None,
        "concept_ids": sorted_active,
    })

    domain_to_concepts: dict[str, list[str]] = {}
    hint_domains: set[str] = set()
    for cid in sorted_active:
        doms = _concept_domains(cid, repo.concepts[cid], ctx)
        for dom in doms:
            domain_to_concepts.setdefault(dom, []).append(cid)
            if dom != "ungrouped":
                hint_domains.add(dom)

    published_domains = [
        entry["id"]
        for entry in build_domain_catalog(ctx.all_note_buckets, ctx.shelf_domains, hint_domains)
    ]
    if domain_to_concepts.get("ungrouped"):
        published_domains.append("ungrouped")
    seen_domains: set[str] = set()
    for dom in published_domains:
        if dom in seen_domains:
            continue
        seen_domains.add(dom)
        scopes.append({
            "kind": "domain", "id": dom,
            "title": _domain_title(dom),
            "parent_kind": "global", "parent_id": "atlas",
            "concept_ids": sorted(domain_to_concepts.get(dom, ())),
        })

    semester_scopes: list[BoardScope] = []
    for pid in sorted(repo.programs):
        program = repo.programs[pid]
        for semester in program.data.get("semesters") or []:
            sid = str(semester.get("id", ""))
            if sid:
                semester_scopes.append({
                    "kind": "semester", "id": f"{pid}--{sid}",
                    "title": str(semester.get("title") or sid),
                    "parent_kind": None, "parent_id": None,
                    "concept_ids": sorted({
                        c for mid, cs in module_to_concepts.items()
                        for c in cs
                        if _semester_scope_id(repo.modules.get(mid, {})) == f"{pid}--{sid}"
                    }),
                })
    scopes.extend(semester_scopes)
    semester_ids = {s["id"] for s in semester_scopes}
    for mid in sorted(set(repo.modules) | set(module_to_concepts)):
        module = repo.modules.get(mid, {})
        parent = _semester_scope_id(module)
        if parent not in semester_ids:
            parent = None
        scopes.append({
            "kind": "module", "id": mid,
            "title": str(module.get("title") or mid),
            "parent_kind": "semester" if parent is not None else None,
            "parent_id": parent,
            "concept_ids": sorted(module_to_concepts.get(mid, [])),
        })
    for uid in sorted(set(repo.units) | set(unit_to_concepts)):
        unit = repo.units.get(uid)
        scopes.append({
            "kind": "lecture", "id": uid,
            "title": str(unit.data.get("title") or uid) if unit else uid,
            "parent_kind": "module",
            "parent_id": unit.module_id if unit else None,
            "concept_ids": sorted(unit_to_concepts.get(uid, [])),
        })
    exam_modules: dict[str, set[str]] = {}
    for unit in repo.units.values():
        exam_id = (unit.data.get("artifacts") or {}).get("mock_exam")
        if exam_id and unit.module_id in repo.modules:
            exam_modules.setdefault(exam_id, set()).add(unit.module_id)
    for nid in sorted(repo.notes):
        note = repo.notes[nid]
        if note.meta.get("role") != "mock-exam":
            continue
        parents = exam_modules.get(nid, set())
        parent = next(iter(parents)) if len(parents) == 1 else None
        scopes.append({
            "kind": "exam", "id": nid,
            "title": str(note.meta.get("title") or nid),
            "parent_kind": "module" if parent is not None else None, "parent_id": parent,
            "concept_ids": sorted(set(note.meta.get("concepts") or []) | exam_concepts.get(nid, set())),
        })
    return scopes


def scopes_for(repo: Repo, module_to_concepts: dict[str, list[str]], unit_to_concepts: dict[str, list[str]],
               exam_concepts: dict[str, set[str]]) -> list[BoardScope]:
    """All six board scopes, in catalog build order."""
    return _scopes_from_context(
        repo, module_to_concepts, unit_to_concepts, exam_concepts,
        _build_context(repo, module_to_concepts),
    )


def _semester_scope_id(module: Mapping[str, object]) -> str | None:
    area = module.get("area_id")
    semester = module.get("semester")
    if area and semester:
        return f"{area}--semester-{semester}"
    return None


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    clipped = encoded[: max(max_bytes - 4, 0)].decode("utf-8", errors="ignore").rstrip()
    return clipped + " …"


def _concept_card_text(
    repo: Repo, cid: str, shown_relations: Sequence[RelationRow],
    practice_count: int, rel_evidence: Mapping[tuple[str, str, str], str],
    *, external: bool = False,
    evidence_relations: Sequence[RelationRow] | None = None,
    total_global_relations: int | None = None,
) -> str:
    rec = repo.concepts[cid]
    rel_summary = _relation_summary(
        cid, shown_relations, limit=MAX_CARD_RELATIONS, total_global=total_global_relations,
    )
    ev_rels = evidence_relations if evidence_relations is not None else shown_relations
    state = _concept_evidence_state(repo, cid, ev_rels, rel_evidence=rel_evidence)
    # Cap the label so a pathological one can never crowd the concept ID,
    # the relation summary or the navigation footer out of the byte budget.
    label = _truncate_utf8(str(rec.get("label", cid)), MAX_CARD_TEXT_BYTES // 4)
    header = f"**{label}**\n`{cid}`"
    if external:
        header += " · *External 1-hop*"
    footer = (
        f"\nEvidence: {state} · Verified practice: {practice_count}"
        f"\n[[{CARD_PREFIX}/{cid}|Concept details]]"
    )
    body_parts: list[str] = []
    if rec.get("description"):
        body_parts.append(str(rec["description"]))
    if rel_summary:
        body_parts.append(rel_summary)
    body = ("\n" + "\n".join(body_parts)) if body_parts else ""
    full = header + body + footer
    if len(full.encode("utf-8")) <= MAX_CARD_TEXT_BYTES:
        return full
    # Over budget: the bounded relation summary is the card's board-specific
    # content, so the free-text description yields first.
    fixed_bytes = len((header + footer).encode("utf-8"))
    summary_part = ("\n" + rel_summary) if rel_summary else ""
    description = str(rec.get("description") or "")
    desc_budget = MAX_CARD_TEXT_BYTES - fixed_bytes - len(summary_part.encode("utf-8")) - 1
    if description and desc_budget > 8:
        return header + "\n" + _truncate_utf8(description, desc_budget) + summary_part + footer
    budget = MAX_CARD_TEXT_BYTES - fixed_bytes - 1
    if budget <= 8:
        return _truncate_utf8(header, MAX_CARD_TEXT_BYTES - len(footer.encode("utf-8"))) + footer
    return header + "\n" + _truncate_utf8(rel_summary or description, budget) + footer


def _scope_relation_slice(
    concepts_set: set[str],
    ctx: _BoardIndexContext,
    *,
    include_external: bool,
) -> tuple[list[RelationRow], list[str], list[str], list[RelationRow], dict[str, list[RelationRow]]]:
    """Single adjacency-indexed pass returning internal + ranked external relations.

    Preserves exact ``ctx.active_relations`` index order so downstream evidence
    card coordinates and boundary relation ordering stay byte-for-byte identical
    to full-graph scans while avoiding O(B * E) work on scoped boards.
    """
    if not concepts_set:
        return [], [], [], [], {}
    if len(concepts_set) >= len(ctx.active_concepts) and concepts_set == ctx.active_concepts and not include_external:
        internal = [
            r for r in ctx.active_relations
            if r["from"] in concepts_set and r["to"] in concepts_set
        ]
        return internal, [], [], [], {}

    seen_indices: set[int] = set()
    incident_indexed: list[tuple[int, RelationRow]] = []
    for cid in concepts_set:
        for rel_idx, rel in ctx.rels_indexed_by_cid.get(cid, ()):
            if rel_idx not in seen_indices:
                seen_indices.add(rel_idx)
                incident_indexed.append((rel_idx, rel))
    incident_indexed.sort(key=lambda item: item[0])

    internal_rels: list[RelationRow] = []
    boundary_rels: dict[str, list[RelationRow]] = {}
    has_strict: dict[str, bool] = {}
    for _idx, rel in incident_indexed:
        a, b = rel["from"], rel["to"]
        a_in, b_in = a in concepts_set, b in concepts_set
        if a_in and b_in:
            internal_rels.append(rel)
        elif include_external and (a_in != b_in):
            ext_cid = b if a_in else a
            if ext_cid in ctx.active_concepts:
                boundary_rels.setdefault(ext_cid, []).append(rel)
                if rel["type"] in PREREQ_TYPES:
                    has_strict[ext_cid] = True

    if not include_external or not boundary_rels:
        return internal_rels, [], [], [], {}

    ranked = sorted(
        boundary_rels,
        key=lambda ecid: (0 if has_strict.get(ecid) else 1, -len(boundary_rels[ecid]), ecid),
    )
    included = ranked[:MAX_EXTERNAL_NEIGHBORS]
    omitted = ranked[MAX_EXTERNAL_NEIGHBORS:]
    included_set = set(included)
    included_rels = [
        rel for ecid in included for rel in boundary_rels[ecid]
        if (rel["from"] in included_set or rel["to"] in included_set)
    ]
    return internal_rels, included, omitted, included_rels, boundary_rels


def _wrapped_layer_columns(
    cids: Sequence[str], depths: Mapping[str, int],
) -> list[list[str]]:
    rows_per_col = max(MAX_LAYER_ROWS, math.isqrt(len(cids) * 2))
    by_layer: dict[int, list[str]] = {}
    for cid in cids:
        by_layer.setdefault(depths.get(cid, 0), []).append(cid)
    cols: list[list[str]] = []
    for layer in sorted(by_layer):
        layer_cids = sorted(by_layer[layer])
        for start in range(0, len(layer_cids), rows_per_col):
            cols.append(layer_cids[start:start + rows_per_col])
    return cols


def _boxed_cards(
    boxes: Sequence[tuple[str, str, Sequence[str]]], depths: Mapping[str, int],
    text: Callable[[str], str], left: int,
) -> tuple[list[dict[str, object]], int]:
    """Concept cards in labelled boxes (id, label, concepts), and how far right they reach."""
    nodes: list[dict[str, object]] = []
    cur_x, cur_y, row_max_h, right = left, 0, 0, left
    for place, (box_id, label, cids) in enumerate(boxes, 1):
        cols = _wrapped_layer_columns(cids, depths)
        g_w = len(cols) * STEP_X - (STEP_X - CARD_W) + 2 * GROUP_PAD
        g_h = max(len(col) for col in cols) * STEP_Y - (STEP_Y - CARD_H) + 2 * GROUP_PAD
        nodes.append({
            "id": f"los-group-{box_id}", "type": "group", "label": label,
            "x": cur_x, "y": cur_y, "width": g_w, "height": g_h,
        })
        for col_idx, col_cids in enumerate(cols):
            for row_idx, cid in enumerate(col_cids):
                nodes.append({
                    "id": f"los-concept-{cid}", "type": "text", "text": text(cid),
                    "x": cur_x + GROUP_PAD + col_idx * STEP_X,
                    "y": cur_y + GROUP_PAD + row_idx * STEP_Y,
                    "width": CARD_W, "height": CARD_H,
                })
        right = max(right, cur_x + g_w)
        row_max_h = max(row_max_h, g_h)
        if place % GLOBAL_GROUP_COLS:
            cur_x += g_w + GROUP_GAP
        else:
            cur_x, cur_y, row_max_h = left, cur_y + row_max_h + GROUP_GAP, 0
    return nodes, right


def _area_boxes(repo: Repo, cids: Sequence[str]) -> list[tuple[str, str, Sequence[str]]]:
    """A course's concepts by main area, the largest first; empty when no area is large enough."""
    by_area: dict[str, list[str]] = {}
    for cid in cids:
        by_area.setdefault(next(iter(concept_topics_of(repo.concepts[cid])), ""), []).append(cid)
    large = {area: found for area, found in by_area.items()
             if area in repo.topics and len(found) >= MIN_AREA_TOPICS}
    if not large:
        return []
    boxes: list[tuple[str, str, Sequence[str]]] = [
        (f"area-{area}", str(repo.topics[area].get("title") or area), found)
        for area, found in sorted(large.items(), key=lambda item: (-len(item[1]), item[0]))
    ]
    rest = [cid for area, found in by_area.items() if area not in large for cid in found]
    return [*boxes, ("area-other", "Used here, belongs elsewhere", rest)] if rest else boxes


def _build_board_template_with_count(
    repo: Repo, scope: BoardScope, child_scopes: list[BoardScope],
    practice_counts: Counter[str], *, ctx: _BoardIndexContext | None = None,
) -> tuple[dict[str, object], int]:
    if ctx is None:
        ctx = _build_context(repo, {})
    concepts = [c for c in scope["concept_ids"] if c in repo.concepts]
    concepts_set = set(concepts)
    include_ext = scope["kind"] in EXTERNAL_NEIGHBOR_SCOPES
    relations, ext_included, ext_omitted, ext_rels, boundary_rels = _scope_relation_slice(
        concepts_set, ctx, include_external=include_ext,
    )
    board_rels_by_cid: dict[str, list[RelationRow]] = {}
    for rel in relations:
        board_rels_by_cid.setdefault(rel["from"], []).append(rel)
        if rel["to"] != rel["from"]:
            board_rels_by_cid.setdefault(rel["to"], []).append(rel)

    def card_text(cid: str) -> str:
        return _concept_card_text(
            repo, cid, board_rels_by_cid.get(cid, ()), practice_counts[cid], ctx.rel_evidence)

    depths = concept_depths(relations, concepts_set)
    areas = _area_boxes(repo, concepts) if scope["kind"] == "module" else []
    nodes: list[dict[str, object]] = []
    max_concept_col = 0

    if scope["kind"] == "global":
        for i, child in enumerate(child_scopes):
            nodes.append({
                "id": f"los-scope-{child['kind']}--{child['id']}", "type": "file",
                "file": f"{TEMPLATE_PREFIX}/{child['kind']}/{child['id']}.canvas",
                "x": 0, "y": i * STEP_Y,
                "width": CARD_W, "height": CARD_H,
            })
        by_domain: dict[str, list[str]] = {}
        for cid in sorted(concepts):
            dom = _global_layout_domain(cid, repo.concepts[cid], ctx)
            by_domain.setdefault(dom, []).append(cid)
        domain_order = [d for d in ATLAS_DOMAINS if d in by_domain]
        domain_order += sorted(d for d in by_domain if d not in ATLAS_DOMAINS and d != "ungrouped")
        if "ungrouped" in by_domain:
            domain_order.append("ungrouped")

        domain_start_x = STEP_X if child_scopes else 0
        boxed, max_right_x = _boxed_cards(
            [(f"domain-{dom}", _domain_title(dom), by_domain[dom]) for dom in domain_order],
            depths, card_text, domain_start_x)
        nodes += boxed
        if not concepts:
            nodes.append({
                "id": "los-group-empty", "type": "text", "text": "No scoped concepts are recorded.",
                "x": domain_start_x, "y": 0, "width": CARD_W, "height": CARD_H,
            })
            max_right_x = max(max_right_x, domain_start_x + CARD_W)
        evidence_x = max_right_x + STEP_X - CARD_W
    elif areas:
        nodes, max_right_x = _boxed_cards(areas, depths, card_text, 0)
        evidence_x = max_right_x + STEP_X - CARD_W
    else:
        if scope["kind"] == "domain" and len(concepts) > MAX_LAYER_ROWS:
            cols = _wrapped_layer_columns(concepts, depths)
            max_concept_col = max(len(cols) - 1, 0)
            for col_idx, col_cids in enumerate(cols):
                for row_idx, cid in enumerate(col_cids):
                    nodes.append({
                        "id": f"los-concept-{cid}", "type": "text",
                        "text": card_text(cid),
                        "x": col_idx * STEP_X, "y": row_idx * STEP_Y,
                        "width": CARD_W, "height": CARD_H,
                    })
        else:
            by_layer: dict[int, list[str]] = {}
            for cid in concepts:
                by_layer.setdefault(depths.get(cid, 0), []).append(cid)
            max_concept_col = max(by_layer, default=0)
            for layer in sorted(by_layer):
                for i, cid in enumerate(sorted(by_layer[layer])):
                    nodes.append({
                        "id": f"los-concept-{cid}", "type": "text",
                        "text": card_text(cid),
                        "x": layer * STEP_X, "y": i * STEP_Y,
                        "width": CARD_W, "height": CARD_H,
                    })
        if not concepts:
            nodes.append({
                "id": "los-group-empty", "type": "text", "text": "No scoped concepts are recorded.",
                "x": 0, "y": 0, "width": CARD_W, "height": CARD_H,
            })
        evidence_x = (max_concept_col + 1) * STEP_X

    evidence_index = 0
    for rel in relations:
        for ordinal, binding in enumerate(rel.get("evidence") or []):
            key = f"{rel['from']}--{rel['type']}--{rel['to']}"
            citation = f"{binding['source_id']} · pdf p. {binding['page']}"
            url = "obsidian://learningos-atlas-evidence?" + urlencode({"relation": key, "ordinal": ordinal})
            nodes.append({
                "id": f"los-evidence-{key}--{ordinal}", "type": "text",
                "text": f"\"{binding['quote']}\"\n{citation}\n[Open evidence]({url})",
                "x": evidence_x, "y": evidence_index * STEP_Y,
                "width": CARD_W, "height": CARD_H,
            })
            evidence_index += 1

    if scope["kind"] != "global":
        for child in child_scopes:
            col0_y = max(
                (cast(int, n["y"]) + cast(int, n["height"]) for n in nodes if cast(int, n["x"]) < STEP_X),
                default=-40,
            )
            nodes.append({
                "id": f"los-scope-{child['kind']}--{child['id']}", "type": "file",
                "file": f"{TEMPLATE_PREFIX}/{child['kind']}/{child['id']}.canvas",
                "x": 0, "y": col0_y + (STEP_Y - CARD_H) if col0_y >= 0 else 0,
                "width": CARD_W, "height": CARD_H,
            })

    external_edges: list[dict[str, object]] = []
    if include_ext:
        ext_cards_count = len(ext_included) + (1 if ext_omitted else 0)
        if ext_cards_count:
            left_bottom = max(
                (cast(int, n["y"]) + cast(int, n["height"])
                 for n in nodes if cast(int, n["x"]) < CARD_W + 2 * GROUP_PAD),
                default=-GROUP_GAP,
            )
            ext_y = left_bottom + GROUP_GAP if left_bottom >= 0 else 0
            ext_group_h = ext_cards_count * STEP_Y - (STEP_Y - CARD_H) + 2 * GROUP_PAD
            nodes.append({
                "id": f"los-group-external-{scope['kind']}--{scope['id']}", "type": "group",
                "label": "External 1-hop neighbours",
                "x": 0, "y": ext_y,
                "width": CARD_W + 2 * GROUP_PAD, "height": ext_group_h,
            })
            for i, ecid in enumerate(ext_included):
                all_ext_incident = ctx.rels_by_cid.get(ecid, ())
                nodes.append({
                    "id": f"los-external-{ecid}", "type": "text",
                    "text": _concept_card_text(
                        repo, ecid, boundary_rels.get(ecid, ()),
                        practice_counts[ecid], ctx.rel_evidence,
                        external=True,
                        evidence_relations=all_ext_incident,
                        total_global_relations=len(all_ext_incident),
                    ),
                    "x": GROUP_PAD, "y": ext_y + GROUP_PAD + i * STEP_Y,
                    "width": CARD_W, "height": CARD_H,
                })
            if ext_omitted:
                preview = ext_omitted[:MAX_OVERFLOW_PREVIEW]
                remaining = len(ext_omitted) - len(preview)
                overflow_lines = [f"**+{len(ext_omitted)} more external neighbours**"]
                for ocid in preview:
                    olabel = repo.concepts[ocid].get("label", ocid)
                    overflow_lines.append(f"- {olabel} (`{ocid}`)")
                if remaining > 0:
                    overflow_lines.append(f"… and {remaining} more")
                overflow_lines.append(f"[[{TEMPLATE_PREFIX}/global/atlas.canvas|Open Global Atlas]]")
                nodes.append({
                    "id": f"los-external-overflow--{scope['kind']}--{scope['id']}",
                    "type": "text",
                    "text": "\n".join(overflow_lines),
                    "x": GROUP_PAD, "y": ext_y + GROUP_PAD + len(ext_included) * STEP_Y,
                    "width": CARD_W, "height": CARD_H,
                })
            for rel in ext_rels:
                strict = rel["type"] in PREREQ_TYPES
                from_cid = rel["to"] if strict else rel["from"]
                to_cid = rel["from"] if strict else rel["to"]
                from_node = f"los-concept-{from_cid}" if from_cid in concepts_set else f"los-external-{from_cid}"
                to_node = f"los-concept-{to_cid}" if to_cid in concepts_set else f"los-external-{to_cid}"
                external_edges.append({
                    "id": f"los-rel-{rel['from']}--{rel['type']}--{rel['to']}",
                    "fromNode": from_node,
                    "fromSide": "right" if strict else "left",
                    "toNode": to_node,
                    "toSide": "left" if strict else "right",
                    "label": (f"External · prereq ({rel['type']})" if strict
                              else f"External · {rel['type']}"),
                    "color": CANVAS_EDGE_COLORS.get(rel["type"], "4"),
                })

    knowledge_x = max(cast(int, n["x"]) + cast(int, n["width"]) for n in nodes) + STEP_X - CARD_W
    knowledge_nodes, knowledge_edges = _knowledge_band(
        _scope_units(repo, scope), concepts_set, knowledge_x)
    nodes += knowledge_nodes

    edges: list[dict[str, object]] = []
    for rel in relations:
        strict = rel["type"] in PREREQ_TYPES
        edges.append({
            "id": f"los-rel-{rel['from']}--{rel['type']}--{rel['to']}",
            "fromNode": f"los-concept-{rel['to'] if strict else rel['from']}",
            "fromSide": "right" if strict else "left",
            "toNode": f"los-concept-{rel['from'] if strict else rel['to']}",
            "toSide": "left" if strict else "right",
            "label": (f"Strict · prerequisite for ({rel['type']})" if strict
                      else f"Semantic · {rel['type']}"),
            "color": CANVAS_EDGE_COLORS.get(rel["type"], "4"),
        })
    edges += external_edges
    edges += knowledge_edges
    edges.sort(key=lambda e: str(e["id"]))
    # JSON Canvas draws the array in z-order: groups first, under their cards.
    nodes.sort(key=lambda n: (n["type"] != "group", str(n["id"])))
    _validate_board_template_invariants(nodes, edges, scope)
    # Provenance without a timestamp: the catalog publishes each template's
    # SHA-256 as its identity, so the stamp carries the generated warning and
    # generator only — a build timestamp would churn every board's identity.
    stamp = {key: value for key, value in _json_header("").items() if key != "generated_at"}
    return {"_generated": stamp, "nodes": nodes, "edges": edges}, len(relations)


def build_board_template(
    repo: Repo, scope: BoardScope, child_scopes: list[BoardScope],
    practice_counts: Counter[str], *, ctx: _BoardIndexContext | None = None,
) -> dict[str, object]:
    template, _rel_count = _build_board_template_with_count(
        repo, scope, child_scopes, practice_counts, ctx=ctx,
    )
    return template


def _scope_units(repo: Repo, scope: BoardScope) -> list[Unit]:
    """Units whose lecture knowledge maps belong on this board, in study order."""
    kind, sid = scope["kind"], scope["id"]
    if kind == "lecture":
        units = [repo.units[sid]] if sid in repo.units else []
    elif kind == "module":
        units = [u for u in repo.units.values() if u.module_id == sid]
    elif kind == "semester":
        units = [u for u in repo.units.values()
                 if _semester_scope_id(repo.modules.get(u.module_id, {})) == sid]
    else:
        units = []

    def order(unit: Unit) -> tuple[str, int, str]:
        value = unit.data.get("order")
        return (unit.module_id or "", value if isinstance(value, int) else 1_000_000, unit.id)
    return sorted(units, key=order)


def _str_list(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def _knowledge_band(units: list[Unit], board_concepts: set[str], x0: int,
                    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Each unit's knowledge map as a labelled group of cards with builds_on edges.

    Node ids reuse the UI's reserved board prefixes (``los-group-``,
    ``los-concept-``, ``los-rel-``); knowledge ids start ``knowledge-``, so they
    never collide with concept ids. A node's reviewed ``concept_ids`` become
    edges only to concept cards already on this board. Colliding node or edge
    identities fail explicitly rather than silently discarding later objects.
    """
    nodes: list[dict[str, object]] = []
    edges: list[dict[str, object]] = []
    placed_owner: dict[str, str] = {}
    seen_edge_ids: set[str] = set()
    y = 0
    for unit in units:
        raw = (unit.data.get("knowledge_map") or {}).get("nodes") or []
        items = [n for n in raw if isinstance(n, Mapping) and n.get("id")]
        if not items:
            continue
        ids: list[str] = []
        unit_seen: set[str] = set()
        for n in items:
            nid = str(n["id"])
            if nid in unit_seen:
                raise ValueError(f"Duplicate knowledge_map node id {nid!r} inside unit {unit.id!r}")
            if nid in placed_owner:
                raise ValueError(
                    f"Knowledge-map node id collision between units {placed_owner[nid]!r} "
                    f"and {unit.id!r}: {nid!r}"
                )
            if nid in board_concepts:
                raise ValueError(
                    f"Knowledge-map node id {nid!r} in unit {unit.id!r} collides with Atlas concept id"
                )
            unit_seen.add(nid)
            ids.append(nid)
        for nid in ids:
            placed_owner[nid] = unit.id
        rows = [{"from": nid, "type": "builds-on", "to": base}
                for nid, n in zip(ids, items, strict=True)
                for base in _str_list(n.get("builds_on")) if base in ids]
        depths = concept_depths(rows, set(ids), relation_types=LECTURE_MAP_TYPES)
        layers: dict[int, list[tuple[str, Mapping[str, object]]]] = {}
        for nid, n in zip(ids, items, strict=True):
            layers.setdefault(depths.get(nid, 0), []).append((nid, n))
        width = (max(layers) + 1) * STEP_X - (STEP_X - CARD_W) + 2 * GROUP_PAD
        height = max(len(v) for v in layers.values()) * STEP_Y - (STEP_Y - CARD_H) + 2 * GROUP_PAD
        nodes.append({
            "id": f"los-group-{unit.id}", "type": "group",
            "label": str(unit.data.get("title") or unit.id),
            "x": x0, "y": y, "width": width, "height": height,
        })
        for depth, layer in layers.items():
            for i, (nid, n) in enumerate(layer):
                text = f"**{n.get('title') or nid}**"
                if n.get("summary"):
                    text += f"\n{n['summary']}"
                linked = _str_list(n.get("concept_ids"))
                if linked:
                    text += "\nAtlas: " + ", ".join(f"`{c}`" for c in linked)
                nodes.append({
                    "id": f"los-concept-{nid}", "type": "text", "text": text,
                    "x": x0 + GROUP_PAD + depth * STEP_X,
                    "y": y + GROUP_PAD + i * STEP_Y,
                    "width": CARD_W, "height": CARD_H,
                })
                for cid in linked:
                    if cid in board_concepts:
                        eid = f"los-rel-{nid}--maps-to--{cid}"
                        if eid in seen_edge_ids:
                            raise ValueError(f"Duplicate knowledge_map mapping edge id: {eid!r}")
                        seen_edge_ids.add(eid)
                        edges.append({
                            "id": eid,
                            # The band stands right of every concept card. Without sides
                            # Obsidian cannot draw the small preview of this board.
                            "fromNode": f"los-concept-{nid}", "fromSide": "left",
                            "toNode": f"los-concept-{cid}", "toSide": "right",
                            "label": "Lecture map · Atlas concept",
                        })
        for row in rows:
            eid = f"los-rel-{row['from']}--builds-on--{row['to']}"
            if eid in seen_edge_ids:
                raise ValueError(f"Duplicate knowledge_map prerequisite edge id: {eid!r}")
            seen_edge_ids.add(eid)
            edges.append({
                "id": eid,
                "fromNode": f"los-concept-{row['to']}", "fromSide": "right",
                "toNode": f"los-concept-{row['from']}", "toSide": "left",
                "label": "Lecture map · prerequisite for",
            })
        y += height + GROUP_GAP
    return nodes, edges


def _relation_summary(
    cid: str,
    relations: Sequence[RelationRow],
    *,
    limit: int | None = None,
    total_global: int | None = None,
) -> str:
    bits = []
    for rel in sorted(relations, key=lambda r: (r["from"], r["type"], r["to"])):
        if rel["from"] == cid:
            bits.append(f"{rel['type']} → {rel['to']}")
        if rel["to"] == cid:
            bits.append(f"← {rel['type']} from {rel['from']}")
    shown_count = len(bits)
    if limit is not None and shown_count > limit:
        omitted_count = shown_count - limit
        bits = bits[:limit] + [f"… (+{omitted_count} more on board)"]
    summary = " · ".join(bits)
    if total_global is not None and total_global > shown_count:
        extra = f"({total_global} total in Atlas)"
        summary = f"{summary} · {extra}" if summary else extra
    return summary


def _concept_evidence_state(
    repo: Repo, cid: str, relations: Sequence[RelationRow],
    *, rel_evidence: Mapping[tuple[str, str, str], str] | None = None,
) -> str:
    states = [
        (rel_evidence[(r["from"], r["type"], r["to"])]
         if rel_evidence is not None and (r["from"], r["type"], r["to"]) in rel_evidence
         else relation_evidence_state(repo, r))
        for r in relations
        if cid in (r["from"], r["to"])
    ]
    for state in ("disputed", "stale", "missing", "verified"):
        if state in states:
            return state
    return "missing"


def build_concept_card(
    repo: Repo, cid: str, practice_count: int = 0,
    *, ctx: _BoardIndexContext | None = None,
) -> str:
    from learning_os.derive.projection.common import md_header
    rec = repo.concepts[cid]
    lines = [line for line in md_header(f"Concept card — {rec.get('label', cid)}", "")
             if not line.startswith("> Generated:")]
    lines += [f"`{cid}`", ""]
    if rec.get("description"):
        lines += [rec["description"], ""]
    if ctx is not None:
        relations: Sequence[RelationRow] = ctx.rels_by_cid.get(cid, ())
        notes = ctx.notes_by_cid.get(cid, [])
        rel_evidence = ctx.rel_evidence
    else:
        relations = [r for r in _active_relations(repo) if cid in (r["from"], r["to"])]
        notes = sorted((note for note in repo.notes.values()
                        if cid in (note.meta.get("concepts") or [])), key=lambda note: note.id)
        rel_evidence = None
    summary = _relation_summary(cid, relations)
    if summary:
        lines += [summary, ""]
    if notes:
        lines += ["Notes: " + ", ".join(note.id for note in notes), ""]
    sources = {sid for note in notes for sid in note.meta.get("sources") or []}
    sources.update(binding["source_id"] for binding in rec.get("description_evidence") or [])
    if sources:
        lines += ["Sources: " + ", ".join(sorted(sources)), ""]
    lines += [f"Evidence: {_concept_evidence_state(repo, cid, relations, rel_evidence=rel_evidence)}",
              f"Verified practice: {practice_count}", ""]
    return "\n".join(lines)


def build_atlas_boards(
    repo: Repo, indexes: Mapping[str, object],
) -> tuple[list[BoardCatalogEntry], dict[str, str]]:
    """(catalog, {generated-relative path: text}) for templates and cards."""
    module_to_concepts = cast(dict[str, list[str]], indexes.get("module_to_concepts", {}))
    unit_to_concepts = cast(dict[str, list[str]], indexes.get("unit_to_concepts", {}))
    ctx = _build_context(repo, module_to_concepts)
    practice_counts: Counter[str] = Counter()
    note_concepts: dict[str, set[str]] = {}
    by_note = checked_practice_by_note(repo)
    for note_id, items in by_note.items():
        for item in items:
            concepts = set(item.row["concept_ids"] if item.row is not None else [])
            practice_counts.update(concepts)
            note_concepts.setdefault(note_id, set()).update(concepts)
    scopes = _scopes_from_context(repo, module_to_concepts, unit_to_concepts, note_concepts, ctx)
    by_parent: dict[tuple[str | None, str | None], list[BoardScope]] = {}
    for scope in scopes:
        if scope["parent_kind"]:
            by_parent.setdefault((scope["parent_kind"], scope["parent_id"]), []).append(scope)

    catalog: list[BoardCatalogEntry] = []
    files: dict[str, str] = {}
    seen_entries: set[tuple[str, str]] = set()
    for scope in scopes:
        _validate_scope_identity(scope)
        key = (scope["kind"], scope["id"])
        if key in seen_entries:
            raise ValueError(f"Duplicate Atlas board scope published: {key!r}")
        seen_entries.add(key)
        children = by_parent.get((scope["kind"], scope["id"]), [])
        template, relation_count = _build_board_template_with_count(
            repo, scope, children, practice_counts, ctx=ctx,
        )
        path = f"{TEMPLATE_PREFIX}/{scope['kind']}/{scope['id']}.canvas"
        if path in files:
            raise ValueError(f"Duplicate Atlas board template path: {path!r}")
        files[path] = _canvas_bytes(template).decode("utf-8")
        concept_ids = [c for c in scope["concept_ids"] if c in repo.concepts]
        catalog.append({
            "kind": scope["kind"], "id": scope["id"], "title": scope["title"],
            "parent_kind": scope["parent_kind"], "parent_id": scope["parent_id"],
            "template_path": path,
            "working_path": f"boards/atlas/{scope['kind']}/{scope['id']}.canvas",
            "sha256": hashlib.sha256(files[path].encode("utf-8")).hexdigest(),
            "concept_count": len(concept_ids),
            "relation_count": relation_count,
        })
    for cid in sorted(repo.concepts):
        files[f"{CARD_PREFIX}/{cid}.md"] = build_concept_card(
            repo, cid, practice_counts[cid], ctx=ctx)
    catalog.sort(key=lambda e: (e["kind"], e["id"]))
    return catalog, files
