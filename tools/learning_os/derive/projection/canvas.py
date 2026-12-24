"""Obsidian Canvas rendering for the concept graph."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from learning_os.derive.projection.common import json_header as _json_header
from learning_os.derive.projection.concepts import PREREQ_TYPES
from learning_os.domain.relations import is_active
from learning_os.domain.snapshot import Repo

CANVAS_EDGE_COLORS = {
    "requires": "1", "builds-on": "2", "derives": "3", "generalizes": "4",
    "contrasts-with": "5", "equivalent-to": "6",
    "applies-in": "#8fa1b3", "motivates": "#d08770",
}


_CANVAS_NODE_W = 320


_CANVAS_NODE_H = 150


_CANVAS_GAP_X = 200


_CANVAS_GAP_Y = 40


def canvas_edge(a: str, b: str, t: str) -> dict:
    """One relation `a --t--> b` as a Canvas edge, in study order.

    The canonical sentence reads subject to object — *a requires b* — but the
    useful arrow points the other way: b is what you learn first. Concepts are
    already laid out with x = prerequisite depth, so the prerequisite is
    already to the left, and the arrow has to leave it rightward.

    Four properties, and three of them are easy to get wrong:

    1. **Endpoints** flip for strict types only. Semantic relations are not a
       learning order and their arrows do not move.
    2. **Sides flip with them.** Leave the sides alone and the line exits the
       prerequisite's *left* edge and loops back around to the dependent's
       *right* — endpoints correct, drawing still wrong.
    3. **Identity is preserved.** The id keeps the canonical `a--t--b`
       spelling, so this reads as a direction fix rather than as every edge in
       the file being replaced.
    4. **The label agrees with the arrow.** `requires` on a reversed arrow
       reads backwards, so strict labels are prefixed. Semantic labels stay the
       bare type.

    Resolved in one named function so the strict/semantic split is one readable
    place and the tests can call it directly (ADR-016 decision 3).
    """
    strict = t in PREREQ_TYPES
    return {
        "id": f"{a}--{t}--{b}",
        "fromNode": b if strict else a,
        "fromSide": "right" if strict else "left",
        "toNode": a if strict else b,
        "toSide": "left" if strict else "right",
        "label": f"prerequisite for ({t})" if strict else t,
        "color": CANVAS_EDGE_COLORS.get(t, "4"),
    }


def concept_depths(
    relations: Sequence[Mapping[str, object]],
    involved: set[str],
    *,
    relation_types: Sequence[str] = PREREQ_TYPES,
) -> dict[str, int]:
    """Longest-prerequisite-path depth over the given prerequisite edge types.

    Concept canvases use the strict concept prerequisite list (`requires`
    only); lecture knowledge maps pass their own `builds-on` list so their
    sequencing lines keep their depth layout. Cycles fall back to depth 0.

    Iterative explicit-stack traversal: identical results and cycle fallback to
    recursive post-order DFS without Python recursion limits or O(D^2) frozenset
    allocations on deep prerequisite chains.
    """
    prereq_types = set(relation_types)
    prereqs: dict[str, list[str]] = {c: [] for c in involved}
    seen_edges: set[tuple[str, str]] = set()
    for r in relations:
        if not is_active(r):
            continue
        if r.get("type") in prereq_types:
            a, b = str(r.get("from")), str(r.get("to"))
            if a in involved and b in involved and (a, b) not in seen_edges:
                seen_edges.add((a, b))
                prereqs[a].append(b)
    for adj in prereqs.values():
        adj.sort()

    depths: dict[str, int] = {}
    for start in sorted(involved):
        if start in depths:
            continue
        active: set[str] = {start}
        stack: list[tuple[str, int, int]] = [(start, 0, 0)]
        while stack:
            node, idx, best = stack[-1]
            children = prereqs[node]
            if idx < len(children):
                child = children[idx]
                if child in depths:
                    cand = 1 + depths[child]
                    stack[-1] = (node, idx + 1, cand if cand > best else best)
                elif child in active:
                    # Cycle back-edge: child contributes 0, so edge contributes 1.
                    stack[-1] = (node, idx + 1, 1 if 1 > best else best)
                else:
                    stack[-1] = (node, idx + 1, best)
                    active.add(child)
                    stack.append((child, 0, 0))
            else:
                depths[node] = best
                active.discard(node)
                stack.pop()
                if stack:
                    p_node, p_idx, p_best = stack[-1]
                    cand = 1 + best
                    if cand > p_best:
                        stack[-1] = (p_node, p_idx, cand)
    return depths


def build_concept_canvas(repo: Repo, generated_at: str) -> dict:
    """JSON Canvas (https://jsoncanvas.org) rendering of the relation registry
    (ADR-006): every concept appearing in >=1 relation becomes a card (label,
    aliases, links to up to three notes); every relation becomes a labelled,
    colored edge. Deterministic layered layout: x = prerequisite depth,
    y = alphabetical within the layer. Obsidian renders this natively; the
    file is disposable like every generated output."""
    involved = set()
    for r in repo.relations:
        if not is_active(r):
            continue
        involved.add(str(r.get("from")))
        involved.add(str(r.get("to")))
    involved &= set(repo.concepts)

    depths = concept_depths(repo.relations, involved)
    by_layer: dict[int, list[str]] = {}
    for c in sorted(involved):
        by_layer.setdefault(depths[c], []).append(c)

    note_links: dict[str, list[str]] = {c: [] for c in involved}
    for nid in sorted(repo.notes):
        n = repo.notes[nid]
        rel = n.path.relative_to(repo.root).as_posix()
        for c in n.meta.get("concepts") or []:
            if c in note_links and len(note_links[c]) < 3:
                note_links[c].append(f"[{nid}](../{rel})")

    nodes = []
    for layer in sorted(by_layer):
        for i, cid in enumerate(by_layer[layer]):
            rec = repo.concepts[cid]
            label = rec.get("label", cid)
            aliases = ", ".join(rec.get("aliases") or [])
            text = f"**{label}**\n`{cid}`"
            if aliases:
                text += f"\n_{aliases}_"
            if note_links[cid]:
                text += "\n" + " · ".join(note_links[cid])
            nodes.append({
                "id": cid, "type": "text", "text": text,
                "x": layer * (_CANVAS_NODE_W + _CANVAS_GAP_X),
                "y": i * (_CANVAS_NODE_H + _CANVAS_GAP_Y),
                "width": _CANVAS_NODE_W, "height": _CANVAS_NODE_H,
            })

    edges = []
    for r in repo.relations:
        if not is_active(r):
            continue
        a, b, t = str(r.get("from")), str(r.get("to")), str(r.get("type"))
        if a not in involved or b not in involved:
            continue
        edges.append(canvas_edge(a, b, t))
    edges.sort(key=lambda e: e["id"])

    return {"_generated": _json_header(generated_at), "nodes": nodes, "edges": edges}
