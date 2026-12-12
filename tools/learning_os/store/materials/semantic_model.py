"""Pinned inputs to the local multilingual E5 encoder."""

from __future__ import annotations

import hashlib
import os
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


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@lru_cache(maxsize=8)
def _pinned_digest(path: Path, stat_key: tuple[int, int, int, int, int]) -> str:
    return _digest(path)


def _verify_artifact(path: Path, size: int, expected: str, full: bool) -> None:
    try:
        stat = path.stat()
        if not path.is_file() or stat.st_size != size:
            raise ModelUnavailable(f"{path.name}: expected {size} bytes, found {stat.st_size}")
        key = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        actual = _digest(path) if full else _pinned_digest(path, key)
    except OSError as exc:
        raise ModelUnavailable(f"{path.name}: {exc}") from exc
    if actual != expected:
        raise ModelUnavailable(f"{path.name}: SHA-256 does not match the pinned artifact")


def verify_tokenizer(directory: Path, full: bool = False) -> None:
    _verify_artifact((directory / TOKENIZER_NAME).resolve(), TOKENIZER_SIZE, TOKENIZER_SHA256, full)


def verify_model_dir(directory: Path, full: bool = False) -> None:
    """Check sizes and verify SHA-256 on first use and after artifact changes."""
    _verify_artifact((directory / MODEL_NAME).resolve(), MODEL_SIZE, MODEL_SHA256, full)
    verify_tokenizer(directory, full)
