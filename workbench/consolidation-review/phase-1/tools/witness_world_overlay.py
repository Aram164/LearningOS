#!/usr/bin/env python3
"""Phase 1, Stage 1B: the approved topic-first policy evaluated on the world of the witness.

    witness_world_overlay.py TREE SCRATCH_DIR OUTPUT_JSON

TREE is the Core worktree whose witness and code are used. Nothing is written
inside it. The witness of tests/test_concept_topics_revise.py pins the
domain-board membership, the initial global grouping and the generated files of
its world. Phase 3, Track 3-II will change some of them on purpose. This script
says which, before that phase starts.

For each of the four revisions of the witness the script builds the world of
the witness under SCRATCH_DIR, observes it, commits the revision and observes
it again. Every world is built anew, as the test of the witness builds it, with
the folder of materials beside it. Every observation is made twice: with the rule that stands today,
and with the approved policy in place of the two board functions and of the
catalog builder. The policy is campaign-local code (topic_first_policy.py) and
is placed only for the time of the observation. The files that the transaction
publishes are built by the code of TREE, so they follow the rule of today in
both observations. Before the comparison of the witness runs on an observation
made under the policy, its published side is replaced by its own fresh build.
Then both sides follow one rule, as they will when the policy is implemented.

For every revision the script writes what the witness reports between the
observation before the revision and the observation after it. Under the rule of
today that is nothing, because the witness passes. Under the policy it is the
list of lines that Track 3-II must expect. The script also hands every control
of the witness to the comparison under the policy and names those whose report
differs from the report they have today.
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

tree, scratch, output = (Path(argument).resolve() for argument in sys.argv[1:4])
os.chdir(tree)
sys.path[:0] = [str(tree / "tools"), str(tree / "tests")]
import learning_os  # noqa: E402

assert Path(learning_os.__file__).resolve().is_relative_to(tree / "tools"), (
    f"learning_os was imported from {learning_os.__file__}, not from {tree / 'tools'}")
import conftest  # noqa: E402
import test_concept_topics_revise as witness  # noqa: E402
from topic_first_policy import catalog_with_topics, policy  # noqa: E402

from learning_os.derive.projection import atlas as rules  # noqa: E402
from learning_os.derive.projection import atlas_boards as board  # noqa: E402
from learning_os.derive.projection import manifest as manifest_module  # noqa: E402
from learning_os.store.loader import load_repo  # noqa: E402

WATCHED = (witness.NI_CID, witness.NI_OTHER_TOPICED, "concept-variance")
REVISIONS = (
    ("add-secondary", [{"id": witness.NI_CID, "add": [witness.NI_TOPIC_EXTRA]}]),
    ("remove-secondary", [{"id": witness.NI_CID, "remove": [witness.NI_TOPIC_SECONDARY]}]),
    ("clear-all", [{"id": witness.NI_CID, "remove": [witness.NI_TOPIC_PRIMARY, witness.NI_TOPIC_SECONDARY]}]),
    ("promote", [{"id": witness.NI_CID, "primary": witness.NI_TOPIC_SECONDARY}]),
)


def git(*arguments: str) -> str:
    return subprocess.check_output(["git", "--no-optional-locks", *arguments], text=True).strip()


@contextmanager
def approved(root: Path):
    """Place the approved policy for the time of one observation."""
    membership, group, _ = policy(load_repo(root))
    catalog = catalog_with_topics(load_repo(root), rules.build_domain_catalog)
    with patch.object(board, "_concept_domains", membership), patch.object(board, "_global_layout_domain", group), \
            patch.object(witness, "_concept_domains", membership), patch.object(witness, "_global_layout_domain", group), \
            patch.object(rules, "build_domain_catalog", catalog), \
            patch.object(manifest_module, "build_domain_catalog", catalog):
        yield


def view(observation: dict) -> dict:
    """The parts of an observation that the policy can change, without the manifest itself."""
    return {"fresh": observation["fresh"],
            "domains": {cid: observation["domains"][cid] for cid in WATCHED},
            "global_group": {cid: observation["global_group"][cid] for cid in WATCHED}}


def as_published(observation: dict) -> dict:
    """The observation as it would be if the transaction had published the build that it holds.

    The transaction publishes with the code of TREE. An observation made under
    the policy therefore holds published files of the rule of today beside a
    fresh build of the policy. This function replaces the published side by the
    fresh one, so that the comparison of the witness sees one consistent rule.
    """
    published = dict(observation["fresh"])
    return {**observation,
            "published": published, "published_as_fresh": dict(observation["fresh_form"]),
            "published_identity": {**observation["identity"], "manifest_sha256": "sha256:" + published["manifest.json"]},
            "ready": {**observation["ready"], "snapshot_id": observation["manifest"]["_generated"]["snapshot_id"]}}


def compare(before: dict, after: dict, corruptions, *, revision) -> tuple[list[str], list[dict]]:
    """What the witness reports between two observations, and what each control adds to that."""
    real = witness._ni_interference(before, after, revision=revision)
    rows = []
    for what, corrupt, expected in corruptions:
        broken = copy.deepcopy(after)
        corrupt(broken)
        reported = witness._ni_interference(before, broken, revision=revision)
        adds, hides = sorted(set(reported) - set(real)), sorted(set(real) - set(reported))
        rows.append({"control": what, "expected_today": expected, "adds": adds, "hides": hides,
                     "as_today": adds == sorted(expected) and not hides})
    return real, rows


run = {
    "root": str(tree), "revision": git("rev-parse", "HEAD"), "tree_status_porcelain": git("status", "--porcelain", "-uall"),
    "learning_os_package": str(Path(learning_os.__file__).resolve().parent), "working_directory": os.getcwd(),
    "checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
base = conftest.build_mini_repo(scratch / "base")
witness._ni_world(base)
fixture = witness._ni_observe(base)
witness._ni_assert_fixture(fixture)
with approved(base):
    fixture_policy = witness._ni_observe(base)
results = {"fixture": {
    "topics": fixture["topics"],
    "today": view(fixture), "policy": view(fixture_policy),
    "generated_outputs_that_differ_between_the_rules": sorted(
        name for name in fixture["fresh"] if fixture["fresh"][name] != fixture_policy["fresh"].get(name)),
}}
replay_controls: list[dict] = []
for label, records in REVISIONS:
    root = conftest.build_mini_repo(scratch / label)
    witness._ni_world(root)
    before = witness._ni_observe(root)
    witness._ni_assert_fixture(before)
    with approved(root):
        before_policy = as_published(witness._ni_observe(root))
    # The controls of the witness name this key, so the revision keeps the key of their test.
    result = witness._apply_topics(root, records, key="ni-control")
    assert result.returncode == 0, result.stderr + result.stdout
    revision = json.loads(result.stdout)["result"]
    after = witness._ni_observe(root)
    with approved(root):
        after_policy = as_published(witness._ni_observe(root))
    reported_today = witness._ni_interference(before, after, revision=revision)
    assert reported_today == [], f"under the rule of today: {label}: {reported_today}"
    assert not witness._ni_publication_problems(after_policy)
    reported, rows = compare(before_policy, after_policy, witness._ni_corruptions(after_policy, revision), revision=revision)
    results[label] = {
        "returncode": result.returncode, "topics": after["topics"],
        "witness_reports_today": reported_today,
        "witness_reports_policy": reported,
        "policy": {"before": view(before_policy), "after": view(after_policy)},
        "controls": {"total": len(rows), "as_today": sum(row["as_today"] for row in rows),
                     "changed": [row for row in rows if not row["as_today"]]},
        "snapshot_id_equal_under_both_rules": (
            before["manifest"]["_generated"]["snapshot_id"] == before_policy["manifest"]["_generated"]["snapshot_id"]),
    }
    print(label, json.dumps(reported), "controls changed:", len(results[label]["controls"]["changed"]))
    if label == REVISIONS[-1][0]:
        # A further revision is committed once and then replayed, as the witness does.
        envelope = witness._ni_envelope(root, [{"id": witness.NI_CID, "add": [witness.NI_TOPIC_EXTRA]}], "ni-replay")
        assert witness.run_v2_capability(root, envelope).returncode == 0
        after_commit = witness._ni_observe(root)
        with approved(root):
            after_commit_policy = as_published(witness._ni_observe(root))
        assert witness.run_v2_capability(root, envelope).returncode == 0
        replayed = witness._ni_observe(root)
        with approved(root):
            replayed_policy = as_published(witness._ni_observe(root))
        assert witness._ni_interference(after_commit, replayed) == [], "a real replay under the rule of today"
        reported_replay, replay_controls = compare(
            after_commit_policy, replayed_policy, witness._ni_replay_corruptions(replayed_policy), revision=None)

assert not git("status", "--porcelain", "-uall"), "the tree changed during the check"
document = {"run": run, "fixture": results.pop("fixture"), "revisions": results,
            "replayed_call": {"witness_reports_policy": reported_replay, "controls": {
                "total": len(replay_controls), "as_today": sum(row["as_today"] for row in replay_controls),
                "changed": [row for row in replay_controls if not row["as_today"]]}}}
Path(output).write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
print("replayed call:", json.dumps(reported_replay), "controls changed:",
      len(document["replayed_call"]["controls"]["changed"]))
print("fixture:", json.dumps(document["fixture"]["policy"]["domains"]),
      json.dumps(document["fixture"]["policy"]["global_group"]), "outputs that differ between the rules:",
      len(document["fixture"]["generated_outputs_that_differ_between_the_rules"]))
