#!/usr/bin/env python3
"""Summarize the per-process records written by sitecustomize.py.

Usage: side_audit_summary.py <record directory> <expected source tree>

Exit status 0 when every recorded process imported `learning_os` from the
expected tree, 1 otherwise. A process that never imported `learning_os` is
counted but does not fail the summary.
"""
import json
import sys
from collections import Counter
from pathlib import Path


def main() -> int:
    records = [json.loads(path.read_text(encoding="utf-8"))
               for path in sorted(Path(sys.argv[1]).glob("*.json"))]
    expected = Path(sys.argv[2]).resolve()
    package_roots = Counter(str(Path(r["learning_os_file"]).parent.parent) if r["learning_os_file"] else "<not imported>"
                            for r in records)
    outside = sorted(r["argv0"] for r in records
                     if r["learning_os_file"] and expected not in Path(r["learning_os_file"]).resolve().parents)
    outside_cwd = sorted({r["cwd"] for r in records
                         if Path(r["cwd"]).resolve() != expected
                         and expected not in Path(r["cwd"]).resolve().parents})
    summary = {
        "processes_recorded": len(records),
        "learning_os_imported_from": dict(package_roots),
        "expected_tree": str(expected),
        "processes_importing_from_another_tree": outside,
        "working_directories_outside_expected_tree": outside_cwd,
        "expected_revisions": sorted({str(r["expected_revision"]) for r in records}),
        "verdict": "OK" if records and not outside else "FAIL",
    }
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0 if summary["verdict"] == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
