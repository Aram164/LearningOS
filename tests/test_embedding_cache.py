"""Owned batch embedding contract and persistent private embedding cache."""

from __future__ import annotations

import numpy as np
import pytest

from learning_os.store.materials import embedding_cache as cache_mod


class _DeterministicEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed(self, texts):
        self.calls.append(list(texts))
        rows = []
        for text in texts:
            seed = sum(ord(char) for char in text) % 97
            rows.append(np.full(cache_mod.model.DIM, seed, dtype=np.float32))
        return np.stack(rows) if rows else np.empty((0, cache_mod.model.DIM), dtype=np.float32)


@pytest.mark.xfail(strict=True, reason="Phase 0 reproduces prototype Embed.handle LRU KeyError; I-1 fixes it")
def test_mixed_hit_eviction_preserves_hits():
    cache = cache_mod.VectorLRU(max_entries=2)
    embedder = _DeterministicEmbedder()
    identity = cache_mod.default_identity()
    first = cache_mod.embed_texts(embedder, ["old"], cache=cache, identity=identity)
    assert first.shape == (1, cache_mod.model.DIM)
    result = cache_mod.embed_texts(embedder, ["old", "new1", "new2"], cache=cache,
                                   identity=identity)
    assert result.shape == (3, cache_mod.model.DIM)
    expected = embedder.embed(["old", "new1", "new2"])
    assert np.array_equal(result, expected)
