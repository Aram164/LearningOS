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
  shapes, counters, row checksums and float32 vector bytes — never prose. Eviction follows
  **Watermarked Epoch LRU (Approximate LRU)**: below 75% of configured entry,
  logical-byte, and DB-byte caps, ``get_many()`` executes strictly in read-only
  SQLite mode (``?mode=ro``, ``BEGIN DEFERRED``, zero writes/fsyncs) unless
  corrupt rows or malformed metadata require repair; at or above 75% capacity,
  ``get_many()`` emits an ``embedding_cache.near_capacity`` diagnostic event
  and promotes stale hits (``clock - last_used >= max(1, max_entries // 16)``)
  in a single batched epoch ``UPDATE`` so hot working-set entries survive
  eviction across the remaining 25% runway. Every open checks symlink safety
  and ``0700``/``0600`` owner-only modes; a permission/path failure raises
  ``EmbeddingCachePermissionError`` so callers fail closed to memory-only
  operation. Values are transactionally replaced/evicted; corrupt databases are
  discarded and rebuilt; entries are rebuildable from canonical records.

Public PDF vectors remain owned by the existing ``generated/material-semantic``
generation machinery and are not duplicated here.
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
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar, cast

from learning_os.domain.topic_names import names as concept_names
from learning_os.store.contracts.gateway import (
    current_gateway_request,
    current_research_broker,
)
from learning_os.store.derived.cache_registry import register_cache_clear as _register_cache_clear
from learning_os.store.loading.yamlio import LoaderError, parse_frontmatter, parsed_yaml
from learning_os.store.materials import semantic_chunks as chunks
from learning_os.store.materials import semantic_model as model
from learning_os.store.materials.record_sections import (
    RECORD_REPRESENTATION_VERSION,
    RecordSection,
    extract_note_beliefs,
    extract_note_pieces,
    markdown_sections,
    normalize_record_text,
)

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

CACHE_SCHEMA_VERSION = 3
MAX_CHARS = 8192
MAX_ROWS = 4096
CLIENT_BATCH_ROWS = 2048
CLIENT_BATCH_BYTES = 4 * 1024 * 1024
SERVER_REQUEST_BYTES = 8 * 1024 * 1024
DEFAULT_MEMORY_MAX_ENTRIES = 8192
DEFAULT_MEMORY_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_PERSISTENT_MAX_ENTRIES = 262_144
DEFAULT_PERSISTENT_MAX_BYTES = 256 * 1024 * 1024
_WATERMARK_NUMERATOR = 3
_WATERMARK_DENOMINATOR = 4
NO_CACHE_ENV = "LOS_NO_CACHE"
PERSISTENT_MAX_ENTRIES_ENV = "LOS_EMBEDDING_CACHE_MAX_ENTRIES"
PERSISTENT_MAX_BYTES_ENV = "LOS_EMBEDDING_CACHE_MAX_BYTES"
PERSISTENT_MAX_DB_BYTES_ENV = "LOS_EMBEDDING_CACHE_MAX_DB_BYTES"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CARD_HANDLE_RE = re.compile(r"^card-[0-9a-f]{16}-p[1-9][0-9]*-[1-9][0-9]*$")
AUTHORIZED_CANONICAL_SCOPES = frozenset({
    "operator",
    "study-session",
    "keeper-session",
    "research-session",
})
_AUTHORIZED_CANONICAL_PREFIXES = ("gateway:", "research-broker:")
_ENVELOPE_BYTES = 128
_LEGACY_DB_FILENAME = "vectors.sqlite3"
_DB_FILENAME = f"vectors-v{CACHE_SCHEMA_VERSION}.sqlite3"
_SQLITE_SIDECARS = ("-journal", "-wal", "-shm")
_RECOVERY_LOCK_NAME = ".recovery.lock"
_DEFAULT_MAX_DB_OVERHEAD = 2 * 1024 * 1024
_DEFAULT_FREE_PAGE_THRESHOLD = 256
_SEMANTIC_GENERATION = (
    f"{model.MODEL_ID}:{model.MODEL_REVISION[:8]}:v{chunks.CHUNK_POLICY_VERSION}"
)
_REPRESENTATION_VERSION = f"record-sections-v{RECORD_REPRESENTATION_VERSION}"

_T = TypeVar("_T")


class EmbeddingRequestError(ValueError):
    """A batch embedding request violates the owned bounded contract."""


class EmbeddingCacheError(RuntimeError):
    """The persistent derived vector cache failed; callers fall back in memory."""


class EmbeddingCachePermissionError(EmbeddingCacheError):
    """The private cache path or owner-only permissions are unsafe."""


class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]: ...


class _LimitedEmbedder(Protocol):
    def embed(
        self, texts: Sequence[str], *, max_len: int | None = None
    ) -> NDArray[np.float32]: ...


def _embedder_rows(
    embedder: Embedder,
    texts: Sequence[str],
    identity: EmbeddingIdentity,
) -> NDArray[np.float32]:
    if identity.max_tokens == model.MAX_TOKENS:
        return embedder.embed(texts)
    limited = cast("_LimitedEmbedder", embedder)
    return limited.embed(texts, max_len=identity.max_tokens)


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
    representation_version: str = _REPRESENTATION_VERSION
    semantic_generation: str = _SEMANTIC_GENERATION
    cache_schema_version: int = CACHE_SCHEMA_VERSION

    def policy_digest(self) -> str:
        validate_identity(self)
        raw = json.dumps(
            asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


def validate_identity(identity: EmbeddingIdentity) -> EmbeddingIdentity:
    """Reject an incomplete or malformed embedding identity before use."""
    if not isinstance(identity, EmbeddingIdentity):
        raise EmbeddingRequestError("embedding identity must be an EmbeddingIdentity")
    for label, value in (
        ("model_id", identity.model_id),
        ("model_sha256", identity.model_sha256),
        ("model_revision", identity.model_revision),
        ("tokenizer_sha256", identity.tokenizer_sha256),
        ("pooling", identity.pooling),
        ("normalization", identity.normalization),
        ("truncation", identity.truncation),
        ("chunk_whitespace", identity.chunk_whitespace),
        ("representation_version", identity.representation_version),
        ("semantic_generation", identity.semantic_generation),
    ):
        if not isinstance(value, str) or not value.strip():
            raise EmbeddingRequestError(f"embedding identity {label} must be nonempty text")
    for numeric_label, number in (
        ("dimension", identity.dimension),
        ("max_tokens", identity.max_tokens),
        ("chunk_policy_version", identity.chunk_policy_version),
        ("chunk_window", identity.chunk_window),
        ("chunk_stride", identity.chunk_stride),
        ("chunk_min_page_tokens", identity.chunk_min_page_tokens),
        ("cache_schema_version", identity.cache_schema_version),
    ):
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise EmbeddingRequestError(
                f"embedding identity {numeric_label} must be a positive integer"
            )
    if identity.chunk_window < identity.chunk_stride:
        raise EmbeddingRequestError("embedding identity chunk_window must cover chunk_stride")
    if identity.max_tokens > model.MAX_TOKENS:
        raise EmbeddingRequestError(
            f"embedding identity max_tokens {identity.max_tokens} exceeds model "
            f"maximum {model.MAX_TOKENS}"
        )
    return identity


def default_identity() -> EmbeddingIdentity:
    return EmbeddingIdentity()


@dataclass(frozen=True)
class EmbeddingItem:
    """One record section text to embed; never stores raw prose in the cache."""

    text: str
    field: str
    record_digest: str
    chunk: str = ""


@dataclass(frozen=True)
class ProvenanceFile:
    """One verified canonical source file contributing to a canonical embedding."""

    path: str
    sha256: str


@dataclass(frozen=True)
class CanonicalInputProvenance:
    """Complete verified provenance proving a canonical record contains no private data."""

    core_root: str
    record_kind: str
    record_id: str
    version: int | None
    files: tuple[ProvenanceFile, ...]
    concept_files: tuple[ProvenanceFile, ...] = ()


@dataclass(frozen=True)
class CanonicalEmbeddingItem:
    """One canonical record section paired with its verified input provenance."""

    item: EmbeddingItem
    provenance: CanonicalInputProvenance


def is_authorized_canonical_scope(scope: str) -> bool:
    """Return True iff *scope* is an authorized reader class for shared-canonical."""
    if not isinstance(scope, str) or not scope:
        return False
    if scope in AUTHORIZED_CANONICAL_SCOPES:
        return True
    return any(
        scope.startswith(prefix) and len(scope) > len(prefix)
        for prefix in _AUTHORIZED_CANONICAL_PREFIXES
    )


_MAX_PROVENANCE_FILE_BYTES = 16 * 1024 * 1024
_ALLOWED_CANONICAL_PREFIXES: tuple[str, ...] = ("", model.PASSAGE_PREFIX)
_SUMMARY_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def _verify_provenance_file(
    entry: object,
    *,
    label: str,
    allowed_roots: tuple[Path, ...],
    reading_root: Path,
    concepts_file: Path | None = None,
    concepts_dir: Path | None = None,
) -> tuple[Path, bytes]:
    if not isinstance(entry, ProvenanceFile):
        raise EmbeddingCachePermissionError(f"canonical {label} entry must be ProvenanceFile")
    if not isinstance(entry.path, str) or not entry.path.strip() or not os.path.isabs(entry.path):
        raise EmbeddingCachePermissionError(f"canonical {label} path must be absolute")
    if not isinstance(entry.sha256, str) or _SHA256_RE.fullmatch(entry.sha256) is None:
        raise EmbeddingCachePermissionError(f"canonical {label} sha256 must be 64 lowercase hex chars")
    raw_path = Path(entry.path)
    if "reading-memory" in raw_path.parts:
        raise EmbeddingCachePermissionError(f"canonical {label} path references reading-memory")
    try:
        raw_stat = os.lstat(raw_path)
    except OSError as exc:
        raise EmbeddingCachePermissionError(
            f"canonical {label} path is missing or unreadable: {exc}"
        ) from exc
    if stat.S_ISLNK(raw_stat.st_mode) or not stat.S_ISREG(raw_stat.st_mode):
        raise EmbeddingCachePermissionError(f"canonical {label} path must be a regular non-symlink file")
    real_path = Path(os.path.realpath(raw_path))
    if (
        real_path == reading_root
        or reading_root in real_path.parents
        or "reading-memory" in real_path.parts
    ):
        raise EmbeddingCachePermissionError(f"canonical {label} resolves inside reading-memory")
    if concepts_file is not None and concepts_dir is not None:
        if real_path != concepts_file and concepts_dir not in real_path.parents:
            raise EmbeddingCachePermissionError(
                f"canonical {label} resolves outside knowledge/concepts"
            )
    elif not any(root in real_path.parents for root in allowed_roots):
        raise EmbeddingCachePermissionError(
            f"canonical {label} resolves outside permitted canonical roots"
        )
    if raw_stat.st_size > _MAX_PROVENANCE_FILE_BYTES:
        raise EmbeddingCachePermissionError(
            f"canonical {label} exceeds maximum verifiable size ({_MAX_PROVENANCE_FILE_BYTES} bytes)"
        )
    try:
        fd = os.open(raw_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise EmbeddingCachePermissionError(
            f"canonical {label} cannot be opened without following symlinks: {exc}"
        ) from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise EmbeddingCachePermissionError(f"canonical {label} target is not a regular file")
        if (fst.st_dev, fst.st_ino) != (raw_stat.st_dev, raw_stat.st_ino):
            raise EmbeddingCachePermissionError(f"canonical {label} changed concurrently during open")
        hasher = hashlib.sha256()
        parts: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_PROVENANCE_FILE_BYTES:
                raise EmbeddingCachePermissionError(
                    f"canonical {label} grew beyond maximum verifiable size"
                )
            hasher.update(chunk)
            parts.append(chunk)
    except OSError as exc:
        raise EmbeddingCachePermissionError(
            f"canonical {label} read error during SHA-256 verification: {exc}"
        ) from exc
    finally:
        os.close(fd)
    actual_sha256 = hasher.hexdigest()
    if actual_sha256 != entry.sha256:
        raise EmbeddingCachePermissionError(
            f"canonical {label} SHA-256 mismatch: expected {entry.sha256}, actual {actual_sha256}"
        )
    return real_path, b"".join(parts)


def _verify_canonical_provenance_bytes(
    provenance: object,
    *,
    core_root: Path,
) -> tuple[CanonicalInputProvenance, list[tuple[Path, bytes]], list[tuple[Path, bytes]]]:
    """Verify complete canonical provenance and actual file bytes; fail closed."""
    if not isinstance(provenance, CanonicalInputProvenance):
        raise EmbeddingCachePermissionError("missing CanonicalInputProvenance for shared-canonical")
    resolved_core = Path(os.path.realpath(core_root))
    if not isinstance(provenance.core_root, str) or not provenance.core_root.strip():
        raise EmbeddingCachePermissionError("canonical provenance missing core_root")
    if Path(os.path.realpath(provenance.core_root)) != resolved_core:
        raise EmbeddingCachePermissionError("canonical provenance core_root mismatch")
    if provenance.record_kind not in ("note", "material-page"):
        raise EmbeddingCachePermissionError(
            f"record_kind {provenance.record_kind!r} is not admitted to shared-canonical"
        )
    if provenance.version is not None:
        raise EmbeddingCachePermissionError("versioned records are not admitted to shared-canonical")
    if (
        not isinstance(provenance.record_id, str)
        or not provenance.record_id.strip()
        or provenance.record_id.startswith("card:")
        or _CARD_HANDLE_RE.fullmatch(provenance.record_id) is not None
        or "reading-memory" in provenance.record_id
    ):
        raise EmbeddingCachePermissionError("private or invalid record_id in canonical provenance")
    if not isinstance(provenance.files, tuple) or not provenance.files:
        raise EmbeddingCachePermissionError("canonical provenance must declare contributing files")
    if not isinstance(provenance.concept_files, tuple):
        raise EmbeddingCachePermissionError("canonical provenance concept_files must be a tuple")

    reading_root = Path(os.path.realpath(resolved_core.parent / "reading-memory"))
    materials_root = Path(os.path.realpath(resolved_core.parent / "materials"))
    allowed_roots = (
        resolved_core / "knowledge",
        resolved_core / "curriculum",
        resolved_core / "sources",
        materials_root,
    )
    concepts_file = resolved_core / "knowledge" / "concepts.yaml"
    concepts_dir = resolved_core / "knowledge" / "concepts"

    verified_files = [
        _verify_provenance_file(
            entry,
            label="source file",
            allowed_roots=allowed_roots,
            reading_root=reading_root,
        )
        for entry in provenance.files
    ]
    verified_concepts = [
        _verify_provenance_file(
            entry,
            label="concept file",
            allowed_roots=allowed_roots,
            reading_root=reading_root,
            concepts_file=concepts_file,
            concepts_dir=concepts_dir,
        )
        for entry in provenance.concept_files
    ]
    return provenance, verified_files, verified_concepts


def verify_canonical_provenance(
    provenance: object,
    *,
    core_root: Path,
) -> CanonicalInputProvenance:
    """Verify complete canonical input provenance and actual on-disk SHA-256 digests."""
    verified, _, _ = _verify_canonical_provenance_bytes(provenance, core_root=core_root)
    return verified


def _admissible_section_items(
    record_kind: str,
    sections: Sequence[RecordSection],
    *,
    prefixes: tuple[str, ...],
) -> set[tuple[str, str, str, str]]:
    admissible: set[tuple[str, str, str, str]] = set()
    for prefix in prefixes:
        chunk_size = MAX_CHARS - len(prefix)
        if chunk_size < 1:
            continue
        for section in sections:
            field_name = f"record:{record_kind}:{section.kind}"
            sec_digest = section.section_digest
            text = section.text
            text_chunks = [
                text[start:start + chunk_size]
                for start in range(0, max(1, len(text)), chunk_size)
            ] or [""]
            for part_index, chunk_text in enumerate(text_chunks):
                admissible.add((field_name, sec_digest, f"part:{part_index}", prefix + chunk_text))
    return admissible


_VERIFIED_DERIVATION_CACHE: OrderedDict[
    tuple[str, CanonicalInputProvenance, str | None],
    tuple[frozenset[tuple[str, str, str, str]], bool],
] = OrderedDict()
_VERIFIED_DERIVATION_LOCK = threading.Lock()
_MAX_VERIFIED_DERIVATION_ENTRIES = 2048


def clear_canonical_derivation_cache() -> None:
    """Clear in-memory canonical provenance derivation cache (called on LOS_NO_CACHE=1)."""
    with _VERIFIED_DERIVATION_LOCK:
        _VERIFIED_DERIVATION_CACHE.clear()


_register_cache_clear("canonical_provenance_derivation", clear_canonical_derivation_cache)


def _load_verified_concepts(
    verified_concepts: Sequence[tuple[Path, bytes]],
    *,
    parsed_cache: dict[tuple[Path, str], dict[str, Mapping[str, object]]] | None = None,
    concept_shas: Sequence[str] | None = None,
) -> dict[str, Mapping[str, object]]:
    concepts_map: dict[str, Mapping[str, object]] = {}
    for idx, (path, raw) in enumerate(verified_concepts):
        file_map: dict[str, Mapping[str, object]] | None = None
        cache_key: tuple[Path, str] | None = None
        if parsed_cache is not None and concept_shas is not None and idx < len(concept_shas):
            cache_key = (path, concept_shas[idx])
            file_map = parsed_cache.get(cache_key)
        if file_map is None:
            try:
                text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                data = parsed_yaml(text)
            except (UnicodeError, Exception) as exc:
                raise EmbeddingCachePermissionError(
                    f"canonical concept file {path.name} cannot be parsed: {exc}"
                ) from exc
            file_map = {}
            if isinstance(data, Mapping):
                rows = data.get("concepts")
                if isinstance(rows, list):
                    for rec in rows:
                        if isinstance(rec, Mapping):
                            cid = rec.get("id")
                            if isinstance(cid, str) and cid.strip():
                                file_map.setdefault(cid, rec)
            if parsed_cache is not None and cache_key is not None:
                parsed_cache[cache_key] = file_map
        for cid, rec in file_map.items():
            concepts_map.setdefault(cid, rec)
    return concepts_map


def _validate_canonical_provenance_structure(
    provenance: object,
    *,
    resolved_core: Path,
) -> CanonicalInputProvenance:
    if not isinstance(provenance, CanonicalInputProvenance):
        raise EmbeddingCachePermissionError("missing CanonicalInputProvenance for shared-canonical")
    if not isinstance(provenance.core_root, str) or not provenance.core_root.strip():
        raise EmbeddingCachePermissionError("canonical provenance missing core_root")
    if Path(os.path.realpath(provenance.core_root)) != resolved_core:
        raise EmbeddingCachePermissionError("canonical provenance core_root mismatch")
    if provenance.record_kind not in ("note", "material-page"):
        raise EmbeddingCachePermissionError(
            f"record_kind {provenance.record_kind!r} is not admitted to shared-canonical"
        )
    if provenance.version is not None:
        raise EmbeddingCachePermissionError("versioned records are not admitted to shared-canonical")
    if (
        not isinstance(provenance.record_id, str)
        or not provenance.record_id.strip()
        or provenance.record_id.startswith("card:")
        or _CARD_HANDLE_RE.fullmatch(provenance.record_id) is not None
        or "reading-memory" in provenance.record_id
    ):
        raise EmbeddingCachePermissionError("private or invalid record_id in canonical provenance")
    if not isinstance(provenance.files, tuple) or not provenance.files:
        raise EmbeddingCachePermissionError("canonical provenance must declare contributing files")
    if not isinstance(provenance.concept_files, tuple):
        raise EmbeddingCachePermissionError("canonical provenance concept_files must be a tuple")
    return provenance


def _derive_from_verified_bytes(
    prov: CanonicalInputProvenance,
    verified_files: Sequence[tuple[Path, bytes]],
    verified_concepts: Sequence[tuple[Path, bytes]],
    *,
    resolved_core: Path,
    prefixes: tuple[str, ...],
    include_generic: bool = True,
    parsed_concepts_cache: dict[tuple[Path, str], dict[str, Mapping[str, object]]] | None = None,
) -> tuple[frozenset[tuple[str, str, str, str]], str | None]:
    """Derive admissible canonical items from already-verified on-disk bytes.

    Returns ``(admissible_items, note_body_or_none)`` where ``note_body_or_none``
    allows lazy generic-section derivation only when needed.
    """
    if prov.record_kind != "note":
        raise EmbeddingCachePermissionError(
            f"canonical derivation does not admit record_kind {prov.record_kind!r}"
        )

    # Case 1: Approved comparative material dossier (`dossier:<synthesis_id>`).
    if prov.record_id.startswith("dossier:"):
        synthesis_id = prov.record_id.removeprefix("dossier:")
        if not synthesis_id or len(verified_files) != 1 or verified_concepts:
            raise EmbeddingCachePermissionError(
                "approved dossier provenance must name exactly its material-synthesis.yaml"
            )
        dossier_path, dossier_raw = verified_files[0]
        curriculum_root = resolved_core / "curriculum"
        if (
            curriculum_root not in dossier_path.parents
            or dossier_path.name != "material-synthesis.yaml"
        ):
            raise EmbeddingCachePermissionError(
                "approved dossier provenance must point to curriculum/.../material-synthesis.yaml"
            )
        try:
            text = dossier_raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            dossier = parsed_yaml(text)
        except (UnicodeError, Exception) as exc:
            raise EmbeddingCachePermissionError(
                f"approved dossier YAML cannot be parsed: {exc}"
            ) from exc
        if (
            not isinstance(dossier, Mapping)
            or dossier.get("status") != "approved"
            or dossier.get("id") != synthesis_id
        ):
            raise EmbeddingCachePermissionError(
                "dossier provenance does not match an approved dossier with the declared id"
            )
        raw_assessments = dossier.get("route_assessments")
        if not isinstance(raw_assessments, list):
            raise EmbeddingCachePermissionError("approved dossier missing route_assessments")
        by_route: dict[str, Mapping[str, object]] = {}
        for row in raw_assessments:
            if not isinstance(row, Mapping) or not isinstance(row.get("route_id"), str):
                raise EmbeddingCachePermissionError("approved dossier contains malformed assessment")
            rid = str(row["route_id"])
            if rid in by_route:
                raise EmbeddingCachePermissionError("approved dossier contains duplicate route_id")
            by_route[rid] = row
        deep_rows = [row for row in by_route.values() if row.get("review_status") == "deep-reviewed"]
        if not deep_rows:
            raise EmbeddingCachePermissionError("approved dossier has no deep-reviewed routes")
        dossier_chunks: list[str] = []
        for row in deep_rows:
            parts = [
                str(row.get(key) or "")
                for key in ("best_for", "assumptions", "limitations", "contribution", "notation")
            ]
            raw_ev = row.get("evidence")
            if isinstance(raw_ev, list):
                for ev in raw_ev:
                    if isinstance(ev, Mapping) and ev.get("note"):
                        parts.append(str(ev["note"]))
            dossier_chunks.append(
                f"{row.get('route_id', '')}: " + " · ".join(part for part in parts if part)
            )
        title = f"Approved Dossier {synthesis_id}"
        sections = [
            RecordSection(section_id=f"s{idx}", heading=title, text=f"{title}: {chunk}"[:1200], kind="body")
            for idx, chunk in enumerate(dossier_chunks[:6])
        ] or [RecordSection(section_id="s0", heading=title, text=title, kind="body")]
        return frozenset(_admissible_section_items("note", sections, prefixes=prefixes)), None

    # Case 2: Canonical note or promoted-summary note under knowledge/.
    knowledge_root = resolved_core / "knowledge"
    summaries_root = knowledge_root / "summaries"
    note_path, note_raw = verified_files[0]
    if knowledge_root not in note_path.parents or note_path.suffix != ".md":
        raise EmbeddingCachePermissionError(
            "canonical note provenance must start with a Markdown note inside knowledge/"
        )
    try:
        note_text = note_raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        meta, body = parse_frontmatter(note_text, note_path)
    except (UnicodeError, LoaderError) as exc:
        raise EmbeddingCachePermissionError(f"canonical note cannot be parsed: {exc}") from exc
    actual_id = str(meta.get("id") or note_path.stem)
    if actual_id != prov.record_id:
        raise EmbeddingCachePermissionError(
            f"canonical note id mismatch: provenance {prov.record_id!r} != file {actual_id!r}"
        )

    sum_text = ""
    if len(verified_files) == 3:
        extra_by_name = {p.name: (p, raw) for p, raw in verified_files[1:]}
        if set(extra_by_name) != {"meta.json", "summary.md"}:
            raise EmbeddingCachePermissionError(
                "promoted summary provenance must pair meta.json and summary.md"
            )
        meta_path, meta_raw = extra_by_name["meta.json"]
        prose_path, prose_raw = extra_by_name["summary.md"]
        if (
            meta_path.parent != prose_path.parent
            or summaries_root not in meta_path.parents
            or meta_path.parent.parent.parent != summaries_root
        ):
            raise EmbeddingCachePermissionError(
                "promoted summary provenance files must share one knowledge/summaries leaf"
            )
        try:
            sum_meta = json.loads(meta_raw.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise EmbeddingCachePermissionError(f"invalid promoted summary meta.json: {exc}") from exc
        folder_sha = meta_path.parent.parent.name
        if not isinstance(sum_meta, Mapping) or sum_meta.get("sha256") != folder_sha:
            raise EmbeddingCachePermissionError("promoted summary sha256 mismatch")
        page_range = sum_meta.get("page_range")
        if (
            not isinstance(page_range, list)
            or len(page_range) != 2
            or type(page_range[0]) is not int
            or type(page_range[1]) is not int
            or meta_path.parent.name != f"pages-{page_range[0]}-{page_range[1]}"
        ):
            raise EmbeddingCachePermissionError("promoted summary page_range mismatch")
        binding = meta.get("material_analysis")
        if not isinstance(binding, Mapping):
            raise EmbeddingCachePermissionError("promoted summary note lacks material_analysis binding")
        note_sha = str(binding.get("recorded_source_digest") or "").removeprefix("sha256:")
        rng = binding.get("inspected_range")
        if (
            note_sha != folder_sha
            or not isinstance(rng, Mapping)
            or rng.get("start") != page_range[0]
            or rng.get("end") != page_range[1]
        ):
            raise EmbeddingCachePermissionError(
                "promoted summary provenance does not match note's material_analysis anchor"
            )
        try:
            prose = prose_raw.decode("utf-8")
        except UnicodeError as exc:
            raise EmbeddingCachePermissionError(f"promoted summary prose not UTF-8: {exc}") from exc
        sum_text = _SUMMARY_COMMENT_RE.sub("", prose).strip()
    elif len(verified_files) != 1:
        raise EmbeddingCachePermissionError(
            f"unexpected number of files ({len(verified_files)}) in canonical note provenance"
        )

    concept_shas = [entry.sha256 for entry in prov.concept_files]
    concepts_map = _load_verified_concepts(
        verified_concepts,
        parsed_cache=parsed_concepts_cache,
        concept_shas=concept_shas,
    )
    raw_cids = meta.get("concepts")
    c_ids = [
        c for c in (raw_cids if isinstance(raw_cids, list) else [])
        if isinstance(c, str) and c in concepts_map
    ]
    labels: list[str] = []
    for cid in c_ids:
        named = concept_names(concepts_map[cid])
        first_name = named[0] if named else ""
        second_name = named[1] if len(named) > 1 else ""
        joined = " ".join(part for part in (first_name, second_name or "") if part)
        if joined:
            labels.append(joined)
    c_labels = " ".join(labels)

    title = str(meta.get("title") or actual_id)
    shows, needs, _leaves_out = extract_note_beliefs(body)
    pieces = extract_note_pieces(body)
    header_text = f"{title}. {shows} {needs} {c_labels} {sum_text[:600]}".strip()
    t1_sections: list[RecordSection] = [
        RecordSection(section_id="s0", heading=title, text=header_text[:1200], kind="body")
    ]
    for idx, (heading, piece_text) in enumerate(pieces, 1):
        sec_text = f"{title} > {heading}: {piece_text}".strip()
        t1_sections.append(
            RecordSection(
                section_id=f"s{idx}",
                heading=str(heading or title),
                text=sec_text[:1200],
                kind="body",
            )
        )
    admissible = _admissible_section_items("note", t1_sections, prefixes=prefixes)
    if include_generic:
        generic_sections = markdown_sections(normalize_record_text(body))
        admissible |= _admissible_section_items("note", generic_sections, prefixes=prefixes)
        return frozenset(admissible), None
    return frozenset(admissible), body


def _derive_admissible_canonical_items(
    provenance: object,
    *,
    core_root: Path,
    text_prefix: str | None = None,
) -> set[tuple[str, str, str, str]]:
    """Independently re-derive the exact admissible embedding items from verified files."""
    if text_prefix is None:
        prefixes = _ALLOWED_CANONICAL_PREFIXES
    else:
        if not isinstance(text_prefix, str) or text_prefix not in _ALLOWED_CANONICAL_PREFIXES:
            raise EmbeddingCachePermissionError(
                f"canonical text_prefix {text_prefix!r} is not an allowed encoder prefix"
            )
        prefixes = (text_prefix,)

    prov, verified_files, verified_concepts = _verify_canonical_provenance_bytes(
        provenance, core_root=core_root
    )
    resolved_core = Path(os.path.realpath(core_root))
    admissible, _ = _derive_from_verified_bytes(
        prov,
        verified_files,
        verified_concepts,
        resolved_core=resolved_core,
        prefixes=prefixes,
        include_generic=True,
    )
    return set(admissible)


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
    ordered_keys: tuple[str, ...] = ()


SESSION_ID_ENV = "LOS_SESSION_ID"


def authorization_scope() -> str:
    """Trusted dispatch-context identity for private memory partitions.

    Derived from the existing ingress/dispatch contracts (research broker
    context, gateway request context, or the broker-exported session marker),
    never from an arbitrary caller-supplied session/profile claim.  It names
    the authorization class, not a fresh UUID, so deliberate ADR-021 reuse
    across study sessions of the same learner/profile stays permitted.
    """
    broker = current_research_broker()
    if broker is not None:
        return f"research-broker:{broker.broker_profile}"
    request = current_gateway_request()
    if request is not None:
        return f"gateway:{request.ingress or 'unknown'}:{request.channel}"
    if os.environ.get(SESSION_ID_ENV, "").strip():
        profile = os.environ.get("LOS_BROKER_PROFILE")
        if profile in ("keeper", "research"):
            return f"{profile}-session"
        return "study-session"
    return "operator"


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
    validate_identity(identity)
    return _key_for_policy(
        identity.policy_digest(), field=field, record_digest=record_digest, chunk=chunk, text=text,
    )


def _key_for_policy(
    policy: str, *, field: str, record_digest: str, chunk: str, text: str,
) -> str:
    if not isinstance(field, str) or not field:
        raise EmbeddingRequestError("embedding field identity must be nonempty")
    if not isinstance(text, str):
        raise EmbeddingRequestError("embedding text must be text")
    if len(text) > MAX_CHARS:
        raise EmbeddingRequestError(
            f"embedding text has {len(text)} characters (maximum is {MAX_CHARS})"
        )
    payload = {
        "policy": policy,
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
        """Apply one request in deterministic request order after assembly.

        Pre-existing hits are promoted and fresh vectors stored in the exact
        order the caller requested them (duplicates collapse to the last
        occurrence's position), then eviction runs once against the configured
        bounds.  The last requested row is therefore the most recently used.
        """
        with self._lock:
            # Last-occurrence order: repeated access refreshes recency, so the
            # final position of each unique key follows its last request use.
            ordered = list(reversed(dict.fromkeys(reversed(keys))))
            for key in ordered:
                value = fresh.get(key)
                if value is not None:
                    self._store_locked(key, value)
                    self.misses += 1
                elif key in self._entries:
                    self._entries.move_to_end(key)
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
    policy = current.policy_digest()
    keys = [
        _key_for_policy(policy, field=field, record_digest=_text_digest(text), chunk="", text=text)
        for text in rows
    ]
    bypass = _no_cache(no_cache)
    snapshot: dict[str, NDArray[np.float32]] = {}
    if cache is not None and not bypass:
        from learning_os.store.materials.retrieval_contract import timed_phase

        with timed_phase("embedding_cache_lookup"):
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
        from learning_os.store.materials.retrieval_contract import timed_phase

        for batch in missing_batches:
            batch_texts = [text for _, text in batch]
            with timed_phase("embedding_compute"):
                raw = _embedder_rows(embedder, batch_texts, current)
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
        ordered_keys=tuple(keys),
        hits=hits,
        misses=len(keys) - hits,
        embedded_rows=embedded_rows,
        batches=batches,
        no_cache=bypass,
    )


def _vector_checksum(key: str, policy: str, dimension: int, blob: bytes) -> bytes:
    """Bind immutable row fields and little-endian bytes. Recency can change independently."""
    # Digests are validated lowercase hex, sizes are decimal. The last field
    # consumes exactly the framed byte count. This detects damage, not forgery.
    header = f"learningos:vector:v{CACHE_SCHEMA_VERSION}:{key}:{policy}:{dimension}:float32-le:{len(blob)}:"
    return hashlib.sha256(header.encode("ascii") + blob).digest()


class PersistentEmbeddingCache:
    """Owner-only, bounded, transactional content-addressed private vector store."""

    def __init__(
        self,
        core_root: Path,
        *,
        profile: str = "default",
        authorization: str | None = None,
        max_entries: int | None = None,
        max_bytes: int | None = None,
        max_db_bytes: int | None = None,
    ) -> None:
        if authorization is None:
            authorization = authorization_scope()
        if not isinstance(profile, str) or not profile.strip() or len(profile) > 200:
            raise ValueError("cache profile must be nonempty text (at most 200 characters)")
        if (not isinstance(authorization, str) or not authorization.strip()
                or len(authorization) > 200):
            raise ValueError(
                "cache authorization must be nonempty text (at most 200 characters)"
            )
        self.core_root = Path(core_root).resolve()
        self.store_root = self.core_root.parent / "reading-memory"
        self.derived_root = self.store_root / "derived" / "embeddings"
        partition_payload = json.dumps(
            {
                "store_root": str(self.store_root),
                "profile": profile,
                "authorization": authorization,
            },
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        self.profile = profile
        self.authorization = authorization
        self.partition = self.derived_root / hashlib.sha256(partition_payload).hexdigest()
        self.db_path = self.partition / _DB_FILENAME
        self.recovery_lock_path = self.partition / _RECOVERY_LOCK_NAME
        self.max_entries = self._bound(max_entries, PERSISTENT_MAX_ENTRIES_ENV,
                                       DEFAULT_PERSISTENT_MAX_ENTRIES)
        self.max_bytes = self._bound(max_bytes, PERSISTENT_MAX_BYTES_ENV,
                                     DEFAULT_PERSISTENT_MAX_BYTES)
        default_db = max(
            8 * 1024 * 1024,
            self.max_bytes * 4 + _DEFAULT_MAX_DB_OVERHEAD,
        )
        self.max_db_bytes = self._bound(
            max_db_bytes, PERSISTENT_MAX_DB_BYTES_ENV, default_db
        )
        if self.max_entries < 1 or self.max_bytes < 1 or self.max_db_bytes < 1:
            raise ValueError("cache bounds must be positive")
        self.last_near_capacity_event: dict[str, object] | None = None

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
        if status.st_uid != os.getuid():
            raise EmbeddingCachePermissionError(f"private cache {label} is not owned by this user")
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
        if status.st_uid != os.getuid():
            raise EmbeddingCachePermissionError(f"private cache {label} is not owned by this user")
        if stat.S_IMODE(status.st_mode) & 0o077:
            raise EmbeddingCachePermissionError(
                f"private cache {label} is not owner-only (mode {oct(stat.S_IMODE(status.st_mode))})"
            )

    def _prepare_dirs(self) -> None:
        self._verify_owner_dir(self.store_root, "reading-memory root")
        self._ensure_owner_dir(self.derived_root.parent, "derived root")
        self._ensure_owner_dir(self.derived_root, "embeddings root")
        self._ensure_owner_dir(self.partition, "profile partition")

    def _db_limit(self) -> int:
        """Reserve rollback files without opening or migrating the previous format."""
        legacy = 0
        for suffix in ("", *_SQLITE_SIDECARS):
            try:
                status = os.lstat(self.partition / (_LEGACY_DB_FILENAME + suffix))
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(status.st_mode) or status.st_nlink != 1
                    or status.st_uid != os.getuid() or status.st_mode & 0o077):
                raise EmbeddingCachePermissionError("unsafe legacy vector cache file")
            legacy += status.st_size
        if not legacy:
            return self.max_db_bytes

        # During coexistence leave room for a rollback journal as large as
        # the new DB plus framing. Do not shrink or recover an over-budget DB.
        limit = (self.max_db_bytes - legacy - 8192) // 2
        if limit < 32 * 1024:
            raise EmbeddingCacheError("insufficient space alongside legacy vector cache")
        current = 0
        for suffix in ("", *_SQLITE_SIDECARS):
            try:
                size = os.lstat(str(self.db_path) + suffix).st_size
            except FileNotFoundError:
                continue
            if not suffix and size > limit:
                raise EmbeddingCacheError("vector cache exceeds migration budget")
            current += size
        if current + legacy > self.max_db_bytes:
            raise EmbeddingCacheError("vector cache sidecars exceed migration budget")
        return limit

    def _prepare(self) -> None:
        self._prepare_dirs()
        self._db_limit()
        self._prepare_db()

    def _prepare_db(self) -> None:
        for attempt in range(2):
            try:
                status = os.lstat(self.db_path)
                break
            except FileNotFoundError:
                try:
                    descriptor = os.open(
                        self.db_path,
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                        0o600,
                    )
                    os.close(descriptor)
                except FileExistsError:
                    # Another process created it between lstat and open.
                    if attempt == 1:
                        raise EmbeddingCacheError(
                            "cannot create cache database: concurrent creation race"
                        ) from None
                    continue
                except OSError as exc:
                    raise EmbeddingCacheError(f"cannot create cache database: {exc}") from exc
                try:
                    status = os.lstat(self.db_path)
                except OSError as exc:
                    raise EmbeddingCachePermissionError(
                        f"cache database is unreadable: {exc}"
                    ) from exc
                break
            except OSError as exc:
                raise EmbeddingCachePermissionError(
                    f"cache database is unreadable: {exc}"
                ) from exc
        else:  # pragma: no cover - defensive
            raise EmbeddingCacheError("cannot create cache database")
        for suffix in _SQLITE_SIDECARS:
            try:
                sidecar = os.lstat(str(self.db_path) + suffix)
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(sidecar.st_mode) or sidecar.st_nlink != 1
                    or sidecar.st_uid != os.getuid() or sidecar.st_mode & 0o077):
                raise EmbeddingCachePermissionError("unsafe SQLite sidecar")
        if stat.S_ISLNK(status.st_mode) or not stat.S_ISREG(status.st_mode):
            raise EmbeddingCachePermissionError("cache database must be a regular file")
        if status.st_uid != os.getuid():
            raise EmbeddingCachePermissionError("cache database is not owned by this user")
        if status.st_nlink != 1:
            raise EmbeddingCachePermissionError(
                "cache database must not be a hardlink to another file"
            )
        if stat.S_IMODE(status.st_mode) & 0o077:
            raise EmbeddingCachePermissionError(
                f"cache database is not owner-only (mode {oct(stat.S_IMODE(status.st_mode))})"
            )

    def _verify_existing_db(self) -> bool:
        """Verify an existing DB file and sidecars without creating or modifying anything."""
        try:
            status = os.lstat(self.db_path)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise EmbeddingCachePermissionError(
                f"cache database is unreadable: {exc}"
            ) from exc
        for suffix in _SQLITE_SIDECARS:
            try:
                sidecar = os.lstat(str(self.db_path) + suffix)
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(sidecar.st_mode) or sidecar.st_nlink != 1
                    or sidecar.st_uid != os.getuid() or sidecar.st_mode & 0o077):
                raise EmbeddingCachePermissionError("unsafe SQLite sidecar")
        if stat.S_ISLNK(status.st_mode) or not stat.S_ISREG(status.st_mode):
            raise EmbeddingCachePermissionError("cache database must be a regular file")
        if status.st_uid != os.getuid():
            raise EmbeddingCachePermissionError("cache database is not owned by this user")
        if status.st_nlink != 1:
            raise EmbeddingCachePermissionError(
                "cache database must not be a hardlink to another file"
            )
        if stat.S_IMODE(status.st_mode) & 0o077:
            raise EmbeddingCachePermissionError(
                f"cache database is not owner-only (mode {oct(stat.S_IMODE(status.st_mode))})"
            )
        return True

    @staticmethod
    def _columns(con: sqlite3.Connection, table: str) -> tuple[str, ...]:
        rows = con.execute(f"PRAGMA table_info({table})").fetchall()
        return tuple(str(row[1]) for row in rows)

    @classmethod
    def _schema(cls, con: sqlite3.Connection) -> None:
        meta_columns = cls._columns(con, "meta")
        vector_columns = cls._columns(con, "vectors")
        if meta_columns and meta_columns != ("key", "value"):
            con.execute("DROP TABLE IF EXISTS meta")
        expected = ("key", "policy", "dim", "dtype", "vector", "nbytes", "last_used", "checksum")
        con.execute(
            "CREATE TABLE IF NOT EXISTS meta ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        try:
            row = con.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise sqlite3.DatabaseError(f"unreadable cache metadata: {exc}") from exc
        if vector_columns != expected or row is None or row[0] != str(CACHE_SCHEMA_VERSION):
            con.execute("DROP TABLE IF EXISTS vectors")
            con.execute(
                "CREATE TABLE vectors ("
                "key TEXT PRIMARY KEY, policy TEXT NOT NULL, dim INTEGER NOT NULL, "
                "dtype TEXT NOT NULL, vector BLOB NOT NULL, nbytes INTEGER NOT NULL, "
                "last_used INTEGER NOT NULL, checksum BLOB NOT NULL)"
            )
            con.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(CACHE_SCHEMA_VERSION),),
            )
            con.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('clock', '0')"
            )
            con.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('entry_count', '0')"
            )
            con.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('total_bytes', '0')"
            )
        else:
            con.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('clock', '0')"
            )
        # Validate mutable counters; malformed or missing metadata is repaired once, never trusted.
        meta_vals = dict(
            con.execute(
                "SELECT key, value FROM meta "
                "WHERE key IN ('clock', 'entry_count', 'total_bytes')"
            ).fetchall()
        )
        raw_clock = meta_vals.get("clock")
        try:
            clock_value = -1 if isinstance(raw_clock, bool) or raw_clock is None else int(raw_clock)
        except (TypeError, ValueError):
            clock_value = -1
        if not 0 <= clock_value < 2**62:
            max_row = con.execute(
                "SELECT COALESCE(MAX(last_used), 0) FROM vectors "
                "WHERE typeof(last_used) = 'integer' AND last_used >= 0"
            ).fetchone()
            repaired = int(max_row[0]) if max_row and max_row[0] is not None else 0
            if not 0 <= repaired < 2**62:
                repaired = 0
            con.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('clock', ?)",
                (str(repaired),),
            )
        needs_cap_repair = False
        for cap_key in ("entry_count", "total_bytes"):
            raw_cap = meta_vals.get(cap_key)
            if raw_cap is None or isinstance(raw_cap, bool):
                needs_cap_repair = True
                break
            try:
                parsed_cap = int(raw_cap)
            except (TypeError, ValueError):
                needs_cap_repair = True
                break
            if not 0 <= parsed_cap < 2**62:
                needs_cap_repair = True
                break
        if needs_cap_repair:
            cls._recompute_capacity_meta(con)

    @staticmethod
    def _set_capacity_meta(con: sqlite3.Connection, entries: int, total_bytes: int) -> None:
        con.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('entry_count', ?)",
            (str(max(0, int(entries))),),
        )
        con.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('total_bytes', ?)",
            (str(max(0, int(total_bytes))),),
        )

    @classmethod
    def _recompute_capacity_meta(cls, con: sqlite3.Connection) -> tuple[int, int]:
        row = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(nbytes), 0) FROM vectors"
        ).fetchone()
        entries = int(row[0]) if row else 0
        total_bytes = int(row[1]) if row and row[1] is not None else 0
        cls._set_capacity_meta(con, entries, total_bytes)
        return entries, total_bytes

    def _discard(self) -> None:
        from learning_os.store.contracts.write_scopes import (
            WriteScopeError,
            guard_tool_output_path,
        )

        for name in (
            _DB_FILENAME,
            f"{_DB_FILENAME}-journal",
            f"{_DB_FILENAME}-wal",
            f"{_DB_FILENAME}-shm",
        ):
            try:
                target = guard_tool_output_path(self.partition / name)
            except WriteScopeError:
                continue
            with contextlib.suppress(FileNotFoundError):
                target.unlink()

    @contextlib.contextmanager
    def _partition_lock(self, *, shared: bool) -> Iterator[None]:
        self._prepare_dirs()
        try:
            descriptor = os.open(
                self.recovery_lock_path,
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                0o600,
            )
        except OSError as exc:
            raise EmbeddingCachePermissionError(
                f"cannot open private cache lock: {exc}"
            ) from exc
        try:
            status = os.lstat(self.recovery_lock_path)
            if stat.S_ISLNK(status.st_mode) or not stat.S_ISREG(status.st_mode):
                raise EmbeddingCachePermissionError("private cache lock is not a regular file")
            if status.st_uid != os.getuid() or status.st_nlink != 1:
                raise EmbeddingCachePermissionError("private cache lock is not owned solely by this user")
            if stat.S_IMODE(status.st_mode) & 0o077:
                raise EmbeddingCachePermissionError("private cache lock is not owner-only")
            fcntl.flock(descriptor, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)

    @contextlib.contextmanager
    def _read_transaction(self) -> Iterator[sqlite3.Connection | None]:
        """Pure read-only SQLite transaction (``?mode=ro``, ``BEGIN DEFERRED``, 0 writes/fsyncs)."""
        with self._partition_lock(shared=True):
            if not self._verify_existing_db():
                yield None
                return
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            con: sqlite3.Connection | None = None
            try:
                con = sqlite3.connect(
                    uri, uri=True, timeout=5.0, isolation_level=None
                )
                con.execute("PRAGMA busy_timeout=5000")
                con.execute("BEGIN DEFERRED")
                try:
                    yield con
                finally:
                    with contextlib.suppress(sqlite3.Error):
                        con.execute("ROLLBACK")
            finally:
                if con is not None:
                    with contextlib.suppress(sqlite3.Error):
                        con.close()

    @contextlib.contextmanager
    def _write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Single-yield write transaction context (``BEGIN IMMEDIATE``).

        The body is never retried inside this generator: one yield is the
        contract.  Recovery around *whole idempotent cache operations* lives
        in ``_run_operation``; a body exception (including
        ``sqlite3.DatabaseError``) rolls back, closes, and propagates cleanly.
        Serialize with recovery and legacy writers while reserving rollback
        space. The lock is released before any embedding work.
        """
        with self._partition_lock(shared=False):
            limit = self._db_limit()
            self._prepare_db()
            con: sqlite3.Connection | None = None
            try:
                con = sqlite3.connect(
                    self.db_path, timeout=5.0, isolation_level=None
                )
                con.execute("PRAGMA journal_mode=DELETE")
                con.execute("PRAGMA synchronous=FULL")
                con.execute("PRAGMA busy_timeout=5000")
                page_size = int(con.execute("PRAGMA page_size").fetchone()[0])
                pages = limit // page_size
                if pages < 6:
                    raise EmbeddingCacheError("storage cap below cache schema size")
                if con.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] > pages:
                    raise EmbeddingCacheError("cache exceeds configured page limit")
                con.execute("BEGIN IMMEDIATE")
                self._schema(con)
                try:
                    yield con
                except BaseException:
                    with contextlib.suppress(sqlite3.Error):
                        con.execute("ROLLBACK")
                    raise
                con.execute("COMMIT")
            finally:
                if con is not None:
                    with contextlib.suppress(sqlite3.Error):
                        con.close()

    _transaction = _write_transaction

    def _recover_corrupt(self) -> None:
        """Discard and recreate the derived DB under an exclusive partition lock.

        The exclusive lock coordinates concurrent processes: no live connection
        is reading the old file while it is unlinked and replaced.
        """
        with self._partition_lock(shared=False):
            self._discard()
            self._prepare_db()

    def _run_read_operation(
        self,
        operation: Callable[[sqlite3.Connection | None], _T],
    ) -> _T:
        """Run one read-only cache operation with bounded corruption recovery."""
        for attempt in range(2):
            try:
                with self._read_transaction() as con:
                    return operation(con)
            except sqlite3.OperationalError as exc:
                errcode = getattr(exc, "sqlite_errorcode", None)
                if errcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise EmbeddingCacheError(
                        f"cache database is busy: {exc}"
                    ) from exc
                if attempt == 0 and errcode in (
                    sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
                ):
                    self._recover_corrupt()
                    continue
                raise EmbeddingCacheError(
                    f"cache database cannot be read: {exc}"
                ) from exc
            except sqlite3.DatabaseError as exc:
                if attempt == 0:
                    self._recover_corrupt()
                    continue
                raise EmbeddingCacheError(
                    f"cache database cannot be read: {exc}"
                ) from exc
        raise EmbeddingCacheError("cache database cannot be opened")  # pragma: no cover

    def _run_operation(
        self,
        operation: Callable[[sqlite3.Connection], _T],
    ) -> _T:
        """Run one idempotent write cache operation with bounded corruption recovery."""
        for attempt in range(2):
            try:
                with self._write_transaction() as con:
                    return operation(con)
            except sqlite3.OperationalError as exc:
                errcode = getattr(exc, "sqlite_errorcode", None)
                if errcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise EmbeddingCacheError(
                        f"cache database is busy: {exc}"
                    ) from exc
                if attempt == 0 and errcode in (
                    sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
                ):
                    self._recover_corrupt()
                    continue
                raise EmbeddingCacheError(
                    f"cache database cannot be read: {exc}"
                ) from exc
            except sqlite3.DatabaseError as exc:
                if attempt == 0:
                    self._recover_corrupt()
                    continue
                raise EmbeddingCacheError(
                    f"cache database cannot be read: {exc}"
                ) from exc
        raise EmbeddingCacheError("cache database cannot be opened")  # pragma: no cover

    @staticmethod
    def _clock(con: sqlite3.Connection) -> int:
        try:
            row = con.execute("SELECT value FROM meta WHERE key='clock'").fetchone()
        except sqlite3.DatabaseError:
            return 0
        if row is None or isinstance(row[0], bool):
            return 0
        try:
            value = int(row[0])
        except (TypeError, ValueError):
            return 0
        return value if 0 <= value < 2**62 else 0

    @staticmethod
    def _set_clock(con: sqlite3.Connection, value: int) -> None:
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            value = 0
        con.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('clock', ?)",
            (str(value),),
        )

    def _is_near_capacity(self, entries: int, total_bytes: int, db_bytes: int, db_limit: int) -> bool:
        return (
            entries * _WATERMARK_DENOMINATOR >= self.max_entries * _WATERMARK_NUMERATOR
            or total_bytes * _WATERMARK_DENOMINATOR >= self.max_bytes * _WATERMARK_NUMERATOR
            or db_bytes * _WATERMARK_DENOMINATOR >= db_limit * _WATERMARK_NUMERATOR
        )

    def get_many(
        self,
        keys: Sequence[str],
        *,
        dimension: int = model.DIM,
        policy: str | None = None,
    ) -> dict[str, NDArray[np.float32]]:
        import numpy as np

        if not isinstance(dimension, int) or isinstance(dimension, bool) or dimension < 1:
            raise EmbeddingRequestError("dimension must be a positive integer")
        if policy is not None:
            _check_digest(policy, "policy")
        unique: list[str] = []
        for key in keys:
            if not isinstance(key, str):
                raise EmbeddingRequestError("embedding key must be text")
            if _SHA256_RE.fullmatch(key) is not None:
                unique.append(key)
        unique = list(reversed(dict.fromkeys(reversed(unique))))
        if not unique:
            return {}
        expected_nbytes = dimension * 4
        epoch_stride = max(1, self.max_entries // 16)

        def _has_tables(con: sqlite3.Connection, *names: str) -> bool:
            marks = ",".join("?" for _ in names)
            present = con.execute(
                f"SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ({marks})",
                names,
            ).fetchall()
            return len(present) == len(names)

        def read_operation(
            con: sqlite3.Connection | None, requested_keys: Sequence[str] = unique,
        ) -> tuple[
            dict[str, NDArray[np.float32]],
            list[str],
            list[str],
            bool,
            dict[str, object] | None,
        ]:
            if con is None:
                return {}, [], [], False, None
            db_limit = self._db_limit()
            if not _has_tables(con, "meta", "vectors"):
                return {}, [], [], False, None
            meta_rows = dict(
                con.execute(
                    "SELECT key, value FROM meta "
                    "WHERE key IN ('schema_version', 'clock', 'entry_count', 'total_bytes')"
                ).fetchall()
            )
            if meta_rows.get("schema_version") != str(CACHE_SCHEMA_VERSION):
                return {}, [], [], False, None

            def _parse_nonneg_meta(key: str) -> tuple[int, bool]:
                raw = meta_rows.get(key)
                if raw is None or isinstance(raw, bool):
                    return 0, True
                try:
                    val = int(raw)
                except (TypeError, ValueError):
                    return 0, True
                if not 0 <= val < 2**62:
                    return 0, True
                return val, False

            clock, clock_bad = _parse_nonneg_meta("clock")
            entries, entries_bad = _parse_nonneg_meta("entry_count")
            total_bytes, bytes_bad = _parse_nonneg_meta("total_bytes")
            needs_meta_repair = clock_bad or entries_bad or bytes_bad
            try:
                db_bytes = os.lstat(self.db_path).st_size
            except OSError:
                db_bytes = 0
            near_capacity = self._is_near_capacity(entries, total_bytes, db_bytes, db_limit)
            near_event: dict[str, object] | None = (
                {
                    "profile": self.profile,
                    "entries": entries,
                    "max_entries": self.max_entries,
                    "bytes": total_bytes,
                    "max_bytes": self.max_bytes,
                    "db_bytes": db_bytes,
                    "max_db_bytes": db_limit,
                }
                if near_capacity
                else None
            )

            found: dict[str, NDArray[np.float32]] = {}
            matched_last_used: dict[str, int] = {}
            invalid: list[str] = []
            for start in range(0, len(requested_keys), 900):
                chunk = requested_keys[start:start + 900]
                marks = ",".join("?" for _ in chunk)
                rows = con.execute(
                    "SELECT key, policy, dim, dtype, vector, nbytes, last_used, checksum FROM vectors "
                    f"WHERE key IN ({marks})",
                    tuple(chunk),
                ).fetchall()
                # Input keys and any supplied policy were validated once above.
                requested = set(chunk)
                checked: list[tuple[str, bytes, int]] = []
                for key, row_policy, dim_value, dtype, blob, nbytes, last_used, checksum in rows:
                    valid = (
                        isinstance(key, str) and key in requested
                        and isinstance(row_policy, str)
                        and (row_policy == policy if policy is not None
                             else _SHA256_RE.fullmatch(row_policy) is not None)
                        and type(dim_value) is int and dim_value == dimension
                        and dtype == "float32"
                        and type(nbytes) is int and nbytes == expected_nbytes
                        and isinstance(blob, bytes) and len(blob) == expected_nbytes
                        and isinstance(checksum, bytes)
                        and checksum == _vector_checksum(key, row_policy, dimension, blob)
                    )
                    if not valid:
                        invalid.append(str(key))
                        continue
                    checked.append((key, blob, last_used))

                # The verified byte count fixes the shape. Check finiteness in
                # one NumPy pass per bounded SQL chunk, then detach each hit.
                if checked:
                    packed = b"".join(row[1] for row in checked)
                    matrix = np.frombuffer(packed, dtype="<f4").reshape(len(checked), dimension)
                    finite = np.isfinite(matrix).all(axis=1)
                    for index, (key, _, last_used) in enumerate(checked):
                        if not finite[index]:
                            invalid.append(key)
                            continue
                        found[key] = matrix[index].astype(np.float32, copy=True)
                        if near_capacity:
                            matched_last_used[key] = (
                                last_used if type(last_used) is int and last_used >= 0 else 0
                            )

            stale_keys: list[str] = []
            if near_capacity and matched_last_used:
                stale_keys = [
                    key
                    for key in requested_keys
                    if key in matched_last_used and (clock - matched_last_used[key]) >= epoch_stride
                ]
            return found, invalid, stale_keys, needs_meta_repair, near_event

        found, invalid, stale_keys, needs_meta_repair, near_event = (
            self._run_read_operation(read_operation)
        )
        if near_event is not None:
            self.last_near_capacity_event = near_event
            from learning_os.store.diagnostics import tracer

            tracer.emit_event(
                "embedding_cache.near_capacity",
                stage="embedding_cache",
                attrs=near_event,
            )
        if not invalid and not stale_keys and not needs_meta_repair:
            return found

        def upgrade_operation(con: sqlite3.Connection) -> None:
            if invalid:
                # A concurrent reader may have repaired the row since our read.
                # Only discard rows still invalid under the write lock.
                still_invalid = read_operation(con, invalid)[1]
                for start in range(0, len(still_invalid), 900):
                    chunk = still_invalid[start:start + 900]
                    marks = ",".join("?" for _ in chunk)
                    con.execute(f"DELETE FROM vectors WHERE key IN ({marks})", tuple(chunk))
                self._recompute_capacity_meta(con)
            if stale_keys:
                clock = self._clock(con) + 1
                for start in range(0, len(stale_keys), 900):
                    chunk = stale_keys[start:start + 900]
                    marks = ",".join("?" for _ in chunk)
                    con.execute(
                        f"UPDATE vectors SET last_used=? WHERE key IN ({marks})",
                        (clock, *chunk),
                    )
                self._set_clock(con, clock)

        self._run_operation(upgrade_operation)
        return found

    def put_many(
        self,
        vectors: Mapping[str, NDArray[np.float32]] | Sequence[tuple[str, NDArray[np.float32]]],
        *,
        policy: str,
        dimension: int | None = None,
        access_order: Sequence[str] = (),
    ) -> None:
        import numpy as np

        if dimension is not None and (
            not isinstance(dimension, int) or isinstance(dimension, bool) or dimension < 1
        ):
            raise EmbeddingRequestError("dimension must be a positive integer")
        items = list(vectors.items()) if isinstance(vectors, Mapping) else list(vectors)
        if not items:
            return
        _check_digest(policy, "policy")
        prepared: list[tuple[str, int, bytes, int]] = []
        for key, raw in items:
            _check_digest(key, "embedding key")
            matrix = np.asarray(raw)
            if matrix.dtype.kind not in ("f", "i", "u"):
                raise EmbeddingRequestError("embedding vector must be numeric")
            vector = matrix.astype("<f4", copy=False).reshape(-1)
            if dimension is not None and int(vector.size) != dimension:
                raise EmbeddingRequestError(
                    f"embedding vector has dimension {int(vector.size)}, "
                    f"expected {dimension}"
                )
            nbytes = int(vector.nbytes)
            if nbytes < 4 or nbytes > self.max_bytes:
                continue
            if not np.isfinite(vector).all():
                raise EmbeddingRequestError("refusing to cache a non-finite vector")
            prepared.append((key, int(vector.size), vector.tobytes(), nbytes))
        if not prepared:
            return
        by_key = {row[0]: row for row in prepared}
        order = list(reversed(dict.fromkeys(reversed([*(r[0] for r in prepared), *access_order]))))
        for key in order:
            _check_digest(key, "embedding key")

        def operation(con: sqlite3.Connection) -> None:
            # Budget the live rows before inserting. VACUUM cannot reclaim
            # live rows. Also enforce SQLite's hard page ceiling per connection.
            page_size = int(con.execute("PRAGMA page_size").fetchone()[0])
            pages = int(con.execute("PRAGMA max_page_count").fetchone()[0])
            budget = max(0, pages - 6) * page_size // 2
            con.execute(
                "DELETE FROM vectors WHERE typeof(nbytes) != 'integer' "
                "OR nbytes != length(vector) OR nbytes <= 0 "
                "OR typeof(last_used) != 'integer' OR last_used < 0"
            )
            # A miss at the start of a mixed request must not evict later
            # hits just because misses finish after the lookup. Reserve space
            # in last-use order before inserting any vector blobs.
            clock = self._clock(con)
            existing = dict(con.execute(
                "SELECT key,nbytes FROM vectors ORDER BY last_used DESC,key DESC"
            ))
            remaining = budget
            logical = self.max_bytes
            keep: set[str] = set()
            for key in (*reversed(order), *existing):
                if key in keep:
                    continue
                size = by_key[key][3] if key in by_key else existing.get(key)
                if size is None:
                    continue
                if size + 256 > remaining or size > logical or len(keep) == self.max_entries:
                    break
                remaining -= size + 256
                logical -= size
                keep.add(key)
            con.executemany("DELETE FROM vectors WHERE key=?", (
                (key,) for key in existing if key not in keep
            ))
            for key in order:
                if key not in keep:
                    continue
                clock += 1
                if key not in by_key:
                    con.execute("UPDATE vectors SET last_used=? WHERE key=?", (clock, key))
                    continue
                _, dim, blob, nbytes = by_key[key]
                con.execute(
                    "INSERT OR REPLACE INTO vectors"
                    "(key, policy, dim, dtype, vector, nbytes, last_used, checksum) "
                    "VALUES(?, ?, ?, 'float32', ?, ?, ?, ?)",
                    (key, policy, dim, sqlite3.Binary(blob), nbytes, clock,
                     _vector_checksum(key, policy, dim, blob)),
                )
            self._set_clock(con, clock)
            kept_bytes = sum(
                by_key[key][3] if key in by_key else int(existing[key])
                for key in keep
            )
            self._set_capacity_meta(con, len(keep), kept_bytes)

        self._run_operation(operation)
        self._maybe_compact()

    def _maybe_compact(self) -> None:
        """Reclaim free pages only past a threshold, never on every operation."""
        try:
            with self._partition_lock(shared=False):
                if self._db_limit() < self.max_db_bytes:
                    return  # Do not allocate a VACUUM copy alongside a rollback DB.
                self._prepare_db()
                con = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
                try:
                    con.execute("PRAGMA busy_timeout=1000")
                    page_count = int(con.execute("PRAGMA page_count").fetchone()[0])
                    page_size = int(con.execute("PRAGMA page_size").fetchone()[0])
                    free_pages = int(con.execute("PRAGMA freelist_count").fetchone()[0])
                    db_bytes = page_count * page_size
                    free_bytes = free_pages * page_size
                    needs = (
                        db_bytes > self.max_db_bytes
                        or (free_pages >= _DEFAULT_FREE_PAGE_THRESHOLD
                            and free_bytes * 4 >= max(1, db_bytes))
                    )
                    if needs:
                        con.execute("VACUUM")
                finally:
                    with contextlib.suppress(sqlite3.Error):
                        con.close()
        except (OSError, sqlite3.Error, EmbeddingCacheError):
            # Maintenance is best-effort and never fails a cache write.
            return

    def delete_keys(self, keys: Sequence[str]) -> int:
        unique: list[str] = []
        for key in keys:
            if not isinstance(key, str):
                raise EmbeddingRequestError("embedding key must be text")
            if _SHA256_RE.fullmatch(key) is not None:
                unique.append(key)
        unique = list(dict.fromkeys(unique))
        if not unique:
            return 0

        def operation(con: sqlite3.Connection) -> int:
            deleted = 0
            for start in range(0, len(unique), 900):
                chunk = unique[start:start + 900]
                marks = ",".join("?" for _ in chunk)
                cursor = con.execute(
                    f"DELETE FROM vectors WHERE key IN ({marks})", tuple(chunk)
                )
                deleted += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
            if deleted:
                self._recompute_capacity_meta(con)
            return deleted

        return self._run_operation(operation)

    def gc(
        self,
        *,
        keep_keys: set[str] | None = None,
        policy: str | None = None,
    ) -> int:
        if policy is not None:
            _check_digest(policy, "policy")

        def operation(con: sqlite3.Connection) -> int:
            if keep_keys is not None and not keep_keys:
                cursor = con.execute("DELETE FROM vectors")
                self._set_capacity_meta(con, 0, 0)
                return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
            rows = con.execute("SELECT key, policy FROM vectors").fetchall()
            stale = [
                str(key) for key, row_policy in rows
                if (keep_keys is not None and str(key) not in keep_keys)
                or (policy is not None and str(row_policy) != policy)
            ]
            deleted = 0
            for start in range(0, len(stale), 900):
                chunk = stale[start:start + 900]
                marks = ",".join("?" for _ in chunk)
                cursor = con.execute(
                    f"DELETE FROM vectors WHERE key IN ({marks})", tuple(chunk)
                )
                deleted += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
            if deleted:
                self._recompute_capacity_meta(con)
            return deleted

        return self._run_operation(operation)

    def stats(self) -> dict[str, object]:
        def operation(con: sqlite3.Connection | None) -> tuple[int, int]:
            if con is None:
                return 0, 0
            has_vectors = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vectors' LIMIT 1"
            ).fetchone()
            if has_vectors is None:
                return 0, 0
            row = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(nbytes), 0) FROM vectors"
            ).fetchone()
            entries = int(row[0]) if row else 0
            nbytes = int(row[1]) if row else 0
            return entries, nbytes

        entries, nbytes = self._run_read_operation(operation)
        try:
            db_bytes = os.lstat(self.db_path).st_size
        except OSError:
            db_bytes = 0
        return {
            "entries": entries,
            "bytes": nbytes,
            "max_entries": self.max_entries,
            "max_bytes": self.max_bytes,
            "max_db_bytes": self.max_db_bytes,
            "db_bytes": db_bytes,
            "schema_version": CACHE_SCHEMA_VERSION,
        }


class SharedCanonicalCache(PersistentEmbeddingCache):
    """Owner-only shared canonical vector store gated by auth scope AND full input provenance.

    Stored under ``<reading-memory>/derived/embeddings/shared-canonical/<store_hash>/``
    with owner-only ``0700``/``0600`` non-symlink checks.  Every item admitted to read
    or write MUST pass both authorized canonical reader-scope verification and full
    ``CanonicalInputProvenance`` verification; private card records or unverified
    inputs are refused fail-closed with ``EmbeddingCachePermissionError``.
    """

    def __init__(
        self,
        core_root: Path,
        *,
        authorization: str | None = None,
        max_entries: int | None = None,
        max_bytes: int | None = None,
        max_db_bytes: int | None = None,
    ) -> None:
        auth = authorization_scope() if authorization is None else authorization
        if not is_authorized_canonical_scope(auth):
            raise EmbeddingCachePermissionError(
                f"authorization scope {auth!r} is not permitted to access shared-canonical"
            )
        super().__init__(
            core_root,
            profile="shared-canonical",
            authorization=auth,
            max_entries=max_entries,
            max_bytes=max_bytes,
            max_db_bytes=max_db_bytes,
        )
        self.shared_root = self.derived_root / "shared-canonical"
        shared_payload = json.dumps(
            {"store_root": str(self.store_root)},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        self.partition = self.shared_root / hashlib.sha256(shared_payload).hexdigest()
        self.db_path = self.partition / _DB_FILENAME
        self.recovery_lock_path = self.partition / _RECOVERY_LOCK_NAME

    def _prepare_dirs(self) -> None:
        self._verify_owner_dir(self.store_root, "reading-memory root")
        self._ensure_owner_dir(self.derived_root.parent, "derived root")
        self._ensure_owner_dir(self.derived_root, "embeddings root")
        self._ensure_owner_dir(self.shared_root, "shared-canonical root")
        self._ensure_owner_dir(self.partition, "shared-canonical partition")

    def put_many(
        self,
        vectors: Mapping[str, NDArray[np.float32]] | Sequence[tuple[str, NDArray[np.float32]]],
        *,
        policy: str,
        dimension: int | None = None,
        access_order: Sequence[str] = (),
    ) -> None:
        del vectors, policy, dimension, access_order
        raise EmbeddingCachePermissionError(
            "direct put_many() is forbidden on SharedCanonicalCache; use embed_canonical_items()"
        )

    def _put_verified_many(
        self,
        vectors: Mapping[str, NDArray[np.float32]] | Sequence[tuple[str, NDArray[np.float32]]],
        *,
        policy: str,
        dimension: int | None = None,
        access_order: Sequence[str] = (),
    ) -> None:
        super().put_many(
            vectors,
            policy=policy,
            dimension=dimension,
            access_order=access_order,
        )

    def verify_items(
        self,
        items: Sequence[CanonicalEmbeddingItem],
        *,
        text_prefix: str | None = None,
    ) -> list[EmbeddingItem]:
        """Verify authorization, on-disk SHA-256 digests, and exact derivation for every item."""
        if not is_authorized_canonical_scope(self.authorization):
            raise EmbeddingCachePermissionError(
                f"authorization scope {self.authorization!r} is not permitted"
            )
        return _verify_canonical_items(items, core_root=self.core_root, text_prefix=text_prefix)


def _verify_canonical_items(
    items: Sequence[CanonicalEmbeddingItem],
    *,
    core_root: Path,
    text_prefix: str | None = None,
) -> list[EmbeddingItem]:
    """Fail-closed verification binding canonical files -> SHA-256 -> derived section/text.

    Every unique referenced file is opened with ``O_NOFOLLOW`` and SHA-256 verified
    against live disk bytes once per call (eliminating 108x redundant concept-file
    reads and YAML parses while keeping identical on-disk byte verification).
    """
    if text_prefix is None:
        prefixes = _ALLOWED_CANONICAL_PREFIXES
    else:
        if not isinstance(text_prefix, str) or text_prefix not in _ALLOWED_CANONICAL_PREFIXES:
            raise EmbeddingCachePermissionError(
                f"canonical text_prefix {text_prefix!r} is not an allowed encoder prefix"
            )
        prefixes = (text_prefix,)

    resolved_core = Path(os.path.realpath(core_root))
    reading_root = Path(os.path.realpath(resolved_core.parent / "reading-memory"))
    materials_root = Path(os.path.realpath(resolved_core.parent / "materials"))
    allowed_roots = (
        resolved_core / "knowledge",
        resolved_core / "curriculum",
        resolved_core / "sources",
        materials_root,
    )
    concepts_file = resolved_core / "knowledge" / "concepts.yaml"
    concepts_dir = resolved_core / "knowledge" / "concepts"
    bypass_cache = os.environ.get(NO_CACHE_ENV) == "1"

    verified_source_memo: dict[ProvenanceFile, tuple[Path, bytes]] = {}
    verified_concept_memo: dict[ProvenanceFile, tuple[Path, bytes]] = {}
    parsed_concepts_memo: dict[tuple[Path, str], dict[str, Mapping[str, object]]] = {}
    # prov -> (admissible_frozenset, includes_generic, lazy_body_or_none)
    admissible_by_prov: dict[
        CanonicalInputProvenance, tuple[frozenset[tuple[str, str, str, str]], bool, str | None]
    ] = {}
    verified: list[EmbeddingItem] = []

    previous: CanonicalInputProvenance | None = None
    renew_root = False
    for entry in items:
        if not isinstance(entry, CanonicalEmbeddingItem):
            raise EmbeddingCachePermissionError(
                "shared-canonical requires CanonicalEmbeddingItem with verified provenance"
            )
        if not isinstance(entry.item, EmbeddingItem):
            raise EmbeddingCachePermissionError(
                "shared-canonical item payload must be an EmbeddingItem"
            )
        if entry.item.field.startswith("record:card:"):
            raise EmbeddingCachePermissionError(
                "private card fields are forbidden in shared-canonical"
            )
        # A document repeats the same frozen provenance object for all
        # its sections. Share only this structural check within that run.
        # Aliases and distinct objects still undergo independent resolution.
        if previous is not None and entry.provenance is previous:
            prov = previous
            renew_root = True
        else:
            prov = _validate_canonical_provenance_structure(
                entry.provenance, resolved_core=resolved_core
            )
            previous = (
                prov if type(prov) is CanonicalInputProvenance and prov.core_root == str(resolved_core)
                else None
            )
        state = admissible_by_prov.get(prov)
        if state is None:
            # Always verify real on-disk bytes & SHA-256 via O_NOFOLLOW once per unique file.
            v_files: list[tuple[Path, bytes]] = []
            for pf in prov.files:
                pair = verified_source_memo.get(pf)
                if pair is None:
                    pair = _verify_provenance_file(
                        pf,
                        label="source file",
                        allowed_roots=allowed_roots,
                        reading_root=reading_root,
                    )
                    verified_source_memo[pf] = pair
                v_files.append(pair)
            v_concepts: list[tuple[Path, bytes]] = []
            for cf in prov.concept_files:
                pair = verified_concept_memo.get(cf)
                if pair is None:
                    pair = _verify_provenance_file(
                        cf,
                        label="concept file",
                        allowed_roots=allowed_roots,
                        reading_root=reading_root,
                        concepts_file=concepts_file,
                        concepts_dir=concepts_dir,
                    )
                    verified_concept_memo[cf] = pair
                v_concepts.append(pair)

            cache_key = (str(resolved_core), prov, text_prefix)
            cached_entry: tuple[frozenset[tuple[str, str, str, str]], bool] | None = None
            if not bypass_cache:
                with _VERIFIED_DERIVATION_LOCK:
                    cached_entry = _VERIFIED_DERIVATION_CACHE.get(cache_key)
                    if cached_entry is not None:
                        _VERIFIED_DERIVATION_CACHE.move_to_end(cache_key)
            if cached_entry is not None:
                admissible_set, has_generic = cached_entry
                state = (admissible_set, has_generic, None)
            else:
                admissible_set, lazy_body = _derive_from_verified_bytes(
                    prov,
                    v_files,
                    v_concepts,
                    resolved_core=resolved_core,
                    prefixes=prefixes,
                    include_generic=False,
                    parsed_concepts_cache=parsed_concepts_memo,
                )
                has_generic = lazy_body is None
                state = (admissible_set, has_generic, lazy_body)
                if not bypass_cache:
                    with _VERIFIED_DERIVATION_LOCK:
                        _VERIFIED_DERIVATION_CACHE[cache_key] = (admissible_set, has_generic)
                        _VERIFIED_DERIVATION_CACHE.move_to_end(cache_key)
                        while len(_VERIFIED_DERIVATION_CACHE) > _MAX_VERIFIED_DERIVATION_ENTRIES:
                            _VERIFIED_DERIVATION_CACHE.popitem(last=False)
            admissible_by_prov[prov] = state

        admissible_set, has_generic, lazy_body = state
        candidate_tuple = (
            entry.item.field,
            entry.item.record_digest,
            entry.item.chunk,
            entry.item.text,
        )
        if candidate_tuple not in admissible_set:
            if not has_generic:
                # Lazily expand generic markdown_sections only if a non-T1 item arrives.
                if lazy_body is None:
                    v_files_full = [verified_source_memo[pf] for pf in prov.files]
                    v_concepts_full = [verified_concept_memo[cf] for cf in prov.concept_files]
                    full_set, _ = _derive_from_verified_bytes(
                        prov,
                        v_files_full,
                        v_concepts_full,
                        resolved_core=resolved_core,
                        prefixes=prefixes,
                        include_generic=True,
                        parsed_concepts_cache=parsed_concepts_memo,
                    )
                else:
                    generic_sections = markdown_sections(normalize_record_text(lazy_body))
                    full_set = admissible_set | frozenset(
                        _admissible_section_items("note", generic_sections, prefixes=prefixes)
                    )
                admissible_set = full_set
                state = (admissible_set, True, None)
                admissible_by_prov[prov] = state
                if not bypass_cache:
                    cache_key = (str(resolved_core), prov, text_prefix)
                    with _VERIFIED_DERIVATION_LOCK:
                        _VERIFIED_DERIVATION_CACHE[cache_key] = (admissible_set, True)
                        _VERIFIED_DERIVATION_CACHE.move_to_end(cache_key)
            if candidate_tuple not in admissible_set:
                raise EmbeddingCachePermissionError(
                    f"canonical embedding item for {prov.record_id!r} does not match "
                    "verified derivation from canonical source files"
                )
        verified.append(entry.item)
    if renew_root and Path(os.path.realpath(resolved_core)) != resolved_core:
        raise EmbeddingCachePermissionError("canonical provenance core_root mismatch")
    return verified


def open_canonical_vector_cache(
    core_root: Path,
    *,
    authorization: str | None = None,
    max_entries: int | None = None,
    max_bytes: int | None = None,
    max_db_bytes: int | None = None,
) -> tuple[SharedCanonicalCache | None, str | None]:
    """Open the shared canonical cache or fail closed to memory-only with a safe diagnostic."""
    try:
        cache = SharedCanonicalCache(
            core_root,
            authorization=authorization,
            max_entries=max_entries,
            max_bytes=max_bytes,
            max_db_bytes=max_db_bytes,
        )
        cache._prepare()
        return cache, None
    except (EmbeddingCacheError, OSError, ValueError) as exc:
        return None, f"canonical embedding cache unavailable ({type(exc).__name__})"


def embed_canonical_items(
    embedder: Embedder,
    items: Sequence[CanonicalEmbeddingItem],
    *,
    core_root: Path,
    authorization: str | None = None,
    identity: EmbeddingIdentity | None = None,
    memory_cache: VectorLRU | None = None,
    persistent_cache: SharedCanonicalCache | None = None,
    persist: bool = True,
    no_cache: bool | None = None,
    batch_rows: int = CLIENT_BATCH_ROWS,
    batch_bytes: int = CLIENT_BATCH_BYTES,
    split: bool = True,
    diagnostic: str | None = None,
    text_prefix: str | None = None,
) -> EmbeddingOutcome:
    """Embed provenance-verified canonical record texts through shared-canonical.

    Always verifies authorization scope, actual on-disk SHA-256 digests, and exact
    derivation from verified canonical source files for every item before any read
    or write, raising ``EmbeddingCachePermissionError`` fail-closed on any violation.
    """
    auth = authorization_scope() if authorization is None else authorization
    if not is_authorized_canonical_scope(auth):
        raise EmbeddingCachePermissionError(
            f"authorization scope {auth!r} is not permitted for canonical embedding"
        )
    resolved_core = Path(core_root).resolve()
    if persistent_cache is not None:
        if not isinstance(persistent_cache, SharedCanonicalCache):
            raise EmbeddingCachePermissionError(
                "embed_canonical_items requires SharedCanonicalCache when persistent_cache is given"
            )
        verified_items = persistent_cache.verify_items(items, text_prefix=text_prefix)
    else:
        verified_items = _verify_canonical_items(
            items, core_root=resolved_core, text_prefix=text_prefix
        )
    return _embed_items_core(
        embedder,
        verified_items,
        identity=identity,
        memory_cache=memory_cache,
        persistent_cache=persistent_cache,
        persist=persist,
        no_cache=no_cache,
        batch_rows=batch_rows,
        batch_bytes=batch_bytes,
        split=split,
        diagnostic=diagnostic,
        allow_canonical_write=True,
    )


def open_private_cache(
    core_root: Path,
    *,
    profile: str = "default",
    authorization: str | None = None,
    max_entries: int | None = None,
    max_bytes: int | None = None,
    max_db_bytes: int | None = None,
) -> tuple[PersistentEmbeddingCache | None, str | None]:
    """Open the private cache or fail closed to memory-only with a safe diagnostic."""
    try:
        cache = PersistentEmbeddingCache(
            core_root,
            profile=profile,
            authorization=authorization,
            max_entries=max_entries,
            max_bytes=max_bytes,
            max_db_bytes=max_db_bytes,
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
    if isinstance(persistent_cache, SharedCanonicalCache):
        raise EmbeddingCachePermissionError(
            "SharedCanonicalCache cannot be passed directly to embed_items(); "
            "use embed_canonical_items()"
        )
    return _embed_items_core(
        embedder,
        items,
        identity=identity,
        memory_cache=memory_cache,
        persistent_cache=persistent_cache,
        persist=persist,
        no_cache=no_cache,
        batch_rows=batch_rows,
        batch_bytes=batch_bytes,
        split=split,
        diagnostic=diagnostic,
        allow_canonical_write=False,
    )


def _embed_items_core(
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
    allow_canonical_write: bool = False,
) -> EmbeddingOutcome:
    """Internal implementation shared by private and provenance-verified canonical paths."""
    import numpy as np

    from learning_os.store.materials.retrieval_contract import timed_phase

    current = identity or default_identity()
    policy = current.policy_digest()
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
        keys.append(_key_for_policy(
            policy, field=item.field, record_digest=item.record_digest,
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
        with timed_phase("embedding_cache_lookup"):
            snapshot = memory_cache.snapshot(keys)
    persistent_snapshot: dict[str, NDArray[np.float32]] = {}
    current_diagnostic = diagnostic
    if persistent_cache is not None and persist and not bypass:
        missing_for_persistent = [key for key in keys if key not in snapshot]
        try:
            with timed_phase("embedding_cache_lookup"):
                persistent_snapshot = persistent_cache.get_many(
                    missing_for_persistent,
                    dimension=current.dimension,
                    policy=policy,
                )
        except (OSError, EmbeddingCacheError) as exc:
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
            with timed_phase("embedding_compute"):
                raw = _embedder_rows(embedder, batch_texts, current)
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
            if isinstance(persistent_cache, SharedCanonicalCache):
                if not allow_canonical_write:
                    raise EmbeddingCachePermissionError(
                        "unverified write to SharedCanonicalCache refused"
                    )
                persistent_cache._put_verified_many(
                    fresh,
                    access_order=keys,
                    policy=policy,
                    dimension=current.dimension,
                )
            else:
                persistent_cache.put_many(
                    fresh,
                    access_order=keys,
                    policy=policy,
                    dimension=current.dimension,
                )
        except (OSError, EmbeddingCacheError) as exc:
            current_diagnostic = f"private embedding cache unavailable ({type(exc).__name__})"
    row_hits = sum(
        1 for key in keys if key in snapshot or key in persistent_snapshot
    )
    unique_persistent_hits = sum(
        1 for key in dict.fromkeys(keys) if key in persistent_snapshot and key not in snapshot
    )
    return EmbeddingOutcome(
        vectors=assembled,
        ordered_keys=tuple(keys),
        hits=row_hits,
        misses=len(keys) - row_hits,
        embedded_rows=embedded_rows,
        batches=batches,
        no_cache=bypass,
        persistent_hits=unique_persistent_hits,
        persistent_misses=len(missing_map),
        diagnostic=current_diagnostic,
    )
