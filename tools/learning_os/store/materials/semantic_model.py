"""Pinned inputs to the local multilingual E5 encoder."""

from __future__ import annotations

import hashlib
import os
import stat
from functools import lru_cache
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


@lru_cache(maxsize=8)
def _pinned_digest(path: Path, stat_key: tuple[int, int, int, int, int]) -> str:
    return _digest(path, stat_key)


def clear_pinned_digest_cache() -> None:
    """Clear the stat-keyed verified model/tokenizer SHA-256 cache."""
    _pinned_digest.cache_clear()


def _verify_artifact(path: Path, size: int, expected: str, full: bool) -> tuple[int, int, int, int, int]:
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size != size:
            raise ModelUnavailable(f"{path.name}: expected {size} bytes, found {st.st_size}")
        key = _identity(st)
        bypass = full or os.environ.get("LOS_NO_CACHE") == "1"
        actual = _digest(path, key) if bypass else _pinned_digest(path, key)
        if _identity(path.stat()) != key:
            raise ModelUnavailable(f"{path.name}: artifact changed during verification")
    except OSError as exc:
        raise ModelUnavailable(f"{path.name}: {exc}") from exc
    if actual != expected:
        raise ModelUnavailable(f"{path.name}: SHA-256 does not match the pinned artifact")
    return key


def verify_tokenizer(directory: Path, full: bool = False) -> None:
    _verify_artifact((directory / TOKENIZER_NAME).resolve(), TOKENIZER_SIZE, TOKENIZER_SHA256, full)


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
