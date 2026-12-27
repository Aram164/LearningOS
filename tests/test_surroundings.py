"""Tests for Package 1.2: topic/lecture name resolution and readable inspect replies."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from unittest.mock import patch

import pytest
import yaml
from conftest import REPO_ROOT
from repo_builders import LOS, add_curriculum, material_fixture, rich_fixture, run_los, write_yaml

from learning_os.app.study_replies import render_topic
from learning_os.derive.surroundings import (
    ask_inspect_view,
    build_surroundings,
    topic_view,
)
from learning_os.domain.relations import stands_on
from learning_os.domain.topic_names import (
    build_topic_index,
    find,
    language,
    named_lecture,
    nearest,
    recognise,
)
from learning_os.store.loader import load_repo


def _run_env(repo, *argv: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-B", str(LOS), "--root", str(repo), *argv],
        capture_output=True,
        text=True,
        cwd=repo,
        env=env,
    )


def _seed_extended_curriculum(mini_repo) -> None:
    concepts_path = mini_repo / "knowledge/concepts.yaml"
    data = yaml.safe_load(concepts_path.read_text(encoding="utf-8"))
    data["concepts"].extend(
        [
            {
                "id": "concept-chain-rule",
                "label": "Chain rule",
                "aliases": ["Kettenregel", "differentiation of compositions"],
            },
            {
                "id": "concept-maximum-likelihood",
                "label": "Maximum likelihood estimation",
                "aliases": ["MLE"],
            },
            {
                "id": "concept-withdrawn",
                "label": "Withdrawn idea",
                "aliases": ["Obsolete phrase"],
                "deprecated": True,
            },
        ]
    )
    write_yaml(concepts_path, data)


def test_topic_names_everyday_words_and_languages():
    concepts = {
        "concept-mle": {
            "label": "Maximum likelihood estimation",
            "aliases": ["MLE"],
        },
        "concept-chain-rule": {
            "label": "Chain rule",
            "aliases": ["Kettenregel", "composition rule"],
        },
        "concept-withdrawn": {
            "label": "Withdrawn",
            "aliases": ["DeprecatedAlias"],
            "deprecated": True,
        },
    }
    index = build_topic_index(concepts)
    # Explicit ask always finds MLE even when no lecture is open.
    assert find("MLE", concepts, index=index) == "concept-mle"
    assert find("DeprecatedAlias", concepts, index=index) is None
    assert find("concept-withdrawn", concepts, index=index) is None

    # Words that only stand inside a longer name are never that topic, but it is shown as near.
    assert find("likelihood", concepts, index=index) is None
    assert nearest(["likelihood"], index) == ["concept-mle"]
    # The same pages count too, and a name that is like nothing has no neighbour.
    assert nearest(["composition"], index, {"concept-mle": 0.3})[0] == "concept-mle"
    assert nearest(["Zufallswald"], index) == []

    # Unasked in message: MLE only matches while open lecture teaches it.
    assert recognise("MLE helps estimate parameters", concepts, index=index) == []
    assert recognise(
        "MLE helps estimate parameters",
        concepts,
        taught={"concept-mle"},
        index=index,
    ) == [("concept-mle", "MLE")]

    # Lecture name matching excludes Session blocks.
    units = {
        "unit-aml-l09": {"title": "AML Lecture 09 — Backpropagation"},
        "unit-session-03": {"title": "Session 3 — Work"},
        "unit-an-ch04": {"title": "Analysis Kapitel 4 — Stetigkeit"},
    }
    assert named_lecture("See AML 9", units) == "unit-aml-l09"
    assert named_lecture("Vorlesung 9", units, open_unit="unit-aml-l09") == "unit-aml-l09"
    assert named_lecture("Kapitel 4", units, open_unit="unit-an-ch04") == "unit-an-ch04"
    assert named_lecture("Session 3", units) is None

    assert language("Warum ist das so?") == "de"
    assert language("Why does this hold?") == "en"
    assert language("Backprop MLE", last="de") == "de"
    assert language("Backprop MLE", last="en") == "en"
    # Common German study commands without umlauts stay German; English equivalents stay English.
    assert language("Merk dir diese fremde Aufgabe") == "de"
    assert language("Merk dir diese Aufgabe") == "de"
    assert language("Merk dir diese falsche Verbindung") == "de"
    assert language("Wirf das weg") == "de"
    assert language("Lass mich probieren") == "de"
    assert language("Gib mir einen Tipp") == "de"
    assert language("Where was I?") == "en"
    assert language("Throw that out for good") == "en"
    assert language("Save this exercise") == "en"


def test_stable_stage_node_keeps_projection_materials_and_surroundings_consistent(mini_repo):
    from learning_os.derive.projection.projection.stages import project_stages
    from learning_os.derive.surroundings import lecture_view, linked_points
    from learning_os.domain.curriculum.stages import stage_concepts

    _repo, _route_id, _smid = material_fixture(mini_repo)
    unit_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    unit = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    unit["knowledge_map"]["nodes"][1].update(
        title="Renamed point after review", concept_ids=["concept-expected-value"])
    write_yaml(unit_path, unit)
    map_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    study_map = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    stage = study_map["stages"][0]
    stage.update(knowledge_node_id="knowledge-demo-expectation",
                 title="Renamed study step independently",
                 concepts=["concept-variance"])
    write_yaml(map_path, study_map)

    from learning_os.domain.material_refs import unit_routes

    repo = load_repo(mini_repo)
    route_id = str(unit_routes(
        repo.module_source_maps["module-demo"], "module-demo", "unit-demo-l01"
    )[0]["id"])
    source_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    source_map["sources"][0]["unit_routes"][0]["id"] = route_id
    write_yaml(source_path, source_map)
    for resource in stage.get("resources", []):
        resource["route_id"] = route_id
    write_yaml(map_path, study_map)
    repo = load_repo(mini_repo)
    unit_data = repo.units["unit-demo-l01"].data
    assert stage_concepts(stage, unit_data) == ["concept-expected-value"]
    projected = project_stages(repo, study_map, resource_routes=[])
    assert projected[0]["concepts"] == ["concept-expected-value"]

    surroundings = build_surroundings(repo)
    linked = linked_points(surroundings, "concept-expected-value")
    assert any(
        uid == "unit-demo-l01" and certain and point_id == "knowledge-demo-expectation"
        for uid, _title, certain, point_id in linked
    )
    assert not any(title == "Renamed study step independently" for _uid, title, _c, _p in linked)
    view = lecture_view(surroundings, "unit-demo-l01")
    point = next(row for row in view["points"] if row["title"] == "Renamed point after review")
    assert point["topics"] == ["Expected value"]


def test_surroundings_rules_step_markers_prepare_deprecated_and_unassessed(mini_repo):
    rich_fixture(mini_repo)
    _seed_extended_curriculum(mini_repo)

    # Study map step marks concept-chain-rule while node has concept_ids=None -> '?'.
    unit_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    unit = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    unit["knowledge_map"]["nodes"].append(
        {"id": "knowledge-demo-chain", "title": "Derive expected value"}
    )
    write_yaml(unit_path, unit)

    sm_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    sm = yaml.safe_load(sm_path.read_text(encoding="utf-8"))
    sm["stages"][0]["concepts"] = ["concept-chain-rule"]
    write_yaml(sm_path, sm)

    # Exam-block unit in a teaching module must not appear under Taught in:.
    write_yaml(
        mini_repo / "curriculum/modules/module-demo/units/unit-demo-exam-prep/unit.yaml",
        {
            "id": "unit-demo-exam-prep",
            "type": "unit",
            "module_id": "module-demo",
            "kind": "exam-block",
            "title": "Demo Exam Prep",
            "order": 99,
            "scope": "Prep",
            "status": "active",
            "knowledge_map": {
                "nodes": [
                    {
                        "id": "knowledge-demo-prep-1",
                        "title": "Prep chain rule",
                        "concept_ids": ["concept-chain-rule"],
                    }
                ]
            },
        },
    )

    # Unassessed place + retracted relation + deprecated note.
    smap_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    smap = yaml.safe_load(smap_path.read_text(encoding="utf-8"))
    smap["sources"][0]["unit_routes"].append(
        {
            "unit_id": "unit-demo-l01",
            "title": "Chain rule unsorted note",
            "format": "book",
            "angle": "Unsorted chain rule derivation.",
            "covers": ["knowledge-demo-chain"],
            "depth": "unassessed",
            "scope": "current",
            "locator": "notes.pdf p. 12",
        }
    )
    write_yaml(smap_path, smap)

    write_yaml(
        mini_repo / "knowledge/concept-relations.yaml",
        {
            "relations": [
                {
                    "id": "rel-1",
                    "from": "concept-chain-rule",
                    "to": "concept-expected-value",
                    "type": "requires",
                    "context": "active link",
                },
                {
                    "id": "rel-2",
                    "from": "concept-chain-rule",
                    "to": "concept-maximum-likelihood",
                    "type": "applies-in",
                    "status": "retracted",
                    "context": "must not show",
                },
            ]
        },
    )
    (mini_repo / "knowledge/notes/mathematics/note-deprecated.md").write_text(
        "---\nid: note-deprecated\ntype: note\ntitle: Deprecated Note\n"
        "created: 2026-07-16\nrole: synthesis\n"
        "state: deprecated\nconcepts: [concept-chain-rule]\nsources: [source-demo-book]\n---\n\nOld text\n",
        encoding="utf-8",
    )

    s = build_surroundings(load_repo(mini_repo))
    tv, err = ask_inspect_view(s, "differentiation of compositions")
    assert err is None and tv is not None
    rendered = render_topic(tv)
    assert 'Found through the word "differentiation of compositions".' in rendered
    assert "Derive expected value?" in rendered
    assert "Demo Exam Prep" not in rendered
    assert "must not show" not in rendered
    assert "note-deprecated" not in rendered
    assert "cannot say, 1 places are not sorted by angle yet." in rendered


def test_a_connection_names_its_page_or_counts_pages_and_books(mini_repo):
    """One page is named so that it can be opened; several are counted, books by their source."""
    page = {"file_sha256": "ab" * 32, "page": 7, "source_id": "source-one"}
    assert stands_on({"context": "no page"}) == ""
    assert stands_on({"evidence": [page, page]}) == "abababababab:7"
    more = [page, {**page, "page": 9}, {**page, "file_sha256": "cd" * 32, "source_id": "source-two"}]
    assert stands_on({"evidence": more}) == "3 pages, 2 books, first abababababab:7"

    rich_fixture(mini_repo)
    _seed_extended_curriculum(mini_repo)
    write_yaml(mini_repo / "knowledge/concept-relations.yaml", {"relations": [{
        "from": "concept-chain-rule", "to": "concept-expected-value", "type": "requires",
        "context": "stands on a page", "evidence": [page],
    }]})
    view, _ = ask_inspect_view(build_surroundings(load_repo(mini_repo)), "Kettenregel")
    assert view is not None and "stands on a page [abababababab:7]" in render_topic(view)


def test_inspect_cli_text_mode_non_topic_fallback_and_refusals(mini_repo):
    rich_fixture(mini_repo)
    _seed_extended_curriculum(mini_repo)

    # 1. Alias resolution adds Found through only for non-first aliases; Kettenregel == ID.
    by_id = run_los(mini_repo, "inspect", "concept-chain-rule", "--text")
    by_first = run_los(mini_repo, "inspect", "Kettenregel", "--text")
    by_alias = run_los(mini_repo, "inspect", "differentiation of compositions", "--text")
    assert by_id.returncode == 0, by_id.stderr
    assert by_first.returncode == 0, by_first.stderr
    assert by_alias.returncode == 0, by_alias.stderr
    assert by_first.stdout == by_id.stdout
    assert 'Found through the word "differentiation of compositions".' in by_alias.stdout
    assert "--text" in by_id.stdout.splitlines()[-1]

    # 2. Without text mode, name fails with exit 2 and standard message.
    plain = run_los(mini_repo, "inspect", "Kettenregel")
    assert plain.returncode == 2
    assert plain.stderr.startswith("los: INVALID_REQUEST: record not found: Kettenregel")

    # 3. Refusal with --text vs LOS_REPLY=text.
    ref_flag = run_los(mini_repo, "inspect", "Zufallswald", "--text")
    assert ref_flag.returncode == 2
    assert ref_flag.stderr.strip() == (
        'No topic or lecture is called "Zufallswald". For words on a page: '
        '`material-search "Zufallswald" --also "the same in the other language" --text`'
    )
    ref_chat = _run_env(mini_repo, "inspect", "Zufallswald", env_extra={"LOS_REPLY": "text"})
    assert ref_chat.returncode == 2
    assert ref_chat.stderr.strip() == (
        'No topic or lecture is called "Zufallswald". For words on a page: '
        '`material-search "Zufallswald" --also "the same in the other language"`'
    )

    # 4. Non-topic/non-unit record (note) still prints today's JSON under --text.
    note_proc = run_los(mini_repo, "inspect", "note-demo", "--text")
    note_json = run_los(mini_repo, "inspect", "note-demo", "--json")
    assert note_proc.returncode == 0, note_proc.stderr
    assert note_proc.stdout == note_json.stdout
    assert json.loads(note_proc.stdout)["id"] == "note-demo"

    # 5. Multiple queries in one call return concatenated replies under one snapshot.
    multi = run_los(mini_repo, "inspect", "Chain rule", "unit-demo-l01", "--text")
    assert multi.returncode == 0, multi.stderr
    assert "Chain rule (Kettenregel) · concept-chain-rule" in multi.stdout
    assert "Expected value · unit-demo-l01" in multi.stdout

    # 6. Purity guard verifies inspect --text never mutates text_view.
    env_purity = {**os.environ, "LOS_ARCH_RENDER_CHECK": "1"}
    pure = subprocess.run(
        [
            sys.executable,
            "-B",
            str(LOS),
            "--root",
            str(mini_repo),
            "inspect",
            "Kettenregel",
            "--text",
        ],
        capture_output=True,
        text=True,
        env=env_purity,
    )
    assert pure.returncode == 0, pure.stderr


def test_inspect_readable_stale_snapshot_exits_3(mini_repo):
    add_curriculum(mini_repo)
    _seed_extended_curriculum(mini_repo)
    from learning_os.app.context import OpContext
    from learning_os.app.handlers import platform as platform_mod
    from learning_os.domain.failures import StaleSnapshot

    calls = 0

    def moving_snapshot(root, expected=None):
        nonlocal calls
        calls += 1
        if expected is not None:
            raise StaleSnapshot("canonical state changed")
        return "sha256:" + "0" * 64

    ctx = OpContext(
        root=mini_repo,
        operation="inspect",
        channel="cli",
        invocation="query",
        gateway=None,
    )
    with patch.object(platform_mod, "_snapshot", side_effect=moving_snapshot):
        with pytest.raises(StaleSnapshot):
            platform_mod.inspect(ctx, {"id": "Chain rule", "reply": "text", "json": False})


@pytest.mark.full_repo
def test_real_repo_topics_under_4000_git_and_refusal_parity(real_repo):
    s = build_surroundings(real_repo)
    for cid in s.concepts:
        rendered = render_topic(topic_view(s, cid))
        assert len(rendered.encode("utf-8")) <= 4000, cid

    # Git topic reports no angle as missing when places are unassessed.
    git_cids = [cid for cid in s.concepts if "git" in cid]
    assert git_cids
    for gcid in git_cids:
        rendered = render_topic(topic_view(s, gcid))
        assert "Missing angles: cannot say," in rendered or "Missing angles: none." in rendered, (
            gcid,
            rendered,
        )

    # CLI checks against checked-in repo: Kettenregel == concept-chain-rule, Max Flow has alias line,
    # Zufallswald exits 2 with REPLIES 8 sentence, non-text Kettenregel exits 2 with legacy error.
    by_id = run_los(REPO_ROOT, "inspect", "concept-chain-rule", "--text")
    by_first = run_los(REPO_ROOT, "inspect", "Kettenregel", "--text")
    by_max_flow = run_los(REPO_ROOT, "inspect", "Max Flow", "--text")
    assert by_id.returncode == 0, by_id.stderr
    assert by_first.stdout == by_id.stdout
    assert 'Found through the word "Max Flow".' in by_max_flow.stdout

    zufall = run_los(REPO_ROOT, "inspect", "Zufallswald", "--text")
    assert zufall.returncode == 2
    assert zufall.stderr.strip() == (
        'No topic or lecture is called "Zufallswald". Nearest: "Random variable". For words on a page: '
        '`material-search "Zufallswald" --also "the same in the other language" --text`'
    )
    plain = run_los(REPO_ROOT, "inspect", "Kettenregel")
    assert plain.returncode == 2
    assert plain.stderr.startswith("los: INVALID_REQUEST: record not found: Kettenregel")


def test_advisory_witnesses_are_finite_and_never_award_truth():
    from learning_os.derive.witnesses import witness

    for topic in ("jensen", "quantifiers", "pooling", "transpose", "covariance"):
        assert "Counterexample" in witness("witness-" + topic)
    for topic in ("convex", "converse"):
        assert "not a proof" in witness("witness-" + topic)
    assert witness("witness-arbitrary") is None
