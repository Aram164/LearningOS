"""Owned batch embedding contract and content-addressed private vector cache.

Two related pieces share one implementation:

* ``embed_texts`` / ``embed_items``: the owned bounded batch path. Requests are
  validated (``MAX_CHARS=8192``, server cap ``MAX_ROWS=4096``; clients split at
  ``CLIENT_BATCH_ROWS=2048`` rows and ``CLIENT_BATCH_BYTES=4 MiB``), identical
  content keys are computed once, cache hits are snapshotted before any cache
  mutation, output rows are assembled from that snapshot plus fresh vectors in
  the requested order (duplicates preserved), and only afterwards is the
  bounded LRU updated/promoted in deterministic request order. ``LOS_NO_CACHE=1``
  bypasses reads and writes with the same numerical result.
* ``PersistentEmbeddingCache``: a bounded content-addressed derived vector store
  for private records. It lives only under the owner-only
  ``<LearningOS>/reading-memory/derived/embeddings/`` boundary, partitioned by
  store root and profile, and stores only keys (digests), policy digests,
  shapes, counters and float32 vector bytes — never prose. Every open checks
  symlink safety and ``0700``/``0600`` owner-only modes; a permission/path
  failure raises ``EmbeddingCachePermissionError`` so callers fail closed to
  memory-only operation. Values are transactionally replaced/evicted; corrupt
  databases are discarded and rebuilt; entries are rebuildable from canonical
  records.

Public PDF vectors remain owned by the existing ``generated/material-semantic``
generation machinery and are not duplicated here.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

from learning_os.store.materials import semantic_chunks as chunks
from learning_os.store.materials import semantic_model as model

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

CACHE_SCHEMA_VERSION = 1
MAX_CHARS = 8192
MAX_ROWS = 4096
CLIENT_BATCH_ROWS = 2048
CLIENT_BATCH_BYTES = 4 * 1024 * 1024
SERVER_REQUEST_BYTES = 8 * 1024 * 1024
DEFAULT_MEMORY_MAX_ENTRIES = 8192
DEFAULT_MEMORY_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_PERSISTENT_MAX_ENTRIES = 65536
DEFAULT_PERSISTENT_MAX_BYTES = 64 * 1024 * 1024
NO_CACHE_ENV = "LOS_NO_CACHE"
PERSISTENT_MAX_ENTRIES_ENV = "LOS_EMBEDDING_CACHE_MAX_ENTRIES"
PERSISTENT_MAX_BYTES_ENV = "LOS_EMBEDDING_CACHE_MAX_BYTES"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ENVELOPE_BYTES = 128
_DB_FILENAME = "vectors.sqlite3"


class EmbeddingRequestError(ValueError):
    """A batch embedding request violates the owned bounded contract."""


class EmbeddingCacheError(RuntimeError):
    """The persistent derived vector cache failed; callers fall back in memory."""


class EmbeddingCachePermissionError(EmbeddingCacheError):
    """The private cache path or owner-only permissions are unsafe."""


class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]: ...


@dataclass(frozen=True)
class EmbeddingIdentity:
    """Everything that invalidates derived vectors when changed."""

    model_id: str = model.MODEL_ID
    model_sha256: str = model.MODEL_SHA256
    model_revision: str = model.MODEL_REVISION
    tokenizer_sha256: str = model.TOKENIZER_SHA256
    pooling: str = model.POOLING
    normalization: str = model.NORMALIZE
    max_tokens: int = model.MAX_TOKENS
    truncation: str = model.TRUNCATION
    dimension: int = model.DIM
    chunk_policy_version: int = chunks.CHUNK_POLICY_VERSION
    chunk_window: int = chunks.WINDOW
    chunk_stride: int = chunks.STRIDE
    chunk_min_page_tokens: int = chunks.MIN_PAGE_TOKENS
    chunk_whitespace: str = chunks.WHITESPACE
    representation_version: str = "embedding-v1"
    semantic_generation: str = ""
    cache_schema_version: int = CACHE_SCHEMA_VERSION

    def policy_digest(self) -> str:
        raw = json.dumps(
            asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


def default_identity() -> EmbeddingIdentity:
    return EmbeddingIdentity()


@dataclass(frozen=True)
class EmbeddingItem:
    """One private record text to embed; never stores the text in the cache."""

    text: str
    field: str
    record_digest: str
    chunk: str = ""


@dataclass(frozen=True)
class EmbeddingOutcome:
    vectors: NDArray[np.float32]
    hits: int
    misses: int
    embedded_rows: int
    batches: int
    no_cache: bool
    persistent_hits: int = 0
    persistent_misses: int = 0
    diagnostic: str | None = None


def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_digest(value: str, label: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise EmbeddingRequestError(f"{label} must be 64 lowercase hex characters")
    return value


def embedding_key(
    identity: EmbeddingIdentity,
    *,
    field: str,
    record_digest: str,
    chunk: str,
    text: str,
) -> str:
    """Content/identity-addressed key: no raw prose is part of the key."""
    if not isinstance(field, str) or not field:
        raise EmbeddingRequestError("embedding field identity must be nonempty")
    if len(text) > MAX_CHARS:
        raise EmbeddingRequestError(
            f"embedding text has {len(text)} characters (maximum is {MAX_CHARS})"
        )
    payload = {
        "policy": identity.policy_digest(),
        "field": field,
        "record_digest": _check_digest(record_digest, "record_digest"),
        "chunk": chunk,
        "text_sha256": _text_digest(text),
    }
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_texts(
    texts: Sequence[str],
    *,
    max_rows: int | None = MAX_ROWS,
    max_chars: int = MAX_CHARS,
) -> tuple[str, ...]:
    if isinstance(texts, (str, bytes)):
        raise EmbeddingRequestError("embedding request must be a sequence of texts, not one string")
    rows = tuple(texts)
    if max_rows is not None and len(rows) > max_rows:
        raise EmbeddingRequestError(
            f"embedding request has {len(rows)} rows (maximum is {max_rows})"
        )
    for index, text in enumerate(rows):
        if not isinstance(text, str):
            raise EmbeddingRequestError(f"embedding row {index} is not text")
        if len(text) > max_chars:
            raise EmbeddingRequestError(
                f"embedding row {index} has {len(text)} characters (maximum is {max_chars})"
            )
    return rows


def _batch_entries(
    entries: Sequence[tuple[str, str]],
    *,
    max_rows: int,
    max_bytes: int,
    max_chars: int = MAX_CHARS,
) -> list[list[tuple[str, str]]]:
    """Split (key, text) rows at row/byte caps without truncating text."""
    if max_rows < 1:
        raise ValueError("max_rows must be positive")
    if max_bytes < _ENVELOPE_BYTES:
        raise ValueError("max_bytes is too small for the request envelope")
    batches: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    current_bytes = _ENVELOPE_BYTES
    for key, text in entries:
        if not isinstance(text, str):
            raise EmbeddingRequestError("embedding row is not text")
        if len(text) > max_chars:
            raise EmbeddingRequestError(
                f"embedding text has {len(text)} characters (maximum is {max_chars})"
            )
        row_bytes = len(json.dumps(text, ensure_ascii=False).encode("utf-8")) + 2
        if _ENVELOPE_BYTES + row_bytes > max_bytes:
            raise EmbeddingRequestError(
                f"embedding row of {row_bytes} bytes exceeds request byte cap {max_bytes}"
            )
        if current and (len(current) >= max_rows or current_bytes + row_bytes > max_bytes):
            batches.append(current)
            current = []
            current_bytes = _ENVELOPE_BYTES
        current.append((key, text))
        current_bytes += row_bytes
    if current:
        batches.append(current)
    return batches


def plan_client_batches(
    texts: Sequence[str],
    *,
    max_rows: int = CLIENT_BATCH_ROWS,
    max_bytes: int = CLIENT_BATCH_BYTES,
    max_chars: int = MAX_CHARS,
) -> tuple[tuple[str, ...], ...]:
    """Public helper: deterministic client splits for a bounded request."""
    rows = validate_texts(texts, max_rows=None, max_chars=max_chars)
    keyed = [(str(index), text) for index, text in enumerate(rows)]
    return tuple(tuple(text for _, text in batch)
                 for batch in _batch_entries(keyed, max_rows=max_rows,
                                             max_bytes=max_bytes, max_chars=max_chars))


def _no_cache(no_cache: bool | None) -> bool:
    return os.environ.get(NO_CACHE_ENV) == "1" or bool(no_cache)


class VectorLRU:
    """Bounded in-memory LRU with snapshot/commit separation.

    ``snapshot`` copies hits into a request-local map without mutating order;
    ``commit`` promotes snapshot hits and inserts fresh vectors only after the
    caller has assembled its output. A request can therefore never be broken by
    eviction during insertion.
    """

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MEMORY_MAX_ENTRIES,
        max_bytes: int = DEFAULT_MEMORY_MAX_BYTES,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._entries: OrderedDict[str, NDArray[np.float32]] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def snapshot(self, keys: Sequence[str]) -> dict[str, NDArray[np.float32]]:
        with self._lock:
            found: dict[str, NDArray[np.float32]] = {}
            for key in dict.fromkeys(keys):
                value = self._entries.get(key)
                if value is not None:
                    found[key] = value.copy()
                    self.hits += 1
            return found

    def commit(
        self,
        keys: Sequence[str],
        fresh: Mapping[str, NDArray[np.float32]],
    ) -> None:
        with self._lock:
            for key in dict.fromkeys(keys):
                if key in self._entries:
                    self._entries.move_to_end(key)
            for key in dict.fromkeys(keys):
                value = fresh.get(key)
                if value is None:
                    continue
                self._store_locked(key, value)
                self.misses += 1
            self._evict_locked()

    def _store_locked(self, key: str, value: NDArray[np.float32]) -> None:
        vector = value.astype("<f4", copy=True).reshape(-1)
        nbytes = int(vector.nbytes)
        if nbytes > self.max_bytes:
            return
        previous = self._entries.get(key)
        if previous is not None:
            self._bytes -= int(previous.nbytes)
        self._entries[key] = vector
        self._entries.move_to_end(key)
        self._bytes += nbytes

    def _evict_locked(self) -> None:
        while self._entries and (
            len(self._entries) > self.max_entries or self._bytes > self.max_bytes
        ):
            _, evicted = self._entries.popitem(last=False)
            self._bytes -= int(evicted.nbytes)
            self.evictions += 1

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._entries),
                "bytes": self._bytes,
                "max_entries": self.max_entries,
                "max_bytes": self.max_bytes,
                "hits": self.hits,
                "misses": self.misses,
                "evictions": self.evictions,
            }

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0


def _assemble(
    keys: Sequence[str],
    sources: Sequence[Mapping[str, NDArray[np.float32]]],
    *,
    dimension: int,
) -> NDArray[np.float32]:
    import numpy as np

    if not keys:
        return cast("NDArray[np.float32]", np.empty((0, dimension), dtype=np.float32))
    rows: list[NDArray[np.float32]] = []
    for key in keys:
        row: NDArray[np.float32] | None = None
        for source in sources:
            row = source.get(key)
            if row is not None:
                break
        if row is None:
            raise EmbeddingRequestError(f"missing assembled vector for key {key}")
        rows.append(row)
    return cast("NDArray[np.float32]", np.stack(rows).astype(np.float32, copy=False))


def embed_texts(
    embedder: Embedder,
    texts: Sequence[str],
    *,
    cache: VectorLRU | None = None,
    identity: EmbeddingIdentity | None = None,
    field: str = "query",
    split: bool = True,
    no_cache: bool | None = None,
    batch_rows: int = CLIENT_BATCH_ROWS,
    batch_bytes: int = CLIENT_BATCH_BYTES,
) -> EmbeddingOutcome:
    """Owned batch path for transient texts (queries/signpost passages)."""
    import numpy as np

    current = identity or default_identity()
    if split:
        rows = validate_texts(texts, max_rows=None)
        effective_rows = batch_rows
        effective_bytes = batch_bytes
    else:
        rows = validate_texts(texts, max_rows=MAX_ROWS)
        effective_rows = MAX_ROWS
        effective_bytes = SERVER_REQUEST_BYTES
    keys = [embedding_key(current, field=field, record_digest=_text_digest(text),
                          chunk="", text=text) for text in rows]
    bypass = _no_cache(no_cache)
    snapshot: dict[str, NDArray[np.float32]] = {}
    if cache is not None and not bypass:
        snapshot = cache.snapshot(keys)
    entries_list = list(dict(zip(keys, rows, strict=True)).items())
    missing_map = {
        key: text for key, text in entries_list if key not in snapshot
    }
    fresh: dict[str, NDArray[np.float32]] = {}
    embedded_rows = 0
    batches = 0
    if missing_map:
        # Keep request order when computing; batch caps apply to unique rows.
        ordered_missing = [(key, text) for key, text in entries_list if key in missing_map]
        missing_batches = _batch_entries(ordered_missing, max_rows=effective_rows,
                                         max_bytes=effective_bytes)
        for batch in missing_batches:
            batch_texts = [text for _, text in batch]
            raw = embedder.embed(batch_texts)
            matrix = np.asarray(raw)
            if matrix.ndim != 2 or matrix.shape != (len(batch), current.dimension):
                raise EmbeddingRequestError(
                    f"embedder returned shape {matrix.shape}, expected "
                    f"({len(batch)}, {current.dimension})"
                )
            converted = matrix.astype(np.float32, copy=False)
            if not np.isfinite(converted).all():
                raise EmbeddingRequestError("embedder returned a non-finite vector")
            for (key, _), row in zip(batch, converted, strict=True):
                fresh[key] = np.asarray(row, dtype=np.float32).copy()
                embedded_rows += 1
            batches += 1
    assembled = _assemble(keys, (snapshot, fresh), dimension=current.dimension)
    if cache is not None and not bypass:
        cache.commit(keys, fresh)
    hits = sum(1 for key in keys if key in snapshot)
    return EmbeddingOutcome(
        vectors=assembled,
        hits=hits,
        misses=len(keys) - hits,
        embedded_rows=embedded_rows,
        batches=batches,
        no_cache=bypass,
    )


class PersistentEmbeddingCache:
    """Owner-only, bounded, transactional content-addressed private vector store."""

    def __init__(
        self,
        core_root: Path,
        *,
        profile: str = "default",
        max_entries: int | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self.core_root = Path(core_root).resolve()
        self.store_root = self.core_root.parent / "reading-memory"
        self.derived_root = self.store_root / "derived" / "embeddings"
        partition_payload = json.dumps(
            {"store_root": str(self.store_root), "profile": profile},
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        self.profile = profile
        self.partition = self.derived_root / hashlib.sha256(partition_payload).hexdigest()
        self.db_path = self.partition / _DB_FILENAME
        self.max_entries = self._bound(max_entries, PERSISTENT_MAX_ENTRIES_ENV,
                                       DEFAULT_PERSISTENT_MAX_ENTRIES)
        self.max_bytes = self._bound(max_bytes, PERSISTENT_MAX_BYTES_ENV,
                                     DEFAULT_PERSISTENT_MAX_BYTES)
        if self.max_entries < 1 or self.max_bytes < 1:
            raise ValueError("cache bounds must be positive")

    @staticmethod
    def _bound(explicit: int | None, env_name: str, default: int) -> int:
        if explicit is not None:
            return explicit
        raw = os.environ.get(env_name)
        if raw is None:
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise ValueError(f"{env_name} must be an integer") from exc

    @staticmethod
    def _verify_owner_dir(path: Path, label: str) -> None:
        try:
            status = os.lstat(path)
        except FileNotFoundError:
            raise EmbeddingCachePermissionError(
                f"private cache {label} is missing"
            ) from None
        except OSError as exc:
            raise EmbeddingCachePermissionError(
                f"private cache {label} is unreadable: {exc}"
            ) from exc
        if stat.S_ISLNK(status.st_mode) or not stat.S_ISDIR(status.st_mode):
            raise EmbeddingCachePermissionError(f"private cache {label} is not a real directory")
        if stat.S_IMODE(status.st_mode) & 0o077:
            raise EmbeddingCachePermissionError(
                f"private cache {label} is not owner-only (mode {oct(stat.S_IMODE(status.st_mode))})"
            )

    @staticmethod
    def _ensure_owner_dir(path: Path, label: str) -> None:
        try:
            status = os.lstat(path)
        except FileNotFoundError:
            try:
                os.mkdir(path, 0o700)
            except FileExistsError:
                pass
            except OSError as exc:
                raise EmbeddingCachePermissionError(
                    f"private cache {label} cannot be created: {exc}"
                ) from exc
            status = os.lstat(path)
        except OSError as exc:
            raise EmbeddingCachePermissionError(
                f"private cache {label} is unreadable: {exc}"
            ) from exc
        if stat.S_ISLNK(status.st_mode) or not stat.S_ISDIR(status.st_mode):
            raise EmbeddingCachePermissionError(f"private cache {label} is not a real directory")
        if stat.S_IMODE(status.st_mode) & 0o077:
            raise EmbeddingCachePermissionError(
                f"private cache {label} is not owner-only (mode {oct(stat.S_IMODE(status.st_mode))})"
            )

    def _prepare(self) -> None:
        self._verify_owner_dir(self.store_root, "reading-memory root")
        self._ensure_owner_dir(self.derived_root.parent, "derived root")
        self._ensure_owner_dir(self.derived_root, "embeddings root")
        self._ensure_owner_dir(self.partition, "profile partition")
        try:
            status = os.lstat(self.db_path)
        except FileNotFoundError:
            try:
                descriptor = os.open(
                    self.db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
                os.close(descriptor)
            except OSError as exc:
                raise EmbeddingCacheError(f"cannot create cache database: {exc}") from exc
            status = os.lstat(self.db_path)
        except OSError as exc:
            raise EmbeddingCachePermissionError(f"cache database is unreadable: {exc}") from exc
        if stat.S_ISLNK(status.st_mode) or not stat.S_ISREG(status.st_mode):
            raise EmbeddingCachePermissionError("cache database must be a regular file")
        if stat.S_IMODE(status.st_mode) & 0o077:
            raise EmbeddingCachePermissionError(
                f"cache database is not owner-only (mode {oct(stat.S_IMODE(status.st_mode))})"
            )

    @staticmethod
    def _schema(con: sqlite3.Connection) -> None:
        con.execute(
            "CREATE TABLE IF NOT EXISTS meta ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS vectors ("
            "key TEXT PRIMARY KEY, policy TEXT NOT NULL, dim INTEGER NOT NULL, "
            "dtype TEXT NOT NULL, vector BLOB NOT NULL, nbytes INTEGER NOT NULL, "
            "last_used INTEGER NOT NULL)"
        )
        row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None or row[0] != str(CACHE_SCHEMA_VERSION):
            con.execute("DROP TABLE IF EXISTS vectors")
            con.execute(
                "CREATE TABLE vectors ("
                "key TEXT PRIMARY KEY, policy TEXT NOT NULL, dim INTEGER NOT NULL, "
                "dtype TEXT NOT NULL, vector BLOB NOT NULL, nbytes INTEGER NOT NULL, "
                "last_used INTEGER NOT NULL)"
            )
            con.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(CACHE_SCHEMA_VERSION),),
            )
            con.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('clock', '0')"
            )
        else:
            con.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('clock', '0')"
            )

    def _discard(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.db_path.unlink()
        with contextlib.suppress(FileNotFoundError):
            (self.partition / "vectors.sqlite3-journal").unlink()
        with contextlib.suppress(FileNotFoundError):
            (self.partition / "vectors.sqlite3-wal").unlink()
        with contextlib.suppress(FileNotFoundError):
            (self.partition / "vectors.sqlite3-shm").unlink()

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._prepare()
        for attempt in range(2):
            con: sqlite3.Connection | None = None
            try:
                con = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
                con.execute("PRAGMA journal_mode=DELETE")
                con.execute("PRAGMA synchronous=FULL")
                con.execute("BEGIN IMMEDIATE")
                self._schema(con)
                yield con
                con.execute("COMMIT")
                return
            except sqlite3.OperationalError as exc:
                if con is not None:
                    with contextlib.suppress(sqlite3.Error):
                        con.execute("ROLLBACK")
                        con.close()
                    con = None
                text = str(exc).lower()
                if "locked" in text or "busy" in text:
                    raise EmbeddingCacheError(f"cache database is busy: {exc}") from exc
                if attempt == 0:
                    self._discard()
                    self._prepare()
                    continue
                raise EmbeddingCacheError(f"cache database cannot be read: {exc}") from exc
            except sqlite3.DatabaseError as exc:
                if con is not None:
                    with contextlib.suppress(sqlite3.Error):
                        con.execute("ROLLBACK")
                        con.close()
                    con = None
                if attempt == 0:
                    self._discard()
                    self._prepare()
                    continue
                raise EmbeddingCacheError(f"cache database cannot be read: {exc}") from exc
            except EmbeddingCacheError:
                if con is not None:
                    with contextlib.suppress(sqlite3.Error):
                        con.execute("ROLLBACK")
                        con.close()
                    con = None
                raise
            except BaseException:
                if con is not None:
                    with contextlib.suppress(sqlite3.Error):
                        con.execute("ROLLBACK")
                        con.close()
                raise
            finally:
                if con is not None:
                    con.close()

    @staticmethod
    def _clock(con: sqlite3.Connection) -> int:
        row = con.execute("SELECT value FROM meta WHERE key='clock'").fetchone()
        if row is None:
            return 0
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _set_clock(con: sqlite3.Connection, value: int) -> None:
        con.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('clock', ?)",
            (str(value),),
        )

    def get_many(
        self,
        keys: Sequence[str],
        *,
        dimension: int = model.DIM,
    ) -> dict[str, NDArray[np.float32]]:
        import numpy as np

        unique = list(dict.fromkeys(keys))
        if not unique:
            return {}
        found: dict[str, NDArray[np.float32]] = {}
        with self._transaction() as con:
            clock = self._clock(con)
            invalid: list[str] = []
            for start in range(0, len(unique), 900):
                chunk = unique[start:start + 900]
                marks = ",".join("?" for _ in chunk)
                rows = con.execute(
                    f"SELECT key, dim, dtype, vector, nbytes FROM vectors "
                    f"WHERE key IN ({marks})",
                    tuple(chunk),
                ).fetchall()
                for raw_key, dim, dtype, blob, nbytes in rows:
                    key = str(raw_key)
                    valid = (
                        dtype == "float32"
                        and int(dim) == dimension
                        and int(nbytes) == dimension * 4
                        and isinstance(blob, (bytes, bytearray, memoryview))
                        and len(blob) == int(nbytes)
                    )
                    if not valid:
                        invalid.append(key)
                        continue
                    vector = np.frombuffer(bytes(blob), dtype="<f4").astype(np.float32, copy=True)
                    if vector.shape != (dimension,) or not np.isfinite(vector).all():
                        invalid.append(key)
                        continue
                    found[key] = vector
                    clock += 1
                    con.execute("UPDATE vectors SET last_used=? WHERE key=?", (clock, key))
            for key in invalid:
                con.execute("DELETE FROM vectors WHERE key=?", (key,))
            self._set_clock(con, clock)
        return found

    def put_many(
        self,
        vectors: Mapping[str, NDArray[np.float32]] | Sequence[tuple[str, NDArray[np.float32]]],
        *,
        policy: str,
    ) -> None:
        import numpy as np

        items = list(vectors.items()) if isinstance(vectors, Mapping) else list(vectors)
        if not items:
            return
        _check_digest(policy, "policy")
        prepared: list[tuple[str, int, bytes, int]] = []
        for key, raw in items:
            _check_digest(key, "embedding key")
            vector = np.asarray(raw, dtype="<f4").reshape(-1)
            nbytes = int(vector.nbytes)
            if nbytes < 4 or nbytes > self.max_bytes:
                continue
            if not np.isfinite(vector).all():
                raise EmbeddingRequestError("refusing to cache a non-finite vector")
            prepared.append((key, int(vector.size), vector.tobytes(), nbytes))
        if not prepared:
            return
        with self._transaction() as con:
            clock = self._clock(con)
            for key, dim, blob, nbytes in prepared:
                clock += 1
                con.execute(
                    "INSERT OR REPLACE INTO vectors"
                    "(key, policy, dim, dtype, vector, nbytes, last_used) "
                    "VALUES(?, ?, ?, 'float32', ?, ?, ?)",
                    (key, policy, dim, sqlite3.Binary(blob), nbytes, clock),
                )
            count_row = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(nbytes), 0) FROM vectors"
            ).fetchone()
            count = int(count_row[0]) if count_row else 0
            total_bytes = int(count_row[1]) if count_row else 0
            while count > self.max_entries or total_bytes > self.max_bytes:
                oldest = con.execute(
                    "SELECT key, nbytes FROM vectors ORDER BY last_used ASC, key ASC LIMIT 1"
                ).fetchone()
                if oldest is None:
                    break
                con.execute("DELETE FROM vectors WHERE key=?", (oldest[0],))
                count -= 1
                total_bytes -= int(oldest[1])
            self._set_clock(con, clock)

    def delete_keys(self, keys: Sequence[str]) -> int:
        unique = list(dict.fromkeys(keys))
        if not unique:
            return 0
        deleted = 0
        with self._transaction() as con:
            for start in range(0, len(unique), 900):
                chunk = unique[start:start + 900]
                marks = ",".join("?" for _ in chunk)
                cursor = con.execute(
                    f"DELETE FROM vectors WHERE key IN ({marks})", tuple(chunk)
                )
                deleted += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        return deleted

    def gc(
        self,
        *,
        keep_keys: set[str] | None = None,
        policy: str | None = None,
    ) -> int:
        if policy is not None:
            _check_digest(policy, "policy")
        deleted = 0
        with self._transaction() as con:
            if keep_keys is not None and not keep_keys:
                cursor = con.execute("DELETE FROM vectors")
                return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
            rows = con.execute("SELECT key, policy FROM vectors").fetchall()
            stale = [
                str(key) for key, row_policy in rows
                if (keep_keys is not None and str(key) not in keep_keys)
                or (policy is not None and str(row_policy) != policy)
            ]
            for start in range(0, len(stale), 900):
                chunk = stale[start:start + 900]
                marks = ",".join("?" for _ in chunk)
                cursor = con.execute(
                    f"DELETE FROM vectors WHERE key IN ({marks})", tuple(chunk)
                )
                deleted += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        return deleted

    def stats(self) -> dict[str, object]:
        with self._transaction() as con:
            row = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(nbytes), 0) FROM vectors"
            ).fetchone()
            entries = int(row[0]) if row else 0
            nbytes = int(row[1]) if row else 0
        return {
            "entries": entries,
            "bytes": nbytes,
            "max_entries": self.max_entries,
            "max_bytes": self.max_bytes,
            "schema_version": CACHE_SCHEMA_VERSION,
        }


def open_private_cache(
    core_root: Path,
    *,
    profile: str = "default",
    max_entries: int | None = None,
    max_bytes: int | None = None,
) -> tuple[PersistentEmbeddingCache | None, str | None]:
    """Open the private cache or fail closed to memory-only with a safe diagnostic."""
    try:
        cache = PersistentEmbeddingCache(
            core_root, profile=profile, max_entries=max_entries, max_bytes=max_bytes
        )
        cache._prepare()
        return cache, None
    except (EmbeddingCacheError, OSError, ValueError) as exc:
        return None, f"private embedding cache unavailable ({type(exc).__name__})"


def embed_items(
    embedder: Embedder,
    items: Sequence[EmbeddingItem],
    *,
    identity: EmbeddingIdentity | None = None,
    memory_cache: VectorLRU | None = None,
    persistent_cache: PersistentEmbeddingCache | None = None,
    persist: bool = True,
    no_cache: bool | None = None,
    batch_rows: int = CLIENT_BATCH_ROWS,
    batch_bytes: int = CLIENT_BATCH_BYTES,
    split: bool = True,
    diagnostic: str | None = None,
) -> EmbeddingOutcome:
    """Embed private record texts with memory+persistent content-addressed reuse."""
    import numpy as np

    current = identity or default_identity()
    rows = list(items)
    keys: list[str] = []
    texts: list[str] = []
    for item in rows:
        if not isinstance(item, EmbeddingItem):
            raise EmbeddingRequestError("embed_items accepts EmbeddingItem records")
        if len(item.text) > MAX_CHARS:
            raise EmbeddingRequestError(
                f"embedding text has {len(item.text)} characters (maximum is {MAX_CHARS})"
            )
        keys.append(embedding_key(
            current, field=item.field, record_digest=item.record_digest,
            chunk=item.chunk, text=item.text,
        ))
        texts.append(item.text)
    if not split and len(rows) > MAX_ROWS:
        raise EmbeddingRequestError(
            f"embedding request has {len(rows)} rows (maximum is {MAX_ROWS})"
        )
    bypass = _no_cache(no_cache)
    snapshot: dict[str, NDArray[np.float32]] = {}
    if memory_cache is not None and not bypass:
        snapshot = memory_cache.snapshot(keys)
    persistent_snapshot: dict[str, NDArray[np.float32]] = {}
    current_diagnostic = diagnostic
    if persistent_cache is not None and persist and not bypass:
        missing_for_persistent = [key for key in keys if key not in snapshot]
        try:
            persistent_snapshot = persistent_cache.get_many(
                list(dict.fromkeys(missing_for_persistent)), dimension=current.dimension
            )
        except EmbeddingCacheError as exc:
            current_diagnostic = f"private embedding cache unavailable ({type(exc).__name__})"
            persistent_cache = None
    unique_entries = list(dict(zip(keys, texts, strict=True)).items())
    missing_map = {
        key: text for key, text in unique_entries
        if key not in snapshot and key not in persistent_snapshot
    }
    fresh: dict[str, NDArray[np.float32]] = {}
    embedded_rows = 0
    batches = 0
    if missing_map:
        ordered_missing = [(key, text) for key, text in unique_entries if key in missing_map]
        missing_batches = _batch_entries(
            ordered_missing, max_rows=batch_rows, max_bytes=batch_bytes
        )
        for batch in missing_batches:
            batch_texts = [text for _, text in batch]
            raw = embedder.embed(batch_texts)
            matrix = np.asarray(raw)
            if matrix.ndim != 2 or matrix.shape != (len(batch), current.dimension):
                raise EmbeddingRequestError(
                    f"embedder returned shape {matrix.shape}, expected "
                    f"({len(batch)}, {current.dimension})"
                )
            converted = matrix.astype(np.float32, copy=False)
            if not np.isfinite(converted).all():
                raise EmbeddingRequestError("embedder returned a non-finite vector")
            for (key, _), row in zip(batch, converted, strict=True):
                fresh[key] = np.asarray(row, dtype=np.float32).copy()
                embedded_rows += 1
            batches += 1
    assembled = _assemble(keys, (snapshot, persistent_snapshot, fresh),
                          dimension=current.dimension)
    if memory_cache is not None and not bypass:
        new_to_memory = dict(persistent_snapshot)
        new_to_memory.update(fresh)
        memory_cache.commit(keys, new_to_memory)
    if persistent_cache is not None and persist and fresh and not bypass:
        try:
            persistent_cache.put_many(fresh, policy=current.policy_digest())
        except EmbeddingCacheError as exc:
            current_diagnostic = f"private embedding cache unavailable ({type(exc).__name__})"
    row_hits = sum(
        1 for key in keys if key in snapshot or key in persistent_snapshot
    )
    unique_persistent_hits = sum(
        1 for key in dict.fromkeys(keys) if key in persistent_snapshot and key not in snapshot
    )
    return EmbeddingOutcome(
        vectors=assembled,
        hits=row_hits,
        misses=len(keys) - row_hits,
        embedded_rows=embedded_rows,
        batches=batches,
        no_cache=bypass,
        persistent_hits=unique_persistent_hits,
        persistent_misses=len(missing_map),
        diagnostic=current_diagnostic,
    )
