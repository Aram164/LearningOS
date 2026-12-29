"""Read-only semantic generations over the verified PDF page-text cache."""

from __future__ import annotations

import hashlib
import heapq
import json
import re
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from learning_os.domain.validation import TEXT_CACHE_TOP_DIR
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
VERIFIER_POLICY_VERSION = "semantic-verification-v1"
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_GENERATION = re.compile(re.escape(GENERATION_PREFIX) + r"[a-f0-9]{16}\.sqlite3\Z")
CacheStats = dict[str, tuple[int, int]]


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
    return IndexIdentity(_digest({**encoder, "text_cache": _digest(members)}), _digest(encoder))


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
            docs.append(CacheDocument(sha, count, _digest(hashes)))
    return docs


def bound_page_hashes(cache_dir: Path, sha: str, pages_digest: str) -> list[str] | None:
    record = cache_index(cache_dir, sha)
    if record is None or record.get("extractor") != CACHE_EXTRACTOR:
        return None
    hashes = record.get("pages_sha256")
    if (not isinstance(hashes, list) or type(record.get("pages")) is not int
            or record["pages"] != len(hashes) or _digest(hashes) != pages_digest):
        return None
    return hashes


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


def _verified_page_text(
    cache_dir: Path, candidate: DensePage, hashes: list[str] | None,
) -> str | None:
    if hashes is None or not 1 <= candidate.page_no <= len(hashes):
        return None
    path = cache_page_path(cache_dir, candidate.sha256, candidate.page_no)
    try:
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != hashes[candidate.page_no - 1]:
            return None
        return data.decode("utf-8")
    except (OSError, UnicodeError):
        return None


def verify_dense_pages(
    cache_dir: Path, candidates: Sequence[DensePage], document_digests: Mapping[str, str],
) -> tuple[list[DensePage], int]:
    """Drop every candidate from a rejected document and reuse the exact verified snippet bytes."""
    hashes: dict[str, list[str] | None] = {}
    rejected: set[str] = set()
    verified = []
    for candidate in candidates:
        sha = candidate.sha256
        if sha not in hashes:
            hashes[sha] = bound_page_hashes(cache_dir, sha, document_digests[sha])
        text = _verified_page_text(cache_dir, candidate, hashes[sha])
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


@dataclass
class _MatrixCache:
    scope_by_sha: dict[str, _DocumentMatrix] = field(default_factory=dict)
    loaded: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)


@lru_cache(maxsize=1)
def _matrix_cache(path: Path, generation_stat: GenerationStat) -> _MatrixCache:
    return _MatrixCache()


@dataclass(frozen=True)
class SemanticIndex:
    path: Path
    generation_stat: GenerationStat
    identity: str
    docs: Mapping[str, str]

    def embedded_pages(self) -> Mapping[str, int]:
        return _embedded_pages(self.path, self.generation_stat)

    def _matrices(self, allowed: set[str], dead: set[str]) -> list[tuple[str, _DocumentMatrix]]:
        import numpy as np

        cache = _matrix_cache(self.path, self.generation_stat)
        eligible = (allowed & self.docs.keys()) - dead
        with cache.lock:
            missing = eligible - cache.loaded
            if missing:
                # Only eligible rows reach the matrix, including on cold start.
                with read_generation(self.path) as con:
                    rows = con.execute(
                        "SELECT sha256, page_no, char_start, char_end, vec FROM chunks "
                        "WHERE sha256 IN (SELECT value FROM json_each(?)) "
                        "AND sha256 NOT IN (SELECT value FROM json_each(?)) "
                        "ORDER BY sha256, page_no, chunk_id",
                        (json.dumps(sorted(missing)), json.dumps(sorted(dead))),
                    )
                    for sha, group in groupby(rows, key=lambda row: str(row[0])):
                        positions: list[tuple[int, int, int]] = []
                        vectors: list[bytes] = []
                        for _, page, start, end, vector in group:
                            positions.append((int(page), int(start), int(end)))
                            vectors.append(bytes(vector))
                        pos_arr = np.asarray(positions, dtype=np.int32).reshape(-1, 3)
                        matrix = np.frombuffer(b"".join(vectors), dtype="<f4").reshape(-1, model.DIM)
                        cache.scope_by_sha[sha] = _build_document_matrix(pos_arr, matrix)
                cache.loaded.update(missing)
            return [(sha, cache.scope_by_sha[sha]) for sha in sorted(eligible)
                    if sha in cache.scope_by_sha]

    def dense_pages(
        self, allowed: set[str], dead: set[str], query: NDArray[np.float32], k: int = 50,
    ) -> list[DensePage]:
        """Return the best chunk per page from the eligible scope, ranked by cosine."""
        import numpy as np

        if k <= 0:
            return []
        q = np.asarray(query, dtype=np.float32)
        # Min-heap of up to k winners keyed by (score, -doc_idx, -page_no) so the
        # root is always the worst current winner; tie-breaking matches
        # (-score, sha256, page_no) and first-max chunk per page bit-for-bit.
        top_heap: list[tuple[float, int, int, str, int, int, int]] = []
        for doc_idx, (sha, document) in enumerate(self._matrices(allowed, dead)):
            page_count = int(document.page_starts.size)
            if page_count == 0:
                continue
            scores = document.vectors @ q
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
        top_heap.sort(key=lambda row: (-row[0], row[3], row[4]))
        return [
            DensePage(sha, page_no, char_start, char_end, score_f)
            for score_f, _neg_doc, _neg_page, sha, page_no, char_start, char_end in top_heap
        ]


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


@lru_cache(maxsize=1)
def _changed_identity(
    cache_dir: Path, stats: tuple[tuple[str, tuple[int, int]], ...], model_chunk: str,
) -> str:
    return index_identity(cache_documents(cache_dir, dict(stats))).sha256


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
        if (meta["model_chunk_identity"] != model_chunk or not _SHA.fullmatch(identity)
                or path.name != f"{GENERATION_PREFIX}{identity[:16]}.sqlite3"):
            return "stale", None
        cache_dir = text_cache_dir(repo_root)
        live = cache_stats(cache_dir)
        if live != recorded and _changed_identity(cache_dir, tuple(sorted(live.items())), model_chunk) != identity:
            return "stale", None
        if GenerationStat.read(path) != stamp:
            return "stale", None
        return "current", SemanticIndex(path, stamp, identity, docs)
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
        return "stale", None
