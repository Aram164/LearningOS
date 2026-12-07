"""P2 board templates: deterministic, scoped, active-only (synthetic repo)."""
import hashlib
import json
import math
import os
import random
import subprocess
import sys

import pytest
import yaml
from repo_builders import add_curriculum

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
UI_RESERVED_PREFIXES = (
    "los-concept-", "los-rel-", "los-evidence-",
    "los-scope-", "los-group-", "los-external-",
)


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


def test_global_completeness_deprecated_exclusion_and_overlapping_domains(mini_repo):
    from learning_os.domain.snapshot import Note

    (mini_repo / "knowledge/notes/mathematics").mkdir(parents=True, exist_ok=True)
    (mini_repo / "knowledge/notes/machine-learning").mkdir(parents=True, exist_ok=True)
    math_note = mini_repo / "knowledge/notes/mathematics/note-m.md"
    ml_note = mini_repo / "knowledge/notes/machine-learning/note-ml.md"
    math_note.write_text("# m\n", encoding="utf-8")
    ml_note.write_text("# ml\n", encoding="utf-8")

    repo = load_repo(mini_repo)
    repo.concepts["concept-isolated"] = {
        "id": "concept-isolated",
        "label": "Isolated Idea",
        "domain_hints": ["algorithms"],
    }
    repo.concepts["concept-old"] = {
        "id": "concept-old",
        "label": "Deprecated Idea",
        "deprecated": True,
        "replaced_by": "concept-expected-value",
    }
    repo.concepts["concept-expected-value"]["domain_hints"] = ["mathematics"]
    repo.concepts["concept-variance"]["domain_hints"] = []
    repo.notes["note-m"] = Note("note-m", math_note, {
        "title": "M", "concepts": ["concept-expected-value", "concept-variance"],
    }, "")
    repo.notes["note-ml"] = Note("note-ml", ml_note, {
        "title": "ML", "concepts": ["concept-expected-value", "concept-variance"],
    }, "")
    repo.notes["note-dep"] = Note("note-dep", math_note, {
        "title": "Dep", "concepts": ["concept-old"],
    }, "")
    repo.relations.append({
        "from": "concept-old", "type": "builds-on", "to": "concept-expected-value",
    })

    catalog, files = build_atlas_boards(repo, {})
    entries = {(e["kind"], e["id"]): e for e in catalog}

    global_entry = entries[("global", "atlas")]
    assert global_entry["concept_count"] == 3  # isolated + expected-value + variance; deprecated excluded
    assert global_entry["relation_count"] == 1
    global_canvas = json.loads(files[global_entry["template_path"]])
    g_nodes = {n["id"]: n for n in global_canvas["nodes"]}
    assert {
        "los-concept-concept-expected-value",
        "los-concept-concept-variance",
        "los-concept-concept-isolated",
    } <= set(g_nodes)
    assert "los-concept-concept-old" not in g_nodes
    assert "los-external-concept-old" not in g_nodes
    assert g_nodes["los-group-domain-mathematics"]["type"] == "group"
    assert g_nodes["los-group-domain-cross-domain"]["type"] == "group"
    assert g_nodes["los-group-domain-algorithms"]["type"] == "group"
    # Single card per concept on global, positioned inside its resolved domain group.
    ev = g_nodes["los-concept-concept-expected-value"]
    mg = g_nodes["los-group-domain-mathematics"]
    assert mg["x"] < ev["x"] < mg["x"] + mg["width"]
    assert mg["y"] < ev["y"] < mg["y"] + mg["height"]
    var = g_nodes["los-concept-concept-variance"]
    cg = g_nodes["los-group-domain-cross-domain"]
    assert cg["x"] < var["x"] < cg["x"] + cg["width"]
    # Deprecated active relation is omitted on global.
    assert [e["id"] for e in global_canvas["edges"]] == [
        "los-rel-concept-variance--builds-on--concept-expected-value",
    ]

    # Overlapping domain lenses: concept-expected-value appears on BOTH math and ML domain boards.
    assert entries[("domain", "mathematics")]["concept_count"] == 2
    assert entries[("domain", "machine-learning")]["concept_count"] == 2
    assert entries[("domain", "algorithms")]["concept_count"] == 1
    ml_canvas = json.loads(files[entries[("domain", "machine-learning")]["template_path"]])
    assert "los-concept-concept-expected-value" in {n["id"] for n in ml_canvas["nodes"]}

    # Ungrouped board appears whenever an active concept has no domain hints/notes/modules.
    repo.concepts["concept-orphan"] = {"id": "concept-orphan", "label": "Orphan"}
    catalog2, files2 = build_atlas_boards(repo, {})
    entries2 = {(e["kind"], e["id"]): e for e in catalog2}
    assert entries2[("domain", "ungrouped")]["concept_count"] == 1
    ungrouped_canvas = json.loads(files2[entries2[("domain", "ungrouped")]["template_path"]])
    assert "los-concept-concept-orphan" in {n["id"] for n in ungrouped_canvas["nodes"]}


def test_bounded_external_neighbors_ranking_and_bounded_overflow(mini_repo):
    from learning_os.derive.projection.atlas_boards import (
        MAX_EXTERNAL_NEIGHBORS,
        MAX_OVERFLOW_PREVIEW,
    )

    repo = load_repo(mini_repo)
    repo.concepts["concept-a"] = {"id": "concept-a", "label": "Anchor A", "domain_hints": ["mathematics"]}
    repo.concepts["concept-b"] = {"id": "concept-b", "label": "Anchor B", "domain_hints": ["mathematics"]}
    # Create 20 external concepts across semantic + strict edges and multiple incidences.
    for i in range(20):
        cid = f"concept-ext-{i:02d}"
        repo.concepts[cid] = {"id": cid, "label": f"External {i:02d}", "domain_hints": ["algorithms"]}
        if i == 19:
            # 19 gets a strict edge -> must outrank semantic hubs regardless of incidence.
            repo.relations.append({"from": cid, "type": "requires", "to": "concept-a"})
        elif i == 18:
            # 18 gets 2 semantic edges -> outranks 1-incidence semantic nodes, deduplicated to 1 card.
            repo.relations.append({"from": cid, "type": "applies-in", "to": "concept-a"})
            repo.relations.append({"from": cid, "type": "motivates", "to": "concept-b"})
        else:
            repo.relations.append({"from": cid, "type": "applies-in", "to": "concept-a"})

    catalog, files = build_atlas_boards(repo, {
        "module_to_concepts": {"module-demo": ["concept-a", "concept-b"]},
    })
    entries = {(e["kind"], e["id"]): e for e in catalog}
    mod_entry = entries[("module", "module-demo")]
    # Catalog counts remain scoped to internal concepts/relations only.
    assert (mod_entry["concept_count"], mod_entry["relation_count"]) == (2, 0)

    canvas = json.loads(files[mod_entry["template_path"]])
    nodes = {n["id"]: n for n in canvas["nodes"]}
    ext_nodes = [n for nid, n in nodes.items()
                 if nid.startswith("los-external-") and not nid.startswith("los-external-overflow--")]
    assert len(ext_nodes) == MAX_EXTERNAL_NEIGHBORS
    # Deterministic rank: strict (ext-19) -> high incidence semantic (ext-18) -> sorted ext-00..ext-09.
    expected_included = ["concept-ext-19", "concept-ext-18"] + [f"concept-ext-{i:02d}" for i in range(10)]
    assert sorted(n["id"] for n in ext_nodes) == sorted(f"los-external-{c}" for c in expected_included)

    overflow = nodes["los-external-overflow--module--module-demo"]
    text = overflow["text"]
    assert "+8 more external neighbours" in text
    assert f"… and {8 - MAX_OVERFLOW_PREVIEW} more" in text
    assert "[[generated/atlas/templates/global/atlas.canvas|Open Global Atlas]]" in text
    # Strictly bounded preview: later omitted items must not bloat the overflow card.
    assert "concept-ext-10" in text
    assert "concept-ext-14" in text
    assert "concept-ext-15" not in text
    assert "concept-ext-17" not in text
    # Validation: all IDs reserved and all edge endpoints present.
    ids = [o["id"] for o in canvas["nodes"] + canvas["edges"]]
    assert len(ids) == len(set(ids))
    assert all(i.startswith(UI_RESERVED_PREFIXES) for i in ids)
    assert all({e["fromNode"], e["toNode"]} <= set(nodes) for e in canvas["edges"])


# ---------------------------------------------------------------------------
# v22 post-review remediation (REMEDIATION-AMENDMENT §3): adversarial checks.
# ---------------------------------------------------------------------------
def _write_concepts(mini_repo, concepts):
    path = mini_repo / "knowledge/concepts.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    by_id = {c["id"]: c for c in data["concepts"]}
    for c in concepts:
        by_id.setdefault(c["id"], {}).update(c)
    data["concepts"] = list(by_id.values())
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _bucket_note(mini_repo, bucket, note_id, concepts):
    folder = mini_repo / "knowledge/notes" / bucket
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{note_id}.md").write_text(
        "---\n"
        f"id: {note_id}\ntype: note\ntitle: {note_id}\ncreated: 2026-12-06\n"
        f"role: synthesis\nconcepts: [{', '.join(concepts)}]\n"
        "---\n\n# Body\n", encoding="utf-8")


def test_option_a_alias_folding_is_one_vocabulary_across_manifest_atlas_md_and_boards(mini_repo):
    """#2/#5: literal aliases fold identically in manifest.domains,
    domain-atlas.md and atlas_boards; distinct slugs survive; the authored
    concept registry keeps its raw hints byte-for-byte."""
    from learning_os.derive.projection import generate_all
    from learning_os.derive.projection.atlas import ATLAS_DOMAINS

    concepts_path = _write_concepts(mini_repo, [
        {"id": "concept-expected-value", "domain_hints": ["statistics"]},
        {"id": "concept-variance", "domain_hints": ["ml-systems", "systems"]},
        {"id": "concept-ct-reconstruction", "label": "CT reconstruction",
         "domain_hints": ["medical-imaging"]},
        {"id": "concept-refactoring", "label": "Refactoring", "domain_hints": ["software"]},
    ])
    _bucket_note(mini_repo, "ml-systems", "note-serving", ["concept-variance"])
    authored_before = concepts_path.read_bytes()

    outputs = generate_all(load_repo(mini_repo), generated_at="alias-test")
    assert concepts_path.read_bytes() == authored_before

    manifest = json.loads(outputs["manifest.json"])
    manifest_ids = [row["id"] for row in manifest["domains"]]
    expected = [*ATLAS_DOMAINS, "medical-imaging"]
    assert manifest_ids == expected
    for alias in ("statistics", "ml-systems", "software"):
        assert alias not in manifest_ids

    atlas_md = outputs["domain-atlas.md"]
    headings = [line[3:] for line in atlas_md.splitlines()
                if line.startswith("## ") and line[3:] in {*expected, "statistics", "ml-systems", "software"}]
    assert headings == expected

    board_ids = [e["id"] for e in manifest["atlas_boards"] if e["kind"] == "domain"]
    assert sorted(b for b in board_ids if b != "ungrouped") == sorted(expected)

    note_rows = {r["id"]: r for r in manifest["records"] if r.get("type") == "note"}
    assert note_rows["note-serving"]["domain_bucket"] == "systems"

    def members(dom):
        canvas = json.loads(outputs[f"atlas/templates/domain/{dom}.canvas"])
        return {n["id"].removeprefix("los-concept-") for n in canvas["nodes"]
                if n["id"].startswith("los-concept-concept-")}

    assert "concept-expected-value" in members("mathematics")
    assert "concept-variance" in members("systems")
    assert "concept-ct-reconstruction" in members("medical-imaging")
    assert "concept-refactoring" in members("programming")
    global_canvas = json.loads(outputs["atlas/templates/global/atlas.canvas"])
    group_ids = {n["id"] for n in global_canvas["nodes"] if n["type"] == "group"}
    assert {"los-group-domain-mathematics", "los-group-domain-systems",
            "los-group-domain-medical-imaging", "los-group-domain-programming"} <= group_ids
    assert not any(g.endswith(("-statistics", "-ml-systems", "-software")) for g in group_ids)


def test_thematic_group_affinity_is_not_a_literal_alias(mini_repo):
    """#5: THEMATIC_GROUP_DOMAINS adds overlapping membership; it never
    rewrites a hint, and an explicit hint still decides Global layout."""
    from learning_os.derive.projection.atlas import (
        ATLAS_DOMAINS,
        DOMAIN_ALIASES,
        THEMATIC_GROUP_DOMAINS,
        resolve_domain_id,
    )

    assert not set(DOMAIN_ALIASES) & set(THEMATIC_GROUP_DOMAINS)
    assert set(DOMAIN_ALIASES.values()) <= set(ATLAS_DOMAINS)
    assert {d for doms in THEMATIC_GROUP_DOMAINS.values() for d in doms} <= set(ATLAS_DOMAINS)
    # A hint spelled like a thematic group, or like a group's topic, stays itself.
    assert resolve_domain_id("optimization") == "optimization"
    assert resolve_domain_id("thematic-group-optimization") == "thematic-group-optimization"
    assert resolve_domain_id("medical-imaging") == "medical-imaging"
    for alias, target in DOMAIN_ALIASES.items():
        assert resolve_domain_id(alias) == target
    for bad in ("Medical Imaging", "medicine/imaging", "Medical_AI", "../escape", "ungrouped", "", None, 3):
        assert resolve_domain_id(bad) is None

    repo = load_repo(mini_repo)
    repo.modules["module-demo"] = {"thematic_group_ids": ["thematic-group-optimization"]}
    repo.concepts["concept-expected-value"]["domain_hints"] = ["algorithms"]
    repo.concepts["concept-variance"]["domain_hints"] = ["optimization"]
    catalog, files = build_atlas_boards(repo, {
        "module_to_concepts": {"module-demo": ["concept-expected-value", "concept-variance"]},
    })
    entries = {(e["kind"], e["id"]): e for e in catalog}
    math_board = json.loads(files[entries[("domain", "mathematics")]["template_path"]])
    math_ids = {n["id"] for n in math_board["nodes"]}
    # Module affinity puts both on the mathematics lens ...
    assert {"los-concept-concept-expected-value", "los-concept-concept-variance"} <= math_ids
    # ... while each keeps its own hinted domain board.
    assert entries[("domain", "algorithms")]["concept_count"] == 1
    assert entries[("domain", "optimization")]["concept_count"] == 1
    global_canvas = json.loads(files[entries[("global", "atlas")]["template_path"]])
    nodes = {n["id"]: n for n in global_canvas["nodes"]}

    def inside(card_id, group_id):
        c, g = nodes[card_id], nodes[group_id]
        return (g["x"] <= c["x"] and c["x"] + c["width"] <= g["x"] + g["width"]
                and g["y"] <= c["y"] and c["y"] + c["height"] <= g["y"] + g["height"])

    assert inside("los-concept-concept-expected-value", "los-group-domain-algorithms")
    assert inside("los-concept-concept-variance", "los-group-domain-optimization")
    assert "los-group-domain-mathematics" not in nodes


def _naive_scope_relation_slice(concepts_set, ctx, *, include_external):
    """Full-graph reference for _scope_relation_slice (the pre-#6 scans)."""
    from learning_os.derive.projection.atlas_boards import MAX_EXTERNAL_NEIGHBORS
    from learning_os.derive.projection.concepts import PREREQ_TYPES

    if not concepts_set:
        return [], [], [], [], {}
    internal = [r for r in ctx.active_relations
                if r["from"] in concepts_set and r["to"] in concepts_set]
    if not include_external:
        return internal, [], [], [], {}
    boundary, strict = {}, {}
    for rel in ctx.active_relations:
        a, b = rel["from"], rel["to"]
        a_in, b_in = a in concepts_set, b in concepts_set
        if a_in == b_in:
            continue
        ext = b if a_in else a
        if ext not in ctx.active_concepts:
            continue
        boundary.setdefault(ext, []).append(rel)
        if rel["type"] in PREREQ_TYPES:
            strict[ext] = True
    if not boundary:
        return internal, [], [], [], {}
    ranked = sorted(boundary, key=lambda e: (0 if strict.get(e) else 1, -len(boundary[e]), e))
    included = ranked[:MAX_EXTERNAL_NEIGHBORS]
    omitted = ranked[MAX_EXTERNAL_NEIGHBORS:]
    included_rels = [rel for e in included for rel in boundary[e]]
    return internal, included, omitted, included_rels, boundary


def _random_graph_repo(mini_repo, seed, *, n_concepts=120, n_relations=420):
    rng = random.Random(seed)
    repo = load_repo(mini_repo)
    cids = [f"concept-g{seed}-{i:03d}" for i in range(n_concepts)]
    doms = ["mathematics", "algorithms", "machine-learning", "medical-imaging", "statistics"]
    for i, cid in enumerate(cids):
        rec = {"id": cid, "label": f"G{i}"}
        if rng.random() < 0.7:
            rec["domain_hints"] = rng.sample(doms, rng.randint(1, 2))
        if rng.random() < 0.05:
            rec["deprecated"] = True
        repo.concepts[cid] = rec
    types = ["requires", "builds-on", "applies-in", "motivates", "contrasts-with"]
    seen = set()
    while len(seen) < n_relations:
        a, b = rng.choice(cids), rng.choice(cids)
        t = rng.choice(types)
        if (a, t, b) in seen:
            continue
        seen.add((a, t, b))
        rel = {"from": a, "type": t, "to": b}
        if rng.random() < 0.05:
            rel["status"] = "retracted"
        repo.relations.append(rel)
    modules = {f"module-g{m}": sorted(rng.sample(cids, rng.randint(5, 40))) for m in range(6)}
    for m, mid in enumerate(modules):
        repo.modules[mid] = {"area_id": "program-a", "semester": f"s{m % 2}"}
    return repo, {"module_to_concepts": modules}


def _assert_slice_parity(repo, indexes):
    from learning_os.derive.projection import atlas_boards as ab

    module_to_concepts = indexes.get("module_to_concepts", {})
    ctx = ab._build_context(repo, module_to_concepts)
    scopes = ab._scopes_from_context(
        repo, module_to_concepts, indexes.get("unit_to_concepts", {}), {}, ctx)
    assert scopes
    for scope in scopes:
        cset = {c for c in scope["concept_ids"] if c in repo.concepts}
        for include in (False, True):
            fast = ab._scope_relation_slice(cset, ctx, include_external=include)
            slow = _naive_scope_relation_slice(cset, ctx, include_external=include)
            ident = (scope["kind"], scope["id"], include)
            # Same relation objects, same direction, same order.
            assert [id(r) for r in fast[0]] == [id(r) for r in slow[0]], ident
            assert fast[1] == slow[1] and fast[2] == slow[2], ident
            assert [id(r) for r in fast[3]] == [id(r) for r in slow[3]], ident
            assert {k: [id(r) for r in v] for k, v in fast[4].items()} == (
                {k: [id(r) for r in v] for k, v in slow[4].items()}), ident


def _assert_board_bytes_parity(repo, indexes, monkeypatch):
    from learning_os.derive.projection import atlas_boards as ab

    fast = build_atlas_boards(repo, indexes)
    with monkeypatch.context() as patch:
        patch.setattr(ab, "_scope_relation_slice", _naive_scope_relation_slice)
        slow = build_atlas_boards(repo, indexes)
    assert fast[0] == slow[0]  # catalog: counts, sha256, membership
    assert fast[1] == slow[1]  # every template and card, byte for byte


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_adjacency_slice_matches_full_scan_on_synthetic_graphs(mini_repo, seed, monkeypatch):
    """#6: the indexed slice is a pure speed-up of the full-graph scans."""
    repo, indexes = _random_graph_repo(mini_repo, seed)
    _assert_slice_parity(repo, indexes)
    _assert_board_bytes_parity(repo, indexes, monkeypatch)


@pytest.mark.full_repo
def test_adjacency_slice_matches_full_scan_on_the_real_repository(real_repo, real_manifest, monkeypatch):
    _assert_slice_parity(real_repo, real_manifest["indexes"])
    _assert_board_bytes_parity(real_repo, real_manifest["indexes"], monkeypatch)


def _recursive_concept_depths(relations, involved):
    """The pre-#7 recursive implementation, kept verbatim as the oracle."""
    from learning_os.derive.projection.concepts import PREREQ_TYPES

    prereqs = {c: set() for c in involved}
    for r in relations:
        if r.get("status", "active") != "active":
            continue
        if r.get("type") in PREREQ_TYPES:
            a, b = str(r.get("from")), str(r.get("to"))
            if a in involved and b in involved:
                prereqs[a].add(b)
    depths = {}

    def depth(c, seen):
        if c in depths:
            return depths[c]
        if c in seen:
            return 0
        d = 0
        for p in sorted(prereqs.get(c, ())):
            d = max(d, 1 + depth(p, seen | {c}))
        depths[c] = d
        return d

    for c in sorted(involved):
        depth(c, frozenset())
    return depths


@pytest.mark.parametrize("seed", range(60))
def test_iterative_concept_depths_match_the_recursive_oracle(seed):
    """#7: identical on DAGs, small cycles, self-loops, duplicates, stray
    endpoints, inactive rows and non-prerequisite types."""
    from learning_os.derive.projection.canvas import concept_depths

    rng = random.Random(seed)
    n = rng.randint(1, 24)
    nodes = [f"c{i:02d}" for i in range(n)]
    involved = set(rng.sample(nodes, max(1, n - rng.randint(0, 3))))
    rels = []
    dag = seed % 2 == 0
    for _ in range(rng.randint(0, 3 * n)):
        a, b = rng.choice(nodes), rng.choice(nodes + ["c-stray"])
        if dag and b != "c-stray" and a <= b:
            a, b = b, a  # a points only to smaller ids: acyclic
            if a == b:
                continue
        rel = {"from": a, "type": rng.choice(["requires", "builds-on", "requires", "motivates"]), "to": b}
        if rng.random() < 0.1:
            rel["status"] = "retracted"
        rels.append(rel)
        if rng.random() < 0.1:
            rels.append(dict(rel))  # duplicate edge
    assert concept_depths(rels, involved) == _recursive_concept_depths(rels, involved)


def test_concept_depths_survive_a_chain_deeper_than_the_recursion_limit():
    from learning_os.derive.projection.canvas import concept_depths

    n = max(2000, sys.getrecursionlimit() + 500)
    assert n > sys.getrecursionlimit()
    cids = [f"concept-chain-{i:05d}" for i in range(n)]
    rels = [{"from": cids[i + 1], "type": "requires", "to": cids[i]} for i in range(n - 1)]
    depths = concept_depths(rels, set(cids))
    assert depths[cids[0]] == 0
    assert depths[cids[-1]] == n - 1
    assert all(depths[c] == i for i, c in enumerate(cids))
    # The same chain closed into one malformed cycle still terminates.
    cyclic = rels + [{"from": cids[0], "type": "builds-on", "to": cids[-1]}]
    cyc = concept_depths(cyclic, set(cids))
    assert set(cyc) == set(cids) and all(isinstance(v, int) and v >= 0 for v in cyc.values())


def test_concept_depths_on_a_reverse_oriented_acyclic_chain():
    """The lexicographically first concept depends on its successor, so the
    traversal must walk the whole chain before the first node completes —
    the orientation memoization cannot shortcut."""
    from learning_os.derive.projection.canvas import concept_depths

    n = 2000
    nodes = [f"concept-chain-{i:05d}" for i in range(n)]
    relations = [
        {"from": nodes[i], "type": "requires", "to": nodes[i + 1]}
        for i in range(n - 1)
    ]
    depths = concept_depths(relations, set(nodes))
    assert depths[nodes[0]] == n - 1
    assert depths[nodes[-1]] == 0
    assert all(depths[c] == n - 1 - i for i, c in enumerate(nodes))
    # The recursive oracle still agrees on a shorter reverse chain.
    short = nodes[:40]
    short_rels = [r for r in relations if r["from"] in short and r["to"] in short]
    assert concept_depths(short_rels, set(short)) == _recursive_concept_depths(short_rels, set(short))


def test_concept_depths_on_a_500_edge_hub_and_small_cycles():
    from learning_os.derive.projection.canvas import concept_depths

    leaves = [f"concept-leaf-{i:03d}" for i in range(250)]
    users = [f"concept-user-{i:03d}" for i in range(250)]
    rels = [{"from": "concept-hub", "type": "requires", "to": c} for c in leaves]
    rels += [{"from": c, "type": "builds-on", "to": "concept-hub"} for c in users]
    involved = {"concept-hub", *leaves, *users}
    depths = concept_depths(rels, involved)
    assert depths == _recursive_concept_depths(rels, involved)
    assert depths["concept-hub"] == 1 and {depths[c] for c in users} == {2}
    assert {depths[c] for c in leaves} == {0}

    small = [
        {"from": "a", "type": "requires", "to": "a"},  # self-loop
        {"from": "b", "type": "requires", "to": "c"},  # 2-cycle
        {"from": "c", "type": "requires", "to": "b"},
        {"from": "d", "type": "builds-on", "to": "b"},  # tail into the cycle
    ]
    assert concept_depths(small, {"a", "b", "c", "d"}) == {"a": 1, "b": 2, "c": 1, "d": 3}
    assert concept_depths(small, {"a", "b", "c", "d"}) == _recursive_concept_depths(small, {"a", "b", "c", "d"})


def test_card_text_is_bounded_on_a_500_relation_hub(mini_repo):
    """#8: internal and external cards list at most MAX_CARD_RELATIONS and
    stay within MAX_CARD_TEXT_BYTES UTF-8 bytes, still linking the full card."""
    from learning_os.derive.projection.atlas_boards import (
        MAX_CARD_RELATIONS,
        MAX_CARD_TEXT_BYTES,
    )

    repo = load_repo(mini_repo)
    repo.concepts["concept-hub"] = {
        "id": "concept-hub", "label": "Hub " + "ü" * 40,
        "description": "Ω long description. " * 300, "domain_hints": ["mathematics"],
    }
    spokes = [f"concept-spoke-{i:03d}" for i in range(500)]
    for i, cid in enumerate(spokes):
        repo.concepts[cid] = {"id": cid, "label": f"Spoke {i}", "domain_hints": ["algorithms"]}
        rtype = "requires" if i % 2 else "applies-in"
        repo.relations.append({"from": cid, "type": rtype, "to": "concept-hub"})
    catalog, files = build_atlas_boards(repo, {"module_to_concepts": {
        "module-inside": ["concept-hub", *spokes],     # hub is internal, 500 board relations
        "module-outside": spokes[:60],                 # hub is an external 1-hop neighbour
    }})
    entries = {(e["kind"], e["id"]): e for e in catalog}
    link = "[[generated/atlas/cards/concept-hub|Concept details]]"

    def card(kind, sid, node_id):
        canvas = json.loads(files[entries[(kind, sid)]["template_path"]])
        return {n["id"]: n for n in canvas["nodes"]}[node_id]["text"]

    internal = card("module", "module-inside", "los-concept-concept-hub")
    external = card("module", "module-outside", "los-external-concept-hub")
    global_card = card("global", "atlas", "los-concept-concept-hub")
    for text in (internal, external, global_card):
        assert len(text.encode("utf-8")) <= MAX_CARD_TEXT_BYTES
        assert text.count("→") + text.count("←") <= MAX_CARD_RELATIONS
        assert text.startswith("**Hub ") and "`concept-hub`" in text
        assert text.endswith(link)
        assert "Evidence: " in text
        text.encode("utf-8").decode("utf-8")  # never splits a code point
    assert "External 1-hop" in external
    # A long description yields to the bounded relation summary, never the reverse.
    for text in (internal, external, global_card):
        assert "Ω long description" in text and "more on board)" in text
    assert "(500 total in Atlas)" in external
    assert f"(+{60 - MAX_CARD_RELATIONS} more on board)" in external
    # The full detail lives on the linked concept card, unbounded.
    full = files["generated/atlas/cards/concept-hub.md"]
    assert full.count("concept-spoke-") >= 500

    # Without the huge description the summary itself is still capped.
    repo.concepts["concept-hub"]["description"] = "Short."
    _catalog2, files2 = build_atlas_boards(repo, {"module_to_concepts": {
        "module-inside": ["concept-hub", *spokes]}})
    canvas = json.loads(files2["generated/atlas/templates/module/module-inside.canvas"])
    hub = {n["id"]: n for n in canvas["nodes"]}["los-concept-concept-hub"]["text"]
    assert hub.count("→") + hub.count("←") == MAX_CARD_RELATIONS
    assert f"… (+{500 - MAX_CARD_RELATIONS} more on board)" in hub
    assert len(hub.encode("utf-8")) <= MAX_CARD_TEXT_BYTES


def test_card_text_stays_bounded_with_pathological_labels(mini_repo):
    """Stage 8: a schema-valid concept with an extreme multibyte label must
    still produce a card inside the byte bound, keeping its identity line and
    the navigation link (the mandatory footer never overflows the cap)."""
    from learning_os.derive.projection.atlas_boards import MAX_CARD_TEXT_BYTES

    repo = load_repo(mini_repo)
    repo.concepts["concept-huge"] = {
        "id": "concept-huge",
        "label": "Hügendlicher Titel " * 400,  # ~8k chars, multibyte
        "description": "Ω" * 5000,
        "domain_hints": ["mathematics"],
    }
    repo.concepts["concept-peer"] = {"id": "concept-peer", "label": "Peer", "domain_hints": ["mathematics"]}
    repo.relations.append({"from": "concept-huge", "type": "requires", "to": "concept-peer"})
    _catalog, files = build_atlas_boards(repo, {"module_to_concepts": {
        "module-inside": ["concept-huge", "concept-peer"]}})
    canvas = json.loads(files["generated/atlas/templates/module/module-inside.canvas"])
    text = {n["id"]: n for n in canvas["nodes"]}["los-concept-concept-huge"]["text"]
    assert len(text.encode("utf-8")) <= MAX_CARD_TEXT_BYTES
    assert "`concept-huge`" in text
    assert text.endswith("[[generated/atlas/cards/concept-huge|Concept details]]")
    text.encode("utf-8").decode("utf-8")


def _assert_no_overlap(nodes):
    cards = sorted((n for n in nodes if n["type"] != "group"), key=lambda n: (n["x"], n["y"]))
    active = []
    for n in cards:
        active = [m for m in active if m["x"] + m["width"] > n["x"]]
        for m in active:
            overlap_y = m["y"] < n["y"] + n["height"] and n["y"] < m["y"] + m["height"]
            assert not overlap_y, (m["id"], n["id"])
        active.append(n)


def test_two_thousand_flat_concepts_in_one_domain_wrap_without_overlap(mini_repo):
    """#10: adaptive rows keep a flat 2,000-concept domain readable: no card
    overlaps, every card sits in its group, and the aspect ratio is bounded."""
    from learning_os.derive.projection.atlas_boards import (
        CARD_H,
        CARD_W,
        MAX_LAYER_ROWS,
        STEP_Y,
    )

    repo = load_repo(mini_repo)
    flat = [f"concept-flat-{i:04d}" for i in range(2000)]
    for cid in flat:
        repo.concepts[cid] = {"id": cid, "label": cid, "domain_hints": ["algorithms"]}
    catalog, files = build_atlas_boards(repo, {})
    entries = {(e["kind"], e["id"]): e for e in catalog}
    assert entries[("domain", "algorithms")]["concept_count"] == 2000

    domain = json.loads(files[entries[("domain", "algorithms")]["template_path"]])
    _assert_no_overlap(domain["nodes"])
    cards = [n for n in domain["nodes"] if n["id"].startswith("los-concept-concept-flat-")]
    assert len(cards) == 2000
    width = max(n["x"] + n["width"] for n in cards) - min(n["x"] for n in cards)
    height = max(n["y"] + n["height"] for n in cards) - min(n["y"] for n in cards)
    assert max(width / height, height / width) <= 2.0
    rows = len({n["y"] for n in cards})
    assert rows == math.isqrt(2000 * 2)

    global_canvas = json.loads(files[entries[("global", "atlas")]["template_path"]])
    _assert_no_overlap(global_canvas["nodes"])
    nodes = {n["id"]: n for n in global_canvas["nodes"]}
    group = nodes["los-group-domain-algorithms"]
    assert max(group["width"] / group["height"], group["height"] / group["width"]) <= 2.0
    for cid in flat:
        c = nodes[f"los-concept-{cid}"]
        assert group["x"] <= c["x"] and c["x"] + CARD_W <= group["x"] + group["width"]
        assert group["y"] <= c["y"] and c["y"] + CARD_H <= group["y"] + group["height"]

    # Small domains keep the original eight-row columns.
    small = load_repo(mini_repo)
    for i in range(20):
        small.concepts[f"concept-s-{i:02d}"] = {"id": f"concept-s-{i:02d}", "label": "s",
                                                "domain_hints": ["algorithms"]}
    cat_s, files_s = build_atlas_boards(small, {})
    ent_s = {(e["kind"], e["id"]): e for e in cat_s}
    small_canvas = json.loads(files_s[ent_s[("domain", "algorithms")]["template_path"]])
    ys = {n["y"] for n in small_canvas["nodes"] if n["id"].startswith("los-concept-concept-s-")}
    assert ys == {i * STEP_Y for i in range(MAX_LAYER_ROWS)}


# ----------------------------------------------- C02.2 collisions, grammar & positive controls


def _add_second_unit(mini_repo, knowledge_map: dict) -> None:
    module_dir = mini_repo / "curriculum/modules/module-demo"
    mod = yaml.safe_load((module_dir / "module.yaml").read_text(encoding="utf-8"))
    if "unit-demo-l02" not in mod["unit_order"]:
        mod["unit_order"].append("unit-demo-l02")
        (module_dir / "module.yaml").write_text(yaml.safe_dump(mod), encoding="utf-8")
    unit_dir = module_dir / "units/unit-demo-l02"
    unit_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / "unit.yaml").write_text(yaml.safe_dump({
        "id": "unit-demo-l02", "type": "unit", "module_id": "module-demo",
        "kind": "lecture", "title": "Variance", "order": 2,
        "scope": "Second lecture.", "status": "active",
        "artifacts": {}, "workspace_ids": ["workspace-demo"],
        "knowledge_map": knowledge_map,
    }), encoding="utf-8")


def test_knowledge_map_distinct_units_succeed_and_intra_unit_duplicate_refuses(mini_repo):
    from learning_os.derive.validation import validate

    add_curriculum(mini_repo)
    unit_l01 = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    data = yaml.safe_load(unit_l01.read_text(encoding="utf-8"))
    data["knowledge_map"] = {
        "summary": "s",
        "nodes": [
            {"id": "knowledge-l01-a", "title": "A", "summary": "First"},
            {"id": "knowledge-l01-b", "title": "B", "summary": "Second", "builds_on": ["knowledge-l01-a"]},
        ],
    }
    unit_l01.write_text(yaml.safe_dump(data), encoding="utf-8")
    _add_second_unit(mini_repo, {
        "summary": "s2",
        "nodes": [{"id": "knowledge-l02-a", "title": "C", "summary": "Third"}],
    })

    repo = load_repo(mini_repo)
    assert not [i for i in validate(repo, online=False) if i.code == "KNOWLEDGE-NODE-DUP"]
    catalog, files = build_atlas_boards(repo, {"module_to_concepts": {"module-demo": ["concept-variance"]}})
    mod_entry = next(e for e in catalog if e["kind"] == "module" and e["id"] == "module-demo")
    mod_canvas = json.loads(files[mod_entry["template_path"]])
    mod_ids = {n["id"] for n in mod_canvas["nodes"]}
    assert {"los-concept-knowledge-l01-a", "los-concept-knowledge-l01-b", "los-concept-knowledge-l02-a"} <= mod_ids

    # Intra-unit duplicate: validator positive control KNOWLEDGE-NODE-DUP + explicit projection refusal.
    data["knowledge_map"]["nodes"].append({"id": "knowledge-l01-a", "title": "Dup", "summary": "Dup"})
    unit_l01.write_text(yaml.safe_dump(data), encoding="utf-8")
    dup_repo = load_repo(mini_repo)
    assert any(i.code == "KNOWLEDGE-NODE-DUP" for i in validate(dup_repo, online=False))
    with pytest.raises(ValueError, match="Duplicate knowledge_map node id 'knowledge-l01-a'"):
        build_atlas_boards(dup_repo, {})


def test_knowledge_map_cross_unit_builds_on_refused_and_cross_unit_collision_fails_closed(mini_repo):
    from learning_os.derive.validation import validate
    from learning_os.domain.snapshot import Program, Unit

    add_curriculum(mini_repo)
    # Cross-unit builds_on remains invalid under unit-local validator contract (positive control).
    unit_l01 = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    u1 = yaml.safe_load(unit_l01.read_text(encoding="utf-8"))
    u1["knowledge_map"] = {
        "summary": "s1",
        "nodes": [{"id": "knowledge-l01-only", "title": "One", "summary": "First"}],
    }
    unit_l01.write_text(yaml.safe_dump(u1), encoding="utf-8")
    _add_second_unit(mini_repo, {
        "summary": "s2",
        "nodes": [{"id": "knowledge-l02-bad-dep", "title": "Two", "summary": "Cross",
                   "builds_on": ["knowledge-l01-only"]}],
    })
    issues = validate(load_repo(mini_repo), online=False)
    assert any(i.code == "KNOWLEDGE-EDGE" for i in issues)

    # Cross-unit duplicate node ID on a shared module board must fail explicitly (no silent omission).
    repo = load_repo(mini_repo)
    repo.programs["program-a"] = Program("program-a", mini_repo, {"semesters": [{"id": "semester-1"}]})
    repo.modules["module-demo"] = {"area_id": "program-a", "semester": "1"}
    repo.units["unit-demo-l01"] = Unit("unit-demo-l01", mini_repo, {
        "title": "L1", "order": 1,
        "knowledge_map": {"summary": "s", "nodes": [
            {"id": "knowledge-shared-id", "title": "First", "summary": "A"},
        ]},
    }, "module-demo")
    repo.units["unit-demo-l02"] = Unit("unit-demo-l02", mini_repo, {
        "title": "L2", "order": 2,
        "knowledge_map": {"summary": "s", "nodes": [
            {"id": "knowledge-shared-id", "title": "Second", "summary": "B"},
        ]},
    }, "module-demo")
    with pytest.raises(ValueError, match="Knowledge-map node id collision between units"):
        build_atlas_boards(repo, {})

    # Cross-unit duplicate node ID across two modules sharing a semester board also fails explicitly.
    repo2 = load_repo(mini_repo)
    repo2.programs["program-a"] = Program("program-a", mini_repo, {"semesters": [{"id": "semester-1"}]})
    repo2.modules["module-a"] = {"area_id": "program-a", "semester": "1"}
    repo2.modules["module-b"] = {"area_id": "program-a", "semester": "1"}
    repo2.units["unit-a1"] = Unit("unit-a1", mini_repo, {
        "title": "A1", "order": 1,
        "knowledge_map": {"summary": "s", "nodes": [
            {"id": "knowledge-cross-mod", "title": "A1", "summary": "A"},
        ]},
    }, "module-a")
    repo2.units["unit-b1"] = Unit("unit-b1", mini_repo, {
        "title": "B1", "order": 1,
        "knowledge_map": {"summary": "s", "nodes": [
            {"id": "knowledge-cross-mod", "title": "B1", "summary": "B"},
        ]},
    }, "module-b")
    with pytest.raises(ValueError, match="Knowledge-map node id collision between units"):
        build_atlas_boards(repo2, {})


def test_knowledge_map_concept_collision_duplicate_edges_missing_concept_and_invalid_slugs(mini_repo):
    from learning_os.derive.projection.atlas_boards import _validate_scope_identity
    from learning_os.derive.validation import validate
    from learning_os.domain.snapshot import Unit

    add_curriculum(mini_repo)
    # Missing-concept reference in knowledge_map triggers REF-CONCEPT in validator.
    unit_l01 = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    u1 = yaml.safe_load(unit_l01.read_text(encoding="utf-8"))
    u1["knowledge_map"] = {
        "summary": "s",
        "nodes": [{"id": "knowledge-dangling-c", "title": "D", "summary": "Missing",
                   "concept_ids": ["concept-does-not-exist"]}],
    }
    unit_l01.write_text(yaml.safe_dump(u1), encoding="utf-8")
    assert any(i.code == "REF-CONCEPT" for i in validate(load_repo(mini_repo), online=False))

    # Concept-ID vs knowledge-node-ID collision guard in projection.
    repo = load_repo(mini_repo)
    repo.units["unit-demo-l01"] = Unit("unit-demo-l01", mini_repo, {
        "title": "L1", "order": 1,
        "knowledge_map": {"summary": "s", "nodes": [
            {"id": "concept-variance", "title": "Clash", "summary": "Collides"},
        ]},
    }, "module-demo")
    with pytest.raises(ValueError, match="collides with Atlas concept id"):
        build_atlas_boards(repo, {"module_to_concepts": {"module-demo": ["concept-variance"]}})

    # Duplicate generated edge ID (duplicate relation row) fails explicitly.
    dup_rel_repo = load_repo(mini_repo)
    dup_rel_repo.relations.append(dict(dup_rel_repo.relations[0]))
    with pytest.raises(ValueError, match="duplicate edge id"):
        build_atlas_boards(dup_rel_repo, {})

    # Duplicate builds_on / concept_ids edge ID inside a knowledge node fails explicitly.
    dup_kn_edge_repo = load_repo(mini_repo)
    dup_kn_edge_repo.units["unit-demo-l01"] = Unit("unit-demo-l01", mini_repo, {
        "title": "L1", "order": 1,
        "knowledge_map": {"summary": "s", "nodes": [
            {"id": "knowledge-k1", "title": "K1", "summary": "K1"},
            {"id": "knowledge-k2", "title": "K2", "summary": "K2",
             "builds_on": ["knowledge-k1", "knowledge-k1"]},
        ]},
    }, "module-demo")
    with pytest.raises(ValueError, match="Duplicate knowledge_map prerequisite edge id"):
        build_atlas_boards(dup_kn_edge_repo, {})

    # Invalid domain/scope slug refusal at pre-publication boundary.
    with pytest.raises(ValueError, match="violates UI SCOPE_ID grammar"):
        _validate_scope_identity({
            "kind": "domain", "id": "Bad Domain", "title": "Bad",
            "parent_kind": None, "parent_id": None, "concept_ids": [],
        })
    with pytest.raises(ValueError, match="violates DOMAIN_ID_RE"):
        _validate_scope_identity({
            "kind": "domain", "id": "bad.domain", "title": "Bad",
            "parent_kind": None, "parent_id": None, "concept_ids": [],
        })


# ----------------------------------------------- C02.3 independent canonical Atlas semantic oracle


def test_atlas_boards_match_independent_canonical_semantic_oracle(mini_repo):
    """V01/C02.3: verify projection semantics independently of atlas_boards internals."""
    from learning_os.domain.snapshot import Note, Program, Unit

    (mini_repo / "knowledge/notes/statistics").mkdir(parents=True, exist_ok=True)
    (mini_repo / "knowledge/notes/ml-systems").mkdir(parents=True, exist_ok=True)
    stat_note = mini_repo / "knowledge/notes/statistics/note-stat.md"
    sys_note = mini_repo / "knowledge/notes/ml-systems/note-sys.md"
    stat_note.write_text("# stat\n", encoding="utf-8")
    sys_note.write_text("# sys\n", encoding="utf-8")

    repo = load_repo(mini_repo)
    repo.programs["program-b"] = Program("program-b", mini_repo, {"semesters": [{"id": "semester-1"}]})
    repo.modules["module-oracle"] = {
        "area_id": "program-b", "semester": "1",
        "thematic_group_ids": ["thematic-group-software"],
    }
    repo.concepts["concept-a"] = {"id": "concept-a", "label": "Alpha", "domain_hints": ["statistics"]}
    repo.concepts["concept-b"] = {"id": "concept-b", "label": "Beta", "domain_hints": ["machine-learning"]}
    repo.concepts["concept-c"] = {"id": "concept-c", "label": "Gamma", "domain_hints": []}
    repo.concepts["concept-dep"] = {"id": "concept-dep", "label": "Old", "deprecated": True, "replaced_by": "concept-a"}

    # 15 external neighbours around concept-a (which sits in module-oracle).
    ext_ids = [f"concept-ext-{i:02d}" for i in range(15)]
    for i, eid in enumerate(ext_ids):
        repo.concepts[eid] = {"id": eid, "label": f"Ext {i:02d}", "domain_hints": ["algorithms"]}
        if i < 2:
            # Strict prerequisite edges rank before non-prereq external neighbours.
            repo.relations.append({"from": eid, "type": "requires", "to": "concept-a", "status": "active"})
        elif i == 2:
            # Two parallel non-prereq edges rank ahead of single-edge peers.
            repo.relations.append({"from": "concept-a", "type": "derives", "to": eid, "status": "active"})
            repo.relations.append({"from": "concept-a", "type": "contrasts-with", "to": eid, "status": "active"})
        else:
            repo.relations.append({"from": "concept-a", "type": "applies-in", "to": eid, "status": "active"})

    # Internal module relations (prereq, directional semantic, symmetric, and retracted).
    repo.relations.extend([
        {"from": "concept-b", "type": "builds-on", "to": "concept-a", "status": "active"},
        {"from": "concept-c", "type": "derives", "to": "concept-b", "status": "active"},
        {"from": "concept-a", "type": "contrasts-with", "to": "concept-c", "status": "active"},
        {"from": "concept-a", "type": "requires", "to": "concept-c", "status": "retracted"},
    ])
    repo.notes["note-stat"] = Note("note-stat", stat_note, {"title": "S", "concepts": ["concept-a"]}, "")
    repo.notes["note-sys"] = Note("note-sys", sys_note, {"title": "Y", "concepts": ["concept-c"]}, "")
    repo.units["unit-o1"] = Unit("unit-o1", mini_repo, {
        "title": "Oracle Lecture 1", "order": 1,
        "knowledge_map": {"summary": "s", "nodes": [
            {"id": "knowledge-o1-n1", "title": "N1", "summary": "First"},
            {"id": "knowledge-o1-n2", "title": "N2", "summary": "Second",
             "builds_on": ["knowledge-o1-n1"],
             "concept_ids": ["concept-a", "concept-ext-00"]},
        ]},
    }, "module-oracle")

    module_concepts = ["concept-a", "concept-b", "concept-c"]
    catalog, files = build_atlas_boards(repo, {
        "module_to_concepts": {"module-oracle": module_concepts},
        "unit_to_concepts": {"unit-o1": ["concept-a"]},
    })
    entries = {(e["kind"], e["id"]): e for e in catalog}

    # Oracle 1: Global excludes deprecated.
    global_canvas = json.loads(files[entries[("global", "atlas")]["template_path"]])
    global_nodes = {n["id"]: n for n in global_canvas["nodes"]}
    assert "los-concept-concept-dep" not in global_nodes
    assert "los-concept-concept-a" in global_nodes

    # Oracle 2: Alias folding + note bucket + thematic group domain overlaps.
    # concept-a has statistics -> mathematics; concept-c has ml-systems note -> systems AND module-oracle thematic-group-software -> programming.
    math_canvas = json.loads(files[entries[("domain", "mathematics")]["template_path"]])
    sys_canvas = json.loads(files[entries[("domain", "systems")]["template_path"]])
    prog_canvas = json.loads(files[entries[("domain", "programming")]["template_path"]])
    assert "los-concept-concept-a" in {n["id"] for n in math_canvas["nodes"]}
    assert "los-concept-concept-c" in {n["id"] for n in sys_canvas["nodes"]}
    assert "los-concept-concept-c" in {n["id"] for n in prog_canvas["nodes"]}

    # Oracle 3: Module board internal relation direction, retracted exclusion, external 1-hop ranking/cap(12)+overflow, knowledge map.
    mod_canvas = json.loads(files[entries[("module", "module-oracle")]["template_path"]])
    mod_nodes = {n["id"]: n for n in mod_canvas["nodes"]}
    mod_edges = {e["id"]: e for e in mod_canvas["edges"]}
    assert "los-rel-concept-a--requires--concept-c" not in mod_edges  # retracted excluded

    # Prereq direction: fromNode is prerequisite target (`to`), toNode is dependent (`from`).
    prereq_e = mod_edges["los-rel-concept-b--builds-on--concept-a"]
    assert (prereq_e["fromNode"], prereq_e["toNode"]) == ("los-concept-concept-a", "los-concept-concept-b")
    # Non-prereq direction: fromNode is `from`, toNode is `to`.
    deriv_e = mod_edges["los-rel-concept-c--derives--concept-b"]
    assert (deriv_e["fromNode"], deriv_e["toNode"]) == ("los-concept-concept-c", "los-concept-concept-b")
    sym_e = mod_edges["los-rel-concept-a--contrasts-with--concept-c"]
    assert (sym_e["fromNode"], sym_e["toNode"]) == ("los-concept-concept-a", "los-concept-concept-c")

    # External ranking oracle: ext-00, ext-01 (strict), ext-02 (2 edges), then ext-03..ext-11 (9 single-edge lexicographic) = 12.
    expected_included = ["concept-ext-00", "concept-ext-01", "concept-ext-02"] + [
        f"concept-ext-{i:02d}" for i in range(3, 12)
    ]
    actual_ext = sorted(n["id"].removeprefix("los-external-") for n in mod_canvas["nodes"]
                        if n["id"].startswith("los-external-concept-"))
    assert actual_ext == sorted(expected_included)
    overflow = mod_nodes["los-external-overflow--module--module-oracle"]
    assert "+3 more external neighbours" in overflow["text"]
    assert "[[generated/atlas/templates/global/atlas.canvas|Open Global Atlas]]" in overflow["text"]

    # Knowledge map oracle: node cards, builds-on edge, and maps-to only for on-board concept-a (never off-board concept-ext-00).
    assert "los-group-unit-o1" in mod_nodes
    assert "los-concept-knowledge-o1-n1" in mod_nodes and "los-concept-knowledge-o1-n2" in mod_nodes
    kn_builds = mod_edges["los-rel-knowledge-o1-n2--builds-on--knowledge-o1-n1"]
    assert (kn_builds["fromNode"], kn_builds["toNode"]) == (
        "los-concept-knowledge-o1-n1", "los-concept-knowledge-o1-n2")
    assert "los-rel-knowledge-o1-n2--maps-to--concept-a" in mod_edges
    assert "los-rel-knowledge-o1-n2--maps-to--concept-ext-00" not in mod_edges
    # Global uniqueness & endpoint integrity across ALL boards in catalog.
    for entry in catalog:
        c = json.loads(files[entry["template_path"]])
        all_ids = [o["id"] for o in c["nodes"] + c["edges"]]
        assert len(all_ids) == len(set(all_ids))
        nids = {n["id"] for n in c["nodes"]}
        assert all(e["fromNode"] in nids and e["toNode"] in nids for e in c["edges"])


# ----------------------------------------------- C02.4 paired Core -> UI contract witness


@pytest.mark.paired
def test_core_boards_pass_production_ui_merge_and_grammar_paired(mini_repo, repo_root):
    from learning_os.domain.snapshot import Program, Unit

    ui_root_env = os.environ.get("LOS_PAIRED_UI_ROOT")
    ui_root = os.path.abspath(ui_root_env) if ui_root_env else str(repo_root.parent / "obsidian-ui")
    loader_js = os.path.join(ui_root, "tests/source-module-loader.js")
    if not os.path.isfile(loader_js):
        if os.environ.get("CI"):
            pytest.fail("CI requires sibling obsidian-ui checkout for paired Atlas contract test")
        pytest.skip("paired obsidian-ui checkout unavailable")

    add_curriculum(mini_repo)
    unit_l01 = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    u1 = yaml.safe_load(unit_l01.read_text(encoding="utf-8"))
    u1["knowledge_map"] = {
        "summary": "s",
        "nodes": [
            {"id": "knowledge-p-base", "title": "Base", "summary": "Base"},
            {"id": "knowledge-p-next", "title": "Next", "summary": "Next",
             "builds_on": ["knowledge-p-base"], "concept_ids": ["concept-variance"]},
        ],
    }
    unit_l01.write_text(yaml.safe_dump(u1), encoding="utf-8")
    repo = load_repo(mini_repo)
    repo.programs["program-p"] = Program("program-p", mini_repo, {"semesters": [{"id": "semester-1"}]})
    repo.modules["module-demo"] = {"area_id": "program-p", "semester": "1"}
    repo.units["unit-demo-l01"] = Unit("unit-demo-l01", mini_repo, u1, "module-demo")

    catalog, files = build_atlas_boards(repo, {
        "module_to_concepts": {"module-demo": ["concept-expected-value", "concept-variance"]},
        "unit_to_concepts": {"unit-demo-l01": ["concept-variance"]},
    })
    payload = {"catalog": catalog, "files": {e["template_path"]: files[e["template_path"]] for e in catalog}}
    script = """
const fs = require('node:fs');
const path = require('node:path');
const uiRoot = process.argv[1];
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const { createSourceModuleLoader } = require(path.join(uiRoot, 'tests/source-module-loader.js'));
const load = createSourceModuleLoader(uiRoot);
const { parseBoard, mergeBoards } = load('src/features/atlas/board-merge.ts');
const SCOPE_KINDS = new Set(['global', 'domain', 'semester', 'module', 'lecture', 'exam']);
const SCOPE_ID = /^[a-z0-9][a-z0-9._-]*$/;
for (const entry of input.catalog) {
  if (!SCOPE_KINDS.has(entry.kind) || !SCOPE_ID.test(entry.id)) {
    throw new Error(`Invalid catalog scope: ${entry.kind}/${entry.id}`);
  }
  const suffix = `${entry.kind}/${entry.id}.canvas`;
  if (entry.template_path !== `generated/atlas/templates/${suffix}`
      || entry.working_path !== `boards/atlas/${suffix}`) {
    throw new Error(`Invalid paths on ${entry.kind}/${entry.id}`);
  }
  const text = input.files[entry.template_path];
  const board = parseBoard(text);
  if (!board) throw new Error(`parseBoard failed on ${entry.template_path}`);
  const merged = mergeBoards([], {}, board);
  if (!merged.ok) throw new Error(`mergeBoards empty failed on ${entry.template_path}: ${merged.reason}`);
  const selfMerged = mergeBoards(merged.managedIds, board, board);
  if (!selfMerged.ok) throw new Error(`self-merge failed on ${entry.template_path}: ${selfMerged.reason}`);
  if (selfMerged.layoutConflicts.length !== 0) {
    throw new Error(`unexpected layoutConflicts on ${entry.template_path}`);
  }
}
console.log(JSON.stringify({ checked: input.catalog.length }));
"""
    proc = subprocess.run(
        ["node", "-e", script, ui_root],
        input=json.dumps(payload), text=True, capture_output=True, check=False, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr + "\n" + proc.stdout
    assert json.loads(proc.stdout)["checked"] == len(catalog)
