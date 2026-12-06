"""P2 board templates: deterministic, scoped, active-only (synthetic repo)."""
import hashlib
import json

from learning_os.derive.projection.atlas_boards import build_atlas_boards
from learning_os.store.loader import load_repo


def _boards(mini_repo):
    repo = load_repo(mini_repo)
    indexes = {
        "module_to_concepts": {"module-demo": ["concept-expected-value", "concept-variance"]},
        "unit_to_concepts": {},
    }
    return build_atlas_boards(repo, indexes)


def test_board_catalog_and_template_are_deterministic(mini_repo):
    catalog, files = _boards(mini_repo)
    catalog2, files2 = _boards(mini_repo)
    assert catalog == catalog2
    assert files == files2
    module = [c for c in catalog if c["kind"] == "module"]
    assert len(module) == 1
    entry = module[0]
    assert entry["working_path"] == "boards/atlas/module/module-demo.canvas"
    assert entry["concept_count"] == 2
    assert entry["relation_count"] == 1
    template = files[entry["template_path"]]
    assert hashlib.sha256(template.encode()).hexdigest() == entry["sha256"]
    canvas = json.loads(template)
    ids = [n["id"] for n in canvas["nodes"]]
    assert ids == sorted(ids)
    assert "los-concept-concept-variance" in ids
    assert canvas["edges"][0]["id"] == (
        "los-rel-concept-variance--builds-on--concept-expected-value")


def test_concept_cards_carry_no_answer_text(mini_repo):
    _catalog, files = _boards(mini_repo)
    card = files["generated/atlas/cards/concept-variance.md"]
    assert "GENERATED file" in card
    assert "Evidence: missing" in card


def test_retracted_relation_leaves_the_template(mini_repo):
    path = mini_repo / "knowledge/concept-relations.yaml"
    path.write_text(
        "relations:\n"
        "- from: concept-variance\n  type: builds-on\n  to: concept-expected-value\n"
        "  status: retracted\n  status_reason: superseded\n")
    catalog, files = _boards(mini_repo)
    entry = [c for c in catalog if c["kind"] == "module"][0]
    assert entry["relation_count"] == 0
    assert json.loads(files[entry["template_path"]])["edges"] == []


def test_semester_and_exam_use_declared_membership_and_checked_items(mini_repo):
    from test_practice_verification import BANK_SOLUTION, _base_record, _binding, _note, _record

    from learning_os.domain.snapshot import Note, Program, Unit

    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    assert _record(mini_repo, _base_record(_binding(mini_repo)), "board-proof").returncode == 0
    repo = load_repo(mini_repo)
    repo.programs["program-a"] = Program("program-a", mini_repo, {"semesters": [
        {"id": "semester-sose-2026"}, {"id": "semester-wise-2026"},
    ]})
    repo.modules["module-demo"] = {"area_id": "program-a", "semester": "sose-2026"}
    repo.modules["module-other"] = {"area_id": "program-a", "semester": "wise-2026"}
    exam_id = "note-synthetic-mock"
    repo.notes[exam_id] = Note(exam_id, mini_repo, {
        "role": "mock-exam", "concepts": ["concept-variance"],
    }, "")
    repo.units["unit-demo"] = Unit("unit-demo", mini_repo, {
        "artifacts": {"mock_exam": exam_id},
    }, "module-demo")
    catalog, cards = build_atlas_boards(repo, {"module_to_concepts": {
        "module-demo": ["concept-expected-value"], "module-other": ["concept-variance"],
    }})
    entries = {entry["id"]: entry for entry in catalog}
    assert entries["module-demo"]["parent_id"] == "program-a--semester-sose-2026"
    assert entries["module-other"]["parent_id"] == "program-a--semester-wise-2026"
    for semester in ("sose", "wise"):
        assert entries[f"program-a--semester-{semester}-2026"]["concept_count"] == 1
    assert entries[exam_id]["parent_id"] == "module-demo"
    expected = cards["generated/atlas/cards/concept-expected-value.md"]
    assert "Verified practice: 1" in expected
    assert "What is 2+2" not in expected


# Mirror of RESERVED_PREFIXES in the sibling UI's
# src/features/atlas/board-merge.ts: a refreshed working board keeps only ids
# with these prefixes as managed, so every template id must carry one.
UI_RESERVED_PREFIXES = ("los-concept-", "los-rel-", "los-evidence-", "los-scope-", "los-group-")


def _knowledge_repo(mini_repo):
    from learning_os.domain.snapshot import Program, Unit

    repo = load_repo(mini_repo)
    repo.programs["program-a"] = Program("program-a", mini_repo, {"semesters": [
        {"id": "semester-wise-2026"},
    ]})
    repo.modules["module-demo"] = {"area_id": "program-a", "semester": "wise-2026"}
    repo.units["unit-k2"] = Unit("unit-k2", mini_repo, {"title": "Lecture two", "order": 2,
        "knowledge_map": {"summary": "s", "nodes": [
            {"id": "knowledge-k-later", "title": "Later", "summary": "Second lecture."},
        ]}}, "module-demo")
    repo.units["unit-k1"] = Unit("unit-k1", mini_repo, {"title": "Lecture one", "order": 1,
        "knowledge_map": {"summary": "s", "nodes": [
            {"id": "knowledge-k-base", "title": "Base", "summary": "Base idea."},
            {"id": "knowledge-k-next", "title": "Next", "summary": "Builds on base.",
             "builds_on": ["knowledge-k-base"],
             "concept_ids": ["concept-variance", "concept-not-on-board"]},
        ]}}, "module-demo")
    return build_atlas_boards(repo, {
        "module_to_concepts": {"module-demo": ["concept-expected-value", "concept-variance"]},
        "unit_to_concepts": {},
    })


def test_lecture_knowledge_maps_join_their_boards(mini_repo):
    catalog, files = _knowledge_repo(mini_repo)
    entries = {(e["kind"], e["id"]): e for e in catalog}
    module = json.loads(files[entries[("module", "module-demo")]["template_path"]])
    nodes = {n["id"]: n for n in module["nodes"]}
    edges = {e["id"]: e for e in module["edges"]}

    group = nodes["los-group-unit-k1"]
    assert (group["type"], group["label"]) == ("group", "Lecture one")
    base, nxt = nodes["los-concept-knowledge-k-base"], nodes["los-concept-knowledge-k-next"]
    assert base["text"].startswith("**Base**") and nxt["x"] > base["x"]
    for card in (base, nxt):
        assert group["x"] < card["x"] and card["x"] + card["width"] < group["x"] + group["width"]
        assert group["y"] < card["y"] and card["y"] + card["height"] < group["y"] + group["height"]
    # Study order stacks the groups, whatever order the units load in.
    assert nodes["los-group-unit-k1"]["y"] < nodes["los-group-unit-k2"]["y"]
    # The band starts right of every concept, evidence and child-board node.
    band = [n for n in module["nodes"] if n["id"].startswith(("los-group-unit-", "los-concept-knowledge-"))]
    rest = [n for n in module["nodes"] if n not in band]
    assert min(n["x"] for n in band) > max(n["x"] + n["width"] for n in rest)

    builds = edges["los-rel-knowledge-k-next--builds-on--knowledge-k-base"]
    assert (builds["fromNode"], builds["toNode"]) == (
        "los-concept-knowledge-k-base", "los-concept-knowledge-k-next")
    assert edges["los-rel-knowledge-k-next--maps-to--concept-variance"]["toNode"] == (
        "los-concept-concept-variance")
    assert not any("concept-not-on-board" in e for e in edges)
    # Groups lead the array so JSON Canvas draws them under their cards.
    kinds = [n["type"] == "group" for n in module["nodes"]]
    assert kinds == sorted(kinds, reverse=True)
    # The catalog still counts Atlas concepts and relations only.
    assert (entries[("module", "module-demo")]["concept_count"],
            entries[("module", "module-demo")]["relation_count"]) == (2, 1)

    lecture = json.loads(files[entries[("lecture", "unit-k1")]["template_path"]])
    lecture_ids = {n["id"] for n in lecture["nodes"]}
    assert {"los-group-unit-k1", "los-concept-knowledge-k-next"} <= lecture_ids
    assert "los-group-unit-k2" not in lecture_ids
    assert not any("maps-to" in e["id"] for e in lecture["edges"])

    semester = json.loads(files[entries[("semester", "program-a--semester-wise-2026")]["template_path"]])
    assert {"los-group-unit-k1", "los-group-unit-k2"} <= {n["id"] for n in semester["nodes"]}


def test_every_template_id_is_one_the_ui_merge_reserves(mini_repo):
    _catalog, files = _knowledge_repo(mini_repo)
    for path, text in files.items():
        if not path.endswith(".canvas"):
            continue
        canvas = json.loads(text)
        ids = [o["id"] for o in canvas["nodes"] + canvas["edges"]]
        assert len(ids) == len(set(ids)), path
        assert all(i.startswith(UI_RESERVED_PREFIXES) for i in ids), path
        node_ids = {n["id"] for n in canvas["nodes"]}
        assert all({e["fromNode"], e["toNode"]} <= node_ids for e in canvas["edges"]), path
