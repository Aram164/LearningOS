#!/usr/bin/env python3
"""Controls for the rules of diff_outputs.py, on a fabricated pair of sides.

    diff_outputs_controls.py TOOL POLICY WORK_DIR OUTPUT_JSON

No real repository is read. The script writes two small fabricated sides, each
with a manifest, an identity file, another JSON output and a text output, and
then applies the tool's `--recompare` to untampered and tampered copies of
them. A control passes when the tool's exit status and its reported leaves are
what the policy says they must be.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

tool, policy, work, output = (Path(argument) for argument in sys.argv[1:5])
shutil.rmtree(work, ignore_errors=True)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_side(out: Path, side: str, revision: str) -> None:
    """One fabricated side: its outputs, their digests and the record of its process."""
    manifest = {"_generated": {"source_revision": revision, "snapshot_id": "sha256:snapshot",
                               "generator": "learning_os v0"}, "counts": {"concepts": 3}}
    text = json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
    identity = {"snapshot_id": "sha256:snapshot", "manifest_sha256": "sha256:" + digest(text),
                "code_identity": "code-same", "runtime_digest": "runtime", "operations_digest": "operations",
                "built_date": "2026-12-22"}
    bodies = {"manifest.json": text,
              "manifest.identity.json": json.dumps(identity, sort_keys=True, separators=(",", ":")) + "\n",
              "backlinks.json": '{"_generated": {"snapshot_id": "sha256:snapshot"}}\n',
              "index.md": "Generated at a fixed time.\n"}
    (out / side / "outputs").mkdir(parents=True)
    for name, body in bodies.items():
        (out / side / "outputs" / name).write_text(body, encoding="utf-8")
    (out / side / "inventory.json").write_text(json.dumps({name: digest(body) for name, body in bodies.items()}, indent=1))
    record = {"expected_revision": revision, "head": revision, "tree": f"/fabricated/{side}",
              "learning_os_imported_from": f"/fabricated/{side}/tools/learning_os", "cwd": "/fabricated",
              "code_identity": "code-same", "runtime_digest": "runtime"}
    (out / side / "identity.json").write_text(json.dumps(record, indent=1))


base = work / "base"
write_side(base, "a", "commit-a")
write_side(base, "b", "commit-b")


def edit_json(path: Path, change) -> str:
    body = json.loads(path.read_text(encoding="utf-8"))
    change(body)
    text = json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n"
    path.write_text(text, encoding="utf-8")
    return text


def repin(side_dir: Path) -> None:
    """Make the identity file and the digests agree with a manifest that was just changed."""
    text = (side_dir / "outputs/manifest.json").read_text(encoding="utf-8")

    def set_digest(body):
        body["manifest_sha256"] = "sha256:" + digest(text)

    edit_json(side_dir / "outputs/manifest.identity.json", set_digest)
    inventory = json.loads((side_dir / "inventory.json").read_text())
    for name in ("manifest.json", "manifest.identity.json"):
        inventory[name] = digest((side_dir / "outputs" / name).read_text(encoding="utf-8"))
    (side_dir / "inventory.json").write_text(json.dumps(inventory, indent=1))


def generator_changed(side_dir: Path) -> None:
    edit_json(side_dir / "outputs/manifest.json", lambda body: body["_generated"].__setitem__("generator", "other"))
    repin(side_dir)


def wrong_revision(side_dir: Path) -> None:
    edit_json(side_dir / "outputs/manifest.json", lambda body: body["_generated"].__setitem__("source_revision", "commit-x"))
    repin(side_dir)


def code_changed_on_both_sides(case_dir: Path) -> None:
    """What Phase 2 will produce: the code differs, and each side recomputed its own identity."""
    for side, code in (("a", "code-a"), ("b", "code-b")):
        edit_json(case_dir / side / "outputs/manifest.identity.json",
                  lambda body, code=code: body.__setitem__("code_identity", code))
        record = json.loads((case_dir / side / "identity.json").read_text())
        record["code_identity"] = code
        (case_dir / side / "identity.json").write_text(json.dumps(record, indent=1))
        inventory = json.loads((case_dir / side / "inventory.json").read_text())
        inventory["manifest.identity.json"] = digest((case_dir / side / "outputs/manifest.identity.json").read_text())
        (case_dir / side / "inventory.json").write_text(json.dumps(inventory, indent=1))


def runtime_wrong_on_one_side(case_dir: Path) -> None:
    edit_json(case_dir / "b/outputs/manifest.identity.json", lambda body: body.__setitem__("runtime_digest", "other"))
    record(case_dir, "manifest.identity.json")


def identity_value_changed(case_dir: Path, key: str) -> None:
    edit_json(case_dir / "b/outputs/manifest.identity.json", lambda body: body.__setitem__(key, "changed"))
    record(case_dir, "manifest.identity.json")


def record(case_dir: Path, name: str) -> None:
    """Let the inventory of side b name the digest of a body that was just changed."""
    inventory = json.loads((case_dir / "b/inventory.json").read_text())
    if (case_dir / "b/outputs" / name).exists():
        inventory[name] = digest((case_dir / "b/outputs" / name).read_text(encoding="utf-8"))
    else:
        inventory.pop(name, None)
    (case_dir / "b/inventory.json").write_text(json.dumps(inventory, indent=1))


def same_wrong_code_identity_on_both_sides(case_dir: Path) -> None:
    """The two files agree with each other but not with what either side recomputed."""
    for side in "ab":
        edit_json(case_dir / side / "outputs/manifest.identity.json",
                  lambda body: body.__setitem__("code_identity", "code-of-another-tree"))
        inventory = json.loads((case_dir / side / "inventory.json").read_text())
        inventory["manifest.identity.json"] = digest((case_dir / side / "outputs/manifest.identity.json").read_text(encoding="utf-8"))
        (case_dir / side / "inventory.json").write_text(json.dumps(inventory, indent=1))


def text_changed(case_dir: Path) -> None:
    (case_dir / "b/outputs/index.md").write_text("Generated at another time.\n", encoding="utf-8")
    record(case_dir, "index.md")


def file_added(case_dir: Path) -> None:
    (case_dir / "b/outputs/extra.md").write_text("extra\n", encoding="utf-8")
    record(case_dir, "extra.md")


def body_replaced_without_a_record(case_dir: Path) -> None:
    """A body on disk is not the one its side's process recorded."""
    (case_dir / "b/outputs/index.md").write_text("swapped after the side was built\n", encoding="utf-8")


def file_hidden_from_the_inventory(case_dir: Path) -> None:
    (case_dir / "b/outputs/extra.md").write_text("extra\n", encoding="utf-8")


def record_without_code_identity(case_dir: Path) -> None:
    for side in "ab":
        record_file = case_dir / side / "identity.json"
        record_body = json.loads(record_file.read_text())
        del record_body["code_identity"]
        record_file.write_text(json.dumps(record_body, indent=1))


def inventory_lists_a_missing_file(case_dir: Path) -> None:
    inventory = json.loads((case_dir / "b/inventory.json").read_text())
    inventory["ghost.md"] = "0" * 64
    (case_dir / "b/inventory.json").write_text(json.dumps(inventory, indent=1))


def file_removed(case_dir: Path) -> None:
    (case_dir / "b/outputs/index.md").unlink()
    record(case_dir, "index.md")


BASE = ["/_generated/source_revision", "/manifest_sha256"]
CONTROLS = [
    ("two commits: only the revisions and the digests that follow from them differ", None, 0, BASE, []),
    ("a source revision is not the commit of its own side", lambda c: wrong_revision(c / "a"), 1, [], []),
    ("another value of _generated differs, with the identity file repinned so that only the rules decide",
     lambda c: generator_changed(c / "a"), 1, ["/_generated/source_revision"], []),
    ("the identity file carries a digest that is not the digest of its manifest",
     lambda c: identity_value_changed(c, "manifest_sha256"), 1, ["/_generated/source_revision"], ["side b"]),
    ("the identity file names another snapshot than its manifest",
     lambda c: identity_value_changed(c, "snapshot_id"), 1, BASE, ["side b"]),
    ("the operations digest in the identity file differs",
     lambda c: identity_value_changed(c, "operations_digest"), 1, BASE, []),
    ("the built date in the identity file differs",
     lambda c: identity_value_changed(c, "built_date"), 1, BASE, []),
    ("a runtime digest differs from what its side recomputed", runtime_wrong_on_one_side, 1, BASE, ["side b"]),
    ("the code identity differs and equals what each side recomputed", code_changed_on_both_sides, 0,
     ["/_generated/source_revision", "/code_identity", "/manifest_sha256"], []),
    ("the text of an output differs", text_changed, 1, BASE, []),
    ("one side has a file the other lacks", file_added, 1, BASE, []),
    ("one side lacks a file the other has", file_removed, 1, BASE, []),
    ("both identity files carry the same code identity, and it is not what either side recomputed",
     same_wrong_code_identity_on_both_sides, 1, BASE, ["side a", "side b"]),
    ("a body was replaced after its side was built and the inventory still names the old digest",
     body_replaced_without_a_record, "refused", [], []),
    ("the side record lacks a recomputed code identity, so nothing can vouch for the file",
     record_without_code_identity, 1, BASE, ["side a", "side b"]),
    ("a file is on disk that the inventory of its side does not name", file_hidden_from_the_inventory, "refused", [], []),
    ("the inventory names a file that is not on disk", inventory_lists_a_missing_file, "refused", [], []),
]
rows = []
for number, (what, tamper, expected_exit, expected_explained, expected_unverified) in enumerate(CONTROLS):
    case = work / f"case-{number:02d}"
    shutil.copytree(base, case)
    if tamper:
        tamper(case)
    used_policy = policy
    report_file = case / "diff.json"
    run = subprocess.run([sys.executable, str(tool), "--recompare", str(case), "--policy", str(used_policy)],
                         capture_output=True, text=True)
    if expected_exit == "refused":
        # A refused comparison must say why, and must not leave a report that could be read as one.
        ok = run.returncode != 0 and not report_file.exists() and run.stderr.strip() != ""
        rows.append({"control": what, "exit": run.returncode, "refused_with": run.stderr.strip()[-110:],
                     "report_left_behind": report_file.exists(), "as_expected": ok})
        continue
    report = json.loads(report_file.read_text(encoding="utf-8"))
    explained = sorted(leaf["path"] for row in report["changed"] for leaf in row.get("leaves", ()) if leaf["explained"])
    unexplained = sorted(f"{row['path']}{leaf['path']}" for row in report["changed"]
                         for leaf in row.get("leaves", ()) if not leaf["explained"])
    unverified = [item.split(":")[0] for item in report["unverified"]]
    ok = run.returncode == expected_exit and explained == expected_explained and unverified == expected_unverified
    rows.append({"control": what, "exit": run.returncode, "explained": explained, "not_explained": unexplained,
                 "identity_not_verified_for": report["unverified"], "as_expected": ok})

# A policy may name only rules the tool implements, and each rule is opt-in.
# The rules are opt-in: without them the same outputs block, and a rule must exist to be named.
plain = work / "plain"
shutil.copytree(base, plain)
without = work / "policy-without-rules.json"
without.write_text(json.dumps({"rules": []}))
run = subprocess.run([sys.executable, str(tool), "--recompare", str(plain), "--policy", str(without)],
                     capture_output=True, text=True)
report = json.loads((plain / "diff.json").read_text(encoding="utf-8"))
rows.append({"control": "the same outputs under a policy without rules block", "exit": run.returncode,
             "not_explained": sorted(f"{row['path']}{leaf['path']}" for row in report["changed"] for leaf in row.get("leaves", ())),
             "as_expected": run.returncode == 1})
unknown = work / "policy-unknown-rule.json"
unknown.write_text(json.dumps({"rules": ["ignore_everything"]}))
run = subprocess.run([sys.executable, str(tool), "--recompare", str(plain), "--policy", str(unknown)],
                     capture_output=True, text=True)
rows.append({"control": "a policy names a rule the tool does not implement", "exit": run.returncode,
             "message": (run.stderr + run.stdout).strip()[-120:],
             "as_expected": run.returncode != 0 and "ignore_everything" in run.stderr})
# The untampered pair is compared once more after the refused controls, since a control may not have touched it.
shutil.rmtree(base)
write_side(base, "a", "commit-a")
write_side(base, "b", "commit-b")

summary = {"controls": len(rows), "as_expected": sum(row["as_expected"] for row in rows)}
summary["verdict"] = "EVERY CONTROL AS EXPECTED" if summary["as_expected"] == summary["controls"] else "A CONTROL DIFFERED"
output.write_text(json.dumps({"summary": summary, "controls": rows}, indent=1) + "\n")
print(json.dumps(summary))
for row in rows:
    if not row["as_expected"]:
        print("NOT AS EXPECTED:", json.dumps(row))
sys.exit(0 if summary["as_expected"] == summary["controls"] else 1)
