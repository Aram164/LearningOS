#!/usr/bin/env python3
"""Phase 1, Stage 1A-1: provenance census of every concept. Read-only.

    concept_provenance_census.py TREE OUTPUT_JSON

TREE is the Core worktree that is censused. Its own code is placed first on the
path, as pytest places it for a test file, and the script stops unless
`learning_os` was imported from TREE/tools. Nothing is written inside TREE.

The census is derived from the loaded repository and from what the code of TREE
builds in memory. Nothing is written inside TREE. Where TREE holds a published
generated/manifest.json on disk, the census also compares it leaf by leaf with
the one built in memory.

The script starts from board_probe.py of the first review and from the inventory
of Phase 0 (semantic-authorities.json, dependency-graph.json).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

#: The same moment that tools/diff_outputs.py of Phase 0 uses, so that both tools build the same outputs.
GENERATED_AT = "2026-12-21T12:00:00+01:00"
#: The rows of the Phase 0 inventory (PHASE-0/inventory/semantic-authorities.json) that this census reads out.
STARTING_POINTS = (
    ("T1-2", "A concept's ordered topics and which of them is primary", "records_knowledge.py:182-193, grouping.py:64"),
    ("T1-3", "domain_hints: optional, authored contextual metadata", "atlas_boards.py:234, records_knowledge.py:176"),
    ("T1-4", "Which domain boards a concept belongs to, and its group on the global board",
     "atlas_boards.py:246, atlas_boards.py:254"),
    ("T1-5", "Curriculum membership of a concept and its reverse indexes", "projection/atlas.py:106, indexes.py:14"),
    ("T2-2", "build_atlas_boards, and the orchestration that calls it more than once", "atlas_boards.py:963"),
)
CURRICULUM_INDEXES = ("source_to_modules", "module_to_concepts", "concept_to_modules",
                      "concept_to_units", "unit_to_concepts")
VALIDATION_CODES = ("REF-TOPIC", "REF-TOPIC-DOMAIN", "CONCEPT-DOMAIN-HINT")
#: The figures that PHASE-1-HANDOFF.md, step 1A-1, names, and where boards.json
#: of the first review holds each one.
PLAN_FIGURES = (
    ("live concepts", "concepts_live", 162, lambda b: b["live"]),
    ("memberships", "memberships", 277, lambda b: b["memberships"]),
    ("baseline pairs", "baseline_pairs", 355, lambda b: b["baseline_pairs"]),
    ("scopes", "baseline_scopes", 147, lambda b: b["baseline_scopes"]),
    ("generated board files", "baseline_files", 309, lambda b: b["baseline_files"]),
    ("hinted concepts", "concepts_hinted", 80, lambda b: b["live"] - b["hint_comparison"]["no_hint"]),
    ("concepts without a hint", "concepts_unhinted", 82, lambda b: b["hint_comparison"]["no_hint"]),
)

tree, output = (Path(argument).resolve() for argument in sys.argv[1:3])
os.chdir(tree)
sys.path.insert(0, str(tree / "tools"))
import learning_os  # noqa: E402

assert Path(learning_os.__file__).resolve().is_relative_to(tree / "tools"), (
    f"learning_os was imported from {learning_os.__file__}, not from {tree / 'tools'}")
from learning_os.derive.projection import atlas as rules  # noqa: E402
from learning_os.derive.projection import atlas_boards as board  # noqa: E402
from learning_os.derive.projection.outputs import generate_all  # noqa: E402
from learning_os.derive.projection.projection.atlas import build_module_concept_edges  # noqa: E402
from learning_os.derive.projection.projection.grouping import (  # noqa: E402
    ordered_thematic_group_ids, project_thematic_groups, project_topics)
from learning_os.derive.projection.projection.indexes import build_indexes  # noqa: E402
from learning_os.derive.projection.projection.records_knowledge import project_concepts, project_notes  # noqa: E402
from learning_os.derive.validation.core import Validator  # noqa: E402
from learning_os.store.loader import load_repo  # noqa: E402


def git(*arguments: str) -> str:
    return subprocess.check_output(["git", "--no-optional-locks", *arguments], text=True).strip()


def ordered_topics(record: dict) -> list[str]:
    """The order rule of records_knowledge.py:182-193, restated: stripped, first occurrence kept."""
    seen: set[str] = set()
    ordered = []
    for topic in record.get("topics") or []:
        if isinstance(topic, str) and topic.strip() and topic.strip() not in seen:
            seen.add(topic.strip())
            ordered.append(topic.strip())
    return ordered


run = {
    "root": str(tree),
    "revision": git("rev-parse", "HEAD"),
    "tree_status_porcelain": git("status", "--porcelain", "-uall"),
    "learning_os_package": str(Path(learning_os.__file__).resolve().parent),
    "working_directory": os.getcwd(),
    "python": sys.version.split()[0],
    "checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
repo = load_repo(tree)
assert not repo.parse_failures, repo.parse_failures


def leaves(value, path=""):
    """Flatten parsed JSON to ``{path: scalar}``."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from leaves(item, f"{path}/{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, f"{path}/[{index}]")
    else:
        yield path, value


#: Built in memory by the code of this tree. Nothing is written into the tree.
outputs = generate_all(repo, GENERATED_AT)  # keys are relative to generated/
raw = outputs["manifest.json"].encode("utf-8")
manifest = json.loads(raw)
generated = manifest["_generated"]
assert generated["source_revision"] == run["revision"] and not generated["source_dirty"]
published = tree / "generated/manifest.json"
published_comparison = {"published_manifest_on_disk": published.is_file()}
if published.is_file():
    built, on_disk = dict(leaves(manifest)), dict(leaves(json.loads(published.read_bytes())))
    published_comparison.update({
        "leaves_built": len(built), "leaves_on_disk": len(on_disk),
        "leaves_that_differ": sorted(path for path in built.keys() | on_disk.keys()
                                     if path not in built or path not in on_disk or built[path] != on_disk[path])[:40],
        "leaves_that_differ_count": sum(path not in built or path not in on_disk or built[path] != on_disk[path]
                                        for path in built.keys() | on_disk.keys()),
        "on_disk_source_revision": on_disk.get("/_generated/source_revision"),
    })

# The loader and the projection of this tree reproduce the committed manifest.
assert project_concepts(repo) == sorted((r for r in manifest["records"] if r["type"] == "concept"), key=lambda r: r["id"])
assert project_notes(repo) == sorted((r for r in manifest["records"] if r["type"] == "note"), key=lambda r: r["id"])
edges = build_module_concept_edges(modules=manifest["modules"], units=manifest["units"],
                                   stages=manifest["stages"], concepts=repo.concepts)
assert edges == manifest["module_concept_edges"]
indexes = build_indexes(repo, manifest["records"], modules_v2=manifest["modules"], units_v2=manifest["units"],
                        study_maps_v2=manifest["study_maps"], source_maps_v2=manifest["module_source_maps"],
                        unit_material_syntheses_v2=manifest["unit_material_syntheses"],
                        module_concept_edges=edges)
for key in CURRICULUM_INDEXES:
    assert indexes[key] == manifest["indexes"][key], key
catalog, files = board.build_atlas_boards(repo, indexes)
assert catalog == manifest["atlas_boards"]
assert project_topics(repo) == manifest["topics"] and project_thematic_groups(repo) == manifest["thematic_groups"]

wire = {row["id"]: row for row in project_concepts(repo)}
context = board._build_context(repo, indexes["module_to_concepts"])
notes_dir = repo.root / "knowledge" / "notes"
edges_by_concept: dict[str, list[dict]] = {}
for edge in edges:
    edges_by_concept.setdefault(edge["concept_id"], []).append(edge)

records = []
for cid in sorted(repo.concepts):
    record = repo.concepts[cid]
    hints = board._resolved_concept_hints(record)
    note_buckets = sorted(context.note_buckets_by_cid.get(cid, ()))
    module_domains = sorted(context.module_domains_by_cid.get(cid, ()))
    topics = ordered_topics(record)
    groups = [{"topic": topic, "thematic_group": repo.topics.get(topic, {}).get("domain")} for topic in topics]
    replaced_by = record.get("replaced_by")
    origin = repo.concept_origins.get(cid)
    records.append({
        "identity": {
            "concept_id": cid, "label": record.get("label", ""),
            "origin": str(origin.relative_to(repo.root)) if origin else None,
            "deprecated": bool(record.get("deprecated")),
            "replaced_by": replaced_by,
        },
        "observed_board_reasons": {
            "domain_hints_raw": list(record.get("domain_hints") or []),
            "domain_hints_resolved": hints,
            "notes": [{"note_id": note.id, "note_domain_bucket": rules.note_domain_bucket(note.path, notes_dir)}
                      for note in context.notes_by_cid.get(cid, [])],
            "note_buckets": note_buckets,
            "module_concept_edges": [{
                "module_id": edge["module_id"],
                "evidence_kinds": sorted({str(item.get("kind")) for item in edge.get("evidence") or []}),
                "thematic_groups": ordered_thematic_group_ids(
                    repo, repo.modules.get(edge["module_id"], {}).get("thematic_group_ids") or []),
                "domains": sorted({domain for group in ordered_thematic_group_ids(
                    repo, repo.modules.get(edge["module_id"], {}).get("thematic_group_ids") or [])
                    for domain in rules.THEMATIC_GROUP_DOMAINS.get(group, ())}),
            } for edge in edges_by_concept.get(cid, [])],
            "module_domains": module_domains,
            "board_domains": sorted(board._concept_domains(cid, record, context)),
            "global_layout_group": board._global_layout_domain(cid, record, context),
        },
        "counterfactual_subject_reasons": {
            "topics": topics,
            "primary_topic": topics[0] if topics else None,
            "topic_groups": groups,
            "projected_domains_per_topic": [list(rules.THEMATIC_GROUP_DOMAINS.get(group["thematic_group"], ()))
                                            for group in groups],
            "subject_domains": sorted({domain for group in groups
                                       for domain in rules.THEMATIC_GROUP_DOMAINS.get(group["thematic_group"], ())}),
        },
        "fallback": {
            "observed_reasons_empty": not hints and not note_buckets and not module_domains,
            "board_membership_is_ungrouped": sorted(board._concept_domains(cid, record, context)) == ["ungrouped"],
        },
        "wire": {
            "domain_hints": wire[cid].get("domain_hints"),
            "topics": wire[cid].get("topics"),
            "differs_from_layout_hints": wire[cid].get("domain_hints", []) != hints,
        },
        "states": {
            "deprecated": bool(record.get("deprecated")),
            "missing_reference": bool(replaced_by and replaced_by not in repo.concepts) or any(
                topic not in repo.topics or repo.topics[topic].get("domain") not in rules.THEMATIC_GROUP_DOMAINS
                for topic in topics),
            "unassigned": not record.get("deprecated") and not topics,
            "ungrouped": sorted(board._concept_domains(cid, record, context)) == ["ungrouped"],
            "cross_domain": board._global_layout_domain(cid, record, context) == "cross-domain",
            "on_cross_domain_board": "cross-domain" in board._concept_domains(cid, record, context),
        },
    })

live = [row for row in records if not row["identity"]["deprecated"]]
states = {name: sum(row["states"][name] for row in records) for name in records[0]["states"]}
figures = {
    "concepts_total": len(records),
    "concepts_live": len(live),
    "concepts_deprecated": len(records) - len(live),
    "concepts_assigned": sum(bool(row["counterfactual_subject_reasons"]["topics"]) for row in live),
    "concepts_hinted": sum(bool(row["observed_board_reasons"]["domain_hints_resolved"]) for row in live),
    "concepts_unhinted": sum(not row["observed_board_reasons"]["domain_hints_resolved"] for row in live),
    "memberships": sum(len(row["counterfactual_subject_reasons"]["topics"]) for row in live),
    "used_topics": len({topic for row in live for topic in row["counterfactual_subject_reasons"]["topics"]}),
    "topic_vocabulary": len(repo.topics),
    "thematic_groups": len(repo.thematic_groups),
    "baseline_pairs": sum(len(row["observed_board_reasons"]["board_domains"]) for row in live),
    "baseline_scopes": len(catalog),
    "baseline_files": len(files),
    "module_concept_edges": len(edges),
    "hint_comparison": dict(sorted(Counter(
        "no_hint" if not row["observed_board_reasons"]["domain_hints_resolved"]
        else "equal" if set(row["observed_board_reasons"]["domain_hints_resolved"]) == set(row["counterfactual_subject_reasons"]["subject_domains"])
        else "hint_subset" if set(row["observed_board_reasons"]["domain_hints_resolved"]) < set(row["counterfactual_subject_reasons"]["subject_domains"])
        else "subject_subset" if set(row["counterfactual_subject_reasons"]["subject_domains"]) < set(row["observed_board_reasons"]["domain_hints_resolved"])
        else "overlap" if set(row["observed_board_reasons"]["domain_hints_resolved"]) & set(row["counterfactual_subject_reasons"]["subject_domains"])
        else "disjoint" for row in live).items())),
    "states": states,
    "wire_hints_differ_from_layout_hints": sum(row["wire"]["differs_from_layout_hints"] for row in records),
    "unmapped_topics": sum(not projected for row in records for projected in row["counterfactual_subject_reasons"]["projected_domains_per_topic"]),
}
boards = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8")) if len(sys.argv) > 3 else {}
checks = []
for name, key, expected, read_boards in PLAN_FIGURES:
    in_boards = read_boards(boards) if boards else None
    checks.append({"figure": name, "expected": expected, "census": figures[key], "boards_json": in_boards,
                   "matches": figures[key] == expected and in_boards in (None, expected)})

validator = Validator(repo)
validator.check_references()
validator.check_registries()
codes = Counter(issue.code for issue in validator.issues)
validation = {
    "codes_checked": {code: codes.get(code, 0) for code in VALIDATION_CODES},
    "issues_of_those_codes": [
        {"severity": issue.severity, "code": issue.code, "message": issue.message}
        for issue in validator.issues if issue.code in VALIDATION_CODES],
    "all_codes_of_the_two_checks": dict(sorted(codes.items())),
}

result = {"run": run, "starting_points": [
    {"row": row, "rule": rule, "read_at": where} for row, rule, where in STARTING_POINTS],
    "figures": figures, "figure_checks": checks,
          "reference_validation": validation, "concepts": records,
          "manifest": {"source_revision": generated["source_revision"], "snapshot_id": generated["snapshot_id"],
                       "sha256": hashlib.sha256(raw).hexdigest(), "outputs_built": len(outputs),
                       "generated_at": GENERATED_AT, **published_comparison}}
Path(output).write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
assert not git("status", "--porcelain", "-uall"), "the tree changed during the census"
print(json.dumps({key: result[key] for key in ("run", "figures", "figure_checks", "reference_validation")}, indent=1))
sys.exit(0 if all(check["matches"] for check in checks) else 1)
