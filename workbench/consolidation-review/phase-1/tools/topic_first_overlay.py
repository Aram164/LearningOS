#!/usr/bin/env python3
"""Phase 1, Stage 1B-1: the approved topic-first policy beside the rule of ADR-025. Read-only.

    topic_first_overlay.py TREE OUTPUT_JSON CHANGES_JSON

Every generated output is built twice in memory with the code of TREE. The
first build is the control: the code as it stands, which is the rule of ADR-025.
For the second build the two board functions and the catalog builder of two
modules are replaced by the approved policy. The policy is stated once, in
topic_first_policy.py beside this file, and that file says what it does.

Nothing is written inside TREE. The tool prints the figures that
PHASE-1-HANDOFF.md names for step 1B-1 and whether each one was found.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from unittest.mock import patch

#: The same moment that tools/diff_outputs.py of Phase 0 uses.
GENERATED_AT = "2026-12-21T12:00:00+01:00"
GLOBAL_BOARD = "atlas/templates/global/atlas.canvas"
KINDS_THAT_MUST_NOT_CHANGE = ("semester", "module", "lecture", "exam")
#: The figures of PHASE-1-HANDOFF.md, step 1B-1, as (name, key in the figures, expected).
PLAN_FIGURES = (
    ("live concepts represented", "global_cards", 162),
    ("duplicate global cards", "duplicate_global_cards", 0),
    ("canonical edits", "canonical_files_written", 0),
    ("lost domain-board memberships", "memberships_lost", 0),
    ("domain-board memberships added", "memberships_added", 14),
    ("domain boards that gain a membership", "domain_boards_gaining", 6),
    ("concepts without a hint that leave cross-domain", "unhinted_leaving_cross_domain", 50),
    ("changes of global group", "global_group_changes", 64),
    ("of them for hinted concepts", "global_group_changes_hinted", 13),
    ("of them for concepts without a hint", "global_group_changes_unhinted", 51),
    ("cards rescued from cross-domain", "cause_rescued_from_cross_domain", 50),
    ("cards that move between domains", "cause_between_domains", 14),
    ("cards that move because their group box moved only", "cause_box_shift_only", 42),
    ("cards that move by an internal reflow only", "cause_internal_reflow_only", 25),
    ("cards that move by both", "cause_both", 29),
    ("cards that do not move", "cause_unchanged", 2),
    ("board templates of other kinds that change", "templates_changed_of_other_kinds", 0),
    ("concept cards that change", "concept_cards_changed", 0),
    ("generated outputs other than the seven boards, the manifest and its identity file", "other_outputs_changed", 0),
    ("manifest values that change outside the board catalog", "manifest_leaves_outside_atlas_boards", 0),
    ("identity file values that change besides its digest of the manifest", "identity_leaves_besides_manifest_digest", 0),
)

tree, output, changes_path = (Path(argument).resolve() for argument in sys.argv[1:4])
os.chdir(tree)
sys.path.insert(0, str(tree / "tools"))
import learning_os  # noqa: E402

assert Path(learning_os.__file__).resolve().is_relative_to(tree / "tools"), (
    f"learning_os was imported from {learning_os.__file__}, not from {tree / 'tools'}")
from learning_os.derive.projection import atlas as rules  # noqa: E402
from learning_os.derive.projection import atlas_boards as board  # noqa: E402
from learning_os.derive.projection import manifest as manifest_module  # noqa: E402
from learning_os.derive.projection.outputs import generate_all  # noqa: E402
from learning_os.store.loader import load_repo  # noqa: E402

from topic_first_policy import catalog_with_topics, policy, subject_domains, topics_of  # noqa: E402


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


def git(*arguments: str) -> str:
    return subprocess.check_output(["git", "--no-optional-locks", *arguments], text=True).strip()


run = {
    "root": str(tree),
    "revision": git("rev-parse", "HEAD"),
    "tree_status_porcelain": git("status", "--porcelain", "-uall"),
    "learning_os_package": str(Path(learning_os.__file__).resolve().parent),
    "working_directory": os.getcwd(),
    "checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
repo = load_repo(tree)
assert not repo.parse_failures, repo.parse_failures
control = generate_all(repo, GENERATED_AT)
control_manifest = json.loads(control["manifest.json"])
context = board._build_context(repo, control_manifest["indexes"]["module_to_concepts"])
control_domains = board._concept_domains
control_group = board._global_layout_domain
overlay_domains, overlay_group, fallback_used = policy(repo)

live = [cid for cid, rec in repo.concepts.items() if not rec.get("deprecated")]
topic_domains = set().union(*(subject_domains(repo, repo.concepts[cid]) for cid in live))
catalog = catalog_with_topics(repo, rules.build_domain_catalog)

with patch.object(board, "_concept_domains", overlay_domains), \
        patch.object(board, "_global_layout_domain", overlay_group), \
        patch.object(rules, "build_domain_catalog", catalog), \
        patch.object(manifest_module, "build_domain_catalog", catalog):
    overlay = generate_all(repo, GENERATED_AT)
overlay_manifest = json.loads(overlay["manifest.json"])

added = sorted(set(overlay) - set(control))
removed = sorted(set(control) - set(overlay))
changed = sorted(name for name in set(control) & set(overlay) if control[name] != overlay[name])
left, right = dict(leaves(control_manifest)), dict(leaves(overlay_manifest))
manifest_leaves = sorted(path for path in left.keys() | right.keys() if left.get(path) != right.get(path))


def template(kind: str) -> str:
    return f"atlas/templates/{kind}/"


boards_changed = sorted(name.removeprefix(template("domain")).removesuffix(".canvas")
                        for name in changed if name.startswith(template("domain")))
changed_boards = {"domain": boards_changed,
                  **{kind: sorted(name for name in changed if name.startswith(template(kind)))
                     for kind in (*KINDS_THAT_MUST_NOT_CHANGE, "global")}}
#: The manifest and its identity file change with the catalog of the boards. They are reported on their own.
WITH_THE_CATALOG = ("manifest.json", "manifest.identity.json")
other_outputs_changed = sorted(name for name in changed if name not in WITH_THE_CATALOG and not any(
    name.startswith(template(kind)) for kind in ("domain", "global", *KINDS_THAT_MUST_NOT_CHANGE)))


def cards(text: str) -> dict[str, dict]:
    return {node["id"].removeprefix("los-concept-"): node for node in json.loads(text)["nodes"]
            if node["id"].startswith("los-concept-")}


def groups(text: str) -> dict[str, dict]:
    return {node["id"].removeprefix("los-group-domain-"): node for node in json.loads(text)["nodes"]
            if node["id"].startswith("los-group-domain-")}


before_cards, after_cards = cards(control[GLOBAL_BOARD]), cards(overlay[GLOBAL_BOARD])
before_groups, after_groups = groups(control[GLOBAL_BOARD]), groups(overlay[GLOBAL_BOARD])
rows = {}
for cid in sorted(live):
    record = repo.concepts[cid]
    before, after = control_domains(cid, record, context), overlay_domains(cid, record, context)
    group_before, group_after = control_group(cid, record, context), overlay_group(cid, record, context)
    old, new = before_cards.get(cid), after_cards.get(cid)
    if group_before != group_after:
        cause = ("rescued from cross-domain" if group_before == "cross-domain" else "between domains")
    elif old is None or new is None or (old["x"], old["y"]) == (new["x"], new["y"]):
        cause = "unchanged"
    else:
        box_old, box_new = before_groups[group_before], after_groups[group_before]
        shifted = (box_old["x"], box_old["y"]) != (box_new["x"], box_new["y"])
        reflowed = (old["x"] - box_old["x"], old["y"] - box_old["y"]) != (new["x"] - box_new["x"], new["y"] - box_new["y"])
        cause = {(True, True): "both", (True, False): "box shift only", (False, True): "internal reflow only"}[shifted, reflowed]
    rows[cid] = {
        "hinted": bool(board._resolved_concept_hints(record)),
        "primary_topic": topics_of(record)[0] if topics_of(record) else None,
        "membership_before": sorted(before), "membership_after": sorted(after),
        "domains_added": sorted(after - before), "domains_lost": sorted(before - after),
        "global_group_before": group_before, "global_group_after": group_after,
        "global_card_moved": old is not None and new is not None and (old["x"], old["y"]) != (new["x"], new["y"]),
        "layout_cause": cause,
    }

causes = Counter(row["layout_cause"] for row in rows.values())
gaining = Counter(domain for row in rows.values() for domain in row["domains_added"] if domain != "ungrouped")


def nodes_by_kind(text: str) -> Counter:
    return Counter("concept" if node["id"].startswith("los-concept-")
                   else "external" if node["id"].startswith("los-external-") else "other"
                   for node in json.loads(text)["nodes"])


per_board = {}
for domain in boards_changed:
    name = f"{template('domain')}{domain}.canvas"
    old, new = nodes_by_kind(control[name]), nodes_by_kind(overlay[name])
    per_board[domain] = {"concept_nodes_before": old["concept"], "concept_nodes_after": new["concept"],
                         "memberships_added": gaining[domain]}
a, b = control_manifest["atlas_boards"], overlay_manifest["atlas_boards"]
catalog_changes = sorted(f"{x['kind']}/{x['id']}" for x, y in zip(a, b, strict=True) if x != y)
board_index = {f"/atlas_boards/[{index}]": f"{entry['kind']}/{entry['id']}" for index, entry in enumerate(a)}
leaves_outside_atlas_boards = [path for path in manifest_leaves if not path.startswith("/atlas_boards/")]
figures = {
    "global_cards": len(after_cards),
    "duplicate_global_cards": sum(count - 1 for count in Counter(
        node["id"] for node in json.loads(overlay[GLOBAL_BOARD])["nodes"] if node["id"].startswith("los-concept-")).values()),
    "canonical_files_written": len(git("status", "--porcelain", "-uall")),
    "memberships_before": sum(len(row["membership_before"]) for row in rows.values()),
    "memberships_after": sum(len(row["membership_after"]) for row in rows.values()),
    "memberships_added": sum(len(row["domains_added"]) for row in rows.values()),
    "memberships_lost": sum(len(row["domains_lost"]) for row in rows.values()),
    "domain_boards_gaining": len(gaining),
    "memberships_added_per_domain_board": dict(sorted(gaining.items())),
    "unhinted_leaving_cross_domain": sum(row["global_group_before"] == "cross-domain" and not row["hinted"]
                                         and row["global_group_before"] != row["global_group_after"] for row in rows.values()),
    "hinted_leaving_cross_domain": sum(row["global_group_before"] == "cross-domain" and row["hinted"] for row in rows.values()),
    "global_group_changes": sum(row["global_group_before"] != row["global_group_after"] for row in rows.values()),
    "global_group_changes_hinted": sum(row["hinted"] and row["global_group_before"] != row["global_group_after"]
                                       for row in rows.values()),
    "global_group_changes_unhinted": sum(not row["hinted"] and row["global_group_before"] != row["global_group_after"]
                                         for row in rows.values()),
    "cards_that_move": sum(row["global_card_moved"] for row in rows.values()),
    "cause_rescued_from_cross_domain": causes["rescued from cross-domain"],
    "cause_between_domains": causes["between domains"],
    "cause_box_shift_only": causes["box shift only"],
    "cause_internal_reflow_only": causes["internal reflow only"],
    "cause_both": causes["both"],
    "cause_unchanged": causes["unchanged"],
    "templates_changed_of_other_kinds": sum(len(changed_boards[kind]) for kind in KINDS_THAT_MUST_NOT_CHANGE),
    "other_outputs_changed": len(other_outputs_changed),
    "fallback_used_for": len(fallback_used),
    "topic_domains_outside_the_catalog": sorted(topic_domains - {entry["id"] for entry in control_manifest["domains"]}),
    "outputs_built": len(control),
    "outputs_added": len(added), "outputs_removed": len(removed), "outputs_changed": len(changed),
    "concept_cards_changed": sum(name.startswith("atlas/cards/") for name in changed),
    "manifest_leaves_outside_atlas_boards": len(leaves_outside_atlas_boards),
    "manifest_and_identity_changed": sorted(name for name in WITH_THE_CATALOG if name in changed),
}
identity_leaves = sorted(path for path, value in leaves(json.loads(control["manifest.identity.json"]))
                         if value != dict(leaves(json.loads(overlay["manifest.identity.json"]))).get(path))
figures["identity_leaves_besides_manifest_digest"] = len([path for path in identity_leaves if path != "/manifest_sha256"])
checks = [{"figure": name, "expected": expected, "found": figures[key], "matches": figures[key] == expected}
          for name, key, expected in PLAN_FIGURES]
result = {
    "run": run,
    "figures": figures,
    "figure_checks": checks,
    "changed_outputs": {
        "domain_boards": changed_boards["domain"], "global_board": changed_boards["global"],
        **{kind: changed_boards[kind] for kind in KINDS_THAT_MUST_NOT_CHANGE},
        "with_the_board_catalog": sorted(name for name in WITH_THE_CATALOG if name in changed),
        "other": other_outputs_changed, "added": added, "removed": removed,
    },
    "unchanged": {
        "outputs": len(control) - len(changed),
        "concept_cards": sum(name.startswith("atlas/cards/") for name in control)
        - sum(name.startswith("atlas/cards/") for name in changed),
        "curriculum_reverse_indexes": all(not path.startswith("/indexes/") for path in manifest_leaves),
        "module_concept_edges": all(not path.startswith("/module_concept_edges") for path in manifest_leaves),
        "domain_catalog_of_the_manifest": not any(path.startswith("/domains") for path in manifest_leaves),
        "records": not any(path.startswith("/records") for path in manifest_leaves),
    },
    "manifest_leaves_changed": {"count": len(manifest_leaves),
                                "by_board": dict(sorted(Counter(board_index["/".join(path.split("/")[:3])] for path in manifest_leaves).items())),
                                "by_field": dict(sorted(Counter(path.rsplit("/", 1)[-1] for path in manifest_leaves).items()))},
    "catalog_entries_changed": catalog_changes,
    "identity_file_leaves_changed": identity_leaves,
    "per_domain_board": per_board,
    "global_groups_before": dict(sorted(Counter(row["global_group_before"] for row in rows.values()).items())),
    "global_groups_after": dict(sorted(Counter(row["global_group_after"] for row in rows.values()).items())),
    "layout_definitions": {
        "rescued from cross-domain": "The group of the card on the global board was cross-domain and is a domain.",
        "between domains": "The group of the card was a domain and is another domain.",
        "box shift only": "The group is the same, the card moved, and the origin of its group box moved. The place of the card inside the box is the same.",
        "internal reflow only": "The group is the same, the card moved, the origin of its group box is the same, and the place of the card inside the box changed.",
        "both": "The group is the same, the card moved, and both the origin of the group box and the place of the card inside it changed.",
        "unchanged": "The group is the same and the card is at the same position.",
    },
}
Path(output).write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
Path(changes_path).write_text(json.dumps(rows, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
assert not git("status", "--porcelain", "-uall"), "the tree changed during the comparison"
print(json.dumps(result, indent=1, ensure_ascii=False)[:6000])
sys.exit(0 if all(check["matches"] for check in checks) else 1)
