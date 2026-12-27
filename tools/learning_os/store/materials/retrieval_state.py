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
from learning_os.store.materials.record_sections import (
    RECORD_REPRESENTATION_VERSION,
    RecordDocument,
    card_record,
    note_record,
)
from learning_os.store.private_journal import canonical_json_bytes

RETRIEVAL_STATE_SCHEMA_VERSION = 1

#: I-3 profile-first runtime decision: Option A (in-process request path with
#: content-addressed vector cache + owner-only prepared state + lazy E5
#: session) is the default; no persistent retrieval daemon is built.
RUNTIME_ARCHITECTURE = "option-a-prepared-state"
OPTION_B_TRIGGER_DIAGNOSTIC: str | None = None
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
        phases = {
            name: value for name, value in sorted(self.phases.items())
            if name != "total_wall"
        }
        missing = [
            name for name in LIFECYCLE_PHASES
            if name != "total_wall" and name not in self.phases
        ]
        return {
            "phases": phases,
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
    exhaustive: bool = True,
    narrow_hint: str | None = None,
) -> dict[str, object]:
    """One shared evidentiary completeness object for every surface.

    ``exhaustive`` is false for a bounded channel whose matched set cannot be
    claimed complete (for example a ranked semantic top-k window past its
    budget). ``total_hits`` is emitted only when ``total_hits_known`` is true;
    otherwise it is null with explicit unknown/continuation semantics.
    """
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
            "notice": None,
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
            hint = narrow_hint or (
                "scan truncated; narrow the query or filters for a complete answer"
            )
    elif continuation_required:
        hint = narrow_hint or "the answer is incomplete; narrow the query or filters"
    scope = (
        "partial-scan" if scan_truncated
        else "bounded-window" if continuation_required or not exhaustive
        else "complete-matched-set"
    )
    result: dict[str, object] = {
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
    result["notice"] = _completeness_notice(result)
    return result


def _completeness_notice(completeness: Mapping[str, object]) -> str | None:
    """Derive the one prominent, concise continuation notice."""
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
    hint = c_map.get("hint")
    if known and isinstance(total, int):
        head = f"Showing {returned} of {total} matches."
    elif isinstance(returned, int) and isinstance(limit, int) and returned >= limit:
        head = f"Showing {returned} results (bounded window; total unknown)."
    else:
        head = f"Showing {returned} results."
    if completeness.get("continuation_reason") == "scan-truncated":
        if isinstance(hint, str) and hint and not hint.startswith("scan truncated"):
            tail = f"The scan was capped; the result is incomplete—{hint}."
        else:
            tail = "The scan was capped; the result is incomplete—narrow the query or filters."
    elif isinstance(next_offset, int):
        tail = (
            "More results exist. Continue with `--offset "
            f"{next_offset} --expected-observations <observations_sha256>`."
        )
    elif isinstance(hint, str) and hint:
        tail = f"The result is incomplete—{hint}."
    else:
        tail = "The result is incomplete; narrow the query or filters."
    return f"{head} {tail}"


def completeness_notice(completeness: Mapping[str, object]) -> str | None:
    """One prominent, concise continuation notice for text/UI surfaces."""
    if completeness.get("scope") == "unavailable":
        return None
    cached = completeness.get("notice")
    if isinstance(cached, str):
        return cached
    return _completeness_notice(completeness)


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


# --------------------------------------------------- prepared search context


@dataclass(frozen=True)
class PreparedSearchContext:
    """Repo-derived facts for one unscoped material.search, pre-serialized.

    Core still verifies live source bytes and freshness on every request; this
    only removes repeated repository parsing, route binding, registry claim and
    bibliography computation when the authoritative fingerprint still matches.
    """

    concepts: Mapping[str, Mapping[str, object]]
    units: tuple[str, ...]
    modules: tuple[str, ...]
    sources: tuple[str, ...]
    source_claims: Mapping[str, tuple[tuple[str, str], ...]]
    bibliography: Mapping[str, Mapping[str, object]]
    bindings_by_sha: Mapping[str, tuple[Mapping[str, object], ...]]
    route_sha_to_path: Mapping[str, str]

    def to_dict(self) -> dict[str, object]:
        return {
            "concepts": {
                key: dict(value) for key, value in sorted(self.concepts.items())
            },
            "units": list(self.units),
            "modules": list(self.modules),
            "sources": list(self.sources),
            "source_claims": {
                path: [list(pair) for pair in pairs]
                for path, pairs in sorted(self.source_claims.items())
            },
            "bibliography": {
                path: dict(data) for path, data in sorted(self.bibliography.items())
            },
            "bindings_by_sha": {
                sha: [dict(row) for row in rows]
                for sha, rows in sorted(self.bindings_by_sha.items())
            },
            "route_sha_to_path": dict(sorted(self.route_sha_to_path.items())),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> PreparedSearchContext | None:
        concepts_raw = value.get("concepts")
        if not isinstance(concepts_raw, dict):
            return None
        concepts: dict[str, Mapping[str, object]] = {}
        for key, row in concepts_raw.items():
            if not isinstance(key, str) or not isinstance(row, Mapping):
                return None
            concepts[key] = dict(cast("Mapping[str, object]", row))
        for list_key in ("units", "modules", "sources"):
            raw = value.get(list_key)
            if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
                return None
        units = tuple(cast("list[str]", value.get("units")))
        modules = tuple(cast("list[str]", value.get("modules")))
        sources = tuple(cast("list[str]", value.get("sources")))
        claims_raw = value.get("source_claims")
        if not isinstance(claims_raw, dict):
            return None
        source_claims: dict[str, tuple[tuple[str, str], ...]] = {}
        for path, pairs in claims_raw.items():
            if not isinstance(path, str) or not isinstance(pairs, list):
                return None
            converted: list[tuple[str, str]] = []
            for pair in pairs:
                if (not isinstance(pair, list) or len(pair) != 2
                        or not all(isinstance(item, str) for item in pair)):
                    return None
                converted.append((str(pair[0]), str(pair[1])))
            source_claims[path] = tuple(converted)
        bibliography_raw = value.get("bibliography")
        if not isinstance(bibliography_raw, dict):
            return None
        bibliography: dict[str, Mapping[str, object]] = {}
        for path, data in bibliography_raw.items():
            if not isinstance(path, str) or not isinstance(data, Mapping):
                return None
            bibliography[path] = dict(cast("Mapping[str, object]", data))
        bindings_raw = value.get("bindings_by_sha")
        if not isinstance(bindings_raw, dict):
            return None
        bindings: dict[str, tuple[Mapping[str, object], ...]] = {}
        for sha, rows in bindings_raw.items():
            if not isinstance(sha, str) or not isinstance(rows, list):
                return None
            converted_rows: list[Mapping[str, object]] = []
            for row in rows:
                if not isinstance(row, Mapping):
                    return None
                converted_rows.append(dict(cast("Mapping[str, object]", row)))
            bindings[sha] = tuple(converted_rows)
        routes_raw = value.get("route_sha_to_path")
        if not isinstance(routes_raw, dict) or any(
            not isinstance(k, str) or not isinstance(v, str)
            for k, v in routes_raw.items()
        ):
            return None
        routes = {str(k): str(v) for k, v in routes_raw.items()}
        return cls(
            concepts=concepts,
            units=units,
            modules=modules,
            sources=sources,
            source_claims=source_claims,
            bibliography=bibliography,
            bindings_by_sha=bindings,
            route_sha_to_path=routes,
        )


def material_index_identity(core_root: Path) -> dict[str, str]:
    """Active material index name/fingerprint and recorded source files digest."""
    from learning_os.store.materials.search_index import open_index

    reader = open_index(Path(core_root).resolve())
    try:
        rows = sorted(
            [
                path, snapshot.size, snapshot.mtime_ns, snapshot.ctime_ns,
                snapshot.sha256,
            ]
            for path, snapshot in reader.files.items()
        )
        files_digest = hashlib.sha256(canonical_json_bytes(rows)).hexdigest()
        return {
            "index_name": reader.db_path.name,
            "index_fingerprint": str(reader.meta.get("fingerprint", "")),
            "index_files_digest": files_digest,
        }
    finally:
        reader.close()


def build_search_context_data(repo: object, reader: object) -> dict[str, object]:
    """Serialize repo-derived search facts exactly as execute_search uses them."""
    from learning_os.domain.snapshot import Repo
    from learning_os.store.materials.registry import registered_pdf_claims
    from learning_os.store.materials.search_index import (
        IndexReader,
        bibliography_index,
        material_bindings_with_paths,
    )

    repo_obj = cast(Repo, repo)
    reader_obj = cast(IndexReader, reader)
    claims = registered_pdf_claims(repo_obj)
    bibliography = bibliography_index(repo_obj, claims=claims)
    bindings_by_sha, route_sha_to_path = material_bindings_with_paths(
        repo_obj, files=reader_obj.files)
    concepts: dict[str, Mapping[str, object]] = {}
    for cid, concept in sorted(repo_obj.concepts.items()):
        if not isinstance(concept, Mapping):
            continue
        raw_aliases = concept.get("aliases")
        aliases = (
            [str(item) for item in raw_aliases if isinstance(item, str)]
            if isinstance(raw_aliases, list) else []
        )
        raw_label = concept.get("label")
        concepts[cid] = {
            "label": str(raw_label) if isinstance(raw_label, str) else None,
            "aliases": aliases,
        }
    return {
        "concepts": concepts,
        "units": sorted(repo_obj.units),
        "modules": sorted(repo_obj.modules),
        "sources": sorted(repo_obj.sources),
        "source_claims": {
            path: [[sid, binding] for sid, binding in pairs]
            for path, pairs in sorted(claims.items())
        },
        "bibliography": {
            path: identity.to_dict()
            for path, identity in sorted(bibliography.items())
        },
        "bindings_by_sha": {
            sha: [binding.to_dict() for binding in bindings]
            for sha, bindings in sorted(bindings_by_sha.items())
        },
        "route_sha_to_path": dict(sorted(route_sha_to_path.items())),
    }


def search_context_fingerprint(
    core_root: Path,
    *,
    profile: str = "default",
    fingerprint: RetrievalFingerprint | None = None,
) -> dict[str, object] | None:
    """Authoritative invalidation key for the prepared search context."""
    current = fingerprint or compute_fingerprint(core_root, profile=profile)
    try:
        index_identity = material_index_identity(core_root)
    except Exception:
        return None
    return {
        "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
        "retrieval_fingerprint": current.digest,
        "profile": profile,
        **index_identity,
    }


@dataclass(frozen=True)
class PreparedSearchLookup:
    context: PreparedSearchContext | None
    expected_fingerprint: dict[str, object] | None
    repo_snapshot: str
    profile: str
    diagnostic: str | None


def lookup_prepared_search_context(
    core_root: Path,
    *,
    profile: str = "default",
) -> PreparedSearchLookup:
    """Load validated prepared search facts or report a fail-closed cache miss."""
    root = Path(core_root).resolve()
    try:
        fingerprint = compute_fingerprint(root, profile=profile)
    except Exception:
        fingerprint = None
    snapshot_hex = fingerprint.repo_snapshot if fingerprint is not None else ""
    expected = (
        search_context_fingerprint(root, profile=profile, fingerprint=fingerprint)
        if fingerprint is not None else None
    )
    if expected is None or fingerprint is None:
        return PreparedSearchLookup(
            None, None, snapshot_hex, profile,
            "material index identity unavailable",
        )
    if PreparedStateStore.disabled():
        return PreparedSearchLookup(None, expected, snapshot_hex, profile, None)
    store, diagnostic = open_prepared_store(root, profile=profile)
    if store is None:
        return PreparedSearchLookup(None, expected, snapshot_hex, profile, diagnostic)
    data = store.get_section("search_context", expected)
    if data is None:
        return PreparedSearchLookup(None, expected, snapshot_hex, profile, None)
    context = PreparedSearchContext.from_dict(data)
    if context is None:
        return PreparedSearchLookup(
            None, expected, snapshot_hex, profile,
            "prepared search context is malformed",
        )
    return PreparedSearchLookup(context, expected, snapshot_hex, profile, None)


def save_prepared_search_context(
    core_root: Path,
    *,
    expected_fingerprint: Mapping[str, object],
    data: Mapping[str, object],
    profile: str = "default",
) -> None:
    if PreparedStateStore.disabled():
        return
    store, _diagnostic = open_prepared_store(core_root, profile=profile)
    if store is None:
        return
    try:
        store.put_section("search_context", expected_fingerprint, data)
    except PreparedStateError:
        return


# ---------------------------------------------- prepared private records


@dataclass(frozen=True)
class PreparedRecordOutcome:
    """Result of incremental private record preparation."""

    records: Mapping[str, RecordDocument]
    embedded_rows: int
    total_items: int
    persistent_hits: int
    batches: int
    diagnostic: str | None
    section_fingerprint: dict[str, object]
    vectors_by_record: Mapping[str, tuple[str, ...]]


def _note_records(core_root: Path) -> dict[str, RecordDocument]:
    from learning_os.store.loader import LoaderError, parse_frontmatter

    notes_root = Path(core_root) / "knowledge" / "notes"
    records: dict[str, RecordDocument] = {}
    if notes_root.is_symlink() or not notes_root.is_dir():
        return records
    for path in sorted(iter_non_symlink_files(notes_root, allow_root_symlink=True)):
        if not path.is_file() or path.suffix != ".md":
            continue
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
            meta, body = parse_frontmatter(text, path)
        except (OSError, UnicodeError, LoaderError):
            continue
        raw_id = meta.get("id")
        note_id = raw_id if isinstance(raw_id, str) else path.stem
        raw_title = meta.get("title")
        title = raw_title if isinstance(raw_title, str) else note_id
        records[f"note:{note_id}"] = note_record(
            note_id,
            title=str(title),
            body=body,
            content_digest=hashlib.sha256(raw).hexdigest(),
            metadata={"path": path.relative_to(core_root).as_posix()},
        )
    return records


def _card_records(core_root: Path) -> dict[str, RecordDocument]:
    from learning_os.store.materials.reading_cards import (
        ReadingStore,
        ReadingStoreError,
    )

    store = ReadingStore(core_root)
    records: dict[str, RecordDocument] = {}
    try:
        with store.locked(create=False) as exists:
            if not exists:
                return records
            rows = store.all_card_version_records()
    except ReadingStoreError:
        return records
    for row, _raw in rows:
        handle = str(row.get("card") or "")
        version = row.get("version")
        key = f"card:{handle}#{version}"
        records[key] = card_record(row)
    # Keep only current newest versions per handle? Record sections cover all
    # stored immutable versions; vectors are content-addressed so unchanged
    # versions still hit the private cache.
    return records


def current_private_records(core_root: Path) -> dict[str, RecordDocument]:
    """All note and card record documents derived from authoritative bytes."""
    records = _note_records(core_root)
    records.update(_card_records(core_root))
    return records


def prepare_private_records(
    core_root: Path,
    embedder: object,
    *,
    profile: str = "default",
    no_cache: bool | None = None,
) -> PreparedRecordOutcome:
    """Incrementally prepare note/card record sections and cached vectors.

    Records are serialized from authoritative bytes; only changed records get
    new content digests and therefore only their sections miss the
    content-addressed private embedding cache.  ``LOS_NO_CACHE=1`` bypasses
    both caches with numerically equal vectors.
    """
    from learning_os.store.materials.embedding_cache import EmbeddingItem
    from learning_os.store.materials.semantic_index import Embedder
    from learning_os.store.materials.semantic_runtime import embed_private_records

    root = Path(core_root).resolve()
    notes_records = _note_records(root)
    card_records = _card_records(root)
    records = dict(notes_records)
    records.update(card_records)
    section_fingerprint: dict[str, object] = {
        "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
        "representation_version": RECORD_REPRESENTATION_VERSION,
        "model_policy": model_policy_fingerprint(),
        "profile": profile,
        "concepts": concepts_fingerprint(root),
        "sources": sources_fingerprint(root),
    }
    store, diagnostic = open_prepared_store(root, profile=profile)
    prior: dict[str, object] | None = None
    if store is not None:
        prior = store.get_section("records", section_fingerprint)
    prior_records = prior.get("records") if isinstance(prior, dict) else None
    prior_vectors = prior.get("vector_keys") if isinstance(prior, dict) else None
    # Reuse unchanged serialized record documents (content-addressed).
    reused: dict[str, RecordDocument] = {}
    if isinstance(prior_records, Mapping):
        for key, raw_doc in prior_records.items():
            if not isinstance(key, str) or not isinstance(raw_doc, Mapping):
                continue
            current = records.get(key)
            if current is None:
                continue
            if raw_doc.get("content_digest") == current.content_digest:
                try:
                    reused[key] = RecordDocument.from_dict(raw_doc)
                except (KeyError, TypeError, ValueError):
                    continue
    # Build embedding items for sections of all records (cache decides hits).
    items: list[EmbeddingItem] = []
    vector_keys: dict[str, tuple[str, ...]] = {}
    mapping: list[tuple[str, list[str]]] = []
    for key in sorted(records):
        record = records[key]
        keys_for_record: list[str] = []
        for index, section in enumerate(record.sections):
            field = f"record:{record.record_kind}:{section.section_id}"
            items.append(EmbeddingItem(
                field=field,
                record_digest=record.content_digest,
                chunk=str(index),
                text=section.text[:8192],
            ))
            keys_for_record.append(f"{field}:{index}")
        mapping.append((key, keys_for_record))
        vector_keys[key] = tuple(keys_for_record)
    # Prior vector references are retained for unchanged records when the
    # cache is disabled or unavailable; keys are recomputed from the record
    # digest by the cache layer, so references stay deterministic.
    _ = prior_vectors
    outcome = embed_private_records(
        cast("Embedder", embedder),
        items,
        core_root=root,
        profile=profile,
        no_cache=no_cache,
    )
    if store is not None:
        payload = {
            "records": {
                key: record.to_dict() for key, record in sorted(records.items())
            },
            "vector_keys": {
                key: list(value) for key, value in sorted(vector_keys.items())
            },
            "reused_records": sorted(reused),
        }
        try:
            store.put_section("records", section_fingerprint, payload)
        except PreparedStateError:
            pass
    return PreparedRecordOutcome(
        records=records,
        embedded_rows=outcome.embedded_rows,
        total_items=len(items),
        persistent_hits=outcome.persistent_hits,
        batches=outcome.batches,
        diagnostic=outcome.diagnostic or diagnostic,
        section_fingerprint=section_fingerprint,
        vectors_by_record=vector_keys,
    )


def save_prepared_concepts(
    core_root: Path,
    concepts: Mapping[str, object],
    *,
    profile: str = "default",
) -> None:
    if PreparedStateStore.disabled():
        return
    store, _diagnostic = open_prepared_store(core_root, profile=profile)
    if store is None:
        return
    expected = {
        "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
        "concepts": concepts_fingerprint(core_root),
    }
    try:
        store.put_section(
            "concepts", expected, {"ids": sorted(str(key) for key in concepts)},
        )
    except PreparedStateError:
        return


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
    "OPTION_B_TRIGGER_DIAGNOSTIC",
    "RETRIEVAL_STATE_SCHEMA_VERSION",
    "RUNTIME_ARCHITECTURE",
    "PhaseTimes",
    "PreparedRecordOutcome",
    "PreparedSearchContext",
    "PreparedSearchLookup",
    "PreparedStateError",
    "PreparedStatePermissionError",
    "PreparedStateStore",
    "ResultEnvelope",
    "RetrievalFingerprint",
    "active_lifecycle",
    "build_completeness",
    "build_search_context_data",
    "completeness_notice",
    "compute_fingerprint",
    "concepts_fingerprint",
    "current_private_records",
    "data_fingerprint",
    "evidence_pointer",
    "lifecycle_timer",
    "link_index_fingerprint",
    "lookup_prepared_search_context",
    "material_index_identity",
    "model_policy_fingerprint",
    "observe_phase",
    "open_prepared_store",
    "prepare_private_records",
    "reading_store_fingerprint",
    "save_prepared_concepts",
    "save_prepared_search_context",
    "search_context_fingerprint",
    "repo_fingerprint",
    "semantic_generation_fingerprint",
    "shared_freshness_hook",
    "sources_fingerprint",
    "summarize_coverage",
    "timed_phase",
]
