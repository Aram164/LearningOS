#!/usr/bin/env python3
"""Scratch experiment: write before/after board templates for the three probe cases."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

tree = Path(sys.argv[1]).resolve()
out = Path(sys.argv[2]).resolve()
sys.path.insert(0, str(tree / "tools"))
sys.path.insert(0, "/Users/aramaljanadi/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-1/tools")
os.chdir(tree)
import learning_os  # noqa: E402

assert Path(learning_os.__file__).resolve().is_relative_to(tree / "tools"), learning_os.__file__
from learning_os.derive.projection import atlas as rules  # noqa: E402
from learning_os.derive.projection import atlas_boards as board  # noqa: E402
from learning_os.derive.projection import manifest as manifest_module  # noqa: E402
from learning_os.derive.projection.outputs import generate_all  # noqa: E402
from learning_os.store.loader import load_repo  # noqa: E402
from topic_first_policy import catalog_with_topics, policy  # noqa: E402

GENERATED_AT = "2026-12-21T12:00:00+01:00"
repo = load_repo(tree)
control = generate_all(repo, GENERATED_AT)
control_manifest = json.loads(control["manifest.json"])
ctx = board._build_context(repo, control_manifest["indexes"]["module_to_concepts"])
overlay_domains, overlay_group, _ = policy(repo)
catalog = catalog_with_topics(repo, rules.build_domain_catalog)

with patch.object(board, "_concept_domains", overlay_domains), \
        patch.object(board, "_global_layout_domain", overlay_group), \
        patch.object(rules, "build_domain_catalog", catalog), \
        patch.object(manifest_module, "build_domain_catalog", catalog):
    overlay = generate_all(repo, GENERATED_AT)

# The three cases of the probe, rebuilt from its source logic.
live = sorted(cid for cid, rec in repo.concepts.items() if not rec.get("deprecated"))
rows = {}
for cid in live:
    rec = repo.concepts[cid]
    ordered = board._resolved_concept_hints(rec)
    H = set(ordered)
    topics = rec.get("topics") or []
    groups = [repo.topics[t]["domain"] for t in topics]
    mapped = [rules.THEMATIC_GROUP_DOMAINS[g][0] for g in groups]
    S = set(mapped)
    N = ctx.note_buckets_by_cid.get(cid, set())
    M = ctx.module_domains_by_cid.get(cid, set())
    old = board._concept_domains(cid, rec, ctx)
    before_group = board._global_layout_domain(cid, rec, ctx)
    after_group = mapped[0] if mapped else board._global_layout_domain(cid, {}, ctx)
    rows[cid] = {
        "before": sorted(old),
        "replace": sorted((S | N | M) or {"ungrouped"}),
        "additive": sorted((H | S | N | M) or {"ungrouped"}),
        "layout_before": before_group,
        "primary_first": after_group,
    }


def build(mode, primary):
    def membership(cid, rec, ctx):
        return set(rows[cid][mode])

    def layout(cid, rec, ctx):
        return rows[cid]["primary_first" if primary else "layout_before"]

    with patch.object(board, "_concept_domains", membership), patch.object(board, "_global_layout_domain", layout):
        _, files = board.build_atlas_boards(repo, control_manifest["indexes"])
    return files


_, control_files = board.build_atlas_boards(repo, control_manifest["indexes"])
pairs = {}
for case, mode, primary in (
    ("replace_primary", "replace", True),
    ("add_keep_layout", "additive", False),
    ("keep_primary", "before", True),
):
    files = build(mode, primary)
    changed = sorted(k for k in files.keys() | control_files.keys() if files.get(k) != control_files.get(k))
    pairs[case] = {
        "changed": changed,
        "pairs": {k: [json.loads(control_files[k]), json.loads(files[k])] for k in changed
                  if k.endswith(".canvas") and k in files and k in control_files},
    }
out.write_text(json.dumps(pairs), encoding="utf-8")
print("wrote", out, {k: len(v["pairs"]) for k, v in pairs.items()})
