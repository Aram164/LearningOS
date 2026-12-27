"""Shared retrieval result model, completeness vocabulary and prepared state.

Foundations owned by II-2A / I-3 / I-7:

* lifecycle phase instrumentation for the frozen phase vocabulary;
* authoritative content fingerprints over repository observations, private
  reading-store records, source registration, model/encoder policy, profile,
  semantic generation and the T4 link index;
* an owner-only, partitioned, atomic prepared-state store under the private
  derived area (``reading-memory/derived/prepared/`` by default, redirectable
  with ``LOS_PREPARED_STATE_ROOT`` and disableable with
  ``LOS_NO_PREPARED_STATE=1``);
* one completeness builder shared by text, compact JSON, full JSON and UI
  projections; and
* one typed result envelope carrying primary hits, evidence pointers,
  completeness, continuation/window metadata and optional typed extensions.

Nothing here decides relevance or writes canonical records.
"""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from learning_os.store.contracts.write_scopes import (
    WriteScopeError,
    guard_tool_output_path,
)
from learning_os.store.fingerprint import (
    canonical_fingerprint,
    data_roots_fingerprint,
)
from learning_os.store.fs import iter_non_symlink_files
from learning_os.store.materials import semantic_model as semantic_model
from learning_os.store.materials.embedding_cache import default_identity
from learning_os.store.materials.record_sections import RECORD_REPRESENTATION_VERSION
from learning_os.store.private_journal import canonical_json_bytes

RETRIEVAL_STATE_SCHEMA_VERSION = 1
PREPARED_STATE_ENV = "LOS_PREPARED_STATE_ROOT"
PREPARED_STATE_DISABLE_ENV = "LOS_NO_PREPARED_STATE"

#: Frozen V0 phase vocabulary (order is documentary; values are milliseconds).
LIFECYCLE_PHASES: tuple[str, ...] = (
    "service/process_start",
    "model_load",
    "prepared_state_load",
    "repo/reading_store_load",
    "record_construction/serialization",
    "lexical_index_prep",
    "embedding_cache_lookup",
    "embedding_compute",
    "ipc/vector_transfer",
    "associative_graph",
    "ranking/primary_retrieval",
    "response_serialization",
    "total_wall",
)

#: Shared bounded-window limits.  Existing search_index constants remain the
#: enforcement owners; these mirror them for the shared result model.
DEFAULT_RESULT_LIMIT = 10
MAX_RESULT_LIMIT = 50
MAX_CONTINUATION_OFFSET = 200
DEFAULT_RETRIEVAL_TIMEOUT_SECONDS = 30.0


# --------------------------------------------------------------- lifecycle


@dataclass
class PhaseTimes:
    """Owner-only, prose-free phase durations (milliseconds) for one request."""

    phases: dict[str, float] = field(default_factory=dict)

    def observe(self, phase: str, elapsed_ms: float) -> None:
        value = round(max(0.0, float(elapsed_ms)), 3)
        self.phases[phase] = round(self.phases.get(phase, 0.0) + value, 3)

    def to_dict(self) -> dict[str, object]:
        missing = [name for name in LIFECYCLE_PHASES if name not in self.phases]
        return {
            "phases": dict(sorted(self.phases.items())),
            "missing_phases": missing,
            "total_wall": self.phases.get("total_wall", 0.0),
        }


_ACTIVE_LIFECYCLE: contextvars.ContextVar[PhaseTimes | None] = contextvars.ContextVar(
    "learningos_retrieval_lifecycle", default=None,
)


@contextlib.contextmanager
def lifecycle_timer() -> Iterator[PhaseTimes]:
    """Collect phase timings for the enclosed request (tests/diagnostics)."""
    collector = PhaseTimes()
    token = _ACTIVE_LIFECYCLE.set(collector)
    started = time.perf_counter()
    try:
        yield collector
    finally:
        collector.observe("total_wall", (time.perf_counter() - started) * 1000.0)
        _ACTIVE_LIFECYCLE.reset(token)


def active_lifecycle() -> PhaseTimes | None:
    return _ACTIVE_LIFECYCLE.get()


@contextlib.contextmanager
def timed_phase(phase: str) -> Iterator[None]:
    collector = active_lifecycle()
    if collector is None:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        collector.observe(phase, (time.perf_counter() - started) * 1000.0)


def observe_phase(phase: str, elapsed_ms: float) -> None:
    collector = active_lifecycle()
    if collector is not None:
        collector.observe(phase, elapsed_ms)


# ------------------------------------------------------------- fingerprints


class PreparedStateError(RuntimeError):
    """Base failure for prepared state."""


class PreparedStatePermissionError(PreparedStateError):
    """Owner-only boundary, symlink or permission failure (fail closed)."""


def _hash_files(root: Path, relative_paths: Sequence[str]) -> str:
    hasher = hashlib.sha256()
    for relative in sorted(relative_paths):
        path = root / relative
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            hasher.update(b"<unreadable>\0")
            continue
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(hashlib.sha256(data).digest())
    return hasher.hexdigest()


def _relative_files(base: Path) -> list[str]:
    if base.is_symlink() or not base.is_dir():
        return []
    files: list[str] = []
    for path in iter_non_symlink_files(base, allow_root_symlink=True):
        if path.is_file():
            files.append(path.relative_to(base).as_posix())
    return sorted(files)


def repo_fingerprint(core_root: Path) -> str:
    """Canonical content fingerprint over authored repository inputs."""
    return canonical_fingerprint(Path(core_root).resolve())


def data_fingerprint(core_root: Path) -> str:
    return data_roots_fingerprint(Path(core_root).resolve())


def concepts_fingerprint(core_root: Path) -> str:
    """Content digest over the concept registry files (consolidated or partitioned)."""
    root = Path(core_root).resolve()
    hasher = hashlib.sha256()
    candidates: list[Path] = [root / "knowledge" / "concepts.yaml"]
    concept_dir = root / "knowledge" / "concepts"
    if concept_dir.is_dir() and not concept_dir.is_symlink():
        for path in iter_non_symlink_files(concept_dir, allow_root_symlink=True):
            if path.is_file():
                candidates.append(path)
    for path in sorted(candidates):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        hasher.update(path.relative_to(root).as_posix().encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(hashlib.sha256(data).digest())
    return hasher.hexdigest()


def sources_fingerprint(core_root: Path) -> str:
    """Content digest over the source registry tree."""
    root = Path(core_root).resolve()
    files = [
        "sources/" + rel
        for rel in _relative_files(root / "sources")
    ]
    return _hash_files(root, files)


def reading_store_fingerprint(store_root: Path) -> str:
    """Content digest over authoritative private reading-store records.

    Hashes the exact stored bytes of cards, pending/settled entries, session
    records and settlement logs; never mtime alone.  An absent store hashes
    the stable ``absent`` marker rather than failing.
    """
    root = Path(store_root)
    hasher = hashlib.sha256()
    hasher.update(b"reading-store\0")
    try:
        root_status = os.lstat(root)
    except FileNotFoundError:
        hasher.update(b"absent")
        return hasher.hexdigest()
    except OSError:
        hasher.update(b"unreadable")
        return hasher.hexdigest()
    if stat.S_ISLNK(root_status.st_mode) or not stat.S_ISDIR(root_status.st_mode):
        hasher.update(b"unsafe")
        return hasher.hexdigest()
    hasher.update(b"present\0")
    for subtree in ("cards", "pending", "settled", "sessions", "log"):
        base = root / subtree
        if base.is_symlink():
            hasher.update(f"{subtree}:symlink\0".encode())
            continue
        if not base.is_dir():
            continue
        for relative in _relative_files(base):
            path = base / relative
            try:
                data = path.read_bytes()
            except OSError:
                hasher.update(f"{subtree}/{relative}:unreadable\0".encode())
                continue
            hasher.update(f"{subtree}/{relative}".encode())
            hasher.update(b"\0")
            hasher.update(hashlib.sha256(data).digest())
    return hasher.hexdigest()


def semantic_generation_fingerprint(core_root: Path) -> str:
    """Stat identity of the newest semantic generation file, or ``absent``."""
    base = Path(core_root) / "generated" / "material-semantic"
    if base.is_symlink() or not base.is_dir():
        return "absent"
    prefix = f"vec-e5small-{semantic_model.MODEL_REVISION[:8]}-"
    candidates: list[tuple[int, str, Path]] = []
    for path in base.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        if not (path.name.startswith(prefix) and path.name.endswith(".sqlite3")):
            continue
        try:
            status = path.stat()
        except OSError:
            continue
        candidates.append((status.st_mtime_ns, path.name, path))
    if not candidates:
        return "absent"
    _, name, path = max(candidates)
    try:
        status = path.stat()
    except OSError:
        return "absent"
    return hashlib.sha256(
        f"{name}:{status.st_dev}:{status.st_ino}:{status.st_size}:"
        f"{status.st_mtime_ns}:{status.st_ctime_ns}".encode()
    ).hexdigest()


def link_index_fingerprint(core_root: Path) -> str:
    """Build identity of ``generated/material-search/references.sqlite3``."""
    path = Path(core_root) / "generated" / "material-search" / "references.sqlite3"
    if path.is_symlink() or not path.is_file():
        return "absent"
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        try:
            meta = {
                str(key): str(value)
                for key, value in con.execute("SELECT key, value FROM meta")
            }
            status = path.stat()
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        return "unreadable"
    payload = {
        "meta": meta,
        "size": status.st_size,
        "mtime_ns": status.st_mtime_ns,
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def model_policy_fingerprint() -> str:
    return default_identity().policy_digest()


@dataclass(frozen=True)
class RetrievalFingerprint:
    """Authoritative invalidation key for one prepared retrieval state."""

    schema_version: int
    representation_version: int
    repo_snapshot: str
    reading_store: str
    concepts: str
    sources: str
    model_policy: str
    profile: str
    semantic_generation: str
    link_index: str

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "representation_version": self.representation_version,
            "repo_snapshot": self.repo_snapshot,
            "reading_store": self.reading_store,
            "concepts": self.concepts,
            "sources": self.sources,
            "model_policy": self.model_policy,
            "profile": self.profile,
            "semantic_generation": self.semantic_generation,
            "link_index": self.link_index,
        }

    @property
    def digest(self) -> str:
        return hashlib.sha256(canonical_json_bytes(self.as_dict())).hexdigest()


def compute_fingerprint(
    core_root: Path,
    *,
    profile: str = "default",
    store_root: Path | None = None,
) -> RetrievalFingerprint:
    """Compute every authoritative invalidation input from live bytes/facts."""
    root = Path(core_root).resolve()
    reading_root = (
        Path(store_root) if store_root is not None
        else root.parent / "reading-memory"
    )
    return RetrievalFingerprint(
        schema_version=RETRIEVAL_STATE_SCHEMA_VERSION,
        representation_version=RECORD_REPRESENTATION_VERSION,
        repo_snapshot=repo_fingerprint(root),
        reading_store=reading_store_fingerprint(reading_root),
        concepts=concepts_fingerprint(root),
        sources=sources_fingerprint(root),
        model_policy=model_policy_fingerprint(),
        profile=profile,
        semantic_generation=semantic_generation_fingerprint(root),
        link_index=link_index_fingerprint(root),
    )


# --------------------------------------------------------- prepared state


def _verify_owner_dir(path: Path, label: str) -> None:
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        raise PreparedStatePermissionError(f"{label} is missing") from None
    except OSError as exc:
        raise PreparedStatePermissionError(f"{label} is unreadable: {exc}") from exc
    if stat.S_ISLNK(status.st_mode) or not stat.S_ISDIR(status.st_mode):
        raise PreparedStatePermissionError(f"{label} is not a real directory")
    if stat.S_IMODE(status.st_mode) & 0o077:
        raise PreparedStatePermissionError(
            f"{label} is not owner-only (mode {oct(stat.S_IMODE(status.st_mode))})"
        )


def _ensure_owner_dir(path: Path, label: str) -> None:
    try:
        safe = guard_tool_output_path(path, allow_existing_dir=True)
    except WriteScopeError as exc:
        raise PreparedStatePermissionError(f"{label} is outside the tool boundary: {exc}") from exc
    try:
        status = os.lstat(safe)
    except FileNotFoundError:
        try:
            os.mkdir(safe, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise PreparedStatePermissionError(f"{label} cannot be created: {exc}") from exc
        try:
            status = os.lstat(safe)
        except OSError as exc:
            raise PreparedStatePermissionError(f"{label} is unreadable: {exc}") from exc
    except OSError as exc:
        raise PreparedStatePermissionError(f"{label} is unreadable: {exc}") from exc
    if stat.S_ISLNK(status.st_mode) or not stat.S_ISDIR(status.st_mode):
        raise PreparedStatePermissionError(f"{label} is not a real directory")
    if stat.S_IMODE(status.st_mode) & 0o077:
        raise PreparedStatePermissionError(
            f"{label} is not owner-only (mode {oct(stat.S_IMODE(status.st_mode))})"
        )


class PreparedStateStore:
    """Owner-only partitioned atomic prepared-state store."""

    def __init__(
        self,
        core_root: Path,
        *,
        profile: str = "default",
        root: Path | None = None,
    ) -> None:
        self.core_root = Path(core_root).resolve()
        self.store_root = self.core_root.parent / "reading-memory"
        self.profile = profile
        if root is not None:
            base = Path(root).expanduser()
        else:
            override = os.environ.get(PREPARED_STATE_ENV)
            base = (
                Path(override).expanduser()
                if override
                else self.store_root / "derived" / "prepared"
            )
            self._default_layout = True
        if root is not None or os.environ.get(PREPARED_STATE_ENV):
            self._default_layout = False
        try:
            self.base_root = guard_tool_output_path(base, allow_existing_dir=True)
        except WriteScopeError as exc:
            raise PreparedStatePermissionError(
                f"prepared state root is outside the tool boundary: {exc}"
            ) from exc
        partition_payload = json.dumps(
            {"store_root": str(self.store_root), "profile": profile},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        self.partition = (
            self.base_root / hashlib.sha256(partition_payload).hexdigest()
        )
        self.state_path = self.partition / "state.json"
        self.lock_path = self.partition / "state.lock"
        self._locked = False

    @staticmethod
    def disabled() -> bool:
        return os.environ.get(PREPARED_STATE_DISABLE_ENV) == "1"

    def _prepare(self) -> None:
        if getattr(self, "_default_layout", False):
            _verify_owner_dir(self.store_root, "reading-memory root")
            _ensure_owner_dir(self.store_root / "derived", "derived root")
            _ensure_owner_dir(
                self.store_root / "derived" / "prepared", "prepared state root")
        else:
            # An explicit redirected root is created owner-only directly.
            if not self.base_root.exists():
                _ensure_owner_dir(self.base_root, "prepared state redirect root")
            else:
                _verify_owner_dir(self.base_root, "prepared state redirect root")
        _ensure_owner_dir(self.partition, "prepared state partition")

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        self._prepare()
        try:
            safe_lock = guard_tool_output_path(self.lock_path)
            descriptor = os.open(safe_lock, os.O_CREAT | os.O_RDWR, 0o600)
        except (OSError, WriteScopeError) as exc:
            raise PreparedStatePermissionError(
                f"cannot open prepared state lock: {exc}"
            ) from exc
        try:
            status = os.lstat(self.lock_path)
            if stat.S_ISLNK(status.st_mode) or not stat.S_ISREG(status.st_mode):
                raise PreparedStatePermissionError("prepared state lock is not a regular file")
            if stat.S_IMODE(status.st_mode) & 0o077:
                raise PreparedStatePermissionError("prepared state lock is not owner-only")
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            self._locked = True
            try:
                yield
            finally:
                self._locked = False
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)

    def load(self) -> dict[str, object] | None:
        """Read validated state; any corrupt/invalid file is a cache miss."""
        if self.disabled():
            return None
        try:
            self._prepare()
        except PreparedStatePermissionError:
            return None
        try:
            status = os.lstat(self.state_path)
        except FileNotFoundError:
            return None
        except OSError:
            return None
        if stat.S_ISLNK(status.st_mode) or not stat.S_ISREG(status.st_mode):
            return None
        if stat.S_IMODE(status.st_mode) & 0o077:
            return None
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, UnicodeError, ValueError):
            return None
        if not isinstance(parsed, dict):
            return None
        if parsed.get("schema_version") != RETRIEVAL_STATE_SCHEMA_VERSION:
            return None
        if parsed.get("profile") != self.profile:
            return None
        if parsed.get("store_root") != str(self.store_root):
            return None
        sections = parsed.get("sections")
        if not isinstance(sections, dict):
            return None
        return parsed

    def save(self, state: Mapping[str, object]) -> None:
        """Atomic temp+replace write of one complete owner-only state file."""
        if self.disabled():
            return
        raw_sections = state.get("sections")
        sections = dict(cast("Mapping[str, object]", raw_sections)) if isinstance(
            raw_sections, Mapping
        ) else {}
        payload: dict[str, object] = {
            "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
            "profile": self.profile,
            "store_root": str(self.store_root),
            "sections": sections,
        }
        data = canonical_json_bytes(payload)
        if self._locked:
            self._write_locked(data)
            return
        with self.lock():
            self._write_locked(data)

    def _write_locked(self, data: bytes) -> None:
        try:
            safe_temp = guard_tool_output_path(
                self.partition / f".state.{os.getpid()}.tmp")
            safe_state = guard_tool_output_path(self.state_path)
        except WriteScopeError as exc:
            raise PreparedStatePermissionError(
                f"prepared state target is outside the tool boundary: {exc}"
            ) from exc
        with contextlib.suppress(FileNotFoundError):
            safe_temp.unlink()
        try:
            descriptor = os.open(
                safe_temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(descriptor, data)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(safe_temp, safe_state)
        finally:
            with contextlib.suppress(FileNotFoundError):
                safe_temp.unlink()

    def get_section(
        self,
        name: str,
        fingerprint: Mapping[str, object] | str,
    ) -> dict[str, object] | None:
        state = self.load()
        if state is None:
            return None
        sections = cast("dict[str, object]", state["sections"])
        section = sections.get(name)
        if not isinstance(section, dict):
            return None
        expected = (
            fingerprint
            if isinstance(fingerprint, Mapping)
            else {"digest": fingerprint}
        )
        if section.get("fingerprint") != dict(expected):
            return None
        data = section.get("data")
        return cast("dict[str, object]", data) if isinstance(data, dict) else None

    def put_section(
        self,
        name: str,
        fingerprint: Mapping[str, object] | str,
        data: Mapping[str, object],
    ) -> None:
        if self.disabled():
            return
        expected = (
            fingerprint
            if isinstance(fingerprint, Mapping)
            else {"digest": fingerprint}
        )
        with self.lock():
            state = self.load() or {
                "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
                "profile": self.profile,
                "store_root": str(self.store_root),
                "sections": {},
            }
            sections = state.get("sections")
            if not isinstance(sections, dict):
                sections = {}
            sections = dict(cast("dict[str, object]", sections))
            sections[name] = {
                "fingerprint": dict(expected),
                "data": dict(data),
            }
            self.save({"sections": sections})

    def update_section(
        self,
        name: str,
        fingerprint: Mapping[str, object] | str,
        updater: Callable[
            [dict[str, object] | None], dict[str, object] | None
        ],
    ) -> None:
        """Read-modify-write one section under the partition lock."""
        if self.disabled():
            return
        expected = (
            fingerprint
            if isinstance(fingerprint, Mapping)
            else {"digest": fingerprint}
        )
        with self.lock():
            state = self.load() or {
                "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
                "profile": self.profile,
                "store_root": str(self.store_root),
                "sections": {},
            }
            sections = state.get("sections")
            if not isinstance(sections, dict):
                sections = {}
            sections = dict(cast("dict[str, object]", sections))
            current = sections.get(name)
            prior_data: dict[str, object] | None = None
            if (
                isinstance(current, dict)
                and current.get("fingerprint") == dict(expected)
                and isinstance(current.get("data"), dict)
            ):
                prior_data = cast("dict[str, object]", current["data"])
            updated = updater(prior_data)
            if updated is None:
                return
            sections[name] = {
                "fingerprint": dict(expected),
                "data": dict(updated),
            }
            self.save({"sections": sections})


def open_prepared_store(
    core_root: Path,
    *,
    profile: str = "default",
) -> tuple[PreparedStateStore | None, str | None]:
    """Open the prepared store fail-closed with a non-prose diagnostic."""
    if PreparedStateStore.disabled():
        return None, "prepared state disabled"
    try:
        store = PreparedStateStore(core_root, profile=profile)
        store._prepare()
        return store, None
    except (PreparedStateError, OSError, ValueError) as exc:
        return None, f"prepared state unavailable ({type(exc).__name__})"


# ----------------------------------------------------- result / completeness


def summarize_coverage(coverage: Mapping[str, object] | None) -> dict[str, object] | None:
    """Fixed coverage summary shared by every completeness projection."""
    if not isinstance(coverage, Mapping) or not coverage:
        return None
    summary: dict[str, object] = {}
    for key in (
        "documents_indexed", "documents_total", "pages_indexed", "pages_total",
        "pages_without_text", "scope_complete",
    ):
        if key in coverage:
            summary[key] = coverage[key]
    for key in (
        "documents_without_text", "excluded_cache_entries",
        "unindexed_route_materials",
    ):
        value = coverage.get(key)
        if isinstance(value, list):
            summary[key] = len(value)
        elif isinstance(value, int) and not isinstance(value, bool):
            summary[key] = value
    return summary or None


def build_completeness(
    *,
    status: str = "ok",
    offset: int,
    limit: int,
    returned: int,
    has_more: bool,
    scan_truncated: bool = False,
    total_hits: int | None = None,
    total_hits_known: bool = False,
    coverage: Mapping[str, object] | None = None,
    continuation_supported: bool = True,
) -> dict[str, object]:
    """One shared evidentiary completeness object for every surface."""
    coverage_summary = summarize_coverage(coverage)
    if status != "ok":
        return {
            "scope": "unavailable",
            "window": {"offset": offset, "limit": limit, "returned": returned},
            "has_more": False,
            "truncated": False,
            "scan_truncated": False,
            "total_hits": None,
            "total_hits_known": False,
            "continuation_required": False,
            "continuation_reason": None,
            "continuation": {
                "available": False,
                "next_offset": None,
                "expected_observations_required": False,
                "hint": None,
            },
            "coverage": coverage_summary,
        }
    known_total = int(total_hits) if total_hits_known and total_hits is not None else None
    known_excess = known_total is not None and known_total > offset + returned
    truncated = bool(has_more or scan_truncated or known_excess)
    continuation_required = truncated
    reason: str | None = None
    if continuation_required:
        if has_more or known_excess:
            reason = "more-results"
        else:
            reason = "scan-truncated"
    next_offset: int | None = None
    hint: str | None = None
    if continuation_required and continuation_supported:
        if has_more or known_excess:
            next_offset = offset + returned
            hint = (
                f"continue with --offset {next_offset} "
                "--expected-observations <observations_sha256>"
            )
        else:
            hint = "scan truncated; narrow the query or filters for a complete answer"
    elif continuation_required:
        hint = "the answer is incomplete; narrow the query or filters"
    scope = (
        "partial-scan" if scan_truncated
        else "bounded-window" if continuation_required
        else "complete-matched-set"
    )
    return {
        "scope": scope,
        "window": {"offset": offset, "limit": limit, "returned": returned},
        "has_more": bool(has_more),
        "truncated": truncated,
        "scan_truncated": bool(scan_truncated),
        "total_hits": known_total,
        "total_hits_known": known_total is not None,
        "continuation_required": continuation_required,
        "continuation_reason": reason,
        "continuation": {
            "available": bool(continuation_required and continuation_supported),
            "next_offset": next_offset,
            "expected_observations_required": next_offset is not None,
            "hint": hint,
        },
        "coverage": coverage_summary,
    }


def completeness_notice(completeness: Mapping[str, object]) -> str | None:
    """One prominent, concise continuation notice for text/UI surfaces."""
    if completeness.get("scope") == "unavailable":
        return None
    if not completeness.get("continuation_required"):
        return None
    window = completeness.get("window")
    window_map = window if isinstance(window, Mapping) else {}
    returned = window_map.get("returned")
    limit = window_map.get("limit")
    total = completeness.get("total_hits")
    known = bool(completeness.get("total_hits_known"))
    continuation = completeness.get("continuation")
    c_map = continuation if isinstance(continuation, Mapping) else {}
    next_offset = c_map.get("next_offset")
    if known and isinstance(total, int):
        head = f"Showing {returned} of {total} matches."
    elif isinstance(returned, int) and isinstance(limit, int) and returned >= limit:
        head = f"Showing {returned} results (bounded window; total unknown)."
    else:
        head = f"Showing {returned} results."
    if completeness.get("continuation_reason") == "scan-truncated":
        tail = "The scan was capped; the result is incomplete—narrow the query or filters."
    elif isinstance(next_offset, int):
        tail = (
            "More results exist. Continue with `--offset "
            f"{next_offset} --expected-observations <observations_sha256>`."
        )
    else:
        tail = "The result is incomplete; narrow the query or filters."
    return f"{head} {tail}"


@dataclass(frozen=True)
class ResultEnvelope:
    """Typed shared result envelope for unified retrieval answers."""

    primary_hits: tuple[Mapping[str, object], ...] = ()
    evidence_pointers: tuple[Mapping[str, object], ...] = ()
    completeness: Mapping[str, object] | None = None
    roles: tuple[Mapping[str, object], ...] = ()
    continuation: Mapping[str, object] | None = None
    coverage_sha: str | None = None
    extensions: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "primary_hits": [dict(hit) for hit in self.primary_hits],
            "evidence_pointers": [dict(pointer) for pointer in self.evidence_pointers],
            "completeness": dict(self.completeness) if self.completeness is not None else None,
        }
        if self.roles:
            out["roles"] = [dict(role) for role in self.roles]
        if self.continuation is not None:
            out["continuation"] = dict(self.continuation)
        if self.coverage_sha is not None:
            out["coverage_sha"] = self.coverage_sha
        if self.extensions:
            out["extensions"] = dict(self.extensions)
        return out


def evidence_pointer(
    *,
    kind: str,
    identifier: str,
    material: str | None = None,
    page: int | None = None,
    digest: str | None = None,
) -> dict[str, object]:
    """One machine-readable evidence pointer used by result envelopes."""
    pointer: dict[str, object] = {"kind": kind, "id": identifier}
    if material is not None:
        pointer["material"] = material
    if page is not None:
        pointer["page"] = page
    if digest is not None:
        pointer["digest"] = digest
    return pointer


def shared_freshness_hook(core_root: Path) -> dict[str, object]:
    """Cheap freshness facts a caller must validate before prepared lookup."""
    return {
        "repo_snapshot": repo_fingerprint(core_root),
        "data_roots": data_fingerprint(core_root),
        "link_index": link_index_fingerprint(core_root),
        "semantic_generation": semantic_generation_fingerprint(core_root),
    }


__all__ = [
    "DEFAULT_RESULT_LIMIT",
    "DEFAULT_RETRIEVAL_TIMEOUT_SECONDS",
    "LIFECYCLE_PHASES",
    "MAX_CONTINUATION_OFFSET",
    "MAX_RESULT_LIMIT",
    "PREPARED_STATE_DISABLE_ENV",
    "PREPARED_STATE_ENV",
    "RETRIEVAL_STATE_SCHEMA_VERSION",
    "PhaseTimes",
    "PreparedStateError",
    "PreparedStatePermissionError",
    "PreparedStateStore",
    "ResultEnvelope",
    "RetrievalFingerprint",
    "active_lifecycle",
    "build_completeness",
    "completeness_notice",
    "compute_fingerprint",
    "concepts_fingerprint",
    "data_fingerprint",
    "evidence_pointer",
    "lifecycle_timer",
    "link_index_fingerprint",
    "model_policy_fingerprint",
    "observe_phase",
    "open_prepared_store",
    "reading_store_fingerprint",
    "repo_fingerprint",
    "semantic_generation_fingerprint",
    "shared_freshness_hook",
    "sources_fingerprint",
    "summarize_coverage",
    "timed_phase",
]
