#!/usr/bin/env python3
"""Phase 0, step 0B: check the downloaded hosted qualification archives locally.

Standard library only. Imports nothing from either repository, so it runs no
repository code. It reads the nine Linux JUnit files, the shard manifest and the
list of test files.

What it measures: testcase counts against the first review's record, that no
testcase failed, the number of skips, that the four mandatory witness families
executed without a skip, that no testcase identity occurs twice, and that every
test file the shard manifest assigns is present in the archives and no other is.

What it does not measure: that the executed test identities are exactly the full
test collection. The hosted gate jobs measured that on Linux. It is inherited.
"""
import argparse
import json
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

def source_file(classname: str | None) -> str | None:
    """The test file a testcase belongs to.

    The archives carry a dotted class name and no file name: `tests.test_x` for a
    module-level test and `tests.test_x.TestClass` for one inside a class. Every
    test module sits directly under `tests/`, so the file is the first two parts.
    """
    parts = (classname or "").split(".")
    return "tests/" + parts[1] + ".py" if len(parts) >= 2 and parts[0] == "tests" else None


MANDATORY = (
    "tests/test_ui_phase3_live_writes.py",
    "tests/test_ui_gateway_recovery.py",
    "tests/test_operations_gate.py",
    "tests/test_contract_differential.py",
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit-dir", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--tests-dir", type=Path, required=True)
    parser.add_argument("--review-hosted", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    shards, cases, skips = {}, [], []
    for path in sorted(args.junit_dir.glob("junit-*.xml")):
        shard = path.name[:-4]
        root = ET.parse(path).getroot()
        results = Counter()
        for case in root.iter("testcase"):
            outcome = ("failure" if case.find("failure") is not None else
                       "error" if case.find("error") is not None else
                       "skipped" if case.find("skipped") is not None else "pass")
            results[outcome] += 1
            record = {"shard": shard, "file": source_file(case.get("classname")),
                      "classname": case.get("classname"), "name": case.get("name")}
            cases.append(record)
            if outcome == "skipped":
                skipped = case.find("skipped")
                skips.append({**record, "type": skipped.get("type"),
                              "message": (skipped.get("message") or "").strip()})
        shards[shard] = {"testcases": sum(results.values()), **dict(results)}

    review = json.loads(args.review_hosted.read_text(encoding="utf-8"))["artifacts"]
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    covered = Counter(f for leg in manifest["legs"].values() for f in leg)
    on_disk = sorted(f"tests/{p.name}" for p in args.tests_dir.glob("test_*.py"))
    executed_files = Counter(case["file"] for case in cases)
    identities = Counter((case["classname"], case["name"]) for case in cases)
    mandatory = {family: {"testcases": sum(1 for c in cases if c["file"] == family),
                          "skipped": sum(1 for c in skips if c["file"] == family)} for family in MANDATORY}

    review_counts = {name: body["testcases"] for name, body in review.items() if name.startswith("junit-")}
    local_counts = {name: body["testcases"] for name, body in shards.items()}
    total_skipped = sum(body.get("skipped", 0) for body in shards.values())
    reasons = Counter(skip["message"] for skip in skips)
    checks = {
        "nine_linux_junit_files": len(shards) == 9,
        "testcase_counts_equal_the_first_review_record": local_counts == review_counts,
        "no_failure_or_error": sum(b.get("failure", 0) + b.get("error", 0) for b in shards.values()) == 0,
        "skipped_testcases_are_44": total_skipped == 44,
        "mandatory_witness_families_ran_without_a_skip": all(m["testcases"] > 0 and m["skipped"] == 0 for m in mandatory.values()),
        "no_testcase_identity_twice": max(identities.values()) == 1,
        "manifest_partitions_tests_directory": sorted(covered) == on_disk and all(
            count == manifest.get("node_shards", {}).get(name, {}).get("count", 1) for name, count in covered.items()),
        "every_assigned_test_file_has_a_testcase": sorted(covered) == sorted(executed_files),
        "every_testcase_maps_to_a_test_file": all(case["file"] in covered for case in cases),
    }
    report = {
        "verdict": "PASS" if all(checks.values()) else "FAIL",
        "checks": checks,
        "linux_junit": local_counts,
        "first_review_record": review_counts,
        "testcases": sum(local_counts.values()),
        "skipped": total_skipped,
        "passed": sum(b.get("pass", 0) for b in shards.values()),
        "mandatory_witness_families": mandatory,
        "test_files_assigned_by_the_manifest": len(covered),
        "test_files_with_a_testcase": len(executed_files),
        "files_assigned_without_a_testcase": sorted(set(covered) - set(executed_files)),
        "skip_reasons": [{"reason": reason, "cases": count} for reason, count in reasons.most_common()],
        "not_measured_here": "The hosted gate jobs proved on Linux that the executed test identities are exactly the full collection, each once. That needs the full test collection and is inherited, not repeated.",
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "archive-verification.json").write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    (args.out / "skip-register.json").write_text(json.dumps(
        {"run": 50737472704, "skipped_testcases": len(skips),
         "reasons": report["skip_reasons"], "cases": sorted(skips, key=lambda s: (s["file"], s["name"]))},
        indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k not in ("linux_junit", "first_review_record")}, indent=1))
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
