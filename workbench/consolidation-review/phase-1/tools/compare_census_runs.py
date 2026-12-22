#!/usr/bin/env python3
"""Phase 1, Stage 1A-1: compare the two runs of the concept census. Read-only.

    compare_census_runs.py BASELINE_JSON CANDIDATE_JSON OUTPUT_JSON

The concept records and the figures of the two runs must be identical. The run
records may differ only in what names a tree: root, revision, the path of the
learning_os package, the working directory and the time of the check.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

TREE_KEYS = ("root", "revision", "learning_os_package", "working_directory")
RUN_KEYS = {"checked_at_utc", *TREE_KEYS}

baseline, candidate, output = (Path(argument) for argument in sys.argv[1:4])
first, second = (json.loads(path.read_text(encoding="utf-8")) for path in (baseline, candidate))
runs = {"baseline": first, "candidate": second}
report = {
    "runs": {name: {key: run["run"][key] for key in TREE_KEYS} for name, run in runs.items()},
    "concepts_compared": len(first["concepts"]),
    "concepts_identical": first["concepts"] == second["concepts"],
    "figures_identical": first["figures"] == second["figures"],
    "figure_checks_all_match": {name: all(check["matches"] for check in run["figure_checks"]) for name, run in runs.items()},
    "run_keys_that_differ": sorted(key for key in first["run"] if first["run"][key] != second["run"].get(key)),
    "run_keys_allowed_to_differ": sorted(RUN_KEYS),
    "snapshot_id": {name: run["manifest"]["snapshot_id"] for name, run in runs.items()},
    "manifest_sha256": {name: run["manifest"]["sha256"] for name, run in runs.items()},
    "concept_records_sha256": {
        name: hashlib.sha256(json.dumps(run["concepts"], sort_keys=True).encode("utf-8")).hexdigest()
        for name, run in runs.items()},
}
report["verdict"] = "OK" if (report["concepts_identical"] and report["figures_identical"]
                             and all(report["figure_checks_all_match"].values())
                             and set(report["run_keys_that_differ"]) <= RUN_KEYS) else "DIFFERENT"
output.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
print(json.dumps(report, indent=1))
sys.exit(0 if report["verdict"] == "OK" else 1)
