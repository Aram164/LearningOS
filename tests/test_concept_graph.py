"""Witness direction, curated eligibility and bounds of the concept walk."""

import pytest

from learning_os.derive.concept_graph import (
    GraphCaps,
    neighbourhood,
    resolve_seeds,
    seeds_in_text,
)


def _edge(source: str, target: str, kind: str = "builds-on", status: str = "active") -> dict:
    return {"from": source, "to": target, "type": kind, "status": status}


def test_graph_walks_both_directions_preserving_the_stored_edge():
    rows = [_edge("a", "b"), _edge("b", "c", "contrasts-with"), _edge("b", "excluded", status="vetoed")]
    forward = neighbourhood(rows, ["a"])
    backward = neighbourhood(rows, ["c"])
    assert forward.neighbour_ids() == ["b", "c"]
    assert forward.paths == ["a --[builds-on]--> b", "a --[builds-on]--> b --[contrasts-with]-- c"]
    assert backward.paths == ["c --[contrasts-with]-- b", "c --[contrasts-with]-- b <--[builds-on]-- a"]
    assert {"from": "a", "type": "builds-on", "to": "b"} in backward.edges
    assert "excluded" not in repr(forward.to_dict())
    assert forward.to_dict() == neighbourhood(rows, ["a"]).to_dict()


@pytest.mark.parametrize(("cap", "rows", "seeds", "expected"), [
    ("max_seeds", [], ["a", "b", "c", "d", "e", "f"], 5),
    ("max_hops", [_edge("a", "b"), _edge("b", "c"), _edge("c", "d")], ["a"], 2),
    ("max_nodes", [_edge("a", str(i)) for i in range(30)], ["a"], 20),
    ("max_edges", [_edge(str(i), str(j)) for i in range(9) for j in range(i + 1, 9)], ["0", "1"], 30),
])
def test_caps_are_reported_when_they_truncate(cap, rows, seeds, expected):
    result = neighbourhood(rows, seeds)
    assert result.truncated
    assert getattr(GraphCaps(), cap) == expected
    actual = {
        "max_seeds": len(result.seeds), "max_hops": max(node["hop"] for node in result.nodes),
        "max_nodes": len(result.nodes), "max_edges": len(result.edges),
    }
    assert actual[cap] == expected


def test_seed_resolution_prefers_long_names_and_refuses_ambiguous_names():
    concepts = {
        "concept-probability": {"label": "Probability", "aliases": ["chance"]},
        "concept-conditional": {"label": "Conditional probability", "aliases": ["chance"]},
    }
    assert seeds_in_text(concepts, "What is conditional probability?") == ["concept-conditional"]
    assert resolve_seeds(concepts, ["chance", "PROBABILITY"]) == (["concept-probability"], ["chance"])
    assert seeds_in_text(concepts, "Chance") == []
    assert seeds_in_text(concepts, "Chance and conditional probability") == ["concept-conditional"]
    concepts["concept-probability"]["aliases"].append("Conditional-probability")
    assert seeds_in_text(concepts, "What is conditional probability?") == []


_ABSENT = object()


@pytest.mark.parametrize(("status", "expected_active"), [
    (_ABSENT, True),
    ("active", True),
    ("retracted", False),
    ("vetoed", False),
    (None, False),
    ("", False),
    ("archived-unknown", False),
])
def test_is_active_seven_state_boundary_matrix_across_consumers(mini_repo, status, expected_active):
    from learning_os.derive.projection.atlas_boards import build_atlas_boards
    from learning_os.derive.projection.canvas import build_concept_canvas, concept_depths
    from learning_os.derive.projection.concepts import (
        build_backlinks_semantic,
        build_concept_map_body,
        build_dependency_report_body,
    )
    from learning_os.derive.validation.core import Validator
    from learning_os.domain.relations import is_active, is_decorated
    from learning_os.store.loader import load_repo

    row: dict[str, object] = {
        "from": "concept-expected-value",
        "type": "requires",
        "to": "concept-variance",
    }
    if status is not _ABSENT:
        row["status"] = status

    assert is_active(row) is expected_active
    assert is_decorated(row) is (not expected_active)
    assert is_decorated({"from": "a", "type": "requires", "to": "b", "pinned": True}) is True
    assert is_decorated({"from": "a", "type": "requires", "to": "b", "origin": "aram"}) is True

    walk = neighbourhood([row], ["concept-expected-value"])
    assert walk.neighbour_ids() == (["concept-variance"] if expected_active else [])

    repo = load_repo(mini_repo)
    base_rel = {"from": "concept-variance", "type": "requires", "to": "concept-expected-value"}
    if status is not _ABSENT:
        base_rel["status"] = status
    repo.relations = [base_rel]

    backlinks = build_backlinks_semantic(repo)
    ev_out = backlinks["concept_relations"].get("concept-variance", {}).get("outgoing", [])
    assert (len(ev_out) == 1) is expected_active

    dep_body = build_dependency_report_body(repo, backlinks)
    assert ("direct: `concept-expected-value`" in dep_body) is expected_active

    map_body = build_concept_map_body(repo)
    assert ("-->" in map_body) is expected_active

    depths = concept_depths(repo.relations, {"concept-variance", "concept-expected-value"})
    assert depths["concept-variance"] == (1 if expected_active else 0)

    canvas = build_concept_canvas(repo, "2026-12-22T00:00:00Z")
    assert (len(canvas["edges"]) == 1) is expected_active
    assert (len(canvas["nodes"]) == 2) is expected_active

    catalog, _files = build_atlas_boards(repo, {"module_to_concepts": {}, "unit_to_concepts": {}})
    global_entry = next(entry for entry in catalog if entry["kind"] == "global")
    assert global_entry["relation_count"] == (1 if expected_active else 0)

    # Reverse strict edge completes a 2-cycle only when the tested edge is active.
    repo.relations = [
        {"from": "concept-expected-value", "type": "requires", "to": "concept-variance"},
        base_rel,
    ]
    validator = Validator(repo)
    validator._prerequisite_cycle()
    cycle_codes = [issue.code for issue in validator.issues if issue.code == "REL-PREREQ-CYCLE"]
    assert (len(cycle_codes) == 1) is expected_active



def test_edges_carry_the_stored_relation_context_source_and_evidence():
    rows = [{
        "from": "a", "to": "b", "type": "builds-on",
        "context": "only when " + "ä" * 300,
        "source": "note-context",
        "evidence": [{
            "source_id": "source-demo-book", "material_relpath": "source-demo-book/book.pdf",
            "file_sha256": "0" * 64, "page": 3, "quote": "The quoted sentence.",
        }],
    }]
    walk = neighbourhood(rows, ["a"])
    [edge] = walk.edges
    assert (edge["from"], edge["type"], edge["to"]) == ("a", "builds-on", "b")
    assert edge["source"] == "note-context"
    assert len(edge["context"]) == 240 and edge["context"].endswith("\u2026")
    assert edge["context_preview"] and edge["evidence_basis"] == "recorded-only"
    assert edge["evidence"] == [{
        "source_id": "source-demo-book", "material": "source-demo-book/book.pdf",
        "file_sha256": "0" * 64, "page": 3, "quote": "The quoted sentence.",
    }]
    copied = walk.to_dict()["edges"][0]
    copied["evidence"][0]["page"] = 99
    assert walk.edges[0]["evidence"][0]["page"] == 3


def test_edge_evidence_is_never_invented_and_quotes_give_way_when_too_large():
    bare = neighbourhood([{"from": "a", "to": "b", "type": "requires"}], ["a"])
    assert bare.edges == [{"from": "a", "type": "requires", "to": "b"}]
    evidence = [{
        "source_id": "source-demo-book", "material_relpath": "m.pdf",
        "file_sha256": "0" * 64, "page": page, "quote": "q" * 240,
    } for page in (1, 2, 3, 4)]
    rows = [{"from": "a", "to": "b", "type": "builds-on", "evidence": evidence, "status": "vetoed"},
            {"from": "a", "to": "c", "type": "builds-on", "evidence": evidence,
             "evidence_disputed": True}]
    edges = neighbourhood(rows, ["a"]).edges
    assert [edge["to"] for edge in edges] == ["c"]
    [edge] = edges
    assert edge["evidence_truncated"] is True and edge["evidence_disputed"] is True
    assert [ref["page"] for ref in edge["evidence"]] == [1, 2, 3]
    assert edge["references_omitted"] == 1 and edge["quotes_omitted"]
    assert all("quote" not in ref for ref in edge["evidence"])
    assert all(set(ref) == {"source_id", "material", "file_sha256", "page"} for ref in edge["evidence"])


def test_recorded_identity_survives_unicode_and_preview_trimming():
    import json

    from learning_os.derive.concept_graph import MAX_EDGE_EVIDENCE_BYTES

    binding = {"source_id": "source-two", "material_relpath": "ü.pdf",
               "file_sha256": "f" * 64, "page": 3, "quote": "quoted  exactly"}
    row = {"from": "a", "to": "b", "type": "builds-on", "evidence": [
        {**binding, "material_relpath": "紀" * 300}, binding,
        {**binding, "source_id": "source-one", "file_sha256": "0" * 64}]}
    [edge] = neighbourhood([row], ["b"]).edges
    assert edge == neighbourhood([row], ["a"]).edges[0]
    assert edge["references_omitted"] == 1
    assert edge["evidence"][0]["quote"] == "quoted  exactly"
    assert [r["file_sha256"] for r in edge["evidence"]] == ["f" * 64, "0" * 64]
    assert len(json.dumps(edge["evidence"], ensure_ascii=False, separators=(",", ":")).encode()) <= MAX_EDGE_EVIDENCE_BYTES
    row["evidence"] = [{**binding, "quote": "a " * 200}]
    [edge] = neighbourhood([row], ["a"]).edges
    assert edge["evidence_truncated"] and "quote" not in edge["evidence"][0]
    assert edge["evidence"][0]["quote_preview"].endswith("…")
