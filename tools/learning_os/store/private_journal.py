"""Authority-constrained atomic journaled persistence for private stores.

Shared crash-safe multi-file journal primitives extracted from
``reading_cards.py`` so both ``ReadingStore`` (``recover_on_read=True``)
and ``ResearchStore`` (``recover_on_read=False`` on nominal reads) enforce
the exact same single-authority boundary, symlink-safe I/O, ``0o700`` /
``0o600`` owner-only modes, ``O_NOFOLLOW`` hardlink checks, and strict JSON
decoding without duplicating journaling logic.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from learning_os.store.contracts.write_scopes import (
    WriteScopeError,
    guard_tool_output_path,
    path_segment,
    relative_path,
)
from learning_os.store.fs import iter_non_symlink_files, sync_directory, sync_fd
from learning_os.store.layout import PathBoundaryError, resolve_symlinks_inside
from learning_os.store.study_fence import READING_MEMORY_DIRNAME

DIR_MODE = 0o700
FILE_MODE = 0o600
MATERIALS_DIRNAME = "materials"


class PrivateJournalError(Exception):
    """Raised when private-authority boundary checks or journaled I/O fail."""


class PrivateJournalUncertainError(PrivateJournalError):
    """Raised when rollback or barrier cleanup fails and outcome is unproved."""


class PrivateAuthorityError(PrivateJournalError):
    """Raised when a caller attempts to bind an unauthorized or escaping root."""


def _reject_bad_json_constant(token: str) -> object:
    raise ValueError(f"non-standard JSON constant is forbidden: {token!r}")


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON object key: {key!r}")
        out[key] = value
    return out


def canonical_json_bytes(value: object) -> bytes:
    """Deterministic UTF-8 compact JSON bytes (no NaN/Infinity)."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def record_json_bytes(value: object) -> bytes:
    """Human-readable sorted UTF-8 JSON record bytes (no NaN/Infinity)."""
    return (
        json.dumps(
            value,
            sort_keys=True,
            indent=2,
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")


def parse_strict_json_object(raw: bytes, *, source_label: str = "record") -> dict[str, object]:
    """Decode strict UTF-8 JSON object rejecting duplicate keys and NaN/Infinity."""
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_bad_json_constant,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise PrivateJournalError(f"unreadable {source_label}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise PrivateJournalError(f"{source_label} is not a JSON object")
    return cast(dict[str, object], parsed)


def _is_inside(candidate: Path, parent: Path) -> bool:
    return candidate == parent or parent in candidate.parents


@dataclass(frozen=True)
class PrivateAuthority:
    """Validated private storage root constrained outside canonical Core data.

    By default binds strictly to the sibling ``core_root.parent / reading-memory``
    (plus an optional fixed ``subtree`` such as ``"research"``). Explicit
    root overrides are permitted only when the caller asserts
    ``is_private_authority_root=True`` (test/restore harnesses) and the override
    passes ``guard_tool_output_path`` while remaining strictly outside
    ``core_root``, ``materials/``, and any symlink traversal.
    """

    core_root: Path
    reading_memory_root: Path
    root: Path
    allowed_subtrees: tuple[str, ...]
    subtree: str | None = None

    @classmethod
    def build(
        cls,
        core_root: Path,
        *,
        allowed_subtrees: tuple[str, ...],
        subtree: str | None = None,
        explicit_root: Path | None = None,
        is_private_authority_root: bool = False,
    ) -> PrivateAuthority:
        resolved_core = Path(core_root).resolve()
        default_rm_path = resolved_core.parent / READING_MEMORY_DIRNAME
        if default_rm_path.is_symlink():
            raise PrivateAuthorityError(
                f"private store root cannot be a symlink: {default_rm_path}"
            )
        expected_reading_memory = default_rm_path.resolve()
        if explicit_root is None:
            candidate = expected_reading_memory
        else:
            raw_candidate = Path(explicit_root).expanduser()
            if raw_candidate.is_symlink():
                raise PrivateAuthorityError(
                    f"private store root cannot be a symlink: {raw_candidate}"
                )
            candidate_resolved = raw_candidate.resolve()
            if (
                candidate_resolved != expected_reading_memory
                and not is_private_authority_root
            ):
                raise PrivateAuthorityError(
                    f"arbitrary non-reading-memory path refused: {explicit_root}"
                )
            try:
                candidate = guard_tool_output_path(
                    raw_candidate, allow_existing_dir=True
                )
            except WriteScopeError as exc:
                raise PrivateAuthorityError(
                    f"private authority root refused ({explicit_root}): {exc}"
                ) from exc

        if _is_inside(candidate, resolved_core):
            raise PrivateAuthorityError(
                f"private store root cannot live inside Core repository: {candidate}"
            )
        sibling_materials = (resolved_core.parent / MATERIALS_DIRNAME).resolve()
        if _is_inside(candidate, sibling_materials):
            raise PrivateAuthorityError(
                f"private store root cannot live inside materials tree: {candidate}"
            )
        if candidate.is_symlink():
            raise PrivateAuthorityError(
                f"private store root cannot be a symlink: {candidate}"
            )
        if candidate.exists():
            try:
                resolve_symlinks_inside(candidate.parent, candidate, strict=False)
            except PathBoundaryError as exc:
                raise PrivateAuthorityError(
                    f"private store root failed symlink check: {exc}"
                ) from exc

        if subtree is not None:
            sub_clean = relative_path(subtree)
            if "/" in sub_clean or not sub_clean:
                raise PrivateAuthorityError(f"invalid authority subtree: {subtree!r}")
            raw_store_dir = (
                (resolved_core.parent / READING_MEMORY_DIRNAME / sub_clean)
                if explicit_root is None
                else (candidate / sub_clean)
            )
            if raw_store_dir.is_symlink():
                raise PrivateAuthorityError(
                    f"private store subtree cannot be a symlink: {raw_store_dir}"
                )
            store_dir = candidate / sub_clean
            if store_dir.is_symlink():
                raise PrivateAuthorityError(
                    f"private store subtree cannot be a symlink: {store_dir}"
                )
            if _is_inside(store_dir.resolve(), resolved_core):
                raise PrivateAuthorityError(
                    f"private store subtree escapes into Core: {store_dir}"
                )
        else:
            store_dir = candidate

        clean_subtrees: list[str] = []
        for entry in allowed_subtrees:
            rel = relative_path(entry)
            if "/" in rel or not rel:
                raise PrivateAuthorityError(f"invalid allowed subtree: {entry!r}")
            clean_subtrees.append(rel)

        return cls(
            core_root=resolved_core,
            reading_memory_root=candidate,
            root=store_dir,
            allowed_subtrees=tuple(clean_subtrees),
            subtree=subtree,
        )

    def check_relative_target(self, rel: str) -> Path:
        clean = relative_path(rel)
        top = clean.split("/", 1)[0]
        if top not in self.allowed_subtrees:
            raise PrivateAuthorityError(
                f"target {rel!r} falls outside allowed private subtrees {self.allowed_subtrees}"
            )
        target = self.root / clean
        resolved = target.resolve()
        root_resolved = self.root.resolve()
        if not _is_inside(resolved, root_resolved):
            raise PrivateAuthorityError(
                f"target {rel!r} resolves outside authority {self.root}"
            )
        return target


class PrivateJournalStore:
    """Atomic, symlink-safe, flock-serialized persistence over one PrivateAuthority."""

    def __init__(
        self,
        core_root: Path,
        *,
        allowed_subtrees: tuple[str, ...],
        subtree: str | None = None,
        root: Path | None = None,
        is_private_authority_root: bool = False,
        recover_on_read: bool = False,
    ) -> None:
        self.authority = PrivateAuthority.build(
            core_root,
            allowed_subtrees=allowed_subtrees,
            subtree=subtree,
            explicit_root=root,
            is_private_authority_root=is_private_authority_root,
        )
        self.core_root = Path(core_root).resolve()
        if root is None:
            rm_root = self.core_root.parent / READING_MEMORY_DIRNAME
        else:
            rm_root = guard_tool_output_path(
                Path(root).expanduser(), allow_existing_dir=True
            )
        self.reading_memory_root = rm_root
        self.root = rm_root if subtree is None else rm_root / path_segment(subtree)
        self._allowed_subtrees = tuple(path_segment(item) for item in allowed_subtrees)
        self._has_subtree = subtree is not None
        self.recover_on_read = recover_on_read
        self._lock_depth = 0
        self._lock_shared = False

    def _check_dir_no_symlink(self, path: Path) -> None:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise PrivateJournalError(
                f"private store path is unreadable: {path}: {exc}"
            ) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise PrivateJournalError(
                f"private store path must be a real directory, not a link or file: {path}"
            )

    def check_root(self) -> None:
        """Ensure neither reading_memory_root nor store root is a symlink/file."""
        if self._has_subtree:
            self._check_dir_no_symlink(self.reading_memory_root)
        self._check_dir_no_symlink(self.root)

    def exists(self) -> bool:
        self.check_root()
        return self.root.is_dir()

    def _ensure_single_dir(self, path: Path) -> None:
        with contextlib.suppress(FileExistsError):
            os.mkdir(path, DIR_MODE)
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise PrivateJournalError(
                f"private store holds a non-directory at {path}"
            )
        if stat.S_IMODE(st.st_mode) & 0o077:
            os.chmod(path, DIR_MODE)

    def ensure_dirs(self) -> None:
        """Create root, allowed subtrees, and .journal with owner-only 0o700 permissions."""
        self.check_root()
        try:
            if self._has_subtree and not self.reading_memory_root.is_dir():
                self._ensure_single_dir(self.reading_memory_root)
            self._ensure_single_dir(self.root)
            for name in self._allowed_subtrees:
                self._ensure_single_dir(self.root / path_segment(name))
            self._ensure_single_dir(self.root / ".journal")
        except OSError as exc:
            raise PrivateJournalError(
                f"private store cannot be created: {self.root}: {exc}"
            ) from exc

    def _fsync_dir(self, path: Path) -> None:
        """Make directory entries durable via F_FULLFSYNC/fsync; never swallow errors."""
        try:
            sync_directory(path)
        except OSError as exc:
            raise PrivateJournalError(
                f"private store directory barrier failed for {path}: {exc}"
            ) from exc

    def has_pending_journal(self) -> bool:
        """True if .journal holds uncommitted *.json journal entries (read-only check)."""
        journal_dir = self.root / ".journal"
        self._check_dir_no_symlink(journal_dir)
        if not journal_dir.is_dir():
            return False
        for entry in journal_dir.iterdir():
            if entry.is_symlink():
                raise PrivateJournalError(
                    f"private journal holds unexpected symlink: {entry}"
                )
            if entry.name.endswith(".json") and not entry.name.startswith("."):
                return True
        return False

    def pending_journal_names(self) -> list[str]:
        """Sorted list of uncommitted *.json filenames under .journal."""
        journal_dir = self.root / ".journal"
        self._check_dir_no_symlink(journal_dir)
        if not journal_dir.is_dir():
            return []
        names: list[str] = []
        for entry in sorted(journal_dir.iterdir()):
            if entry.is_symlink():
                raise PrivateJournalError(
                    f"private journal holds unexpected symlink: {entry}"
                )
            if entry.name.endswith(".json") and not entry.name.startswith("."):
                names.append(entry.name)
        return names

    def _ensure_parent_dirs_rel(self, rel: str) -> None:
        self._check_dir_no_symlink(self.root)
        clean = relative_path(rel)
        if "/" not in clean:
            return
        parent_parts = clean.rsplit("/", 1)[0].split("/")
        cursor = self.root
        for part in parent_parts:
            cursor = cursor / path_segment(part)
            with contextlib.suppress(FileExistsError):
                os.mkdir(cursor, DIR_MODE)
            st = os.lstat(cursor)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise PrivateJournalError(
                    f"private store ancestor is not a directory: {cursor}"
                )
            if stat.S_IMODE(st.st_mode) & 0o077:
                os.chmod(cursor, DIR_MODE)

    def _write_rel_bytes(
        self,
        rel: str,
        data: bytes,
        *,
        allow_journal: bool = False,
        create_only: bool = False,
        verify_existing: bool = True,
    ) -> None:
        clean_rel = relative_path(rel)
        if allow_journal:
            if not clean_rel.startswith(".journal/") or "/" in clean_rel[len(".journal/"):]:
                raise PrivateJournalError(f"invalid journal target: {rel!r}")
            target = self.root / ".journal" / path_segment(clean_rel[len(".journal/"):])
        else:
            self.authority.check_relative_target(clean_rel)
            target = self.root / relative_path(clean_rel)
        self._ensure_parent_dirs_rel(clean_rel)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            st = None
        except OSError as exc:
            raise PrivateJournalError(f"cannot stat target {target}: {exc}") from exc

        if st is not None:
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise PrivateJournalError(
                    f"refusing to write non-regular or symlinked target: {target}"
                )
            if st.st_nlink > 1:
                raise PrivateJournalError(
                    f"refusing to write hard-linked private file: {target}"
                )
            if verify_existing:
                existing = self.read_file_bytes(target)
                if existing == data:
                    return
                if create_only:
                    raise PrivateJournalError(
                        f"refusing to overwrite immutable record with different bytes: {target}"
                    )
            elif create_only:
                raise PrivateJournalError(
                    f"refusing to overwrite existing immutable record: {target}"
                )

        journal_dir = self.root / ".journal"
        with contextlib.suppress(FileExistsError):
            os.mkdir(journal_dir, DIR_MODE)
        self._check_dir_no_symlink(journal_dir)

        temp = journal_dir / path_segment(f".{target.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(temp, flags, FILE_MODE)
        try:
            try:
                view = memoryview(data)
                written = 0
                while written < len(view):
                    written += os.write(descriptor, view[written:])
                sync_fd(descriptor)
            finally:
                os.close(descriptor)
            os.replace(temp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                temp.unlink()
            raise
        self._fsync_dir(journal_dir)
        self._fsync_dir(target.parent)

    def write_file_bytes(
        self,
        rel: str,
        data: bytes,
        *,
        create_only: bool = False,
        verify_existing: bool = True,
    ) -> None:
        """Atomically write ``data`` into ``rel`` via ``O_NOFOLLOW`` + temp file in ``.journal/``."""
        self._write_rel_bytes(
            rel,
            data,
            allow_journal=False,
            create_only=create_only,
            verify_existing=verify_existing,
        )

    def read_file_bytes(self, path: Path) -> bytes:
        """Read regular private file bytes via O_NOFOLLOW + single-descriptor fstat check."""
        try:
            st_link = os.lstat(path)
        except OSError as exc:
            raise PrivateJournalError(f"unreadable private record {path}: {exc}") from exc
        if stat.S_ISLNK(st_link.st_mode):
            raise PrivateJournalError(f"private-store record is a symlink: {path}")
        if not stat.S_ISREG(st_link.st_mode):
            raise PrivateJournalError(f"private-store record is not a file: {path}")
        if st_link.st_nlink > 1:
            raise PrivateJournalError(f"private-store record is hard-linked: {path}")
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as exc:
            raise PrivateJournalError(f"unreadable private record {path}: {exc}") from exc
        try:
            st = os.fstat(descriptor)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                raise PrivateJournalError(f"private-store record changed type: {path}")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(descriptor)

    def repair_log_tail(self, rel: str) -> None:
        """Truncate a torn JSONL tail at ``rel`` to its last complete newline and fsync."""
        clean_rel = relative_path(rel)
        self.authority.check_relative_target(clean_rel)
        target = self.root / relative_path(clean_rel)
        try:
            st_link = os.lstat(target)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise PrivateJournalError(f"private log is unreadable: {target}: {exc}") from exc
        if stat.S_ISLNK(st_link.st_mode) or st_link.st_nlink > 1:
            raise PrivateJournalError(f"private log cannot be symlinked or hard-linked: {target}")
        try:
            descriptor = os.open(target, os.O_RDWR | os.O_NOFOLLOW)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise PrivateJournalError(f"private log is unreadable: {target}: {exc}") from exc
        try:
            size = os.fstat(descriptor).st_size
            if size == 0:
                return
            data = b""
            while len(data) < size:
                chunk = os.read(descriptor, size - len(data))
                if not chunk:
                    break
                data += chunk
            if data.endswith(b"\n"):
                return
            os.ftruncate(descriptor, data.rfind(b"\n") + 1)
            sync_fd(descriptor)
        finally:
            os.close(descriptor)

    def append_jsonl_line(
        self,
        rel: str,
        line: Mapping[str, object],
        key: str,
        *,
        strict_existing: bool = False,
        require_identical: bool = False,
    ) -> None:
        """Idempotently append one JSON line keyed by ``key`` after tail repair.

        With ``require_identical`` an existing line under the same key must
        carry exactly the intended content; a same-key line with different
        content is refused instead of silently counted as already applied.
        """
        clean_rel = relative_path(rel)
        self.authority.check_relative_target(clean_rel)
        target = self.root / relative_path(clean_rel)
        self._ensure_parent_dirs_rel(clean_rel)
        self.repair_log_tail(clean_rel)
        record = dict(line, key=key)
        if target.exists():
            raw = self.read_file_bytes(target)
            for idx, existing in enumerate(raw.decode("utf-8").splitlines(), start=1):
                if not existing.strip():
                    continue
                try:
                    parsed = json.loads(existing)
                except ValueError as exc:
                    if strict_existing:
                        raise PrivateJournalError(
                            f"corrupt JSONL line {idx} in {target}: {exc}"
                        ) from exc
                    continue
                if isinstance(parsed, dict) and parsed.get("key") == key:
                    if require_identical and canonical_json_bytes(parsed) != canonical_json_bytes(
                        record
                    ):
                        raise PrivateJournalError(
                            f"conflicting content for existing key {key!r} in {target}"
                        )
                    return
        flags =os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
        descriptor = os.open(target, flags, FILE_MODE)
        try:
            st = os.fstat(descriptor)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                raise PrivateJournalError(f"private log cannot be hard-linked: {target}")
            payload = canonical_json_bytes(record) + b"\n"
            view = memoryview(payload)
            written = 0
            while written < len(view):
                written += os.write(descriptor, view[written:])
            sync_fd(descriptor)
        finally:
            os.close(descriptor)
        self._fsync_dir(target.parent)

    def apply_operations(
        self,
        operations: Sequence[Mapping[str, object]],
        *,
        allowed_ops: frozenset[str] = frozenset({"write", "delete", "append"}),
        require_identical_appends: bool = False,
    ) -> None:
        """Execute validated write/delete/append operations within the authority.

        ``allowed_ops`` and ``require_identical_appends`` let a store with
        stricter rules (immutable research records) narrow replay without
        changing the reading-memory journal format.
        """
        for operation in operations:
            op = operation.get("op")
            if op not in allowed_ops:
                raise PrivateJournalError(f"journal operation not permitted here: {op!r}")
        for operation in operations:
            rel = operation.get("path")
            if not isinstance(rel, str):
                raise PrivateJournalError("journal operation missing string path")
            clean_rel = relative_path(rel)
            self.authority.check_relative_target(clean_rel)
            target = self.root / relative_path(clean_rel)
            op = operation.get("op")
            if op == "write":
                data = operation.get("data")
                if not isinstance(data, str):
                    raise PrivateJournalError("journal write operation missing string data")
                self._write_rel_bytes(
                    clean_rel,
                    data.encode("utf-8"),
                    allow_journal=False,
                    create_only=bool(operation.get("create_only", False)),
                )
            elif op == "delete":
                try:
                    st = os.lstat(target)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    raise PrivateJournalError(
                        f"refusing to delete non-regular or symlinked target: {target}"
                    )
                target.unlink()
                self._fsync_dir(target.parent)
            elif op == "append":
                line = operation.get("line")
                key = operation.get("key")
                if not isinstance(line, Mapping) or not isinstance(key, str):
                    raise PrivateJournalError("journal append operation missing line or key")
                self.append_jsonl_line(
                    clean_rel,
                    {str(k): v for k, v in line.items()},
                    key,
                    strict_existing=bool(operation.get("strict_existing", False)),
                    require_identical=require_identical_appends,
                )
            else:
                raise PrivateJournalError(f"unknown journal operation: {op!r}")

    def _snapshot_targets(
        self,
        operations: Sequence[Mapping[str, object]],
    ) -> list[tuple[str, bytes | None]]:
        """Capture pre-mutation bytes (or None if absent) for atomic rollback on apply error."""
        seen: set[str] = set()
        snapshots: list[tuple[str, bytes | None]] = []
        for operation in operations:
            rel = operation.get("path")
            if not isinstance(rel, str):
                continue
            clean_rel = relative_path(rel)
            if clean_rel in seen:
                continue
            seen.add(clean_rel)
            target = self.root / clean_rel
            if target.exists():
                snapshots.append((clean_rel, self.read_file_bytes(target)))
            else:
                snapshots.append((clean_rel, None))
        return snapshots

    def _rollback_targets(self, snapshots: Sequence[tuple[str, bytes | None]]) -> None:
        """Restore targets to their pre-commit snapshot after a failed apply."""
        for clean_rel, original in reversed(snapshots):
            target = self.root / relative_path(clean_rel)
            if original is None:
                if target.exists():
                    target.unlink()
                    self._fsync_dir(target.parent)
            else:
                self._write_rel_bytes(
                    clean_rel,
                    original,
                    allow_journal=False,
                    create_only=False,
                    verify_existing=False,
                )

    def commit(
        self,
        operations: Sequence[Mapping[str, object]],
        *,
        apply_fn: Callable[[Sequence[Mapping[str, object]]], None] | None = None,
    ) -> None:
        """Journal, fsync, apply, remove journal, and fsync directory under LOCK_EX.

        If ``apply_fn`` fails (e.g. ENOSPC on item 2), rolls back all touched
        targets and removes the uncommitted journal so subsequent unrelated
        writes never resurrect a reported-failed operation. If rollback or
        journal removal itself fails, raises ``PrivateJournalUncertainError``.
        """
        if not operations:
            return
        if self._lock_depth <= 0 or self._lock_shared:
            raise PrivateJournalError("store writes require an exclusive store lock")
        for operation in operations:
            rel = operation.get("path")
            if not isinstance(rel, str):
                raise PrivateJournalError("journal operation missing string path")
            self.authority.check_relative_target(rel)
        payload = canonical_json_bytes({"operations": list(operations)})
        journal_name = f"{hashlib.sha256(payload).hexdigest()[:20]}.json"
        journal_rel = f".journal/{journal_name}"
        journal = self.root / ".journal" / path_segment(journal_name)
        applier = apply_fn if apply_fn is not None else self.apply_operations
        snapshots = self._snapshot_targets(operations)
        journal_written = False
        try:
            self._write_rel_bytes(journal_rel, payload, allow_journal=True, verify_existing=False)
            journal_written = True
            applier(operations)
            journal.unlink()
            self._fsync_dir(journal.parent)
        except (PrivateJournalError, OSError) as exc:
            if journal_written:
                try:
                    self._rollback_targets(snapshots)
                    if journal.exists():
                        journal.unlink()
                        self._fsync_dir(journal.parent)
                except (PrivateJournalError, OSError) as rb_exc:
                    raise PrivateJournalUncertainError(
                        f"private store write failed ({exc}) and rollback was incomplete ({rb_exc}); "
                        "explicit recovery required"
                    ) from exc
            if isinstance(exc, PrivateJournalError):
                raise
            raise PrivateJournalError(
                f"the private store cannot be written (rolled back cleanly): {exc}"
            ) from exc

    def quarantine_corrupt_journals(self) -> list[str]:
        """Non-destructively move unreadable .journal/*.json files into .quarantine/ under LOCK_EX."""
        if self._lock_depth <= 0 or self._lock_shared:
            raise PrivateJournalError("journal quarantine requires an exclusive store lock")
        journal_dir = self.root / ".journal"
        self._check_dir_no_symlink(journal_dir)
        if not journal_dir.is_dir():
            return []
        quarantined: list[str] = []
        qdir = self.root / ".quarantine"
        for path in sorted(journal_dir.iterdir()):
            if path.is_symlink():
                raise PrivateJournalError(f"private store holds symlink inside .journal: {path.name}")
            if path.name.startswith(".") or not path.name.endswith(".json"):
                continue
            corrupt = False
            try:
                parsed = parse_strict_json_object(
                    self.read_file_bytes(path), source_label=f"journal {path.name}"
                )
                ops_raw = parsed.get("operations")
                if not isinstance(ops_raw, list):
                    corrupt = True
            except (PrivateJournalError, OSError, ValueError):
                corrupt = True
            if corrupt:
                self._ensure_single_dir(qdir)
                dest = qdir / f"{path.name}.{time.time_ns()}.corrupt"
                os.replace(path, dest)
                quarantined.append(dest.name)
        if quarantined:
            self._fsync_dir(qdir)
            self._fsync_dir(journal_dir)
        return quarantined

    def recover_pending(
        self,
        *,
        apply_fn: Callable[[Sequence[Mapping[str, object]]], None] | None = None,
        scan_stale_temps: bool = False,
    ) -> tuple[list[str], list[str]]:
        """Replay pending .journal/*.json entries and clean stale temp files under LOCK_EX."""
        if self._lock_depth <= 0 or self._lock_shared:
            raise PrivateJournalError("journal recovery requires an exclusive store lock")
        applier = apply_fn if apply_fn is not None else self.apply_operations
        replayed: list[str] = []
        removed_temps: list[str] = []
        directory = self.root / ".journal"
        self._check_dir_no_symlink(directory)
        if directory.is_dir():
            for path in sorted(directory.iterdir()):
                if path.is_symlink():
                    raise PrivateJournalError(
                        f"private store holds symlink inside .journal: {path.name}"
                    )
                if path.name.startswith(".") or not path.name.endswith(".json"):
                    continue
                try:
                    parsed = parse_strict_json_object(
                        self.read_file_bytes(path), source_label=f"journal {path.name}"
                    )
                    ops_raw = parsed.get("operations")
                    if not isinstance(ops_raw, list):
                        raise ValueError("journal missing operations list")
                    applier([cast(Mapping[str, object], item) for item in ops_raw])
                    path.unlink()
                    replayed.append(path.name)
                except (PrivateJournalError, OSError, ValueError, KeyError, TypeError) as exc:
                    raise PrivateJournalError(
                        f"the private store holds an unreadable journal {path.name}: {exc}"
                    ) from exc
        if replayed:
            self._fsync_dir(directory)
        if directory.is_dir():
            for stale in iter_non_symlink_files(directory):
                if not (stale.name.startswith(".") and ".tmp-" in stale.name):
                    continue
                try:
                    stale.unlink()
                    removed_temps.append(stale.relative_to(self.root).as_posix())
                except OSError as exc:
                    raise PrivateJournalError(
                        f"cannot clean stale private-store temp file {stale.name}: {exc}"
                    ) from exc
        # Avoid O(N) full-subtree walks on clean writes; scan subtrees only when
        # a journal actually replayed or caller requested explicit recovery sweep.
        if (scan_stale_temps or replayed) and self.root.is_dir():
            for tree in sorted(self.root.iterdir()):
                if tree.name.startswith(".") or tree.name not in self._allowed_subtrees:
                    continue
                if tree.is_symlink():
                    raise PrivateJournalError(f"private store tree is a symlink: {tree}")
                if not tree.is_dir():
                    continue
                for stale in iter_non_symlink_files(tree):
                    if not (stale.name.startswith(".") and ".tmp-" in stale.name):
                        continue
                    try:
                        stale.unlink()
                        removed_temps.append(stale.relative_to(self.root).as_posix())
                    except OSError as exc:
                        raise PrivateJournalError(
                            f"cannot clean stale private-store temp file {stale.name}: {exc}"
                        ) from exc
        return replayed, removed_temps

    @contextlib.contextmanager
    def locked(
        self,
        *,
        create: bool = True,
        shared: bool = False,
        recover: bool | None = None,
    ) -> Iterator[bool]:
        """Acquire flock on ``.lock`` and yield whether the store root exists."""
        should_recover = self.recover_on_read if recover is None else recover
        if shared and should_recover:
            raise PrivateJournalError("cannot run journal recovery under a shared read lock")
        if self._lock_depth > 0:
            if not shared and self._lock_shared:
                raise PrivateJournalError("cannot upgrade shared lock to exclusive lock")
            self._lock_depth += 1
            try:
                if should_recover:
                    self.recover_pending()
                yield True
            finally:
                self._lock_depth -= 1
            return

        if create:
            if shared:
                raise PrivateJournalError("cannot create store under a shared read lock")
            self.ensure_dirs()
        elif not self.exists():
            yield False
            return

        lock_path = self.root / ".lock"
        descriptor: int | None = None
        if shared:
            try:
                descriptor = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
            except FileNotFoundError:
                # A restored or copied store has no .lock (backups exclude it).
                # Create the empty lock file rather than reading without one: a
                # reader holding no OS lock cannot be serialized against the
                # first writer, which would create .lock and start mutating
                # records mid-read. The lock file is operational metadata, not
                # a semantic record, so creating it keeps nominal reads free of
                # semantic writes. O_CREAT without O_EXCL makes a racing writer
                # and reader open the same inode.
                try:
                    descriptor = os.open(
                        lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, FILE_MODE
                    )
                except OSError as exc:
                    raise PrivateJournalError(
                        f"the private store lock is missing and cannot be created: {exc}"
                    ) from exc
            except OSError as exc:
                raise PrivateJournalError(
                    f"the private store lock cannot be opened: {exc}"
                ) from exc
        else:
            try:
                descriptor = os.open(
                    lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, FILE_MODE
                )
            except OSError as exc:
                raise PrivateJournalError(
                    f"the private store cannot be locked: {exc}"
                ) from exc

        try:
            st_lock = os.fstat(descriptor)
            if not stat.S_ISREG(st_lock.st_mode):
                raise PrivateJournalError(f"private lock is not a regular file: {lock_path}")
            fcntl.flock(descriptor, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            self._lock_depth = 1
            self._lock_shared = shared
            try:
                if should_recover:
                    self.recover_pending()
                yield True
            finally:
                self._lock_depth = 0
                self._lock_shared = False
                with contextlib.suppress(OSError):
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)
