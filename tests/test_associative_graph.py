"""Lazy, confidence-gated multi-partite associative graph tests (I-6, validated T5)."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from unittest import mock

import jsonschema
import pytest

from learning_os.derive.search import associative as assoc_mod
from learning_os.derive.search.t1_ranking import (
    CandidateScore,
    RankedPool,
    RankedRecord,
    RankOutcome,
    UnifiedRecord,
)
from learning_os.domain.snapshot import Repo


def test_destination_degree_hub_damping_does_not_cancel_under_row_normalization() -> None:
    # Seed U (0) connects with equal base weight 1.0 to specific node S (1, deg=2)
    # and high-degree hub H (2, deg=20). Under destination-degree inv_log1p damping,
    # P[U -> S] MUST strictly exceed P[U -> H]!
    raw_edges: dict[int, dict[int, float]] = {0: {1: 1.0, 2: 1.0}, 1: {0: 1.0, 3: 1.0}, 3: {1: 1.0}}
    raw_edges[2] = {0: 1.0}
    for extra in range(4, 23):
        raw_edges[2][extra] = 1.0
        raw_edges[extra] = {2: 1.0}

    adj = assoc_mod.normalize_adjacency(raw_edges, 23, damping="inv_log1p")
    probs_from_u = dict(adj[0])
    assert math.isclose(sum(probs_from_u.values()), 1.0, rel_tol=1e-9)
    assert probs_from_u[1] > probs_from_u[2]
    # Exact analytical ratio check: log1p(20) / log1p(2)
    expected_ratio = math.log1p(20) / math.log1p(2)
    assert math.isclose(probs_from_u[1] / probs_from_u[2], expected_ratio, rel_tol=1e-9)


def test_post_mask_normalization_and_dangling_node_handling(tmp_path: Path) -> None:
    repo_root = tmp_path / "LearningOS/repository"
    repo_root.mkdir(parents=True)
    sha = "a" * 64
    repo = Repo(
        root=repo_root,
        concepts={
            "concept-a": {"id": "concept-a", "label": "Alpha"},
            "concept-b": {"id": "concept-b", "label": "Beta"},
            "concept-c": {"id": "concept-c", "label": "Gamma"},
            "concept-dangling": {"id": "concept-dangling", "label": "Isolated"},
        },
        relations=[
            {
                "from": "concept-a",
                "to": "concept-b",
                "type": "depends_on",
                "status": "active",
                "evidence": [{"checksum": f"sha256:{sha}", "page": 7}],
            },
            {"from": "concept-a", "to": "concept-c", "type": "depends_on", "status": "active"},
            {"from": "concept-c", "to": "concept-b", "type": "depends_on", "status": "active"},
        ],
    )
    records = [
        UnifiedRecord(
            id="note-1", origin="canonical_note", title="N1", shows="", headings="",
            concepts=("concept-a",), concept_text="", body="", sha=sha, start=7, end=7,
        ),
        UnifiedRecord(
            id="note-2", origin="canonical_note", title="N2", shows="", headings="",
            concepts=("concept-b",), concept_text="", body="", sha=sha, start=7, end=7,
        ),
    ]
    graph = assoc_mod.build_associative_graph(repo, {sha: ("book.pdf", 20)}, records)
    assert graph.link_index_status == "missing"
    assert graph.notice is not None

    # Masked LOO removes direct (concept-a, concept-b) AND held-out evidence page (sha, 7),
    # while still reaching concept-b cleanly via concept-c with valid finite probabilities.
    masked_scores = graph.ppr_scores(
        {("concept", "concept-a"): 1.0},
        mask_concept_pair=("concept-a", "concept-b"),
    )
    assert all(math.isfinite(s) and s >= 0.0 for s in masked_scores)
    assert sum(masked_scores) <= 1.0001
    idx_b = graph.node_to_id[("concept", "concept-b")]
    assert masked_scores[idx_b] > 0.0

    # Dangling isolated node produces bounded finite PPR without NaN or ZeroDivisionError
    dangling_scores = graph.ppr_scores({("concept", "concept-dangling"): 1.0})
    assert all(math.isfinite(s) and 0.0 <= s <= 1.0 for s in dangling_scores)
    assert math.isclose(
        dangling_scores[graph.node_to_id[("concept", "concept-dangling")]],
        assoc_mod.PPR_ALPHA,
        rel_tol=1e-6,
    )


def test_lazy_confidence_gate_skips_graph_and_link_db_on_below_floor_or_abstention(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "LearningOS/repository"
    repo_root.mkdir(parents=True)
    repo = Repo(root=repo_root)

    # 1. Abstained primary outcome -> zero graph build, zero open_link_reader calls
    abstained = RankOutcome(leads=(), dense_used=True, top_score=3.9, floor=4.8, pool=None)
    with mock.patch.object(assoc_mod, "open_link_reader") as spy_link:
        res_abs = assoc_mod.expand_associative_leads(repo, {}, abstained)
    assert res_abs.status == "gated-out"
    assert res_abs.link_index_status == "not-consulted"
    assert res_abs.nodes == ()
    assert spy_link.call_count == 0

    # 2. Primary lead above floor (4.8) but below confidence floor (4.8 + 1.2 = 6.0) -> gated out!
    low_lead = RankedRecord(
        id="note-seed", score=5.5, origin="canonical_note", display_origin="canonical note",
        title="Seed", label="Seed", section_title="S", excerpt="E", reasons="E5",
        sha="", start=0, end=0, total_pages=0, lexical_score=1.0, semantic_z=4.0,
        semantic_cos=0.85, handle="",
    )
    rec = UnifiedRecord(
        id="note-seed", origin="canonical_note", title="Seed", shows="", headings="",
        concepts=(), concept_text="", body="",
    )
    pool = RankedPool(
        candidates=(CandidateScore(rec, 1.0, 4.0, 0.85, 5.5),),
        by_id={"note-seed": CandidateScore(rec, 1.0, 4.0, 0.85, 5.5)},
    )
    low_conf = RankOutcome(leads=(low_lead,), dense_used=True, top_score=5.5, floor=4.8, pool=pool)
    with mock.patch.object(assoc_mod, "open_link_reader") as spy_link2:
        res_low = assoc_mod.expand_associative_leads(repo, {}, low_conf)
    assert res_low.status == "gated-out"
    assert res_low.reason == "seed-below-confidence-floor"
    assert spy_link2.call_count == 0


def test_typed_collection_vs_work_edges_query_alignment_and_prose_free_output(
    tmp_path: Path,
) -> None:
    los = tmp_path / "LearningOS"
    repo_root = los / "repository"
    mat_root = los / "materials"
    repo_root.mkdir(parents=True)
    mat_root.mkdir(parents=True)

    b_lec = b"%PDF-1.4 course lecture"
    b_ex = b"%PDF-1.4 course exercise"
    b_book = b"%PDF-1.4 exact book"
    s_lec = hashlib.sha256(b_lec).hexdigest()
    s_ex = hashlib.sha256(b_ex).hexdigest()
    s_book = hashlib.sha256(b_book).hexdigest()
    for rel, content in [
        ("course/lec01.pdf", b_lec),
        ("course/ex01.pdf", b_ex),
        ("books/mml.pdf", b_book),
    ]:
        p = mat_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    repo = Repo(
        root=repo_root,
        concepts={
            "concept-cov": {"id": "concept-cov", "label": "Covariance"},
            "concept-bvn": {"id": "concept-bvn", "label": "Bivariate Normal"},
        },
        relations=[
            {"from": "concept-cov", "to": "concept-bvn", "type": "depends_on", "status": "active"},
        ],
        sources={
            "source-course": {"id": "source-course", "title": "Course", "type": "course", "material": "material://course/"},
            "source-mml": {"id": "source-mml", "title": "MML", "type": "book", "material": "material://books/mml.pdf"},
        },
    )
    docs = {
        s_lec: ("course/lec01.pdf", 30),
        s_ex: ("course/ex01.pdf", 20),
        s_book: ("books/mml.pdf", 400),
    }
    secret_prose = "PRIVATE_CARD_SECRET_PROSE_DO_NOT_LEAK"
    rec_seed = UnifiedRecord(
        id="note-seed", origin="canonical_note", title="Cov Note", shows="", headings="",
        concepts=("concept-cov",), concept_text="", body="", sha=s_lec, start=1, end=2,
    )
    rec_aligned = UnifiedRecord(
        id="card-1111111111111111-p5-6", origin="private_card", title="BVN Card",
        shows=secret_prose, headings="", concepts=("concept-bvn",), concept_text="",
        body=secret_prose, sha=s_book, start=5, end=6, version=2, record_kind="card",
    )
    rec_unaligned = UnifiedRecord(
        id="note-offtopic", origin="canonical_note", title="Off Topic Ex", shows="", headings="",
        concepts=(), concept_text="", body="", sha=s_ex, start=1, end=1,
    )
    seed_lead = RankedRecord(
        id="note-seed", score=7.2, origin="canonical_note", display_origin="canonical note",
        title="Cov Note", label="Cov Note", section_title="S", excerpt="E", reasons="E5",
        sha=s_lec, start=1, end=2, total_pages=30, lexical_score=5.0, semantic_z=4.2,
        semantic_cos=0.90, handle=f"{s_lec[:12]}:1",
    )
    cands = (
        CandidateScore(rec_seed, 5.0, 4.2, 0.90, 7.2),
        CandidateScore(rec_aligned, 1.0, 1.4, 0.84, 2.2),     # matches the query
        CandidateScore(rec_unaligned, 0.0, -0.3, 0.60, -0.3),  # unaligned -> MUST be filtered out!
    )
    pool = RankedPool(candidates=cands, by_id={c.record.id: c for c in cands})
    outcome = RankOutcome(
        leads=(seed_lead,), dense_used=True, top_score=7.2, floor=4.8, pool=pool,
    )

    res = assoc_mod.expand_associative_leads(repo, docs, outcome, limit=3)
    assert res.status == "ok"
    # Edge families report exact typed counts (collection kept strictly separate from work!)
    assert res.edge_family_counts.get("record_collection", 0) == 2
    assert res.edge_family_counts.get("record_work", 0) == 1
    assert res.edge_family_counts.get("canonical_relation", 0) == 1

    # Query-aligned card admitted; off-topic folder sibling filtered out!
    ids = [n.id for n in res.nodes]
    assert "card-1111111111111111-p5-6" in ids
    assert "note-offtopic" not in ids
    card_node = res.nodes[0]
    assert card_node.review == "unreviewed"
    assert card_node.coverage_evidence is False
    assert card_node.handle == f"{s_book[:12]}:5"
    # Provenance is the path to the seed, not every edge the card happens to have
    # (it also has page and work edges, which connect it to nothing here).
    assert card_node.connected_via == ("concept-cov", "concept-bvn")
    assert card_node.edge_families == ("canonical_relation", "record_concept")
    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "system/schema/material-search.schema.json")
        .read_text(encoding="utf-8")
    )
    jsonschema.validate(res.to_dict(), schema["properties"]["associative"])
    # Strictly prose-free!
    assert secret_prose not in json.dumps(res.to_dict())
    assert pytest.approx(card_node.ppr_score, abs=1e-6) == card_node.ppr_score


def _expand(
    tmp_path: Path,
    records: list[tuple[UnifiedRecord, float]],
    *,
    repo: Repo | None = None,
    docs: dict[str, tuple[str, int]] | None = None,
    **extra: object,
) -> assoc_mod.AssociativeOutcome:
    """Expand from the first record, giving every other record its fused score."""
    root = tmp_path / "LearningOS/repository"
    root.mkdir(parents=True, exist_ok=True)
    cands = tuple(CandidateScore(rec, 1.0, 1.0, 0.84, score) for rec, score in records)
    seed, top = records[0]
    lead = RankedRecord(
        id=seed.id, score=top, origin=seed.origin, display_origin="canonical note",
        title="S", label="S", section_title="S", excerpt="E", reasons="E5",
        sha=seed.sha, start=seed.start, end=seed.end, total_pages=9, lexical_score=1.0,
        semantic_z=4.0, semantic_cos=0.9, handle="",
    )
    return assoc_mod.expand_associative_leads(
        repo or Repo(root=root, concepts={f"concept-{c}": {} for c in "abc"}),
        docs or {},
        RankOutcome(
            leads=(lead,), dense_used=True, top_score=top, floor=4.8,
            pool=RankedPool(candidates=cands, by_id={c.record.id: c for c in cands}),
        ),
        **extra,
    )


def _note(rid: str, *concepts: str, sha: str = "", page: int = 0) -> UnifiedRecord:
    return UnifiedRecord(
        id=rid, origin="canonical_note", title=rid, shows="", headings="",
        concepts=concepts, concept_text="", body="", sha=sha, start=page, end=page,
    )


def test_connected_leads_are_ordered_by_relevance_and_must_match_the_query(
    tmp_path: Path,
) -> None:
    floor = assoc_mod.QUERY_ALIGN_FLOOR
    records = [
        (_note("note-seed", "concept-a"), 8.0),
        (_note("note-barely", "concept-a"), floor),
        (_note("note-below", "concept-a"), floor - 0.01),
        (_note("note-best", "concept-a"), 4.0),
        (_note("note-unconnected", "concept-b"), 7.9),
    ]
    res = _expand(tmp_path, records, limit=3)
    assert [n.id for n in res.nodes] == ["note-best", "note-barely"]
    assert all(n.connected_via == ("concept-a",) for n in res.nodes)
    # No quota: the cap is a maximum, and input order never matters.
    again = _expand(tmp_path, [records[0], *reversed(records[1:])], limit=3)
    assert again.nodes == res.nodes


def test_same_folder_alone_is_not_a_connection(tmp_path: Path) -> None:
    materials = tmp_path / "LearningOS/materials/course"
    materials.mkdir(parents=True)
    shas = []
    for name in ("lec01.pdf", "ex01.pdf"):
        body = f"%PDF-1.4 {name}".encode()
        (materials / name).write_bytes(body)
        shas.append(hashlib.sha256(body).hexdigest())
    root = tmp_path / "LearningOS/repository"
    root.mkdir(parents=True)
    repo = Repo(root=root, sources={
        "source-course": {
            "id": "source-course", "title": "C", "type": "course",
            "material": "material://course/",
        },
    })
    docs = {shas[0]: ("course/lec01.pdf", 9), shas[1]: ("course/ex01.pdf", 9)}
    res = _expand(
        tmp_path,
        [(_note("note-seed", sha=shas[0], page=1), 8.0), (_note("note-sibling", sha=shas[1], page=1), 7.5)],
        repo=repo, docs=docs, limit=3,
    )
    assert res.status == "ok"
    assert res.edge_family_counts["record_collection"] == 2
    assert res.nodes == ()


def test_evidence_path_prefers_the_specific_concept_and_is_bounded(tmp_path: Path) -> None:
    root = tmp_path / "LearningOS/repository"
    root.mkdir(parents=True)
    chain = [{"from": f"concept-{a}", "to": f"concept-{b}", "type": "requires"}
             for a, b in ("cd", "de")]
    repo = Repo(root=root, concepts={f"concept-{c}": {} for c in "abcde"}, relations=chain)
    records = [
        _note("note-seed", "concept-a", "concept-b", "concept-c"),
        _note("note-both", "concept-a", "concept-b"),
        *(_note(f"note-hub-{i}", "concept-a") for i in range(6)),
        _note("note-one-relation", "concept-d"),
        _note("note-two-relations", "concept-e"),
    ]
    graph = assoc_mod.build_associative_graph(repo, {}, records)
    paths = graph.evidence_paths(graph.node_to_id[("record", "note-seed")])

    def via(rid: str) -> list[str] | None:
        path = paths.get(graph.node_to_id[("record", rid)])
        return None if path is None else [graph.node_reference(i) for i in path[1:-1]]

    # concept-a is shared by eight records, concept-b by two.
    assert via("note-both") == ["concept-b"]
    assert via("note-one-relation") == ["concept-c", "concept-d"]
    assert via("note-two-relations") is None


def test_page_references_are_handles_not_paths(tmp_path: Path) -> None:
    root = tmp_path / "LearningOS/repository"
    root.mkdir(parents=True)
    sha = "ab" * 32
    records = [_note("note-seed", sha=sha, page=3), _note("note-same-page", sha=sha, page=3)]
    graph = assoc_mod.build_associative_graph(Repo(root=root), {sha: ("x.pdf", 9)}, records)
    path = graph.evidence_paths(graph.node_to_id[("record", "note-seed")])[
        graph.node_to_id[("record", "note-same-page")]
    ]
    assert graph.node_reference(path[1]) == f"{sha[:12]}:3"
    assert graph.path_edge_families(path) == ("record_page",)
