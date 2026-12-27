"""Step 4.1: the private study folder (marks and foreign exercises)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from learning_os.store.contracts.write_scopes import WriteScopeError
from learning_os.store.private_journal import DIR_MODE, FILE_MODE, PrivateAuthorityError
from learning_os.store.study_store import (
    StudyStore,
    StudyStoreError,
    exercise_content_sha256,
)


def _exercise(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "id": "exercise-demo-a1",
        "about": "concept-expected-value",
        "task": "Compute the expected value of a fair die.",
        "solution": "3.5",
        "solution_by": "official",
        "origin": "other",
        "place": "Demo Sheet",
        "number": "A1",
        "kept_on": "2026-12-24",
        "run": "run-20261224-1a2b3c4d",
        "status": "active",
    }
    record.update(overrides)
    record["sha256"] = exercise_content_sha256(record)
    return record


def test_a_file_outside_the_two_folders_is_refused(mini_repo: Path) -> None:
    store = StudyStore(mini_repo)
    with pytest.raises(PrivateAuthorityError):
        store.authority.check_relative_target("elsewhere.json")
    with pytest.raises((PrivateAuthorityError, WriteScopeError)):
        store.authority.check_relative_target("marks/../elsewhere.json")
    with pytest.raises(StudyStoreError):
        with store.locked(create=True):
            store._journal.commit([{
                "op": "write", "path": "elsewhere.json", "data": "{}",
            }])


def test_killed_between_journal_and_file_is_completed_on_next_start(mini_repo: Path) -> None:
    store = StudyStore(mini_repo)
    record = {
        "schema_version": 1,
        "marks": [{
            "target": "concept-expected-value",
            "understood_on": "2026-12-24",
            "points_shown": ["knowledge-demo-expectation"],
        }],
    }
    from learning_os.store.private_journal import record_json_bytes

    def killed(_operations):
        raise RuntimeError("killed between journal and file")

    with store.locked(create=True):
        with pytest.raises(RuntimeError):
            store._journal.commit([{
                "op": "write",
                "path": "marks/understood.json",
                "data": record_json_bytes(record).decode("utf-8"),
            }], apply_fn=killed)
        assert not (store.root / "marks/understood.json").exists()
        assert store._journal.has_pending_journal()

    # The next exclusive start (a write or recovery) completes the journal.
    next_start = StudyStore(mini_repo)
    assert next_start.marks() == {}
    with next_start.locked(create=True):
        pass
    assert (store.root / "marks/understood.json").is_file()
    marks = next_start.marks()
    assert marks["concept-expected-value"]["understood_on"] == "2026-12-24"
    assert not next_start._journal.has_pending_journal()


def test_folder_rights_and_file_rights(mini_repo: Path) -> None:
    store = StudyStore(mini_repo)
    store.set_mark("concept-expected-value", "2026-12-24", points_shown=["knowledge-demo-expectation"])
    store.save_exercise(_exercise())
    assert stat.S_IMODE(os.lstat(store.root).st_mode) == DIR_MODE
    for sub in ("marks", "exercises"):
        assert stat.S_IMODE(os.lstat(store.root / sub).st_mode) == DIR_MODE
    marks_file = store.root / "marks/understood.json"
    exercise_file = store.root / "exercises/exercise-demo-a1.json"
    assert stat.S_IMODE(os.lstat(marks_file).st_mode) == FILE_MODE
    assert stat.S_IMODE(os.lstat(exercise_file).st_mode) == FILE_MODE

    # Unmarking removes the entry; the mark on a whole includes points shown,
    # while the exercises keep their content digest.
    assert store.clear_mark("concept-expected-value") is True
    assert store.marks() == {}
    saved = store.exercise("exercise-demo-a1")
    assert saved is not None and saved["origin"] == "other"
    assert saved["sha256"] == hashlib.sha256(
        json.dumps(
            {k: saved[k] for k in ("about", "task", "solution", "solution_by", "origin", "place", "number")},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()


def test_marks_rules_point_and_whole(mini_repo: Path) -> None:
    store = StudyStore(mini_repo)
    whole = store.set_mark(
        "concept-expected-value", "2026-12-24",
        points_shown=["knowledge-demo-outcomes", "knowledge-demo-expectation"],
    )
    point = store.set_mark("knowledge-demo-expectation", "2026-12-24")
    assert whole["points_shown"] == ["knowledge-demo-outcomes", "knowledge-demo-expectation"]
    assert point["points_shown"] == []
    marks = store.marks()
    assert set(marks) == {"concept-expected-value", "knowledge-demo-expectation"}
    assert store.clear_mark("missing") is False


def test_exercise_status_and_inactive_filter(mini_repo: Path) -> None:
    store = StudyStore(mini_repo)
    store.save_exercise(_exercise())
    updated = store.set_exercise_status("exercise-demo-a1", "withdrawn")
    assert updated["status"] == "withdrawn"
    assert store.exercises(include_inactive=False) == []
    assert [row["id"] for row in store.exercises()] == ["exercise-demo-a1"]
    with pytest.raises(StudyStoreError):
        store.set_exercise_status("exercise-demo-a1", "gone")
    # Re-saving the same content is immutable; the status write is separate.
    store.save_exercise(_exercise(status="active"), create_only=False)


def test_backup_manifest_lists_both_private_study_files(mini_repo: Path, tmp_path: Path) -> None:
    from repo_builders import run_los

    ui = mini_repo.with_name("obsidian-ui")
    (ui / "plugin").mkdir(parents=True, exist_ok=True)
    for name in ("main.js", "styles.css", "manifest.json", "build-info.json"):
        (ui / "plugin" / name).write_text("void 0;\n", encoding="utf-8")
    (ui / "plugin-assets.json").write_text(json.dumps({
        "schema_version": 1,
        "type": "learningos-ui-plugin-assets",
        "shipped": ["main.js", "styles.css", "manifest.json", "build-info.json"],
        "vault_owned": ["data.json"],
    }), encoding="utf-8")

    store = StudyStore(mini_repo)
    store.set_mark("concept-expected-value", "2026-12-24",
                   points_shown=["knowledge-demo-expectation"])
    store.save_exercise(_exercise())

    result = run_los(mini_repo, "backup-manifest", "--stdout")
    assert result.returncode == 0, result.stderr
    manifest = json.loads(result.stdout)
    rows = {(row["root"], row["path"]) for row in manifest["entries"]}
    assert ("reading-memory", "study/marks/understood.json") in rows
    assert ("reading-memory", "study/exercises/exercise-demo-a1.json") in rows


def test_private_order_survives_legacy_status_rewrite_and_reactivation(mini_repo: Path) -> None:
    store = StudyStore(mini_repo)
    saved = store.save_exercise(_exercise())
    exercise_id = "exercise-demo-a1"
    path = store.root / "exercises" / f"{exercise_id}.json"
    legacy = json.loads(path.read_bytes())
    assert legacy.pop("kept_at_ns") == saved["kept_at_ns"]
    path.write_text(json.dumps(legacy))
    original = path.stat().st_mtime_ns
    assert store.exercises()[0]["kept_at_ns"] == original
    assert "kept_at_ns" not in json.loads(path.read_bytes())
    withdrawn = store.set_exercise_status(exercise_id, "withdrawn")
    assert withdrawn["kept_at_ns"] == original
    assert json.loads(path.read_bytes())["kept_at_ns"] == original
    restored = store.save_exercise(_exercise(), create_only=False)
    assert restored["kept_at_ns"] == original and restored["sha256"] == saved["sha256"]
