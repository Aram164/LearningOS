"""Lazy, confidence-gated multi-partite associative graph (I-6, validated T5 algorithm).

Faithfully preserves the validated T5 associative retrieval design:
- Multi-partite graph over concepts, non-wiring eligible records, II-3 authoritative
  works / typed source collections, and same-digest physical pages.
- Horizontal same-digest PDF ``page_links`` loaded strictly from fresh II-2B
  ``references.sqlite3`` (missing/stale/corrupt link indexes degrade gracefully with
  an explicit non-exhaustive notice and never trigger silent rebuilds).
- Destination-node inverse-log1p hub damping (``base_w / log1p(deg[v])`` BEFORE row
  normalization — never source-node scaling, which cancels under normalization).
- Explicit post-mask normalization (for leakage-free LOO evaluation) and bounded
  dangling-node handling in Personalized PageRank (``alpha=0.5, iters=18``).
- Strict lazy seed-confidence gate (``top_score >= floor + 1.2``) and zero redundant
  retrieval: reads eligible records and query-alignment scores solely from the shared
  request-local ``RankOutcome.pool`` produced by the primary T1 pass.
- PageRank proposes candidates; a lead is admitted only when it also matches the query
  and has a specific link to the seed within ``EVIDENCE_PATH_MAX_HOPS``. Sitting in the
  same source folder shapes PageRank mass but is never evidence of a connection.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

from learning_os.derive.search.t1_ranking import CandidateScore, RankOutcome, UnifiedRecord
from learning_os.domain.snapshot import Repo
from learning_os.store.materials.pdf_links import open_link_reader
from learning_os.store.materials.registry import (
    MaterialIdentity,
    build_material_identity_index,
)
from learning_os.store.materials.retrieval_contract import timed_phase

SEED_BRIDGE_MARGIN = 1.2
PPR_ALPHA = 0.5
PPR_ITERS = 18
MAX_ASSOCIATIVE_LEADS = 3
DEFAULT_ASSOCIATIVE_LIMIT = 2
MAX_PAGES_PER_RECORD = 40
PPR_RECORD_MIN = 1e-4
PPR_CONCEPT_MIN = 1e-9
PPR_CANDIDATES = 12
# Chosen on the calibration split; applies to the fused score, which is the
# lexical score when no dense model ran.
QUERY_ALIGN_FLOOR = 2.0
# record-concept-record, or one canonical relation / PDF link in between.
EVIDENCE_PATH_MAX_HOPS = 3

EDGE_WEIGHTS: Mapping[str, float] = {
    "canonical_relation": 1.0,
    "record_concept": 1.0,
    "record_page": 1.0,
    "record_work": 0.4,
    "record_collection": 0.2,
    "pdf_page_link": 0.7,
}

CROSSWALK_WIRING_IDS: frozenset[str] = frozenset({
    "note-aml-sad-master-wiring",
    "note-aml-book-crosswalk",
    "note-sad-source-crosswalk",
    "note-an-source-crosswalk",
    "note-amls-source-crosswalk",
})

_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

NodeKey = tuple[str, object]


@dataclass(frozen=True)
class AssociativeNode:
    id: str
    origin: str
    version: int | None
    source_sha256: str | None
    handle: str | None
    start: int | None
    end: int | None
    ppr_score: float
    edge_families: tuple[str, ...]
    connected_via: tuple[str, ...]
    via_seed: str
    review: str
    coverage_evidence: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "origin": self.origin,
            "version": self.version,
            "source_sha256": self.source_sha256,
            "handle": self.handle,
            "start": self.start,
            "end": self.end,
            "ppr_score": self.ppr_score,
            "edge_families": list(self.edge_families),
            "connected_via": list(self.connected_via),
            "via_seed": self.via_seed,
            "review": self.review,
            "coverage_evidence": False,
        }


@dataclass(frozen=True)
class AssociativeOutcome:
    status: Literal["ok", "gated-out"]
    reason: str | None
    link_index_status: str
    seed_ids: tuple[str, ...]
    nodes: tuple[AssociativeNode, ...]
    edge_family_counts: Mapping[str, int]
    notice: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "status": self.status,
            "reason": self.reason,
            "link_index_status": self.link_index_status,
            "seed_ids": list(self.seed_ids),
            "edge_family_counts": dict(self.edge_family_counts),
            "nodes": [node.to_dict() for node in self.nodes],
        }
        if self.notice:
            out["notice"] = self.notice
        return out


def extract_relation_evidence_pages(rel: Mapping[str, object]) -> set[tuple[str, int]]:
    """Extract cited ``(sha256, page)`` anchors attached to one relation (for LOO masking)."""
    out: set[tuple[str, int]] = set()
    ev_list = rel.get("evidence")
    if not isinstance(ev_list, list):
        return out
    for ev in ev_list:
        if not isinstance(ev, Mapping):
            continue
        raw_sha = ev.get("checksum") or ev.get("recorded_source_digest") or ev.get("sha256") or ev.get("file_sha256")
        if not isinstance(raw_sha, str):
            continue
        sha = raw_sha.strip().removeprefix("sha256:").lower()
        if not _HEX_SHA256_RE.fullmatch(sha):
            continue
        rng = ev.get("inspected_range") or ev.get("pages")
        if isinstance(rng, Mapping) and isinstance(rng.get("start"), int) and not isinstance(rng.get("start"), bool):
            start = int(rng["start"])
            raw_end = rng.get("end", start)
            end = int(raw_end) if isinstance(raw_end, int) and not isinstance(raw_end, bool) else start
            for page in range(start, min(end, start + MAX_PAGES_PER_RECORD - 1) + 1):
                if page >= 1:
                    out.add((sha, page))
        elif isinstance(ev.get("page"), int) and not isinstance(ev.get("page"), bool) and int(ev["page"]) >= 1:
            out.add((sha, int(ev["page"])))
    return out


def normalize_adjacency(
    raw_edges: Mapping[int, Mapping[int, float]],
    n_nodes: int,
    *,
    damping: Literal["inv_log1p", "inv_deg", "none"] = "inv_log1p",
) -> list[list[tuple[int, float]]]:
    """Build row-stochastic transitions damped by DESTINATION degree ``deg[v]``.

    Scaling each neighbor ``v`` by ``1 / log1p(deg[v])`` prior to row
    normalization genuinely down-weights high-degree hub destinations relative
    to specific low-degree neighbors (unlike source-node scaling, which cancels).
    """
    deg = [len(raw_edges.get(i, ())) for i in range(n_nodes)]
    out: list[list[tuple[int, float]]] = [[] for _ in range(n_nodes)]
    for u in sorted(raw_edges):
        nbrs = raw_edges[u]
        if not nbrs:
            continue
        weighted: list[tuple[int, float]] = []
        tot = 0.0
        for v in sorted(nbrs):
            base_w = float(nbrs[v])
            if base_w <= 0.0:
                continue
            dv = max(1, deg[v])
            if damping == "inv_log1p":
                w = base_w / math.log1p(dv)
            elif damping == "inv_deg":
                w = base_w / float(dv)
            else:
                w = base_w
            weighted.append((v, w))
            tot += w
        if tot > 0.0:
            inv_tot = 1.0 / tot
            out[u] = [(v, w * inv_tot) for v, w in weighted]
    return out


def run_ppr(
    n_nodes: int,
    adj_weighted: Sequence[Sequence[tuple[int, float]]],
    seeds: Mapping[int, float],
    *,
    alpha: float = PPR_ALPHA,
    iters: int = PPR_ITERS,
) -> list[float]:
    """Deterministic bounded Personalized PageRank with explicit dangling-node handling.

    Dangling nodes (``not adj_weighted[u]``) emit no outgoing transition mass
    and stay finite/bounded without division-by-zero or NaN.
    """
    if n_nodes <= 0 or not seeds:
        return [0.0] * max(0, n_nodes)
    tot_seed = sum(max(0.0, float(w)) for w in seeds.values())
    if tot_seed <= 0.0:
        return [0.0] * n_nodes
    s_vec = [0.0] * n_nodes
    for nid, w in seeds.items():
        if 0 <= nid < n_nodes and w > 0.0:
            s_vec[nid] = float(w) / tot_seed
    p = list(s_vec)
    stay = 1.0 - alpha
    for _ in range(iters):
        nxt = [alpha * val for val in s_vec]
        for u, pu in enumerate(p):
            if pu < 1e-12:
                continue
            nbrs = adj_weighted[u]
            if not nbrs:
                continue
            scale = stay * pu
            for v, prob in nbrs:
                nxt[v] += scale * prob
        p = nxt
    return p


@dataclass
class AssociativeGraph:
    """In-memory multi-partite associative graph with typed edge provenance."""

    concept_ids: tuple[str, ...]
    node_to_id: dict[NodeKey, int]
    id_to_node: list[NodeKey]
    raw_edges: dict[int, dict[int, float]]
    edge_families_by_pair: dict[tuple[int, int], set[str]]
    edge_family_counts: dict[str, int]
    relation_evidence_pages: dict[tuple[str, str], set[tuple[str, int]]]
    link_index_status: str
    notice: str | None = None

    @property
    def n_nodes(self) -> int:
        return len(self.id_to_node)

    def evidence_paths(
        self, start: int, *, max_hops: int = EVIDENCE_PATH_MAX_HOPS,
    ) -> dict[int, tuple[int, ...]]:
        """Shortest specific path from ``start`` to every node within ``max_hops``.

        Equal-length paths are ordered by their damped transition strength, so a
        specific concept is preferred over a hub. Collection nodes are never crossed.
        """
        adjacency = normalize_adjacency(self.raw_edges, self.n_nodes)
        best: dict[int, tuple[float, tuple[int, ...]]] = {start: (0.0, (start,))}
        frontier = [start]
        for _ in range(max_hops):
            reached: dict[int, tuple[float, tuple[int, ...]]] = {}
            for node in frontier:
                cost, path = best[node]
                for nbr, prob in adjacency[node]:
                    if nbr in best or self.id_to_node[nbr][0] == "collection":
                        continue
                    option = (cost - math.log(prob), (*path, nbr))
                    if nbr not in reached or option < reached[nbr]:
                        reached[nbr] = option
            best.update(reached)
            frontier = sorted(reached)
        return {node: path for node, (_cost, path) in best.items()}

    def path_edge_families(self, path: Sequence[int]) -> tuple[str, ...]:
        found: set[str] = set()
        for a, b in pairwise(path):
            found.update(self.edge_families_by_pair[(a, b) if a < b else (b, a)])
        return tuple(sorted(found))

    def node_reference(self, node_idx: int) -> str:
        """Prose-free identifier: a concept, record or work id, or a page handle."""
        kind, value = self.id_to_node[node_idx]
        if kind == "page" and isinstance(value, tuple):
            sha, page = value
            return f"{str(sha)[:12]}:{page}"
        return str(value)

    def ppr_scores(
        self,
        seeds: Mapping[NodeKey, float],
        *,
        mask_concept_pair: tuple[str, str] | None = None,
        damping: Literal["inv_log1p", "inv_deg", "none"] = "inv_log1p",
        alpha: float = PPR_ALPHA,
        iters: int = PPR_ITERS,
    ) -> list[float]:
        """Run PPR with optional strict post-mask normalization for LOO evaluation."""
        seed_indices = {
            self.node_to_id[key]: float(w)
            for key, w in seeds.items()
            if key in self.node_to_id and w > 0.0
        }
        if not seed_indices:
            return [0.0] * self.n_nodes
        edges: Mapping[int, Mapping[int, float]] = self.raw_edges
        if mask_concept_pair is not None:
            u_c, v_c = sorted(mask_concept_pair)
            ui = self.node_to_id.get(("concept", u_c))
            vi = self.node_to_id.get(("concept", v_c))
            hidden_pages = {
                self.node_to_id[("page", pg)]
                for pg in self.relation_evidence_pages.get((u_c, v_c), ())
                if ("page", pg) in self.node_to_id
            }
            blocked_pair = {ui, vi} if (ui is not None and vi is not None) else set()
            masked: dict[int, dict[int, float]] = {}
            for src, row in self.raw_edges.items():
                if src in hidden_pages:
                    continue
                kept = {
                    dst: w
                    for dst, w in row.items()
                    if dst not in hidden_pages and not (blocked_pair and {src, dst} == blocked_pair)
                }
                if kept:
                    masked[src] = kept
            edges = masked
        adj = normalize_adjacency(edges, self.n_nodes, damping=damping)
        return run_ppr(self.n_nodes, adj, seed_indices, alpha=alpha, iters=iters)


def build_associative_graph(
    repo: Repo,
    documents: Mapping[str, tuple[str, int]],
    records: Sequence[UnifiedRecord],
    *,
    identities: Mapping[str, MaterialIdentity] | None = None,
) -> AssociativeGraph:
    """Build bounded multi-partite graph from authoritative Core records and fresh links."""
    concept_ids = tuple(sorted(repo.concepts))
    node_to_id: dict[NodeKey, int] = {}
    id_to_node: list[NodeKey] = []

    def _intern(key: NodeKey) -> int:
        idx = node_to_id.get(key)
        if idx is not None:
            return idx
        idx = len(id_to_node)
        node_to_id[key] = idx
        id_to_node.append(key)
        return idx

    for cid in concept_ids:
        _intern(("concept", cid))

    raw_edges: dict[int, dict[int, float]] = defaultdict(dict)
    edge_families_by_pair: dict[tuple[int, int], set[str]] = defaultdict(set)
    family_pairs: dict[str, set[tuple[int, int]]] = defaultdict(set)

    def _add_edge(a: NodeKey, b: NodeKey, family: str, weight: float) -> None:
        ia = _intern(a)
        ib = _intern(b)
        if ia == ib:
            return
        raw_edges[ia][ib] = max(raw_edges[ia].get(ib, 0.0), weight)
        raw_edges[ib][ia] = max(raw_edges[ib].get(ia, 0.0), weight)
        pair = (ia, ib) if ia < ib else (ib, ia)
        edge_families_by_pair[pair].add(family)
        family_pairs[family].add(pair)

    # 1. Active non-vetoed/non-retracted concept relations
    relation_evidence_pages: dict[tuple[str, str], set[tuple[str, int]]] = defaultdict(set)
    concept_set = set(concept_ids)
    for rel in repo.relations:
        if not isinstance(rel, Mapping):
            continue
        if rel.get("status", "active") in ("retracted", "vetoed"):
            continue
        u, v = rel.get("from"), rel.get("to")
        if (
            not isinstance(u, str) or not isinstance(v, str)
            or u == v or u not in concept_set or v not in concept_set
        ):
            continue
        _add_edge(("concept", u), ("concept", v), "canonical_relation", EDGE_WEIGHTS["canonical_relation"])
        pair_key = (u, v) if u < v else (v, u)
        relation_evidence_pages[pair_key].update(extract_relation_evidence_pages(rel))

    # 2. Eligible non-wiring records -> concepts, same-digest pages, II-3 works & collections
    ident_map = (
        identities
        if identities is not None
        else build_material_identity_index(repo, documents)
    )
    active_pages: set[tuple[str, int]] = set()
    active_shas: set[str] = set()
    for rec in sorted(records, key=lambda r: r.id):
        if rec.id in CROSSWALK_WIRING_IDS:
            continue
        rec_key: NodeKey = ("record", rec.id)
        _intern(rec_key)
        for cid in sorted(set(rec.concepts)):
            if cid in concept_set:
                _add_edge(rec_key, ("concept", cid), "record_concept", EDGE_WEIGHTS["record_concept"])
        sha = rec.sha.strip().removeprefix("sha256:").lower() if rec.sha else ""
        if _HEX_SHA256_RE.fullmatch(sha):
            active_shas.add(sha)
            ident = ident_map.get(sha)
            if ident is not None and not ident.ambiguous:
                if ident.work_key is not None:
                    _add_edge(
                        rec_key, ("work", ident.work_key), "record_work", EDGE_WEIGHTS["record_work"],
                    )
                for col_id in ident.collection_ids:
                    _add_edge(
                        rec_key, ("collection", col_id), "record_collection", EDGE_WEIGHTS["record_collection"],
                    )
            if rec.start >= 1 and rec.end >= rec.start:
                capped_end = min(rec.end, rec.start + MAX_PAGES_PER_RECORD - 1)
                for page in range(rec.start, capped_end + 1):
                    pg = (sha, page)
                    active_pages.add(pg)
                    _add_edge(rec_key, ("page", pg), "record_page", EDGE_WEIGHTS["record_page"])

    # 3. Horizontal same-digest PDF page_links strictly from fresh II-2B references.sqlite3
    link_status, reader, diagnostic = open_link_reader(repo.root)
    notice: str | None = None
    if link_status == "current" and reader is not None:
        try:
            con = reader.connection()
            try:
                for sha in sorted(active_shas):
                    doc_row = con.execute(
                        "SELECT doc_id, status FROM docs WHERE sha256=?", (sha,),
                    ).fetchone()
                    if doc_row is None or str(doc_row[1]) != "ok":
                        continue
                    doc_id = int(doc_row[0])
                    sha_pages = sorted(p for s, p in active_pages if s == sha)
                    if not sha_pages:
                        continue
                    placeholders = ",".join("?" for _ in sha_pages)
                    sql = (
                        f"SELECT DISTINCT src_page, dst_page FROM page_links "
                        f"WHERE doc_id=? AND (src_page IN ({placeholders}) "
                        f"OR dst_page IN ({placeholders}))"
                    )
                    params: list[object] = [doc_id, *sha_pages, *sha_pages]
                    for src_p, dst_p in con.execute(sql, params):
                        sp, dp = int(src_p), int(dst_p)
                        if sp >= 1 and dp >= 1 and sp != dp:
                            _add_edge(
                                ("page", (sha, sp)),
                                ("page", (sha, dp)),
                                "pdf_page_link",
                                EDGE_WEIGHTS["pdf_page_link"],
                            )
            finally:
                if con is not reader._pinned:
                    con.close()
        finally:
            reader.close()
    else:
        if reader is not None:
            reader.close()
        notice = (
            f"PDF link index is {link_status}"
            + (f" ({diagnostic})" if diagnostic else "")
            + "; associative expansion ran without horizontal PDF page_links."
        )

    counts = {fam: len(pairs) for fam, pairs in sorted(family_pairs.items())}
    return AssociativeGraph(
        concept_ids=concept_ids,
        node_to_id=node_to_id,
        id_to_node=id_to_node,
        raw_edges=dict(raw_edges),
        edge_families_by_pair=dict(edge_families_by_pair),
        edge_family_counts=counts,
        relation_evidence_pages=dict(relation_evidence_pages),
        link_index_status=link_status,
        notice=notice,
    )


def expand_associative_leads(
    repo: Repo,
    documents: Mapping[str, tuple[str, int]],
    outcome: RankOutcome,
    *,
    limit: int = DEFAULT_ASSOCIATIVE_LIMIT,
    identities: Mapping[str, MaterialIdentity] | None = None,
) -> AssociativeOutcome:
    """Lazy, seed-confidence-gated associative expansion over the shared ``RankOutcome.pool``.

    Performs ZERO graph construction and ZERO link-index reads when primary
    leads are absent or below ``outcome.floor + 1.2``.
    """
    seed_floor = outcome.floor + SEED_BRIDGE_MARGIN
    if (
        not outcome.leads
        or outcome.top_score is None
        or outcome.top_score < seed_floor
        or outcome.pool is None
    ):
        return AssociativeOutcome(
            status="gated-out",
            reason="seed-below-confidence-floor" if outcome.leads else "no-primary-leads",
            link_index_status="not-consulted",
            seed_ids=tuple(lead.id for lead in outcome.leads),
            nodes=(),
            edge_family_counts={},
        )

    capped_limit = max(1, min(MAX_ASSOCIATIVE_LEADS, limit))
    with timed_phase("associative_graph"):
        records = [cand.record for cand in outcome.pool.candidates]
        graph = build_associative_graph(repo, documents, records, identities=identities)
        primary_seed = outcome.leads[0]
        seed_key: NodeKey = ("record", primary_seed.id)
        if seed_key not in graph.node_to_id:
            return AssociativeOutcome(
                status="gated-out",
                reason="seed-excluded-from-graph",
                link_index_status=graph.link_index_status,
                seed_ids=(primary_seed.id,),
                nodes=(),
                edge_family_counts=graph.edge_family_counts,
                notice=graph.notice,
            )
        scores = graph.ppr_scores({seed_key: 1.0})
        avoid = {lead.id for lead in outcome.leads}
        ranked_records: list[tuple[float, str, int]] = []
        for idx, (kind, key_val) in enumerate(graph.id_to_node):
            if kind != "record" or not isinstance(key_val, str):
                continue
            if key_val in avoid or scores[idx] <= PPR_RECORD_MIN:
                continue
            ranked_records.append((scores[idx], key_val, idx))
        ranked_records.sort(key=lambda item: (-item[0], item[1]))

        paths = graph.evidence_paths(graph.node_to_id[seed_key])
        connected: list[tuple[CandidateScore, float, tuple[int, ...]]] = []
        for ppr_val, rec_id, node_idx in ranked_records[:PPR_CANDIDATES]:
            cand = outcome.pool.by_id.get(rec_id)
            path = paths.get(node_idx)
            if cand is not None and path is not None and cand.fused_score >= QUERY_ALIGN_FLOOR:
                connected.append((cand, ppr_val, path))
        connected.sort(key=lambda item: (-item[0].fused_score, item[0].record.id))

        admitted: list[AssociativeNode] = []
        for cand, ppr_val, path in connected[:capped_limit]:
            rec = cand.record
            handle = (
                f"{rec.sha[:12]}:{rec.start}"
                if rec.sha and 1 <= rec.start <= rec.end
                else None
            )
            admitted.append(
                AssociativeNode(
                    id=rec.id,
                    origin=rec.origin,
                    version=rec.version,
                    source_sha256=rec.sha or None,
                    handle=handle,
                    start=rec.start or None,
                    end=rec.end or None,
                    ppr_score=round(float(ppr_val), 6),
                    edge_families=graph.path_edge_families(path),
                    connected_via=tuple(graph.node_reference(i) for i in path[1:-1]),
                    via_seed=primary_seed.id,
                    review="unreviewed" if rec.origin == "private_card" else "lead",
                    coverage_evidence=False,
                )
            )

        return AssociativeOutcome(
            status="ok",
            reason=None,
            link_index_status=graph.link_index_status,
            seed_ids=(primary_seed.id,),
            nodes=tuple(admitted),
            edge_family_counts=graph.edge_family_counts,
            notice=graph.notice,
        )


__all__ = [
    "AssociativeGraph",
    "AssociativeNode",
    "AssociativeOutcome",
    "CROSSWALK_WIRING_IDS",
    "DEFAULT_ASSOCIATIVE_LIMIT",
    "EDGE_WEIGHTS",
    "EVIDENCE_PATH_MAX_HOPS",
    "MAX_ASSOCIATIVE_LEADS",
    "PPR_ALPHA",
    "PPR_ITERS",
    "QUERY_ALIGN_FLOOR",
    "SEED_BRIDGE_MARGIN",
    "build_associative_graph",
    "expand_associative_leads",
    "extract_relation_evidence_pages",
    "normalize_adjacency",
    "run_ppr",
]
