"""The move of his existing records into the diary, PLAN-ABOUT-HIM, and module.create (ADR-038)."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from gateway_helpers import (
    approved_v2_call,
    as_he_sees,
    file_sha256,
)
from repo_builders import add_curriculum, write_yaml

from learning_os.app.lock import operator_lock
from learning_os.derive.abilities import ability_fingerprint
from learning_os.derive.learning_runtime import (
    compile_requirement,
    requirement_fingerprint,
)
from learning_os.derive.validation import validate
from learning_os.domain.personal import APART_SINCE, LEDGERS
from learning_os.store.diary import DiaryStore
from learning_os.store.loader import load_repo
from learning_os.store.personal import his_part, ledger_text, load_joined

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS = REPO_ROOT / "tools"
MIGRATION_SCRIPT = TOOLS / "migrations" / "private_progress_v76.py"

if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from migrations import private_progress_v76 as move_tool  # noqa: E402

UNIT = "unit-demo-l01"
MAP = "study-map-demo-l01"
STEP = "stage-demo"
MODULE = "module-demo"


def _build_full_library(root: Path, *, with_comments: bool = False) -> Path:
    """A small valid library containing every kind of record ADR-038 moves."""
    add_curriculum(root)

    # Add an ability registry so ability-observations.jsonl validates cleanly.
    conditions = ["independent setup"]
    ability_data = {
        "abilities": [{
            "id": "ability-demo-ols",
            "title": "Derive expected value",
            "claim": "Derive expected value from definition.",
            "conditions": conditions,
            "evidence_spec": ["correct derivation"],
            "concept_ids": ["concept-expected-value"],
            "module_ids": [MODULE],
            "preparation_routes": [],
            "review": {
                "state": "reviewed",
                "reviewed_by": "fixture",
                "reviewed_on": "2026-09-23",
            },
        }],
        "bridges": [],
    }
    write_yaml(root / "knowledge/abilities.yaml", ability_data)

    # Give the study map two stages, detour, source feedback, completed date,
    # runtime_target, draft shelving, and non-first current_stage.
    note_rel2 = f"curriculum/modules/{MODULE}/units/{UNIT}/stages/stage-second/notes.md"
    (root / note_rel2).parent.mkdir(parents=True, exist_ok=True)
    (root / note_rel2).write_text("", encoding="utf-8")

    map_path = root / f"curriculum/modules/{MODULE}/units/{UNIT}/study-map.yaml"
    study_map = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    study_map["status"] = "active"
    study_map["current_stage"] = "stage-second"
    study_map["shelving"] = {"state": "draft", "summary": "Personal shelving draft."}
    study_map["detours"] = [{
        "id": "detour-prereq",
        "title": "Review summation notation",
        "spawned_by_stage": STEP,
        "classification": "helpful-now",
        "status": "open",
        "return_to_stage": STEP,
    }]
    stage0 = study_map["stages"][0]
    stage0["status"] = "complete"
    stage0["completed"] = "2026-08-12"
    stage0["concepts"] = ["concept-expected-value"]
    stage0["detour_id"] = "detour-prereq"
    stage0["source_feedback"] = [{
        "source_id": "source-demo-book",
        "resource_id": "resource-demo-book-ch01",
        "feedback": "helpful",
        "note": "Clear derivation.",
        "recorded": "2026-08-11",
    }]
    stage0["runtime_target"] = {
        "concept": "concept-expected-value",
        "capability": {"kind": "derive", "operands": ["expected value"]},
        "conditions": ["finite support"],
        "evidence_spec": ["full derivation"],
    }
    stage1 = copy.deepcopy(stage0)
    stage1["id"] = "stage-second"
    stage1["title"] = "Apply expected value"
    stage1["status"] = "active"
    stage1["working_note"] = note_rel2
    stage1.pop("completed", None)
    stage1.pop("detour_id", None)
    stage1.pop("runtime_target", None)
    stage1["source_feedback"] = []
    study_map["stages"] = [stage0, stage1]
    write_yaml(map_path, study_map)

    # Give module-demo a passing attempt + grade as well (already has semester, status, examination, attempts).
    mod_path = root / f"curriculum/modules/{MODULE}/module.yaml"
    mod = yaml.safe_load(mod_path.read_text(encoding="utf-8"))
    mod["status"] = "completed"
    mod["grade"] = 1.7
    mod["attempts"] = [
        {"termin": 1, "date": "2026-07-27", "result": "withdrawn"},
        {"termin": 2, "date": "2026-10-09", "result": "passed", "grade": 1.7},
    ]
    write_yaml(mod_path, mod)

    if with_comments:
        for rel in (
            f"curriculum/modules/{MODULE}/module.yaml",
            f"curriculum/modules/{MODULE}/units/{UNIT}/unit.yaml",
            f"curriculum/modules/{MODULE}/units/{UNIT}/study-map.yaml",
            "curriculum/programs/program-bachelors.yaml",
        ):
            p = root / rel
            p.write_text("# Top header comment — keep byte for byte\n" + p.read_text(encoding="utf-8")
                         + "# Trailing comment — keep byte for byte\n", encoding="utf-8")

    # Populate all three workspace ledger files with schema-valid rows.
    repo = load_repo(root)
    req = compile_requirement(stage0, UNIT, MODULE)
    ws_dir = root / "work/active/workspace-demo"
    obs_row = {
        "id": "observation-demo-1",
        "requirement": req["id"],
        "requirement_sha256": requirement_fingerprint(req),
        "activity": "derived formula",
        "result": "correct",
        "assistance": "none",
        "conditions": ["finite support"],
        "evidence_tags": ["full derivation"],
        "timestamp": "2026-08-12T10:00:00Z",
    }
    sr_row = {
        "id": "stage-result-demo-1",
        "unit": UNIT,
        "stage": STEP,
        "activity": "worked example",
        "result": "partial",
        "note": "Needed algebra check.",
        "timestamp": "2026-08-12T11:00:00Z",
    }
    ab = repo.abilities["ability-demo-ols"]
    ab_row = {
        "id": "ability-observation-demo-1",
        "ability_id": "ability-demo-ols",
        "ability_sha256": ability_fingerprint(ab),
        "claim": "Derived from definition.",
        "work_ref": "conversation://demo/work-1",
        "confirmation_ref": "conversation://demo/conf-1",
        "activity": "derivation",
        "result": "correct",
        "timestamp": "2026-08-12T12:00:00Z",
        "conditions": ab["conditions"],
        "evidence_tags": ab["evidence_spec"],
        "assistance": "none",
        "confirmed_by": "learner",
    }
    (ws_dir / "observations.jsonl").write_text(json.dumps(obs_row) + "\n", encoding="utf-8")
    (ws_dir / "stage-results.jsonl").write_text(json.dumps(sr_row) + "\n", encoding="utf-8")
    (ws_dir / "ability-observations.jsonl").write_text(json.dumps(ab_row) + "\n", encoding="utf-8")

    # Ensure coordination has personal values in its sections.
    coord = root / "work/COORDINATION.md"
    coord.write_text(
        "---\nid: coordination\ntype: coordination\n---\n\n# Coordination\n\n"
        "## Commitments\n\nFinish demo lecture by Friday.\n\n"
        "## Priorities\n\nExpected value before variance.\n\n"
        "## Dependencies\n\nWait for slide corrections.\n\n"
        "## Deferrals\n\nDeferred bonus sheet.\n",
        encoding="utf-8",
    )

    return root


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and not {".git", "__pycache__", "diagnostics"} & set(path.parts)
    }


def _count_diary_events(root: Path) -> list[dict]:
    return [ev for batch in DiaryStore(root).read_batches() for ev in batch["events"]]


# --------------------------------------------------------------------------
# 1. Count only
# --------------------------------------------------------------------------


def test_count_only_writes_nothing_and_leaks_no_values_or_paths(mini_repo: Path):
    _build_full_library(mini_repo)
    before_files = _snapshot_tree(mini_repo)
    report = move_tool.run(mini_repo)
    assert report["ok"] is True
    assert report["moved"] is False
    assert report["already_private"] is False
    assert isinstance(report["digest"], str) and len(report["digest"]) == 64
    assert int(report["files"]) >= 8
    assert int(report["facts_to_keep"]) >= 15
    assert set(report.keys()) == {"ok", "moved", "digest", "files", "facts_to_keep", "already_private"}
    text = json.dumps(report)
    for forbidden in ("Finish demo lecture", "Do the demo thing", "sose-2026", "module.yaml", "observations.jsonl"):
        assert forbidden not in text
    assert _snapshot_tree(mini_repo) == before_files
    assert not DiaryStore(mini_repo).log_path.exists()


# --------------------------------------------------------------------------
# 2. Whole move on every kind of record + comments preserved byte for byte
# --------------------------------------------------------------------------


def test_whole_move_preserves_meaning_comments_and_validates_clean(mini_repo: Path):
    _build_full_library(mini_repo, with_comments=True)
    before = move_tool.parts(load_joined(mini_repo))
    # Pre-check: fixture itself validates with 0 errors.
    pre_errors = [i for i in validate(load_repo(mini_repo), online=False) if i.severity == "E"]
    assert pre_errors == [], pre_errors

    counted = move_tool.run(mini_repo)
    applied = move_tool.run(mini_repo, approved=str(counted["digest"]))
    assert applied["ok"] is True, applied
    assert applied["moved"] is True
    assert applied["receipt"]
    assert (mini_repo / str(applied["receipt"])).is_file()
    assert (mini_repo / APART_SINCE).is_file()
    assert not (mini_repo / "curriculum/resume.yaml").exists()

    # Every record reads identically after the move.
    after = load_joined(mini_repo)
    assert move_tool.differences(before, after) == []

    # Validation has 0 errors (both plan alone and joined).
    post_errors = [i for i in validate(load_repo(mini_repo), online=False) if i.severity == "E"]
    assert post_errors == [], post_errors

    # All three public ledger files are empty, while joined ledger_text still returns their rows.
    ws_dir = mini_repo / "work/active/workspace-demo"
    for name in LEDGERS:
        ledger = ws_dir / name
        assert ledger.read_text(encoding="utf-8") == ""
        rows = [json.loads(line) for line in ledger_text(after, ledger).splitlines() if line.strip()]
        assert len(rows) == 1

    # Comments and untouched lines in YAML are byte for byte the same.
    for rel in (
        f"curriculum/modules/{MODULE}/module.yaml",
        f"curriculum/modules/{MODULE}/units/{UNIT}/unit.yaml",
        f"curriculum/modules/{MODULE}/units/{UNIT}/study-map.yaml",
        "curriculum/programs/program-bachelors.yaml",
    ):
        raw = (mini_repo / rel).read_text(encoding="utf-8")
        assert raw.startswith("# Top header comment — keep byte for byte\n"), rel
        assert raw.endswith("# Trailing comment — keep byte for byte\n"), rel
    assert "scope: The lecture as taught.\n" in (
        mini_repo / f"curriculum/modules/{MODULE}/units/{UNIT}/unit.yaml"
    ).read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# 3. Diary already knows a newer value
# --------------------------------------------------------------------------


def test_newer_diary_value_wins_and_stays(mini_repo: Path):
    _build_full_library(mini_repo)
    # Record a newer status for stage-second and module-demo in the diary before the move.
    proc = approved_v2_call(
        mini_repo,
        capability="stage.progress.update",
        payload={"unit_id": UNIT, "stage_id": "stage-second", "status": "paused"},
        artifact_ids=[UNIT, MAP],
        idempotency_key="newer-stage-status",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert as_he_sees(mini_repo).study_maps[MAP].data["stages"][1]["status"] == "paused"

    before = move_tool.parts(load_joined(mini_repo))
    counted = move_tool.run(mini_repo)
    applied = move_tool.run(mini_repo, approved=str(counted["digest"]))
    assert applied["ok"] is True, applied

    after = load_joined(mini_repo)
    assert move_tool.differences(before, after) == []
    assert after.study_maps[MAP].data["stages"][1]["status"] == "paused"
    # Public file has the plan default ("pending"), not "active" or "paused".
    public_stage1 = load_repo(mini_repo).study_maps[MAP].data["stages"][1]
    assert public_stage1["status"] == "pending"


# --------------------------------------------------------------------------
# 4. Second run after success is a no-op and leaves the diary unchanged
# --------------------------------------------------------------------------


def test_second_run_after_success_is_noop_and_diary_unchanged(mini_repo: Path):
    _build_full_library(mini_repo)
    counted = move_tool.run(mini_repo)
    applied = move_tool.run(mini_repo, approved=str(counted["digest"]))
    assert applied["ok"] is True and applied["moved"] is True

    diary_before = DiaryStore(mini_repo).log_path.read_bytes()
    files_before = _snapshot_tree(mini_repo)

    again_count = move_tool.run(mini_repo)
    assert again_count["ok"] is True
    assert again_count["already_private"] is True
    assert again_count["moved"] is False
    assert again_count["files"] == 0
    assert again_count["facts_to_keep"] == 0

    again_apply = move_tool.run(mini_repo, approved=str(again_count["digest"]))
    assert again_apply["ok"] is True
    assert again_apply["already_private"] is True
    assert again_apply["moved"] is False

    assert DiaryStore(mini_repo).log_path.read_bytes() == diary_before
    assert _snapshot_tree(mini_repo) == files_before


# --------------------------------------------------------------------------
# 5. Interruption at every single file write (and right after diary write)
# --------------------------------------------------------------------------


def test_ledger_row_in_both_file_and_diary_is_not_doubled(mini_repo: Path):
    """Gap 1: if a row stands in both file and diary, ledger_text and plan_move deduplicate it."""
    _build_full_library(mini_repo)
    ws_dir = mini_repo / "work/active/workspace-demo"
    before = move_tool.parts(load_joined(mini_repo))

    # Simulate the exact state after keep_beside wrote the rows, before files cleared.
    move = move_tool.plan_move(load_repo(mini_repo), his_part(mini_repo, whole=True))
    events = [c.event(f"sim:{i}", "2026-08-15") for i, c in enumerate(move.changes)]
    DiaryStore(mini_repo).commit_batch({
        "v": 1,
        "op_id": "sim-interrupted-move",
        "intent_sha256": move.digest(mini_repo),
        "source": "operator",
        "events": events,
    })

    mid = load_joined(mini_repo)
    assert move_tool.differences(before, mid) == []
    for name in LEDGERS:
        rows = [json.loads(line) for line in ledger_text(mid, ws_dir / name).splitlines() if line.strip()]
        assert len(rows) == 1, name

    # Next plan_move must not re-add any already-kept row or field.
    second_move = move_tool.plan_move(load_repo(mini_repo), his_part(mini_repo, whole=True))
    assert second_move.changes == []

    # And running the move tool completes cleanly with zero duplication.
    applied = move_tool.run(mini_repo, approved=move.digest(mini_repo))
    assert applied["ok"] is True and applied["moved"] is True
    assert move_tool.differences(before, load_joined(mini_repo)) == []
    row_events = [ev for ev in _count_diary_events(mini_repo) if ev["kind"] == "row"]
    assert len(row_events) == 3


def test_interruption_at_every_file_write_reconciles_and_finishes_once(
    mini_repo: Path, tmp_path: Path,
):
    """Interrupt at every atomic_write_bytes call and right after DiaryStore.commit_batch."""
    _build_full_library(mini_repo)
    original_before = move_tool.parts(load_joined(mini_repo))
    digest = str(move_tool.run(mini_repo)["digest"])

    wrapper = tmp_path / "crash_move.py"
    wrapper.write_text(
        f"""
import os, sys
sys.path.insert(0, {str(TOOLS)!r})
from learning_os.store import transactions
from learning_os.store.diary import DiaryStore
from migrations import private_progress_v76

mode = sys.argv[1]
target = int(sys.argv[2])
root = sys.argv[3]
digest = sys.argv[4]

if mode == "write":
    orig = transactions.atomic_write_bytes
    count = 0
    def crash_write(path, content):
        global count
        orig(path, content)
        count += 1
        if count == target:
            os._exit(77)
    transactions.atomic_write_bytes = crash_write
elif mode == "after_diary":
    orig = DiaryStore.commit_batch
    def crash_diary(self, batch_input):
        res = orig(self, batch_input)
        os._exit(77)
    DiaryStore.commit_batch = crash_diary

sys.exit(private_progress_v76.main(["--root", root, "--apply", digest]))
""",
        encoding="utf-8",
    )

    # First discover total atomic_write_bytes calls on a probe copy.
    probe_parent = tmp_path / "probe_run"
    probe_root = probe_parent / "repository"
    shutil.copytree(mini_repo, probe_root)
    count_probe = subprocess.run(
        [sys.executable, "-c", f"""
import sys; sys.path.insert(0, {str(TOOLS)!r})
from learning_os.store import transactions
from migrations import private_progress_v76
n = 0
orig = transactions.atomic_write_bytes
def counted(p, c):
    global n; n += 1; return orig(p, c)
transactions.atomic_write_bytes = counted
rc = private_progress_v76.main(["--root", {str(probe_root)!r}, "--apply", {digest!r}])
assert rc == 0, rc
print("WRITES=" + str(n))
"""],
        capture_output=True, text=True, check=True,
    )
    total_writes = int([ln for ln in count_probe.stdout.splitlines() if ln.startswith("WRITES=")][0].split("=")[1])
    assert total_writes >= 10

    cases = [("after_diary", 0)] + [("write", i) for i in range(1, total_writes + 1)]
    crashes_hit = 0
    for idx, (mode, step) in enumerate(cases):
        case_parent = tmp_path / f"case_{idx}_{mode}_{step}"
        case_root = case_parent / "repository"
        shutil.copytree(mini_repo, case_root)

        crashed = subprocess.run(
            [sys.executable, str(wrapper), mode, str(step), str(case_root), digest],
            capture_output=True, text=True, timeout=120,
        )
        assert crashed.returncode == 77, f"{mode}/{step}: rc={crashed.returncode} {crashed.stdout} {crashed.stderr}"
        crashes_hit += 1

        # After interruption: reading via operator_lock (or CLI) either reads identically or reports unreadable.
        with operator_lock(case_root):
            mid = load_joined(case_root)
            if mid.private_problem is None:
                assert move_tool.differences(original_before, mid) == [], f"diff after crash at {mode}/{step}"

        # A second run finishes cleanly.
        resumed = subprocess.run(
            [sys.executable, str(MIGRATION_SCRIPT), "--root", str(case_root), "--apply", digest],
            capture_output=True, text=True, timeout=120,
        )
        assert resumed.returncode == 0, f"resume failed at {mode}/{step}: {resumed.stdout} {resumed.stderr}"
        report = json.loads(resumed.stdout)
        assert report["ok"] is True

        # Final state: identical readings, 0 validation errors, marker exists, every fact & row in diary once.
        final = load_joined(case_root)
        assert move_tool.differences(original_before, final) == []
        assert [i for i in validate(load_repo(case_root), online=False) if i.severity == "E"] == []
        assert (case_root / APART_SINCE).is_file()

        events = _count_diary_events(case_root)
        field_keys = [(ev["record"], ev["field"]) for ev in events if ev["kind"] == "field"]
        row_keys = [(ev["record"], json.dumps(ev["value"], sort_keys=True, ensure_ascii=False))
                    for ev in events if ev["kind"] == "row"]
        assert len(field_keys) == len(set(field_keys)), f"duplicate field at {mode}/{step}"
        assert len(row_keys) == len(set(row_keys)), f"duplicate row at {mode}/{step}"
        assert len(row_keys) == 3

    assert crashes_hit == len(cases)


# --------------------------------------------------------------------------
# 6. Refusals: changed library, closed diary, older diary
# --------------------------------------------------------------------------


def test_refused_when_library_changed_between_count_and_apply(mini_repo: Path):
    _build_full_library(mini_repo)
    digest = str(move_tool.run(mini_repo)["digest"])
    # Change a file touched by the move before applying the old digest.
    unit = mini_repo / f"curriculum/modules/{MODULE}/units/{UNIT}/unit.yaml"
    unit.write_text(
        unit.read_text(encoding="utf-8").replace("The lecture as taught.", "Edited scope."),
        encoding="utf-8",
    )
    before_files = _snapshot_tree(mini_repo)

    res = move_tool.run(mini_repo, approved=digest)
    assert res["ok"] is False and res["moved"] is False
    assert "changed since this move was approved" in str(res["error"])
    assert _snapshot_tree(mini_repo) == before_files
    assert not DiaryStore(mini_repo).log_path.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores chmod 0")
def test_refused_when_diary_closed(mini_repo: Path):
    _build_full_library(mini_repo)
    # Create a diary file and close it.
    proc = approved_v2_call(
        mini_repo,
        capability="workspace.next-action.update",
        payload={"workspace_id": "workspace-demo", "next_action": "Pre-existing note."},
        artifact_ids=["workspace-demo"],
        idempotency_key="seed-for-close",
    )
    assert proc.returncode == 0
    log = DiaryStore(mini_repo).log_path
    before_files = _snapshot_tree(mini_repo)
    log.chmod(0)
    try:
        res = move_tool.run(mini_repo, approved="0" * 64)
        assert res["ok"] is False and res["moved"] is False
        assert "cannot be read" in str(res["error"])
        assert _snapshot_tree(mini_repo) == before_files
    finally:
        log.chmod(0o600)


def test_refused_when_diary_older_than_this_mac_remembers(mini_repo: Path):
    _build_full_library(mini_repo)
    # Initialize an isolated git repo so diary-mark.json lives inside mini_repo/.git/learningos/.
    subprocess.run(["git", "init", "-q", str(mini_repo)], check=True)
    # Make two private saves so the Mac's diary mark remembers seq=2.
    for key, text in (("older-1", "First action."), ("older-2", "Second action.")):
        proc = approved_v2_call(
            mini_repo,
            capability="workspace.next-action.update",
            payload={"workspace_id": "workspace-demo", "next_action": text},
            artifact_ids=["workspace-demo"],
            idempotency_key=key,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
    log = DiaryStore(mini_repo).log_path
    first_line = log.read_bytes().splitlines(keepends=True)[0]
    # Replace the diary with the older 1-save snapshot without touching the mark.
    log.write_bytes(first_line)
    before_files = _snapshot_tree(mini_repo)

    res = move_tool.run(mini_repo, approved="0" * 64)
    assert res["ok"] is False and res["moved"] is False
    assert "older copy" in str(res["error"])
    assert _snapshot_tree(mini_repo) == before_files


# --------------------------------------------------------------------------
# 7. Rule PLAN-ABOUT-HIM for every kind of record, silent before marker, no value leaked
# --------------------------------------------------------------------------


def test_plan_about_him_rule_silent_without_marker_and_catches_every_record_without_leaking_value(
    mini_repo: Path,
):
    _build_full_library(mini_repo)

    # Plant distinct canary values that must never appear in validation error messages.
    canaries = {
        "stage": "CANARY-STAGE-FEEDBACK-991",
        "map": "CANARY-MAP-SHELVING-992",
        "module": "CANARY-MODULE-NOTE-993",
        "program": "CANARY-SEMESTER-TITLE-994",
        "workspace": "CANARY-NEXT-ACTION-995",
        "coordination": "CANARY-COORD-COMMIT-996",
        "obs": "CANARY-OBS-ACT-997",
        "sr": "CANARY-SR-NOTE-998",
        "ab": "CANARY-AB-CLAIM-999",
    }
    map_path = mini_repo / f"curriculum/modules/{MODULE}/units/{UNIT}/study-map.yaml"
    sm = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    sm["shelving"] = {"state": "draft", "summary": canaries["map"]}
    sm["stages"][0]["source_feedback"][0]["note"] = canaries["stage"]
    write_yaml(map_path, sm)

    mod_path = mini_repo / f"curriculum/modules/{MODULE}/module.yaml"
    mod = yaml.safe_load(mod_path.read_text(encoding="utf-8"))
    mod["attempts"][1]["notes"] = canaries["module"]
    write_yaml(mod_path, mod)

    prog_path = mini_repo / "curriculum/programs/program-bachelors.yaml"
    prog = yaml.safe_load(prog_path.read_text(encoding="utf-8"))
    prog["semesters"][0]["title"] = canaries["program"]
    write_yaml(prog_path, prog)

    ws_path = mini_repo / "work/active/workspace-demo/CONTEXT.md"
    ws_path.write_text(
        ws_path.read_text(encoding="utf-8").replace("Do the demo thing.", canaries["workspace"]),
        encoding="utf-8",
    )
    coord_path = mini_repo / "work/COORDINATION.md"
    coord_path.write_text(
        coord_path.read_text(encoding="utf-8").replace("Finish demo lecture by Friday.", canaries["coordination"]),
        encoding="utf-8",
    )
    ws_dir = mini_repo / "work/active/workspace-demo"
    for fname, key, field in (
        ("observations.jsonl", "obs", "activity"),
        ("stage-results.jsonl", "sr", "note"),
        ("ability-observations.jsonl", "ab", "claim"),
    ):
        row = json.loads((ws_dir / fname).read_text(encoding="utf-8").strip())
        row[field] = canaries[key]
        (ws_dir / fname).write_text(json.dumps(row) + "\n", encoding="utf-8")

    # Without marker file: PLAN-ABOUT-HIM is silent.
    before_issues = [i for i in validate(load_repo(mini_repo), online=False) if i.code == "PLAN-ABOUT-HIM"]
    assert before_issues == []

    # With marker file: PLAN-ABOUT-HIM fires on every single kind of record.
    marker = mini_repo / APART_SINCE
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(move_tool.MARKER.format(day="2027-01-02"), encoding="utf-8")

    issues = [i for i in validate(load_repo(mini_repo), online=False) if i.code == "PLAN-ABOUT-HIM"]
    assert all(i.severity == "E" for i in issues)
    messages = "\n".join(i.message for i in issues)
    paths = {i.path for i in issues}

    # Every record kind is reported.
    assert any(f"stage:{UNIT}/{STEP}: 'status'" in i.message for i in issues)
    assert any(f"stage:{UNIT}/{STEP}: 'completed'" in i.message for i in issues)
    assert any(f"stage:{UNIT}/{STEP}: 'source_feedback'" in i.message for i in issues)
    assert any(f"stage:{UNIT}/{STEP}: 'detour_id'" in i.message for i in issues)
    assert any(f"map:{UNIT}: 'status'" in i.message for i in issues)
    assert any(f"map:{UNIT}: 'current_stage'" in i.message for i in issues)
    assert any(f"map:{UNIT}: 'detours'" in i.message for i in issues)
    assert any(f"map:{UNIT}: 'shelving'" in i.message for i in issues)
    assert any(f"unit:{UNIT}: 'status'" in i.message for i in issues)
    assert any(f"module:{MODULE}: 'status'" in i.message for i in issues)
    assert any(f"module:{MODULE}: 'semester'" in i.message for i in issues)
    assert any(f"module:{MODULE}: 'examination'" in i.message for i in issues)
    assert any(f"module:{MODULE}: 'attempts'" in i.message for i in issues)
    assert any(f"module:{MODULE}: 'grade'" in i.message for i in issues)
    assert any("program:program-bachelors: 'semesters'" in i.message for i in issues)
    assert any("section 'Next Action'" in i.message for i in issues)
    for heading in ("Commitments", "Priorities", "Dependencies", "Deferrals"):
        assert any(f"section '{heading}'" in i.message for i in issues)
    for name in LEDGERS:
        assert f"work/active/workspace-demo/{name}" in paths
    assert "curriculum/resume.yaml" in paths

    # No message ever leaks any personal value.
    for canary in canaries.values():
        assert canary not in messages


# --------------------------------------------------------------------------
# 8. module.create splits plan and private fields, refuses academic without semester
# --------------------------------------------------------------------------


def test_module_create_splits_personal_fields_and_refuses_academic_without_semester(
    mini_repo: Path,
):
    add_curriculum(mini_repo)
    # Activate the post-move rule so we prove module.create satisfies PLAN-ABOUT-HIM too.
    counted = move_tool.run(mini_repo)
    assert move_tool.run(mini_repo, approved=str(counted["digest"]))["ok"] is True

    pkg_dir = mini_repo.parent / "drafts"
    pkg_dir.mkdir(exist_ok=True)
    full_pkg = pkg_dir / "module-new.yaml"
    full_pkg.write_text(
        yaml.safe_dump({
            "module": {
                "id": "module-new-course",
                "type": "module",
                "kind": "academic",
                "area_id": "program-bachelors",
                "institution": "HU Berlin",
                "title": "New Course",
                "status": "enrolled",
                "semester": "wise-2026",
                "unit_order": [],
                "source_map": "source-map.yaml",
                "examination": {
                    "type": "klausur",
                    "sittings": [{"termin": 1, "date": "2027-02-20", "label": "1. Termin"}],
                },
            },
            "source_map": {
                "type": "module-source-map",
                "module_id": "module-new-course",
                "sources": [],
            },
        }, sort_keys=False),
        encoding="utf-8",
    )

    proc = approved_v2_call(
        mini_repo,
        capability="module.create",
        payload={"file": str(full_pkg), "file_sha256": file_sha256(full_pkg)},
        artifact_ids=["module-new-course"],
        idempotency_key="create-split-1",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    reply = json.loads(proc.stdout)
    assert reply["ok"] is True
    assert reply["result"]["kept_privately"] == ["examination", "semester", "status"]

    # Public file holds only the plan.
    public = yaml.safe_load(
        (mini_repo / "curriculum/modules/module-new-course/module.yaml").read_text(encoding="utf-8")
    )
    assert public["status"] == "planned"
    assert "semester" not in public
    assert "examination" not in public

    # Diary holds the rest, and joined view shows the full module.
    seen = as_he_sees(mini_repo).modules["module-new-course"]
    assert seen["status"] == "enrolled"
    assert seen["semester"] == "wise-2026"
    assert seen["examination"]["sittings"][0]["date"] == "2027-02-20"
    assert [i for i in validate(load_repo(mini_repo), online=False) if i.severity == "E"] == []

    # An academic course without a semester is refused.
    no_sem = pkg_dir / "module-no-sem.yaml"
    no_sem.write_text(
        yaml.safe_dump({
            "module": {
                "id": "module-missing-sem",
                "type": "module",
                "kind": "academic",
                "area_id": "program-bachelors",
                "institution": "HU Berlin",
                "title": "Missing Semester",
                "status": "planned",
                "unit_order": [],
                "source_map": "source-map.yaml",
            },
            "source_map": {
                "type": "module-source-map",
                "module_id": "module-missing-sem",
                "sources": [],
            },
        }, sort_keys=False),
        encoding="utf-8",
    )
    refused = approved_v2_call(
        mini_repo,
        capability="module.create",
        payload={"file": str(no_sem), "file_sha256": file_sha256(no_sem)},
        artifact_ids=["module-missing-sem"],
        idempotency_key="create-no-sem",
    )
    assert refused.returncode != 0
    err = json.loads(refused.stdout)
    assert err["ok"] is False
    assert "semester" in json.dumps(err)
    assert not (mini_repo / "curriculum/modules/module-missing-sem").exists()


# --------------------------------------------------------------------------
# 9. Dropped or archived course: public word "archived", his word private
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status,extra", [
    ("dropped", {"drop": {"date": "2026-08-01", "attempt_made": False, "intent": "retake-later"}}),
    ("archived", {}),
])
def test_dropped_or_archived_course_says_archived_in_public_and_his_word_private(
    mini_repo: Path, status: str, extra: dict,
):
    add_curriculum(mini_repo)
    mod_path = mini_repo / f"curriculum/modules/{MODULE}/module.yaml"
    mod = yaml.safe_load(mod_path.read_text(encoding="utf-8"))
    mod["status"] = status
    mod["attempts"] = []
    mod.update(extra)
    write_yaml(mod_path, mod)

    before = move_tool.parts(load_joined(mini_repo))
    counted = move_tool.run(mini_repo)
    applied = move_tool.run(mini_repo, approved=str(counted["digest"]))
    assert applied["ok"] is True, applied

    public = yaml.safe_load(mod_path.read_text(encoding="utf-8"))
    assert public["status"] == "archived"
    assert "drop" not in public
    assert "semester" not in public

    after = load_joined(mini_repo)
    assert move_tool.differences(before, after) == []
    assert after.modules[MODULE]["status"] == status
    if "drop" in extra:
        assert after.modules[MODULE]["drop"] == extra["drop"]
    assert [i for i in validate(load_repo(mini_repo), online=False) if i.severity == "E"] == []
