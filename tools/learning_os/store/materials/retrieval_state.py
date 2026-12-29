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
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

from learning_os.store import digests
from learning_os.store.contracts.write_scopes import (
    WriteScopeError,
    guard_tool_output_path,
)
from learning_os.store.fingerprint import (
    canonical_fingerprint,
    data_roots_fingerprint,
)
from learning_os.store.fs import iter_non_symlink_files, sync_directory
from learning_os.store.layout import PathBoundaryError, read_bytes_inside
from learning_os.store.materials import semantic_model as semantic_model
from learning_os.store.materials.embedding_cache import (
    MAX_CHARS,
    CanonicalEmbeddingItem,
    CanonicalInputProvenance,
    EmbeddingCachePermissionError,
    EmbeddingIdentity,
    EmbeddingItem,
    authorization_scope,
    default_identity,
    validate_identity,
)
from learning_os.store.materials.record_sections import (
    RECORD_REPRESENTATION_VERSION,
    RecordDocument,
    card_record,
    note_record,
)
from learning_os.store.materials.retrieval_contract import (
    LIFECYCLE_PHASES,
    PhaseTimes,
    PreparedSearchContext,
    active_lifecycle,
    build_completeness,
    completeness_notice,
    lifecycle_timer,
    observe_phase,
    summarize_coverage,
    timed_phase,
)
from learning_os.store.private_journal import canonical_json_bytes

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    from learning_os.store.material_observations import LiveMaterialObservations
    from learning_os.store.materials.search_index import IndexReader

RETRIEVAL_STATE_SCHEMA_VERSION = 1
SECTION_SCHEMA_VERSION = 3
SEARCH_CONTEXT_BUILDER_VERSION = 2
MAX_PREPARED_STATE_BYTES = 8 * 1024 * 1024
MAX_PREPARED_SECTIONS = 64
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_UNSET = object()
_CARD_HANDLE_RE = re.compile(r"^card-[0-9a-f]{16}-p[1-9][0-9]*-[1-9][0-9]*$")
_ENTRY_RE = re.compile(r"^rd-[0-9a-f]{16}$")
_SETTLEMENT_KEY_RE = re.compile(
    r"^card-[0-9a-f]{16}-p[1-9][0-9]*-[1-9][0-9]*#[1-9][0-9]*$"
)

#: I-3 profile-first runtime decision: Option A (in-process request path with
#: content-addressed vector cache + owner-only prepared state + lazy E5
#: session) is the default; no persistent retrieval daemon is built.
RUNTIME_ARCHITECTURE = "option-a-prepared-state"
OPTION_B_TRIGGER_DIAGNOSTIC: str | None = (
    "Use the matched study lifecycle, including record ranking and initialization, "
    "to evaluate persistent service costs. No service is required for correctness."
)
PREPARED_STATE_ENV = "LOS_PREPARED_STATE_ROOT"
PREPARED_STATE_DISABLE_ENV = "LOS_NO_PREPARED_STATE"

#: Shared bounded-window limits.  Existing search_index constants remain the
#: enforcement owners; these mirror them for the shared result model.
DEFAULT_RESULT_LIMIT = 10
MAX_RESULT_LIMIT = 50
MAX_CONTINUATION_OFFSET = 200
DEFAULT_RETRIEVAL_TIMEOUT_SECONDS = 30.0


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


def repo_fingerprint(
    core_root: Path,
    *,
    visit: Callable[[Path], object] | None = None,
    observed_files: dict[str, tuple[str, str]] | None = None,
    observed_dirs: set[str] | None = None,
) -> str:
    """Fingerprint authored inputs, pinning dependencies during the same walk."""
    return canonical_fingerprint(
        Path(core_root).resolve(),
        visit=visit,
        observed_files=observed_files,
        observed_dirs=observed_dirs,
    )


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


def _store_fingerprint(store_root: Path, subtrees: Sequence[str]) -> str:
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
    for subtree in subtrees:
        base = root / subtree
        try:
            bst = os.lstat(base)
        except OSError:
            continue
        if stat.S_ISLNK(bst.st_mode):
            hasher.update(f"{subtree}:symlink\0".encode())
            continue
        if not stat.S_ISDIR(bst.st_mode):
            continue
        base_str = os.fspath(base)
        prefix_len = len(base_str) + 1
        rel_files: list[tuple[str, str]] = []
        stack: list[str] = [base_str]
        while stack:
            dirpath = stack.pop()
            try:
                with os.scandir(dirpath) as scan:
                    for entry in scan:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                rel_files.append((entry.path[prefix_len:].replace(os.sep, "/"), entry.path))
                        except OSError:
                            continue
            except OSError:
                continue
        rel_files.sort(key=lambda item: item[0])
        for relative, full_path in rel_files:
            try:
                with open(full_path, "rb") as fh:
                    data = fh.read()
            except OSError:
                hasher.update(f"{subtree}/{relative}:unreadable\0".encode())
                continue
            hasher.update(f"{subtree}/{relative}".encode())
            hasher.update(b"\0")
            hasher.update(hashlib.sha256(data).digest())
    return hasher.hexdigest()


def reading_store_fingerprint(store_root: Path) -> str:
    """Content digest over authoritative private reading-store records.

    Hashes the exact stored bytes of cards, pending/settled entries, session
    records and settlement logs; never mtime alone.  An absent store hashes
    the stable ``absent`` marker rather than failing.
    """
    return _store_fingerprint(
        store_root, ("cards", "pending", "settled", "sessions", "log")
    )


def card_membership_fingerprint(store_root: Path) -> str:
    """Content digest over the card/settlement records only.

    The prepared reading index depends on stored card versions and settled
    entries, never on session heartbeats or log churn; using this narrower
    dependency keeps session/log writes from invalidating prepared card reads.
    """
    return _store_fingerprint(store_root, ("cards", "settled"))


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
    include_reading: bool = True,
    observed_repo_snapshot: str | None = None,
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
        repo_snapshot=observed_repo_snapshot if observed_repo_snapshot is not None else repo_fingerprint(root),
        reading_store=reading_store_fingerprint(reading_root) if include_reading else "",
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


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _valid_concepts_payload(data: Mapping[str, object]) -> bool:
    if set(data) != {"ids"}:
        return False
    ids = data.get("ids")
    if not isinstance(ids, list) or any(not isinstance(item, str) for item in ids):
        return False
    if ids != sorted(set(ids)):
        return False
    return True


def _valid_search_context_payload(data: Mapping[str, object]) -> bool:
    return PreparedSearchContext.from_dict(data) is not None


def _valid_reading_index_payload(data: Mapping[str, object]) -> bool:
    if data.get("schema") != 1:
        return False
    if set(data) != {"schema", "cards", "candidate_cards", "settlements"}:
        return False
    cards = data.get("cards")
    if not isinstance(cards, list) or len(cards) > 200_000:
        return False
    seen: set[tuple[str, str, int]] = set()
    newest: dict[tuple[str, str], tuple[int, str]] = {}
    previous_key: tuple[str, str, int] | None = None
    for raw in cards:
        if not isinstance(raw, Mapping):
            return False
        if set(raw) != {
            "card", "version", "digest", "start", "end", "range_dir",
            "material", "file", "record_sha256",
        }:
            return False
        card = raw.get("card")
        version = raw.get("version")
        digest = raw.get("digest")
        start = raw.get("start")
        end = raw.get("end")
        range_dir = raw.get("range_dir")
        material = raw.get("material")
        file_name = raw.get("file")
        record_sha = raw.get("record_sha256")
        if not isinstance(card, str) or _CARD_HANDLE_RE.fullmatch(card) is None:
            return False
        if not _is_int(version) or cast(int, version) < 1:
            return False
        if not _is_hex64(digest):
            return False
        if not _is_int(start) or not _is_int(end):
            return False
        start_i, end_i, version_i = cast(int, start), cast(int, end), cast(int, version)
        if start_i < 1 or end_i < start_i:
            return False
        if not isinstance(material, str) or not isinstance(range_dir, str):
            return False
        if range_dir != f"p{start_i}-{end_i}":
            return False
        if not _is_hex64(record_sha):
            return False
        if card != f"card-{cast(str, digest)[:16]}-p{start_i}-{end_i}":
            return False
        expected_file = f"cards/{digest}/{range_dir}/v{version_i}.json"
        if file_name != expected_file:
            return False
        key = (cast(str, digest), range_dir, version_i)
        if key in seen:
            return False
        seen.add(key)
        if previous_key is not None and key < previous_key:
            return False
        previous_key = key
        newest_key = (cast(str, digest), range_dir)
        previous = newest.get(newest_key)
        if previous is None or version_i > previous[0]:
            newest[newest_key] = (version_i, card)
    raw_candidates = data.get("candidate_cards")
    if not isinstance(raw_candidates, list) or any(
        not isinstance(item, str) for item in raw_candidates
    ):
        return False
    expected_candidates = sorted({card for _version, card in newest.values()})
    if raw_candidates != expected_candidates:
        return False
    settlements = data.get("settlements")
    if not isinstance(settlements, Mapping):
        return False
    for key, value in settlements.items():
        if not isinstance(key, str) or _SETTLEMENT_KEY_RE.fullmatch(key) is None:
            return False
        if not isinstance(value, str) or _ENTRY_RE.fullmatch(value) is None:
            return False
    return True


def _valid_records_payload(data: Mapping[str, object]) -> bool:
    """Prose-free private record preparation metadata (no section text)."""
    allowed = {"schema_version", "record_membership", "vector_keys", "reused_records"}
    if set(data) != allowed:
        return False
    if data.get("schema_version") != 2:
        return False
    membership = data.get("record_membership")
    if not isinstance(membership, Mapping) or len(membership) > 200_000:
        return False
    required_keys = {
        "record_kind", "record_id", "version", "content_digest", "section_ids",
        "fields", "material", "page", "source_digest",
    }
    for key, row in membership.items():
        if not isinstance(key, str) or not isinstance(row, Mapping):
            return False
        if set(row) != required_keys:
            return False
        if row.get("record_kind") not in ("card", "note"):
            return False
        if not isinstance(row.get("record_id"), str) or not row["record_id"]:
            return False
        if row.get("version") is not None and not _is_int(row.get("version")):
            return False
        if not _is_hex64(row.get("content_digest")):
            return False
        section_ids = row.get("section_ids")
        if not isinstance(section_ids, list) or any(
            not isinstance(item, str) for item in section_ids
        ):
            return False
        fields = row.get("fields")
        if not isinstance(fields, list) or any(
            not isinstance(item, str) for item in fields
        ):
            return False
        if row.get("material") is not None and not isinstance(row.get("material"), str):
            return False
        if row.get("page") is not None and not _is_int(row.get("page")):
            return False
        if row.get("source_digest") is not None and not _is_hex64(row.get("source_digest")):
            return False
    vectors = data.get("vector_keys")
    if not isinstance(vectors, Mapping) or len(vectors) > 200_000:
        return False
    for key, keys in vectors.items():
        if not isinstance(key, str) or not isinstance(keys, list):
            return False
        if any(not _is_hex64(item) for item in keys):
            return False
    reused = data.get("reused_records")
    if not isinstance(reused, list) or any(
        not isinstance(item, str) for item in reused
    ):
        return False
    return True


_SECTION_VALIDATORS: Mapping[str, Callable[[Mapping[str, object]], bool]] = {
    "search_context": _valid_search_context_payload,
    "reading_index": _valid_reading_index_payload,
    "records": _valid_records_payload,
    "records_memory": _valid_records_payload,
    "records_canonical": _valid_records_payload,
    "concepts": _valid_concepts_payload,
}


def _section_digest(
    name: str,
    fingerprint: Mapping[str, object],
    data: Mapping[str, object],
) -> str:
    return hashlib.sha256(canonical_json_bytes({
        "name": name,
        "fingerprint": dict(fingerprint),
        "data": dict(data),
    })).hexdigest()


def _valid_section_envelope(
    name: object, section: object,
) -> bool:
    if not isinstance(name, str) or not isinstance(section, Mapping):
        return False
    if set(section) != {"schema_version", "fingerprint", "data_digest", "data"}:
        return False
    if section.get("schema_version") != SECTION_SCHEMA_VERSION:
        return False
    fingerprint = section.get("fingerprint")
    data = section.get("data")
    digest = section.get("data_digest")
    if not isinstance(fingerprint, Mapping) or not isinstance(data, Mapping):
        return False
    if not isinstance(digest, str) or not _is_hex64(digest):
        return False
    return _section_digest(name, fingerprint, data) == digest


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
            {"store_root": str(self.store_root), "profile": profile,
             "authorization": authorization_scope()},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        self.partition = (
            self.base_root / hashlib.sha256(partition_payload).hexdigest()
        )
        self.state_path = self.partition / "state.json"
        self.lock_path = self.partition / "state.lock"
        self._locked = False

    def section_path(self, name: str) -> Path:
        """Atomic per-section file path (``section-<name>.json``)."""
        if not isinstance(name, str) or name not in _SECTION_VALIDATORS:
            raise PreparedStateError(f"unknown prepared-state section: {name!r}")
        return self.partition / f"section-{name}.json"

    @staticmethod
    def disabled() -> bool:
        return (os.environ.get(PREPARED_STATE_DISABLE_ENV) == "1"
                or os.environ.get("LOS_NO_CACHE") == "1")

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
            if status.st_uid != os.getuid() or status.st_nlink != 1:
                raise PreparedStatePermissionError("prepared state lock is not owned solely by this user")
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

    def _read_bounded_json(self, path: Path) -> dict[str, object] | None:
        try:
            status = os.lstat(path)
        except (FileNotFoundError, OSError):
            return None
        if stat.S_ISLNK(status.st_mode) or not stat.S_ISREG(status.st_mode):
            return None
        if status.st_uid != os.getuid() or status.st_nlink != 1:
            return None
        if stat.S_IMODE(status.st_mode) & 0o077:
            return None
        if status.st_size > MAX_PREPARED_STATE_BYTES:
            return None
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        chunks: list[bytes] = []
        total = 0
        try:
            while True:
                chunk = os.read(descriptor, min(65536, MAX_PREPARED_STATE_BYTES + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_PREPARED_STATE_BYTES:
                    return None
                chunks.append(chunk)
        except OSError:
            return None
        finally:
            os.close(descriptor)
        try:
            parsed = json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeError, ValueError):
            return None
        if not isinstance(parsed, dict):
            return None
        return cast("dict[str, object]", parsed)

    def load_section_envelope(self, name: str) -> dict[str, object] | None:
        """Read and validate one per-section file without touching sibling sections."""
        if self.disabled():
            return None
        if not isinstance(name, str) or name not in _SECTION_VALIDATORS:
            return None
        try:
            self._prepare()
        except PreparedStatePermissionError:
            return None
        parsed = self._read_bounded_json(self.section_path(name))
        if parsed is None:
            return None
        if set(parsed) != {"schema_version", "profile", "store_root", "section", "envelope"}:
            return None
        if parsed.get("schema_version") != RETRIEVAL_STATE_SCHEMA_VERSION:
            return None
        if parsed.get("profile") != self.profile:
            return None
        if parsed.get("store_root") != str(self.store_root):
            return None
        if parsed.get("section") != name:
            return None
        envelope = parsed.get("envelope")
        if not _valid_section_envelope(name, envelope):
            return None
        return cast("dict[str, object]", envelope)

    def _write_section_locked(self, name: str, envelope: Mapping[str, object]) -> None:
        payload: dict[str, object] = {
            "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
            "profile": self.profile,
            "store_root": str(self.store_root),
            "section": name,
            "envelope": dict(envelope),
        }
        data = canonical_json_bytes(payload)
        if len(data) > MAX_PREPARED_STATE_BYTES:
            raise PreparedStateError(
                f"prepared state section {name!r} is {len(data)} bytes (maximum is "
                f"{MAX_PREPARED_STATE_BYTES})"
            )
        target = self.section_path(name)
        temp_name = f".section-{name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            safe_temp = guard_tool_output_path(self.partition / temp_name)
            safe_target = guard_tool_output_path(target)
        except WriteScopeError as exc:
            raise PreparedStatePermissionError(
                f"prepared state target is outside the tool boundary: {exc}"
            ) from exc
        with contextlib.suppress(FileNotFoundError):
            safe_temp.unlink()
        for pattern in (f".section-{name}.*.tmp", ".state.*.tmp"):
            for stale in self.partition.glob(pattern):
                if stale != safe_temp:
                    with contextlib.suppress(OSError):
                        stale.unlink()
        try:
            try:
                descriptor = os.open(
                    safe_temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
                )
                try:
                    view = memoryview(data)
                    while view:
                        written = os.write(descriptor, view)
                        if written <= 0:
                            raise OSError("short write to prepared state temp file")
                        view = view[written:]
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                os.replace(safe_temp, safe_target)
                sync_directory(self.partition)
            except OSError as exc:
                raise PreparedStateError(
                    f"prepared state cannot be written: {exc}"
                ) from exc
        finally:
            with contextlib.suppress(FileNotFoundError):
                safe_temp.unlink()

    def load(self) -> dict[str, object] | None:
        """Read all present per-section files; any corrupt/invalid section fails closed."""
        if self.disabled():
            return None
        try:
            self._prepare()
        except PreparedStatePermissionError:
            return None
        sections: dict[str, object] = {}
        for name in sorted(_SECTION_VALIDATORS):
            path = self.section_path(name)
            try:
                os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError:
                return None
            envelope = self.load_section_envelope(name)
            if envelope is None:
                return None
            sections[name] = envelope
        if not sections:
            return None
        return {
            "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
            "profile": self.profile,
            "store_root": str(self.store_root),
            "sections": sections,
        }

    def save(self, state: Mapping[str, object]) -> None:
        """Atomic per-section write for all sections supplied in *state*."""
        if self.disabled():
            return
        raw_sections = state.get("sections")
        sections = dict(cast("Mapping[str, object]", raw_sections)) if isinstance(
            raw_sections, Mapping
        ) else {}
        if len(sections) > MAX_PREPARED_SECTIONS:
            raise PreparedStateError("prepared state has too many sections")
        for name, envelope in sections.items():
            if not isinstance(name, str) or name not in _SECTION_VALIDATORS:
                raise PreparedStateError(f"unknown prepared-state section: {name!r}")
            if not isinstance(envelope, Mapping) or not _valid_section_envelope(name, envelope):
                raise PreparedStateError(f"invalid envelope for prepared-state section {name!r}")
        if self._locked:
            for name, envelope in sorted(sections.items()):
                self._write_section_locked(name, cast("Mapping[str, object]", envelope))
            return
        with self.lock():
            for name, envelope in sorted(sections.items()):
                self._write_section_locked(name, cast("Mapping[str, object]", envelope))

    def get_section_with_digest(
        self,
        name: str,
        fingerprint: Mapping[str, object] | str,
    ) -> tuple[dict[str, object] | None, str | None]:
        """Return ``(validated_data_or_None, current_on_disk_data_digest_or_None)``."""
        section = self.load_section_envelope(name)
        if section is None:
            return None, None
        raw_digest = section.get("data_digest")
        current_digest = raw_digest if isinstance(raw_digest, str) else None
        expected = (
            fingerprint
            if isinstance(fingerprint, Mapping)
            else {"digest": fingerprint}
        )
        if section.get("fingerprint") != dict(expected):
            return None, current_digest
        data = section.get("data")
        if not isinstance(data, dict):
            return None, current_digest
        validator = _SECTION_VALIDATORS.get(name)
        if validator is None or not validator(data):
            return None, current_digest
        return cast("dict[str, object]", data), current_digest

    def get_section(
        self,
        name: str,
        fingerprint: Mapping[str, object] | str,
    ) -> dict[str, object] | None:
        data, _digest = self.get_section_with_digest(name, fingerprint)
        return data

    def put_section(
        self,
        name: str,
        fingerprint: Mapping[str, object] | str,
        data: Mapping[str, object],
        *,
        expected_parent_digest: object = _UNSET,
    ) -> bool:
        """Atomically publish one section, optionally enforcing I4 parent-digest CAS.

        When ``expected_parent_digest`` is supplied (``str | None``), publication
        verifies under the partition lock that the current on-disk section's
        ``data_digest`` still equals ``expected_parent_digest``.  If another
        writer advanced the section concurrently, this write transitions
        ``Staged -> Discarded`` and returns ``False`` without overwriting disk.
        """
        if self.disabled():
            return False
        expected = (
            fingerprint
            if isinstance(fingerprint, Mapping)
            else {"digest": fingerprint}
        )
        if not isinstance(name, str) or name not in _SECTION_VALIDATORS:
            raise PreparedStateError(f"unknown prepared-state section: {name!r}")
        payload = dict(data)
        validator = _SECTION_VALIDATORS[name]
        if not validator(payload):
            raise PreparedStateError(
                f"prepared-state section {name!r} violates its payload contract"
            )
        envelope = {
            "schema_version": SECTION_SCHEMA_VERSION,
            "fingerprint": dict(expected),
            "data_digest": _section_digest(name, expected, payload),
            "data": payload,
        }
        with self.lock():
            if expected_parent_digest is not _UNSET:
                current = self.load_section_envelope(name)
                actual_digest = (
                    current.get("data_digest")
                    if isinstance(current, dict) and isinstance(current.get("data_digest"), str)
                    else None
                )
                if actual_digest != expected_parent_digest:
                    return False
            self._write_section_locked(name, envelope)
            return True

    def update_section(
        self,
        name: str,
        fingerprint: Mapping[str, object] | str,
        updater: Callable[
            [dict[str, object] | None], dict[str, object] | None
        ],
    ) -> None:
        """Read-modify-write one per-section file under the partition lock."""
        if self.disabled():
            return
        if not isinstance(name, str) or name not in _SECTION_VALIDATORS:
            raise PreparedStateError(f"unknown prepared-state section: {name!r}")
        expected = (
            fingerprint
            if isinstance(fingerprint, Mapping)
            else {"digest": fingerprint}
        )
        with self.lock():
            current = self.load_section_envelope(name)
            prior_data: dict[str, object] | None = None
            if (
                isinstance(current, dict)
                and current.get("fingerprint") == dict(expected)
                and isinstance(current.get("data"), dict)
            ):
                candidate = cast("dict[str, object]", current["data"])
                if _SECTION_VALIDATORS[name](candidate):
                    prior_data = candidate
            updated = updater(prior_data)
            if updated is None:
                return
            payload = dict(updated)
            if not _SECTION_VALIDATORS[name](payload):
                raise PreparedStateError(
                    f"prepared-state section {name!r} violates its payload contract"
                )
            envelope = {
                "schema_version": SECTION_SCHEMA_VERSION,
                "fingerprint": dict(expected),
                "data_digest": _section_digest(name, expected, payload),
                "data": payload,
            }
            self._write_section_locked(name, envelope)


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


def material_index_identity(core_root: Path, *, reader: IndexReader | None = None) -> dict[str, str]:
    """Active material index name/fingerprint and recorded source files digest."""
    from learning_os.store.materials.search_index import open_index

    owned = reader is None
    if reader is None:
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
        if owned:
            reader.close()


def build_search_context_data(
    repo: object, reader: object, *, observations: LiveMaterialObservations | None = None,
) -> dict[str, object]:
    """Serialize repo-derived search facts exactly as execute_search uses them."""
    from learning_os.domain.snapshot import Repo
    from learning_os.store.material_observations import LiveMaterialObservations
    from learning_os.store.materials.registry import registered_pdf_claims
    from learning_os.store.materials.search_index import (
        IndexReader,
        bibliography_index,
        material_bindings_with_paths,
    )

    repo_obj = cast(Repo, repo)
    reader_obj = cast(IndexReader, reader)
    pins = observations or LiveMaterialObservations(repo_obj.root)
    claims = registered_pdf_claims(repo_obj, observe_path=pins.observe_binding)
    bibliography = bibliography_index(repo_obj, claims=claims)
    bindings_by_sha, route_sha_to_path = material_bindings_with_paths(
        repo_obj, files=reader_obj.files, observations=pins)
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
        "binding_entries": pins.binding_entries(),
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
        "book_sources": {
            sid: {
                "type": "book",
                "title": str(data.get("title") or ""),
                "authors": [
                    str(a) for a in (data.get("authors") or [])
                    if isinstance(a, str)
                ] if isinstance(data.get("authors"), list) else [],
            }
            for sid, src in sorted(repo_obj.sources.items())
            if isinstance((data := getattr(src, "data", src)), Mapping)
            and data.get("type") == "book"
            and isinstance(data.get("title"), str)
            and data.get("title")
        },
        "source_materials": {
            sid: (
                str(raw_mat)
                if isinstance(
                    (raw_mat := (data.get("material") if isinstance(data, Mapping) else None)),
                    str,
                )
                and raw_mat.strip()
                else None
            )
            for sid, src in sorted(repo_obj.sources.items())
            for data in (getattr(src, "data", src),)
        },
    }


def _safe_readlink(path: Path) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return "<unreadable>"


def _algebraic_file_sha256(root: Path, path: Path) -> str:
    try:
        return digests.file_sha256(root, path, lambda: (read_bytes_inside(root, path),))
    except (OSError, PathBoundaryError):
        return "<unreadable>"


def _walk_algebraic_dir(
    root: Path,
    directory: Path,
    rel_prefix: str,
    *,
    exclude_basenames: frozenset[str],
    exclude_rel_paths: frozenset[str] = frozenset(),
) -> list[list[object]]:
    collected: list[list[object]] = []
    try:
        with os.scandir(directory) as it:
            entries = sorted(it, key=lambda item: item.name)
    except OSError:
        return [[rel_prefix, "unreadable"]]
    for entry in entries:
        if entry.name in exclude_basenames:
            continue
        sub_rel = f"{rel_prefix}/{entry.name}"
        if sub_rel in exclude_rel_paths:
            continue
        sub_path = directory / entry.name
        try:
            if entry.is_symlink():
                collected.append([sub_rel, "symlink", _safe_readlink(sub_path)])
            elif entry.is_dir(follow_symlinks=False):
                children = _walk_algebraic_dir(
                    root,
                    sub_path,
                    sub_rel,
                    exclude_basenames=exclude_basenames,
                    exclude_rel_paths=exclude_rel_paths,
                )
                if children:
                    collected.extend(children)
                else:
                    collected.append([sub_rel, "empty-dir"])
            elif entry.is_file(follow_symlinks=False):
                collected.append([sub_rel, "file", _algebraic_file_sha256(root, sub_path)])
            else:
                collected.append([sub_rel, "other"])
        except OSError:
            collected.append([sub_rel, "unreadable"])
    return collected


def _walk_algebraic_roots(
    root: Path,
    rel_paths: Sequence[str],
    *,
    exclude_basenames: frozenset[str] = frozenset(),
    exclude_rel_paths: frozenset[str] = frozenset(),
) -> list[list[object]]:
    """Explicit dependency-tree digest input with absent/empty-dir/symlink sentinels."""
    rows: list[list[object]] = []
    for rel in rel_paths:
        target = root / rel
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            rows.append([rel, "absent"])
            continue
        except OSError:
            rows.append([rel, "unreadable"])
            continue
        if stat.S_ISLNK(st.st_mode):
            rows.append([rel, "symlink", _safe_readlink(target)])
        elif stat.S_ISREG(st.st_mode):
            rows.append([rel, "file", _algebraic_file_sha256(root, target)])
        elif stat.S_ISDIR(st.st_mode):
            children = _walk_algebraic_dir(
                root,
                target,
                rel,
                exclude_basenames=exclude_basenames,
                exclude_rel_paths=exclude_rel_paths,
            )
            if children:
                rows.extend(children)
            else:
                rows.append([rel, "empty-dir"])
        else:
            rows.append([rel, "other"])
    return rows


def _algebraic_rows_from_observed(
    root: Path,
    rel_paths: Sequence[str],
    observed_files: Mapping[str, tuple[str, str]],
    observed_dirs: AbstractSet[str],
    *,
    exclude_basenames: frozenset[str] = frozenset(),
    exclude_rel_paths: frozenset[str] = frozenset(),
) -> list[list[object]]:
    """Reconstruct exact ``_walk_algebraic_roots`` rows from a single-pass repo walk.

    Produces byte-identical output to ``_walk_algebraic_roots`` without re-walking
    or re-hashing canonical files that ``repo_fingerprint`` already read.
    """
    # Pre-index observed children per parent directory for O(1) tree traversal.
    dir_children_dirs: dict[str, list[str]] = {}
    dir_children_files: dict[str, list[tuple[str, str, str]]] = {}
    for d in observed_dirs:
        parent, sep, name = d.rpartition("/")
        if sep:
            dir_children_dirs.setdefault(parent, []).append(name)
    for rel_f, (kind, val) in observed_files.items():
        parent, sep, name = rel_f.rpartition("/")
        if sep:
            dir_children_files.setdefault(parent, []).append((name, kind, val))

    def _emit_dir(rel_prefix: str) -> list[list[object]]:
        names: dict[str, tuple[str, str]] = {}
        for dname in dir_children_dirs.get(rel_prefix, ()):
            names[dname] = ("dir", "")
        for fname, kind, val in dir_children_files.get(rel_prefix, ()):
            names[fname] = (kind, val)
        collected: list[list[object]] = []
        for name in sorted(names):
            if name in exclude_basenames:
                continue
            sub_rel = f"{rel_prefix}/{name}"
            if sub_rel in exclude_rel_paths:
                continue
            kind, val = names[name]
            if kind == "dir":
                children = _emit_dir(sub_rel)
                if children:
                    collected.extend(children)
                else:
                    collected.append([sub_rel, "empty-dir"])
            elif kind == "file":
                collected.append([sub_rel, "file", val])
            elif kind == "symlink":
                collected.append([sub_rel, "symlink", val])
            else:
                collected.append([sub_rel, "unreadable"])
        return collected

    rows: list[list[object]] = []
    for rel in rel_paths:
        if rel in observed_files:
            kind, val = observed_files[rel]
            if kind == "file":
                rows.append([rel, "file", val])
            elif kind == "symlink":
                rows.append([rel, "symlink", val])
            else:
                rows.append([rel, "unreadable"])
        elif rel in observed_dirs:
            children = _emit_dir(rel)
            if children:
                rows.extend(children)
            else:
                rows.append([rel, "empty-dir"])
        else:
            # Absent or non-regular sentinel: confirm with one lstat (fallback if unexpected).
            target = root / rel
            try:
                st = os.lstat(target)
            except FileNotFoundError:
                rows.append([rel, "absent"])
            except OSError:
                rows.append([rel, "unreadable"])
            else:
                if stat.S_ISLNK(st.st_mode):
                    rows.append([rel, "symlink", _safe_readlink(target)])
                else:
                    rows.extend(
                        _walk_algebraic_roots(
                            root,
                            (rel,),
                            exclude_basenames=exclude_basenames,
                            exclude_rel_paths=exclude_rel_paths,
                        )
                    )
    return rows


def search_context_inputs_fingerprint(
    core_root: Path,
    *,
    profile: str = "default",
    reader: IndexReader | None = None,
    observed_repo_files: tuple[Mapping[str, tuple[str, str]], AbstractSet[str]] | None = None,
) -> dict[str, object] | None:
    """Algebraic dependency fingerprint for ``PreparedSearchContext``.

    Explicitly models every input root and conditional root read by
    ``build_search_context_data()`` with absent/empty-dir/symlink sentinels,
    plus ``material_index_identity`` and builder/policy/schema versions.
    Unrelated canonical files (notes, summaries, approved dossiers
    ``material-synthesis.yaml``, workspaces, records), semantic-index files,
    link-index files, and private reading-store churn are excluded so they
    never trigger unnecessary ``load_repo()`` invalidations.
    """
    root = Path(core_root).resolve()
    try:
        index_identity = material_index_identity(root, reader=reader)
    except Exception:
        return None
    if observed_repo_files is not None:
        obs_files, obs_dirs = observed_repo_files
        concepts_inputs = _algebraic_rows_from_observed(
            root, ("knowledge/concepts.yaml", "knowledge/concepts"), obs_files, obs_dirs,
        )
        sources_inputs = (
            _algebraic_rows_from_observed(
                root, ("sources/sources.yaml", "sources/registry"), obs_files, obs_dirs,
            )
            + _algebraic_rows_from_observed(
                root,
                ("sources",),
                obs_files,
                obs_dirs,
                exclude_rel_paths=frozenset({"sources/sources.yaml", "sources/registry"}),
            )
        )
        curriculum_inputs = _algebraic_rows_from_observed(
            root,
            ("curriculum/modules", "curriculum/units", "curriculum/study-maps"),
            obs_files,
            obs_dirs,
            exclude_basenames=frozenset({"material-synthesis.yaml"}),
        )
    else:
        concepts_inputs = _walk_algebraic_roots(
            root, ("knowledge/concepts.yaml", "knowledge/concepts"),
        )
        sources_inputs = (
            _walk_algebraic_roots(root, ("sources/sources.yaml", "sources/registry"))
            + _walk_algebraic_roots(
                root,
                ("sources",),
                exclude_rel_paths=frozenset({"sources/sources.yaml", "sources/registry"}),
            )
        )
        curriculum_inputs = _walk_algebraic_roots(
            root,
            ("curriculum/modules", "curriculum/units", "curriculum/study-maps"),
            exclude_basenames=frozenset({"material-synthesis.yaml"}),
        )
    inputs_digest = hashlib.sha256(canonical_json_bytes({
        "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
        "section_schema_version": SECTION_SCHEMA_VERSION,
        "representation_version": RECORD_REPRESENTATION_VERSION,
        "builder_version": SEARCH_CONTEXT_BUILDER_VERSION,
        "model_policy": model_policy_fingerprint(),
        "profile": profile,
        "concepts_inputs": concepts_inputs,
        "sources_inputs": sources_inputs,
        "curriculum_inputs": curriculum_inputs,
    })).hexdigest()
    return {
        "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
        "section_schema_version": SECTION_SCHEMA_VERSION,
        "builder_version": SEARCH_CONTEXT_BUILDER_VERSION,
        "retrieval_fingerprint": inputs_digest,
        "profile": profile,
        **index_identity,
    }


def search_context_fingerprint(
    core_root: Path,
    *,
    profile: str = "default",
    fingerprint: RetrievalFingerprint | None = None,
    reader: IndexReader | None = None,
) -> dict[str, object] | None:
    """Authoritative invalidation key for the prepared search context."""
    del fingerprint  # Superseded by algebraic search_context_inputs_fingerprint.
    return search_context_inputs_fingerprint(core_root, profile=profile, reader=reader)


@dataclass(frozen=True)
class PreparedSearchLookup:
    context: PreparedSearchContext | None
    expected_fingerprint: dict[str, object] | None
    repo_snapshot: str
    profile: str
    diagnostic: str | None
    parent_digest: str | None = None


def lookup_prepared_search_context(
    core_root: Path,
    *,
    profile: str = "default",
    reader: IndexReader | None = None,
    observed_repo_snapshot: str | None = None,
    observations: LiveMaterialObservations | None = None,
    observed_repo_files: tuple[Mapping[str, tuple[str, str]], AbstractSet[str]] | None = None,
) -> PreparedSearchLookup:
    """Check the algebraic static key, then renew live source and route dependencies."""
    from learning_os.store.material_observations import LiveMaterialObservations

    root = Path(core_root).resolve()
    snapshot_hex = observed_repo_snapshot or ""
    expected = search_context_inputs_fingerprint(
        root, profile=profile, reader=reader, observed_repo_files=observed_repo_files,
    )
    if expected is None:
        return PreparedSearchLookup(
            None, None, snapshot_hex, profile,
            "material index identity unavailable",
        )
    if PreparedStateStore.disabled():
        return PreparedSearchLookup(None, expected, snapshot_hex, profile, None)
    store, diagnostic = open_prepared_store(root, profile=profile)
    if store is None:
        return PreparedSearchLookup(None, expected, snapshot_hex, profile, diagnostic)
    data, parent_digest = store.get_section_with_digest("search_context", expected)
    if data is None:
        return PreparedSearchLookup(
            None, expected, snapshot_hex, profile, None, parent_digest=parent_digest,
        )
    pins = observations or LiveMaterialObservations(root)
    if not pins.renew_bindings(data.get("binding_entries")):
        return PreparedSearchLookup(
            None, expected, snapshot_hex, profile, "material bindings changed",
            parent_digest=parent_digest,
        )
    context = PreparedSearchContext.from_dict(data)
    if context is None:
        return PreparedSearchLookup(
            None, expected, snapshot_hex, profile,
            "prepared search context is malformed",
            parent_digest=parent_digest,
        )
    return PreparedSearchLookup(
        context, expected, snapshot_hex, profile, None, parent_digest=parent_digest,
    )


def save_prepared_search_context(
    core_root: Path,
    *,
    expected_fingerprint: Mapping[str, object],
    data: Mapping[str, object],
    profile: str = "default",
    expected_parent_digest: object = _UNSET,
) -> bool:
    if PreparedStateStore.disabled():
        return False
    store, _diagnostic = open_prepared_store(core_root, profile=profile)
    if store is None:
        return False
    try:
        return store.put_section(
            "search_context",
            expected_fingerprint,
            data,
            expected_parent_digest=expected_parent_digest,
        )
    except PreparedStateError:
        return False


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
    vectors: NDArray[np.float32] | None = None
    vector_order: tuple[str, ...] = ()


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


def _build_section_embedding_items(
    records_map: Mapping[str, RecordDocument],
    *,
    text_prefix: str,
) -> tuple[list[EmbeddingItem], dict[str, tuple[int, int]], dict[str, dict[str, object]]]:
    """Build section-granular EmbeddingItems decoupled from parent record digest & position."""
    items: list[EmbeddingItem] = []
    record_slices: dict[str, tuple[int, int]] = {}
    membership: dict[str, dict[str, object]] = {}
    chunk_size = MAX_CHARS - len(text_prefix)
    if chunk_size < 1:
        raise ValueError("text_prefix leaves no room for embedding text")
    for key in sorted(records_map):
        record = records_map[key]
        first_item = len(items)
        for section in record.sections:
            field_name = f"record:{record.record_kind}:{section.kind}"
            sec_digest = section.section_digest
            text = section.text
            chunks = [
                text[start:start + chunk_size]
                for start in range(0, max(1, len(text)), chunk_size)
            ] or [""]
            for part_index, chunk_text in enumerate(chunks):
                embed_text = text_prefix + chunk_text
                items.append(EmbeddingItem(
                    field=field_name,
                    record_digest=sec_digest,
                    chunk=f"part:{part_index}",
                    text=embed_text,
                ))
        record_slices[key] = (first_item, len(items))
        membership[key] = {
            "record_kind": record.record_kind,
            "record_id": record.record_id,
            "version": record.version,
            "content_digest": record.content_digest,
            "section_ids": [section.section_id for section in record.sections],
            "fields": list(record.fields),
            "material": record.material,
            "page": record.page,
            "source_digest": record.source_digest,
        }
    return items, record_slices, membership


def _records_section_fingerprint(
    root: Path,
    *,
    profile: str,
    current_identity: EmbeddingIdentity,
    text_prefix: str,
) -> dict[str, object]:
    section_fingerprint: dict[str, object] = {
        "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
        "section_schema_version": SECTION_SCHEMA_VERSION,
        "representation_version": RECORD_REPRESENTATION_VERSION,
        "model_policy": current_identity.policy_digest(),
        "profile": profile,
        "concepts": concepts_fingerprint(root),
        "sources": sources_fingerprint(root),
    }
    if text_prefix:
        section_fingerprint["text_prefix"] = text_prefix
    return section_fingerprint


def prepare_canonical_records(
    core_root: Path,
    embedder: object,
    *,
    records: Mapping[str, RecordDocument],
    provenances: Mapping[str, CanonicalInputProvenance],
    profile: str = "shared-canonical",
    no_cache: bool | None = None,
    text_prefix: str = "",
    identity: object | None = None,
) -> PreparedRecordOutcome:
    """Incrementally prepare provenance-verified canonical record sections in shared-canonical.

    NEVER touches private reading-store partitions.  Every admitted record MUST
    carry complete ``CanonicalInputProvenance``; private cards or unverified
    records are refused fail-closed with ``EmbeddingCachePermissionError``.
    """
    from learning_os.store.materials.semantic_index import Embedder
    from learning_os.store.materials.semantic_runtime import embed_canonical_records

    if not isinstance(text_prefix, str) or len(text_prefix) > 64:
        raise ValueError("text_prefix must be at most 64 characters")
    root = Path(core_root).resolve()
    records_map = dict(records)
    for key, record in records_map.items():
        if record.record_kind == "card" or record.version is not None:
            raise EmbeddingCachePermissionError(
                f"private or versioned record {key!r} is forbidden in prepare_canonical_records"
            )
        if key not in provenances:
            raise EmbeddingCachePermissionError(
                f"canonical record {key!r} is missing CanonicalInputProvenance"
            )
    current_identity: EmbeddingIdentity = (
        validate_identity(identity) if isinstance(identity, EmbeddingIdentity)
        else default_identity()
    )
    section_fingerprint = _records_section_fingerprint(
        root, profile=profile, current_identity=current_identity, text_prefix=text_prefix,
    )
    with timed_phase("prepared_state_load"):
        store, diagnostic = (
            (None, None) if no_cache else open_prepared_store(root, profile=profile)
        )
        prior: dict[str, object] | None = None
        parent_digest: str | None = None
        if store is not None:
            prior, parent_digest = store.get_section_with_digest(
                "records_canonical", section_fingerprint
            )
    raw_items, record_slices, membership = _build_section_embedding_items(
        records_map, text_prefix=text_prefix,
    )
    canonical_items: list[CanonicalEmbeddingItem] = []
    for key in sorted(records_map):
        start, end = record_slices[key]
        prov = provenances[key]
        for item in raw_items[start:end]:
            canonical_items.append(CanonicalEmbeddingItem(item=item, provenance=prov))
    outcome = embed_canonical_records(
        cast("Embedder", embedder),
        canonical_items,
        core_root=root,
        no_cache=no_cache,
        identity=current_identity,
        text_prefix=text_prefix,
    )
    vector_keys = {
        key: outcome.ordered_keys[start:end] for key, (start, end) in record_slices.items()
    }
    if store is not None:
        payload: dict[str, object] = {
            "schema_version": 2,
            "record_membership": membership,
            "vector_keys": {
                key: list(value) for key, value in sorted(vector_keys.items())
            },
            "reused_records": [],
        }
        if prior != payload:
            try:
                store.put_section(
                    "records_canonical",
                    section_fingerprint,
                    payload,
                    expected_parent_digest=parent_digest,
                )
            except PreparedStateError:
                pass
    return PreparedRecordOutcome(
        records=records_map,
        embedded_rows=outcome.embedded_rows,
        total_items=len(canonical_items),
        persistent_hits=outcome.persistent_hits,
        batches=outcome.batches,
        diagnostic=outcome.diagnostic or diagnostic,
        section_fingerprint=section_fingerprint,
        vectors_by_record=vector_keys,
        vectors=outcome.vectors,
        vector_order=outcome.ordered_keys,
    )


def prepare_private_card_records(
    core_root: Path,
    embedder: object,
    *,
    records: Mapping[str, RecordDocument],
    profile: str = "t1-study",
    section_name: str = "records",
    no_cache: bool | None = None,
    text_prefix: str = "",
    identity: object | None = None,
) -> PreparedRecordOutcome:
    """Incrementally prepare private reading-card sections in the study-private partition.

    Uses ``section_name="records"`` for study discovery and
    ``section_name="records_memory"`` for ``--explore memory`` so alternating
    modes never rewrite each other's prepared state while sharing the same
    private card vector partition ``t1-study/<auth_scope>``.
    """
    from learning_os.store.materials.semantic_index import Embedder
    from learning_os.store.materials.semantic_runtime import embed_private_records

    if section_name not in ("records", "records_memory"):
        raise ValueError(f"unsupported private card prepared section: {section_name!r}")
    if not isinstance(text_prefix, str) or len(text_prefix) > 64:
        raise ValueError("text_prefix must be at most 64 characters")
    root = Path(core_root).resolve()
    records_map = dict(records)
    for key, record in records_map.items():
        if record.record_kind != "card":
            raise ValueError(f"prepare_private_card_records only accepts card records, got {key!r}")
    current_identity: EmbeddingIdentity = (
        validate_identity(identity) if isinstance(identity, EmbeddingIdentity)
        else default_identity()
    )
    section_fingerprint = _records_section_fingerprint(
        root, profile=profile, current_identity=current_identity, text_prefix=text_prefix,
    )
    with timed_phase("prepared_state_load"):
        store, diagnostic = (
            (None, None) if no_cache else open_prepared_store(root, profile=profile)
        )
        prior: dict[str, object] | None = None
        parent_digest: str | None = None
        if store is not None:
            prior, parent_digest = store.get_section_with_digest(
                section_name, section_fingerprint
            )
    items, record_slices, membership = _build_section_embedding_items(
        records_map, text_prefix=text_prefix,
    )
    outcome = embed_private_records(
        cast("Embedder", embedder),
        items,
        core_root=root,
        profile=profile,
        no_cache=no_cache,
        identity=current_identity,
    )
    vector_keys = {
        key: outcome.ordered_keys[start:end] for key, (start, end) in record_slices.items()
    }
    if store is not None:
        payload: dict[str, object] = {
            "schema_version": 2,
            "record_membership": membership,
            "vector_keys": {
                key: list(value) for key, value in sorted(vector_keys.items())
            },
            "reused_records": [],
        }
        if prior != payload:
            try:
                store.put_section(
                    section_name,
                    section_fingerprint,
                    payload,
                    expected_parent_digest=parent_digest,
                )
            except PreparedStateError:
                pass
    return PreparedRecordOutcome(
        records=records_map,
        embedded_rows=outcome.embedded_rows,
        total_items=len(items),
        persistent_hits=outcome.persistent_hits,
        batches=outcome.batches,
        diagnostic=outcome.diagnostic or diagnostic,
        section_fingerprint=section_fingerprint,
        vectors_by_record=vector_keys,
        vectors=outcome.vectors,
        vector_order=outcome.ordered_keys,
    )


def prepare_private_records(
    core_root: Path,
    embedder: object,
    *,
    profile: str = "default",
    no_cache: bool | None = None,
    records: Mapping[str, RecordDocument] | None = None,
    text_prefix: str = "",
    identity: object | None = None,
) -> PreparedRecordOutcome:
    """Incrementally prepare record sections and cached vectors with section-granular keys.

    Default records are the authoritative note/card record sections; callers
    with an owned record projection may pass their ``RecordDocument`` mapping
    and an encoder text prefix.  Only changed section digests miss the
    content-addressed persistent embedding cache.  ``LOS_NO_CACHE=1`` bypasses
    both caches with numerically equal vectors.  The persisted records section
    is prose-free membership/vector-key metadata.
    """
    from learning_os.store.materials.semantic_index import Embedder
    from learning_os.store.materials.semantic_runtime import embed_private_records

    if not isinstance(text_prefix, str) or len(text_prefix) > 64:
        raise ValueError("text_prefix must be at most 64 characters")
    root = Path(core_root).resolve()
    if records is None:
        notes_records = _note_records(root)
        card_records = _card_records(root)
        records_map: dict[str, RecordDocument] = dict(notes_records)
        records_map.update(card_records)
    else:
        records_map = dict(records)
    current_identity: EmbeddingIdentity = (
        validate_identity(identity) if isinstance(identity, EmbeddingIdentity)
        else default_identity()
    )
    section_fingerprint = _records_section_fingerprint(
        root, profile=profile, current_identity=current_identity, text_prefix=text_prefix,
    )
    with timed_phase("prepared_state_load"):
        store, diagnostic = (None, None) if no_cache else open_prepared_store(root, profile=profile)
        prior: dict[str, object] | None = None
        parent_digest: str | None = None
        if store is not None:
            prior, parent_digest = store.get_section_with_digest("records", section_fingerprint)
    items, record_slices, membership = _build_section_embedding_items(
        records_map, text_prefix=text_prefix,
    )
    outcome = embed_private_records(
        cast("Embedder", embedder),
        items,
        core_root=root,
        profile=profile,
        no_cache=no_cache,
        identity=current_identity,
    )
    vector_keys = {
        key: outcome.ordered_keys[start:end] for key, (start, end) in record_slices.items()
    }
    if store is not None:
        payload: dict[str, object] = {
            "schema_version": 2,
            "record_membership": membership,
            "vector_keys": {
                key: list(value) for key, value in sorted(vector_keys.items())
            },
            "reused_records": [],  # request-local counters must not dirty warm state
        }
        if prior != payload:
            try:
                store.put_section(
                    "records",
                    section_fingerprint,
                    payload,
                    expected_parent_digest=parent_digest,
                )
            except PreparedStateError:
                pass
    return PreparedRecordOutcome(
        records=records_map,
        embedded_rows=outcome.embedded_rows,
        total_items=len(items),
        persistent_hits=outcome.persistent_hits,
        batches=outcome.batches,
        diagnostic=outcome.diagnostic or diagnostic,
        section_fingerprint=section_fingerprint,
        vectors_by_record=vector_keys,
        vectors=outcome.vectors,
        vector_order=outcome.ordered_keys,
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
    "SEARCH_CONTEXT_BUILDER_VERSION",
    "SECTION_SCHEMA_VERSION",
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
    "card_membership_fingerprint",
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
    "prepare_canonical_records",
    "prepare_private_card_records",
    "prepare_private_records",
    "reading_store_fingerprint",
    "save_prepared_concepts",
    "save_prepared_search_context",
    "search_context_fingerprint",
    "search_context_inputs_fingerprint",
    "repo_fingerprint",
    "semantic_generation_fingerprint",
    "shared_freshness_hook",
    "sources_fingerprint",
    "summarize_coverage",
    "timed_phase",
]
