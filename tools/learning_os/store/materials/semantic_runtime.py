"""Lazy CPU-only ONNX inference for the optional E5 runtime."""

from __future__ import annotations

import contextlib
import contextvars
import importlib
import os
import threading
import weakref
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

from learning_os.store.derived.cache_registry import register_cache_clear as _register_cache_clear
from learning_os.store.materials import semantic_model as _semantic_model
from learning_os.store.materials.embedding_cache import (
    CanonicalEmbeddingItem,
    Embedder,
    EmbeddingCachePermissionError,
    EmbeddingIdentity,
    EmbeddingItem,
    EmbeddingOutcome,
    VectorLRU,
    authorization_scope,
    default_identity,
    embed_canonical_items,
    embed_items,
    embed_texts,
    is_authorized_canonical_scope,
    open_canonical_vector_cache,
    open_private_cache,
)
from learning_os.store.materials.semantic_model import (
    DIM,
    MAX_TOKENS,
    MODEL_NAME,
    TOKENIZER_NAME,
    TRUNCATION,
    ModelUnavailable,
    verify_model_dir,
    verify_tokenizer,
)

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray


class RuntimeUnavailable(RuntimeError):
    """Optional dependencies are missing or the model could not run."""


class _EncodedRow(Protocol):
    ids: list[int]
    attention_mask: list[int]


class E5TokenCounter:
    """Count pinned E5 tokens and offsets without loading the inference runtime."""

    def __init__(self, directory: Path) -> None:
        verify_tokenizer(directory)
        try:
            tokenizers = importlib.import_module("tokenizers")
            self.tokenizer = tokenizers.Tokenizer.from_file(str(directory / TOKENIZER_NAME))
            self.tokenizer.no_truncation()
            self.tokenizer.no_padding()
        except Exception as exc:
            raise RuntimeUnavailable(f"cannot initialize E5 tokenizer: {exc}") from exc

    def encode(self, text: str) -> tuple[list[int], list[tuple[int, int]]]:
        encoding = self.tokenizer.encode(text, add_special_tokens=False)
        return cast("list[int]", encoding.ids), cast("list[tuple[int, int]]", encoding.offsets)


QUERY_THREADS = 2
#: Bounded internal ONNX inference microbatches (transport caps are not bounds
#: on one tensor allocation).  One hidden-state tensor stays bounded by
#: MAX_INFERENCE_TOKENS * DIM * 4 bytes (3 MiB).
MAX_INFERENCE_ROWS = 32
MAX_INFERENCE_TOKENS = 2048
ENCODE_CHUNK_ROWS = 256


class OnnxE5Embedder:
    def __init__(
        self,
        directory: Path,
        threads: int = 8,
        *,
        count_tokens: bool = True,
    ) -> None:
        try:
            ort = importlib.import_module("onnxruntime")
            tokenizers = importlib.import_module("tokenizers")
            self.numpy = importlib.import_module("numpy")
            tokenizer_path = str(directory / TOKENIZER_NAME)
            self.tokenizer = tokenizers.Tokenizer.from_file(tokenizer_path)
            self.tokenizer.enable_truncation(MAX_TOKENS, direction=TRUNCATION)
            self._truncation_lock = threading.Lock()
            pad_token = "<pad>"
            pad_id = self.tokenizer.token_to_id(pad_token)
            if pad_id is None:
                raise RuntimeUnavailable("E5 tokenizer has no padding token")
            self.tokenizer.enable_padding(pad_id=pad_id, pad_token=pad_token)
            # Offset counting must see page tokens beyond the inference window.
            self.counter: E5TokenCounter | None = (
                E5TokenCounter(directory) if count_tokens else None
            )
            options = ort.SessionOptions()
            options.intra_op_num_threads = threads
            # A different padded width on every call must not retain an arena
            # or a memory plan for every shape in a long-lived session.
            options.enable_cpu_mem_arena = False
            options.enable_mem_pattern = False
            self.session = ort.InferenceSession(
                str(directory / MODEL_NAME), sess_options=options,
                providers=["CPUExecutionProvider"],
            )
            self.input_types = {item.name: item.type for item in self.session.get_inputs()}
            outputs = [item.name for item in self.session.get_outputs()]
            self.output = "last_hidden_state" if "last_hidden_state" in outputs else outputs[0]
        except Exception as exc:
            raise RuntimeUnavailable(f"cannot initialize E5: {exc}") from exc

    def encode(self, text: str) -> tuple[list[int], list[tuple[int, int]]]:
        if self.counter is None:
            raise RuntimeUnavailable("Token counting is not loaded on the query path")
        return self.counter.encode(text)

    def _run_group(self, group: Sequence[_EncodedRow]) -> NDArray[np.float32]:
        numpy = self.numpy
        # The pinned tokenizer pads on the right. Only cut trailing padding.
        width = max(sum(row.attention_mask) for row in group)
        arrays = {
            "input_ids": [item.ids[:width] for item in group],
            "attention_mask": [item.attention_mask[:width] for item in group],
        }
        inputs = {
            name: numpy.asarray(
                arrays[name],
                dtype=numpy.int32 if self.input_types[name] == "tensor(int32)" else numpy.int64,
            )
            for name in arrays
        }
        if "token_type_ids" in self.input_types:
            dtype = numpy.int32 if self.input_types["token_type_ids"] == "tensor(int32)" else numpy.int64
            inputs["token_type_ids"] = numpy.zeros(inputs["input_ids"].shape, dtype=dtype)
        [hidden] = self.session.run([self.output], inputs)
        mask = inputs["attention_mask"][:, :, None].astype(numpy.float32)
        vectors = (hidden * mask).sum(axis=1) / mask.sum(axis=1).clip(min=1)
        norm = numpy.linalg.norm(vectors, axis=1, keepdims=True)
        return cast(
            "NDArray[np.float32]",
            (vectors / norm.clip(min=1e-12)).astype(numpy.float32, copy=False),
        )

    def embed(
        self, texts: Sequence[str], *, max_len: int | None = None
    ) -> NDArray[np.float32]:
        numpy = self.numpy
        rows = list(texts)
        if not rows:
            return cast("NDArray[np.float32]", numpy.empty((0, DIM), dtype=numpy.float32))
        limit = int(max_len) if max_len is not None else MAX_TOKENS
        if limit < 1 or limit > MAX_TOKENS:
            raise RuntimeUnavailable(f"embedding token limit {limit} is outside 1..{MAX_TOKENS}")
        with self._truncation_lock:
            change = limit != MAX_TOKENS
            if change:
                self.tokenizer.enable_truncation(limit, direction=TRUNCATION)
            try:
                outputs: list[NDArray[np.float32]] = []
                for start in range(0, len(rows), ENCODE_CHUNK_ROWS):
                    encoded = self.tokenizer.encode_batch(
                        rows[start:start + ENCODE_CHUNK_ROWS]
                    )
                    # Bucket by real length, enforce the *padded* budget, and
                    # scatter to the original positions, including duplicates.
                    sizes = [sum(row.attention_mask) for row in encoded]
                    order = sorted(range(len(encoded)), key=sizes.__getitem__, reverse=True)
                    chunk = numpy.empty((len(encoded), DIM), dtype=numpy.float32)
                    cursor = 0
                    while cursor < len(order):
                        longest = max(1, sizes[order[cursor]])
                        count = min(MAX_INFERENCE_ROWS, MAX_INFERENCE_TOKENS // longest)
                        indices = order[cursor:cursor + count]
                        chunk[indices] = self._run_group([encoded[i] for i in indices])
                        cursor += count
                    outputs.append(chunk)
                if len(outputs) == 1:
                    return outputs[0]
                return cast("NDArray[np.float32]", numpy.concatenate(outputs, axis=0))
            except Exception as exc:
                raise RuntimeUnavailable(f"cannot embed with E5: {exc}") from exc
            finally:
                if change:
                    self.tokenizer.enable_truncation(MAX_TOKENS, direction=TRUNCATION)


@lru_cache(maxsize=1)
def _runtime(
    directory: Path,
    model_stat_key: tuple[int, int, int, int, int],
    tokenizer_stat_key: tuple[int, int, int, int, int],
) -> OnnxE5Embedder:
    del model_stat_key, tokenizer_stat_key
    return OnnxE5Embedder(directory, threads=QUERY_THREADS, count_tokens=False)


def invalidate_runtime_caches() -> None:
    """Clear ONNX runtime session, pinned model digest cache, and embedder LRUs."""
    _runtime.cache_clear()
    _semantic_model._pinned_digest.cache_clear()
    clear_embedding_cache()


_register_cache_clear("semantic_runtime", invalidate_runtime_caches)


def query_embedder(directory: Path) -> OnnxE5Embedder:
    from learning_os.store.materials.retrieval_contract import timed_phase

    with timed_phase("model_load"):
        try:
            verified = verify_model_dir(directory)
        except ModelUnavailable:
            invalidate_runtime_caches()
            raise
        if isinstance(verified, tuple) and len(verified) == 2:
            model_stat_key, tokenizer_stat_key = verified
        else:
            model_stat_key = (0, 0, 0, 0, 0)
            tokenizer_stat_key = (0, 0, 0, 0, 0)
        return _runtime(directory.resolve(), model_stat_key, tokenizer_stat_key)


_EMBEDDER_CACHES: weakref.WeakKeyDictionary[
    object, OrderedDict[tuple[str, ...], VectorLRU]
] = weakref.WeakKeyDictionary()
_EMBEDDER_CACHES_LOCK = threading.Lock()
MAX_CACHED_PARTITIONS_PER_EMBEDDER = 16
_REQUEST_QUERY_CACHE: contextvars.ContextVar[
    dict[tuple[int, str, str], VectorLRU] | None
] = contextvars.ContextVar("los_request_query_cache", default=None)


@contextlib.contextmanager
def request_query_cache() -> Iterator[None]:
    """Scope transient query-vector deduplication strictly to one request.

    Per DEPENDENCY-MODEL.md, query embeddings expire at request boundaries and
    never survive across independent requests.
    """
    token = _REQUEST_QUERY_CACHE.set({})
    try:
        yield
    finally:
        _REQUEST_QUERY_CACHE.reset(token)


def clear_public_embedding_caches() -> None:
    """Drop all non-record (``public``) partitions while retaining authorized record caches."""
    with _EMBEDDER_CACHES_LOCK:
        for partitions in _EMBEDDER_CACHES.values():
            for key in [k for k in partitions if k and k[0] == "public"]:
                partitions.pop(key, None)


def _embedder_cache(embedder: Embedder, *, partition: tuple[str, ...]) -> VectorLRU:
    key = cast("object", embedder)
    with _EMBEDDER_CACHES_LOCK:
        partitions = _EMBEDDER_CACHES.get(key)
        if partitions is None:
            partitions = OrderedDict()
            _EMBEDDER_CACHES[key] = partitions
        cache = partitions.get(partition)
        if cache is None:
            cache = VectorLRU()
            partitions[partition] = cache
            while len(partitions) > MAX_CACHED_PARTITIONS_PER_EMBEDDER:
                partitions.popitem(last=False)
        else:
            partitions.move_to_end(partition)
        return cache


def clear_embedding_cache() -> None:
    """Testing/diagnostic hook: forget process-local request caches."""
    with _EMBEDDER_CACHES_LOCK:
        _EMBEDDER_CACHES.clear()


def embed_batch(
    embedder: Embedder,
    texts: Sequence[str],
    *,
    field: str = "query",
    no_cache: bool | None = None,
    identity: EmbeddingIdentity | None = None,
) -> NDArray[np.float32]:
    """Owned in-process public/transient batch path.

    Query vectors (``field == "query"``) are strictly request-local via
    ``_REQUEST_QUERY_CACHE`` (never retained in module-global caches across
    requests, per DEPENDENCY-MODEL.md).
    """
    current = identity or default_identity()
    cache: VectorLRU | None
    if field == "query":
        req_caches = _REQUEST_QUERY_CACHE.get()
        if req_caches is not None:
            req_key = (id(embedder), current.policy_digest(), field)
            cache = req_caches.get(req_key)
            if cache is None:
                cache = VectorLRU()
                req_caches[req_key] = cache
        else:
            cache = None
    else:
        partition = ("public", current.policy_digest())
        cache = _embedder_cache(embedder, partition=partition)
    outcome = embed_texts(
        embedder,
        texts,
        cache=cache,
        identity=current,
        field=field,
        no_cache=no_cache,
    )
    return outcome.vectors


def embed_canonical_records(
    embedder: Embedder,
    items: Sequence[CanonicalEmbeddingItem],
    *,
    core_root: Path,
    no_cache: bool | None = None,
    identity: EmbeddingIdentity | None = None,
    text_prefix: str | None = None,
) -> EmbeddingOutcome:
    """Embed provenance-verified canonical record texts through shared-canonical.

    Verifies authorization scope and complete canonical input provenance on every
    item fail-closed.  Public and study sessions share this canonical vector
    partition so public canonical records are never re-embedded on auth-scope
    switches, while private card records stay strictly isolated in private
    partitions.
    """
    identity = identity or default_identity()
    authorization = authorization_scope()
    if not is_authorized_canonical_scope(authorization):
        raise EmbeddingCachePermissionError(
            f"authorization scope {authorization!r} is not permitted for shared-canonical"
        )
    store_root = Path(core_root).resolve().parent / "reading-memory"
    partition = (
        "shared-canonical",
        str(store_root),
        identity.policy_digest(),
    )
    bypass = os.environ.get("LOS_NO_CACHE") == "1" or bool(no_cache)
    if bypass:
        persistent, diagnostic = None, None
    else:
        persistent, diagnostic = open_canonical_vector_cache(
            core_root, authorization=authorization
        )
    return embed_canonical_items(
        embedder,
        items,
        core_root=core_root,
        authorization=authorization,
        identity=identity,
        memory_cache=_embedder_cache(embedder, partition=partition),
        persistent_cache=persistent,
        persist=persistent is not None,
        no_cache=no_cache,
        diagnostic=diagnostic,
        text_prefix=text_prefix,
    )


def embed_private_records(
    embedder: Embedder,
    items: Sequence[EmbeddingItem],
    *,
    core_root: Path,
    profile: str = "default",
    no_cache: bool | None = None,
    identity: EmbeddingIdentity | None = None,
) -> EmbeddingOutcome:
    """Embed private record texts through the owner-only persistent vector cache.

    A permission/path failure fails closed to memory-only with a non-prose
    diagnostic; it never falls back to a shared public directory.  Memory and
    disk partitions bind the resolved store root, profile, trusted dispatch
    authorization identity and complete embedding policy identity.
    """
    identity = identity or default_identity()
    authorization = authorization_scope()
    store_root = Path(core_root).resolve().parent / "reading-memory"
    partition = (
        "private",
        str(store_root),
        profile,
        authorization,
        identity.policy_digest(),
    )
    bypass = os.environ.get("LOS_NO_CACHE") == "1" or bool(no_cache)
    if bypass:
        persistent, diagnostic = None, None
    else:
        persistent, diagnostic = open_private_cache(
            core_root, profile=profile, authorization=authorization
        )
    return embed_items(
        embedder,
        items,
        identity=identity,
        memory_cache=_embedder_cache(embedder, partition=partition),
        persistent_cache=persistent,
        persist=persistent is not None,
        no_cache=no_cache,
        diagnostic=diagnostic,
    )
