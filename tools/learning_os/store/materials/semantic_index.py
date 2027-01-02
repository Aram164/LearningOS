"""Read-only semantic generations over the verified PDF page-text cache."""

from __future__ import annotations

import atexit
import hashlib
import heapq
import io
import json
import mmap
import os
import re
import sqlite3
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from learning_os.domain.validation import TEXT_CACHE_TOP_DIR
from learning_os.store.derived.cache_registry import register_cache_clear as _register_cache_clear
from learning_os.store.materials import machine_read
from learning_os.store.materials import semantic_chunks as policy
from learning_os.store.materials import semantic_model as model
from learning_os.store.materials.pdf_text import (
    CACHE_EXTRACTOR,
    cache_index,
    cache_page_path,
    page_hashes,
)
from learning_os.store.private_journal import canonical_json_bytes

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

SemanticStatus = Literal["current", "missing", "stale", "model-missing", "runtime-missing"]
OfflineVerification = Literal["verified", "unverified", "failed"]
GENERATION_PREFIX = f"vec-e5small-{model.MODEL_REVISION[:8]}-"
VECTOR_BYTES = model.DIM * 4
SEMANTIC_BUILDER = "semantic-2"
VERIFIER_POLICY_VERSION = "semantic-verification-v1"
MMAP_BUNDLE_VERSION = "1"
DISABLE_MMAP_ENV = "LOS_DISABLE_SEMANTIC_MMAP"
MMAP_VERIFY_ENV = "LOS_SEMANTIC_MMAP_VERIFY"
NO_CACHE_ENV = "LOS_NO_CACHE"
SQLITE_CACHE_BYTES_ENV = "LOS_SEMANTIC_SQLITE_CACHE_BYTES"
#: Default generation-local byte ceiling for SQLite fallback document matrices
#: (256 MiB: holds the current ~194 MiB corpus with zero warm reloads while
#: bounding peak retention on multi-fold corpus growth or tight test limits).
DEFAULT_SQLITE_MATRIX_CACHE_BYTES = 256 * 1024 * 1024
SQLITE_STREAM_BATCH_DOCS = 64
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_GENERATION = re.compile(re.escape(GENERATION_PREFIX) + r"[a-f0-9]{16}\.sqlite3\Z")
_BUNDLE_TAG = re.compile(r"^[a-f0-9]{8,16}\Z")
CacheStats = dict[str, tuple[int, int]]


class MmapBundleError(ValueError):
    """Trusted-publication mmap vector bundle failed integrity or boundary checks."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _is_valid_bundle_name_for_generation(db_path: Path, bundle_name: str) -> bool:
    if "/" in bundle_name or "\\" in bundle_name or ".." in bundle_name:
        return False
    stem = db_path.stem
    if bundle_name == f"{stem}.bundle":
        return True
    prefix = f"{stem}."
    suffix = ".bundle"
    if not (bundle_name.startswith(prefix) and bundle_name.endswith(suffix)):
        return False
    tag = bundle_name[len(prefix) : -len(suffix)]
    return _BUNDLE_TAG.fullmatch(tag) is not None


def bundle_dir_path(generation: Path) -> Path:
    """Sibling read-only mmap bundle directory bound to a SQLite semantic generation."""
    if generation.is_file() and not generation.is_symlink():
        try:
            with read_generation(generation) as con:
                row = con.execute(
                    "SELECT value FROM meta WHERE key = 'mmap_bundle_name'"
                ).fetchone()
            if (
                row is not None
                and isinstance(row[0], str)
                and _is_valid_bundle_name_for_generation(generation, row[0])
            ):
                return generation.parent / row[0]
        except (OSError, sqlite3.Error):
            pass
    return generation.with_suffix(".bundle")


class Embedder(policy.TokenCounter, Protocol):
    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]: ...


class HashEmbedder:
    """Deterministic word-vector stub for tests that do not load model artifacts."""

    def encode(self, text: str) -> tuple[list[int], list[tuple[int, int]]]:
        terms = list(re.finditer(r"\S+", text))
        return list(range(len(terms))), [(match.start(), match.end()) for match in terms]

    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]:
        import numpy as np

        matrix = np.zeros((len(texts), model.DIM), dtype=np.float32)
        for row, text in enumerate(texts):
            for term in re.findall(r"\w+", text.casefold()):
                if term in {"query", "passage"}:
                    continue
                digest = hashlib.sha256(term.encode()).digest()
                col = int.from_bytes(digest[:4], "little") % model.DIM
                matrix[row, col] += 1
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        np.divide(matrix, np.maximum(norms, np.float32(1e-12)), out=matrix)
        return matrix


@dataclass(frozen=True)
class CacheDocument:
    sha256: str
    page_count: int
    pages_sha256_digest: str


@dataclass(frozen=True)
class IndexIdentity:
    sha256: str
    model_chunk_sha256: str

    @property
    def filename(self) -> str:
        return f"{GENERATION_PREFIX}{self.sha256[:16]}.sqlite3"


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _texts_digest(hashes: list[str], readings: Mapping[int, str]) -> str:
    """Names the texts a document's vectors stand for: its page files, then its scans as read."""
    own = _digest(hashes)
    return f"{own}+{_digest(sorted(readings.items()))}" if any(readings.values()) else own


def same_page_files(one: str, other: str) -> bool:
    """Whether two text digests differ in nothing but the readings of scanned pages."""
    return one.partition("+")[0] == other.partition("+")[0]


def encoder_policy() -> dict[str, object]:
    return {
        "model_id": model.MODEL_ID,
        "model_sha256": model.MODEL_SHA256,
        "revision": model.MODEL_REVISION,
        "tokenizer_sha256": model.TOKENIZER_SHA256,
        "pooling": model.POOLING,
        "normalization": model.NORMALIZE,
        "query_prefix": model.QUERY_PREFIX,
        "passage_prefix": model.PASSAGE_PREFIX,
        "max_tokens": model.MAX_TOKENS,
        "truncation": model.TRUNCATION,
        "dimension": model.DIM,
        "chunks": {
            "version": policy.CHUNK_POLICY_VERSION,
            "window": policy.WINDOW,
            "stride": policy.STRIDE,
            "min_page_tokens": policy.MIN_PAGE_TOKENS,
            "whitespace": policy.WHITESPACE,
        },
    }


def index_identity(docs: Sequence[CacheDocument]) -> IndexIdentity:
    encoder = encoder_policy()
    members = sorted((doc.sha256, doc.pages_sha256_digest) for doc in docs)
    # A new reader or builder invalidates the generation. Matching model,
    # chunk policy and page bytes still permit reuse of individual vectors.
    policy_id = {**encoder, "builder": SEMANTIC_BUILDER, "reader": CACHE_EXTRACTOR}
    return IndexIdentity(_digest({**policy_id, "text_cache": _digest(members)}), _digest(encoder))


def get_semantic_base_dir(repo_root: Path) -> Path:
    return repo_root / "generated" / "material-semantic"


def text_cache_dir(repo_root: Path) -> Path:
    return repo_root / "generated" / TEXT_CACHE_TOP_DIR


def cache_stats(cache_dir: Path) -> CacheStats:
    if not cache_dir.is_dir():
        return {}
    stats: CacheStats = {}
    for entry in cache_dir.iterdir():
        if not _SHA.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        record = entry / "index.json"
        try:
            if record.is_symlink():
                continue
            stat = record.stat()
            stats[entry.name] = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            stats[entry.name] = (-1, -1)
    return stats


def cache_documents(cache_dir: Path, stats: Mapping[str, tuple[int, int]]) -> list[CacheDocument]:
    docs = []
    for sha in sorted(stats):
        record = cache_index(cache_dir, sha)
        if record is None or record.get("extractor") != CACHE_EXTRACTOR:
            continue
        count, recorded = record.get("pages"), record.get("pages_sha256")
        if type(count) is not int or count < 0 or not isinstance(recorded, list):
            continue
        hashes = page_hashes(cache_dir, sha, count, validate_utf8=True)
        if hashes is not None and hashes == recorded:
            readings = machine_read.readings(cache_dir / sha)
            docs.append(CacheDocument(sha, count, _texts_digest(hashes, readings)))
    return docs


@dataclass(frozen=True)
class BoundPages:
    """The texts one document was indexed from."""

    cache_dir: Path
    sha256: str
    hashes: list[str]
    readings: dict[int, str]

    def text(self, page: int) -> str | None:
        """The words a page is found by; None when its file is not the indexed one."""
        if not 1 <= page <= len(self.hashes):
            return None
        try:
            data = cache_page_path(self.cache_dir, self.sha256, page).read_bytes()
            if hashlib.sha256(data).hexdigest() != self.hashes[page - 1]:
                return None
            return machine_read.searchable(data.decode("utf-8"), self.readings.get(page, ""))
        except (OSError, UnicodeError):
            return None


def bound_pages(cache_dir: Path, sha: str, pages_digest: str) -> BoundPages | None:
    record = cache_index(cache_dir, sha)
    if record is None or record.get("extractor") != CACHE_EXTRACTOR:
        return None
    hashes = record.get("pages_sha256")
    if (not isinstance(hashes, list) or type(record.get("pages")) is not int
            or record["pages"] != len(hashes)):
        return None
    readings = machine_read.readings(cache_dir / sha)
    if _texts_digest(hashes, readings) != pages_digest:
        return None
    return BoundPages(cache_dir, sha, hashes, readings)


def generation_files(base_dir: Path) -> list[Path]:
    if not base_dir.is_dir() or base_dir.is_symlink():
        return []
    files = []
    for path in base_dir.iterdir():
        try:
            if _GENERATION.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                files.append((path.stat().st_mtime_ns, path.name, path))
        except FileNotFoundError:
            # A concurrent publisher may prune the old generation after the listing.
            continue
    return [path for _, _, path in sorted(files, reverse=True)]


@contextmanager
def read_generation(path: Path) -> Iterator[sqlite3.Connection]:
    uri = path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        yield con
    finally:
        con.close()


def verification_path(generation: Path) -> Path:
    identity_prefix = generation.stem.removeprefix(GENERATION_PREFIX)
    return generation.with_name(f"verified-{identity_prefix}.json")


@dataclass(frozen=True)
class GenerationStat:
    generation_device: int
    generation_inode: int
    generation_size: int
    generation_mtime_ns: int
    generation_ctime_ns: int

    @classmethod
    def read(cls, path: Path) -> GenerationStat:
        stat = path.stat()
        return cls(stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def offline_verification(
    generation: Path, identity: str, expected_stat: GenerationStat | None = None,
) -> OfflineVerification:
    """Report a prior verification bound to the current file stat and policy."""
    sidecar = verification_path(generation)
    try:
        if sidecar.is_symlink():
            return "unverified"
        result = json.loads(sidecar.read_text(encoding="utf-8"))
        stat = GenerationStat.read(generation)
    except (OSError, ValueError):
        return "unverified"
    if expected_stat is not None and stat != expected_stat:
        return "unverified"
    if (not isinstance(result, dict) or result.get("identity") != identity
            or result.get("verifier_policy_version") != VERIFIER_POLICY_VERSION
            or any(result.get(key) != value for key, value in asdict(stat).items())):
        return "unverified"
    digest = result.get("generation_sha256")
    if not isinstance(digest, str) or not _SHA.fullmatch(digest):
        return "unverified"
    if result.get("all_ok") is True:
        return "verified"
    if result.get("all_ok") is False:
        return "failed"
    return "unverified"


@dataclass(frozen=True)
class DensePage:
    sha256: str
    page_no: int
    char_start: int
    char_end: int
    score: float
    verified_text: str = field(default="", repr=False, compare=False)

    @property
    def snippet(self) -> str:
        text = policy.collapse_page(self.verified_text)
        return text[self.char_start:min(self.char_end, self.char_start + 200)]


def verify_dense_pages(
    cache_dir: Path, candidates: Sequence[DensePage], document_digests: Mapping[str, str],
) -> tuple[list[DensePage], int]:
    """Drop every candidate from a rejected document and reuse the exact verified snippet bytes."""
    bound: dict[str, BoundPages | None] = {}
    rejected: set[str] = set()
    verified = []
    for candidate in candidates:
        sha = candidate.sha256
        if sha not in bound:
            bound[sha] = bound_pages(cache_dir, sha, document_digests[sha])
        pages = bound[sha]
        text = pages.text(candidate.page_no) if pages is not None else None
        if text is None:
            rejected.add(sha)
            continue
        verified.append(replace(candidate, verified_text=text))
    return [candidate for candidate in verified if candidate.sha256 not in rejected], len(rejected)


@dataclass(frozen=True)
class _DocumentMatrix:
    page_nos: NDArray[np.int32]
    page_starts: NDArray[np.int32]
    page_ends: NDArray[np.int32]
    char_starts: NDArray[np.int32]
    char_ends: NDArray[np.int32]
    vectors: NDArray[np.float32]


def _build_document_matrix(
    positions: NDArray[np.int32],
    vectors: NDArray[np.float32],
) -> _DocumentMatrix:
    import numpy as np

    count = int(positions.shape[0])
    if count == 0:
        empty_i32 = np.empty(0, dtype=np.int32)
        return _DocumentMatrix(
            page_nos=empty_i32,
            page_starts=empty_i32,
            page_ends=empty_i32,
            char_starts=empty_i32,
            char_ends=empty_i32,
            vectors=vectors,
        )
    pages = positions[:, 0]
    if count == 1:
        starts = np.zeros(1, dtype=np.int32)
    else:
        changes = np.flatnonzero(pages[1:] != pages[:-1]) + 1
        starts = np.empty(int(changes.size) + 1, dtype=np.int32)
        starts[0] = 0
        starts[1:] = changes
    ends = np.empty_like(starts)
    ends[:-1] = starts[1:]
    ends[-1] = count
    return _DocumentMatrix(
        page_nos=np.ascontiguousarray(pages[starts], dtype=np.int32),
        page_starts=starts,
        page_ends=ends,
        char_starts=np.ascontiguousarray(positions[:, 1], dtype=np.int32),
        char_ends=np.ascontiguousarray(positions[:, 2], dtype=np.int32),
        vectors=vectors,
    )


_FdStat = tuple[int, int, int, int, int]


def _fd_stat_tuple(fd: int) -> _FdStat:
    st = os.fstat(fd)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _sha256_fd(fd: int, expected_size: int) -> str:
    hasher = hashlib.sha256()
    offset = 0
    while offset < expected_size:
        chunk = os.pread(fd, min(65536, expected_size - offset), offset)
        if not chunk:
            raise MmapBundleError("size_mismatch", "unexpected EOF while hashing mmap bundle file")
        hasher.update(chunk)
        offset += len(chunk)
    trailing = os.pread(fd, 1, offset)
    if trailing:
        raise MmapBundleError("size_mismatch", "file grew beyond expected byte size while hashing")
    return hasher.hexdigest()


def _parse_npy_view(
    mm: mmap.mmap,
    *,
    expected_dtype_descr: str,
    expected_shape: tuple[int, int],
    label: str,
) -> NDArray[np.float32] | NDArray[np.int32]:
    import numpy as np
    from numpy.lib import format as np_format

    total_len = len(mm)
    if total_len < 16:
        raise MmapBundleError("header_invalid", f"{label}: file shorter than .npy header")
    header_probe = io.BytesIO(mm[: min(total_len, 4096)])
    try:
        version = np_format.read_magic(header_probe)
        if version == (1, 0):
            shape, fortran_order, dtype = np_format.read_array_header_1_0(header_probe)
        elif version == (2, 0):
            shape, fortran_order, dtype = np_format.read_array_header_2_0(header_probe)
        else:
            raise MmapBundleError("header_invalid", f"{label}: unsupported .npy version {version}")
    except MmapBundleError:
        raise
    except (OSError, ValueError) as exc:
        raise MmapBundleError("header_invalid", f"{label}: invalid .npy header: {exc}") from exc
    if fortran_order:
        raise MmapBundleError("header_invalid", f"{label}: Fortran-order array is not supported")
    if dtype.str != expected_dtype_descr:
        raise MmapBundleError(
            "shape_mismatch",
            f"{label}: expected dtype {expected_dtype_descr!r}, got {dtype.str!r}",
        )
    if tuple(shape) != expected_shape:
        raise MmapBundleError(
            "shape_mismatch",
            f"{label}: expected shape {expected_shape}, got {tuple(shape)}",
        )
    data_offset = header_probe.tell()
    expected_bytes = expected_shape[0] * expected_shape[1] * dtype.itemsize
    if data_offset + expected_bytes != total_len:
        raise MmapBundleError(
            "size_mismatch",
            f"{label}: payload bytes mismatch ({total_len - data_offset} != {expected_bytes})",
        )
    arr = np.ndarray(
        shape=expected_shape,
        dtype=dtype,
        buffer=mm,
        offset=data_offset,
    )
    arr.flags.writeable = False
    return arr


@dataclass
class _MmapBundleHandle:
    db_path: Path
    generation_stat: GenerationStat
    vectors_fd: int
    positions_fd: int
    slices_fd: int
    vectors_fstat: _FdStat
    positions_fstat: _FdStat
    slices_fstat: _FdStat
    vectors_mmap: mmap.mmap | None
    positions_mmap: mmap.mmap | None
    vectors: NDArray[np.float32] | None
    positions: NDArray[np.int32] | None
    doc_slices: dict[str, tuple[int, int]]
    full_sha256_verified: bool
    closed: bool = False
    _os_close: Callable[[int], None] = field(default=os.close, repr=False)

    def verify_open_fds(self) -> bool:
        if self.closed:
            return False
        try:
            if GenerationStat.read(self.db_path) != self.generation_stat:
                return False
            return (
                _fd_stat_tuple(self.vectors_fd) == self.vectors_fstat
                and _fd_stat_tuple(self.positions_fd) == self.positions_fstat
                and _fd_stat_tuple(self.slices_fd) == self.slices_fstat
            )
        except OSError:
            return False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        # Release NumPy views before closing mmaps without importing modules during shutdown.
        self.vectors = None
        self.positions = None
        for mm in (self.vectors_mmap, self.positions_mmap):
            if mm is not None:
                try:
                    mm.close()
                except (OSError, BufferError):
                    pass
        self.vectors_mmap = None
        self.positions_mmap = None
        close_fd = self._os_close
        for fd in (self.vectors_fd, self.positions_fd, self.slices_fd):
            try:
                close_fd(fd)
            except OSError:
                pass

    def __del__(self) -> None:
        self.close()


def _open_verified_mmap_bundle(
    db_path: Path,
    generation_stat: GenerationStat,
    meta: Mapping[str, str],
    *,
    full_sha256: bool,
    bundle_dir: Path | None = None,
) -> _MmapBundleHandle:
    import numpy as np

    version = meta.get("mmap_bundle_version")
    bundle_name = meta.get("mmap_bundle_name")
    if version != MMAP_BUNDLE_VERSION or not isinstance(bundle_name, str) or not bundle_name:
        raise MmapBundleError("meta_missing", "SQLite meta declares no compatible mmap bundle")
    if (
        "/" in bundle_name
        or "\\" in bundle_name
        or ".." in bundle_name
        or (bundle_dir is None and not _is_valid_bundle_name_for_generation(db_path, bundle_name))
    ):
        raise MmapBundleError("meta_missing", f"invalid mmap_bundle_name {bundle_name!r}")
    required_keys = (
        "mmap_vectors_sha256",
        "mmap_vectors_bytes",
        "mmap_positions_sha256",
        "mmap_positions_bytes",
        "mmap_slices_sha256",
        "mmap_slices_bytes",
    )
    for key in required_keys:
        if key not in meta:
            raise MmapBundleError("meta_missing", f"SQLite meta missing {key}")
    try:
        expected_chunks = int(meta["chunks"])
        expected_sizes = {
            "vectors.npy": int(meta["mmap_vectors_bytes"]),
            "positions.npy": int(meta["mmap_positions_bytes"]),
            "slices.json": int(meta["mmap_slices_bytes"]),
        }
    except (KeyError, ValueError) as exc:
        raise MmapBundleError("meta_missing", f"invalid mmap size metadata: {exc}") from exc
    expected_hashes = {
        "vectors.npy": meta["mmap_vectors_sha256"],
        "positions.npy": meta["mmap_positions_sha256"],
        "slices.json": meta["mmap_slices_sha256"],
    }
    for fname, digest in expected_hashes.items():
        if not _SHA.fullmatch(digest):
            raise MmapBundleError("meta_missing", f"invalid SHA-256 metadata for {fname}")

    target_dir = bundle_dir if bundle_dir is not None else (db_path.parent / bundle_name)
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    dir_flags = open_flags | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(target_dir, dir_flags)
    except FileNotFoundError as exc:
        raise MmapBundleError("missing", f"mmap bundle missing: {target_dir}") from exc
    except OSError as exc:
        reason = "symlink" if exc.errno in (40, 62) else "missing"  # ELOOP on Linux/macOS
        raise MmapBundleError(reason, f"cannot open mmap bundle directory: {exc}") from exc

    opened_fds: list[int] = []
    mmaps: list[mmap.mmap] = []
    try:
        dir_st = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_st.st_mode):
            raise MmapBundleError("symlink", "mmap bundle path is not a directory")
        if dir_st.st_uid != os.getuid():
            raise MmapBundleError("owner_mismatch", "mmap bundle directory not owned by user")
        if stat.S_IMODE(dir_st.st_mode) & 0o222:
            raise MmapBundleError(
                "writable_mode",
                f"mmap bundle directory must be read-only (mode {oct(stat.S_IMODE(dir_st.st_mode))})",
            )

        file_fds: dict[str, int] = {}
        file_stats: dict[str, _FdStat] = {}
        for fname in ("vectors.npy", "positions.npy", "slices.json"):
            try:
                fd = os.open(fname, open_flags, dir_fd=dir_fd)
            except OSError as exc:
                reason = "symlink" if exc.errno in (40, 62) else "missing"
                raise MmapBundleError(reason, f"cannot open {fname}: {exc}") from exc
            opened_fds.append(fd)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise MmapBundleError("symlink", f"{fname} is not a regular file")
            if st.st_nlink != 1:
                raise MmapBundleError("symlink", f"{fname} must not be hardlinked")
            if st.st_uid != os.getuid():
                raise MmapBundleError("owner_mismatch", f"{fname} not owned by user")
            if stat.S_IMODE(st.st_mode) & 0o222:
                raise MmapBundleError(
                    "writable_mode",
                    f"{fname} must be read-only (mode {oct(stat.S_IMODE(st.st_mode))})",
                )
            if st.st_size != expected_sizes[fname]:
                raise MmapBundleError(
                    "size_mismatch",
                    f"{fname}: byte size {st.st_size} != expected {expected_sizes[fname]}",
                )
            if full_sha256:
                actual_hash = _sha256_fd(fd, expected_sizes[fname])
                if actual_hash != expected_hashes[fname]:
                    raise MmapBundleError(
                        "sha256_mismatch",
                        f"{fname}: SHA-256 mismatch ({actual_hash} != {expected_hashes[fname]})",
                    )
            file_fds[fname] = fd
            file_stats[fname] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

        # Ensure the SQLite generation did not change while opening the sibling bundle.
        if GenerationStat.read(db_path) != generation_stat:
            raise MmapBundleError("fd_changed", "SQLite generation changed while opening mmap bundle")

        # Read and validate slices.json from its verified fd.
        slices_raw = os.pread(file_fds["slices.json"], expected_sizes["slices.json"], 0)
        try:
            slices_doc = json.loads(slices_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise MmapBundleError("slices_invalid", f"invalid slices.json: {exc}") from exc
        if (
            not isinstance(slices_doc, dict)
            or slices_doc.get("schema_version") != 1
            or slices_doc.get("identity") != meta.get("identity")
            or slices_doc.get("dim") != model.DIM
            or slices_doc.get("chunk_count") != expected_chunks
            or not isinstance(slices_doc.get("docs"), list)
        ):
            raise MmapBundleError("slices_invalid", "slices.json metadata does not match SQLite meta")
        doc_slices: dict[str, tuple[int, int]] = {}
        cursor = 0
        for row in slices_doc["docs"]:
            if (
                not isinstance(row, list)
                or len(row) != 3
                or not isinstance(row[0], str)
                or not isinstance(row[1], int)
                or not isinstance(row[2], int)
                or isinstance(row[1], bool)
                or isinstance(row[2], bool)
                or row[1] != cursor
                or row[2] < row[1]
                or row[2] > expected_chunks
                or row[0] in doc_slices
            ):
                raise MmapBundleError("slices_invalid", "malformed or non-contiguous doc slice entry")
            doc_slices[row[0]] = (row[1], row[2])
            cursor = row[2]
        if cursor != expected_chunks:
            raise MmapBundleError("slices_invalid", "slices.json coverage disagrees with chunk_count")

        vec_mm = mmap.mmap(file_fds["vectors.npy"], 0, access=mmap.ACCESS_READ)
        mmaps.append(vec_mm)
        pos_mm = mmap.mmap(file_fds["positions.npy"], 0, access=mmap.ACCESS_READ)
        mmaps.append(pos_mm)
        vectors = _parse_npy_view(
            vec_mm,
            expected_dtype_descr="<f4",
            expected_shape=(expected_chunks, model.DIM),
            label="vectors.npy",
        )
        positions = _parse_npy_view(
            pos_mm,
            expected_dtype_descr="<i4",
            expected_shape=(expected_chunks, 3),
            label="positions.npy",
        )
        if full_sha256 and expected_chunks > 0 and not bool(np.isfinite(vectors).all()):
            raise MmapBundleError("nonfinite", "vectors.npy contains non-finite floats")

        handle = _MmapBundleHandle(
            db_path=db_path,
            generation_stat=generation_stat,
            vectors_fd=file_fds["vectors.npy"],
            positions_fd=file_fds["positions.npy"],
            slices_fd=file_fds["slices.json"],
            vectors_fstat=file_stats["vectors.npy"],
            positions_fstat=file_stats["positions.npy"],
            slices_fstat=file_stats["slices.json"],
            vectors_mmap=vec_mm,
            positions_mmap=pos_mm,
            vectors=vectors,  # type: ignore[arg-type]
            positions=positions,  # type: ignore[arg-type]
            doc_slices=doc_slices,
            full_sha256_verified=full_sha256,
        )
        # Ownership of file_fds and mmaps transferred to handle; close only dir_fd.
        opened_fds.clear()
        mmaps.clear()
        return handle
    finally:
        for mm in mmaps:
            try:
                mm.close()
            except (OSError, BufferError):
                pass
        for fd in opened_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.close(dir_fd)
        except OSError:
            pass


def verify_mmap_bundle(
    generation: Path,
    *,
    bundle_dir: Path | None = None,
) -> dict[str, object]:
    """Full cryptographic SHA-256 and structure verification of a generation's mmap bundle."""
    stamp = GenerationStat.read(generation)
    with read_generation(generation) as con:
        meta = {str(k): str(v) for k, v in con.execute("SELECT key, value FROM meta")}
    if "mmap_bundle_name" not in meta:
        return {"present": False}
    handle = _open_verified_mmap_bundle(
        generation, stamp, meta, full_sha256=True, bundle_dir=bundle_dir
    )
    try:
        assert handle.vectors is not None
        return {
            "present": True,
            "bundle_name": meta["mmap_bundle_name"],
            "chunks": int(handle.vectors.shape[0]),
            "documents": len(handle.doc_slices),
            "full_sha256_verified": True,
        }
    finally:
        handle.close()


def _sqlite_cache_byte_limit() -> int:
    raw = os.environ.get(SQLITE_CACHE_BYTES_ENV, "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return DEFAULT_SQLITE_MATRIX_CACHE_BYTES


def _document_matrix_bytes(doc: _DocumentMatrix) -> int:
    return int(
        doc.vectors.nbytes
        + doc.page_nos.nbytes
        + doc.page_starts.nbytes
        + doc.page_ends.nbytes
        + doc.char_starts.nbytes
        + doc.char_ends.nbytes
    )


@dataclass
class _MatrixCache:
    scope_by_sha: OrderedDict[str, _DocumentMatrix] = field(default_factory=OrderedDict)
    loaded: set[str] = field(default_factory=set)
    empty_docs: set[str] = field(default_factory=set)
    sqlite_bytes: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    mmap_handle: _MmapBundleHandle | None = None
    mmap_rejected: str | None = None
    using_mmap: bool = False

    def drop_mmap(self, reason: str) -> None:
        if self.mmap_handle is not None:
            self.mmap_handle.close()
            self.mmap_handle = None
        if self.using_mmap:
            self.scope_by_sha.clear()
            self.loaded.clear()
            self.empty_docs.clear()
            self.sqlite_bytes = 0
            self.using_mmap = False
        self.mmap_rejected = reason

    def put_sqlite_doc(
        self,
        sha: str,
        doc: _DocumentMatrix,
        *,
        max_bytes: int,
        allow_evict: bool = True,
    ) -> bool:
        """Insert a SQLite-decoded matrix under the byte budget, evicting LRU with loaded."""
        doc_bytes = _document_matrix_bytes(doc)
        if doc_bytes > max_bytes:
            # Oversized single document bypasses cache without evicting healthy working set.
            return False
        prior = self.scope_by_sha.pop(sha, None)
        if prior is not None:
            self.sqlite_bytes = max(0, self.sqlite_bytes - _document_matrix_bytes(prior))
        if not allow_evict and (self.sqlite_bytes + doc_bytes) > max_bytes:
            if prior is not None:
                self.scope_by_sha[sha] = prior
                self.sqlite_bytes += _document_matrix_bytes(prior)
            return False
        while self.scope_by_sha and (self.sqlite_bytes + doc_bytes) > max_bytes:
            evicted_sha, evicted_doc = self.scope_by_sha.popitem(last=False)
            self.loaded.discard(evicted_sha)
            self.sqlite_bytes = max(0, self.sqlite_bytes - _document_matrix_bytes(evicted_doc))
        self.scope_by_sha[sha] = doc
        self.loaded.add(sha)
        self.empty_docs.discard(sha)
        self.sqlite_bytes += doc_bytes
        return True


class _MatrixCacheSlot:
    """Single-slot generation cache that closes evicted mmap handles immediately."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: tuple[Path, GenerationStat] | None = None
        self._value: _MatrixCache | None = None

    def __call__(self, path: Path, generation_stat: GenerationStat) -> _MatrixCache:
        key = (path, generation_stat)
        with self._lock:
            if self._key == key and self._value is not None:
                return self._value
            old = self._value
            fresh = _MatrixCache()
            self._key = key
            self._value = fresh
        if old is not None:
            with old.lock:
                old.drop_mmap("evicted")
        return fresh

    def cache_clear(self) -> None:
        with self._lock:
            old = self._value
            self._key = None
            self._value = None
        if old is not None:
            with old.lock:
                old.drop_mmap("cleared")


_matrix_cache = _MatrixCacheSlot()


def clear_semantic_index_caches() -> None:
    """Drop cached semantic index metadata and close any pinned mmap file descriptors."""
    _matrix_cache.cache_clear()
    _index_header.cache_clear()
    _embedded_pages.cache_clear()
    _changed_identity.cache_clear()


_register_cache_clear("semantic_index", clear_semantic_index_caches)
atexit.register(clear_semantic_index_caches)


def _emit_mmap_diagnostic(reason: str, detail: str) -> None:
    from learning_os.store.diagnostics import tracer

    tracer.emit_event(
        "semantic_index.mmap_fallback",
        stage="semantic_index",
        attrs={"reason": reason, "detail": detail[:160]},
    )


@dataclass(frozen=True)
class SemanticIndex:
    path: Path
    generation_stat: GenerationStat
    identity: str
    docs: Mapping[str, str]

    def embedded_pages(self) -> Mapping[str, int]:
        return _embedded_pages(self.path, self.generation_stat)

    def ensure_verified_mmap(self) -> bool:
        """Verify and pin the mmap bundle with full SHA-256 once (e.g. inside Stage 3 ml_worker)."""
        if os.environ.get(DISABLE_MMAP_ENV) == "1":
            return False
        cache = _matrix_cache(self.path, self.generation_stat)
        with cache.lock:
            if (
                cache.mmap_handle is not None
                and cache.mmap_handle.full_sha256_verified
                and cache.mmap_handle.verify_open_fds()
            ):
                return True
            if cache.mmap_handle is not None:
                cache.drop_mmap("reverify")
            cache.mmap_rejected = None
            meta, _, _ = _index_header(self.path, self.generation_stat)
            try:
                handle = _open_verified_mmap_bundle(
                    self.path, self.generation_stat, meta, full_sha256=True
                )
            except MmapBundleError as exc:
                cache.drop_mmap(exc.reason)
                _emit_mmap_diagnostic(exc.reason, str(exc))
                return False
            cache.mmap_handle = handle
            cache.using_mmap = True
            cache.scope_by_sha.clear()
            cache.loaded.clear()
            cache.empty_docs.clear()
            cache.sqlite_bytes = 0
            return True

    def _prepare_cache_mode(
        self,
        cache: _MatrixCache,
        *,
        force_sqlite: bool,
    ) -> _MmapBundleHandle | None:
        mmap_disabled = force_sqlite or os.environ.get(DISABLE_MMAP_ENV) == "1"
        need_full = (
            os.environ.get(NO_CACHE_ENV) == "1"
            or os.environ.get(MMAP_VERIFY_ENV) == "full"
        )
        if mmap_disabled and cache.using_mmap:
            cache.drop_mmap("disabled")
        if not mmap_disabled:
            if cache.mmap_handle is not None:
                if not cache.mmap_handle.verify_open_fds():
                    cache.drop_mmap("fd_changed")
                    _emit_mmap_diagnostic("fd_changed", "mmap fd stat changed")
                elif need_full and not cache.mmap_handle.full_sha256_verified:
                    cache.drop_mmap("upgrade_full_verify")
                    cache.mmap_rejected = None
            if cache.mmap_handle is None and cache.mmap_rejected is None:
                meta, _, _ = _index_header(self.path, self.generation_stat)
                if "mmap_bundle_name" in meta:
                    try:
                        handle = _open_verified_mmap_bundle(
                            self.path,
                            self.generation_stat,
                            meta,
                            full_sha256=need_full,
                        )
                    except MmapBundleError as exc:
                        cache.drop_mmap(exc.reason)
                        _emit_mmap_diagnostic(exc.reason, str(exc))
                    else:
                        cache.mmap_handle = handle
                        cache.using_mmap = True
                        cache.scope_by_sha.clear()
                        cache.loaded.clear()
                        cache.empty_docs.clear()
                        cache.sqlite_bytes = 0
                else:
                    cache.mmap_rejected = "meta_missing"
        return cache.mmap_handle

    def _matrices(
        self,
        allowed: set[str],
        dead: set[str],
        *,
        force_sqlite: bool = False,
    ) -> Iterator[tuple[str, _DocumentMatrix]]:
        import numpy as np

        cache = _matrix_cache(self.path, self.generation_stat)
        eligible_sorted = sorted((allowed & self.docs.keys()) - dead)
        if not eligible_sorted:
            return
        with cache.lock:
            mmap_handle = self._prepare_cache_mode(cache, force_sqlite=force_sqlite)
            if (
                mmap_handle is not None
                and mmap_handle.vectors is not None
                and mmap_handle.positions is not None
            ):
                missing = [sha for sha in eligible_sorted if sha not in cache.loaded]
                if missing:
                    h_positions = mmap_handle.positions
                    h_vectors = mmap_handle.vectors
                    for sha in missing:
                        span = mmap_handle.doc_slices.get(sha)
                        if span is None:
                            cache.empty_docs.add(sha)
                        else:
                            start, end = span
                            cache.scope_by_sha[sha] = _build_document_matrix(
                                h_positions[start:end],
                                h_vectors[start:end],
                            )
                        cache.loaded.add(sha)
                mmap_items = [
                    (sha, cache.scope_by_sha[sha])
                    for sha in eligible_sorted
                    if sha in cache.scope_by_sha
                ]
            else:
                mmap_items = None

        if mmap_items is not None:
            yield from mmap_items
            return

        # SQLite fallback: stream document-by-document through the byte-bounded LRU so
        # at most one uncached document matrix lives in local memory at a time.
        # Scan-aware eviction guard: once this scan already has ``max_bytes`` resident
        # in cache, stream tail documents without evicting the cached prefix so repeated
        # oversized scans avoid LRU thrashing while small shifting scopes still evict.
        max_bytes = _sqlite_cache_byte_limit()
        with cache.lock:
            scan_resident_bytes = sum(
                _document_matrix_bytes(cache.scope_by_sha[sha])
                for sha in eligible_sorted
                if sha in cache.scope_by_sha
            )
        scan_evict_budget = max(0, max_bytes - scan_resident_bytes)
        dead_json = json.dumps(sorted(dead))
        for batch_start in range(0, len(eligible_sorted), SQLITE_STREAM_BATCH_DOCS):
            batch_shas = eligible_sorted[batch_start : batch_start + SQLITE_STREAM_BATCH_DOCS]
            cached_batch: dict[str, _DocumentMatrix] = {}
            missing_batch: list[str] = []
            with cache.lock:
                for sha in batch_shas:
                    doc = cache.scope_by_sha.get(sha)
                    if doc is not None:
                        cache.scope_by_sha.move_to_end(sha)
                        cached_batch[sha] = doc
                    elif sha not in cache.empty_docs:
                        missing_batch.append(sha)

            if not missing_batch:
                for sha in batch_shas:
                    doc = cached_batch.pop(sha, None)
                    if doc is not None:
                        yield sha, doc
                continue

            missing_set = set(missing_batch)
            batch_pos = 0
            with read_generation(self.path) as con:
                rows = con.execute(
                    "SELECT sha256, page_no, char_start, char_end, vec FROM chunks "
                    "WHERE sha256 IN (SELECT value FROM json_each(?)) "
                    "AND sha256 NOT IN (SELECT value FROM json_each(?)) "
                    "ORDER BY sha256, page_no, chunk_id",
                    (json.dumps(missing_batch), dead_json),
                )
                for sha, group in groupby(rows, key=lambda row: str(row[0])):
                    positions: list[tuple[int, int, int]] = []
                    vectors: list[bytes] = []
                    for _, page, start, end, vector in group:
                        positions.append((int(page), int(start), int(end)))
                        vectors.append(bytes(vector))
                    pos_arr = np.asarray(positions, dtype=np.int32).reshape(-1, 3)
                    matrix = np.frombuffer(b"".join(vectors), dtype="<f4").reshape(
                        -1, model.DIM
                    )
                    doc = _build_document_matrix(pos_arr, matrix)
                    doc_bytes = _document_matrix_bytes(doc)

                    skipped_empty: list[str] = []
                    while batch_pos < len(batch_shas) and batch_shas[batch_pos] < sha:
                        prior_sha = batch_shas[batch_pos]
                        batch_pos += 1
                        prior_doc = cached_batch.pop(prior_sha, None)
                        if prior_doc is not None:
                            yield prior_sha, prior_doc
                        elif prior_sha in missing_set:
                            skipped_empty.append(prior_sha)

                    with cache.lock:
                        if not cache.using_mmap:
                            for empty_sha in skipped_empty:
                                cache.empty_docs.add(empty_sha)
                                cache.loaded.add(empty_sha)
                            allow_evict = doc_bytes <= scan_evict_budget
                            if (
                                cache.put_sqlite_doc(
                                    sha, doc, max_bytes=max_bytes, allow_evict=allow_evict
                                )
                                and allow_evict
                            ):
                                scan_evict_budget = max(0, scan_evict_budget - doc_bytes)

                    if batch_pos < len(batch_shas) and batch_shas[batch_pos] == sha:
                        batch_pos += 1
                    yield sha, doc

            tail_empty: list[str] = []
            while batch_pos < len(batch_shas):
                rem_sha = batch_shas[batch_pos]
                batch_pos += 1
                rem_doc = cached_batch.pop(rem_sha, None)
                if rem_doc is not None:
                    yield rem_sha, rem_doc
                elif rem_sha in missing_set:
                    tail_empty.append(rem_sha)
            if tail_empty:
                with cache.lock:
                    if not cache.using_mmap:
                        for empty_sha in tail_empty:
                            cache.empty_docs.add(empty_sha)
                            cache.loaded.add(empty_sha)

    def dense_pages(
        self, allowed: set[str], dead: set[str], query: NDArray[np.float32], k: int = 50,
    ) -> list[DensePage]:
        """Return the best chunk per page from the eligible scope, ranked by cosine."""
        import numpy as np

        if k <= 0:
            return []
        q = np.asarray(query, dtype=np.float32)
        for attempt in range(2):
            force_sqlite = attempt == 1
            # Min-heap of up to k winners keyed by (score, -doc_idx, -page_no) so the
            # root is always the worst current winner; tie-breaking matches
            # (-score, sha256, page_no) and first-max chunk per page bit-for-bit.
            top_heap: list[tuple[float, int, int, str, int, int, int]] = []
            nonfinite_mmap = False
            cache = _matrix_cache(self.path, self.generation_stat)
            for doc_idx, (sha, document) in enumerate(
                self._matrices(allowed, dead, force_sqlite=force_sqlite)
            ):
                page_count = int(document.page_starts.size)
                if page_count == 0:
                    continue
                scores = document.vectors @ q
                if not bool(np.isfinite(scores).all()):
                    if not force_sqlite and cache.using_mmap:
                        with cache.lock:
                            cache.drop_mmap("nonfinite")
                        _emit_mmap_diagnostic(
                            "nonfinite", "non-finite score detected from mmap bundle"
                        )
                        nonfinite_mmap = True
                        break
                page_scores = np.maximum.reduceat(scores, document.page_starts)
                if len(top_heap) >= k:
                    min_score = np.float32(top_heap[0][0])
                    cand_indices = np.flatnonzero(page_scores >= min_score)
                elif page_count > k:
                    kth = page_scores[np.argpartition(page_scores, page_count - k)[page_count - k]]
                    cand_indices = np.flatnonzero(page_scores >= kth)
                else:
                    cand_indices = np.arange(page_count, dtype=np.intp)
                for p_idx_raw in cand_indices:
                    p_idx = int(p_idx_raw)
                    score_f = float(page_scores[p_idx])
                    page_no = int(document.page_nos[p_idx])
                    rank_key = (score_f, -doc_idx, -page_no)
                    if len(top_heap) < k:
                        c_start = int(document.page_starts[p_idx])
                        c_end = int(document.page_ends[p_idx])
                        best_c = c_start + int(np.argmax(scores[c_start:c_end]))
                        heapq.heappush(
                            top_heap,
                            (
                                score_f,
                                -doc_idx,
                                -page_no,
                                sha,
                                page_no,
                                int(document.char_starts[best_c]),
                                int(document.char_ends[best_c]),
                            ),
                        )
                    elif rank_key > top_heap[0][:3]:
                        c_start = int(document.page_starts[p_idx])
                        c_end = int(document.page_ends[p_idx])
                        best_c = c_start + int(np.argmax(scores[c_start:c_end]))
                        heapq.heapreplace(
                            top_heap,
                            (
                                score_f,
                                -doc_idx,
                                -page_no,
                                sha,
                                page_no,
                                int(document.char_starts[best_c]),
                                int(document.char_ends[best_c]),
                            ),
                        )
            if nonfinite_mmap:
                continue
            top_heap.sort(key=lambda row: (-row[0], row[3], row[4]))
            return [
                DensePage(sha, page_no, char_start, char_end, score_f)
                for score_f, _neg_doc, _neg_page, sha, page_no, char_start, char_end in top_heap
            ]
        return []


@lru_cache(maxsize=1)
def _index_header(
    path: Path, generation_stat: GenerationStat,
) -> tuple[dict[str, str], CacheStats, dict[str, str]]:
    with read_generation(path) as con:
        meta = {str(key): str(value) for key, value in con.execute("SELECT key, value FROM meta")}
        stats = {str(sha): (int(size), int(mtime))
                 for sha, size, mtime in con.execute("SELECT sha256, size, mtime_ns FROM cache_records")}
        docs = dict(con.execute("SELECT sha256, pages_sha256_digest FROM docs"))
    return meta, stats, docs


@lru_cache(maxsize=1)
def _embedded_pages(path: Path, generation_stat: GenerationStat) -> dict[str, int]:
    with read_generation(path) as con:
        return dict(con.execute("SELECT sha256, COUNT(DISTINCT page_no) FROM chunks GROUP BY sha256"))


def generation_metadata(path: Path) -> Mapping[str, str]:
    meta, _, _ = _index_header(path, GenerationStat.read(path))
    return meta


def _cache_dir_full_stats(
    cache_dir: Path,
) -> tuple[tuple[str, int, int, int, int, int], ...]:
    if not cache_dir.is_dir():
        return ()
    rows: list[tuple[str, int, int, int, int, int]] = []
    for entry in cache_dir.iterdir():
        if not _SHA.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        record = entry / "index.json"
        try:
            st = record.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            rows.append((entry.name, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        except OSError:
            rows.append((entry.name, -1, -1, -1, -1, -1))
    rows.sort()
    return tuple(rows)


@lru_cache(maxsize=1)
def _changed_identity(
    cache_dir: Path,
    full_stats: tuple[tuple[str, int, int, int, int, int], ...],
    model_chunk: str,
) -> str:
    compact = {sha: (size, mtime_ns) for sha, _dev, _ino, size, mtime_ns, _ctime in full_stats}
    return index_identity(cache_documents(cache_dir, compact)).sha256


def open_semantic_index(repo_root: Path) -> tuple[SemanticStatus, SemanticIndex | None]:
    """Report observable freshness without rebuilding or mutating the generation."""
    try:
        paths = generation_files(get_semantic_base_dir(repo_root))
        if not paths:
            return "missing", None
        path = paths[0]
        stamp = GenerationStat.read(path)
        meta, recorded, docs = _index_header(path, stamp)
        identity = meta["identity"]
        model_chunk = _digest(encoder_policy())
        if (meta.get("builder") != SEMANTIC_BUILDER or meta.get("reader") != CACHE_EXTRACTOR
                or meta["model_chunk_identity"] != model_chunk or not _SHA.fullmatch(identity)
                or path.name != f"{GENERATION_PREFIX}{identity[:16]}.sqlite3"):
            return "stale", None
        cache_dir = text_cache_dir(repo_root)
        live = cache_stats(cache_dir)
        if live != recorded and _changed_identity(cache_dir, _cache_dir_full_stats(cache_dir), model_chunk) != identity:
            return "stale", None
        if GenerationStat.read(path) != stamp:
            return "stale", None
        return "current", SemanticIndex(path, stamp, identity, docs)
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
        return "stale", None
