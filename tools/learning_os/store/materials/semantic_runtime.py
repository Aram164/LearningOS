"""Lazy CPU-only ONNX inference for the optional E5 runtime."""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import importlib
import mmap
import os
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Protocol, cast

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
#: Maximum concurrent ``session.run()`` callers during bulk embedding fills.
#: Effective concurrency is further bounded by ``max(1, cpu_count // threads)``
#: so query sessions never oversubscribe smaller hosts and multi-thread builders
#: stay single-caller.
MAX_BULK_WORKERS = 4
#: Minimum inference groups in a chunk before parallelizing ``_run_group``.
#: Keeps single queries, hypothesis batches, and small edits on the sequential path.
MIN_PARALLEL_GROUPS = 4


class _E5Tokenizer(Protocol):
    def enable_truncation(self, max_length: int, *, direction: str = ...) -> None: ...
    def token_to_id(self, token: str) -> int | None: ...
    def enable_padding(self, *, pad_id: int, pad_token: str) -> None: ...
    def encode_batch(self, inputs: Sequence[str]) -> Sequence[_EncodedRow]: ...


def _load_e5_tokenizer(directory: Path) -> _E5Tokenizer:
    tokenizers_mod = importlib.import_module("tokenizers")
    tokenizer_path = str(directory / TOKENIZER_NAME)
    tokenizer = cast("_E5Tokenizer", tokenizers_mod.Tokenizer.from_file(tokenizer_path))
    tokenizer.enable_truncation(MAX_TOKENS, direction=TRUNCATION)
    pad_token = "<pad>"
    pad_id = tokenizer.token_to_id(pad_token)
    if pad_id is None:
        raise RuntimeUnavailable("E5 tokenizer has no padding token")
    tokenizer.enable_padding(pad_id=pad_id, pad_token=pad_token)
    return tokenizer


class OnnxE5Embedder:
    def __init__(
        self,
        directory: Path,
        threads: int = 8,
        *,
        count_tokens: bool = True,
        _preloaded_tokenizer: _E5Tokenizer | None = None,
    ) -> None:
        try:
            ort = importlib.import_module("onnxruntime")
            self.numpy = importlib.import_module("numpy")
            self.tokenizer: _E5Tokenizer = (
                _preloaded_tokenizer
                if _preloaded_tokenizer is not None
                else _load_e5_tokenizer(directory)
            )
            self._truncation_lock = threading.Lock()
            self._threads = max(1, int(threads))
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

    def _bulk_worker_count(self, group_count: int) -> int:
        if group_count < MIN_PARALLEL_GROUPS:
            return 1
        threads = max(1, int(getattr(self, "_threads", QUERY_THREADS)))
        cap = int(getattr(self, "_max_bulk_workers", MAX_BULK_WORKERS))
        if cap <= 1:
            return 1
        cpus = os.cpu_count() or threads
        return min(cap, group_count, max(1, cpus // threads))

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
            pool: ThreadPoolExecutor | None = None
            pool_workers = 0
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
                    groups: list[list[int]] = []
                    cursor = 0
                    while cursor < len(order):
                        longest = max(1, sizes[order[cursor]])
                        count = min(MAX_INFERENCE_ROWS, MAX_INFERENCE_TOKENS // longest)
                        groups.append(order[cursor:cursor + count])
                        cursor += count
                    chunk = numpy.empty((len(encoded), DIM), dtype=numpy.float32)
                    workers = self._bulk_worker_count(len(groups))
                    if workers <= 1:
                        for indices in groups:
                            chunk[indices] = self._run_group([encoded[i] for i in indices])
                    else:
                        if pool is None or workers > pool_workers:
                            if pool is not None:
                                pool.shutdown(wait=True)
                            pool = ThreadPoolExecutor(
                                max_workers=workers, thread_name_prefix="los-e5-bulk"
                            )
                            pool_workers = workers
                        err_lock = threading.Lock()
                        min_failed_group: list[int | None] = [None]

                        def _run_one(
                            group_idx: int,
                            indices: list[int],
                            _enc: Sequence[_EncodedRow] = encoded,
                            _err_lock: threading.Lock = err_lock,
                            _min_failed: list[int | None] = min_failed_group,
                        ) -> tuple[list[int], NDArray[np.float32] | None]:
                            with _err_lock:
                                failed_at = _min_failed[0]
                            # Only skip groups strictly after an already-failed index so
                            # every earlier group still executes and sequential first-error
                            # precedence holds even under arbitrarily inverted scheduling.
                            if failed_at is not None and group_idx >= failed_at:
                                return indices, None
                            try:
                                return indices, self._run_group([_enc[i] for i in indices])
                            except BaseException:
                                with _err_lock:
                                    cur = _min_failed[0]
                                    if cur is None or group_idx < cur:
                                        _min_failed[0] = group_idx
                                raise

                        futures = [
                            pool.submit(_run_one, group_idx, indices)
                            for group_idx, indices in enumerate(groups)
                        ]
                        first_error: BaseException | None = None
                        for fut in futures:
                            try:
                                indices, mat = fut.result()
                            except BaseException as exc:
                                if first_error is None:
                                    first_error = exc
                                continue
                            if first_error is None and mat is not None:
                                chunk[indices] = mat
                        if first_error is not None:
                            raise first_error
                    outputs.append(chunk)
                if len(outputs) == 1:
                    return outputs[0]
                return cast("NDArray[np.float32]", numpy.concatenate(outputs, axis=0))
            except Exception as exc:
                raise RuntimeUnavailable(f"cannot embed with E5: {exc}") from exc
            finally:
                if pool is not None:
                    pool.shutdown(wait=True)
                if change:
                    self.tokenizer.enable_truncation(MAX_TOKENS, direction=TRUNCATION)


_DEFAULT_ONNX_EMBEDDER = OnnxE5Embedder


class _RuntimeCacheInfo(NamedTuple):
    hits: int
    misses: int
    maxsize: int
    currsize: int


_RuntimeKey = tuple[Path, tuple[int, int, int, int, int], tuple[int, int, int, int, int]]


class _RuntimeCache:
    """Single-slot thread-safe cache with monotonic lifecycle generation fencing."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: _RuntimeKey | None = None
        self._value: OnnxE5Embedder | None = None
        self._hits = 0
        self._misses = 0
        self._generation = 0

    def generation(self) -> int:
        with self._lock:
            return self._generation

    def get(self, key: _RuntimeKey) -> OnnxE5Embedder | None:
        with self._lock:
            if self._key == key and self._value is not None:
                self._hits += 1
                return self._value
            return None

    def put(
        self,
        key: _RuntimeKey,
        value: OnnxE5Embedder,
        *,
        expected_generation: int | None = None,
        on_publish: Callable[[], None] | None = None,
    ) -> bool:
        """Atomically publish ``value`` (and optional digest pins) if unfenced."""
        with self._lock:
            if expected_generation is not None and self._generation != expected_generation:
                return False
            self._key = key
            self._value = value
            self._misses += 1
            self._generation += 1
            if on_publish is not None:
                on_publish()
            return True

    def invalidate(
        self,
        *,
        expected_generation: int | None = None,
        on_clear: Callable[[], None] | None = None,
    ) -> bool:
        """Clear slot (and optional digest cache) unconditionally or at ``expected_generation``."""
        with self._lock:
            if expected_generation is not None and self._generation != expected_generation:
                return False
            self._generation += 1
            self._key = None
            self._value = None
            self._hits = 0
            self._misses = 0
            if on_clear is not None:
                on_clear()
            return True

    def __call__(
        self,
        directory: Path,
        model_stat_key: tuple[int, int, int, int, int],
        tokenizer_stat_key: tuple[int, int, int, int, int],
        *,
        expected_generation: int | None = None,
    ) -> OnnxE5Embedder:
        key: _RuntimeKey = (directory, model_stat_key, tokenizer_stat_key)
        cached = self.get(key)
        if cached is not None:
            return cached
        gen = self.generation() if expected_generation is None else expected_generation
        fresh = OnnxE5Embedder(directory, threads=QUERY_THREADS, count_tokens=False)
        self.put(key, fresh, expected_generation=gen)
        return fresh

    def cache_clear(self) -> None:
        self.invalidate()

    def cache_info(self) -> _RuntimeCacheInfo:
        with self._lock:
            currsize = 1 if self._value is not None else 0
            return _RuntimeCacheInfo(self._hits, self._misses, 1, currsize)


_runtime = _RuntimeCache()
_STAGED_INIT_LOCK = threading.Lock()


def invalidate_runtime_caches() -> None:
    """Clear ONNX runtime session, pinned model digest cache, and embedder LRUs."""
    _runtime.invalidate(on_clear=_semantic_model.clear_pinned_digest_cache)
    clear_embedding_cache()


def _invalidate_runtime_caches_if_generation(expected_generation: int) -> bool:
    """Clear caches only when no newer publication or invalidation superseded ``expected_generation``."""
    cleared = _runtime.invalidate(
        expected_generation=expected_generation,
        on_clear=_semantic_model.clear_pinned_digest_cache,
    )
    if cleared:
        clear_embedding_cache()
    return cleared


_register_cache_clear("semantic_runtime", invalidate_runtime_caches)


def _staged_query_embedder(directory: Path) -> OnnxE5Embedder:
    """Safely overlap model SHA-256 verification with verified tokenizer loading.

    Reads ``model.onnx`` into process-private anonymous memory (never file-backed
    ``mmap``) so concurrent truncation raises ``ModelUnavailable`` instead of
    ``SIGBUS``.  The tokenizer is verified completely before ``tokenizers`` parses
    it, and ``model.onnx`` is verified completely before ``ort.InferenceSession``
    opens it.

    Threat-model boundary: to avoid doubling peak RSS by +470 MiB, the anonymous
    verification buffer is released before ``ort.InferenceSession`` opens
    ``model.onnx`` by pathname, and path/stat identities of both artifacts are
    re-verified before and after session construction.  Verified bytes and
    ORT-parsed bytes therefore remain distinct pathname opens (an inherited
    boundary shared with sequential ``verify_model_dir`` + pathname open); a
    hostile swap-and-restore preserving exact ``(dev, ino, size, mtime_ns, ctime_ns)``
    within the open window is outside this pathname-verification boundary.
    """
    start_gen = _runtime.generation()
    try:
        resolved_dir = directory.resolve()
        model_path = (directory / MODEL_NAME).resolve()
        tok_path = (directory / TOKENIZER_NAME).resolve()
        model_key = _semantic_model._stat_verified_artifact(model_path, _semantic_model.MODEL_SIZE)
        tok_key = _semantic_model._stat_verified_artifact(tok_path, _semantic_model.TOKENIZER_SIZE)
        cache_key: _RuntimeKey = (resolved_dir, model_key, tok_key)

        # Lock-free fast path for already-initialized warm callers.
        cached = _runtime.get(cache_key)
        if (
            cached is not None
            and _semantic_model.is_digest_pinned(
                model_path, model_key, _semantic_model.MODEL_SHA256
            )
            and _semantic_model.is_digest_pinned(
                tok_path, tok_key, _semantic_model.TOKENIZER_SHA256
            )
        ):
            _semantic_model.verify_artifact_identity_unchanged(
                directory, MODEL_NAME, model_path, model_key
            )
            _semantic_model.verify_artifact_identity_unchanged(
                directory, TOKENIZER_NAME, tok_path, tok_key
            )
            return cached

        # Serialize cold verification/initialization so concurrent cold callers share
        # one anonymous verification buffer and construct at most one InferenceSession.
        with _STAGED_INIT_LOCK:
            init_gen = _runtime.generation()
            start_gen = init_gen
            try:
                model_path = (directory / MODEL_NAME).resolve()
                tok_path = (directory / TOKENIZER_NAME).resolve()
                model_key = _semantic_model._stat_verified_artifact(
                    model_path, _semantic_model.MODEL_SIZE
                )
                tok_key = _semantic_model._stat_verified_artifact(
                    tok_path, _semantic_model.TOKENIZER_SIZE
                )
                cache_key = (resolved_dir, model_key, tok_key)
                pinned = (
                    _semantic_model.is_digest_pinned(
                        model_path, model_key, _semantic_model.MODEL_SHA256
                    )
                    and _semantic_model.is_digest_pinned(
                        tok_path, tok_key, _semantic_model.TOKENIZER_SHA256
                    )
                )
                cached = _runtime.get(cache_key)
                if cached is not None:
                    if pinned:
                        _semantic_model.verify_artifact_identity_unchanged(
                            directory, MODEL_NAME, model_path, model_key
                        )
                        _semantic_model.verify_artifact_identity_unchanged(
                            directory, TOKENIZER_NAME, tok_path, tok_key
                        )
                        return cached
                    verify_model_dir(directory)
                    return _runtime(
                        resolved_dir, model_key, tok_key, expected_generation=init_gen
                    )

                if pinned:
                    _semantic_model.verify_artifact_identity_unchanged(
                        directory, MODEL_NAME, model_path, model_key
                    )
                    _semantic_model.verify_artifact_identity_unchanged(
                        directory, TOKENIZER_NAME, tok_path, tok_key
                    )
                    return _runtime(
                        resolved_dir, model_key, tok_key, expected_generation=init_gen
                    )

                if _semantic_model.MODEL_SIZE < _semantic_model._STAGED_MIN_BYTES:
                    verified = verify_model_dir(directory)
                    return _runtime(
                        resolved_dir, verified[0], verified[1], expected_generation=init_gen
                    )

                # 1. Fully verify tokenizer without prematurely pinning digests so an
                # external invalidation cannot be superseded before atomic publication.
                tok_resolved, tok_verified_key = _semantic_model.verify_tokenizer_with_stat(
                    directory, full=True
                )
                # 2. Read model bytes into process-private anonymous memory (SIGBUS-free).
                buf, model_verified_key = _semantic_model.read_artifact_into_anonymous_buffer(
                    model_path, _semantic_model.MODEL_SIZE
                )
                digest_box: list[str] = []
                hash_err: list[BaseException] = []

                def _hash_worker() -> None:
                    try:
                        digest_box.append(hashlib.sha256(buf).hexdigest())
                    except BaseException as exc:  # pragma: no cover - defensive
                        hash_err.append(exc)

                tok_obj: _E5Tokenizer | None = None
                tok_err: BaseException | None = None
                hash_thread = threading.Thread(
                    target=_hash_worker, name="los-model-sha256", daemon=True
                )
                hash_thread.start()
                try:
                    try:
                        tok_obj = _load_e5_tokenizer(directory)
                    except Exception as exc:
                        tok_err = exc
                finally:
                    hash_thread.join()
                    if isinstance(buf, mmap.mmap):
                        buf.close()

                # 3. Always enforce model verification before constructing InferenceSession.
                if hash_err:
                    raise ModelUnavailable(f"{MODEL_NAME}: {hash_err[0]}") from hash_err[0]
                if not digest_box or digest_box[0] != _semantic_model.MODEL_SHA256:
                    raise ModelUnavailable(
                        f"{MODEL_NAME}: SHA-256 does not match the pinned artifact"
                    )
                _semantic_model.verify_artifact_identity_unchanged(
                    directory, MODEL_NAME, model_path, model_verified_key
                )
                _semantic_model.verify_artifact_identity_unchanged(
                    directory, TOKENIZER_NAME, tok_resolved, tok_verified_key
                )

                if tok_err is not None:
                    if isinstance(tok_err, RuntimeUnavailable):
                        raise tok_err
                    raise RuntimeUnavailable(f"cannot initialize E5: {tok_err}") from tok_err

                # 4. Both artifacts verified and unchanged; construct ONNX session.
                embedder = OnnxE5Embedder(
                    directory,
                    threads=QUERY_THREADS,
                    count_tokens=False,
                    _preloaded_tokenizer=tok_obj,
                )
                try:
                    _semantic_model.verify_artifact_identity_unchanged(
                        directory, MODEL_NAME, model_path, model_verified_key
                    )
                    _semantic_model.verify_artifact_identity_unchanged(
                        directory, TOKENIZER_NAME, tok_resolved, tok_verified_key
                    )
                except ModelUnavailable:
                    del embedder
                    raise

                def _pin_both() -> None:
                    _semantic_model.record_verified_digest(
                        model_path, model_verified_key, digest_box[0]
                    )
                    _semantic_model.record_verified_digest(
                        tok_resolved, tok_verified_key, _semantic_model.TOKENIZER_SHA256
                    )

                _runtime.put(
                    (resolved_dir, model_verified_key, tok_verified_key),
                    embedder,
                    expected_generation=init_gen,
                    on_publish=_pin_both,
                )
                return embedder
            except (ModelUnavailable, RuntimeUnavailable):
                _invalidate_runtime_caches_if_generation(init_gen)
                raise
    except (ModelUnavailable, RuntimeUnavailable):
        _invalidate_runtime_caches_if_generation(start_gen)
        raise


def query_embedder(directory: Path) -> OnnxE5Embedder:
    from learning_os.store.materials.retrieval_contract import timed_phase

    with timed_phase("model_load"):
        use_staged = (
            verify_model_dir is _semantic_model.verify_model_dir
            and OnnxE5Embedder is _DEFAULT_ONNX_EMBEDDER
            and _semantic_model._digest is _semantic_model._DEFAULT_DIGEST_FN
        )
        if use_staged:
            return _staged_query_embedder(directory)
        start_gen = _runtime.generation()
        try:
            verified = verify_model_dir(directory)
        except ModelUnavailable:
            _invalidate_runtime_caches_if_generation(start_gen)
            raise
        if isinstance(verified, tuple) and len(verified) == 2:
            model_stat_key, tokenizer_stat_key = verified
        else:
            model_stat_key = (0, 0, 0, 0, 0)
            tokenizer_stat_key = (0, 0, 0, 0, 0)
        return _runtime(
            directory.resolve(),
            model_stat_key,
            tokenizer_stat_key,
            expected_generation=start_gen,
        )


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
