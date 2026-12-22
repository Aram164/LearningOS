#!/usr/bin/python3
"""Phase 0: write the two verification registers.

`known-baseline-defects.json` lists the UI population defects the ticket names.
Nothing is fixed. `invariant-witness-map.json` maps each campaign-relevant
invariant to the test files the planning archive names as its witness, and states
whether each Core file passed in the hosted run. The invariant identifiers are
the planning archive's shorthand, with the meaning that archive gives them.
"""
from __future__ import annotations

import argparse
import json
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

DEFECTS = [
    {"id": "UI-POP-1", "status": "KNOWN_DEFECT", "file": "src/features/atlas/topics.ts", "lines": "108-112",
     "what": "The Topics model loops over every identity in the graph, retired concepts included, so a retired concept "
             "is still counted as unassigned.",
     "evidence": "First review, FINDINGS.md section 2 and evidence/population.json at 91b8ff80: after the fixture's only "
                 "unassigned concept was retired, the store and the ordinary filter held 4 live concepts and the graph "
                 "kept 5 identities, and Topics still listed the retired concept as unassigned.",
     "target_phase": "Phase 3 Track 3-I"},
    {"id": "UI-POP-2", "status": "KNOWN_DEFECT", "file": "src/designs/study-desk/atlas.ts", "lines": "388-394, 602-630",
     "what": "The Study Desk Atlas header counts concepts from the graph population, which keeps retired identities, "
             "instead of from the live population used for browsing.",
     "evidence": "Read at 91b8ff80 in Phase 0: both places call graph.concepts. The first review names 388-394 and "
                 "602-615; the ticket names 602-630. Phase 0 recorded the wider range.",
     "target_phase": "Phase 3 Track 3-I"},
    {"id": "UI-POP-3", "status": "KNOWN_DEFECT_NOT_REPRODUCED", "file": "src/features/atlas/relation-editor.ts", "lines": "275-280",
     "what": "The relation editor's concept picker draws from the graph population while the search box is empty and "
             "from the store's live search once something is typed, so the same picker shows two different populations.",
     "evidence": "Read at 91b8ff80 in Phase 0. The first review's fixture did not exercise this picker. The ticket "
                 "lists the site; the behavior has not been reproduced.",
     "target_phase": "Phase 3 Track 3-I, after Phase 1 confirms the behavior"},
]

INVARIANTS = [
    ("KN-01", "concept identity", ["tests/test_concept_create.py"], []),
    ("KN-02", "a concept has several topics", ["tests/test_concept_topics_revise.py"], ["witness"]),
    ("KN-03", "the first topic is the primary one", ["tests/test_concept_topics_revise.py"], ["witness"]),
    ("KN-04", "historical relation evidence is kept", ["tests/test_concept_graph.py", "tests/test_atlas_boards.py"], []),
    ("CUR-01", "curriculum membership comes from evidence only", ["tests/test_module_concept_atlas.py"], ["witness"]),
    ("CUR-02", "reverse indexes agree with the edges", ["tests/test_module_concept_atlas.py"], ["witness"]),
    ("NOTE-01", "fragments of different courses stay distinct", [], ["ui:tests/dashboard/study-desk-notes-view.js"]),
    ("MAT-01", "placements do not depend on each other", [], ["ui:tests/dashboard/study-desk-materials.js"]),
    ("PR-01", "a changed answer invalidates its verification", ["tests/test_practice_verification.py"], ["witness"]),
    ("TX-01", "a stale write is refused", ["tests/test_reviewed_gateway_enforcement.py", "tests/test_gateway_v2.py"], ["witness"]),
    ("TX-02", "a replayed write changes nothing", ["tests/test_gateway_v2.py", "tests/test_transactions.py"], ["witness"]),
    ("TX-03", "recovery is sound", ["tests/test_transaction_faults.py", "tests/test_recovery_conflicts.py"], []),
    ("UI-01", "Back returns to the previous view", [], ["ui:tests/dashboard/study-desk-back.js"]),
    ("UI-02", "panes are independent", [], ["ui:tests/dashboard/active-leaf-navigation.js"]),
    ("UI-03", "completeness counts are right", [], ["ui:tests/dashboard/study-desk-atlas-completeness.js", "defect"]),
    ("CT-01", "the Python and UI contracts agree", ["tests/test_contract_differential.py"], []),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "ui", "junit-dir", "witness-nodeids", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    status = defaultdict(Counter)
    for path in sorted(args.junit_dir.glob("junit-*.xml")):
        for case in ET.parse(path).getroot().iter("testcase"):
            parts = (case.get("classname") or "").split(".")
            if len(parts) >= 2:
                status["tests/" + parts[1] + ".py"]["testcases"] += 1
                if case.find("failure") is None and case.find("error") is None and case.find("skipped") is None:
                    status["tests/" + parts[1] + ".py"]["passed"] += 1
                if case.find("skipped") is not None:
                    status["tests/" + parts[1] + ".py"]["skipped"] += 1
    registry = (args.ui / "tests/test-dashboard.js").read_text(encoding="utf-8")
    witness = args.witness_nodeids.read_text(encoding="utf-8").split()
    rows = []
    for identifier, meaning, core_files, others in INVARIANTS:
        row = {"id": identifier, "invariant": meaning, "core_witnesses": [], "ui_witnesses": [], "witness_cases_of_this_phase": []}
        for file in core_files:
            present, hosted = (args.core / file).is_file(), status.get(file, {})
            row["core_witnesses"].append({"file": file, "present": present, "hosted_run_50737472704": dict(hosted) or "not executed"})
        for other in others:
            if other.startswith("ui:"):
                file = other[3:]
                row["ui_witnesses"].append({"file": file, "present": (args.ui / file).is_file(),
                                            "registered_in_tests/test-dashboard.js": bool(re.search(r"['\"]" + re.escape(Path(file).stem) + r"['\"]", registry)),
                                            "hosted_ui_ci_run_50737455784": "inherited. Phase 0 did not run UI suites."})
        if "witness" in others:
            row["witness_cases_of_this_phase"] = [node for node in witness if "topic_revision" in node]
            row["witness_cases_ran"] = "on this machine only: 16 passed in tests/test_concept_topics_revise.py. Not hosted."
        executed = [w for w in row["core_witnesses"] if w["hosted_run_50737472704"].get("passed")]
        if "defect" in others:
            row["status"] = "KNOWN_DEFECT"
            row["reason"] = "The suite passes and the defect is present. See known-baseline-defects.json UI-POP-1 and UI-POP-2."
        elif executed and all(w["hosted_run_50737472704"].get("passed") == w["hosted_run_50737472704"].get("testcases") for w in row["core_witnesses"]):
            row["status"] = "COVERED_AND_EXECUTED" if not row["witness_cases_of_this_phase"] else "COVERED_AND_EXECUTED_AND_EXTENDED_LOCALLY"
        elif row["ui_witnesses"]:
            row["status"] = "UI_WITNESS_HOSTED_INHERITED"
        else:
            row["status"] = "NOT_COVERED_BY_A_CORE_WITNESS"
        rows.append(row)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "known-baseline-defects.json").write_text(json.dumps({
        "schema": "architecture-consolidation/known-baseline-defects/1", "ui_revision": "91b8ff80fdbdce21cd517fc1bfafa4de3ce46645",
        "rule": "Recorded, not fixed. Phase 0 changes no production code.",
        "defects": DEFECTS}, indent=1) + "\n", encoding="utf-8")
    (args.out / "invariant-witness-map.json").write_text(json.dumps({
        "schema": "architecture-consolidation/invariant-witness-map/1",
        "source_of_identifiers": "LearningOS_Architecture_Consolidation_Phases_0-3.zip, member 01, table 'Behavior | Starting witness'",
        "method": "A Core witness counts as executed when every one of its cases passed in the hosted run. UI witnesses were "
                  "not run in Phase 0; their result is inherited from the hosted UI run.",
        "invariants": rows}, indent=1) + "\n", encoding="utf-8")
    for row in rows:
        core = ",".join("%s %s" % (w["file"].split("/")[-1][5:-3], w["hosted_run_50737472704"].get("passed", "-") if isinstance(w["hosted_run_50737472704"], dict) else "-") for w in row["core_witnesses"]) or "-"
        ui = ",".join(w["file"].split("/")[-1] + ("" if w["registered_in_tests/test-dashboard.js"] else " (NOT REGISTERED)") for w in row["ui_witnesses"]) or "-"
        print("%-6s %-42s %-42s core: %s | ui: %s" % (row["id"], row["status"], row["invariant"], core, ui))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
