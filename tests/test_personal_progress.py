"""His progress lives in his diary, apart from the plan (ADR-038)."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from gateway_helpers import (
    approved_v2_envelope,
    as_he_sees,
    file_sha256,
    kept_privately,
    run_v2_capability,
)
from repo_builders import add_curriculum, run_los

from learning_os.app.projection import fresh_manifest, view_of_him
from learning_os.derive.projection import build_backlinks, build_manifest
from learning_os.derive.projection.private_view import with_private_view
from learning_os.domain.personal import his_sections, lay_sections
from learning_os.store.diary import DiaryStore
from learning_os.store.fingerprint import canonical_fingerprint
from learning_os.store.loader import load_repo
from learning_os.store.materials.research_view import RESEARCH_VIEW_ENV
from learning_os.store.personal import SCOPE_ENV, TURN_PART, joined, part_for_turn

UNIT, MAP, STEP, MODULE = "unit-demo-l01", "study-map-demo-l01", "stage-demo", "module-demo"


@pytest.fixture
def library(mini_repo: Path) -> Path:
    add_curriculum(mini_repo)
    return mini_repo


def _send(root: Path, capability: str, payload: dict, ids: list[str], key: str, **how) -> dict:
    envelope = approved_v2_envelope(
        root, capability=capability, payload=payload, artifact_ids=ids, idempotency_key=key)
    return json.loads(run_v2_capability(root, envelope, **how).stdout)


def _step(root: Path, status: str, key: str) -> dict:
    return _send(root, "stage.progress.update",
                 {"unit_id": UNIT, "stage_id": STEP, "status": status}, [UNIT, MAP], key)


def _attempt(root: Path, key: str) -> dict:
    return _send(root, "module.attempt.record",
                 {"module_id": MODULE, "termin": 2, "date": "2026-10-09", "result": "passed", "grade": 1.7},
                 [MODULE], key)


def _files(root: Path) -> dict[str, bytes]:
    """Every file of the library but the local trace of what ran, which Git never sees."""
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and not {".git", "__pycache__", "diagnostics"} & set(path.parts)}


def _term_package(root: Path) -> Path:
    package = root.parent / "semester.yaml"
    package.write_text("program_id: program-bachelors\nsemester:\n  id: semester-wise-2026\n"
                       "  title: WiSe 2026/27\n  order: 2\n", encoding="utf-8")
    return package


def _status(root: Path) -> object:
    return as_he_sees(root).study_maps[MAP].data["stages"][0]["status"]


# saving


def test_a_save_about_him_changes_no_file_of_the_library(library: Path):
    run_los(library, "status")
    before, identity = _files(library), canonical_fingerprint(library)
    answer = _step(library, "complete", "done-1")
    assert answer["ok"] is True and answer["result"]["private_only"] is True
    assert (answer["transaction_id"], answer["receipt_path"]) == (None, None)
    assert _files(library) == before
    assert canonical_fingerprint(library) == identity
    assert _status(library) == "complete"
    assert load_repo(library).study_maps[MAP].data["stages"][0]["status"] != "complete"


def test_an_exact_repeat_answers_from_the_diary_and_adds_nothing(library: Path):
    envelope = approved_v2_envelope(
        library, capability="stage.progress.update",
        payload={"unit_id": UNIT, "stage_id": STEP, "status": "complete"},
        artifact_ids=[UNIT, MAP], idempotency_key="done-2")
    first = json.loads(run_v2_capability(library, envelope).stdout)
    again = json.loads(run_v2_capability(library, envelope).stdout)
    assert again["ok"] is True and again["replayed"] is True
    assert again["result"]["private_only"] is first["result"]["private_only"] is True
    assert len(kept_privately(library)) == 1


def test_the_same_key_for_something_else_is_refused(library: Path):
    assert _step(library, "complete", "one-key")["ok"] is True
    other = _step(library, "paused", "one-key")
    assert other["ok"] is False and other["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert _status(library) == "complete"


def test_the_check_keeps_nothing(library: Path):
    before = _files(library)
    proc = run_los(library, "program-semester-update", "--file", str(_term_package(library)), "--check")
    record = json.loads(proc.stdout)
    assert record["ok"] is True, record
    assert _files(library) == before
    assert kept_privately(library) == []


def test_an_outdated_view_states_its_own_fact_and_loses_no_other(library: Path):
    """No private revision number: an event holds one field, worked out under the lock."""
    stale = approved_v2_envelope(
        library, capability="module.status.update", payload={"module_id": MODULE, "status": "completed"},
        artifact_ids=[MODULE], idempotency_key="stale-view")
    assert _attempt(library, "newer-fact")["ok"] is True
    assert json.loads(run_v2_capability(library, stale).stdout)["ok"] is True
    module = as_he_sees(library).modules[MODULE]
    assert module["status"] == "completed"
    assert any(row.get("grade") == 1.7 for row in module["attempts"])


def test_an_unreadable_diary_refuses_the_save_and_every_answer_says_so(library: Path):
    assert _step(library, "complete", "done-3")["ok"] is True
    log = DiaryStore(library).log_path
    log.write_bytes(b"not a diary\n")
    refused = _step(library, "paused", "done-4")
    assert refused["ok"] is False and "private notes cannot be used" in refused["error"]["message"]
    for command in (("status", "--json"), ("inspect", MAP), ("private-overview",)):
        proc = run_los(library, *command)
        assert json.loads(proc.stdout)["his_part"], command
        assert "los: his part: " in proc.stderr, command
    assert json.loads(run_los(library, "private-overview").stdout)["available"] is False


# reading


def _know_him(root: Path) -> None:
    assert _step(root, "complete", "know-1")["ok"] is True
    assert _attempt(root, "know-2")["ok"] is True
    assert _send(root, "module.status.update", {"module_id": MODULE, "status": "completed"},
                 [MODULE], "know-3")["ok"] is True
    package = _term_package(root)
    assert _send(root, "program.semester.update", {"file": str(package), "file_sha256": file_sha256(package)},
                 ["program-bachelors"], "know-4")["ok"]
    assert _send(root, "workspace.next-action.update", {
        "workspace_id": "workspace-demo", "next_action": "Finish the benchmark."}, ["workspace-demo"], "know-5")["ok"]


def test_his_part_over_the_overview_is_what_a_full_rebuild_would_say(library: Path):
    _know_him(library)
    overview = fresh_manifest(library)
    view = view_of_him(library)
    seen = joined(load_repo(library))
    at = overview["_generated"]["generated_at"]
    rebuilt = json.loads(json.dumps(build_manifest(seen, at, build_backlinks(seen, at))))
    laid = json.loads(json.dumps(with_private_view(overview, view)))
    for board in laid["atlas_boards"]:
        board.pop("canvas", None)
    for side in (laid, rebuilt):  # the Core alone reads the note on a step's progress
        for name in ("_generated", "source_snapshot"):
            side.pop(name, None)
    assert {key for key in rebuilt if laid.get(key) != rebuilt[key]} == set()


def test_the_private_view_names_its_overview_and_changes_nothing_when_nothing_is_known(library: Path):
    overview = fresh_manifest(library)
    answer = json.loads(run_los(library, "private-overview").stdout)
    assert answer["snapshot_id"] == overview["_generated"]["snapshot_id"]
    assert (answer["available"], answer["rows"], answer["gone"], answer["sections"]) == (True, {}, {}, {})


def test_nothing_generated_holds_his_part(library: Path):
    _know_him(library)
    assert run_los(library, "generate").returncode == 0
    for path in (library / "generated").rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert "Finish the benchmark." not in text and "semester-wise-2026" not in text, path


def _read_as(root: Path, *command: str, **env: str) -> dict:
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).parents[1] / "tools/los.py"), "--root", str(root), *command],
        capture_output=True, text=True, env=os.environ | env, check=False)
    return json.loads(proc.stdout)


def test_a_study_session_bound_to_a_course_sees_that_course_only(library: Path):
    _know_him(library)
    bound = _read_as(library, "inspect", MODULE, MAP, **{SCOPE_ENV: MODULE})
    assert bound["his_part"] == f"only {MODULE}, without exam and term records"
    assert '"complete"' in json.dumps(bound) and "1.7" not in json.dumps(bound)
    elsewhere = _read_as(library, "inspect", MAP, **{SCOPE_ENV: "module-other"})
    assert '"complete"' not in json.dumps(elsewhere)


def test_a_command_in_a_bound_session_still_works_on_everything(library: Path):
    """Worked out from a cut view, the next attempt would replace the earlier ones."""
    assert _attempt(library, "first-attempt")["ok"] is True
    before = as_he_sees(library).modules[MODULE]["attempts"]
    envelope = approved_v2_envelope(
        library, capability="module.attempt.record",
        payload={"module_id": MODULE, "termin": 3, "date": "2027-02-09", "result": "registered"},
        artifact_ids=[MODULE], idempotency_key="second-attempt")
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).parents[1] / "tools/los.py"), "--root", str(library),
         "capability", "module.attempt.record", "--payload-file", "-"],
        input=json.dumps(envelope), capture_output=True, text=True, env=os.environ | {SCOPE_ENV: MODULE}, check=False)
    assert json.loads(proc.stdout)["ok"] is True, proc.stdout
    after = as_he_sees(library).modules[MODULE]["attempts"]
    assert [row for row in before if row in after] == before and len(after) == len(before) + 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads closed files")
def test_a_chat_turn_reads_its_extract_where_the_diary_is_closed(library: Path, tmp_path: Path):
    _know_him(library)
    turn = tmp_path / "turn"
    turn.mkdir(mode=0o700)
    log = DiaryStore(library).log_path
    (turn / TURN_PART).write_bytes(part_for_turn(library, MODULE, exams=False))
    asked = part_for_turn(library, MODULE, exams=True)
    log.chmod(0)
    try:
        closed = _read_as(library, "inspect", MAP)
        assert "closed to this session" in closed["his_part"] and '"complete"' not in json.dumps(closed)
        given = _read_as(library, "inspect", MODULE, MAP, **{RESEARCH_VIEW_ENV: str(turn)})
        assert given["his_part"] == f"only {MODULE}, without exam and term records"
        assert '"complete"' in json.dumps(given) and "1.7" not in json.dumps(given)
        (turn / TURN_PART).write_bytes(asked)
        given = _read_as(library, "inspect", MODULE, **{RESEARCH_VIEW_ENV: str(turn)})
        assert given["his_part"] == f"only {MODULE}" and "1.7" in json.dumps(given)
    finally:
        log.chmod(0o600)


def test_the_extract_of_a_turn_holds_one_course_and_no_exam_unless_asked(library: Path):
    _know_him(library)
    plain = json.loads(part_for_turn(library, MODULE, exams=False))
    assert f"stage:{UNIT}/{STEP}" in plain["fields"]
    assert not any(name.startswith(("module:", "program:", "coordination:")) for name in plain["fields"])
    assert json.loads(part_for_turn(library, "module-other", exams=True))["fields"] == {}
    everything = json.loads(part_for_turn(library, None, exams=True))
    assert {f"module:{MODULE}", "program:program-bachelors"} <= set(everything["fields"])


# the plan under him


def test_a_rewritten_plan_file_never_gets_his_part_back(library: Path):
    assert _step(library, "complete", "done-5")["ok"] is True
    noted = _send(library, "unit.note.append", {"unit_id": UNIT, "text": "A line of his."}, [UNIT], "note-1")
    assert noted["ok"] is True and noted["receipt_path"]
    unit = load_repo(library).units[UNIT]
    assert yaml.safe_load(unit.path.read_text(encoding="utf-8"))["status"] == unit.data["status"]
    assert unit.data["status"] != as_he_sees(library).units[UNIT].data["status"]


def test_what_he_did_with_a_step_that_is_gone_is_simply_not_shown(library: Path):
    assert _step(library, "paused", "done-6")["ok"] is True
    assert _step(library, "active", "done-7")["ok"] is True
    plan = load_repo(library)
    study_map = plan.study_maps[MAP]
    other = dataclasses.replace(study_map, data={
        **study_map.data, "stages": [{**study_map.data["stages"][0], "id": "stage-new", "status": "pending"}]})
    seen = joined(dataclasses.replace(plan, study_maps={MAP: other})).study_maps[MAP].data
    assert seen["current_stage"] == study_map.data.get("current_stage") and seen["status"] != "active"


def test_a_section_of_his_may_hold_code_with_a_heading_in_it():
    page = "Intro.\n\n## Priorities\n\nold\n\n## Plan words\n\nstay\n"
    text = "first\n\n```\n## not a heading\n```\n\nlast"
    laid = lay_sections(page, {"Priorities": text, "Deferrals": "new one"})
    assert his_sections(laid, ("Priorities", "Deferrals")) == {"Priorities": text, "Deferrals": "new one"}
    assert "## Plan words\n\nstay" in laid


def test_with_private_view_matches_shared_parity_example():
    fixture_path = Path(__file__).parent / "fixtures/private_view_parity.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    before = json.dumps(fixture["overview"], sort_keys=True)
    merged = with_private_view(fixture["overview"], fixture["view"])
    assert json.dumps(fixture["overview"], sort_keys=True) == before
    assert merged == fixture["expected"]
    ui_copy = Path(__file__).resolve().parents[2] / "obsidian-ui/tests/fixtures/private-view-parity.json"
    if ui_copy.is_file():
        assert ui_copy.read_bytes() == fixture_path.read_bytes()
