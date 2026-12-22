#!/usr/bin/env python3
"""Phase 1, Stage 1B-2: the boundaries of the topic-first policy on synthetic worlds.

    topic_first_boundaries.py TREE SCRATCH_DIR OUTPUT_JSON

TREE is the Core worktree whose code and fixtures are used. Nothing is written
inside it. The base world is the world of the witness
(tests/test_concept_topics_revise.py::_ni_world), built under SCRATCH_DIR. Every
other world is a copy of the base world with one change in its registries.

In every world the watched concept is concept-variance, the concept of the
fixture that has no topic. For every world the script writes the membership
and the group of the watched concept under the rule of today and under the
approved policy, the codes that the validator reports, the number of concept
cards on the global board and the domain catalog. It then compares each world
with what the handoff requires of it.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import yaml

GENERATED_AT = "2026-12-21T12:00:00+01:00"
GLOBAL_BOARD = "atlas/templates/global/atlas.canvas"
WATCHED = "concept-variance"
VARIANCE_LINE = "    aliases: [Varianz]\n"
NOTE_BUCKET = "data-systems"
NOTE = """---
id: note-{0}
type: note
title: {0} note
created: 2026-07-16
role: synthesis
concepts: [{1}]
sources: [source-demo-book]
---

Body prose.
"""
TOPIC_CODES = ("E REF-TOPIC", "E REF-TOPIC-DOMAIN", "E CONCEPT-DOMAIN-HINT")
#: name, the change to make, the codes the validator must report.
WORLDS = (
    ("witness-world", None, ()),
    ("no-topics-nothing-else", "nothing", ()),
    ("no-topics-one-hint", "hint", ()),
    ("no-topics-one-note-bucket", "note", ()),
    ("no-topics-module-only", "module", ()),
    ("no-topics-hint-and-note-bucket", "hint+note", ()),
    ("no-topics-note-bucket-and-module", "note+module", ()),
    ("no-topics-two-note-buckets", "two-notes", ()),
    ("empty-topics-list", "empty", ()),
    ("unknown-topic", "unknown", ("E REF-TOPIC",)),
    ("unknown-first-topic", "unknown-first", ("E REF-TOPIC",)),
    ("topic-in-a-group-without-a-domain", "unmapped", ()),
    ("future-domain-by-hint", "future-hint", ()),
    ("future-domain-by-topic", "future-topic", ()),
)
#: What the handoff requires: the membership and the group of the watched concept under the approved policy.
EXPECTED = {
    "witness-world": (["ungrouped"], "ungrouped"),
    "no-topics-nothing-else": (["ungrouped"], "ungrouped"),
    "no-topics-one-hint": (["systems"], "systems"),
    "no-topics-one-note-bucket": ([NOTE_BUCKET], NOTE_BUCKET),
    "no-topics-module-only": (["mathematics"], "mathematics"),
    "no-topics-hint-and-note-bucket": ([NOTE_BUCKET, "systems"], "systems"),
    "no-topics-note-bucket-and-module": ([NOTE_BUCKET, "mathematics"], NOTE_BUCKET),
    "no-topics-two-note-buckets": ([NOTE_BUCKET, "systems"], "cross-domain"),
    "empty-topics-list": (["ungrouped"], "ungrouped"),
    "unknown-topic": (["ungrouped"], "ungrouped"),
    "unknown-first-topic": (["machine-learning"], "ungrouped"),
    "topic-in-a-group-without-a-domain": (["ungrouped"], "ungrouped"),
    "future-domain-by-hint": (["medical-imaging"], "medical-imaging"),
    "future-domain-by-topic": (["medical-imaging"], "medical-imaging"),
}
#: The group of the watched concept under the rule of today. It never reads topics.
GROUP_TODAY = {
    "no-topics-one-hint": "systems", "no-topics-one-note-bucket": NOTE_BUCKET,
    "no-topics-hint-and-note-bucket": "systems", "no-topics-note-bucket-and-module": NOTE_BUCKET,
    "no-topics-two-note-buckets": "cross-domain", "no-topics-module-only": "mathematics",
    "future-domain-by-hint": "medical-imaging",
}
#: The other two concepts of the fixture keep these values in every world.
UNTOUCHED = {"concept-expected-value": (["machine-learning", "mathematics"], "mathematics"),
             "concept-chain-rule": (["mathematics"], "mathematics")}

tree, scratch, output = (Path(argument).resolve() for argument in sys.argv[1:4])
os.chdir(tree)
sys.path[:0] = [str(tree / "tools"), str(tree / "tests")]
import learning_os  # noqa: E402

assert Path(learning_os.__file__).resolve().is_relative_to(tree / "tools"), (
    f"learning_os was imported from {learning_os.__file__}, not from {tree / 'tools'}")
import conftest  # noqa: E402
import test_concept_topics_revise as witness  # noqa: E402
from repo_builders import write_yaml  # noqa: E402
from topic_first_policy import catalog_with_topics, policy  # noqa: E402

from learning_os.derive.projection import atlas as rules  # noqa: E402
from learning_os.derive.projection import atlas_boards as board  # noqa: E402
from learning_os.derive.projection import manifest as manifest_module  # noqa: E402
from learning_os.derive.projection.outputs import generate_all  # noqa: E402
from learning_os.derive.validation.core import Validator  # noqa: E402
from learning_os.store.loader import load_repo  # noqa: E402


def git(*arguments: str) -> str:
    return subprocess.check_output(["git", "--no-optional-locks", *arguments], text=True).strip()


def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (path, old)
    path.write_text(text.replace(old, new), encoding="utf-8")


def append(path: Path, text: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def build(root: Path, what: str) -> None:
    """Apply one change to a copy of the base world."""
    concepts = root / "knowledge/concepts.yaml"
    if what in {"hint", "hint+note"}:
        replace_once(concepts, VARIANCE_LINE, VARIANCE_LINE + "    domain_hints: [systems]\n")
    if what in {"note", "hint+note", "note+module", "two-notes"}:
        (root / "knowledge/notes" / NOTE_BUCKET).mkdir()
        (root / "knowledge/notes" / NOTE_BUCKET / "note-extra.md").write_text(
            NOTE.format(NOTE_BUCKET, WATCHED), encoding="utf-8")
    if what == "two-notes":
        (root / "knowledge/notes/systems").mkdir()
        (root / "knowledge/notes/systems/note-extra.md").write_text(NOTE.format("systems", WATCHED), encoding="utf-8")
    if what in {"module", "note+module"}:
        study_map = root / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
        data = yaml.safe_load(study_map.read_text(encoding="utf-8"))
        data["stages"][0]["concepts"].append(WATCHED)
        write_yaml(study_map, data)
    if what == "empty":
        replace_once(concepts, VARIANCE_LINE, VARIANCE_LINE + "    topics: []\n")
    if what in {"unknown", "unknown-first"}:
        topic = "topic-not-in-the-vocabulary" if what == "unknown" else "topic-not-in-the-vocabulary, topic-deep-learning"
        replace_once(concepts, VARIANCE_LINE, VARIANCE_LINE + f"    topics: [{topic}]\n")
    if what in {"unmapped", "future-topic"}:
        append(root / "curriculum/thematic-groups.yaml",
               "- id: thematic-group-medical-imaging\n  title: Medical Imaging\n  order: 3\n")
        append(root / "sources/topics.yaml",
               "- id: topic-medical-imaging\n  title: Medical Imaging\n  domain: thematic-group-medical-imaging\n")
        replace_once(concepts, VARIANCE_LINE, VARIANCE_LINE + "    topics: [topic-medical-imaging]\n")
    if what == "future-hint":
        replace_once(concepts, VARIANCE_LINE, VARIANCE_LINE + "    domain_hints: [medical-imaging]\n")


def observe(root: Path, approved) -> dict:
    """Build every output in memory with the three functions that are given."""
    repo = load_repo(root)
    assert not repo.parse_failures, repo.parse_failures
    with patch.object(board, "_concept_domains", approved[0]), \
            patch.object(board, "_global_layout_domain", approved[1]), \
            patch.object(rules, "build_domain_catalog", approved[2]), \
            patch.object(manifest_module, "build_domain_catalog", approved[2]):
        outputs = generate_all(repo, GENERATED_AT)
    manifest = json.loads(outputs["manifest.json"])
    context = board._build_context(repo, manifest["indexes"]["module_to_concepts"])
    validator = Validator(repo)
    validator.check_references()
    validator.check_registries()
    concepts = {}
    for cid, record in sorted(repo.concepts.items()):
        concepts[cid] = {
            "topics": record.get("topics"), "domain_hints": record.get("domain_hints"),
            "membership_today": sorted(board._concept_domains(cid, record, context)),
            "group_today": board._global_layout_domain(cid, record, context),
            "membership_policy": sorted(approved[0](cid, record, context)),
            "group_policy": approved[1](cid, record, context),
        }
    catalog = [entry["id"] for entry in manifest["domains"]]
    boards = sorted(entry["id"] for entry in manifest["atlas_boards"] if entry["kind"] == "domain")
    # The catalog leaves "ungrouped" out on purpose: it is a presentation state and not a domain.
    # There is a board of that name when a concept is ungrouped.
    used = ({domain for row in concepts.values() for domain in row["membership_policy"]} | set(boards)) - {"ungrouped"}
    codes = Counter(f"{issue.severity} {issue.code}" for issue in validator.issues)
    return {
        "concepts": concepts,
        "validator_codes_of_topics_and_hints": {code: codes.get(code, 0) for code in TOPIC_CODES},
        "validator_issues_of_topics_and_hints": [
            {"severity": issue.severity, "code": issue.code, "message": issue.message}
            for issue in validator.issues if issue.code in TOPIC_CODES],
        "global_concept_cards": sum(node["id"].startswith("los-concept-") for node in json.loads(outputs[GLOBAL_BOARD])["nodes"]),
        "domain_catalog": catalog, "domain_catalog_is_complete": used <= set(catalog), "domain_boards": boards,
        "boards_without_a_catalog_row": sorted(set(boards) - set(catalog)),
    }


def approved_policy(repo):
    membership, group, _ = policy(repo)
    return membership, group, catalog_with_topics(repo, rules.build_domain_catalog)


run = {
    "root": str(tree), "revision": git("rev-parse", "HEAD"), "tree_status_porcelain": git("status", "--porcelain", "-uall"),
    "learning_os_package": str(Path(learning_os.__file__).resolve().parent), "working_directory": os.getcwd(),
    "checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
base = conftest.build_mini_repo(scratch / "base")
witness._ni_world(base)
results = {}
for name, what, must_report in WORLDS:
    root = base if name == "witness-world" else scratch / name / "LearningOS" / "repository"
    if root != base:
        # The folder of materials lies beside the repository, and the world needs it.
        shutil.copytree(base.parent, root.parent, symlinks=True)
        build(root, what)
    if what == "future-topic":
        # The domain arrives through a topic, which needs a line of code: the group's entry in the table.
        rules.THEMATIC_GROUP_DOMAINS["thematic-group-medical-imaging"] = ("medical-imaging",)
    try:
        first = observe(root, approved_policy(load_repo(root)))
        second = observe(root, approved_policy(load_repo(root)))
    finally:
        rules.THEMATIC_GROUP_DOMAINS.pop("thematic-group-medical-imaging", None)
    watched = first["concepts"][WATCHED]
    expected = EXPECTED[name]
    untouched = all((row["membership_policy"], row["group_policy"]) == want
                    for cid, want in UNTOUCHED.items() for row in [first["concepts"][cid]])
    checks = {
        "membership_as_required": watched["membership_policy"] == expected[0],
        "group_as_required": watched["group_policy"] == expected[1],
        "group_of_today_as_recorded": watched["group_today"] == GROUP_TODAY.get(name, "ungrouped"),
        "other_concepts_keep_their_values": untouched,
        "one_card_per_concept": first["global_concept_cards"] == len(first["concepts"]) == 3,
        "same_result_twice": first == second,
        "domain_catalog_is_complete": first["domain_catalog_is_complete"],
        "only_the_ungrouped_board_has_no_catalog_row": set(first["boards_without_a_catalog_row"]) <= {"ungrouped"},
        "validator_reports_what_is_wrong": all(first["validator_codes_of_topics_and_hints"][code] > 0 for code in must_report),
        "validator_reports_nothing_else_about_topics_and_hints": not any(
            count for code, count in first["validator_codes_of_topics_and_hints"].items() if code not in must_report),
    }
    results[name] = {
        "change": what, "watched_concept": WATCHED,
        "required": {"membership": expected[0], "group": expected[1]},
        "found": {key: watched[key] for key in ("membership_today", "group_today", "membership_policy", "group_policy")},
        "validator_codes_of_topics_and_hints": first["validator_codes_of_topics_and_hints"],
        "global_concept_cards": first["global_concept_cards"], "domain_catalog": first["domain_catalog"],
        "boards_without_a_catalog_row": first["boards_without_a_catalog_row"],
        "domain_boards": first["domain_boards"], "concepts": first["concepts"],
        "checks": checks, "as_required": all(checks.values()),
    }
    print(name, "AS REQUIRED" if results[name]["as_required"] else "NOT AS REQUIRED",
          json.dumps(results[name]["found"]), json.dumps(first["validator_codes_of_topics_and_hints"]),
          "" if results[name]["as_required"] else "FAILED: " + ", ".join(k for k, v in checks.items() if not v))
report = {"run": run, "worlds": results,
          "worlds_as_required": sum(row["as_required"] for row in results.values()), "worlds_total": len(results)}
Path(output).write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
assert not git("status", "--porcelain", "-uall"), "the tree changed during the check"
print(json.dumps({"worlds_as_required": report["worlds_as_required"], "worlds_total": report["worlds_total"]}))
sys.exit(0 if report["worlds_as_required"] == report["worlds_total"] else 1)
