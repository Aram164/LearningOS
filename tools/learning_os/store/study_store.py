"""The private study folder beside the Core repository (Step 4).

Stores what Aram marked understood and exercises written by other people in
``LearningOS/reading-memory/study/`` (subfolders ``marks`` and ``exercises``).
The store is bound strictly by ``PrivateJournalStore`` with owner-only
permissions, atomic journaled writes and no two paths out of the folder. Nothing
here ever enters the public repositories, receipts, logs, generated files or
search indexes.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import stat
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import cast

from learning_os.store import observations
from learning_os.store.contracts.json_schema import ContractValidationError, validate_contract
from learning_os.store.private_journal import (
    PrivateJournalError,
    PrivateJournalStore,
    PrivateJournalUncertainError,
    parse_strict_json_object,
    record_json_bytes,
)

ALLOWED_SUBTREES = ("marks", "exercises", "idempotency")
STUDY_SUBDIR = "study"
MARKS_SCHEMA = "study-marks.schema.json"
EXERCISE_SCHEMA = "study-exercise.schema.json"
MARKS_REL = "marks/understood.json"
EXERCISE_DIR = "exercises"
IDEMPOTENCY_DIR = "idempotency"
_EXERCISE_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")
EXERCISE_STATUSES = frozenset({"active", "withdrawn", "rejected"})
_EXERCISE_CONTENT_FIELDS = (
    "about", "task", "solution", "solution_by", "origin", "place", "number",
)


class StudyStoreError(Exception):
    """Raised when the private study store cannot be read or written."""


class StudyConflictError(StudyStoreError):
    """Raised on idempotency intent conflict."""


class StudyUncertainError(StudyStoreError):
    """Raised when a private study write failed with incomplete rollback."""


class StudyCorruptRecordError(StudyStoreError):
    """Raised when a stored study record is unreadable or invalid."""


class StudyExerciseNotFoundError(StudyStoreError):
    """Raised when a named private exercise file does not exist."""


class StudyExerciseExistsError(StudyStoreError):
    """Raised when a create-only exercise ID is already stored."""


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")


def exercise_content_sha256(record: Mapping[str, object]) -> str:
    """Fingerprint of the exercise content (mutable status and run excluded)."""
    payload = {key: record.get(key) for key in _EXERCISE_CONTENT_FIELDS}
    return hashlib.sha256(_canonical(payload)).hexdigest()


def valid_exercise_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.startswith("exercise-")
        and len(value) > len("exercise-")
        and all(ch in _EXERCISE_ID_CHARS for ch in value)
        and "--" not in value
        and not value.endswith("-")
    )


def _day(value: object, *, label: str) -> str:
    if not isinstance(value, str):
        raise StudyStoreError(f"{label} must be YYYY-MM-DD")
    try:
        dt.date.fromisoformat(value)
    except ValueError as exc:
        raise StudyStoreError(f"{label} must be YYYY-MM-DD: {value!r}") from exc
    return value


class StudyStore:
    """Marks (understood) and private exercises under ``reading-memory/study/``."""

    def __init__(
        self,
        core_root: Path,
        *,
        root: Path | None = None,
        is_private_authority_root: bool = False,
    ) -> None:
        self.core_root = Path(core_root).resolve()
        try:
            self._journal = PrivateJournalStore(
                self.core_root,
                allowed_subtrees=ALLOWED_SUBTREES,
                subtree=STUDY_SUBDIR,
                root=root,
                is_private_authority_root=is_private_authority_root,
                recover_on_read=False,
            )
        except PrivateJournalError as exc:
            raise StudyStoreError(f"study store authority refused: {exc}") from exc
        self.authority = self._journal.authority
        self.root = self._journal.root

    def exists(self) -> bool:
        try:
            return self._journal.exists()
        except PrivateJournalError as exc:
            raise StudyStoreError(str(exc)) from exc

    @contextlib.contextmanager
    def locked(
        self,
        *,
        create: bool = False,
        shared: bool = False,
        recover: bool | None = None,
    ) -> Iterator[bool]:
        """Exclusive lock (default) completes a pending journal; shared reads never recover."""
        if shared and recover:
            raise StudyStoreError("cannot run journal recovery under a shared read lock")
        do_recover = (not shared) if recover is None else recover
        try:
            with self._journal.locked(
                create=create, shared=shared, recover=do_recover,
            ) as present:
                yield present
        except PrivateJournalError as exc:
            raise StudyStoreError(str(exc)) from exc

    def _validate(self, schema: str, data: object, *, label: str) -> None:
        try:
            validate_contract(self.core_root, schema, data, label=label)
        except ContractValidationError as exc:
            raise StudyCorruptRecordError(f"{label}: {exc}") from exc

    # ------------------------------------------------------------------ marks

    def _marks_file(self) -> Path:
        return self.root / MARKS_REL

    def _read_marks_unlocked(self) -> dict[str, dict[str, object]]:
        path = self._marks_file()
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise StudyCorruptRecordError(f"unreadable study marks: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise StudyCorruptRecordError(f"study marks must be a regular file: {path}")
        try:
            raw = self._journal.read_file_bytes(path)
        except PrivateJournalError as exc:
            raise StudyCorruptRecordError(str(exc)) from exc
        try:
            data = parse_strict_json_object(raw, source_label="study marks")
        except PrivateJournalError as exc:
            raise StudyCorruptRecordError(str(exc)) from exc
        self._validate(MARKS_SCHEMA, data, label="study marks")
        out: dict[str, dict[str, object]] = {}
        for row in cast(list[Mapping[str, object]], data["marks"]):
            target = str(row["target"])
            if target in out:
                raise StudyCorruptRecordError(f"study marks repeat target {target!r}")
            out[target] = {
                "target": target,
                "understood_on": str(row["understood_on"]),
                "points_shown": list(cast(list[str], row["points_shown"])),
            }
        return out

    def _write_marks_locked(self, marks: Mapping[str, Mapping[str, object]]) -> None:
        rows = [dict(marks[target]) for target in sorted(marks)]
        data = {"schema_version": 1, "marks": rows}
        self._validate(MARKS_SCHEMA, data, label="study marks")
        self._journal.commit([{
            "op": "write",
            "path": MARKS_REL,
            "data": record_json_bytes(data).decode("utf-8"),
        }])

    def marks(self) -> dict[str, dict[str, object]]:
        """All stored marks by target (shared lock, never creates the folder)."""
        with self.locked(shared=True) as present:
            if not present:
                return {}
            return self._read_marks_unlocked()

    def mark(self, target: str) -> dict[str, object] | None:
        return self.marks().get(target)

    def set_mark(
        self, target: str, understood_on: str | None = None, *, points_shown: Sequence[str] = (),
    ) -> dict[str, object]:
        if not isinstance(target, str) or not target.strip():
            raise StudyStoreError("a mark needs a target ID")
        day = understood_on or observations.today().isoformat()
        _day(day, label="understood_on")
        clean_points = list(dict.fromkeys(str(p) for p in points_shown if isinstance(p, str) and p))
        record: dict[str, object] = {
            "target": target,
            "understood_on": day,
            "points_shown": clean_points,
        }
        with self.locked(create=True):
            marks = self._read_marks_unlocked()
            marks[target] = record
            self._write_marks_locked(marks)
        return record

    def clear_mark(self, target: str) -> bool:
        with self.locked(create=False) as present:
            if not present:
                return False
            marks = self._read_marks_unlocked()
            if target not in marks:
                return False
            del marks[target]
            self._write_marks_locked(marks)
            return True

    # -------------------------------------------------------------- exercises

    def _exercises_dir(self) -> Path:
        return self.root / EXERCISE_DIR

    def _exercise_file(self, exercise_id: str) -> Path:
        if not valid_exercise_id(exercise_id):
            raise StudyStoreError(f"invalid exercise ID: {exercise_id!r}")
        return self._exercises_dir() / f"{exercise_id}.json"

    def _validate_exercise(self, record: Mapping[str, object], *, expected_id: str | None = None) -> dict[str, object]:
        self._validate(EXERCISE_SCHEMA, dict(record), label="study exercise")
        out = dict(record)
        exercise_id = str(out["id"])
        if not valid_exercise_id(exercise_id):
            raise StudyCorruptRecordError(f"invalid exercise ID: {exercise_id!r}")
        if expected_id is not None and exercise_id != expected_id:
            raise StudyCorruptRecordError(
                f"exercise file {expected_id} carries another ID {exercise_id!r}"
            )
        if str(out["sha256"]) != exercise_content_sha256(out):
            raise StudyCorruptRecordError(f"exercise {exercise_id} content digest mismatch")
        return out

    def _read_exercise_unlocked(self, exercise_id: str) -> dict[str, object]:
        path = self._exercise_file(exercise_id)
        try:
            st = os.lstat(path)
        except FileNotFoundError as exc:
            raise StudyExerciseNotFoundError(
                f"no such private exercise: {exercise_id}"
            ) from exc
        except OSError as exc:
            raise StudyCorruptRecordError(f"unreadable private exercise: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise StudyCorruptRecordError(f"private exercise must be a regular file: {path}")
        try:
            raw = self._journal.read_file_bytes(path)
        except PrivateJournalError as exc:
            raise StudyCorruptRecordError(str(exc)) from exc
        try:
            data = parse_strict_json_object(raw, source_label="study exercise")
        except PrivateJournalError as exc:
            raise StudyCorruptRecordError(str(exc)) from exc
        record = self._validate_exercise(data, expected_id=exercise_id)
        # Read legacy times under the same lock as the content. Persist on next edit only.
        record.setdefault("kept_at_ns", max(0, st.st_mtime_ns))
        return record

    def _write_exercise_locked(self, record: Mapping[str, object], *, create_only: bool) -> None:
        checked = self._validate_exercise(record)
        exercise_id = str(checked["id"])
        rel = f"{EXERCISE_DIR}/{exercise_id}.json"
        self._journal.commit([{
            "op": "write",
            "path": rel,
            "data": record_json_bytes(checked).decode("utf-8"),
            "create_only": bool(create_only),
        }])

    def exercises(self, *, include_inactive: bool = True) -> list[dict[str, object]]:
        """All exercise records sorted by ID (shared lock, never creates the folder)."""
        with self.locked(shared=True) as present:
            if not present:
                return []
            directory = self._exercises_dir()
            try:
                st = os.lstat(directory)
            except FileNotFoundError:
                return []
            except OSError as exc:
                raise StudyCorruptRecordError(f"unreadable study exercises: {exc}") from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise StudyCorruptRecordError(f"study exercises must be a real directory: {directory}")
            rows: list[dict[str, object]] = []
            for name in sorted(os.listdir(directory)):
                if name.startswith(".") or not name.endswith(".json"):
                    continue
                exercise_id = name[: -len(".json")]
                record = self._read_exercise_unlocked(exercise_id)
                if not include_inactive and record.get("status") != "active":
                    continue
                rows.append(record)
            return rows

    def exercise(self, exercise_id: str) -> dict[str, object] | None:
        with self.locked(shared=True) as present:
            if not present:
                return None
            try:
                return self._read_exercise_unlocked(exercise_id)
            except StudyExerciseNotFoundError:
                return None

    def save_exercise(self, record: Mapping[str, object], *, create_only: bool = True) -> dict[str, object]:
        """Validate and store one exercise; the content digest is filled when absent."""
        candidate = dict(record)
        if not valid_exercise_id(candidate.get("id")):
            raise StudyStoreError(f"invalid exercise ID: {candidate.get('id')!r}")
        _day(candidate.get("kept_on"), label="kept_on")
        if not isinstance(candidate.get("run"), str):
            raise StudyStoreError("an exercise needs its run ID")
        expected_sha = exercise_content_sha256(candidate)
        if "sha256" in candidate and str(candidate["sha256"]) != expected_sha:
            raise StudyStoreError("exercise sha256 does not match its content")
        candidate["sha256"] = expected_sha
        if candidate.get("status") not in EXERCISE_STATUSES:
            raise StudyStoreError("exercise status must be active, withdrawn or rejected")
        checked = self._validate_exercise(candidate)
        with self.locked(create=True):
            existing_path = self._exercise_file(str(checked["id"]))
            if existing_path.exists():
                existing = self._read_exercise_unlocked(str(checked["id"]))
                if create_only:
                    raise StudyExerciseExistsError(
                        f"private exercise {checked['id']} already exists"
                    )
                if exercise_content_sha256(existing) != exercise_content_sha256(checked):
                    raise StudyStoreError(f"private exercise {checked['id']} content is immutable")
                checked["kept_at_ns"] = existing["kept_at_ns"]
            else:
                checked["kept_at_ns"] = time.time_ns()
            self._write_exercise_locked(checked, create_only=False)
        return checked

    def set_exercise_status(self, exercise_id: str, status: str) -> dict[str, object]:
        if status not in EXERCISE_STATUSES:
            raise StudyStoreError(f"unknown exercise status: {status!r}")
        with self.locked(create=True):
            record = self._read_exercise_unlocked(exercise_id)
            record["status"] = status
            self._write_exercise_locked(record, create_only=False)
            return record

    # ---------------------------------------------- pending recovery & batching

    def has_pending_journal(self) -> bool:
        """Read-only check for uncommitted StudyStore journals (used by backup_manifest)."""
        try:
            return self._journal.has_pending_journal()
        except PrivateJournalError as exc:
            raise StudyStoreError(str(exc)) from exc

    def pending_journal_names(self) -> list[str]:
        try:
            return self._journal.pending_journal_names()
        except PrivateJournalError as exc:
            raise StudyStoreError(str(exc)) from exc

    def recover_or_quarantine(self, *, quarantine_corrupt: bool = False) -> dict[str, list[str]]:
        """Replay valid pending journals and optionally quarantine unreadable ones non-destructively."""
        try:
            with self.locked(create=False, shared=False, recover=False) as present:
                if not present:
                    return {"replayed": [], "removed_temps": [], "quarantined": []}
                quarantined: list[str] = []
                if quarantine_corrupt:
                    quarantined = self._journal.quarantine_corrupt_journals()
                replayed, removed_temps = self._journal.recover_pending(scan_stale_temps=True)
                return {
                    "replayed": replayed,
                    "removed_temps": removed_temps,
                    "quarantined": quarantined,
                }
        except PrivateJournalError as exc:
            raise StudyStoreError(str(exc)) from exc

    def _idempotency_rel(self, op_id: str) -> str:
        digest = hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:32]
        return f"{IDEMPOTENCY_DIR}/op-{digest}.json"

    def _read_idempotency_unlocked(self, op_id: str) -> dict[str, object] | None:
        rel = self._idempotency_rel(op_id)
        path = self.root / rel
        if not path.exists():
            return None
        try:
            raw = self._journal.read_file_bytes(path)
            return parse_strict_json_object(raw, source_label=f"idempotency {op_id}")
        except PrivateJournalError as exc:
            raise StudyCorruptRecordError(str(exc)) from exc

    def replay_operation(
        self,
        op_id: str,
        *,
        intent_sha256: str,
    ) -> dict[str, object] | None:
        """Return prior idempotency record for an exact retry, or None if absent.

        Raises ``StudyConflictError`` if ``op_id`` was committed with a
        different ``intent_sha256``. Enriches the returned record with the
        current live status of every referenced exercise so withdrawn or
        rejected exercises are never presented as still active.
        """
        with self.locked(shared=True) as present:
            if not present:
                return None
            prior = self._read_idempotency_unlocked(op_id)
            if prior is None:
                return None
            if str(prior.get("intent_sha256")) != intent_sha256:
                raise StudyConflictError(
                    f"idempotency conflict for op_id {op_id!r}: intent differs"
                )
            out = dict(prior)
            prior_ids = prior.get("exercise_ids")
            current_statuses: dict[str, str] = {}
            if isinstance(prior_ids, list):
                for eid in prior_ids:
                    row = self._read_exercise_unlocked(str(eid))
                    current_statuses[str(eid)] = str(row.get("status") or "active")
            out["current_statuses"] = current_statuses
            return out

    def save_exercises_batch(
        self,
        records: Sequence[Mapping[str, object]],
        *,
        op_id: str | None = None,
        intent_sha256: str | None = None,
        create_only: bool = True,
        response_payload: Mapping[str, object] | None = None,
    ) -> tuple[list[dict[str, object]], bool]:
        """Atomically persist one or more private exercises with optional op_id idempotency.

        Returns ``(stored_records, replayed)``. Either all exercises and the
        idempotency record commit together or none do (eliminating R2 H1/F2
        partial multi-item ENOSPC wedges and private-only replay refusals).
        """
        if not records:
            return [], False
        prepared: list[dict[str, object]] = []
        seen_ids: set[str] = set()
        for raw_rec in records:
            candidate = dict(raw_rec)
            ex_id_obj = candidate.get("id")
            if not valid_exercise_id(ex_id_obj):
                raise StudyStoreError(f"invalid exercise ID: {ex_id_obj!r}")
            ex_id = str(ex_id_obj)
            if ex_id in seen_ids:
                raise StudyStoreError(f"duplicate exercise ID in batch: {ex_id!r}")
            seen_ids.add(ex_id)
            _day(candidate.get("kept_on"), label="kept_on")
            if not isinstance(candidate.get("run"), str):
                raise StudyStoreError("an exercise needs its run ID")
            expected_sha = exercise_content_sha256(candidate)
            if "sha256" in candidate and str(candidate["sha256"]) != expected_sha:
                raise StudyStoreError("exercise sha256 does not match its content")
            candidate["sha256"] = expected_sha
            if candidate.get("status") not in EXERCISE_STATUSES:
                raise StudyStoreError("exercise status must be active, withdrawn or rejected")
            prepared.append(self._validate_exercise(candidate))

        effective_intent = intent_sha256 or hashlib.sha256(_canonical(prepared)).hexdigest()
        with self.locked(create=True):
            if op_id is not None:
                prior = self._read_idempotency_unlocked(op_id)
                if prior is not None:
                    if str(prior.get("intent_sha256")) != effective_intent:
                        raise StudyConflictError(
                            f"idempotency conflict for op_id {op_id!r}: intent differs"
                        )
                    prior_ids = prior.get("exercise_ids")
                    out_rows: list[dict[str, object]] = []
                    if isinstance(prior_ids, list):
                        for eid in prior_ids:
                            row = self._read_exercise_unlocked(str(eid))
                            out_rows.append(row)
                    return out_rows, True

            ops: list[dict[str, object]] = []
            final_rows: list[dict[str, object]] = []
            for checked in prepared:
                ex_id = str(checked["id"])
                existing_path = self._exercise_file(ex_id)
                if existing_path.exists():
                    existing = self._read_exercise_unlocked(ex_id)
                    if create_only:
                        raise StudyExerciseExistsError(
                            f"private exercise {ex_id} already exists"
                        )
                    if exercise_content_sha256(existing) != exercise_content_sha256(checked):
                        raise StudyStoreError(f"private exercise {ex_id} content is immutable")
                    checked["kept_at_ns"] = existing["kept_at_ns"]
                else:
                    checked["kept_at_ns"] = time.time_ns()
                ops.append({
                    "op": "write",
                    "path": f"{EXERCISE_DIR}/{ex_id}.json",
                    "data": record_json_bytes(checked).decode("utf-8"),
                    "create_only": False,
                })
                final_rows.append(checked)
            if op_id is not None:
                idem_doc: dict[str, object] = {
                    "schema_version": 1,
                    "op_id": op_id,
                    "action": "save_exercises_batch",
                    "intent_sha256": effective_intent,
                    "exercise_ids": [str(r["id"]) for r in final_rows],
                }
                if response_payload is not None:
                    idem_doc["response"] = dict(response_payload)
                ops.append({
                    "op": "write",
                    "path": self._idempotency_rel(op_id),
                    "data": record_json_bytes(idem_doc).decode("utf-8"),
                    "create_only": False,
                })
            try:
                self._journal.commit(ops)
            except PrivateJournalUncertainError as exc:
                raise StudyUncertainError(str(exc)) from exc
            except PrivateJournalError as exc:
                raise StudyStoreError(str(exc)) from exc
            return final_rows, False

    def set_exercises_status_batch(
        self,
        updates: Sequence[tuple[str, str]],
        *,
        op_id: str | None = None,
        intent_sha256: str | None = None,
        response_payload: Mapping[str, object] | None = None,
    ) -> tuple[list[dict[str, object]], bool]:
        """Atomically update statuses of one or more private exercises with optional op_id replay."""
        if not updates:
            return [], False
        for _eid, status in updates:
            if status not in EXERCISE_STATUSES:
                raise StudyStoreError(f"unknown exercise status: {status!r}")
        effective_intent = intent_sha256 or hashlib.sha256(
            _canonical([[eid, st] for eid, st in updates])
        ).hexdigest()
        with self.locked(create=True):
            if op_id is not None:
                prior = self._read_idempotency_unlocked(op_id)
                if prior is not None:
                    if str(prior.get("intent_sha256")) != effective_intent:
                        raise StudyConflictError(
                            f"idempotency conflict for op_id {op_id!r}: intent differs"
                        )
                    prior_ids = prior.get("exercise_ids")
                    out_rows: list[dict[str, object]] = []
                    if isinstance(prior_ids, list):
                        for eid in prior_ids:
                            out_rows.append(self._read_exercise_unlocked(str(eid)))
                    return out_rows, True

            ops: list[dict[str, object]] = []
            updated_rows: list[dict[str, object]] = []
            for eid, status in updates:
                record = self._read_exercise_unlocked(eid)
                record["status"] = status
                checked = self._validate_exercise(record)
                ops.append({
                    "op": "write",
                    "path": f"{EXERCISE_DIR}/{eid}.json",
                    "data": record_json_bytes(checked).decode("utf-8"),
                    "create_only": False,
                })
                updated_rows.append(checked)
            if op_id is not None:
                idem_doc: dict[str, object] = {
                    "schema_version": 1,
                    "op_id": op_id,
                    "action": "set_exercises_status_batch",
                    "intent_sha256": effective_intent,
                    "exercise_ids": [eid for eid, _ in updates],
                }
                if response_payload is not None:
                    idem_doc["response"] = dict(response_payload)
                ops.append({
                    "op": "write",
                    "path": self._idempotency_rel(op_id),
                    "data": record_json_bytes(idem_doc).decode("utf-8"),
                    "create_only": False,
                })
            try:
                self._journal.commit(ops)
            except PrivateJournalUncertainError as exc:
                raise StudyUncertainError(str(exc)) from exc
            except PrivateJournalError as exc:
                raise StudyStoreError(str(exc)) from exc
            return updated_rows, False
