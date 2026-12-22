#!/usr/bin/env python3
"""Evidence for the topic-revision witness's negative controls.

    negative_control_evidence.py TREE SCRATCH_DIR OUTPUT_JSON

TREE is the Core worktree whose witness is checked. Its own code is placed
first on the path, as pytest places it for the test file, and the script
stops if `learning_os` was imported from anywhere else.

Run from the candidate Core worktree. It uses the control tables of the witness
itself, so the evidence and the test cannot drift apart. Every control changes
a value that a real observation holds, taken after a real revision, and hands
the changed copy to the same comparison the witness uses.

A second part changes the world on disk after a real revision, observes it
again and requires the witness to report the change: a stale published file, a
deleted receipt, a shortened trace log, a ledger that did not advance and a
published manifest rolled back. Each change is undone afterwards, and the
witness must then be silent again.
"""
from __future__ import annotations

import copy
import json
import shutil
import sys
from pathlib import Path

tree, scratch, output = (Path(argument).resolve() for argument in sys.argv[1:4])
sys.path[:0] = [str(tree / "tools"), str(tree / "tests")]
import learning_os  # noqa: E402

assert Path(learning_os.__file__).resolve().is_relative_to(tree / "tools"), (
    f"learning_os was imported from {learning_os.__file__}, not from {tree / 'tools'}")
import conftest  # noqa: E402
import test_concept_topics_revise as witness  # noqa: E402

CID = witness.NI_CID
PROMOTED = [witness.NI_TOPIC_SECONDARY, witness.NI_TOPIC_PRIMARY]
RECORDS = [{"id": CID, "primary": witness.NI_TOPIC_SECONDARY}]
rows: list[dict] = []


def check(group: str, what: str, corrupt, expected: list[str], *, first: dict, real: dict, revision) -> None:
    """Corrupt a copy of a real observation and require the witness's report."""
    broken = copy.deepcopy(real)
    corrupt(broken)
    changed = not witness._ni_same(real, broken)
    reported = witness._ni_interference(first, broken, revision=revision)
    rows.append({"group": group, "corruption": what, "changed_a_real_value": changed,
                 "reported": reported, "as_expected": changed and reported == expected})


# Part one: a committed revision, then a further revision that is replayed.
root = conftest.build_mini_repo(scratch / "repo")
witness._ni_world(root)
before = witness._ni_observe(root)
witness._ni_assert_fixture(before)
result = witness._apply_topics(root, RECORDS, key="ni-control")
after = witness._ni_observe(root)
revision = witness._ni_assert_revision(before, after, result, PROMOTED)
for what, corrupt, expected in witness._ni_corruptions(after, revision):
    check("after a committed revision", what, corrupt, expected, first=before, real=after, revision=revision)

envelope = witness._ni_envelope(root, [{"id": CID, "add": [witness.NI_TOPIC_EXTRA]}], "ni-replay")
committed = witness.run_v2_capability(root, envelope)
assert committed.returncode == 0 and json.loads(committed.stdout)["replayed"] is False
after_commit = witness._ni_observe(root)
replay = witness.run_v2_capability(root, envelope)
assert replay.returncode == 0 and json.loads(replay.stdout)["replayed"] is True
replayed = witness._ni_observe(root)
clean_replay = witness._ni_interference(after_commit, replayed)
for what, corrupt, expected in witness._ni_replay_corruptions(replayed):
    check("after a replayed call", what, corrupt, expected, first=after_commit, real=replayed, revision=None)

# Part two: the world on disk is changed, and observed again.
second = conftest.build_mini_repo(scratch / "repo-disk")
witness._ni_world(second)
before_disk = witness._ni_observe(second)
witness._ni_assert_fixture(before_disk)
kept = scratch / "kept-before-the-revision"
shutil.copytree(second / "generated", kept / "generated")
shutil.copytree(second / "operations", kept / "operations")
result = witness._apply_topics(second, RECORDS, key="ni-disk")
revision = witness._ni_assert_revision(before_disk, witness._ni_observe(second), result, PROMOTED)
disk_rows: list[dict] = []


def copy_of(path: Path, name: str) -> Path:
    """A copy of a file as it is now, outside the world."""
    target = scratch / "copies" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, target)
    return target


def on_disk(what: str, change, restore, must_name: str) -> None:
    """Change the world, observe it again, require a report that names the change, then undo it."""
    change()
    reported = witness._ni_interference(before_disk, witness._ni_observe(second), revision=revision)
    restore()
    silent = witness._ni_interference(before_disk, witness._ni_observe(second), revision=revision)
    disk_rows.append({"change on disk": what, "reported": reported,
                      "names the change": any(must_name in problem for problem in reported),
                      "silent again after undoing it": silent == []})


backlinks = second / "generated/backlinks.json"
backlinks_now = copy_of(backlinks, "backlinks-after.json")
on_disk("the published backlinks file is replaced by the one from before the revision",
        lambda: shutil.copyfile(kept / "generated/backlinks.json", backlinks),
        lambda: shutil.copyfile(backlinks_now, backlinks),
        "generated/backlinks.json: the published body is not what the generator gives for this state")

receipt = second / revision["receipt_path"]
receipt_now = copy_of(receipt, "receipt.yaml")
on_disk("the receipt of the revision is deleted", receipt.unlink,
        lambda: shutil.copyfile(receipt_now, receipt), "instead of exactly its own receipt")

trace = second / "operations/diagnostics/traces.jsonl"
trace_bytes = trace.read_bytes()
on_disk("the trace log loses its last lines",
        lambda: trace.write_bytes(trace_bytes[: len(trace_bytes) // 2]),
        lambda: trace.write_bytes(trace_bytes), "rewritten instead of appended to")

ledger = second / "operations/transactions/revisions.yaml"
ledger_now = copy_of(ledger, "revisions-after.yaml")
on_disk("the revision ledger is replaced by the one from before the revision",
        lambda: shutil.copyfile(kept / "operations/transactions/revisions.yaml", ledger),
        lambda: shutil.copyfile(ledger_now, ledger), f"{witness.NI_REVISIONS}: /{witness.NI_REGISTRY}")

manifest = second / "generated/manifest.json"
manifest_now = copy_of(manifest, "manifest-after.json")
on_disk("the published manifest is rolled back to the one from before the revision",
        lambda: shutil.copyfile(kept / "generated/manifest.json", manifest),
        lambda: shutil.copyfile(manifest_now, manifest), "the published projection is not current")

summary = {
    "controls_after_a_committed_revision": sum(row["group"] == "after a committed revision" for row in rows),
    "controls_after_a_replayed_call": sum(row["group"] == "after a replayed call" for row in rows),
    "controls_reported_as_expected": sum(row["as_expected"] for row in rows),
    "controls_total": len(rows),
    "real_replay_reported_nothing": clean_replay == [],
    "changes_on_disk_total": len(disk_rows),
    "changes_on_disk_named": sum(row["names the change"] for row in disk_rows),
    "changes_undone_cleanly": sum(row["silent again after undoing it"] for row in disk_rows),
}
ok = (summary["controls_reported_as_expected"] == summary["controls_total"]
      and summary["real_replay_reported_nothing"]
      and summary["changes_on_disk_named"] == summary["changes_on_disk_total"]
      and summary["changes_undone_cleanly"] == summary["changes_on_disk_total"])
summary["verdict"] = "EVERY CORRUPTION REPORTED" if ok else "A CORRUPTION WAS NOT REPORTED"
output.write_text(json.dumps({"summary": summary, "controls": rows, "changes_on_disk": disk_rows}, indent=1) + "\n")
print(json.dumps(summary, indent=1))
for row in rows:
    if not row["as_expected"]:
        print("NOT AS EXPECTED:", json.dumps(row))
for row in disk_rows:
    print("on disk:", row["change on disk"], "->", row["reported"])
sys.exit(0 if ok else 1)
