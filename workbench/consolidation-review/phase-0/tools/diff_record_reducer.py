#!/usr/bin/env python3
"""Reduce a comparison record of diff_outputs.py to what a reviewer needs.

    reduce_diff_record.py RECORD_DIR OUTPUT_DIR

The generated bodies of a side are not kept; their digests are, in the
inventory that the process of the side wrote. For each side the record keeps
its process record, its inventory, the generated manifest and the identity
file, and it keeps the comparison report and the side logs. The reduced
record is compared again with the same tool and policy, and the result must
be the same verdict as the full record. The full record is left untouched.
"""
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

source, target = Path(sys.argv[1]), Path(sys.argv[2])
tool, policy = Path(sys.argv[3]), Path(sys.argv[4])
shutil.rmtree(target, ignore_errors=True)
for name in ("a", "b"):
    (target / name / "outputs").mkdir(parents=True)
    inventory = json.loads((source / name / "inventory.json").read_text())
    kept = 0
    for rel, digest in inventory.items():
        body = (source / name / "outputs" / rel).read_bytes()
        # A digest is kept only after the body it names was checked against it.
        assert hashlib.sha256(body).hexdigest() == digest, (name, rel)
        if rel in ("manifest.json", "manifest.identity.json"):
            (target / name / "outputs" / rel).write_bytes(body)
            kept += 1
    shutil.copy(source / name / "inventory.json", target / name / "inventory.json")
    shutil.copy(source / name / "identity.json", target / name / "identity.json")
    print(f"side {name}: {kept} bodies kept, {len(inventory)} digests kept")
shutil.rmtree(target / "scratch-cwd", ignore_errors=True)
for item in ("diff.json", "a.log", "b.log"):
    if (source / item).exists():
        shutil.copy(source / item, target / item)

# The kept bodies must still satisfy the tool's own checks on bodies and inventories.
full = json.loads((source / "diff.json").read_text())
run = subprocess.run([sys.executable, str(tool), "--recompare", str(target), "--policy", str(policy)],
                     capture_output=True, text=True)
if run.returncode not in (0, 1):
    sys.exit(f"the reduced record could not be compared: {run.stderr.strip()}")
reduced = json.loads((target / "diff.json").read_text())
same = all(full[key] == reduced[key] for key in ("identical", "blocking", "unverified", "added", "removed", "changed"))
note = {"source": str(source), "bodies_kept_per_side": 2, "digests_kept_per_side": len(json.loads((source / "a/inventory.json").read_text())),
        "full_verdict_blocking": full["blocking"], "reduced_verdict_blocking": reduced["blocking"],
        "reduced_record_compares_the_same": same,
        "how_to_compare": "diff_outputs.py --recompare THIS_DIR --policy equivalence-policy.json"}
(target / "REDUCED-RECORD.json").write_text(json.dumps(note, indent=1) + "\n")
print(json.dumps(note))
sys.exit(0 if same else 1)
