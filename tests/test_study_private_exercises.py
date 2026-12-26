"""Step 4.3: other people's exercises stay on this Mac only."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from gateway_helpers import approved_v2_call
from repo_builders import practice_base_record, rich_fixture, run_los
from test_study_save import _explanation_item, _seal_and_submit, _study_repo

from learning_os.store.study_store import StudyStore, exercise_content_sha256

TASK = "Quokka task sentence zxqv: compute the expected value of a fair die."
SOLUTION = "Narwhal solution sentence zxqv: three point five by symmetry."


def _private_files(root: Path) -> list[Path]:
    return sorted((root.parent / "reading-memory/study/exercises").glob("exercise-*.json"))


def _core_digests(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or ".git" in path.parts or ".venv" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith("operations/diagnostics/"):
            continue
        out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _exercise(**overrides: object) -> dict:
    item: dict = {
        "type": "exercise", "about": "Expected value",
        "task": TASK, "solution": SOLUTION, "solution_by": "official",
        "origin": "official", "place": "Official Sheet 3", "number": "7",
    }
    item.update(overrides)
    return item


def _save_private(root: Path, payload: dict, key: str, tmp_path: Path):
    code, out, err = _seal_and_submit(root, payload, key, tmp_path=tmp_path)
    assert code == 0, out + err
    return json.loads(out)


def _takeback(root: Path, payload: dict, key: str, tmp_path: Path):
    return _seal_and_submit(
        root, payload, key, capability="study.take-back", tmp_path=tmp_path,
    )


def test_foreign_exercise_stays_private_and_leaves_no_trace_in_core(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, _prefix = _study_repo(mini_repo)
    before = _core_digests(root)
    receipts_before = sorted((root / "operations/transactions").glob("transaction-*.yaml"))

    response = _save_private(root, {"items": [_exercise()]}, "private-official", tmp_path)
    assert response["ok"] is True
    assert response["transaction_id"] is None
    assert response["receipt_path"] is None
    result = response["result"]
    assert result["private_only"] is True
    assert result["notes"][0]["private"] is True
    assert result["notes"][0]["title"].startswith("A7: Quokka task sentence")
    assert SOLUTION not in json.dumps(response)

    files = _private_files(root)
    assert len(files) == 1
    record = json.loads(files[0].read_text(encoding="utf-8"))
    assert record["id"] == result["notes"][0]["id"]
    assert record["status"] == "active"
    assert record["origin"] == "official"
    assert record["task"] == TASK and record["solution"] == SOLUTION
    assert record["sha256"] == exercise_content_sha256(record)
    assert record["run"] == result["run_id"]

    # No Core file, receipt, log, generated file or search index changed or holds the words.
    assert _core_digests(root) == before
    assert sorted((root / "operations/transactions").glob("transaction-*.yaml")) == receipts_before
    for path in root.rglob("*"):
        if path.is_file() and ".git" not in path.parts and ".venv" not in path.parts:
            raw = path.read_bytes()
            assert b"Quokka task sentence zxqv" not in raw, path
            assert b"Narwhal solution sentence zxqv" not in raw, path
    search = run_los(root, "search", "Quokka task sentence", "--type", "note", "--content", "--json")
    assert search.returncode == 0, search.stderr
    assert json.loads(search.stdout)["total"] == 0

    # Refusals never repeat the private words.
    refused = _seal_and_submit(root, {"items": [_exercise(origin="whoever")]},
                               "private-bad-origin", tmp_path=tmp_path)
    assert refused[0] != 0
    assert "Quokka task sentence" not in refused[1] + refused[2]
    assert "Narwhal solution sentence" not in refused[1] + refused[2]

    # Unknown origin is stored as other, in the same private folder.
    second = _save_private(root, {"items": [_exercise(
        origin="unknown", task="Quokka second task zxqv.", solution=None,
        solution_by=None, place=None, number="8",
    )]}, "private-unknown", tmp_path)
    assert second["ok"] is True and second["transaction_id"] is None
    rows = StudyStore(root).exercises()
    unknown = next(row for row in rows if row["task"] == "Quokka second task zxqv.")
    assert unknown["origin"] == "other" and unknown["id"] == second["result"]["notes"][0]["id"]


def test_practice_context_shows_private_task_never_solution(
    mini_repo: Path, tmp_path: Path,
) -> None:
    rich_fixture(mini_repo)
    root, _sha, _prefix = _study_repo(mini_repo)
    saved = _save_private(root, {"items": [_exercise()]}, "private-practice", tmp_path)
    exercise_id = saved["result"]["notes"][0]["id"]

    topic = run_los(root, "practice-context", "Expected value", "--text")
    assert topic.returncode == 0, topic.stderr
    assert "Quokka task sentence zxqv" in topic.stdout
    assert "· private" in topic.stdout
    assert "solution unchecked" in topic.stdout
    assert "Narwhal solution" not in topic.stdout
    assert exercise_id in topic.stdout

    lecture = run_los(root, "practice-context", "unit-demo-l01", "--text")
    assert lecture.returncode == 0, lecture.stderr
    assert "Quokka task sentence zxqv" in lecture.stdout
    assert "· private" in lecture.stdout
    assert "Narwhal solution" not in lecture.stdout

    single_text = run_los(root, "practice-context", exercise_id, "--text")
    assert single_text.returncode == 0, single_text.stderr
    assert "Exercise A7" in single_text.stdout
    assert "Task: Quokka task sentence zxqv" in single_text.stdout
    assert "Solution unchecked" in single_text.stdout
    assert "private" in single_text.stdout
    assert "Narwhal solution" not in single_text.stdout

    single_json = run_los(root, "practice-context", exercise_id, "--json")
    assert single_json.returncode == 0, single_json.stderr
    data = json.loads(single_json.stdout)
    assert data["contract"] == "practice-context-v1"
    item = data["items"][0]
    assert item["item_id"] == exercise_id
    assert item["prompt"] == TASK
    assert item["checked"] is False and item["status"] == "unverified"
    assert item["ineligibility"] == ["solution unchecked"]
    assert "Narwhal solution" not in single_json.stdout

    # Private exercises have no proof record: the verification gesture refuses them.
    record = study_record = next(
        row for row in StudyStore(root).exercises() if row["id"] == exercise_id
    )
    attempted = approved_v2_call(
        root, capability="practice.verification.record",
        payload={"record": practice_base_record(
            None, item_id=exercise_id, expected_old=None,
            new_status="confirmed", method="explicit-review",
            artifact_sha256=study_record["sha256"],
        )},
        artifact_ids=["registry-practice-index"], idempotency_key="pv-private",
    )
    assert attempted.returncode != 0
    assert "unknown practice item" in attempted.stdout + attempted.stderr
    assert not (root / "knowledge/practice-index.yaml").exists()
    assert record["status"] == "active"


def test_take_back_private_exercise_withdraws_rejects_and_blocks_rejected(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, _prefix = _study_repo(mini_repo)
    run_id = "run-20261225-abcdef01"
    saved = _save_private(root, {"run": run_id, "items": [_exercise()]},
                          "private-take", tmp_path)
    exercise_id = saved["result"]["notes"][0]["id"]
    before_receipts = sorted((root / "operations/transactions").glob("transaction-*.yaml"))

    # Reject: status rejected, no Core receipt, and the same place+number or text blocks.
    code, out, err = _takeback(
        root, {"ids": [exercise_id], "rejected": True, "run_id": "run-20261225-bbbbbbbb"},
        "private-reject", tmp_path,
    )
    assert code == 0, out + err
    rejected = json.loads(out)
    assert rejected["transaction_id"] is None and rejected["receipt_path"] is None
    assert rejected["result"]["private_only"] is True
    assert rejected["result"]["changed_ids"] == [exercise_id]
    assert rejected["result"]["action"] == "reject"
    assert StudyStore(root).exercise(exercise_id)["status"] == "rejected"
    assert sorted((root / "operations/transactions").glob("transaction-*.yaml")) == before_receipts

    same_place = _seal_and_submit(root, {"items": [_exercise(
        task="Another task.", place="Official Sheet 3", number="7",
    )]}, "private-block-place", tmp_path=tmp_path)
    assert same_place[0] != 0 and "Aram threw this out on " in same_place[2]
    same_text = _seal_and_submit(root, {"items": [_exercise(
        place="Other Sheet", number="99",
    )]}, "private-block-text", tmp_path=tmp_path)
    assert same_text[0] != 0 and "Aram threw this out on " in same_text[2]

    # Restore brings it back to active; taking back by run withdraws it; then it may be filed again.
    code, out, err = _takeback(
        root, {"ids": [exercise_id], "restore": True, "run_id": "run-20261225-cccccccc"},
        "private-restore", tmp_path,
    )
    assert code == 0, out + err
    assert json.loads(out)["result"]["action"] == "restore"
    assert StudyStore(root).exercise(exercise_id)["status"] == "active"

    code, out, err = _takeback(
        root, {"run": run_id, "run_id": "run-20261225-dddddddd"},
        "private-withdraw", tmp_path,
    )
    assert code == 0, out + err
    withdrawn = json.loads(out)["result"]
    assert withdrawn["private_only"] is True
    assert withdrawn["changed_ids"] == [exercise_id]
    assert withdrawn["action"] == "take-back"
    assert StudyStore(root).exercise(exercise_id)["status"] == "withdrawn"

    again = _save_private(root, {"items": [_exercise()]}, "private-again", tmp_path)
    assert again["ok"] is True and again["transaction_id"] is None
    active = StudyStore(root).exercises(include_inactive=False)
    assert len(active) == 1 and active[0]["task"] == TASK
    assert StudyStore(root).exercise(exercise_id)["status"] == "withdrawn"


def test_private_save_still_needs_a_gateway_envelope_and_public_only_keeps_receipt(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    # A direct CLI call does not write the private folder.
    direct = run_los(root, "study-save", "--items", json.dumps([_exercise()]))
    assert direct.returncode != 0
    assert _private_files(root) == []

    # A public save still commits exactly as before with one receipt.
    saved = _save_private(root, {"items": [_explanation_item(prefix)]},
                          "public-only", tmp_path)
    assert saved["transaction_id"] is not None
    assert saved["result"]["private_only"] is False
    assert len(list((root / "operations/transactions").glob("transaction-*.yaml"))) == 1
    assert _private_files(root) == []

    # A public exercise by Aram or the agent still goes to a public note.
    public_exercise = _save_private(root, {"items": [_exercise(
        origin="agent", task="Public task sentence.", solution=None,
        solution_by=None, place="Sheet", number="1",
    )]}, "public-exercise", tmp_path)
    assert public_exercise["result"]["private_only"] is False
    assert public_exercise["transaction_id"] is not None
    assert _private_files(root) == []
    assert list((root / "knowledge/notes/mathematics").glob("note-exercise-*"))


def test_study_kept_orders_same_day_private_and_public_runs_chronologically(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """An older private exercise from today must not sort ahead of a newer public save."""
    import time

    root, _sha, prefix = _study_repo(mini_repo)
    first_run = "run-20261226-11111111"
    second_run = "run-20261226-22222222"
    third_run = "run-20261226-33333333"

    saved_private = _save_private(
        root, {"run": first_run, "items": [_exercise()]}, "order-priv-1", tmp_path,
    )
    exercise_id = saved_private["result"]["notes"][0]["id"]
    time.sleep(0.05)
    _save_private(
        root, {"run": second_run, "items": [_explanation_item(prefix)]}, "order-pub-2", tmp_path,
    )
    kept = run_los(root, "study-kept", "--json")
    assert kept.returncode == 0, kept.stderr
    runs = [row["run_id"] for row in json.loads(kept.stdout)["runs"]]
    assert runs[:2] == [second_run, first_run]

    # Taking back the older private exercise must preserve its original creation order.
    code, out, err = _takeback(
        root, {"ids": [exercise_id], "run_id": "run-20261226-44444444"}, "order-withdraw", tmp_path,
    )
    assert code == 0, out + err
    kept_after_withdraw = run_los(root, "study-kept", "--json")
    assert kept_after_withdraw.returncode == 0, kept_after_withdraw.stderr
    runs_after = [row["run_id"] for row in json.loads(kept_after_withdraw.stdout)["runs"]]
    assert runs_after[:2] == [second_run, first_run]

    # A newer private exercise saved after the public run sorts first.
    time.sleep(0.05)
    _save_private(
        root, {"run": third_run, "items": [_exercise(task="Newer private task zxqv.", number="9")]},
        "order-priv-3", tmp_path,
    )
    kept_newest = run_los(root, "study-kept", "--json")
    assert kept_newest.returncode == 0, kept_newest.stderr
    runs_newest = [row["run_id"] for row in json.loads(kept_newest.stdout)["runs"]]
    assert runs_newest[:3] == [third_run, second_run, first_run]
