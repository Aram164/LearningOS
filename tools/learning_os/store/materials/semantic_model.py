"""Pinned inputs to the local multilingual E5 encoder."""

from __future__ import annotations

import hashlib
import mmap
import os
import stat
import threading
from collections import OrderedDict
from pathlib import Path

MODEL_ID = "intfloat/multilingual-e5-small"
MODEL_REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
MODEL_NAME = "model.onnx"
TOKENIZER_NAME = "tokenizer.json"
MODEL_SIZE = 470_268_510
TOKENIZER_SIZE = 17_082_730
MODEL_SHA256 = "ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665"
TOKENIZER_SHA256 = "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"
POOLING = "mean"
NORMALIZE = "l2"
QUERY_PREFIX = "query: "
PASSAGE_PREFIX = "passage: "
MAX_TOKENS = 512
TRUNCATION = "right"
DIM = 384
MODEL_DIR_ENV = "LEARNINGOS_SEMANTIC_MODEL_DIR"


class ModelUnavailable(ValueError):
    """The local model directory does not hold the pinned artifacts."""


def model_dir() -> Path:
    override = os.environ.get(MODEL_DIR_ENV)
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".cache/learningos/models/multilingual-e5-small-614241f6"


_STAGED_MIN_BYTES = 1_048_576


def _identity(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _digest(path: Path, key: tuple[int, int, int, int, int]) -> str:
    with path.open("rb") as stream:
        if _identity(os.fstat(stream.fileno())) != key:
            raise ModelUnavailable(f"{path.name}: artifact changed before verification")
        result = hashlib.file_digest(stream, "sha256").hexdigest()
        if _identity(os.fstat(stream.fileno())) != key:
            raise ModelUnavailable(f"{path.name}: artifact changed during verification")
        return result


_DEFAULT_DIGEST_FN = _digest


def supports_staged_verification() -> bool:
    """Only large models using the built-in digest can use the buffer fast path.

    A substituted file verifier must see the artifact itself. Hashing an
    anonymous buffer directly would silently bypass it.
    """
    return MODEL_SIZE >= _STAGED_MIN_BYTES and _digest is _DEFAULT_DIGEST_FN


class _PinnedDigestCache:
    """Bounded thread-safe process-local cache of verified artifact SHA-256 digests."""

    def __init__(self, maxsize: int = 8) -> None:
        self._maxsize = maxsize
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[Path, tuple[int, int, int, int, int]], str] = OrderedDict()

    def get(self, path: Path, stat_key: tuple[int, int, int, int, int]) -> str | None:
        cache_key = (path, stat_key)
        with self._lock:
            value = self._entries.get(cache_key)
            if value is not None:
                self._entries.move_to_end(cache_key)
            return value

    def put(self, path: Path, stat_key: tuple[int, int, int, int, int], digest: str) -> None:
        cache_key = (path, stat_key)
        with self._lock:
            self._entries[cache_key] = digest
            self._entries.move_to_end(cache_key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def __call__(self, path: Path, stat_key: tuple[int, int, int, int, int]) -> str:
        cached = self.get(path, stat_key)
        if cached is not None:
            return cached
        digest = _digest(path, stat_key)
        self.put(path, stat_key, digest)
        return digest

    def cache_clear(self) -> None:
        with self._lock:
            self._entries.clear()


_pinned_digest = _PinnedDigestCache(maxsize=8)


def clear_pinned_digest_cache() -> None:
    """Clear the stat-keyed verified model/tokenizer SHA-256 cache."""
    _pinned_digest.cache_clear()


def artifact_stat_key(path: Path, size: int) -> tuple[int, int, int, int, int]:
    """Check file type and size and return its identity, without verifying content."""
    try:
        st = path.stat()
    except OSError as exc:
        raise ModelUnavailable(f"{path.name}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode) or st.st_size != size:
        raise ModelUnavailable(f"{path.name}: expected {size} bytes, found {st.st_size}")
    return _identity(st)


def _verify_artifact(path: Path, size: int, expected: str, full: bool) -> tuple[int, int, int, int, int]:
    try:
        key = artifact_stat_key(path, size)
        bypass = full or os.environ.get("LOS_NO_CACHE") == "1"
        actual = _digest(path, key) if bypass else _pinned_digest(path, key)
        if _identity(path.stat()) != key:
            raise ModelUnavailable(f"{path.name}: artifact changed during verification")
    except OSError as exc:
        raise ModelUnavailable(f"{path.name}: {exc}") from exc
    if actual != expected:
        raise ModelUnavailable(f"{path.name}: SHA-256 does not match the pinned artifact")
    return key


def read_artifact_into_anonymous_buffer(
    path: Path,
    size: int,
) -> tuple[mmap.mmap | bytearray, tuple[int, int, int, int, int]]:
    """Safely read an artifact into process-private anonymous memory without file mmap.

    Never maps the underlying file descriptor, so concurrent truncation produces a
    short ``readinto`` and raises :class:`ModelUnavailable` instead of ``SIGBUS``.
    Caller MUST close an ``mmap.mmap`` return value in a ``finally`` block.
    """
    key = artifact_stat_key(path, size)
    if size <= 0:
        buf: mmap.mmap | bytearray = bytearray()
    elif size >= _STAGED_MIN_BYTES:
        buf = mmap.mmap(-1, size)
    else:
        buf = bytearray(size)
    try:
        mv = memoryview(buf)
        try:
            with path.open("rb", buffering=0) as stream:
                if _identity(os.fstat(stream.fileno())) != key:
                    raise ModelUnavailable(f"{path.name}: artifact changed before verification")
                offset = 0
                while offset < size:
                    chunk_len = stream.readinto(mv[offset:])
                    if not chunk_len:
                        raise ModelUnavailable(
                            f"{path.name}: artifact changed during verification"
                        )
                    offset += chunk_len
                if stream.read(1):
                    raise ModelUnavailable(f"{path.name}: artifact changed during verification")
                if _identity(os.fstat(stream.fileno())) != key:
                    raise ModelUnavailable(f"{path.name}: artifact changed during verification")
        finally:
            mv.release()
        if _identity(path.stat()) != key:
            raise ModelUnavailable(f"{path.name}: artifact changed during verification")
    except ModelUnavailable:
        if isinstance(buf, mmap.mmap):
            buf.close()
        raise
    except OSError as exc:
        if isinstance(buf, mmap.mmap):
            buf.close()
        raise ModelUnavailable(f"{path.name}: {exc}") from exc
    return buf, key


def verify_artifact_identity_unchanged(
    directory: Path,
    name: str,
    resolved_path: Path,
    expected_key: tuple[int, int, int, int, int],
) -> None:
    """Confirm that ``directory / name`` still resolves to the exact verified file."""
    try:
        current_path = (directory / name).resolve()
        if current_path != resolved_path:
            raise ModelUnavailable(f"{name}: artifact path identity changed during loading")
        if _identity(current_path.stat()) != expected_key:
            raise ModelUnavailable(f"{name}: artifact changed during loading")
    except OSError as exc:
        raise ModelUnavailable(f"{name}: {exc}") from exc


def record_verified_digest(
    path: Path,
    stat_key: tuple[int, int, int, int, int],
    digest: str,
    *,
    full: bool = False,
) -> None:
    """Pin an independently verified artifact digest when caching is permitted."""
    if not full and os.environ.get("LOS_NO_CACHE") != "1":
        _pinned_digest.put(path, stat_key, digest)


def is_digest_pinned(
    path: Path,
    stat_key: tuple[int, int, int, int, int],
    expected: str,
) -> bool:
    """Return True iff ``(path, stat_key)`` already has a matching pinned digest."""
    if os.environ.get("LOS_NO_CACHE") == "1":
        return False
    return _pinned_digest.get(path, stat_key) == expected


def verify_tokenizer(directory: Path, full: bool = False) -> None:
    _verify_artifact((directory / TOKENIZER_NAME).resolve(), TOKENIZER_SIZE, TOKENIZER_SHA256, full)


def verify_tokenizer_with_stat(
    directory: Path, full: bool = False,
) -> tuple[Path, tuple[int, int, int, int, int]]:
    resolved = (directory / TOKENIZER_NAME).resolve()
    key = _verify_artifact(resolved, TOKENIZER_SIZE, TOKENIZER_SHA256, full)
    return resolved, key


def verify_model_dir_with_stats(
    directory: Path, full: bool = False,
) -> tuple[tuple[int, int, int, int, int], tuple[int, int, int, int, int]]:
    """Verify model & tokenizer SHA-256s and return their verified stat keys."""
    model_key = _verify_artifact(
        (directory / MODEL_NAME).resolve(), MODEL_SIZE, MODEL_SHA256, full
    )
    tok_key = _verify_artifact(
        (directory / TOKENIZER_NAME).resolve(), TOKENIZER_SIZE, TOKENIZER_SHA256, full
    )
    return model_key, tok_key


def verify_model_dir(
    directory: Path, full: bool = False,
) -> tuple[tuple[int, int, int, int, int], tuple[int, int, int, int, int]]:
    """Check sizes, verify SHA-256 on first use/changes, and return verified stat keys."""
    return verify_model_dir_with_stats(directory, full=full)
