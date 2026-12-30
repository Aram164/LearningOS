"""Tests for Milestone 1 stateless cognitive-I/O projections (Phase 1)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from repo_builders import rich_fixture

from learning_os.app.agent_projections import (
    AGENT_DOSSIER_CONTRACT,
    AGENT_NOTE_CONTENT_SEARCH_CONTRACT,
    AGENT_RECORD_SEARCH_CONTRACT,
    agent_dossier_payload,
    agent_note_content_search_payload,
    agent_record_search_payload,
)
from learning_os.store.materials.presentation import (
    AGENT_MEMORY_EXPLORE_CONTRACT,
    AGENT_SEARCH_CONTRACT,
    EVIDENCE_CARD_CONTRACT,
    EVIDENCE_CARDS_CONTRACT,
    agent_memory_explore_payload,
    agent_search_payload,
    evidence_card_payload,
    evidence_cards_payload,
)

ROOT = Path(__file__).resolve().parent.parent
LOS = ROOT / "tools/los.py"

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
SNAP = "sha256:" + "1" * 64


def _run_los(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(LOS), "--root", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_agent_search_payload_interns_sources_and_preserves_full_digests_on_leads() -> None:
    raw = {
        "schema_version": 1,
        "contract": "material-search-v1",
        "snapshot_id": SNAP,
        "status": "ok",
        "query": "predicate pushdown",
        "retrieval_mode": "hybrid",
        "semantic_index_status": "current",
        "semantic": {"requested_mode": "hybrid"},
        "has_more": True,
        "scan_truncated": False,
        "observations_sha256": "obs123",
        "freshness": {"matches_text_cache": True, "changed_shas": []},
        "coverage": {
            "documents_indexed": 10, "documents_total": 10,
            "pages_indexed": 100, "pages_total": 100,
            "pages_without_text": 0, "scope_complete": True,
            "documents_without_text": [], "excluded_cache_entries": [],
            "unindexed_route_materials": [],
        },
        "completeness": {
            "scope": "bounded-window",
            "window": {"offset": 0, "limit": 2, "returned": 2},
            "has_more": True,
            "truncated": True,
            "scan_truncated": False,
            "total_hits": 12,
            "total_hits_known": True,
            "continuation_required": True,
            "continuation_reason": "more-results",
            "continuation_reasons": ["more-results"],
            "continuation": {
                "available": True,
                "next_offset": 2,
                "expected_observations_required": True,
                "hint": "continue with --offset 2",
            },
            "coverage_complete": True,
            "exhaustive": False,
            "evidence_complete": False,
            "notice": "Showing 2 of 12 matches. More results exist.",
        },
        "study": {"session": "sess-1", "cards": 1, "review": "unreviewed private cards; never coverage evidence"},
        "lead_mode": "hybrid",
        "leads": [
            {
                "id": "card-1", "origin": "private_card", "version": 2,
                "source_sha256": SHA_B, "handle": f"{SHA_B[:12]}:10",
                "start": 10, "end": 11, "section": 0,
                "coverage_evidence": False, "review": "unreviewed",
            }
        ],
        "associative": {
            "status": "ok", "reason": None, "link_index_status": "current",
            "seed_ids": ["card-1"], "edge_family_counts": {"record_concept": 4},
            "nodes": [
                {
                    "id": "card-2", "origin": "private_card", "version": 1,
                    "source_sha256": SHA_C, "handle": f"{SHA_C[:12]}:42",
                    "start": 42, "end": 43, "ppr_score": 0.12,
                    "edge_families": ["record_concept"], "connected_via": ["concept-a"],
                    "via_seed": "card-1", "review": "unreviewed", "coverage_evidence": False,
                }
            ],
        },
        "complementary_leads": [
            {
                "id": "note-1", "origin": "note", "version": None,
                "source_sha256": None, "handle": None, "start": None, "end": None,
                "section": 2, "label": "complementary",
                "basis": {"relation": "canonical_relation", "via_lead_id": "card-1", "shared_ids": ["a"]},
                "review": "lead", "coverage_evidence": False,
            }
        ],
        "hits": [
            {
                "rank": 1, "page": 12, "pages": [12], "span_pages": "pdf p. 12",
                "material": "books/db.pdf", "sha256": SHA_A, "title": "DB Book",
                "bibliographic": {"source_ids": ["source-db"], "year": 2020},
                "bindings": [{"unit": "unit-1"}, {"unit": "unit-1"}, {"unit": "unit-2"}],
                "snippet": "Pushdown selection before join.",
                "section": {"title": "Query Opt", "start_page": 10, "end_page": 20, "path": ["Ch1", "Query Opt"], "level": 2},
                "channels": ["lexical", "semantic"],
                "cards": [
                    {
                        "card": "card-hit-1", "version": 1, "pages": "pdf p. 12",
                        "material": "books/db.pdf", "file_sha256": f"sha256:{SHA_A}",
                        "kinds": ["definition"], "paraphrase": "Explains pushdown.",
                        "concepts": ["concept-opt"], "dangling_concepts": [],
                        "review": "unreviewed", "coverage_evidence": False,
                        "paraphrase_truncated": False, "pointers_total": 1,
                        "pointer_labels": ["p.12: eq 1"],
                    }
                ],
            },
            {
                "rank": 2, "page": 15, "pages": [15, 16], "span_pages": "pdf pp. 15-16",
                "material": "books/db.pdf", "sha256": SHA_A, "title": "DB Book",
                "bibliographic": {"source_ids": ["source-db"], "year": 2020},
                "bindings": [{"unit": "unit-1"}],
                "snippet": "Join reordering cost.",
                "section": {"title": "Join Order", "start_page": 14, "end_page": 19},
                "channels": ["semantic"],
            },
        ],
    }

    projected = agent_search_payload(raw)
    assert projected["contract"] == AGENT_SEARCH_CONTRACT
    assert projected["snapshot_id"] == SNAP
    assert projected["observations_sha256"] == "obs123"
    assert projected["fresh"] is True
    assert projected["coverage"]["docs"] == "10/10"
    assert projected["completeness"]["next_offset"] == 2
    assert projected["completeness"]["continuation_required"] is True

    # Two hits share S1; leads & associative nodes intern FULL digests SHA_B and SHA_C (never truncated!)
    sources = projected["sources"]
    assert len(sources) == 3
    assert sources["S1"]["material"] == "books/db.pdf"
    assert sources["S1"]["sha256"] == f"sha256:{SHA_A}"
    assert sources["S1"]["units"] == ["unit-1", "unit-2"]
    assert sources["S2"]["sha256"] == f"sha256:{SHA_B}"
    assert sources["S3"]["sha256"] == f"sha256:{SHA_C}"

    hits = projected["hits"]
    assert [h["src"] for h in hits] == ["S1", "S1"]
    assert "pages" not in hits[0] and "span_pages" not in hits[0]
    assert hits[1]["span_pages"] == "pdf pp. 15-16"
    assert hits[0]["section"] == "Query Opt (10-20)"
    # Embedded card preserves paraphrase & unreviewed disclosure without repeating material/file_sha256
    card0 = hits[0]["cards"][0]
    assert "material" not in card0 and "file_sha256" not in card0
    assert card0["paraphrase"] == "Explains pushdown."
    assert card0["review"] == "unreviewed"
    assert projected["study"]["disclosure"] == "cards_unreviewed;not_coverage_evidence"
    assert projected["lead_disclosure"] == "leads_unverified;not_coverage_evidence"
    # Leads reference full interned digests
    assert projected["leads"][0]["src"] == "S2"
    assert projected["associative"]["nodes"][0]["src"] == "S3"
    assert projected["complementary_leads"][0]["section"] == 2


def test_agent_memory_explore_preserves_all_pointers_and_interns_sources() -> None:
    ptrs = [{"page": i, "kind": "intuition", "label": f"pointer {i}"} for i in range(1, 8)]
    raw = {
        "schema_version": 1,
        "contract": "material-memory-explore-v1",
        "snapshot_id": SNAP,
        "query": "streaming",
        "mode": "hybrid",
        "dense_used": True,
        "store_status": "ok",
        "scope": {"unit": None, "module": None, "source": None, "material": None},
        "cards_total_in_scope": 20,
        "cards_without_indexed_source": 0,
        "cards": [
            {
                "card": "card-1", "version": 1, "recorded_source_digest": SHA_A,
                "material": "books/ddia.pdf", "handle": f"{SHA_A[:12]}:490",
                "inspected_range": {"start": 490, "end": 491}, "page_total": 600,
                "kinds": ["intuition"], "concepts": ["concept-cdc"],
                "pointers": ptrs, "trigger_fields_present": ["mechanisms"],
                "matched_section": "summary", "claims_count": 0, "supersedes": None,
                "review": "unreviewed", "coverage_evidence": False,
                "score": 5.2, "reasons": "semantic", "read_command": "material-card card-1",
            },
            {
                "card": "card-2", "version": 1, "recorded_source_digest": SHA_A,
                "material": "books/ddia.pdf", "handle": f"{SHA_A[:12]}:495",
                "inspected_range": {"start": 495, "end": 496}, "page_total": 600,
                "kinds": ["intuition"], "concepts": ["concept-cdc"],
                "pointers": ptrs[:2], "trigger_fields_present": [],
                "matched_section": "pointers", "claims_count": 1, "supersedes": None,
                "review": "unreviewed", "coverage_evidence": False,
                "score": 4.9, "reasons": "lexical", "read_command": "material-card card-2",
            },
        ],
        "completeness": {"scope": "complete-matched-set", "continuation_required": False},
        "next_commands": ["material-cards card-1 card-2"],
    }

    projected = agent_memory_explore_payload(raw)
    assert projected["contract"] == AGENT_MEMORY_EXPLORE_CONTRACT
    assert projected["representation"] == "lossless-normalized"
    assert projected["snapshot_id"] == SNAP
    assert len(projected["sources"]) == 1
    assert projected["sources"]["S1"]["sha256"] == f"sha256:{SHA_A}"
    # Critique A fix: ALL 7 pointers preserved verbatim, never capped at 4
    assert len(projected["cards"][0]["pointers"]) == 7
    assert projected["cards"][0]["pointers"] == ptrs


def test_evidence_card_and_cards_projections_preserve_paraphrase_and_declare_omissions() -> None:
    card_a = {
        "card": "card-1", "version": 2, "pages": "pdf pp. 10-11",
        "material": "books/ddia.pdf", "file_sha256": f"sha256:{SHA_A}",
        "kinds": ["intuition"], "paraphrase": "Substantive paraphrase about CDC.",
        "pointers": [{"page": 10, "kind": "intuition", "label": "CDC stream"}],
        "concepts": ["concept-cdc"], "dangling_concepts": ["concept-old"],
        "review": "unreviewed", "coverage_evidence": False,
        "mechanisms": ["log-compaction"], "supersedes": 1,
        "record_sha256": f"sha256:{SHA_B}",
        "written": {"at": "2026-12-01T00:00:00Z", "entry": "rd-1"},
        "settlement": {"entry": "rd-1", "settled_at": "2026-12-01T00:01:00Z"},
        "source": {"status": "ok", "material": "books/ddia.pdf", "current_digest": SHA_A},
    }
    single = evidence_card_payload({
        "schema_version": 1, "contract": "material-card-read-v1",
        "session": "sess-1", "card": card_a,
    })
    assert single["contract"] == EVIDENCE_CARD_CONTRACT
    assert single["projection"] == "evidence"
    assert single["omitted_fields"] == ["settlement", "written"]
    assert single["card"]["paraphrase"] == "Substantive paraphrase about CDC."
    assert single["card"]["pointers"] == card_a["pointers"]
    assert single["card"]["mechanisms"] == ["log-compaction"]
    assert single["card"]["dangling_concepts"] == ["concept-old"]
    assert "settlement" not in single["card"] and "written" not in single["card"]
    assert single["sources"]["S1"]["source_status"] == "ok"

    batch = evidence_cards_payload({
        "schema_version": 1, "contract": "material-cards-read-v1",
        "session": "sess-1", "projection": "evidence", "count": 2,
        "results": [
            {"index": 0, "selector": {"card": "card-1"}, "card": card_a},
            {"index": 1, "selector": {"card": "card-1", "version": 2}, "card": card_a},
        ],
    })
    assert batch["contract"] == EVIDENCE_CARDS_CONTRACT
    assert len(batch["sources"]) == 1
    # Unpinned selector omitted; pinned version selector preserved
    assert "selector" not in batch["results"][0]
    assert batch["results"][1]["selector"] == {"card": "card-1", "version": 2}


def test_agent_dossier_payload_strips_other_unit_routes_but_preserves_full_unit_routes() -> None:
    other_routes = [
        {"unit_id": f"unit-other-{i}", "id": f"route-o-{i}", "angle_detail": "x" * 200}
        for i in range(25)
    ]
    own_route = {
        "unit_id": "unit-target", "id": "route-target", "source_id": "source-1",
        "title": "Target Route", "locator": "pp. 10-20", "depth": "deep",
        "angle": "main", "angle_detail": "Crucial detail preserved verbatim.",
        "scope": "current", "format": "book", "covers": ["k1"], "vault_path": "material://s/b.pdf",
    }
    raw = {
        "schema_version": 1, "snapshot_id": SNAP, "contract": "unit-dossier",
        "unit_id": "unit-target", "module_id": "module-1",
        "key": "context://unit-target/semantic-dossier@1234",
        "hashes": {
            "knowledge-map": "h1", "source-map": "h2", "routes": "h3",
            "evidence": "h4", "semantic-contract": "h5", "operator-contract": "h6",
        },
        "served_from_cache": True, "evidence_files": 2, "claims": {"total": 0},
        "content": {
            "unit": "unit-target",
            "knowledge-map": {"nodes": [{"id": "k1"}]},
            "routes": [own_route],
            "source-map": {
                "module_id": "module-1",
                "sources": [
                    {
                        "source_id": "source-1", "role": "spine", "priority": 1,
                        "when": "first", "why": "core",
                        "unit_routes": [own_route, *other_routes],
                    }
                ],
            },
            "evidence": {"material://s/b.pdf": SHA_A, "material://s/c.pdf": SHA_B},
            "contracts": {"semantic-contract": "1"},
        },
    }

    projected = agent_dossier_payload(raw)
    assert projected["contract"] == AGENT_DOSSIER_CONTRACT
    assert projected["representation"] == "selective-dossier"
    assert set(projected["omitted_fields"]) == {"source_map.other_unit_routes", "evidence"}
    # Critique A fix: full own unit route attributes preserved verbatim
    assert projected["routes"] == [own_route]
    assert projected["module_sources"][0]["applies_to_unit"] is True
    assert projected["module_sources"][0]["module_routes_count"] == 26
    assert projected["evidence_omitted"] is True
    assert projected["evidence_sha256"] == "h4"
    assert len(json.dumps(projected)) < len(json.dumps(raw)) * 0.4

    expanded = agent_dossier_payload(raw, include_evidence=True, include_source_map=True)
    assert expanded["representation"] == "lossless-normalized"
    assert expanded["omitted_fields"] == []
    assert expanded["evidence"] == raw["content"]["evidence"]
    assert expanded["source_map"] == raw["content"]["source-map"]


def test_agent_note_content_search_guides_empty_literal_and_results() -> None:
    raw = {
        "schema_version": 1, "snapshot_id": SNAP, "contract": "note-content-search",
        "items": [], "total": 0, "next_offset": None,
        "closest": [
            {"id": "note-1", "title": "Opt", "section": "Opt > Pushdown", "text": "Detail " * 60},
        ],
    }
    projected = agent_note_content_search_payload(
        raw,
        raw_terms=["query", "pushdown", "compiler"],
        term_hits=[5, 2, 0],
        closest_section_indices={("note-1", "Opt > Pushdown"): 3},
    )
    assert projected["contract"] == AGENT_NOTE_CONTENT_SEARCH_CONTRACT
    assert projected["snapshot_id"] == SNAP
    assert projected["reason"] == "literal_and_no_match"
    assert projected["term_hits"] == {"query": 5, "pushdown": 2, "compiler": 0}
    assert "material-search --mode hybrid" in str(projected["routing_hint"])
    assert projected["closest"][0]["section_index"] == 3
    assert projected["closest"][0]["read_command"] == "note-read note-1 --section 3"
    assert len(projected["closest"][0]["text"]) <= 240

    rec = agent_record_search_payload([{"id": "note-1", "type": "note"}], snapshot_id=SNAP)
    assert rec["contract"] == AGENT_RECORD_SEARCH_CONTRACT
    assert rec["snapshot_id"] == SNAP
    assert rec["total"] == 1


def test_cli_dossier_and_search_agent_projection_roundtrip(mini_repo: Path) -> None:
    rich_fixture(mini_repo)
    repo = mini_repo
    # Default search remains unchanged; --projection agent returns normalized envelope
    default_res = _run_los(repo, "search", "demo", "--json")
    assert default_res.returncode == 0
    assert isinstance(json.loads(default_res.stdout), list)

    agent_res = _run_los(repo, "search", "demo", "--projection", "agent", "--json")
    assert agent_res.returncode == 0
    agent_data = json.loads(agent_res.stdout)
    assert agent_data["contract"] == AGENT_RECORD_SEARCH_CONTRACT
    assert agent_data["snapshot_id"].startswith("sha256:")

    # Empty literal-AND --content search with --projection agent includes term_hits & routing_hint
    empty_res = _run_los(
        repo, "search", "nonexistent_alpha nonexistent_beta",
        "--content", "--projection", "agent", "--json",
    )
    assert empty_res.returncode == 0
    empty_data = json.loads(empty_res.stdout)
    assert empty_data["contract"] == AGENT_NOTE_CONTENT_SEARCH_CONTRACT
    assert empty_data["total"] == 0
    assert empty_data["reason"] == "literal_and_no_match"
    assert empty_data["term_hits"] == {"nonexistent_alpha": 0, "nonexistent_beta": 0}

    # Dossier --include-evidence without --projection agent fails closed (exit 2)
    bad_dossier = _run_los(repo, "dossier", "unit-demo-l01", "--include-evidence")
    assert bad_dossier.returncode == 2

    # Valid dossier --projection agent succeeds and includes hashes & full unit routes
    good_dossier = _run_los(repo, "dossier", "unit-demo-l01", "--projection", "agent", "--json")
    assert good_dossier.returncode == 0
    dossier_data = json.loads(good_dossier.stdout)
    assert dossier_data["contract"] == AGENT_DOSSIER_CONTRACT
    assert dossier_data["unit_id"] == "unit-demo-l01"
    assert dossier_data["evidence_omitted"] is True
    assert dossier_data["source_map_mode"] == "unit-summary"

    # Explicit expansion restores full evidence and source_map
    full_dossier = _run_los(
        repo, "dossier", "unit-demo-l01",
        "--projection", "agent", "--include-evidence", "--include-source-map", "--json",
    )
    assert full_dossier.returncode == 0
    full_data = json.loads(full_dossier.stdout)
    assert full_data["representation"] == "lossless-normalized"
    assert full_data["evidence_omitted"] is False
    assert full_data["source_map_mode"] == "full"


def test_cli_material_search_rejects_compact_plus_agent(mini_repo: Path) -> None:
    res = _run_los(mini_repo, "material-search", "test", "--compact", "--projection", "agent", "--json")
    assert res.returncode == 2
