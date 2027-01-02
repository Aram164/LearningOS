"""Phase 1 tests: Private persistence kernel (DiaryStore, PrivateJournalStore, StudyStore, backup)."""

from __future__ import annotations

import errno
import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from learning_os.app.backup_manifest import (
    BackupManifestError,
    build_backup_manifest,
    undeclared_private_subtrees,
)
from learning_os.app.pipeline import run_gateway
from learning_os.domain.learner_state import (
    DIARY_SCHEMA_VERSION,
    compute_intent_sha256,
)
from learning_os.store.contracts.capability_catalog import command_definitions
from learning_os.store.contracts.gateway import INGRESS_CLI
from learning_os.store.diagnostics import tracer as diag_tracer
from learning_os.store.diary import (
    DiaryBehindError,
    DiaryConflictError,
    DiaryCorruptError,
    DiaryRefusedError,
    DiaryStore,
)
from learning_os.store.fingerprint import canonical_fingerprint
from learning_os.store.materials.reading_cards import ReadingStore
from learning_os.store.private_journal import PrivateJournalError, PrivateJournalStore
from learning_os.store.study_store import (
    StudyConflictError,
    StudyStore,
    StudyStoreError,
)


def _mk_batch(
    op_id: str,
    events: list[dict[str, object]],
    *,
    expected_versions: dict[str, int] | None = None,
    auto_capture: bool = False,
    capture_gen: int = 0,
) -> dict[str, object]:
    ev_vers = expected_versions or {}
    return {
        "v": DIARY_SCHEMA_VERSION,
        "op_id": op_id,
        "intent_sha256": compute_intent_sha256(
            owner="test",
            action="diary.commit",
            scope={},
            payload={"events": events},
            preconditions=ev_vers,
        ),
        "source": "test",
        "auto_capture": auto_capture,
        "capture_gen": capture_gen,
        "expected_versions": ev_vers,
        "events": events,
    }


def _mini_core(tmp_path: Path, *, git: bool = False) -> Path:
    """Create a minimal Core directory with sibling reading-memory authority."""
    los = tmp_path / "LearningOS"
    core = los / "repository"
    core.mkdir(parents=True)
    if git:
        subprocess.run(["git", "init", "-q", str(core)], check=True)
    return core


def test_diary_atomic_batch_idempotency_and_withdrawal_closure(tmp_path: Path) -> None:
    core = _mini_core(tmp_path)
    store = DiaryStore(core)

    b_a = _mk_batch(
        "op-a",
        [{"id": "e-a", "kind": "next", "subject": {"course": "c1", "unit": "u5"}, "text": "Do 3a", "basis": "said", "activity": False}],
    )
    b_b = _mk_batch(
        "op-b",
        [{"id": "e-b", "kind": "next", "subject": {"course": "c1", "unit": "u5"}, "text": "Do 3b", "basis": "said", "activity": False}],
    )
    b_ua = _mk_batch(
        "op-ua",
        [{"id": "e-ua", "kind": "undo", "target_id": "e-a", "basis": "said", "activity": False}],
    )
    b_ub = _mk_batch(
        "op-ub",
        [{"id": "e-ub", "kind": "undo", "target_id": "e-b", "basis": "said", "activity": False}],
    )

    d1 = store.commit_batch(b_a)
    assert d1.status == "committed" and not d1.replayed and d1.seq == 1
    d1_dup = store.commit_batch(b_a)
    assert d1_dup.replayed and d1_dup.seq == 1 and d1_dup.current_state == "active"

    # Same op_id with differing intent conflicts
    b_a_conflict = _mk_batch(
        "op-a",
        [{"id": "e-a", "kind": "next", "subject": {"course": "c1", "unit": "u5"}, "text": "Changed!", "basis": "said", "activity": False}],
    )
    with pytest.raises(DiaryConflictError):
        store.commit_batch(b_a_conflict)

    # Replace A -> B; undo A leaves B active; undo B closes slot without reviving A
    store.commit_batch(b_b)
    store.commit_batch(b_ua)
    s1 = store.read_state()
    assert s1["next"]["next:c1:u5"]["event_id"] == "e-b"  # type: ignore[index]

    store.commit_batch(b_ub)
    s2 = store.read_state()
    assert "next:c1:u5" not in s2["next"]  # type: ignore[operator]
    assert s2["slot_revisions"]["next:c1:u5"]["closed"] is True  # type: ignore[index]

    # Delayed replay of withdrawn B returns withdrawn status without reviving B
    rep = store.commit_batch(b_b)
    assert rep.replayed and rep.current_state == "withdrawn"
    assert "next:c1:u5" not in store.read_state()["next"]  # type: ignore[operator]


def test_diary_stop_derivation_exercise_identity_and_pause_fence(tmp_path: Path) -> None:
    core = _mini_core(tmp_path)
    store = DiaryStore(core)

    # Bare "3a" on Sheet 1 vs Sheet 2 must NEVER merge
    store.commit_batch(_mk_batch("op-1", [
        {"id": "e1", "kind": "went", "subject": {"course": "c1", "source": "sheet-1", "unit": "u1"}, "label": "3a", "attempt": "a1", "basis": "seen", "how": "helped", "activity": True},
        {"id": "e2", "kind": "went", "subject": {"course": "c1", "source": "sheet-2", "unit": "u2"}, "label": "3a", "attempt": "a2", "basis": "seen", "how": "alone", "activity": True},
    ]))
    # Admin exam edit, preference, correction, and pause must NOT move stopping point
    store.commit_batch(_mk_batch("op-2", [
        {"id": "e3", "kind": "record", "subject": {"course": "c2"}, "field": "exam_date", "value": "2027-03-01", "basis": "said", "activity": False},
        {"id": "e4", "kind": "wants", "subject": {"course": "c2"}, "topic": "style", "text": "brief", "basis": "said", "activity": False},
        {"id": "e5", "kind": "went", "subject": {"course": "c1", "source": "sheet-1", "unit": "u1"}, "corrects_attempt": "a1", "basis": "checked", "verified_by": "lecture-5", "activity": False},
        {"id": "e6", "kind": "pause", "paused": True, "generation": 1, "basis": "said", "activity": False},
    ]))

    st = store.read_state()
    assert len(st["attempts"]) == 2  # type: ignore[arg-type]
    assert st["stop"]["event_id"] == "e2"  # type: ignore[index]
    assert st["records"] == {}  # admin excluded unless include_admin=True
    assert "record:c2:exam_date" in store.read_state(include_admin=True)["records"]  # type: ignore[operator]

    # Automatic capture fenced while paused
    with pytest.raises(DiaryConflictError):
        store.commit_batch(_mk_batch(
            "op-auto",
            [{"id": "e7", "kind": "next", "subject": {"course": "c1", "unit": "u1"}, "text": "auto", "basis": "inferred", "activity": False}],
            auto_capture=True,
            capture_gen=0,
        ))


def test_diary_failed_and_interrupted_writes_and_corrupt_containment(tmp_path: Path) -> None:
    core = _mini_core(tmp_path)
    store = DiaryStore(core)
    store.commit_batch(_mk_batch("op-1", [
        {"id": "e1", "kind": "next", "subject": {"course": "c1", "unit": "u1"}, "text": "Safe initial", "basis": "said", "activity": False},
    ]))
    saved = store.log_path.read_bytes()

    # A write that fails half way, as on a full disk, is undone: the answer "nothing was saved" is true.
    failing = DiaryStore(core, fault_hook=lambda stage: stage == "partial_write")
    b_fail = _mk_batch("op-fail", [
        {"id": "e2", "kind": "next", "subject": {"course": "c1", "unit": "u1"}, "text": "Lost write", "basis": "said", "activity": False},
    ])
    with pytest.raises(DiaryRefusedError, match="nothing was saved"):
        failing.commit_batch(b_fail)
    assert store.log_path.read_bytes() == saved

    # A crash leaves half a line. It never counts, it is never lost, and no backup passes over it.
    with store.log_path.open("ab") as log:
        log.write(saved[: len(saved) // 2])
    assert store.read_state()["next"]["next:c1:u1"]["text"] == "Safe initial"  # type: ignore[index]
    with pytest.raises(DiaryCorruptError):
        store.verify_for_backup()
    rec = store.reconcile("op-fail", str(b_fail["intent_sha256"]))
    assert rec["status"] == "absent"
    assert len(rec["quarantined_tails"]) == 1  # type: ignore[arg-type]
    assert store.log_path.read_bytes() == saved

    # The next save sets such a rest aside by itself.
    with store.log_path.open("ab") as log:
        log.write(saved[: len(saved) // 2])
    assert store.commit_batch(b_fail).status == "committed"
    assert store.read_state()["next"]["next:c1:u1"]["text"] == "Lost write"  # type: ignore[index]
    store.verify_for_backup()

    # Flip 1 silent bit in committed frame payload -> blocks read & backup; non-destructive quarantine recovers
    raw = bytearray(store.log_path.read_bytes())
    idx = raw.index(b"Safe initial")
    raw[idx] ^= 0x01
    store.log_path.write_bytes(bytes(raw))
    with pytest.raises(DiaryCorruptError):
        store.read_state()
    with pytest.raises(DiaryCorruptError):
        store.verify_for_backup()
    with pytest.raises(DiaryCorruptError):
        store.recover()

    rep = store.recover(accept=True)
    assert rep.status == "corrupt_quarantined" and len(rep.quarantined_files) == 1
    with pytest.raises(DiaryCorruptError):
        store.read_batches()


def test_diary_concurrent_two_writers_one_reader(tmp_path: Path) -> None:
    core = _mini_core(tmp_path)
    store = DiaryStore(core)
    store.commit_batch(_mk_batch("op-seed", [
        {"id": "e0", "kind": "step", "subject": {"course": "c1", "unit": "u1", "stage": "s1"}, "status": "active", "basis": "seen", "activity": True},
    ]))
    tools_dir = str(Path(__file__).resolve().parents[1] / "tools")
    writer = (
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\n"
        "from learning_os.domain.learner_state import compute_intent_sha256\n"
        "from learning_os.store.diary import DiaryStore\n"
        "st = DiaryStore(Path(sys.argv[2]))\nwid = sys.argv[3]\n"
        "for i in range(10):\n"
        "  evs = [{'id': f'e-{wid}-{i}', 'kind': 'went', 'subject': {'course': 'c1', 'unit': 'u1', 'stage': 's1', 'exercise': f'ex-{wid}'}, 'attempt': f'a-{wid}-{i}', 'basis': 'seen', 'how': 'alone', 'activity': True}]\n"
        "  st.commit_batch({'v': 1, 'op_id': f'op-{wid}-{i}', 'intent_sha256': compute_intent_sha256(owner='t', action='c', scope={}, payload={'events': evs}, preconditions={}), 'source': 't', 'events': evs})\n"
    )
    reader = (
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\n"
        "from learning_os.store.diary import DiaryStore\n"
        "st = DiaryStore(Path(sys.argv[2]))\nprev = 0\n"
        "for _ in range(20):\n"
        "  cur = st.read_state()['head_seq']\n  assert cur >= prev\n  prev = cur\n"
    )
    p1 = subprocess.Popen([sys.executable, "-B", "-c", writer, tools_dir, str(core), "w1"], stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-B", "-c", writer, tools_dir, str(core), "w2"], stderr=subprocess.PIPE, text=True)
    pr = subprocess.Popen([sys.executable, "-B", "-c", reader, tools_dir, str(core)], stderr=subprocess.PIPE, text=True)
    _, e1 = p1.communicate(timeout=30)
    _, e2 = p2.communicate(timeout=30)
    _, er = pr.communicate(timeout=30)
    assert p1.returncode == 0, e1
    assert p2.returncode == 0, e2
    assert pr.returncode == 0, er
    final = store.read_state()
    assert final["head_seq"] == 21
    assert len(final["attempts"]["c1:ex-w1"]) == 10  # type: ignore[index]
    assert len(final["attempts"]["c1:ex-w2"]) == 10  # type: ignore[index]


def _say(store: DiaryStore, op_id: str, **event: object) -> None:
    store.commit_batch(_mk_batch(op_id, [
        {"id": f"ev-{op_id}", "subject": {"course": "c1", "unit": "u1"}, "basis": "said", "activity": False, **event},
    ]))


def _mark_file(core: Path) -> Path:
    return core / ".git" / "learningos" / "diary-mark.json"


def test_an_older_copy_of_the_diary_is_noticed_and_brings_nothing_back(tmp_path: Path) -> None:
    core = _mini_core(tmp_path, git=True)
    store = DiaryStore(core)
    _say(store, "dropped", kind="next", text="Old wish")
    _say(store, "kept", kind="next", text="Good wish")
    backup = store.log_path.read_bytes()
    _say(store, "undo", kind="undo", target_id="ev-dropped")
    _say(store, "pause", kind="pause", paused=True, generation=1)

    latest = store.log_path.read_bytes()
    # Time Machine brings the diary of last week. Nothing reads, adds to or certifies it.
    store.log_path.write_bytes(backup)
    for attempt in (
        store.read_state, store.verify_for_backup, store.recover, lambda: store.reconcile("op"),
        lambda: _say(store, "new", kind="next", text="New wish"),
    ):
        with pytest.raises(DiaryBehindError, match="older copy"):
            attempt()
    assert store.log_path.read_bytes() == backup

    # Permission to quarantine is never evidence that a lost operation did not happen.
    with pytest.raises(DiaryBehindError):
        store.recover(accept=True)
    store.log_path.write_bytes(latest)
    assert store.recover().status == "clean"
    state = store.read_state()
    wishes = {row["text"] for row in state["next"].values()}  # type: ignore[attr-defined]
    assert wishes == {"Good wish"}
    assert state["pause"]["paused"] is True  # type: ignore[index]
    _say(store, "new", kind="next", text="New wish")
    assert store.recover().status == "clean"

    # The folder itself gone is no "nothing known yet" either.
    shutil.rmtree(store.diary_dir)
    with pytest.raises(DiaryBehindError):
        store.read_state()


def test_a_diary_without_its_mark_waits_for_him(tmp_path: Path) -> None:
    """A new Mac, or a fresh clone beside the old notes: nothing shows that they are the newest."""
    core = _mini_core(tmp_path, git=True)
    store = DiaryStore(core)
    _say(store, "wish", kind="next", text="Good wish")
    mark = _mark_file(core)
    assert stat.S_IMODE(mark.stat().st_mode) == 0o600
    assert b"wish" not in mark.read_bytes()
    for broken in (None, b"{}", b"no mark"):
        if broken is None:
            mark.unlink()
        else:
            mark.write_bytes(broken)
        with pytest.raises(DiaryBehindError, match="newest copy"):
            store.read_state()
        with pytest.raises(DiaryBehindError):
            store.recover(accept=True)


def test_a_mark_that_lags_behind_still_counts_and_catches_up(tmp_path: Path) -> None:
    core = _mini_core(tmp_path, git=True)
    store = DiaryStore(core)
    _say(store, "first", kind="next", text="First wish")
    early = _mark_file(core).read_bytes()
    backup = store.log_path.read_bytes()
    _say(store, "undo", kind="undo", target_id="ev-first")
    # The Mac died after the save and before the mark.
    _mark_file(core).write_bytes(early)
    assert store.read_state()["next"] == {}
    _say(store, "second", kind="next", text="Second wish")
    store.log_path.write_bytes(backup)
    with pytest.raises(DiaryBehindError):
        store.recover(accept=True)


def test_a_damaged_diary_set_aside_keeps_his_pause(tmp_path: Path) -> None:
    core = _mini_core(tmp_path, git=True)
    store = DiaryStore(core)
    _say(store, "pause", kind="pause", paused=True, generation=1)
    trusted = store.log_path.read_bytes()
    damaged = trusted.replace(b"said", b"sajd")
    store.log_path.write_bytes(damaged)
    with pytest.raises(DiaryCorruptError):
        store.recover()
    report = store.recover(accept=True)
    assert report.status == "corrupt_quarantined"
    assert (store.quarantine_dir / report.quarantined_files[0]).read_bytes() == damaged
    with pytest.raises(DiaryCorruptError):
        store.read_state()
    store.log_path.write_bytes(trusted)
    assert store.read_state()["pause"]["paused"] is True  # type: ignore[index]


def test_private_journal_enospc_no_phantom_resurrection_and_dir_sync_error(tmp_path: Path) -> None:
    core = _mini_core(tmp_path)
    # Copy schema files required by StudyStore
    repo_root = Path(__file__).resolve().parents[1]
    schema_dst = core / "system" / "schema"
    schema_dst.mkdir(parents=True)
    for fn in ("study-marks.schema.json", "study-exercise.schema.json"):
        (schema_dst / fn).write_bytes((repo_root / "system/schema" / fn).read_bytes())

    st = StudyStore(core)
    ex1 = {
        "id": "exercise-kern-01",
        "about": "concept-a",
        "task": "Task 1",
        "solution": "Sol 1",
        "solution_by": "official",
        "origin": "official",
        "place": "Sheet 1",
        "number": "1",
        "kept_on": "2027-01-02",
        "run": "run-20270102-abcdef01",
        "status": "active",
    }
    ex2 = dict(ex1, id="exercise-kern-02", number="2", task="Task 2")

    # 1. Inject ENOSPC on item 2 inside save_exercises_batch -> rolls back item 1 cleanly, NO phantom resurrection!
    orig_write = st._journal._write_rel_bytes
    calls = {"n": 0}

    def fail_second_exercise(rel: str, data: bytes, **kw: object) -> None:
        if rel.startswith("exercises/"):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
        orig_write(rel, data, **kw)  # type: ignore[arg-type]

    with patch.object(st._journal, "_write_rel_bytes", side_effect=fail_second_exercise):
        with pytest.raises(StudyStoreError):
            st.save_exercises_batch([ex1, ex2], op_id="op-batch-enospc")

    # Neither item 1 nor item 2 exists, and NO pending journal remains to resurrect later!
    assert st.exercises() == []
    assert not st.has_pending_journal()
    # Subsequent unrelated mark write must NOT resurrect ex1/ex2
    st.set_mark("point:u1:p1", "2027-01-02")
    assert st.exercises() == []

    # 2. Exact idempotency on private-only multi-item batch + conflict on changed intent
    rows, replayed = st.save_exercises_batch([ex1, ex2], op_id="op-batch-ok")
    assert not replayed and len(rows) == 2
    rows_dup, replayed_dup = st.save_exercises_batch([ex1, ex2], op_id="op-batch-ok")
    assert replayed_dup and len(rows_dup) == 2
    with pytest.raises(StudyConflictError):
        st.save_exercises_batch([ex1], op_id="op-batch-ok")

    # 3. Directory fsync errors MUST NOT be swallowed
    with patch("learning_os.store.private_journal.sync_directory", side_effect=OSError(errno.EIO, "dir sync io error")):
        with pytest.raises(PrivateJournalError, match="directory barrier failed"):
            st._journal._fsync_dir(st.root)

    # 4. Corrupt private journal blocks writes, and recover_or_quarantine unblocks non-destructively
    bad_j = st.root / ".journal" / "corrupt-001.json"
    bad_j.write_text("{corrupt-json", encoding="utf-8")
    assert st.has_pending_journal()
    with pytest.raises(StudyStoreError):
        st.set_mark("point:u1:p2", "2027-01-02")
    rec = st.recover_or_quarantine(quarantine_corrupt=True)
    assert len(rec["quarantined"]) == 1
    assert not st.has_pending_journal()
    st.set_mark("point:u1:p2", "2027-01-02")
    assert "point:u1:p2" in st.marks()


def test_backup_finishes_an_interrupted_save_and_refuses_damage(mini_repo: Path) -> None:
    """R2 F4 / REQ-BKP-02: what a crash cut off is finished first. Damage means no backup."""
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
    (mini_repo.parent / "materials").mkdir(exist_ok=True)

    st = StudyStore(mini_repo)
    st.set_mark("point:m1:p1", "2027-01-02")
    diary = DiaryStore(mini_repo)
    diary.commit_batch(_mk_batch("op-bkp-1", [
        {"id": "eb1", "kind": "next", "subject": {"course": "c1", "unit": "u1"}, "text": "Keep me", "basis": "said", "activity": False},
    ]))

    # Clean state: backup manifest succeeds and includes study/diary/log.jsonl!
    manifest = build_backup_manifest(mini_repo, ui_root=ui)
    rm_paths = {row["path"] for row in manifest["entries"] if row["root"] == "reading-memory"}
    assert "diary/log.jsonl" in rm_paths
    assert "study/marks/understood.json" in rm_paths

    # A save that died after its journal was written is completed, then backed up.
    with patch.object(PrivateJournalStore, "apply_operations", side_effect=KeyboardInterrupt), \
            pytest.raises(KeyboardInterrupt):
        st.set_mark("point:m1:p2", "2027-01-02")
    assert st.has_pending_journal()
    build_backup_manifest(mini_repo, ui_root=ui)
    assert not st.has_pending_journal()
    assert "point:m1:p2" in st.marks()

    # A journal nobody can read stays where it is, and there is no backup.
    pending = st.root / ".journal" / "pending-test.json"
    pending.write_text("{", encoding="utf-8")
    with pytest.raises(BackupManifestError, match="BACKUP_PENDING_RECOVERY"):
        build_backup_manifest(mini_repo, ui_root=ui)
    assert pending.is_file()
    pending.unlink()

    # Corrupt DiaryStore frame MUST refuse backup!
    raw = bytearray(diary.log_path.read_bytes())
    raw[raw.index(b"Keep me")] ^= 0x01
    diary.log_path.write_bytes(bytes(raw))
    with pytest.raises(BackupManifestError):
        build_backup_manifest(mini_repo, ui_root=ui)


def test_backup_uniform_reading_page_pending_journals_and_undeclared_subtrees(mini_repo: Path) -> None:
    """REQ-BKP-01 & REQ-BKP-03: uniform pending journal checks + undeclared private subtree gate."""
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
    (mini_repo.parent / "materials").mkdir(exist_ok=True)

    rs = ReadingStore(mini_repo)
    with rs.locked(create=True):
        pass
    assert undeclared_private_subtrees(mini_repo) == []

    # A card journal nobody can read blocks the backup and stays where it is
    rs_pending = rs.root / ".journal" / "pending-rs.json"
    rs_pending.write_text("{", encoding="utf-8")
    with pytest.raises(BackupManifestError, match="BACKUP_PENDING_RECOVERY"):
        build_backup_manifest(mini_repo, ui_root=ui)
    assert rs_pending.is_file(), "a backup never drops a journal it cannot replay"
    rs_pending.unlink()

    # So does a page journal that is no page version
    with rs.page_lock(create=True) as pjournal:
        page_pending = pjournal.root / ".journal" / "pending-page.json"
        page_pending.write_text(json.dumps({"operations": []}), encoding="utf-8")
    with pytest.raises(BackupManifestError, match="BACKUP_PENDING_RECOVERY"):
        build_backup_manifest(mini_repo, ui_root=ui)
    assert page_pending.is_file()
    page_pending.unlink()

    # Derived cache subtree is explicitly exempt; any other undeclared subtree fails the gate
    (rs.root / "derived").mkdir(exist_ok=True)
    assert undeclared_private_subtrees(mini_repo) == []
    (rs.root / "rogue_unbacked").mkdir(exist_ok=True)
    assert undeclared_private_subtrees(mini_repo) == ["rogue_unbacked"]
    (rs.root / "rogue_unbacked").rmdir()


def _v2_env(
    root: Path,
    *,
    capability: str,
    payload: dict[str, object],
    key: str,
    channel: str = "codex",
    expected_revisions: dict[str, int] | None = None,
) -> dict[str, object]:
    from learning_os.store.contracts.gateway import intent_sha256

    envelope: dict[str, object] = {
        "schema_version": 2,
        "request_id": f"req-{key}",
        "idempotency_key": key,
        "capability": capability,
        "channel": channel,
        "expected_snapshot": f"sha256:{canonical_fingerprint(root)}",
        "expected_revisions": dict(expected_revisions or {}),
        "payload": payload,
        "approval": {
            "kind": "operator-approval",
            "subject_sha256": "",
        },
    }
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)  # type: ignore[index]
    return envelope


def test_study_save_and_take_back_single_store_boundary_and_private_replay(mini_repo: Path) -> None:
    """M2-R11-R13 / R2 F1-F2: mixed store refused before mutation; private-only atomic & idempotent."""
    defs = command_definitions(mini_repo)
    private_ex_1 = {
        "type": "exercise",
        "about": "Expected value",
        "task": "Private official task one.",
        "origin": "official",
        "place": "Sheet 1",
        "number": "1",
    }
    private_ex_2 = {
        "type": "exercise",
        "about": "Expected value",
        "task": "Private official task two.",
        "origin": "official",
        "place": "Sheet 1",
        "number": "2",
    }
    canonical_guess = {
        "type": "guess",
        "from": "Expected value",
        "kind": "contrasts-with",
        "to": "Variance",
        "reason": "mixed store probe",
    }

    # 1. Mixed private + canonical study.save MUST refuse with zero side effects
    mixed_env = _v2_env(
        mini_repo,
        capability="study.save",
        payload={"run": "run-20270102-11111111", "items": [private_ex_1, canonical_guess]},
        key="m2-mixed-save-1",
    )
    out_mixed = run_gateway(
        mini_repo, mixed_env, requested="study.save", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "study.save"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert not out_mixed.ok
    assert out_mixed.error is not None
    assert "cannot mix private exercises" in str(out_mixed.error["message"])
    assert StudyStore(mini_repo).exercises() == []

    # 2. Private-only multi-item study.save commits atomically and exact retry replays cleanly
    priv_env = _v2_env(
        mini_repo,
        capability="study.save",
        payload={"run": "run-20270102-22222222", "items": [private_ex_1, private_ex_2]},
        key="m2-priv-save-1",
    )
    out_1 = run_gateway(
        mini_repo, priv_env, requested="study.save", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "study.save"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert out_1.ok and not out_1.replayed, out_1.error
    assert len(StudyStore(mini_repo).exercises()) == 2
    created_ids = list(out_1.payload["created_ids"])  # type: ignore[index, arg-type]

    # Exact retry returns replayed=True without duplicate or "exists already" error
    out_2 = run_gateway(
        mini_repo, priv_env, requested="study.save", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "study.save"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert out_2.ok and out_2.replayed, out_2.error
    assert out_2.payload is not None and out_2.payload["created_ids"] == created_ids
    assert len(StudyStore(mini_repo).exercises()) == 2

    # Same idempotency key with different payload MUST conflict with IDEMPOTENCY_CONFLICT
    conflict_env = _v2_env(
        mini_repo,
        capability="study.save",
        payload={"run": "run-20270102-22222222", "items": [private_ex_1]},
        key="m2-priv-save-1",
    )
    out_conf = run_gateway(
        mini_repo, conflict_env, requested="study.save", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "study.save"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert not out_conf.ok
    assert out_conf.error is not None and out_conf.error["code"] == "IDEMPOTENCY_CONFLICT"

    # 3. Private-only study.take-back withdraws atomically & exact retry replays
    tb_env = _v2_env(
        mini_repo,
        capability="study.take-back",
        payload={"ids": created_ids},
        key="m2-priv-tb-1",
    )
    tb_1 = run_gateway(
        mini_repo, tb_env, requested="study.take-back", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "study.take-back"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert tb_1.ok and not tb_1.replayed, tb_1.error
    assert all(row["status"] == "withdrawn" for row in StudyStore(mini_repo).exercises())

    tb_2 = run_gateway(
        mini_repo, tb_env, requested="study.take-back", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "study.take-back"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert tb_2.ok and tb_2.replayed, tb_2.error

    # 4. Mixed private + canonical study.take-back MUST refuse without mutation
    canon_env = _v2_env(
        mini_repo,
        capability="study.save",
        payload={"run": "run-20270102-33333333", "items": [canonical_guess]},
        key="m2-canon-save-1",
        expected_revisions={
            "concept-expected-value.contrasts-with.concept-variance": 0,
            "registry-concept-relations": 0,
            "study-request:m2-canon-save-1": 0,
        },
    )
    c_out = run_gateway(
        mini_repo, canon_env, requested="study.save", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "study.save"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert c_out.ok, c_out.error
    canon_id = str(c_out.payload["created_ids"][0])  # type: ignore[index]
    mixed_tb = _v2_env(
        mini_repo,
        capability="study.take-back",
        payload={"ids": [created_ids[0], canon_id], "restore": True},
        key="m2-mixed-tb-1",
    )
    mtb_out = run_gateway(
        mini_repo, mixed_tb, requested="study.take-back", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "study.take-back"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert not mtb_out.ok and mtb_out.error is not None
    assert "cannot mix private exercises" in str(mtb_out.error["message"])


def test_cli_after_receipt_before_bookkeeping_replay_and_tamper_refusal(mini_repo: Path) -> None:
    """R2 F5 / REQ-SAFE-02: clean lost-ledger replay succeeds via receipt proof; tampered ledger refuses."""
    from learning_os.store.session_ledger import session_ledger as _session_ledger

    defs = command_definitions(mini_repo)
    env = _v2_env(
        mini_repo,
        capability="capture.create",
        payload={"text": "After-receipt recovery proof note."},
        key="m2-after-receipt-01",
        channel="operator",
        expected_revisions={"capture-request:m2-after-receipt-01": 0},
    )
    first = run_gateway(
        mini_repo, env, requested="capture.create", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "capture.create"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert first.ok, first.error
    # Simulate crash after receipt durable before session ledger write
    _session_ledger(mini_repo).unlink(missing_ok=True)
    assert not _session_ledger(mini_repo).is_file()

    # Exact retry proves shared ledgers + authored bytes and repairs session ledger cleanly
    second = run_gateway(
        mini_repo, env, requested="capture.create", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "capture.create"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert second.ok and second.replayed, second.error
    assert _session_ledger(mini_repo).is_file()

    # Now tamper revisions.yaml out-of-band AND remove session ledger -> MUST still fail closed!
    _session_ledger(mini_repo).unlink(missing_ok=True)
    rev_path = mini_repo / "operations" / "transactions" / "revisions.yaml"
    rev_path.write_text(rev_path.read_text(encoding="utf-8") + "# out-of-band tamper\n", encoding="utf-8")
    third = run_gateway(
        mini_repo, env, requested="capture.create", definitions=defs,
        attempt=diag_tracer.begin_attempt({"capability": "capture.create"}),
        replay_only=False, ingress=INGRESS_CLI,
    )
    assert not third.ok and third.error is not None
    assert third.error["code"] == "INTERNAL_FAILURE"
    assert not _session_ledger(mini_repo).is_file()


def test_same_store_rejects_reused_attempt_and_late_capture(tmp_path: Path) -> None:
    store = DiaryStore(_mini_core(tmp_path, git=True))
    _say(store, "try-1", kind="went", attempt="a1")
    with pytest.raises(DiaryConflictError):
        _say(store, "try-2", kind="went", attempt="a1")
    with pytest.raises(DiaryConflictError):
        store.commit_batch(_mk_batch("old-turn", [
            {"id": "late", "kind": "next", "basis": "said", "text": "old"},
        ]), expected_head=0)
    assert len(store.read_batches()) == 1


def test_acknowledged_torn_line_cannot_be_truncated(tmp_path: Path) -> None:
    store = DiaryStore(_mini_core(tmp_path, git=True))
    _say(store, "wish", kind="next", text="old")
    _say(store, "close", kind="undo", target_id="ev-wish")
    damaged = store.log_path.read_bytes()[:-1]
    store.log_path.write_bytes(damaged)
    with pytest.raises(DiaryBehindError):
        store.recover(accept=True)
    assert store.log_path.read_bytes() == damaged


def test_replacing_history_with_a_valid_same_length_prefix_fails_closed(tmp_path: Path) -> None:
    store = DiaryStore(_mini_core(tmp_path / "source", git=True))
    other = DiaryStore(_mini_core(tmp_path / "replacement", git=True))
    for target, text in [(store, "Valid"), (other, "Wrong")]:
        _say(target, "wish", kind="next", text=text)
        _say(target, "stop", kind="pause", paused=True, generation=1)
    assert store.log_path.read_bytes().splitlines()[-1] == other.log_path.read_bytes().splitlines()[-1]
    store.log_path.write_bytes(other.log_path.read_bytes())
    for attempt in (store.read_state, store.verify_for_backup, store.recover):
        with pytest.raises(DiaryBehindError):
            attempt()
