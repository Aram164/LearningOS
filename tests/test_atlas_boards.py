"""P2 board templates: deterministic, scoped, active-only (synthetic repo)."""
import hashlib
import json
import math
import random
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
    assert depths["concept-hub"] == 1 and {depths[c] for c in users} == {0}
    assert {depths[c] for c in leaves} == {0}

    small = [
        {"from": "a", "type": "requires", "to": "a"},  # self-loop
        {"from": "b", "type": "requires", "to": "c"},  # 2-cycle
        {"from": "c", "type": "requires", "to": "b"},
        {"from": "d", "type": "builds-on", "to": "b"},  # semantic tail, not strict
    ]
    assert concept_depths(small, {"a", "b", "c", "d"}) == {"a": 1, "b": 2, "c": 1, "d": 0}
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


def test_knowledge_map_cross_unit_duplicate_id_refused_by_validation(mini_repo):
    """C02-P2: a node id reused by a second unit fails canonical validation.

    Before C02 the same state passed preflight and failed later inside the
    Atlas projection, after the reviewed apply had already committed.
    """
    from learning_os.derive.validation import validate

    add_curriculum(mini_repo)
    unit_l01 = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    data = yaml.safe_load(unit_l01.read_text(encoding="utf-8"))
    data["knowledge_map"] = {
        "summary": "s",
        "nodes": [{"id": "knowledge-shared-id", "title": "A", "summary": "First"}],
    }
    unit_l01.write_text(yaml.safe_dump(data), encoding="utf-8")
    _add_second_unit(mini_repo, {
        "summary": "s2",
        "nodes": [{"id": "knowledge-shared-id", "title": "B", "summary": "Second"}],
    })

    issues = [issue for issue in validate(load_repo(mini_repo), online=False)
              if issue.code == "KNOWLEDGE-NODE-DUP"]
    assert len(issues) == 1
    assert issues[0].severity == "E"
    assert "unit-demo-l01" in issues[0].message
    assert "unit-demo-l02" in issues[0].message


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

    # Strict prerequisite direction flips endpoints; a legacy builds-on is semantic now.
    prereq_e = mod_edges["los-rel-concept-b--builds-on--concept-a"]
    assert (prereq_e["fromNode"], prereq_e["toNode"]) == ("los-concept-concept-b", "los-concept-concept-a")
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


def test_real_atlas_projection_matches_independent_population_oracle(real_repo, real_generated):
    """C02a / P7B: the checked-in projection matches an independent oracle built from raw repository data.

    The oracle never calls the projection builder or reads output Canvases to infer expected sets:
    board populations, scoped concept sets, domain memberships (topics, hints, note buckets,
    and thematic-group overlap), internal/external relation direction, external-neighbour ranking/cap(12)/overflow,
    knowledge-map prerequisites and concept mappings, parent/child catalog identities, and object/endpoint
    uniqueness are all recomputed directly from canonical records and verified against published templates.
    """
    import re

    from learning_os.derive.projection.atlas import (
        ATLAS_COLLECTION_DOMAIN,
        ATLAS_DOMAINS,
        DOMAIN_ALIASES,
        THEMATIC_GROUP_DOMAINS,
    )
    from learning_os.derive.projection.concepts import PREREQ_TYPES
    from learning_os.domain.vocabulary import DOMAIN_ID_RE, RESERVED_DOMAIN_IDS
    from learning_os.store.practice import checked_practice_by_note, relation_evidence_state

    manifest = json.loads(real_generated["manifest.json"])
    boards = manifest["atlas_boards"]
    by_scope = {(entry["kind"], entry["id"]): entry for entry in boards}
    assert len(by_scope) == len(boards), "catalog identities must be unique"

    active = {cid for cid, rec in real_repo.concepts.items() if not rec.get("deprecated")}
    deprecated = set(real_repo.concepts) - active
    known_concepts = set(real_repo.concepts)

    def oracle_resolve_domain(raw: object) -> str | None:
        if not isinstance(raw, str) or not raw or raw in RESERVED_DOMAIN_IDS:
            return None
        if not DOMAIN_ID_RE.fullmatch(raw):
            return None
        return DOMAIN_ALIASES.get(raw, raw)

    # 1. Independently derive unit, module, semester, exam, and domain concept populations from raw records.
    expected_unit_concepts: dict[str, set[str]] = {}
    expected_module_concepts: dict[str, set[str]] = {}
    for sm in real_repo.study_maps.values():
        mid, uid = sm.module_id, sm.data.get("unit_id")
        if mid not in real_repo.modules or not isinstance(uid, str) or not uid:
            continue
        points = (real_repo.units[uid].data.get("knowledge_map") or {}).get("nodes") or () if uid in real_repo.units else ()
        for stage in sm.data.get("stages") or ():
            # Once somebody has looked at it, the stable lecture point owns the step's topics.
            key = stage.get("knowledge_node_id")
            node = None
            if isinstance(key, str) and key.strip():
                hits = [p for p in points if isinstance(p, dict) and p.get("id") == key]
                node = hits[0] if len(hits) == 1 else None
            else:
                stage_id = str(stage.get("id") or "")
                if stage_id.startswith("stage-"):
                    inferred = "knowledge-" + stage_id[len("stage-"):]
                    hits = [p for p in points if isinstance(p, dict) and p.get("id") == inferred]
                    node = hits[0] if len(hits) == 1 else None
            owned = node.get("concept_ids") if node is not None and isinstance(node.get("concept_ids"), list) else None
            for cid in (stage.get("concepts") or ()) if owned is None else owned:
                if isinstance(cid, str) and cid in known_concepts:
                    expected_module_concepts.setdefault(mid, set()).add(cid)
                    expected_unit_concepts.setdefault(uid, set()).add(cid)
    for uid, unit in real_repo.units.items():
        mid = unit.module_id
        if mid not in real_repo.modules:
            continue
        for node in (unit.data.get("knowledge_map") or {}).get("nodes") or ():
            if not isinstance(node, dict) or not node.get("id"):
                continue
            for cid in node.get("concept_ids") or ():
                if isinstance(cid, str) and cid in known_concepts:
                    expected_module_concepts.setdefault(mid, set()).add(cid)
                    expected_unit_concepts.setdefault(uid, set()).add(cid)

    notes_root = (real_repo.root / "knowledge/notes").resolve()

    def oracle_note_bucket(note) -> str:
        try:
            parts = note.path.resolve().relative_to(notes_root).parts
        except ValueError:
            return "cross-domain"
        if len(parts) < 2:
            return "cross-domain"
        return oracle_resolve_domain(parts[0]) or "cross-domain"

    all_note_buckets: set[str] = set()
    note_buckets_by_cid: dict[str, set[str]] = {}
    for note in real_repo.notes.values():
        bucket = oracle_note_bucket(note)
        all_note_buckets.add(bucket)
        for cid in note.meta.get("concepts") or ():
            if cid in active:
                note_buckets_by_cid.setdefault(cid, set()).add(bucket)

    module_domains_by_cid: dict[str, set[str]] = {}
    for mid, cids in expected_module_concepts.items():
        module = real_repo.modules.get(mid, {})
        mod_domains = {
            dom
            for gid in (module.get("thematic_group_ids") or ())
            for dom in THEMATIC_GROUP_DOMAINS.get(str(gid), ())
        }
        for cid in cids:
            if cid in active and mod_domains:
                module_domains_by_cid.setdefault(cid, set()).update(mod_domains)

    expected_domains: dict[str, set[str]] = {}
    hint_domains: set[str] = set()
    for cid in active:
        rec = real_repo.concepts[cid]
        doms: set[str] = set()
        for raw_tid in (rec.get("topics") or ()):
            if not isinstance(raw_tid, str) or not raw_tid.strip():
                continue
            topic = real_repo.topics.get(raw_tid.strip())
            gid = topic.get("domain") if isinstance(topic, dict) else None
            if isinstance(gid, str) and gid in real_repo.thematic_groups:
                for raw_dom in THEMATIC_GROUP_DOMAINS.get(gid, ()):
                    if (resolved := oracle_resolve_domain(raw_dom)) is not None:
                        doms.add(resolved)
        doms |= {
            resolved
            for raw in (rec.get("domain_hints") or ())
            if (resolved := oracle_resolve_domain(raw)) is not None
        }
        doms |= note_buckets_by_cid.get(cid, set())
        doms |= module_domains_by_cid.get(cid, set())
        if not doms:
            doms = {"ungrouped"}
        for dom in doms:
            expected_domains.setdefault(dom, set()).add(cid)
            if dom != "ungrouped":
                hint_domains.add(dom)

    shelf_domains = {
        ATLAS_COLLECTION_DOMAIN.get(col_id, "cross-domain")
        for col_id in real_repo.collections
    }
    expected_published_domains = list(ATLAS_DOMAINS)
    for extra in sorted(
        resolved
        for raw in (*all_note_buckets, *shelf_domains, *hint_domains)
        if (resolved := oracle_resolve_domain(raw)) is not None
    ):
        if extra not in expected_published_domains:
            expected_published_domains.append(extra)
    if expected_domains.get("ungrouped"):
        expected_published_domains.append("ungrouped")

    practice_by_note = checked_practice_by_note(real_repo)
    practice_note_concepts: dict[str, set[str]] = {}
    for nid, items in practice_by_note.items():
        for item in items:
            if item.row is not None:
                practice_note_concepts.setdefault(nid, set()).update(item.row["concept_ids"])

    exam_note_ids = {nid for nid, note in real_repo.notes.items()
                     if note.meta.get("role") == "mock-exam"}
    semester_ids = {
        f"{pid}--{semester.get('id')}"
        for pid, program in real_repo.programs.items()
        for semester in program.data.get("semesters") or []
        if semester.get("id")
    }

    kind_counts: dict[str, int] = {}
    for entry in boards:
        kind_counts[entry["kind"]] = kind_counts.get(entry["kind"], 0) + 1
    assert kind_counts["global"] == 1
    assert kind_counts["domain"] == len(expected_published_domains)
    assert kind_counts["module"] == len(real_repo.modules)
    assert kind_counts["lecture"] == len(real_repo.units)
    assert kind_counts["semester"] == len(semester_ids)
    assert kind_counts["exam"] == len(exam_note_ids)
    expected_board_total = (
        1 + len(expected_published_domains) + len(semester_ids)
        + len(real_repo.modules) + len(real_repo.units) + len(exam_note_ids)
    )
    assert len(boards) == expected_board_total

    # 2. Template path, digest and working path agree with the published bytes.
    for entry in boards:
        suffix = f"{entry['kind']}/{entry['id']}.canvas"
        assert entry["template_path"] == f"generated/atlas/templates/{suffix}"
        assert entry["working_path"] == f"boards/atlas/{suffix}"
        text = real_generated[f"atlas/templates/{suffix}"]
        assert entry["sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest(), suffix

    # 3. Parent/child catalog identities and parent scope file cards.
    assert by_scope[("global", "atlas")]["parent_kind"] is None
    assert by_scope[("global", "atlas")]["parent_id"] is None
    for dom in expected_published_domains:
        assert (by_scope[("domain", dom)]["parent_kind"], by_scope[("domain", dom)]["parent_id"]) == ("global", "atlas")
    for sid in semester_ids:
        assert (by_scope[("semester", sid)]["parent_kind"], by_scope[("semester", sid)]["parent_id"]) == (None, None)
    for mid, module in real_repo.modules.items():
        expected_sem = f"{module['area_id']}--semester-{module['semester']}" \
            if module.get("area_id") and module.get("semester") else None
        entry = by_scope[("module", mid)]
        if expected_sem in semester_ids:
            assert (entry["parent_kind"], entry["parent_id"]) == ("semester", expected_sem)
        else:
            assert entry["parent_kind"] is None and entry["parent_id"] is None
    for uid, unit in real_repo.units.items():
        entry = by_scope[("lecture", uid)]
        assert (entry["parent_kind"], entry["parent_id"]) == ("module", unit.module_id)
    exam_modules: dict[str, set[str]] = {}
    for unit in real_repo.units.values():
        exam_id = (unit.data.get("artifacts") or {}).get("mock_exam")
        if exam_id and unit.module_id in real_repo.modules:
            exam_modules.setdefault(exam_id, set()).add(unit.module_id)
    for nid in exam_note_ids:
        parents = exam_modules.get(nid, set())
        expected_mod = next(iter(parents)) if len(parents) == 1 else None
        entry = by_scope[("exam", nid)]
        assert (entry["parent_kind"], entry["parent_id"]) == (
            ("module", expected_mod) if expected_mod is not None else (None, None)
        )
    for entry in boards:
        if entry["parent_kind"] is not None:
            assert (entry["parent_kind"], entry["parent_id"]) in by_scope, entry["id"]

    def canvas(entry):
        return json.loads(real_generated[f"atlas/templates/{entry['kind']}/{entry['id']}.canvas"])

    def concept_nodes(board):
        return {node["id"].removeprefix("los-concept-")
                for node in board["nodes"]
                if node["id"].startswith("los-concept-")
                and not node["id"].startswith("los-concept-knowledge-")}

    def external_nodes(board):
        return {node["id"].removeprefix("los-external-")
                for node in board["nodes"]
                if node["id"].startswith("los-external-")
                and not node["id"].startswith("los-external-overflow--")}

    # Verify child scope cards on every parent board.
    expected_children: dict[tuple[str, str], set[str]] = {}
    for entry in boards:
        if entry["parent_kind"] is not None and entry["parent_id"] is not None:
            expected_children.setdefault((entry["parent_kind"], entry["parent_id"]), set()).add(
                f"los-scope-{entry['kind']}--{entry['id']}"
            )
    for entry in boards:
        board = canvas(entry)
        actual_scope_cards = {n["id"] for n in board["nodes"] if n["id"].startswith("los-scope-")}
        assert actual_scope_cards == expected_children.get((entry["kind"], entry["id"]), set()), entry["id"]

    # 4. Global completeness, deprecated exclusion, and exact scoped concept populations.
    global_board = canvas(by_scope[("global", "atlas")])
    assert concept_nodes(global_board) == active
    assert by_scope[("global", "atlas")]["concept_count"] == len(active)
    for entry in boards:
        b = canvas(entry)
        assert not concept_nodes(b) & deprecated, entry["id"]
        assert not external_nodes(b) & deprecated, entry["id"]

    for dom in expected_published_domains:
        entry = by_scope[("domain", dom)]
        exp = expected_domains.get(dom, set())
        assert concept_nodes(canvas(entry)) == exp, dom
        assert entry["concept_count"] == len(exp), dom

    for mid in real_repo.modules:
        entry = by_scope[("module", mid)]
        exp = expected_module_concepts.get(mid, set()) & known_concepts
        assert concept_nodes(canvas(entry)) == exp, mid
        assert entry["concept_count"] == len(exp), mid

    for uid in real_repo.units:
        entry = by_scope[("lecture", uid)]
        exp = expected_unit_concepts.get(uid, set()) & known_concepts
        assert concept_nodes(canvas(entry)) == exp, uid
        assert entry["concept_count"] == len(exp), uid

    for sid in semester_ids:
        entry = by_scope[("semester", sid)]
        exp = {
            cid
            for mid, cids in expected_module_concepts.items()
            if real_repo.modules.get(mid, {}).get("area_id")
            and real_repo.modules.get(mid, {}).get("semester")
            and f"{real_repo.modules[mid]['area_id']}--semester-{real_repo.modules[mid]['semester']}" == sid
            for cid in cids
        } & known_concepts
        assert concept_nodes(canvas(entry)) == exp, sid
        assert entry["concept_count"] == len(exp), sid

    for nid in exam_note_ids:
        entry = by_scope[("exam", nid)]
        note = real_repo.notes[nid]
        exp = (set(note.meta.get("concepts") or ()) | practice_note_concepts.get(nid, set())) & known_concepts
        assert concept_nodes(canvas(entry)) == exp, nid
        assert entry["concept_count"] == len(exp), nid

    # 5. Knowledge map: lecture nodes, unit groups, module & semester unions, builds-on and maps-to edges.
    units_by_module: dict[str, set[str]] = {}
    units_by_semester: dict[str, set[str]] = {}
    all_knowledge: set[str] = set()
    unit_prereqs: dict[str, set[tuple[str, str]]] = {}
    unit_mappings: dict[str, set[tuple[str, str]]] = {}
    for uid, unit in real_repo.units.items():
        raw_nodes = [
            n for n in ((unit.data.get("knowledge_map") or {}).get("nodes") or ())
            if isinstance(n, dict) and n.get("id")
        ]
        node_ids = {str(n["id"]) for n in raw_nodes}
        assert all(nid.startswith("knowledge-") for nid in node_ids), uid
        assert not (all_knowledge & node_ids), f"duplicate global knowledge node id in {uid}"
        all_knowledge |= node_ids
        units_by_module.setdefault(unit.module_id, set()).update(node_ids)
        mod = real_repo.modules.get(unit.module_id, {})
        sem_key = f"{mod['area_id']}--semester-{mod['semester']}" \
            if mod.get("area_id") and mod.get("semester") else None
        if sem_key in semester_ids:
            units_by_semester.setdefault(sem_key, set()).update(node_ids)

        prereqs = {
            (str(n["id"]), str(base))
            for n in raw_nodes
            for base in (n.get("builds_on") or ())
            if str(base) in node_ids
        }
        mappings = {
            (str(n["id"]), str(cid))
            for n in raw_nodes
            for cid in (n.get("concept_ids") or ())
        }
        unit_prereqs[uid] = prereqs
        unit_mappings[uid] = mappings

        lecture = canvas(by_scope[("lecture", uid)])
        lecture_node_ids = {n["id"] for n in lecture["nodes"]}
        lecture_knowledge = {nid.removeprefix("los-concept-") for nid in lecture_node_ids
                             if nid.startswith("los-concept-knowledge-")}
        assert lecture_knowledge == node_ids, uid
        if node_ids:
            assert f"los-group-{uid}" in lecture_node_ids, uid
        else:
            assert f"los-group-{uid}" not in lecture_node_ids, uid
        if not (expected_unit_concepts.get(uid, set()) & known_concepts):
            assert "los-group-empty" in lecture_node_ids, uid

    for mid in real_repo.modules:
        module_knowledge = {node["id"].removeprefix("los-concept-")
                            for node in canvas(by_scope[("module", mid)])["nodes"]
                            if node["id"].startswith("los-concept-knowledge-")}
        assert module_knowledge == units_by_module.get(mid, set()), mid
    for sid in semester_ids:
        sem_knowledge = {node["id"].removeprefix("los-concept-")
                         for node in canvas(by_scope[("semester", sid)])["nodes"]
                         if node["id"].startswith("los-concept-knowledge-")}
        assert sem_knowledge == units_by_semester.get(sid, set()), sid
    assert len(all_knowledge) >= 438

    # 6. Active relations, evidence precedence, internal/external relation direction, external ranking & overflow.
    active_relations = [
        rel for rel in real_repo.relations
        if rel.get("status", "active") == "active"
    ]
    live_relations = {(rel["from"], rel["type"], rel["to"]): rel for rel in active_relations}
    rel_ev_state = {
        (rel["from"], rel["type"], rel["to"]): relation_evidence_state(real_repo, rel)
        for rel in active_relations
    }

    for entry in boards:
        board = canvas(entry)
        ids = [obj["id"] for obj in board["nodes"] + board["edges"]]
        assert len(ids) == len(set(ids)), entry["id"]
        node_ids = {node["id"] for node in board["nodes"]}
        by_id = {node["id"]: node for node in board["nodes"]}
        scoped_concepts = concept_nodes(board)

        # Verify internal relation count, external neighbour ranking & overflow card.
        exp_internal = [
            rel for rel in active_relations
            if rel["from"] in scoped_concepts and rel["to"] in scoped_concepts
        ]
        assert entry["relation_count"] == len(exp_internal), entry["id"]

        if entry["kind"] in {"domain", "semester", "module"}:
            boundary: dict[str, list[dict]] = {}
            has_strict: dict[str, bool] = {}
            for rel in active_relations:
                a, b = rel["from"], rel["to"]
                a_in, b_in = a in scoped_concepts, b in scoped_concepts
                if a_in != b_in:
                    ext_cid = b if a_in else a
                    if ext_cid in active:
                        boundary.setdefault(ext_cid, []).append(rel)
                        if rel["type"] in PREREQ_TYPES:
                            has_strict[ext_cid] = True
            ranked_ext = sorted(
                boundary,
                key=lambda ecid: (0 if has_strict.get(ecid) else 1, -len(boundary[ecid]), ecid),
            )
            exp_ext_included = set(ranked_ext[:12])
            exp_ext_omitted = ranked_ext[12:]
            assert external_nodes(board) == exp_ext_included, entry["id"]
            overflow_id = f"los-external-overflow--{entry['kind']}--{entry['id']}"
            if exp_ext_omitted:
                overflow_node = next(n for n in board["nodes"] if n["id"] == overflow_id)
                assert f"**+{len(exp_ext_omitted)} more external neighbours**" in overflow_node["text"]
            else:
                assert overflow_id not in node_ids
        else:
            assert external_nodes(board) == set(), entry["id"]
            assert not any(nid.startswith("los-external-overflow--") for nid in node_ids)

        # Evidence precedence check on every scoped concept card (`disputed > stale > missing > verified`).
        board_internal_by_cid: dict[str, list[str]] = {}
        for rel in exp_internal:
            st = rel_ev_state[(rel["from"], rel["type"], rel["to"])]
            board_internal_by_cid.setdefault(rel["from"], []).append(st)
            if rel["to"] != rel["from"]:
                board_internal_by_cid.setdefault(rel["to"], []).append(st)
        for node in board["nodes"]:
            if node["id"].startswith("los-concept-") and not node["id"].startswith("los-concept-knowledge-"):
                cid = node["id"].removeprefix("los-concept-")
                states = board_internal_by_cid.get(cid, [])
                expected_state = next(
                    (s for s in ("disputed", "stale", "missing", "verified") if s in states),
                    "missing",
                )
                assert f"Evidence: {expected_state} ·" in node["text"], (entry["id"], cid)

        # Edge endpoints and relation direction (internal, external, knowledge builds-on & maps-to).
        in_scope_unit_ids = (
            [entry["id"]] if entry["kind"] == "lecture"
            else [u.id for u in real_repo.units.values() if u.module_id == entry["id"]] if entry["kind"] == "module"
            else [
                u.id for u in real_repo.units.values()
                if real_repo.modules.get(u.module_id, {}).get("area_id")
                and real_repo.modules.get(u.module_id, {}).get("semester")
                and f"{real_repo.modules[u.module_id]['area_id']}--semester-{real_repo.modules[u.module_id]['semester']}" == entry["id"]
            ] if entry["kind"] == "semester"
            else []
        )
        exp_kn_prereqs = {pair for uid in in_scope_unit_ids for pair in unit_prereqs.get(uid, set())}
        exp_kn_maps = {
            (kn, cid)
            for uid in in_scope_unit_ids
            for (kn, cid) in unit_mappings.get(uid, set())
            if cid in scoped_concepts
        }
        seen_kn_prereqs: set[tuple[str, str]] = set()
        seen_kn_maps: set[tuple[str, str]] = set()

        for edge in board["edges"]:
            assert edge["fromNode"] in node_ids and edge["toNode"] in node_ids, edge["id"]
            # Obsidian draws a board inside a board as a small preview, and that
            # preview stays empty as soon as one line does not say its sides.
            assert {edge.get("fromSide"), edge.get("toSide")} == {"left", "right"}, edge["id"]
            match = re.fullmatch(r"los-rel-(.+)--(.+)--(.+)", edge["id"])
            assert match, edge["id"]
            source, relation_type, target = match.groups()
            if source.startswith("knowledge-"):
                if relation_type == "maps-to":
                    assert edge["fromNode"] == f"los-concept-{source}"
                    assert edge["toNode"] == f"los-concept-{target}"
                    assert target in scoped_concepts
                    lecture_card, topic_card = by_id[edge["fromNode"]], by_id[edge["toNode"]]
                    assert topic_card["x"] + topic_card["width"] < lecture_card["x"], edge["id"]
                    assert (edge["fromSide"], edge["toSide"]) == ("left", "right"), edge["id"]
                    seen_kn_maps.add((source, target))
                    continue
                assert relation_type == "builds-on"
                assert edge["fromNode"] == f"los-concept-{target}"
                assert edge["toNode"] == f"los-concept-{source}"
                seen_kn_prereqs.add((source, target))
                continue
            live = live_relations.get((source, relation_type, target))
            assert live is not None, edge["id"]
            strict = relation_type in PREREQ_TYPES
            from_cid = target if strict else source
            to_cid = source if strict else target
            exp_from = f"los-concept-{from_cid}" if from_cid in scoped_concepts else f"los-external-{from_cid}"
            exp_to = f"los-concept-{to_cid}" if to_cid in scoped_concepts else f"los-external-{to_cid}"
            assert (edge["fromNode"], edge["toNode"]) == (exp_from, exp_to), edge["id"]

        assert seen_kn_prereqs == exp_kn_prereqs, entry["id"]
        assert seen_kn_maps == exp_kn_maps, entry["id"]


def test_prerequisite_types_literal_and_directional_retracted_oracle(mini_repo):
    """Pin literal ('requires',) and directional/retracted strict semantics (ADR-032).

    Never imports PREREQ_TYPES or PREREQUISITE_RELATIONS for its expected set, so
    corrupting either constant breaks this oracle independently of population checks.
    """
    from learning_os.derive import projection as proj_pkg
    from learning_os.derive.projection.canvas import build_concept_canvas
    from learning_os.derive.projection.concepts import PREREQ_TYPES as CONCEPTS_PREREQ_TYPES
    from learning_os.derive.projection.concepts import (
        build_backlinks_semantic,
        build_concept_map_body,
        build_dependency_report_body,
    )

    assert proj_pkg.PREREQ_TYPES == ("requires",)
    assert CONCEPTS_PREREQ_TYPES == ("requires",)

    repo = load_repo(mini_repo)
    repo.concepts["concept-c"] = {"id": "concept-c", "label": "Gamma"}
    repo.concepts["concept-d"] = {"id": "concept-d", "label": "Delta"}
    repo.concepts["concept-e"] = {"id": "concept-e", "label": "Epsilon"}
    for i in range(13):
        cid = f"concept-n-{i:02d}"
        repo.concepts[cid] = {"id": cid, "label": f"Neighbor {i:02d}"}

    repo.relations = [
        {"from": "concept-expected-value", "type": "requires", "to": "concept-variance", "status": "active"},
        {"from": "concept-c", "type": "builds-on", "to": "concept-expected-value", "status": "active"},
        {"from": "concept-d", "type": "derives", "to": "concept-expected-value", "status": "active"},
        {"from": "concept-e", "type": "contrasts-with", "to": "concept-expected-value", "status": "active"},
        {"from": "concept-expected-value", "type": "requires", "to": "concept-e", "status": "retracted"},
    ]
    # 13 external neighbors for concept-expected-value: n-12 uses strict 'requires', n-00..n-11 use 'applies-in'.
    for i in range(12):
        repo.relations.append({
            "from": "concept-expected-value",
            "type": "applies-in",
            "to": f"concept-n-{i:02d}",
            "status": "active",
        })
    repo.relations.append({
        "from": "concept-n-12",
        "type": "requires",
        "to": "concept-expected-value",
        "status": "active",
    })

    # Dependency report & concept map pin strict edges only and exclude retracted strict edges.
    dep_body = build_dependency_report_body(repo, build_backlinks_semantic(repo))
    assert "- **Expected value** (`concept-expected-value`)\n  - direct: `concept-variance`" in dep_body
    assert "`concept-c`" not in dep_body
    assert "`concept-d`" not in dep_body
    assert "`concept-e`" not in dep_body

    map_body = build_concept_map_body(repo)
    assert "-->" in map_body and "-.->" not in map_body
    assert "Epsilon" not in map_body and "Delta" not in map_body

    # Concept canvas flips endpoints for strict 'requires' only and drops retracted.
    canvas = build_concept_canvas(repo, "2026-12-22T00:00:00Z")
    canvas_edges = {e["id"]: e for e in canvas["edges"]}
    assert "concept-expected-value--requires--concept-e" not in canvas_edges
    req_e = canvas_edges["concept-expected-value--requires--concept-variance"]
    assert (req_e["fromNode"], req_e["toNode"], req_e["color"]) == ("concept-variance", "concept-expected-value", "1")
    bo_e = canvas_edges["concept-c--builds-on--concept-expected-value"]
    assert (bo_e["fromNode"], bo_e["toNode"], bo_e["color"]) == ("concept-c", "concept-expected-value", "2")
    der_e = canvas_edges["concept-d--derives--concept-expected-value"]
    assert (der_e["fromNode"], der_e["toNode"]) == ("concept-d", "concept-expected-value")
    sym_e = canvas_edges["concept-e--contrasts-with--concept-expected-value"]
    assert (sym_e["fromNode"], sym_e["toNode"]) == ("concept-e", "concept-expected-value")

    # Atlas boards: module board ranks strict external neighbor concept-n-12 ahead of lexicographic applies-in n-11.
    catalog, files = build_atlas_boards(repo, {
        "module_to_concepts": {"module-demo": ["concept-expected-value", "concept-variance", "concept-c", "concept-d", "concept-e"]},
        "unit_to_concepts": {},
    })
    mod_entry = next(e for e in catalog if e["kind"] == "module" and e["id"] == "module-demo")
    mod_board = json.loads(files[mod_entry["template_path"]])
    ext_ids = {n["id"].removeprefix("los-external-") for n in mod_board["nodes"] if n["id"].startswith("los-external-concept-")}
    assert "concept-n-12" in ext_ids
    assert "concept-n-11" not in ext_ids
    mod_edges = {e["id"]: e for e in mod_board["edges"]}
    assert "los-rel-concept-expected-value--requires--concept-e" not in mod_edges
    assert (mod_edges["los-rel-concept-expected-value--requires--concept-variance"]["fromNode"],
            mod_edges["los-rel-concept-expected-value--requires--concept-variance"]["toNode"]) == (
        "los-concept-concept-variance", "los-concept-concept-expected-value")
    assert (mod_edges["los-rel-concept-d--derives--concept-expected-value"]["fromNode"],
            mod_edges["los-rel-concept-d--derives--concept-expected-value"]["toNode"]) == (
        "los-concept-concept-d", "los-concept-concept-expected-value")


def _seed_topic_first_vocab(repo):
    """Populate closed thematic groups and topics needed by Track 3-II regression tests."""
    repo.thematic_groups.update({
        "thematic-group-mathematics": {"id": "thematic-group-mathematics", "title": "Mathematics", "order": 10},
        "thematic-group-machine-learning": {"id": "thematic-group-machine-learning", "title": "Machine Learning", "order": 30},
        "thematic-group-algorithms": {"id": "thematic-group-algorithms", "title": "Algorithms", "order": 60},
        "thematic-group-software": {"id": "thematic-group-software", "title": "Software", "order": 70},
    })
    repo.topics.update({
        "topic-probability": {
            "id": "topic-probability", "title": "Probability", "domain": "thematic-group-mathematics",
        },
        "topic-deep-learning": {
            "id": "topic-deep-learning", "title": "Deep Learning", "domain": "thematic-group-machine-learning",
        },
        "topic-algorithms-data-structures": {
            "id": "topic-algorithms-data-structures", "title": "Algorithms", "domain": "thematic-group-algorithms",
        },
        "topic-python-craft": {
            "id": "topic-python-craft", "title": "Python Craft", "domain": "thematic-group-software",
        },
    })
    return repo


def _board_concept_ids(canvas_json: str) -> set[str]:
    canvas = json.loads(canvas_json)
    return {
        n["id"].removeprefix("los-concept-")
        for n in canvas["nodes"]
        if n["id"].startswith("los-concept-") and not n["id"].startswith("los-concept-knowledge-")
    }


def _global_domain_of(global_canvas_json: str, cid: str) -> str:
    canvas = json.loads(global_canvas_json)
    nodes = {n["id"]: n for n in canvas["nodes"]}
    cards = [n for n in canvas["nodes"] if n["id"] == f"los-concept-{cid}"]
    assert len(cards) == 1, f"expected 1 global card for {cid}, got {len(cards)}"
    card = cards[0]
    cx, cy = card["x"] + card["width"] / 2, card["y"] + card["height"] / 2
    groups = [
        n["id"].removeprefix("los-group-domain-")
        for n in nodes.values()
        if n["type"] == "group" and n["id"].startswith("los-group-domain-")
        and n["x"] <= cx <= n["x"] + n["width"]
        and n["y"] <= cy <= n["y"] + n["height"]
    ]
    assert len(groups) == 1, f"expected 1 containing global domain group for {cid}, got {groups}"
    return groups[0]


def test_track3ii_1_multi_topic_concepts_appear_on_all_resolved_domain_boards(mini_repo):
    """Track 3-II (1): multi-topic concepts surface on every resolved domain board and once on Global."""
    repo = _seed_topic_first_vocab(load_repo(mini_repo))
    repo.concepts["concept-expected-value"]["topics"] = ["topic-probability", "topic-deep-learning"]
    repo.concepts["concept-variance"].pop("topics", None)

    catalog, files = build_atlas_boards(repo, {})
    entries = {(e["kind"], e["id"]): e for e in catalog}

    assert "concept-expected-value" in _board_concept_ids(files[entries[("domain", "mathematics")]["template_path"]])
    assert "concept-expected-value" in _board_concept_ids(files[entries[("domain", "machine-learning")]["template_path"]])
    assert "concept-expected-value" not in _board_concept_ids(files[entries[("domain", "algorithms")]["template_path"]])
    assert "concept-expected-value" not in _board_concept_ids(files[entries[("domain", "ungrouped")]["template_path"]])
    assert _global_domain_of(files[entries[("global", "atlas")]["template_path"]], "concept-expected-value") == "mathematics"


def test_track3ii_2_primary_topic_resolution_follows_topics0_via_registry_chain(mini_repo):
    """Track 3-II (2): reordering topics[0] moves Global placement without treating raw topic ids as domain slugs."""
    repo = _seed_topic_first_vocab(load_repo(mini_repo))
    repo.concepts["concept-expected-value"]["topics"] = ["topic-probability", "topic-deep-learning"]
    cat_a, files_a = build_atlas_boards(repo, {})
    ent_a = {(e["kind"], e["id"]): e for e in cat_a}
    assert _global_domain_of(files_a[ent_a[("global", "atlas")]["template_path"]], "concept-expected-value") == "mathematics"

    repo.concepts["concept-expected-value"]["topics"] = ["topic-deep-learning", "topic-probability"]
    cat_b, files_b = build_atlas_boards(repo, {})
    ent_b = {(e["kind"], e["id"]): e for e in cat_b}
    assert _global_domain_of(files_b[ent_b[("global", "atlas")]["template_path"]], "concept-expected-value") == "machine-learning"
    # Topic-slug groups are never emitted directly on Global or as domain boards.
    assert ("domain", "topic-probability") not in ent_b
    assert ("domain", "topic-deep-learning") not in ent_b
    # Overlapping domain memberships are order-independent.
    assert files_a[ent_a[("domain", "mathematics")]["template_path"]] == files_b[ent_b[("domain", "mathematics")]["template_path"]]
    assert files_a[ent_a[("domain", "machine-learning")]["template_path"]] == files_b[ent_b[("domain", "machine-learning")]["template_path"]]


def test_track3ii_3_optional_contextual_domain_hints_keep_union_and_fallback(mini_repo):
    """Track 3-II (3): contextual domain_hints add domain boards without overriding topics[0] Global layout."""
    repo = _seed_topic_first_vocab(load_repo(mini_repo))
    repo.concepts["concept-expected-value"]["topics"] = ["topic-probability"]
    repo.concepts["concept-expected-value"]["domain_hints"] = ["software", "medical-imaging"]
    repo.concepts["concept-variance"].pop("topics", None)
    repo.concepts["concept-variance"]["domain_hints"] = ["algorithms"]

    catalog, files = build_atlas_boards(repo, {})
    entries = {(e["kind"], e["id"]): e for e in catalog}
    global_path = entries[("global", "atlas")]["template_path"]
    assert _global_domain_of(files[global_path], "concept-expected-value") == "mathematics"
    assert _global_domain_of(files[global_path], "concept-variance") == "algorithms"
    assert "concept-expected-value" in _board_concept_ids(files[entries[("domain", "mathematics")]["template_path"]])
    assert "concept-expected-value" in _board_concept_ids(files[entries[("domain", "programming")]["template_path"]])
    assert "concept-expected-value" in _board_concept_ids(files[entries[("domain", "medical-imaging")]["template_path"]])
    assert "concept-variance" in _board_concept_ids(files[entries[("domain", "algorithms")]["template_path"]])


def test_track3ii_4_unassigned_and_malformed_topics_fall_back_consistently(mini_repo):
    """Track 3-II (4): missing/unmapped/malformed topic and group refs fall back cleanly with zero catalog drift."""
    from learning_os.derive.projection import generate_all

    repo = _seed_topic_first_vocab(load_repo(mini_repo))
    # Topic pointing to a non-existent thematic group, and topic pointing to a group unmapped in THEMATIC_GROUP_DOMAINS.
    repo.topics["topic-broken-group"] = {"id": "topic-broken-group", "title": "Broken", "domain": "missing-group"}
    repo.topics["topic-unmapped-group"] = {"id": "topic-unmapped-group", "title": "Maths Legacy", "domain": "group-maths"}

    # Whitespace + unknown topics before valid topic; primary topic[0] is whitespace-cleaned -> unmapped -> falls back to hint.
    repo.concepts["concept-expected-value"]["topics"] = ["   ", "topic-broken-group", "topic-unmapped-group"]
    repo.concepts["concept-expected-value"]["domain_hints"] = ["algorithms"]
    # Topic normalized via strip + dedup -> mathematics.
    repo.concepts["concept-variance"]["topics"] = [" ", " topic-probability ", "topic-probability"]
    repo.concepts["concept-variance"]["domain_hints"] = []
    # Unassigned concept with no hints/notes/modules -> ungrouped.
    repo.concepts["concept-orphan"] = {"id": "concept-orphan", "label": "Orphan"}

    outputs = generate_all(repo, generated_at="fallback-check")
    manifest = json.loads(outputs["manifest.json"])
    entries = {(e["kind"], e["id"]): e for e in manifest["atlas_boards"]}
    global_json = outputs["atlas/templates/global/atlas.canvas"]

    assert _global_domain_of(global_json, "concept-expected-value") == "algorithms"
    assert _global_domain_of(global_json, "concept-variance") == "mathematics"
    assert _global_domain_of(global_json, "concept-orphan") == "ungrouped"
    assert "concept-orphan" in _board_concept_ids(outputs["atlas/templates/domain/ungrouped.canvas"])
    assert "concept-expected-value" in _board_concept_ids(outputs["atlas/templates/domain/algorithms.canvas"])
    assert "concept-variance" in _board_concept_ids(outputs["atlas/templates/domain/mathematics.canvas"])

    manifest_domain_ids = [d["id"] for d in manifest["domains"]]
    board_domain_ids = [e["id"] for e in manifest["atlas_boards"] if e["kind"] == "domain" and e["id"] != "ungrouped"]
    assert sorted(manifest_domain_ids) == sorted(board_domain_ids)
    assert "missing-group" not in manifest_domain_ids
    assert "group-maths" not in manifest_domain_ids
    assert ("domain", "topic-broken-group") not in entries


def test_track3ii_5_note_and_module_affiliations_preserved_and_non_topic_scopes_unchanged(mini_repo, real_repo, real_manifest):
    """Track 3-II (5): S ∪ H ∪ N ∪ M preserves note/module boards and leaves semester/module/lecture/exam scopes untouched."""
    import copy

    from learning_os.derive.projection.atlas_boards import _build_context, _concept_domains
    from learning_os.domain.snapshot import Note

    (mini_repo / "knowledge/notes/systems").mkdir(parents=True, exist_ok=True)
    sys_note = mini_repo / "knowledge/notes/systems/note-sys.md"
    sys_note.write_text("# Sys\n", encoding="utf-8")

    repo = _seed_topic_first_vocab(load_repo(mini_repo))
    add_curriculum(mini_repo)
    repo = _seed_topic_first_vocab(load_repo(mini_repo))
    repo.notes = {
        "note-sys": Note("note-sys", sys_note, {"title": "Sys", "concepts": ["concept-expected-value"]}, ""),
    }
    repo.concepts["concept-expected-value"]["domain_hints"] = ["programming"]
    repo.modules["module-demo"]["thematic_group_ids"] = ["thematic-group-algorithms"]

    indexes = {
        "module_to_concepts": {"module-demo": ["concept-expected-value", "concept-variance"]},
        "unit_to_concepts": {"unit-demo-l01": ["concept-expected-value"]},
    }
    base_cat, base_files = build_atlas_boards(repo, indexes)

    repo.concepts["concept-expected-value"]["topics"] = ["topic-deep-learning"]
    ctx = _build_context(repo, indexes["module_to_concepts"])
    assert _concept_domains("concept-expected-value", repo.concepts["concept-expected-value"], ctx) == {
        "machine-learning", "programming", "systems", "algorithms",
    }
    top_cat, top_files = build_atlas_boards(repo, indexes)
    for entry in top_cat:
        if entry["kind"] in {"semester", "module", "lecture", "exam"}:
            assert top_files[entry["template_path"]] == base_files[entry["template_path"]], entry["id"]

    # On the real corpus, semester/program-bachelors--semester-wise-2026 has zero bytes affected by Track 3-II topics.
    real_no_topics = copy.copy(real_repo)
    real_no_topics.concepts = {
        cid: {k: v for k, v in rec.items() if k != "topics"}
        for cid, rec in real_repo.concepts.items()
    }
    real_idx = real_manifest["indexes"]
    with_topics_cat, with_topics_files = build_atlas_boards(real_repo, real_idx)
    without_topics_cat, without_topics_files = build_atlas_boards(real_no_topics, real_idx)
    with_entries = {(e["kind"], e["id"]): e for e in with_topics_cat}
    without_entries = {(e["kind"], e["id"]): e for e in without_topics_cat}
    target = ("semester", "program-bachelors--semester-wise-2026")
    assert target in with_entries
    assert with_entries[target] == without_entries[target]
    assert with_topics_files[with_entries[target]["template_path"]] == without_topics_files[without_entries[target]["template_path"]]


def test_track3ii_6_domain_catalog_completeness_across_manifest_markdown_and_boards(mini_repo, monkeypatch):
    """Track 3-II (6): future domains introduced only through concept.topics match across manifest, markdown, and boards."""
    from learning_os.derive.projection import atlas as atlas_mod
    from learning_os.derive.projection import generate_all

    repo = _seed_topic_first_vocab(load_repo(mini_repo))
    repo.thematic_groups["thematic-group-imaging"] = {
        "id": "thematic-group-imaging", "title": "Medical Imaging", "order": 90,
    }
    repo.topics["topic-tomography"] = {
        "id": "topic-tomography", "title": "Tomography", "domain": "thematic-group-imaging",
    }
    repo.topics["topic-dangling-group"] = {
        "id": "topic-dangling-group", "title": "Dangling", "domain": "thematic-group-nonexistent",
    }
    repo.concepts["concept-expected-value"]["topics"] = ["topic-tomography", "topic-dangling-group"]
    repo.concepts["concept-expected-value"]["domain_hints"] = []

    monkeypatch.setitem(atlas_mod.THEMATIC_GROUP_DOMAINS, "thematic-group-imaging", ("medical-imaging",))
    outputs = generate_all(repo, generated_at="catalog-completeness")
    manifest = json.loads(outputs["manifest.json"])

    manifest_ids = [row["id"] for row in manifest["domains"]]
    expected = [*atlas_mod.ATLAS_DOMAINS, "medical-imaging"]
    assert manifest_ids == expected

    atlas_headings = [
        line[3:] for line in outputs["domain-atlas.md"].splitlines()
        if line.startswith("## ")
        and line[3:] not in {"At a glance", "Not in this map — deliberately excluded strata"}
    ]
    assert atlas_headings == expected

    board_domains = [e["id"] for e in manifest["atlas_boards"] if e["kind"] == "domain" and e["id"] != "ungrouped"]
    assert sorted(board_domains) == sorted(expected)
    assert "concept-expected-value" in _board_concept_ids(outputs["atlas/templates/domain/medical-imaging.canvas"])


def test_track3ii_7_topic_first_templates_are_deterministic(mini_repo):
    """Track 3-II (7): templates, digests, and graph invariants are deterministic across dict insertion orders."""
    repo_a = _seed_topic_first_vocab(load_repo(mini_repo))
    repo_a.concepts["concept-expected-value"]["topics"] = ["topic-probability", "topic-deep-learning"]
    repo_a.concepts["concept-variance"]["topics"] = ["topic-deep-learning"]

    repo_b = _seed_topic_first_vocab(load_repo(mini_repo))
    repo_b.thematic_groups = dict(reversed(list(repo_b.thematic_groups.items())))
    repo_b.topics = dict(reversed(list(repo_b.topics.items())))
    repo_b.concepts = dict(reversed(list(repo_b.concepts.items())))
    repo_b.concepts["concept-expected-value"]["topics"] = [" topic-probability ", "topic-deep-learning", "topic-probability"]
    repo_b.concepts["concept-variance"]["topics"] = ["topic-deep-learning"]

    cat_a, files_a = build_atlas_boards(repo_a, {})
    cat_b, files_b = build_atlas_boards(repo_b, {})
    assert cat_a == cat_b
    assert files_a == files_b
    for entry in cat_a:
        canvas = json.loads(files_a[entry["template_path"]])
        assert entry["sha256"] == hashlib.sha256(files_a[entry["template_path"]].encode("utf-8")).hexdigest()
        ids = [obj["id"] for obj in canvas["nodes"] + canvas["edges"]]
        assert len(ids) == len(set(ids))
        node_ids = {n["id"] for n in canvas["nodes"]}
        assert all(e["fromNode"] in node_ids and e["toNode"] in node_ids for e in canvas["edges"])




def _course_board(mini_repo, areas: list[str]) -> dict:
    """The map of a course whose concepts have these main areas, one concept each."""
    repo = _seed_topic_first_vocab(load_repo(mini_repo))
    ids = [f"concept-boxed-{at:02d}" for at in range(len(areas))]
    for cid, area in zip(ids, areas, strict=True):
        repo.concepts[cid] = {"id": cid, "label": cid, **({"topics": [area, "topic-python-craft"]} if area else {})}
    repo.relations = [{"from": ids[1], "type": "requires", "to": ids[0], "status": "active"}]
    indexes = {"module_to_concepts": {"module-demo": ids}, "unit_to_concepts": {}}
    return json.loads(build_atlas_boards(repo, indexes)[1]["generated/atlas/templates/module/module-demo.canvas"])


def test_a_course_map_has_one_box_for_each_main_area(mini_repo):
    """Two courses' worth of topics in one heap shows nothing."""
    areas = ["topic-probability"] * 5 + ["topic-deep-learning"] * 4 + ["topic-python-craft"] * 2 + [""]
    canvas = _course_board(mini_repo, areas)
    boxes = {n["label"]: n for n in canvas["nodes"] if n["id"].startswith("los-group-area-")}
    cards = [n for n in canvas["nodes"] if n["id"].startswith("los-concept-concept-boxed-")]
    inside = {
        label: [n["id"] for n in cards if box["x"] <= n["x"] and n["x"] + n["width"] <= box["x"] + box["width"]
                and box["y"] <= n["y"] and n["y"] + n["height"] <= box["y"] + box["height"]]
        for label, box in boxes.items()
    }
    assert {label: len(found) for label, found in inside.items()} == {
        "Probability": 5, "Deep Learning": 4, "Used here, belongs elsewhere": 3}
    _assert_no_overlap(canvas["nodes"])
    # What must be known first still stands further left inside its box.
    at = {n["id"]: n["x"] for n in cards}
    assert at["los-concept-concept-boxed-00"] < at["los-concept-concept-boxed-01"]


def test_a_course_without_large_areas_keeps_its_picture(mini_repo):
    canvas = _course_board(mini_repo, ["topic-probability", "topic-probability", "topic-deep-learning", ""])
    assert not [n for n in canvas["nodes"] if n["id"].startswith("los-group-area-")]
    assert {n["x"] for n in canvas["nodes"] if n["id"].startswith("los-concept-concept-boxed-")} == {0, 520}
