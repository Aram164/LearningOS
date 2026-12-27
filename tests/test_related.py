"""Ranked symmetric connection retrieval.

`related` walks one hop over declared edges plus every backlink table in
both directions, so membership one way always implies the reverse edge
(JF-15). Results rank deterministically — more distinct edges first,
then recorded stage use-evidence per source exactly as material-context
ranks it, then stable id — and each result names its edges in `via`.
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import yaml
from repo_builders import run_los

from learning_os.app.handlers.reads import related_records


def _record(rid, rtype="note", **fields):
    record = {"id": rid, "type": rtype, "title": rid, "path": f"{rid}.md"}
    record.update(fields)
    return record


def _manifest(records, backlinks=None, relations=None,
              project_relationships=None, project_aliases=None,
              module_concept_edges=None):
    return {
        "records": records,
        "backlinks": backlinks or {},
        "relations": relations or [],
        "project_relationships": project_relationships or [],
        "project_aliases": project_aliases or {},
        "module_concept_edges": module_concept_edges or [],
    }


def _stage_edge(concept_id, unit_id, stage_id, kind="stage-concept"):
    return {
        "module_id": "module-demo",
        "concept_id": concept_id,
        "evidence": [{
            "kind": kind,
            "unit_id": unit_id,
            "study_map_id": "study-map-demo",
            "stage_id": stage_id,
        }],
    }


def _repo_with_feedback(entries):
    study_map = SimpleNamespace(data={"stages": [{"source_feedback": entries}]})
    return SimpleNamespace(study_maps={"map-demo": study_map})


def test_cli_related_is_symmetric_between_note_and_workspace(mini_repo):
    note_side = run_los(mini_repo, "related", "note-demo")
    assert note_side.returncode == 0, note_side.stderr
    note_payload = json.loads(note_side.stdout)
    assert note_payload["contract"] == "related-records"
    assert note_payload["id"] == "note-demo"
    assert note_payload["offset"] == 0
    assert note_payload["next_offset"] is None
    from_note = {row["id"]: row for row in note_payload["items"]}
    assert "workspace-demo" in from_note
    assert "inverse:workspace_to_notes" in from_note["workspace-demo"]["via"]
    assert "concept-expected-value" in from_note
    assert "source-demo-book" in from_note

    ws_side = run_los(mini_repo, "related", "workspace-demo")
    assert ws_side.returncode == 0, ws_side.stderr
    from_ws = {row["id"]: row for row in json.loads(ws_side.stdout)["items"]}
    assert "note-demo" in from_ws


def test_cli_related_unknown_id_refuses(mini_repo):
    result = run_los(mini_repo, "related", "note-missing")
    assert result.returncode == 2
    assert "record not found" in result.stderr


def test_ranking_prefers_edges_then_evidence_then_id():
    center = _record("r", "unit", concepts=["a"], sources=["a", "s-pos", "s-neg", "s-none"],
                     notes=["a", "b"])
    manifest = _manifest([
        center, _record("a"), _record("b"), _record("s-pos", "source"),
        _record("s-neg", "source"), _record("s-none", "source"),
    ])
    repo = _repo_with_feedback([
        {"source_id": "s-pos", "feedback": "helpful"},
        {"source_id": "s-pos", "feedback": "skipped"},
        {"source_id": "s-neg", "feedback": "too-advanced"},
    ])
    out = related_records(manifest, "r", repo)
    assert [row["id"] for row in out] == ["a", "s-pos", "b", "s-none", "s-neg"]
    assert out[0]["via"] == ["concepts", "notes", "sources"]
    assert out[1]["via"] == ["sources"]


def test_ranking_without_repo_is_stable_by_edges_then_id():
    center = _record("r", "unit", concepts=["a"], notes=["a", "b"])
    manifest = _manifest([center, _record("a"), _record("b"), _record("c")])
    out = related_records(manifest, "r")
    assert [row["id"] for row in out] == ["a", "b"]


def test_backlink_tables_are_walked_both_ways():
    note = _record("note-a", concepts=["concept-x"])
    manifest = _manifest(
        [note, _record("note-b"), _record("concept-x", "concept"),
         _record("workspace-w", "workspace")],
        backlinks={
            "workspace_to_notes": {"workspace-w": ["note-a"]},
            "concept_to_notes": {"concept-x": ["note-a", "note-b"]},
            "note_incoming": {"note-a": ["note-b"]},
        },
    )
    from_note = {row["id"]: row for row in related_records(manifest, "note-a")}
    assert from_note["workspace-w"]["via"] == ["inverse:workspace_to_notes"]
    assert from_note["concept-x"]["via"] == ["concepts", "inverse:concept_to_notes"]
    assert from_note["note-b"]["via"] == ["backlink:note_incoming"]
    from_other = {row["id"]: row for row in related_records(manifest, "note-b")}
    assert from_other["note-a"]["via"] == ["inverse:note_incoming"]
    assert from_other["concept-x"]["via"] == ["inverse:concept_to_notes"]
    from_concept = {row["id"]: row for row in related_records(manifest, "concept-x")}
    assert from_concept["note-a"]["via"] == ["backlink:concept_to_notes"]
    assert from_concept["note-b"]["via"] == ["backlink:concept_to_notes"]


def test_relations_walk_both_ways_with_alias_resolution():
    manifest = _manifest(
        [_record("concept-a", "concept"), _record("concept-b", "concept")],
        relations=[{"from": "concept-a", "to": "concept-b", "type": "builds-on"}],
        project_aliases={"alias-a": "concept-a"},
    )
    assert [row["id"] for row in related_records(manifest, "alias-a")] == ["concept-b"]
    assert related_records(manifest, "alias-a") == related_records(manifest, "concept-a")
    assert related_records(manifest, "concept-a")[0]["id"] == "concept-b"
    assert related_records(manifest, "concept-b")[0]["id"] == "concept-a"


def test_unknown_id_answers_empty():
    manifest = _manifest([_record("a")])
    assert related_records(manifest, "missing") == []
    assert related_records(manifest, "missing", _repo_with_feedback([])) == []


def test_stage_concept_edges_link_concept_and_unit_both_ways():
    """Stage tags answer both directions, reasoned by the stage (#97)."""
    manifest = _manifest(
        [_record("concept-x", "concept"), _record("unit-u", "unit")],
        module_concept_edges=[_stage_edge("concept-x", "unit-u", "stage-s")],
    )
    from_concept = {row["id"]: row
                    for row in related_records(manifest, "concept-x")}
    assert from_concept["unit-u"]["via"] == ["stage-concept:stage-s"]
    from_unit = {row["id"]: row
                 for row in related_records(manifest, "unit-u")}
    assert from_unit["concept-x"]["via"] == ["stage-concept:stage-s"]


def test_stage_concept_edges_ignore_knowledge_node_evidence():
    """Node links are not stage tags, so they earn no stage edge (#97)."""
    manifest = _manifest(
        [_record("concept-x", "concept"), _record("unit-u", "unit")],
        module_concept_edges=[
            _stage_edge("concept-x", "unit-u", "stage-s",
                        kind="knowledge-node")],
    )
    assert related_records(manifest, "concept-x") == []
    assert related_records(manifest, "unit-u") == []


def test_stage_concept_edges_leave_existing_rows_untouched():
    """New edges add rows; existing content, order and via hold (#97)."""
    records = [_record("concept-x", "concept"),
               _record("note-a", concepts=["concept-x"]),
               _record("unit-u", "unit")]
    backlinks = {"concept_to_notes": {"concept-x": ["note-a"]}}
    edges = [_stage_edge("concept-x", "unit-u", "stage-s")]
    before = related_records(
        _manifest(records, backlinks=backlinks), "concept-x")
    after = related_records(
        _manifest(records, backlinks=backlinks,
                  module_concept_edges=edges), "concept-x")
    kept = [row for row in after if row["id"] != "unit-u"]
    assert kept == before
    assert [row["id"] for row in after
            if row["id"] != "unit-u"] == [row["id"] for row in before]
    added = [row for row in after if row["id"] == "unit-u"][0]
    assert added["via"] == ["stage-concept:stage-s"]


def test_analysis_edges_are_labelled_distinctly_in_via():
    """A note analysing a source says `analyses`, not just the backlink (#81)."""
    analysis = _record("note-analysis", material_analysis={
        "resolution": "resolved", "source_id": "source-x"})
    citing = _record("note-citing", sources=["source-x"])
    manifest = _manifest(
        [analysis, citing, _record("source-x", "source")],
        backlinks={"source_to_notes": {
            "source-x": ["note-analysis", "note-citing"]}},
    )
    from_source = {row["id"]: row for row in related_records(manifest, "source-x")}
    assert from_source["note-analysis"]["via"] == ["analyses", "backlink:source_to_notes"]
    assert from_source["note-citing"]["via"] == ["backlink:source_to_notes"]
    from_note = {row["id"]: row for row in related_records(manifest, "note-analysis")}
    assert from_note["source-x"]["via"] == ["analyses", "inverse:source_to_notes"]


def test_unresolved_analysis_binds_no_label():
    """Only a resolved binding names a registered source, so only it labels."""
    for binding in ({"resolution": "unresolved"},
                    {"resolution": "resolved", "source_id": "source-other"},
                    None):
        note = _record("note-draft", material_analysis=binding)
        manifest = _manifest(
            [note, _record("source-x", "source")],
            backlinks={"source_to_notes": {"source-x": ["note-draft"]}},
        )
        [row] = related_records(manifest, "source-x")
        assert row["via"] == ["backlink:source_to_notes"]


def _plant_analysis_note(root, note_id, source_id):
    """A saved source analysis bound to one registered source, citing none."""
    body = "The density chapter explains probability mass over intervals.\n"
    meta = {"id": note_id, "type": "note", "role": "reference",
            "title": "Planted analysis", "created": "2026-09-21",
            "state": "rough", "authorship": "operator-drafted",
            "semantic_review": "unreviewed",
            "material_analysis": {
                "resolution": "resolved", "material": "demo/chapter.pdf",
                "source_id": source_id,
                "recorded_source_digest": "0" * 64,
                "live_source_digest": "0" * 64,
                "inspected_range": {"start": 1, "end": 3},
                "frozen_input_sha256": hashlib.sha256(body.encode()).hexdigest(),
                "frozen_input_bytes": len(body.encode()),
            }}
    path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    path.write_bytes(
        ("---\n" + yaml.safe_dump(meta, sort_keys=False).rstrip()
         + "\n---\n\n" + body).encode("utf-8"))
    return path


def test_cli_related_surfaces_saved_analyses_of_a_source(mini_repo):
    """Saved analyses are reachable from their source, labelled (#81)."""
    _plant_analysis_note(mini_repo, "note-planted", "source-demo-book")

    source_side = run_los(mini_repo, "related", "source-demo-book")
    assert source_side.returncode == 0, source_side.stderr
    from_source = {row["id"]: row for row in json.loads(source_side.stdout)["items"]}
    assert "note-planted" in from_source
    assert from_source["note-planted"]["via"] == ["analyses", "backlink:source_to_notes"]
    # Existing citation edges keep their reasons: no new token leaks onto them.
    assert from_source["note-demo"]["via"] == ["backlink:source_to_notes"]

    note_side = run_los(mini_repo, "related", "note-planted")
    assert note_side.returncode == 0, note_side.stderr
    from_note = {row["id"]: row for row in json.loads(note_side.stdout)["items"]}
    assert "source-demo-book" in from_note
    assert from_note["source-demo-book"]["via"] == ["analyses", "inverse:source_to_notes"]

    # The edge is a backlink only: the note's `sources` stay empty (#81.3).
    inspected = run_los(mini_repo, "inspect", "note-planted")
    assert inspected.returncode == 0, inspected.stderr
    assert json.loads(inspected.stdout)["sources"] == []


def test_cli_related_pages_with_snapshot_and_validates_window(mini_repo):
    first = run_los(mini_repo, "related", "note-demo", "--limit", "2")
    assert first.returncode == 0, first.stderr
    page1 = json.loads(first.stdout)
    assert page1["total"] == 3
    assert page1["offset"] == 0
    assert page1["next_offset"] == 2
    assert len(page1["items"]) == 2

    second = run_los(
        mini_repo, "related", "note-demo",
        "--limit", "2", "--offset", str(page1["next_offset"]),
        "--expected-snapshot", page1["snapshot_id"],
    )
    assert second.returncode == 0, second.stderr
    page2 = json.loads(second.stdout)
    assert page2["offset"] == 2
    assert page2["next_offset"] is None
    assert len(page2["items"]) == 1

    # Full unpaged items match the concatenated pages in order.
    full = json.loads(run_los(mini_repo, "related", "note-demo").stdout)
    assert page1["items"] + page2["items"] == full["items"]

    # Continuation without --expected-snapshot and out-of-range limits refuse (exit 2).
    missing_snap = run_los(mini_repo, "related", "note-demo", "--offset", "2")
    assert missing_snap.returncode == 2
    assert "expected-snapshot" in missing_snap.stderr

    bad_limit = run_los(mini_repo, "related", "note-demo", "--limit", "51")
    assert bad_limit.returncode == 2

    # Stale snapshot refuses with exit 3.
    stale = run_los(
        mini_repo, "related", "note-demo",
        "--offset", "2", "--expected-snapshot", "sha256:" + "0" * 64,
    )
    assert stale.returncode == 3


def test_retention_candidates_compare_bridge_evidence_and_sparse_empty(
    mini_repo,
):
    import json as _json

    from learning_os.derive.retention import retention_candidates
    from learning_os.store.loader import load_repo

    # Sparse corpus: note-demo is a bridge through the existing graph, and an
    # unknown/empty topic returns an honest empty result.
    sparse = retention_candidates(load_repo(mini_repo), "concept-variance")
    assert sparse["compare"] == [] and sparse["evidence"] == []
    assert [row["id"] for row in sparse["bridge"]] == ["note-demo"]
    empty = retention_candidates(load_repo(mini_repo), "concept-missing")
    assert empty["compare"] == [] and empty["bridge"] == [] and empty["evidence"] == []
    assert empty["empty_reason"] == "no comparable artifact found in searched scope"

    # A note on the queried topic is a compare candidate with actual content.
    compare = retention_candidates(load_repo(mini_repo), "concept-expected-value")
    ids = [row["id"] for row in compare["compare"]]
    assert "note-demo" in ids
    row = next(r for r in compare["compare"] if r["id"] == "note-demo")
    assert row["excerpt"] == "Body prose."
    assert "same topic: Expected value" in row["reason"]

    # Bridge via an existing graph neighbour and evidence via shared material pages.
    import hashlib

    import yaml

    root = mini_repo
    digest = "1" * 64

    def plant(note_id: str, title: str, concept: str, body: str, binding: dict | None = None):
        meta = {
            "id": note_id, "type": "note", "role": "synthesis", "title": title,
            "created": "2026-12-24", "state": "rough",
            "authorship": "operator-drafted", "semantic_review": "unreviewed",
            "concepts": [concept],
        }
        if binding is not None:
            meta["material_analysis"] = {
                "resolution": "resolved", "material": "source-demo-book/book.pdf",
                "source_id": "source-demo-book",
                "recorded_source_digest": digest,
                "inspected_range": {"start": binding["start"], "end": binding["end"]},
                "frozen_input_sha256": hashlib.sha256(body.encode()).hexdigest(),
                "frozen_input_bytes": len(body.encode()),
            }
        path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
        path.write_text(
            "---\n" + yaml.safe_dump(meta, sort_keys=False) + "---\n\n" + body,
            encoding="utf-8",
        )

    plant("note-material-a", "Material A", "concept-expected-value",
          "lorem ipsum alpha uniqueword", {"start": 1, "end": 2})
    plant("note-material-b", "Material B", "concept-variance",
          "quux zeta entirely different prose", {"start": 2, "end": 3})
    plant("note-bridge", "Neighbour note", "concept-variance",
          "neighbour only body words", None)
    result = retention_candidates(load_repo(mini_repo), "concept-expected-value")
    assert [r["id"] for r in result["compare"]][:2]
    assert any(r["id"] == "note-bridge" for r in result["bridge"]) or \
        any(r["id"] == "note-material-b" for r in result["evidence"])
    assert len(result["compare"]) <= 2
    assert len(result["bridge"]) <= 2
    assert len(result["evidence"]) <= 1
    assert all(row["excerpt"] for lane in ("compare", "bridge", "evidence")
               for row in result[lane])
    # related CLI exposes the same retention candidates for a topic.
    cli = run_los(mini_repo, "related", "concept-expected-value")
    assert cli.returncode == 0, cli.stderr
    payload = _json.loads(cli.stdout)
    assert "retention" in payload
    assert isinstance(payload["retention"]["compare"], list)


def test_the_closest_passage_is_found_and_shown_with_its_heading(mini_repo):
    """A comparison shows the part that fits, not the first lines of a long note."""
    from learning_os.derive.retention import closest_passages, comparable_notes
    from learning_os.store.loader import load_repo

    filler = "Plain words about nothing in particular fill this part of the note. " * 40
    body = (
        "# Long note\n\n## Opening\n\n" + filler
        + "\n\n## Lottery tickets\n\n"
        + "A lottery ticket pays seldom, so its long-run average payoff stays below its price. " * 4
        + "\n\n## Sources\n\nlottery ticket lottery ticket lottery ticket\n"
    )
    (mini_repo / "knowledge/notes/mathematics/note-long.md").write_text(
        "---\nid: note-long\ntype: note\nrole: synthesis\ntitle: Long note\n"
        "created: '2026-12-24'\nstate: rough\nauthorship: operator-drafted\n"
        "semantic_review: unreviewed\nconcepts: [concept-variance]\n---\n\n" + body,
        encoding="utf-8",
    )
    notes = comparable_notes(load_repo(mini_repo))
    text = "Why does a lottery ticket have an average payoff below its price?"
    first = closest_passages(notes, text)[0]
    assert (first["id"], first["section"]) == ("note-long", "Long note > Lottery tickets")
    assert first["text"].startswith("A lottery ticket pays seldom") and len(first["text"]) <= 600
    assert closest_passages(notes, "zebra quokka narwhal") == []


def test_incremental_passages_and_note_projection_match_clean_rebuild(mini_repo, monkeypatch):
    from learning_os.derive.projection.projection.records_knowledge import project_notes
    from learning_os.derive.retention import PassageIndex, closest_passages, comparable_notes
    from learning_os.domain.snapshot import Note
    from learning_os.store.loader import load_repo

    repo = load_repo(mini_repo)
    note = Note("note-parity", mini_repo / "knowledge/notes/parity.md", {"title": "Chain rule"},
                "# Local argument\n\nNeeds differentiability, not continuity.\n\n" + "gradient " * 60
                + "\n## Details\n\nThe gradient has two contributions. " + "second argument " * 22)
    repo.notes[note.id] = note
    for word in ("gradient", "variance"):
        note.body = note.body.replace("gradient", word)
        notes = comparable_notes(repo)
        index = PassageIndex(notes, repo.root)
        results = closest_passages(index, word)
        assert [p["id"] for p in results].count(note.id) >= 2
        projection = project_notes(repo)
        with monkeypatch.context() as fresh:
            fresh.setenv("LOS_NO_CACHE", "1")
            assert results == closest_passages(notes, word)
            assert projection == project_notes(repo)
