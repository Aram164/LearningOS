"""Opt-in bounded structured-evidence complementary leads tests (I-5)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from learning_os.app.study_replies import material_search_text
from learning_os.derive.search.complementary import (
    MAX_COMPLEMENTARY_LEADS,
    select_complementary_leads,
)
from learning_os.derive.search.t1_ranking import (
    CandidateScore,
    RankedPool,
    RankedRecord,
    RankOutcome,
    UnifiedRecord,
)
from learning_os.domain.snapshot import Repo
from learning_os.store.materials.presentation import compact_search_payload


def _rr(
    rid: str,
    score: float,
    *,
    origin: str = "canonical_note",
    sha: str = "",
    start: int = 1,
    end: int = 2,
    section_index: int = 0,
    version: int | None = None,
) -> RankedRecord:
    return RankedRecord(
        id=rid,
        score=score,
        origin=origin,
        display_origin=origin,
        title=rid,
        label=rid,
        section_title="sec",
        excerpt="NEVER_EMIT_EXCERPT_PROSE",
        reasons="E5",
        sha=sha,
        start=start,
        end=end,
        total_pages=20,
        lexical_score=score,
        semantic_z=score,
        semantic_cos=0.88,
        handle=f"{sha[:12]}:{start}" if sha else "",
        version=version,
        section_index=section_index,
    )


def test_complementary_leads_never_rescue_abstention_or_admit_score_only_extras(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "LearningOS/repository"
    repo_root.mkdir(parents=True)
    repo = Repo(root=repo_root)

    # 1. Abstained query -> empty even with --alternatives
    abstained = RankOutcome(leads=(), dense_used=True, top_score=4.1, floor=4.8, pool=None)
    assert select_complementary_leads(repo, {}, abstained) == ()

    # 2. High-scoring margin-suppressed candidate with ZERO structured linkage -> strictly rejected!
    lead = _rr("note-primary", 7.5, sha="1" * 64, start=1, end=2)
    unlinked = _rr("note-unlinked-high", 6.5, sha="2" * 64, start=1, end=2)
    r_lead = UnifiedRecord(
        id="note-primary", origin="canonical_note", title="P", shows="", headings="",
        concepts=("concept-a",), concept_text="", body="", sha="1" * 64, start=1, end=2,
    )
    r_unlinked = UnifiedRecord(
        id="note-unlinked-high", origin="canonical_note", title="U", shows="", headings="",
        concepts=("concept-unrelated",), concept_text="", body="", sha="2" * 64, start=1, end=2,
    )
    cands = (
        CandidateScore(r_lead, 5.0, 5.0, 0.90, 7.5),
        CandidateScore(r_unlinked, 4.5, 4.5, 0.89, 6.5),
    )
    pool = RankedPool(
        candidates=cands,
        by_id={c.record.id: c for c in cands},
        margin_suppressed=(unlinked,),
    )
    outcome = RankOutcome(leads=(lead,), dense_used=True, top_score=7.5, floor=4.8, pool=pool)
    assert select_complementary_leads(repo, {}, outcome) == ()


def test_complementary_leads_bounded_max_2_typed_basis_and_shared_projection(
    tmp_path: Path,
) -> None:
    los = tmp_path / "LearningOS"
    repo_root = los / "repository"
    mat_root = los / "materials"
    repo_root.mkdir(parents=True)
    mat_root.mkdir(parents=True)

    b_book = b"%PDF-1.4 exact textbook"
    b_lec = b"%PDF-1.4 course lec"
    b_ex = b"%PDF-1.4 course ex"
    s_book = hashlib.sha256(b_book).hexdigest()
    s_lec = hashlib.sha256(b_lec).hexdigest()
    s_ex = hashlib.sha256(b_ex).hexdigest()
    for rel, content in [
        ("books/book.pdf", b_book),
        ("course/lec.pdf", b_lec),
        ("course/ex.pdf", b_ex),
    ]:
        p = mat_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    repo = Repo(
        root=repo_root,
        sources={
            "source-book": {"id": "source-book", "title": "Book", "type": "book", "material": "material://books/book.pdf"},
            "source-course": {"id": "source-course", "title": "Course", "type": "course", "material": "material://course/"},
        },
        relations=[
            {"from": "concept-a", "to": "concept-contrast", "type": "contrasts-with"},
        ],
    )
    docs = {
        s_book: ("books/book.pdf", 100),
        s_lec: ("course/lec.pdf", 40),
        s_ex: ("course/ex.pdf", 20),
    }

    secret_prose = "PRIVATE_PROSE_MUST_NOT_LEAK_IN_COMPLEMENTARY"
    lead = _rr("note-primary", 8.0, sha=s_book, start=10, end=12)
    c1 = _rr("note-contrast", 6.8, sha="3" * 64, start=1, end=2)           # canonical_relation (perspective)
    c2 = _rr("note-same-book-later", 6.5, sha=s_book, start=40, end=42)    # shared_registered_work (complementary)
    c3 = _rr("card-1111111111111111-p1-2", 6.2, origin="private_card", sha=s_ex, start=1, end=2, version=1)  # shared_concept_distinct_origin (perspective)
    c4 = _rr("note-unlinked", 7.0, sha="4" * 64, start=1, end=2)           # highest score among suppressed, but UNLINKED -> rejected!

    recs = [
        UnifiedRecord("note-primary", "canonical_note", "P", "", "", ("concept-a",), "", "", sha=s_book, start=10, end=12),
        UnifiedRecord("note-contrast", "canonical_note", "C1", "", "", ("concept-contrast",), "", "", sha="3" * 64, start=1, end=2),
        UnifiedRecord("note-same-book-later", "canonical_note", "C2", "", "", ("concept-a",), "", "", sha=s_book, start=40, end=42),
        UnifiedRecord("card-1111111111111111-p1-2", "private_card", "C3", secret_prose, "", ("concept-a",), "", secret_prose, sha=s_ex, start=1, end=2, version=1, record_kind="card"),
        UnifiedRecord("note-unlinked", "canonical_note", "C4", "", "", ("concept-none",), "", "", sha="4" * 64, start=1, end=2),
    ]
    cands = tuple(CandidateScore(r, 4.0, 4.0, 0.85, 6.5) for r in recs)
    pool = RankedPool(
        candidates=cands,
        by_id={c.record.id: c for c in cands},
        margin_suppressed=(c4, c1, c2, c3),
    )
    outcome = RankOutcome(leads=(lead,), dense_used=True, top_score=8.0, floor=4.8, pool=pool)
    selected = select_complementary_leads(repo, docs, outcome)

    # Hard cap == 2; unlinked highest-scoring c4 strictly excluded!
    assert len(selected) == MAX_COMPLEMENTARY_LEADS == 2
    assert [s.id for s in selected] == ["note-contrast", "note-same-book-later"]
    assert selected[0].label == "perspective"
    assert selected[0].basis.relation == "canonical_relation"
    assert selected[0].basis.shared_ids == ("concept-a --[contrasts-with]--> concept-contrast",)
    assert selected[1].label == "complementary"
    assert selected[1].basis.relation == "shared_registered_work"

    from dataclasses import replace
    from unittest.mock import patch

    from learning_os.app.handlers.materials import _optional_leads
    from learning_os.store.materials import registry

    unrelated = replace(cands[2], record=replace(recs[2], concepts=("different-topic",)))
    different = replace(pool, by_id={**pool.by_id, c2.id: unrelated}, margin_suppressed=(c2,))
    assert not select_complementary_leads(repo, docs, replace(outcome, pool=different))
    with patch.object(registry, "build_material_identity_index",
                      wraps=registry.build_material_identity_index) as index:
        with patch("learning_os.derive.search.associative.build_associative_graph") as graph:
            gated = {}
            _optional_leads(gated, repo, docs, replace(outcome, top_score=4.9),
                            {"associate": True}, [])
            assert gated["associative"]["status"] == "gated-out"
            assert index.call_count == graph.call_count == 0
            graph.return_value.node_to_id = {}
            _optional_leads({}, repo, docs, outcome, {"associate": True, "alternatives": True}, [])
            assert index.call_count == graph.call_count == 1
            assert graph.call_args.kwargs["identities"] is not None

    # Sitting in the same course folder is not structured linkage.
    lead_lec = _rr("note-lec", 8.0, sha=s_lec, start=1, end=2)
    c_ex = _rr("note-ex", 6.4, sha=s_ex, start=1, end=2)
    r_lec = UnifiedRecord("note-lec", "canonical_note", "L", "", "", (), "", "", sha=s_lec, start=1, end=2)
    r_ex = UnifiedRecord("note-ex", "canonical_note", "E", "", "", (), "", "", sha=s_ex, start=1, end=2)
    pool_col = RankedPool(
        candidates=(CandidateScore(r_lec, 5.0, 5.0, 0.9, 8.0), CandidateScore(r_ex, 4.0, 4.0, 0.85, 6.4)),
        by_id={
            "note-lec": CandidateScore(r_lec, 5.0, 5.0, 0.9, 8.0),
            "note-ex": CandidateScore(r_ex, 4.0, 4.0, 0.85, 6.4),
        },
        margin_suppressed=(c_ex,),
    )
    col_selected = select_complementary_leads(
        repo, docs, RankOutcome(leads=(lead_lec,), dense_used=True, top_score=8.0, floor=4.8, pool=pool_col),
    )
    assert col_selected == ()

    # Shared full / compact / text projection & strictly prose-free!
    comp_dicts = [s.to_dict() for s in selected]
    full_payload = {
        "schema_version": 1,
        "contract": "material-search-v1",
        "snapshot_id": "sha256:" + "0" * 64,
        "status": "ok",
        "query": "test",
        "has_more": False,
        "hits": [],
        "leads": [],
        "lead_mode": "hybrid",
        "complementary_leads": comp_dicts,
    }
    compact = compact_search_payload(full_payload)
    assert compact["complementary_leads"] == comp_dicts
    rendered = material_search_text({
        "query": "test",
        "documents_indexed": 1,
        "documents_total": 1,
        "rows": [],
        "complementary_leads": comp_dicts,
    })
    assert "Complementary leads" in rendered
    assert "note-contrast" in rendered
    assert "NEVER_EMIT_EXCERPT_PROSE" not in json.dumps(compact)
    assert secret_prose not in json.dumps(compact)


def _select(
    tmp_path: Path,
    lead: UnifiedRecord,
    suppressed: list[UnifiedRecord],
    *relations: tuple[str, str, str],
):
    root = tmp_path / "LearningOS/repository"
    root.mkdir(parents=True, exist_ok=True)
    recs = [lead, *suppressed]
    cands = tuple(CandidateScore(r, 4.0, 4.0, 0.85, 6.5) for r in recs)
    ranked = [
        _rr(r.id, 8.0 - i, origin=r.origin, sha=r.sha, start=r.start, end=r.end, version=r.version)
        for i, r in enumerate(recs)
    ]
    return select_complementary_leads(
        Repo(root=root, relations=[{"from": a, "type": t, "to": b} for a, t, b in relations]),
        {},
        RankOutcome(
            leads=(ranked[0],), dense_used=True, top_score=8.0, floor=4.8,
            pool=RankedPool(
                candidates=cands, by_id={c.record.id: c for c in cands},
                margin_suppressed=tuple(ranked[1:]),
            ),
        ),
    )


def _rec(rid: str, *concepts: str, origin: str = "canonical_note", sha: str = "", page: int = 1) -> UnifiedRecord:
    return UnifiedRecord(
        rid, origin, rid, "", "", concepts, "", "", sha=sha, start=page, end=page,
        version=2 if origin == "private_card" else None,
    )


def test_relation_basis_reports_the_stored_direction_and_type(tmp_path: Path) -> None:
    stored = ("concept-a", "requires", "concept-b")
    forward = _select(tmp_path, _rec("note-lead", "concept-a"), [_rec("note-c", "concept-b")], stored)
    backward = _select(tmp_path, _rec("note-lead", "concept-b"), [_rec("note-c", "concept-a")], stored)
    for (lead,) in (forward, backward):
        assert lead.basis.shared_ids == ("concept-a --[requires]--> concept-b",)
        assert lead.label == "complementary"


def test_contrast_relation_decides_the_label_and_is_shown_first(tmp_path: Path) -> None:
    (lead,) = _select(
        tmp_path,
        _rec("note-lead", "concept-a", "concept-b", "concept-c", "concept-d", "concept-e"),
        [_rec("note-c", "concept-x")],
        *((f"concept-{c}", "requires", "concept-x") for c in "abcd"),
        ("concept-x", "contrasts-with", "concept-e"),
    )
    assert lead.label == "perspective"
    assert len(lead.basis.shared_ids) == 4
    assert lead.basis.shared_ids[0] == "concept-x --[contrasts-with]--> concept-e"


def test_revised_cards_and_crosswalk_notes_are_not_linkage(tmp_path: Path) -> None:
    sha = "c" * 64
    cards = [
        _rec(f"card-{sha[:16]}-p{p}-{p}", origin="private_card", sha=sha, page=p) for p in (1, 7)
    ]
    # ``supersedes`` is a card's own earlier version, so two revised cards of one
    # PDF are not each other's history.
    assert _select(tmp_path, cards[0], cards[1:]) == ()
    relation = ("concept-a", "requires", "concept-b")
    crosswalk = _rec("note-aml-book-crosswalk", "concept-b")
    lead = _rec("note-lead", "concept-a")
    assert _select(tmp_path, lead, [crosswalk], relation) == ()
    assert _select(tmp_path, crosswalk, [lead], relation) == ()


def test_only_candidates_above_the_primary_floor_are_offered(tmp_path: Path, monkeypatch) -> None:
    import numpy as np

    from learning_os.derive.search import t1_ranking

    root = tmp_path / "LearningOS/repository"
    root.mkdir(parents=True)
    cosines = [0.80] * 25 + [0.80 + 0.01 * step for step in range(1, 11)]
    recs = [_rec(f"note-{i:02d}", "concept-a") for i in range(len(cosines))]
    for rec in recs:
        rec.sections = (("s", "text"),)
    monkeypatch.setattr(t1_ranking, "build_unified_records", lambda *_a, **_k: (recs, []))
    monkeypatch.setattr(
        t1_ranking, "_dense_vectors",
        lambda _repo, records, _query: (
            [[np.asarray([cosines[int(r.id[-2:])], 0.0], dtype=np.float32)] for r in records],
            np.asarray([1.0, 0.0], dtype=np.float32),
        ),
    )
    outcome = t1_ranking.rank_records(
        Repo(root=root), {}, "unmatched words", study=True, capture_pool=True,
    )
    assert outcome.pool is not None
    suppressed = outcome.pool.margin_suppressed
    kept = {lead.id for lead in outcome.leads}
    assert outcome.leads and suppressed
    assert all(item.score >= outcome.floor for item in suppressed)
    assert not kept & {item.id for item in suppressed}
    # Each one lost to the margin or to the cap; nothing else is called suppressed.
    assert len(kept) + len(suppressed) == outcome.total_above_floor


def test_combined_associate_and_alternatives_runs_single_ranking_pass(
    tmp_path: Path,
) -> None:
    import os
    import shutil
    from unittest import mock

    import build_material_search_index as builder
    import material_text
    import materials_manifest
    import pytest
    from conftest import build_mini_repo
    from scenario_fixtures import FIXED_DAY, rich_world

    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_search
    from learning_os.derive.search import associative as assoc_mod
    from learning_os.derive.search import t1_ranking
    from learning_os.domain.material_inventory import render_manifest

    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext unavailable")
    os.umask(0o077)
    container = tmp_path / "world"
    container.mkdir(mode=0o700)
    root = build_mini_repo(container)
    rich_world(root)
    materials_dir = root.parent / "materials"
    manifest = materials_manifest.build(materials_dir)
    manifest["captured"] = FIXED_DAY
    manifest_path = root / "records/materials-manifest.yaml"
    manifest_path.write_text(render_manifest(manifest), encoding="utf-8")
    assert material_text.main([
        "--cache-dir", str(root / "generated/.text-cache"),
        "--manifest", str(manifest_path),
        "--materials-root", str(materials_dir),
    ]) == 0
    builder.build_index_generation(root)

    ctx = OpContext(
        root=root, operation="material.search", channel="cli", invocation="test", gateway="test",
    )
    # 1. Default search: zero graph work, zero associative/complementary keys
    with mock.patch.object(assoc_mod, "open_link_reader") as spy_link:
        default_res = material_search(
            ctx, {"query": "Chebyshev", "mode": "lexical", "json": True},
        )
    assert "associative" not in default_res.payload
    assert "complementary_leads" not in default_res.payload
    assert spy_link.call_count == 0

    # 2. Combined --associate + --alternatives executes rank_records ONCE
    with mock.patch.object(
        t1_ranking, "rank_records", wraps=t1_ranking.rank_records,
    ) as spy_rank:
        combined = material_search(
            ctx,
            {
                "query": "Chebyshev",
                "mode": "lexical",
                "associate": True,
                "alternatives": True,
                "json": True,
            },
        )
    assert spy_rank.call_count == 1
    assert "associative" in combined.payload
    assert "complementary_leads" in combined.payload
    assert len(combined.payload["complementary_leads"]) <= MAX_COMPLEMENTARY_LEADS



def test_shared_anchor_requires_matching_identity_and_current_provenance(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from learning_os.derive import claim_epistemics
    from learning_os.derive.search import complementary as links
    from learning_os.domain.note_claims import anchor_digest, claim_digest

    repo = Repo(root=tmp_path)
    monkeypatch.setattr(claim_epistemics, "reverify_anchor", lambda *args: {})
    for name, page in (("a", 1), ("b", 9), ("c", 1)):
        anchor = {"source_id": "source-book", "material_sha256": "a" * 64,
                  "locator": {"page": page}, "evidence": {"quote": "demo"}}
        anchor["anchor_sha256"] = anchor_digest(anchor)
        claim = {"claim_id": "claim-" + name, "statement": name, "evidence_anchors": [anchor]}
        claim["claim_sha256"] = claim_digest(claim)
        repo.notes[name] = SimpleNamespace(meta={"claims": [claim]}, path=tmp_path / name)
    a = links._note_claim_anchors(repo, "a")
    assert a and not a.intersection(links._note_claim_anchors(repo, "b"))
    assert a == links._note_claim_anchors(repo, "c")
    repo.notes["c"].meta["claims"][0]["statement"] = "changed"
    assert not links._note_claim_anchors(repo, "c")
    repo.notes["a"].path.write_bytes(b"current")
    pin = hashlib.sha256(b"current").hexdigest()
    card = {"card": "card-a", "claims": [{"note_id": "a", "source_sha256": pin}]}
    assert links._load_card_claim_links(repo, {"card-a"}, [card]) == {"card-a": {"a"}}
    assert not links._load_card_claim_links(repo, {"card-a"}, [card, card])
    repo.notes["a"].path.write_bytes(b"changed")
    assert not links._load_card_claim_links(repo, {"card-a"}, [card])
