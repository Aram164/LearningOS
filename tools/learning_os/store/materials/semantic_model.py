"""Pinned inputs to the local multilingual E5 encoder."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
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


# ----------------------------------------------------------------- verification proof cache
#
# A fresh CLI process verifies the pinned 487 MB model and tokenizer with
# SHA-256.  The proof below is bound to the exact artifact path, the exact
# expected digest, and the full stat identity (including ctime, which cannot
# be set by a normal rewrite).  It never substitutes for a changed stat or
# artifact; any corruption, permission problem, symlink or write failure is
# ignored and the full hash runs.  ``full=True`` and ``LOS_NO_CACHE=1`` bypass
# it.  The cache lives in an owner-only directory and contains no learner data.

_VERIFICATION_CACHE_SCHEMA_VERSION = 1
_VERIFICATION_CACHE_FILENAME = "verified-artifacts-v1.json"
_VERIFICATION_CACHE_MAX_BYTES = 64 * 1024
_VERIFICATION_CACHE_MAX_ENTRIES = 64


def _verification_cache_dir() -> Path:
    return Path.home() / ".local" / "state" / "learningos" / "model-verification"


def _verification_cache_path() -> Path:
    return _verification_cache_dir() / _VERIFICATION_CACHE_FILENAME


def _proof_record(path: Path, stat_key: tuple[int, int, int, int, int], expected: str) -> dict[str, object]:
    return {
        "path": str(path),
        "expected": expected,
        "stat": list(stat_key),
    }


def _proof_key(record: dict[str, object]) -> str:
    raw = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _cache_enabled() -> bool:
    return os.environ.get("LOS_NO_CACHE") != "1"


def _owner_only_dir(path: Path) -> bool:
    try:
        status = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(status.st_mode)
        and not stat.S_ISLNK(status.st_mode)
        and status.st_uid == os.getuid()
        and stat.S_IMODE(status.st_mode) & 0o077 == 0
    )


def _cache_records() -> dict[str, dict[str, object]]:
    if not _cache_enabled():
        return {}
    directory = _verification_cache_dir()
    if not _owner_only_dir(directory):
        return {}
    path = _verification_cache_path()
    try:
        status = os.lstat(path)
    except OSError:
        return {}
    if (
        not stat.S_ISREG(status.st_mode)
        or stat.S_ISLNK(status.st_mode)
        or status.st_uid != os.getuid()
        or stat.S_IMODE(status.st_mode) & 0o077
        or status.st_nlink != 1
        or status.st_size > _VERIFICATION_CACHE_MAX_BYTES
    ):
        return {}
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {}
    if (
        not isinstance(data, dict)
        or set(data) != {"schema_version", "entries"}
        or data.get("schema_version") != _VERIFICATION_CACHE_SCHEMA_VERSION
        or not isinstance(data.get("entries"), dict)
        or len(data["entries"]) > _VERIFICATION_CACHE_MAX_ENTRIES
    ):
        return {}
    records: dict[str, dict[str, object]] = {}
    for key, record in data["entries"].items():
        if (
            not isinstance(key, str)
            or len(key) != 64
            or any(ch not in "0123456789abcdef" for ch in key)
            or not isinstance(record, dict)
            or set(record) != {"path", "expected", "stat"}
            or not isinstance(record.get("path"), str)
            or not isinstance(record.get("expected"), str)
            or len(record["expected"]) != 64
            or not isinstance(record.get("stat"), list)
            or len(record["stat"]) != 5
            or any(not isinstance(item, int) or isinstance(item, bool) for item in record["stat"])
        ):
            return {}
        if _proof_key(record) != key:
            return {}
        records[key] = record
    return records


def _cached_verification(path: Path, stat_key: tuple[int, int, int, int, int], expected: str) -> bool:
    if not _cache_enabled():
        return False
    record = _proof_record(path, stat_key, expected)
    stored = _cache_records().get(_proof_key(record))
    return stored == record


def _store_verification(path: Path, stat_key: tuple[int, int, int, int, int], expected: str) -> None:
    if not _cache_enabled():
        return
    try:
        directory = _verification_cache_dir()
        if directory.is_symlink() or (
            directory.exists() and not _owner_only_dir(directory)
        ):
            return
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not _owner_only_dir(directory):
            return
        cache_path = _verification_cache_path()
        if cache_path.is_symlink():
            return
        record = _proof_record(path, stat_key, expected)
        records = _cache_records()
        records[_proof_key(record)] = record
        if len(records) > _VERIFICATION_CACHE_MAX_ENTRIES:
            records = dict(list(records.items())[-_VERIFICATION_CACHE_MAX_ENTRIES:])
        payload = json.dumps(
            {"schema_version": _VERIFICATION_CACHE_SCHEMA_VERSION, "entries": records},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8") + b"\n"
        if len(payload) > _VERIFICATION_CACHE_MAX_BYTES:
            return
        fd, temporary_name = tempfile.mkstemp(dir=directory, prefix=f".{cache_path.name}.")
        temporary = Path(temporary_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, cache_path)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, ValueError):
        return


def _verify_artifact(path: Path, size: int, expected: str, full: bool) -> None:
    try:
        stat = path.stat()
        if not path.is_file() or stat.st_size != size:
            raise ModelUnavailable(f"{path.name}: expected {size} bytes, found {stat.st_size}")
        key = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if not full and _cached_verification(path, key, expected):
            return
        actual = _digest(path) if full else _pinned_digest(path, key)
    except OSError as exc:
        raise ModelUnavailable(f"{path.name}: {exc}") from exc
    if actual != expected:
        raise ModelUnavailable(f"{path.name}: SHA-256 does not match the pinned artifact")
    _store_verification(path, key, expected)


def verify_tokenizer(directory: Path, full: bool = False) -> None:
    _verify_artifact((directory / TOKENIZER_NAME).resolve(), TOKENIZER_SIZE, TOKENIZER_SHA256, full)


def verify_model_dir(directory: Path, full: bool = False) -> None:
    """Check sizes and verify SHA-256 on first use and after artifact changes."""
    _verify_artifact((directory / MODEL_NAME).resolve(), MODEL_SIZE, MODEL_SHA256, full)
    verify_tokenizer(directory, full)
