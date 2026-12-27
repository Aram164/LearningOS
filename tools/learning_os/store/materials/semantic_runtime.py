"""Lazy CPU-only ONNX inference for the optional E5 runtime."""

from __future__ import annotations

import importlib
import os
import threading
import weakref
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, cast

from learning_os.store.materials.embedding_cache import (
    Embedder,
    EmbeddingItem,
    EmbeddingOutcome,
    VectorLRU,
    default_identity,
    embed_items,
    embed_texts,
    open_private_cache,
)
from learning_os.store.materials.semantic_model import (
    DIM,
    MAX_TOKENS,
    MODEL_NAME,
    TOKENIZER_NAME,
    TRUNCATION,
    verify_model_dir,
    verify_tokenizer,
)

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray


class RuntimeUnavailable(RuntimeError):
    """Optional dependencies are missing or the model could not run."""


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

    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]:
        numpy = self.numpy
        if not texts:
            return cast("NDArray[np.float32]", numpy.empty((0, DIM), dtype=numpy.float32))
        try:
            encoded = self.tokenizer.encode_batch(list(texts))
            arrays = {
                "input_ids": [item.ids for item in encoded],
                "attention_mask": [item.attention_mask for item in encoded],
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
            normalized = (vectors / norm.clip(min=1e-12)).astype(numpy.float32, copy=False)
            return cast("NDArray[np.float32]", normalized)
        except Exception as exc:
            raise RuntimeUnavailable(f"cannot embed with E5: {exc}") from exc


@lru_cache(maxsize=1)
def _runtime(directory: Path) -> OnnxE5Embedder:
    return OnnxE5Embedder(directory, threads=QUERY_THREADS, count_tokens=False)


def query_embedder(directory: Path) -> OnnxE5Embedder:
    verify_model_dir(directory)
    return _runtime(directory.resolve())


_EMBEDDER_CACHES: weakref.WeakKeyDictionary[object, VectorLRU] = weakref.WeakKeyDictionary()
_EMBEDDER_CACHES_LOCK = threading.Lock()


def _embedder_cache(embedder: Embedder) -> VectorLRU:
    key = cast("object", embedder)
    with _EMBEDDER_CACHES_LOCK:
        cache = _EMBEDDER_CACHES.get(key)
        if cache is None:
            cache = VectorLRU()
            _EMBEDDER_CACHES[key] = cache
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
) -> NDArray[np.float32]:
    """Owned in-process batch path with request-local LRU correctness."""
    outcome = embed_texts(
        embedder,
        texts,
        cache=_embedder_cache(embedder),
        identity=default_identity(),
        field=field,
        no_cache=no_cache,
    )
    return outcome.vectors


def embed_private_records(
    embedder: Embedder,
    items: Sequence[EmbeddingItem],
    *,
    core_root: Path,
    profile: str = "default",
    no_cache: bool | None = None,
) -> EmbeddingOutcome:
    """Embed private record texts through the owner-only persistent vector cache.

    A permission/path failure fails closed to memory-only with a non-prose
    diagnostic; it never falls back to a shared public directory.
    """
    bypass = os.environ.get("LOS_NO_CACHE") == "1" or bool(no_cache)
    if bypass:
        persistent, diagnostic = None, None
    else:
        persistent, diagnostic = open_private_cache(core_root, profile=profile)
    return embed_items(
        embedder,
        items,
        identity=default_identity(),
        memory_cache=_embedder_cache(embedder),
        persistent_cache=persistent,
        persist=persistent is not None,
        no_cache=no_cache,
        diagnostic=diagnostic,
    )
