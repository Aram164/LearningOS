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
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import cast

from learning_os.store import observations
from learning_os.store.contracts.json_schema import ContractValidationError, validate_contract
from learning_os.store.private_journal import (
    PrivateJournalError,
    PrivateJournalStore,
    parse_strict_json_object,
    record_json_bytes,
)

ALLOWED_SUBTREES = ("marks", "exercises")
STUDY_SUBDIR = "study"
MARKS_SCHEMA = "study-marks.schema.json"
EXERCISE_SCHEMA = "study-exercise.schema.json"
MARKS_REL = "marks/understood.json"
EXERCISE_DIR = "exercises"
_EXERCISE_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")
EXERCISE_STATUSES = frozenset({"active", "withdrawn", "rejected"})
_EXERCISE_CONTENT_FIELDS = (
    "about", "task", "solution", "solution_by", "origin", "place", "number",
)


class StudyStoreError(Exception):
    """Raised when the private study store cannot be read or written."""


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
        return self._validate_exercise(data, expected_id=exercise_id)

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
            self._write_exercise_locked(checked, create_only=False)
        return checked

    def exercise_mtime(self, exercise_id: str) -> float | None:
        """File modification timestamp for ordering same-day private runs, or None."""
        try:
            path = self._exercise_file(exercise_id)
            st = os.lstat(path)
        except (StudyStoreError, OSError):
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        return float(st.st_mtime)

    def set_exercise_status(self, exercise_id: str, status: str) -> dict[str, object]:
        if status not in EXERCISE_STATUSES:
            raise StudyStoreError(f"unknown exercise status: {status!r}")
        with self.locked(create=True):
            path = self._exercise_file(exercise_id)
            try:
                st = os.lstat(path)
                orig_ns = (st.st_atime_ns, st.st_mtime_ns)
            except OSError:
                orig_ns = None
            record = self._read_exercise_unlocked(exercise_id)
            record["status"] = status
            self._write_exercise_locked(record, create_only=False)
            if orig_ns is not None:
                with contextlib.suppress(OSError):
                    os.utime(path, ns=orig_ns)
            return record


