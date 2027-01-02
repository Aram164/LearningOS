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
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from learning_os.domain.learner_state import (
    DIARY_SCHEMA_VERSION,
    LearnerStateError,
    ReplayDisposition,
    RestoreFreshness,
    build_closure_watermark,
    canonical_diary_bytes,
    reduce_diary_batches,
    replay_status_for_op,
    validate_diary_batch,
    verify_restore_freshness,
)
from learning_os.store.fs import sync_directory, sync_fd
from learning_os.store.private_journal import (
    DIR_MODE,
    FILE_MODE,
    PrivateAuthority,
    PrivateAuthorityError,
    parse_strict_json_object,
)

FRAME_MAGIC = b"LOSD1"
DIARY_SUBTREE = "diary"
LOG_FILENAME = "log.jsonl"
LOCK_FILENAME = ".lock"
QUARANTINE_DIRNAME = "quarantine"
WATERMARK_FILENAME = "closure-watermark.json"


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


@dataclass(frozen=True)
class DiaryRecoveryReport:
    """Result of an explicit non-destructive diary recovery / quarantine check."""

    status: str  # "clean" | "torn_tail_quarantined" | "corrupt_quarantined"
    quarantined_files: tuple[str, ...]
    recovered_batches: int
    detail: str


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
            self.authority = PrivateAuthority.build(
                self.core_root,
                allowed_subtrees=(DIARY_SUBTREE,),
                subtree=None,
                explicit_root=root,
                is_private_authority_root=is_private_authority_root,
            )
        except PrivateAuthorityError as exc:
            raise DiaryRefusedError(f"diary authority refused: {exc}") from exc
        self.study_root = self.authority.root
        self.diary_dir = self.study_root / DIARY_SUBTREE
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
            raise DiaryError(f"diary path unreadable: {path}: {exc}") from exc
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

    def ensure_dirs(self) -> None:
        self._check_dir_no_symlink(self.authority.reading_memory_root)
        self._check_dir_no_symlink(self.study_root)
        self._check_dir_no_symlink(self.diary_dir)
        try:
            self._ensure_single_dir(self.authority.reading_memory_root)
            self._ensure_single_dir(self.study_root)
            self._ensure_single_dir(self.diary_dir)
        except DiaryError:
            raise
        except OSError as exc:
            raise DiaryUncertainError(f"cannot create diary directory: {exc}") from exc

    def exists(self) -> bool:
        self._check_dir_no_symlink(self.authority.reading_memory_root)
        self._check_dir_no_symlink(self.study_root)
        self._check_dir_no_symlink(self.diary_dir)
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
                raise DiaryError(f"cannot create diary lock: {exc}") from exc
        except OSError as exc:
            raise DiaryError(f"cannot open diary lock: {exc}") from exc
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
            raise DiaryError(f"cannot stat diary log: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise DiaryCorruptError(f"diary log must be a single regular file: {self.log_path}")
        fd = os.open(self.log_path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            with os.fdopen(fd, "rb") as handle:
                return handle.read()
        except OSError as exc:
            raise DiaryError(f"cannot read diary log: {exc}") from exc

    def _quarantine_bytes_locked(self, tag: str, data: bytes) -> Path:
        self._ensure_single_dir(self.quarantine_dir)
        qpath = self.quarantine_dir / f"{tag}-{time.time_ns()}.bin"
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
    ) -> tuple[list[dict[str, object]], list[str]]:
        raw = self._read_log_bytes_unlocked()
        if not raw:
            return [], []
        batches: list[dict[str, object]] = []
        quarantined: list[str] = []
        offset = 0
        expected_seq = 1
        total = len(raw)
        while offset < total:
            nl = raw.find(b"\n", offset)
            is_last = nl == -1 or nl == total - 1
            line = raw[offset:] if nl == -1 else raw[offset : nl + 1]
            try:
                batch = decode_diary_frame(line)
            except ValueError as exc:
                # Only a truncated/unterminated final frame is provably uncommitted at EOF.
                if is_last and nl == -1:
                    if repair_uncommitted_tail:
                        qpath = self._quarantine_bytes_locked("torn-tail", raw[offset:])
                        quarantined.append(qpath.name)
                        fd = os.open(self.log_path, os.O_WRONLY | os.O_NOFOLLOW)
                        try:
                            os.ftruncate(fd, offset)
                            sync_fd(fd)
                        finally:
                            os.close(fd)
                        sync_directory(self.diary_dir)
                        break
                    raise DiaryCorruptError(
                        f"unrepaired torn tail at byte {offset}: {exc}",
                        scope_known=False,
                    ) from exc
                raise DiaryCorruptError(
                    f"corrupt committed diary frame at byte {offset}: {exc}",
                    scope_known=False,
                ) from exc
            seq_val = batch["seq"]
            if seq_val != expected_seq:
                raise DiaryCorruptError(
                    f"diary sequence discontinuity at byte {offset}: expected {expected_seq}, got {seq_val!r}",
                    scope_known=False,
                )
            expected_seq += 1
            batches.append(batch)
            offset = total if nl == -1 else nl + 1
        return batches, quarantined

    def commit_batch(self, batch_input: Mapping[str, object]) -> ReplayDisposition:
        """Atomically append one versioned batch under LOCK_EX with exact idempotency."""
        try:
            validate_diary_batch(batch_input, require_seq=False)
        except LearnerStateError as exc:
            raise DiaryRefusedError(str(exc)) from exc

        with self.locked(create=True, shared=False):
            batches, _ = self._parse_all_locked(repair_uncommitted_tail=True)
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

            next_seq = (int(batches[-1]["seq"]) + 1) if batches and isinstance(batches[-1]["seq"], int) else 1
            committed: dict[str, object] = dict(batch_input)
            committed["v"] = DIARY_SCHEMA_VERSION
            committed["seq"] = next_seq
            frame = encode_diary_frame(committed)

            created_file = not self.log_path.exists()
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
                raise DiaryUncertainError(
                    f"diary write/sync outcome uncertain for {op_id!r}; reconcile by op_id before retry: {exc}"
                ) from exc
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

            if self._fault_hook is not None:
                self._fault_hook("after_commit_before_ack")
            return ReplayDisposition(
                status="committed",
                replayed=False,
                op_id=op_id,
                seq=next_seq,
                current_state="active",
            )

    def reconcile(self, op_id: str, intent_sha256: str | None = None) -> dict[str, object]:
        """Reconcile an uncertain write under LOCK_EX by exact op_id (M2-R11)."""
        with self.locked(create=False, shared=False) as present:
            if not present:
                return {"status": "absent", "op_id": op_id}
            batches, quarantined = self._parse_all_locked(repair_uncommitted_tail=True)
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
        """Read all verified committed batches under a shared lock."""
        with self.locked(create=False, shared=True) as present:
            if not present:
                return []
            batches, _ = self._parse_all_locked(repair_uncommitted_tail=False)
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
                return {"present": False, "batches": 0, "sha256": hashlib.sha256(b"").hexdigest()}
            batches, _ = self._parse_all_locked(repair_uncommitted_tail=False)
            raw = self._read_log_bytes_unlocked()
            return {
                "present": True,
                "batches": len(batches),
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }

    def recover(self, *, quarantine_corrupt_log: bool = False) -> DiaryRecoveryReport:
        """Explicit non-destructive recovery for torn tails or corrupt frames (M2-R13)."""
        with self.locked(create=False, shared=False) as present:
            if not present:
                return DiaryRecoveryReport("clean", (), 0, "diary does not exist")
            try:
                batches, quarantined = self._parse_all_locked(repair_uncommitted_tail=True)
                if quarantined:
                    return DiaryRecoveryReport(
                        "torn_tail_quarantined",
                        tuple(quarantined),
                        len(batches),
                        "quarantined provably uncommitted torn tail bytes",
                    )
                return DiaryRecoveryReport("clean", (), len(batches), "diary verified clean")
            except DiaryCorruptError:
                if not quarantine_corrupt_log:
                    raise
                raw = self._read_log_bytes_unlocked()
                qpath = self._quarantine_bytes_locked("corrupt-log", raw)
                self.log_path.unlink(missing_ok=True)
                sync_directory(self.diary_dir)
                return DiaryRecoveryReport(
                    "corrupt_quarantined",
                    (qpath.name,),
                    0,
                    "quarantined unreadable diary log non-destructively; fresh log ready",
                )

    def write_closure_watermark(self, target_path: Path) -> dict[str, object]:
        """Write a durable trusted closure watermark outside the diary snapshot."""
        batches = self.read_batches()
        reduced = reduce_diary_batches(batches, include_admin=True)
        wm = build_closure_watermark(batches, reduced)
        tmp = target_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, FILE_MODE)
        try:
            _write_all(fd, canonical_diary_bytes(wm) + b"\n")
            sync_fd(fd)
        finally:
            os.close(fd)
        os.replace(tmp, target_path)
        sync_directory(target_path.parent)
        return wm

    def restore_from_bytes(
        self,
        snapshot_bytes: bytes,
        *,
        watermark: Mapping[str, object] | None = None,
    ) -> RestoreFreshness:
        """Atomically restore diary bytes and check freshness against a closure watermark."""
        with self.locked(create=True, shared=False):
            tmp = self.diary_dir / f".log.jsonl.restore-{time.time_ns()}"
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, FILE_MODE)
            try:
                _write_all(fd, snapshot_bytes)
                sync_fd(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self.log_path)
            sync_directory(self.diary_dir)
            batches, _ = self._parse_all_locked(repair_uncommitted_tail=False)
            return verify_restore_freshness(batches, watermark)
