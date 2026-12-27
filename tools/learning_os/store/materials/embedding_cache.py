"""Owned batch embedding contract and content-addressed vector cache.

Phase 0 skeleton: the initial request-local LRU path reproduces the confirmed
prototype ``Embed.handle()`` defect so the failing regression test exists
before the I-1 fix. Phase 1 replaces this implementation.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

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
NO_CACHE_ENV = "LOS_NO_CACHE"


class EmbeddingRequestError(ValueError):
    """A batch embedding request violates the owned bounded contract."""


class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]: ...


@dataclass(frozen=True)
class EmbeddingIdentity:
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
        payload = {
            key: value for key, value in self.__dict__.items()
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def embedding_key(
    identity: EmbeddingIdentity,
    *,
    field: str,
    record_digest: str,
    chunk: str,
    text: str,
) -> str:
    payload = {
        "policy": identity.policy_digest(),
        "field": field,
        "record_digest": record_digest,
        "chunk": chunk,
        "text_sha256": _text_digest(text),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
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


class VectorLRU:
    """Bounded in-memory LRU used by the Phase 0 reproduction skeleton."""

    def __init__(self, *, max_entries: int = 8192) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.max_entries = max_entries
        self._entries: OrderedDict[str, NDArray[np.float32]] = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def __contains__(self, key: str) -> bool:
        return key in self._entries

    def promote(self, key: str) -> None:
        self._entries.move_to_end(key)

    def get(self, key: str) -> NDArray[np.float32] | None:
        return self._entries.get(key)

    def put(self, key: str, value: NDArray[np.float32]) -> None:
        self._entries[key] = value
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
            self.evictions += 1

    def __len__(self) -> int:
        return len(self._entries)


def default_identity() -> EmbeddingIdentity:
    return EmbeddingIdentity()


def embed_texts(
    embedder: Embedder,
    texts: Sequence[str],
    *,
    cache: VectorLRU | None = None,
    identity: EmbeddingIdentity | None = None,
    field: str = "query",
) -> NDArray[np.float32]:
    """Phase 0 reproduction of the prototype hit/miss/eviction ordering defect."""
    import numpy as np

    rows = validate_texts(texts, max_rows=None)
    current = identity or default_identity()
    keys = [
        embedding_key(current, field=field, record_digest=_text_digest(text),
                      chunk="", text=text)
        for text in rows
    ]
    no_cache = os.environ.get(NO_CACHE_ENV) == "1"
    need: dict[str, str] = {}
    if cache is not None and not no_cache:
        for key, text in zip(keys, rows, strict=True):
            if key in cache:
                cache.promote(key)
                cache.hits += 1
            elif key not in need:
                need[key] = text
    else:
        for key, text in zip(keys, rows, strict=True):
            if key not in need:
                need[key] = text
    fresh_map: dict[str, NDArray[np.float32]] = {}
    if need:
        matrix = np.asarray(embedder.embed(list(need.values())), dtype=np.float32)
        for key, row in zip(need, matrix, strict=True):
            fresh_map[key] = row
    if cache is not None and not no_cache:
        for key, value in fresh_map.items():
            cache.put(key, value)
            cache.misses += 1
        assembled = [cache.get(key) if key in cache else fresh_map[key] for key in keys]
    else:
        assembled = [fresh_map[key] for key in keys]
    return np.stack(assembled).astype(np.float32, copy=False)


def default_cache_root(user_home: Path | None = None) -> Path:
    del user_home
    return Path.home() / ".cache/learningos/embeddings"
