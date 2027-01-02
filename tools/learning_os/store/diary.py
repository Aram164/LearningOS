"""Framed-JSONL private learner-memory store (Milestone 2 persistence kernel).

Implements the empirically selected single private persistence authority under
``LearningOS/reading-memory/diary/log.jsonl`` (outside ``study/`` so model
sandboxes cannot read raw diary bytes directly):
- Versioned length + CRC32 framed batches (``LOSD1:<hex_len>:<hex_crc32> <json>\\n``).
- Exclusive/shared ``fcntl.flock`` serialization, ``O_NOFOLLOW``, owner-only
  ``0o700``/``0o600`` modes, hardlink refusal, short-write loop, and non-swallowed
  ``F_FULLFSYNC`` file + directory barriers.
- Exact ``op_id`` + ``intent_sha256`` idempotency checked before pause/version rules.
- Truthful separation of refused (proven absent), committed, and uncertain outcomes,
  with lock-serialized reconciliation by ``op_id``.
- Torn-tail proof & non-destructive quarantine; mid-file corruption fails closed
  for reads, writes, automatic capture, and backup certification.
- A mark beside Git's own state says how far this Mac got. A diary put back from
  an older copy lacks withdrawals, so it stays closed until the learner decides.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import os
import stat
import time
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from learning_os.domain.failures import WriteRefused
from learning_os.domain.learner_state import (
    DIARY_SCHEMA_VERSION,
    LearnerStateError,
    ReplayDisposition,
    canonical_diary_bytes,
    compute_intent_sha256,
    reduce_diary_batches,
    replay_status_for_op,
    validate_diary_batch,
)
from learning_os.store import observations
from learning_os.store.contracts.write_scopes import guard_tool_output_path, path_segment
from learning_os.store.fs import sync_directory, sync_fd
from learning_os.store.private_journal import (
    DIR_MODE,
    FILE_MODE,
    PrivateAuthority,
    PrivateAuthorityError,
    PrivateJournalError,
    parse_strict_json_object,
)
from learning_os.store.session_ledger import diary_mark_path
from learning_os.store.study_fence import READING_MEMORY_DIRNAME

FRAME_MAGIC = b"LOSD1"
DIARY_SUBTREE = "diary"
LOG_FILENAME = "log.jsonl"
LOCK_FILENAME = ".lock"
QUARANTINE_DIRNAME = "quarantine"


class DiaryError(Exception):
    """Base error for private diary persistence."""


class DiaryRefusedError(DiaryError):
    """Pre-write validation or policy refusal; proven zero effect on disk."""


class DiaryConflictError(DiaryRefusedError):
    """Same op_id with differing intent, version mismatch, or pause fence."""


class DiaryUncertainError(DiaryError):
    """Persistence barrier or I/O failed; caller must reconcile by op_id before retry."""


class DiaryCorruptError(DiaryError):
    """Storage corruption detected; affected scope blocked and backup refused."""

    def __init__(
        self,
        message: str,
        *,
        scope_known: bool = False,
        affected_courses: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(message)
        self.scope_known = scope_known
        self.affected_courses = affected_courses


class DiaryClosedError(DiaryError):
    """This session may not read the diary, as in a chat's sandbox. Nothing is wrong with it."""


class DiaryBehindError(DiaryError):
    """This copy lacks something saved on this Mac, or nothing shows that it does not."""


@dataclass(frozen=True)
class DiaryRecoveryReport:
    """Result of an explicit non-destructive diary recovery / quarantine check."""

    status: str  # "clean" | "torn_tail_quarantined" | "corrupt_quarantined" | "older_copy_accepted"
    quarantined_files: tuple[str, ...]
    recovered_batches: int
    detail: str


@dataclass(frozen=True)
class _Mark:
    """How far this Mac got: the last save, and what must still hold in an older copy."""

    seq: int = 0
    sha256: str = ""
    withdrawn: frozenset[str] = frozenset()
    paused: bool = False

    def through(self, batches: Sequence[Mapping[str, object]]) -> _Mark:
        """This mark moved on to the last of ``batches``; one that lagged behind catches up."""
        withdrawn, paused = set(self.withdrawn), self.paused
        for batch in batches[self.seq:]:
            for event in cast("list[Mapping[str, object]]", batch["events"]):
                if event["kind"] == "undo":
                    withdrawn.add(str(event["target_id"]))
                elif event["kind"] == "pause":
                    paused = event["paused"] is True
        return _Mark(
            len(batches), _batch_sha256(batches[-1]) if batches else "", frozenset(withdrawn), paused,
        )


def _batch_sha256(batch: Mapping[str, object]) -> str:
    return hashlib.sha256(canonical_diary_bytes(dict(batch))).hexdigest()


def _unreadable(what: str, exc: OSError) -> DiaryError:
    kind = DiaryClosedError if isinstance(exc, PermissionError) else DiaryError
    return kind(f"cannot {what}: {exc}")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError(errno.EIO, "short write made zero progress")
        written += n


def encode_diary_frame(batch: Mapping[str, object]) -> bytes:
    """Encode one committed batch into a length- and CRC32-protected frame."""
    payload = canonical_diary_bytes(dict(batch))
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    header = f"{FRAME_MAGIC.decode('ascii')}:{len(payload):08x}:{crc:08x} ".encode("ascii")
    return header + payload + b"\n"


def split_diary_frames(raw: bytes) -> tuple[list[dict[str, object]], int | None]:
    """Decode every committed frame; also return where an unfinished last line begins.

    A line without its newline was never acknowledged: a commit answers only after
    the whole frame is written and synced. Anything else that does not decode is
    damage of committed data and refuses.
    """
    batches: list[dict[str, object]] = []
    offset = 0
    while offset < len(raw):
        nl = raw.find(b"\n", offset)
        if nl == -1:
            return batches, offset
        try:
            batch = decode_diary_frame(raw[offset : nl + 1])
        except ValueError as exc:
            raise DiaryCorruptError(
                f"corrupt committed diary frame at byte {offset}: {exc}"
            ) from exc
        if batch["seq"] != len(batches) + 1:
            raise DiaryCorruptError(
                f"diary sequence discontinuity at byte {offset}: "
                f"expected {len(batches) + 1}, got {batch['seq']!r}"
            )
        batches.append(batch)
        offset = nl + 1
    return batches, None


def decode_diary_frame(line: bytes) -> dict[str, object]:
    """Decode and integrity-verify one framed diary batch."""
    if not line.endswith(b"\n"):
        raise ValueError("missing newline terminator")
    body = line[:-1]
    if len(body) < 24 or not body.startswith(FRAME_MAGIC + b":"):
        raise ValueError("bad frame magic")
    try:
        hdr, payload = body.split(b" ", 1)
        _magic, len_hex, crc_hex = hdr.split(b":")
        expected_len = int(len_hex, 16)
        expected_crc = int(crc_hex, 16)
    except Exception as exc:
        raise ValueError(f"malformed frame header: {exc}") from exc
    if len(payload) != expected_len:
        raise ValueError(f"frame length mismatch: {len(payload)} != {expected_len}")
    actual_crc = zlib.crc32(payload) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        raise ValueError(f"frame crc32 mismatch: {actual_crc:08x} != {expected_crc:08x}")
    try:
        obj = parse_strict_json_object(payload, source_label="diary frame")
    except Exception as exc:
        raise ValueError(f"invalid frame json: {exc}") from exc
    try:
        validate_diary_batch(obj, require_seq=True)
    except LearnerStateError as exc:
        raise ValueError(f"invalid frame schema: {exc}") from exc
    return obj


class DiaryStore:
    """Single-authority Framed-JSONL private diary under ``reading-memory/diary/``."""

    def __init__(
        self,
        core_root: Path,
        *,
        root: Path | None = None,
        is_private_authority_root: bool = False,
        fault_hook: Callable[[str], bool | None] | None = None,
    ) -> None:
        self.core_root = Path(core_root).resolve()
        try:
            PrivateAuthority.build(
                self.core_root,
                allowed_subtrees=(DIARY_SUBTREE,),
                subtree=None,
                explicit_root=root,
                is_private_authority_root=is_private_authority_root,
            )
        except PrivateAuthorityError as exc:
            raise DiaryRefusedError(f"diary authority refused: {exc}") from exc
        if root is None:
            self.reading_memory_root = self.core_root.parent / READING_MEMORY_DIRNAME
        else:
            self.reading_memory_root = guard_tool_output_path(
                Path(root).expanduser(), allow_existing_dir=True
            )
        self.diary_dir = self.reading_memory_root / DIARY_SUBTREE
        self.log_path = self.diary_dir / LOG_FILENAME
        self.lock_path = self.diary_dir / LOCK_FILENAME
        self.quarantine_dir = self.diary_dir / QUARANTINE_DIRNAME
        self._fault_hook = fault_hook
        self._lock_depth = 0
        self._lock_shared = False

    def _check_dir_no_symlink(self, path: Path) -> None:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise _unreadable("reach the diary", exc) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise DiaryRefusedError(f"diary path must be a real directory: {path}")

    def _ensure_single_dir(self, path: Path) -> bool:
        created = False
        try:
            os.mkdir(path, DIR_MODE)
            created = True
        except FileExistsError:
            pass
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise DiaryRefusedError(f"diary path is not a directory: {path}")
        if stat.S_IMODE(st.st_mode) & 0o077:
            os.chmod(path, DIR_MODE)
        if created:
            try:
                sync_directory(path.parent)
            except OSError as exc:
                raise DiaryUncertainError(f"directory barrier failed for {path.parent}: {exc}") from exc
        return created

    def _check_dirs(self) -> None:
        self._check_dir_no_symlink(self.reading_memory_root)
        self._check_dir_no_symlink(self.diary_dir)

    def ensure_dirs(self) -> None:
        self._check_dirs()
        try:
            self._ensure_single_dir(self.reading_memory_root)
            self._ensure_single_dir(self.diary_dir)
        except DiaryError:
            raise
        except OSError as exc:
            raise DiaryUncertainError(f"cannot create diary directory: {exc}") from exc

    def exists(self) -> bool:
        self._check_dirs()
        return self.diary_dir.is_dir()

    @contextlib.contextmanager
    def locked(self, *, create: bool = False, shared: bool = False) -> Iterator[bool]:
        """Acquire flock on ``diary/.lock`` (re-entrant); shared reads never create semantic state."""
        if create and shared:
            raise DiaryRefusedError("cannot create diary under a shared lock")
        if self._lock_depth > 0:
            if not shared and self._lock_shared:
                raise DiaryRefusedError("cannot upgrade shared diary lock to exclusive lock")
            self._lock_depth += 1
            try:
                yield True
            finally:
                self._lock_depth -= 1
            return
        if create:
            self.ensure_dirs()
        elif not self.exists():
            yield False
            return
        flags = (os.O_RDONLY if shared else (os.O_RDWR | os.O_CREAT)) | os.O_NOFOLLOW
        try:
            fd = os.open(self.lock_path, flags, FILE_MODE)
        except FileNotFoundError:
            if not shared:
                raise
            try:
                fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, FILE_MODE)
            except OSError as exc:
                raise _unreadable("create the diary lock", exc) from exc
        except OSError as exc:
            raise _unreadable("open the diary lock", exc) from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                raise DiaryRefusedError(f"diary lock must be a single regular file: {self.lock_path}")
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            self._lock_depth = 1
            self._lock_shared = shared
            try:
                yield True
            finally:
                self._lock_depth = 0
                self._lock_shared = False
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _read_log_bytes_unlocked(self) -> bytes:
        try:
            st = os.lstat(self.log_path)
        except FileNotFoundError:
            return b""
        except OSError as exc:
            raise _unreadable("read the diary", exc) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise DiaryCorruptError(f"diary log must be a single regular file: {self.log_path}")
        try:
            fd = os.open(self.log_path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as handle:
                return handle.read()
        except OSError as exc:
            raise _unreadable("read the diary", exc) from exc

    def _quarantine_bytes_locked(self, tag: str, data: bytes) -> Path:
        self._ensure_single_dir(self.quarantine_dir)
        qpath = self.quarantine_dir / path_segment(f"{tag}-{time.time_ns()}.bin")
        fd = os.open(qpath, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, FILE_MODE)
        try:
            _write_all(fd, data)
            sync_fd(fd)
        finally:
            os.close(fd)
        sync_directory(self.quarantine_dir)
        return qpath

    def _parse_all_locked(
        self,
        *,
        repair_uncommitted_tail: bool,
        skip_uncommitted_tail: bool = False,
    ) -> tuple[list[dict[str, object]], list[str]]:
        """Committed batches, and the quarantine files a repair just made."""
        raw = self._read_log_bytes_unlocked()
        batches, tail = split_diary_frames(raw)
        if tail is None or (skip_uncommitted_tail and not repair_uncommitted_tail):
            return batches, []
        if not repair_uncommitted_tail:
            raise DiaryCorruptError(f"unrepaired torn tail at byte {tail}")
        qpath = self._quarantine_bytes_locked("torn-tail", raw[tail:])
        fd = os.open(self.log_path, os.O_WRONLY | os.O_NOFOLLOW)
        try:
            os.ftruncate(fd, tail)
            sync_fd(fd)
        finally:
            os.close(fd)
        sync_directory(self.diary_dir)
        return batches, [qpath.name]

    def _mark_path(self) -> Path | None:
        """Only the library's own diary is marked, not a restored copy under test."""
        if self.reading_memory_root != self.core_root.parent / READING_MEMORY_DIRNAME:
            return None
        try:
            return diary_mark_path(self.core_root)
        except WriteRefused as exc:
            raise DiaryError(str(exc)) from exc

    def _read_mark(self, path: Path) -> _Mark | None:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as handle:
                raw = handle.read()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _unreadable("read how far the diary got", exc) from exc
        try:
            row = parse_strict_json_object(raw, source_label="diary mark")
            return _Mark(
                int(str(row["seq"])), str(row["sha256"]),
                frozenset(map(str, cast("list[object]", row["withdrawn"]))), row["paused"] is True,
            )
        except (KeyError, TypeError, ValueError, PrivateJournalError):
            return None

    def _write_mark(self, mark: _Mark, *, durable: bool) -> None:
        path = self._mark_path()
        if path is None:
            return
        tmp = path.parent / "diary-mark.tmp"
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, FILE_MODE)
        try:
            _write_all(fd, canonical_diary_bytes({
                "v": DIARY_SCHEMA_VERSION, "seq": mark.seq, "sha256": mark.sha256,
                "withdrawn": sorted(mark.withdrawn), "paused": mark.paused,
            }) + b"\n")
            if durable:
                sync_fd(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        if durable:
            sync_directory(path.parent)

    def _newest(self, batches: Sequence[Mapping[str, object]]) -> _Mark | None:
        """The mark this copy agrees with. A copy that ends earlier is refused (M2-R05)."""
        path = self._mark_path()
        if path is None:
            return None
        mark = self._read_mark(path)
        if mark is None:
            if batches:
                raise DiaryBehindError("nothing on this Mac shows that this is the newest copy of his notes")
            return None
        if mark.seq and (len(batches) < mark.seq or _batch_sha256(batches[mark.seq - 1]) != mark.sha256):
            raise DiaryBehindError(
                f"this is an older copy of his notes: it holds {len(batches)} saves, "
                f"and {mark.seq} were made on this Mac"
            )
        return mark

    def commit_batch(self, batch_input: Mapping[str, object]) -> ReplayDisposition:
        """Atomically append one versioned batch under LOCK_EX with exact idempotency."""
        try:
            validate_diary_batch(batch_input, require_seq=False)
        except LearnerStateError as exc:
            raise DiaryRefusedError(str(exc)) from exc

        with self.locked(create=True, shared=False):
            batches, _ = self._parse_all_locked(repair_uncommitted_tail=True)
            mark = self._newest(batches)
            reduced = reduce_diary_batches(batches, include_admin=True)
            op_id = str(batch_input["op_id"])
            intent = str(batch_input["intent_sha256"])

            # 1. Exact idempotency check BEFORE pause/version checks (M2-R12)
            for existing in batches:
                if str(existing["op_id"]) == op_id:
                    if str(existing["intent_sha256"]) != intent:
                        raise DiaryConflictError(
                            f"idempotency conflict for op_id {op_id!r}: intent digest differs"
                        )
                    return replay_status_for_op(op_id, batches, reduced)

            # 2. Pause generation fence for automatic capture (M2-R06)
            if bool(batch_input.get("auto_capture", False)):
                pause_obj = reduced["pause"]
                assert isinstance(pause_obj, Mapping)
                if bool(pause_obj["paused"]):
                    raise DiaryConflictError("automatic learner capture is paused")
                active_gen = int(pause_obj["generation"]) if isinstance(pause_obj["generation"], int) else 0
                raw_gen = batch_input.get("capture_gen", 0)
                req_gen = raw_gen if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else 0
                if req_gen < active_gen:
                    raise DiaryConflictError(
                        f"stale capture_gen {req_gen} fenced by pause generation {active_gen}"
                    )

            # 3. Optimistic slot revision checks
            exp_versions = batch_input.get("expected_versions")
            if isinstance(exp_versions, Mapping):
                slot_revs = reduced["slot_revisions"]
                assert isinstance(slot_revs, Mapping)
                for sk, exp_rev in exp_versions.items():
                    cur_entry = slot_revs.get(sk)
                    actual_rev = (
                        int(cur_entry["rev"])
                        if isinstance(cur_entry, Mapping) and isinstance(cur_entry.get("rev"), int)
                        else 0
                    )
                    if actual_rev != exp_rev:
                        raise DiaryConflictError(
                            f"slot version conflict on {sk!r}: expected {exp_rev}, actual {actual_rev}"
                        )

            if mark is None:
                # Before the first save, so that a diary without a mark is never taken for a new one.
                try:
                    self._write_mark(mark := _Mark(), durable=True)
                except OSError as exc:
                    raise DiaryRefusedError(f"nothing was saved: {exc}") from exc
            committed = {**batch_input, "v": DIARY_SCHEMA_VERSION, "seq": len(batches) + 1}
            self._append_locked(committed)
            # The note is saved. A mark that lags behind still tells an older copy, and catches up.
            with contextlib.suppress(OSError):
                self._write_mark(mark.through([*batches, committed]), durable=any(
                    event["kind"] in ("undo", "pause")
                    for event in cast("list[Mapping[str, object]]", committed["events"])
                ))
            if self._fault_hook is not None:
                self._fault_hook("after_commit_before_ack")
            return ReplayDisposition(
                status="committed",
                replayed=False,
                op_id=op_id,
                seq=len(batches) + 1,
                current_state="active",
            )

    def _append_locked(self, committed: Mapping[str, object]) -> None:
        """Write one numbered batch behind the last, whole and durable, or not at all."""
        op_id = committed["op_id"]
        frame = encode_diary_frame(committed)

        created_file = not self.log_path.exists()
        committed_size = 0 if created_file else os.lstat(self.log_path).st_size
        if self._fault_hook is not None:
            self._fault_hook("before_open")
        try:
            fd = os.open(
                self.log_path,
                os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW,
                FILE_MODE,
            )
        except OSError as exc:
            raise DiaryRefusedError(f"cannot open diary log before write: {exc}") from exc

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                raise DiaryCorruptError(f"diary log cannot be hard-linked: {self.log_path}")
            if self._fault_hook is not None:
                self._fault_hook("before_write")
                if self._fault_hook("partial_write"):
                    _write_all(fd, frame[: max(1, len(frame) // 2)])
                    raise OSError(errno.ENOSPC, "injected partial write / ENOSPC")
            _write_all(fd, frame)
            if self._fault_hook is not None:
                self._fault_hook("after_write_before_sync")
            sync_fd(fd)
            if self._fault_hook is not None:
                self._fault_hook("after_sync_before_close")
        except DiaryError:
            raise
        except OSError as exc:
            try:
                os.ftruncate(fd, committed_size)
                sync_fd(fd)
            except OSError as undo_exc:
                raise DiaryUncertainError(
                    f"diary write/sync outcome uncertain for {op_id!r}; "
                    f"reconcile by op_id before retry: {exc}; {undo_exc}"
                ) from exc
            raise DiaryRefusedError(f"nothing was saved: {exc}") from exc
        finally:
            os.close(fd)

        if created_file:
            try:
                if self._fault_hook is not None:
                    self._fault_hook("before_dir_sync")
                sync_directory(self.diary_dir)
            except OSError as exc:
                raise DiaryUncertainError(
                    f"diary directory sync uncertain for {op_id!r}; reconcile by op_id: {exc}"
                ) from exc

    def reconcile(self, op_id: str, intent_sha256: str | None = None) -> dict[str, object]:
        """Reconcile an uncertain write under LOCK_EX by exact op_id (M2-R11)."""
        with self.locked(create=False, shared=False) as present:
            if not present:
                self._newest([])
                return {"status": "absent", "op_id": op_id}
            batches, quarantined = self._parse_all_locked(repair_uncommitted_tail=True)
            self._newest(batches)
            reduced = reduce_diary_batches(batches, include_admin=True)
            for existing in batches:
                if str(existing["op_id"]) == op_id:
                    if intent_sha256 is not None and str(existing["intent_sha256"]) != intent_sha256:
                        raise DiaryConflictError(
                            f"reconcile intent mismatch for op_id {op_id!r}"
                        )
                    disp = replay_status_for_op(op_id, batches, reduced)
                    return {**disp.to_dict(), "quarantined_tails": quarantined}
            return {"status": "absent", "op_id": op_id, "quarantined_tails": quarantined}

    def read_batches(self) -> list[dict[str, object]]:
        """Read all verified committed batches under a shared lock.

        The lock excludes a running writer, so an unfinished last line belongs to a
        write that died. It was never saved and must not hide what was.
        """
        with self.locked(create=False, shared=True) as present:
            batches = self._parse_all_locked(
                repair_uncommitted_tail=False, skip_uncommitted_tail=True,
            )[0] if present else []
            self._newest(batches)
            return batches

    def read_state(
        self,
        *,
        scope_course: str | None = None,
        include_admin: bool = False,
    ) -> dict[str, object]:
        """Reduce current learner state for the authorized scope under a shared lock."""
        batches = self.read_batches()
        return reduce_diary_batches(
            batches,
            scope_course=scope_course,
            include_admin=include_admin,
        )

    def verify_for_backup(self) -> dict[str, object]:
        """Fail-closed integrity check invoked by ``backup_manifest.py`` under shared lock."""
        with self.locked(create=False, shared=True) as present:
            if not present:
                self._newest([])
                return {"present": False, "batches": 0, "sha256": hashlib.sha256(b"").hexdigest()}
            batches, _ = self._parse_all_locked(repair_uncommitted_tail=False)
            self._newest(batches)
            raw = self._read_log_bytes_unlocked()
            return {
                "present": True,
                "batches": len(batches),
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }

    def recover(self, *, accept: bool = False) -> DiaryRecoveryReport:
        """Settle what a crash, damage or a restored copy left behind (M2-R05, M2-R13).

        Nothing he saved is given up without ``accept``. With it a damaged log is set
        aside whole, an older copy is used as it is, and what he had withdrawn or
        paused since then holds in it again.
        """
        with self.locked(create=accept, shared=False) as present:
            status, detail = "clean", "diary verified clean" if present else "diary does not exist"
            quarantined: list[str] = []
            batches: list[dict[str, object]] = []
            try:
                if present:
                    batches, quarantined = self._parse_all_locked(repair_uncommitted_tail=True)
                if quarantined:
                    status = "torn_tail_quarantined"
                    detail = "set aside an unfinished last line; it was never saved"
            except DiaryCorruptError:
                if not accept:
                    raise
                quarantined = [self._quarantine_bytes_locked("corrupt-log", self._read_log_bytes_unlocked()).name]
                self.log_path.unlink(missing_ok=True)
                sync_directory(self.diary_dir)
                status, detail = "corrupt_quarantined", "set the damaged diary aside whole and started a new one"
            try:
                self._newest(batches)
            except DiaryBehindError:
                if not accept:
                    raise
                held = self._accept_older_locked(batches)
                if status != "corrupt_quarantined":
                    status, detail = "older_copy_accepted", "goes on with the older copy"
                if held:
                    detail += f"; {held} later withdrawals or pauses hold again"
            return DiaryRecoveryReport(status, tuple(quarantined), len(batches), detail)

    def _accept_older_locked(self, batches: list[dict[str, object]]) -> int:
        """Use this copy from now on, without bringing back what he withdrew after it was made."""
        path = self._mark_path()
        last, here = (self._read_mark(path) if path else None) or _Mark(), _Mark().through(batches)
        saved = {
            event["id"] for batch in batches for event in cast("list[Mapping[str, object]]", batch["events"])
        }
        events: list[dict[str, object]] = [
            {"kind": "undo", "target_id": target} for target in sorted(last.withdrawn - here.withdrawn)
            if target in saved
        ]
        if last.paused and not here.paused:
            pause = cast("Mapping[str, int]", reduce_diary_batches(batches)["pause"])
            events.append({"kind": "pause", "paused": True, "generation": pause["generation"] + 1})
        if events:
            op_id = f"older-copy-{_batch_sha256({'after': len(batches), 'last': last.sha256})[:16]}"
            for index, event in enumerate(events):
                event.update(
                    id=f"ev-{_batch_sha256({'op': op_id, 'index': index})[:16]}",
                    basis="said", at=observations.today().isoformat(), activity=False,
                )
            batch: dict[str, object] = {
                "v": DIARY_SCHEMA_VERSION, "seq": len(batches) + 1, "op_id": op_id,
                "intent_sha256": compute_intent_sha256(
                    owner="learner", action="diary.older-copy", scope={}, payload={"events": events},
                    preconditions={},
                ),
                "source": "recover", "auto_capture": False, "capture_gen": 0, "expected_versions": {},
                "events": events,
            }
            validate_diary_batch(batch, require_seq=True)
            self._append_locked(batch)
            here = here.through([*batches, batch])
        self._write_mark(replace(here, withdrawn=here.withdrawn | last.withdrawn), durable=True)
        return len(events)
