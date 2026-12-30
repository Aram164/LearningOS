"""Owned batch embedding contract and persistent private embedding cache."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import yaml

from learning_os.store.materials import embedding_cache as cache_mod
from learning_os.store.materials import semantic_chunks as chunks
from learning_os.store.materials import semantic_runtime as runtime

ROOT = Path(__file__).resolve().parents[1]


def _vector(text: str, dim: int = cache_mod.model.DIM) -> np.ndarray:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    data = (digest * (dim // len(digest) + 1))[:dim]
    return np.frombuffer(data, dtype=np.uint8).astype(np.float32) / np.float32(255.0)


class _CountingEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.dim = cache_mod.model.DIM

    def embed(self, texts):
        rows = list(texts)
        self.calls.append(rows)
        if not rows:
            return np.empty((0, self.dim), dtype=np.float32)
        return np.stack([_vector(text, self.dim) for text in rows]).astype(np.float32)

    @property
    def rows_embedded(self) -> int:
        return sum(len(call) for call in self.calls)


def _item(text: str, *, field: str = "card.paraphrase",
          record: str | None = None, chunk: str = "") -> cache_mod.EmbeddingItem:
    digest = hashlib.sha256((record if record is not None else text).encode()).hexdigest()
    return cache_mod.EmbeddingItem(text=text, field=field, record_digest=digest, chunk=chunk)


def _core_root(tmp_path: Path, parent: str = "") -> Path:
    root = tmp_path / parent if parent else tmp_path
    core = root / "repository"
    core.mkdir(parents=True, exist_ok=True)
    reading_memory = root / "reading-memory"
    if not reading_memory.exists():
        reading_memory.mkdir(mode=0o700)
    os.chmod(reading_memory, 0o700)
    return core


# ---------------------------------------------------------------- I-1 contract


def test_mixed_hit_eviction_preserves_hits():
    cache = cache_mod.VectorLRU(max_entries=2)
    embedder = _CountingEmbedder()
    identity = cache_mod.default_identity()
    first = cache_mod.embed_texts(embedder, ["old"], cache=cache, identity=identity)
    assert first.vectors.shape == (1, cache_mod.model.DIM)
    assert embedder.calls == [["old"]]
    result = cache_mod.embed_texts(embedder, ["old", "new1", "new2"], cache=cache,
                                   identity=identity)
    assert result.vectors.shape == (3, cache_mod.model.DIM)
    expected = np.stack([_vector(text) for text in ["old", "new1", "new2"]])
    assert np.array_equal(result.vectors, expected)
    assert embedder.calls == [["old"], ["new1", "new2"]]
    assert cache.stats()["entries"] <= 2


def test_duplicate_rows_computed_once_and_preserved_in_order():
    cache = cache_mod.VectorLRU(max_entries=8)
    embedder = _CountingEmbedder()
    texts = ["alpha", "beta", "alpha", "gamma", "beta"]
    outcome = cache_mod.embed_texts(embedder, texts, cache=cache,
                                    identity=cache_mod.default_identity())
    assert embedder.calls == [["alpha", "beta", "gamma"]]
    assert outcome.embedded_rows == 3
    expected = np.stack([_vector(text) for text in texts])
    assert np.array_equal(outcome.vectors, expected)
    assert outcome.hits == 0 and outcome.misses == 5


def test_all_fresh_batch_larger_than_cache_is_bounded_and_correct():
    cache = cache_mod.VectorLRU(max_entries=2)
    embedder = _CountingEmbedder()
    texts = ["r0", "r1", "r2", "r3", "r4"]
    outcome = cache_mod.embed_texts(embedder, texts, cache=cache,
                                    identity=cache_mod.default_identity())
    expected = np.stack([_vector(text) for text in texts])
    assert np.array_equal(outcome.vectors, expected)
    stats = cache.stats()
    assert stats["entries"] <= 2 and stats["evictions"] >= 3
    # The last request rows are the ones kept in the bounded LRU.
    before = len(embedder.calls)
    tail = cache_mod.embed_texts(embedder, ["r3", "r4"], cache=cache,
                                 identity=cache_mod.default_identity())
    assert len(embedder.calls) == before
    assert np.array_equal(tail.vectors, np.stack([_vector("r3"), _vector("r4")]))


def test_eviction_and_promotion_order_is_deterministic():
    cache = cache_mod.VectorLRU(max_entries=2)
    embedder = _CountingEmbedder()
    identity = cache_mod.default_identity()
    cache_mod.embed_texts(embedder, ["a", "b"], cache=cache, identity=identity)
    cache_mod.embed_texts(embedder, ["a", "c"], cache=cache, identity=identity)
    # a was promoted before c was inserted, so b (not a) was evicted.
    before = len(embedder.calls)
    result = cache_mod.embed_texts(embedder, ["a", "c"], cache=cache, identity=identity)
    assert len(embedder.calls) == before
    assert np.array_equal(result.vectors, np.stack([_vector("a"), _vector("c")]))
    # Requesting a then a fresh b promotes a before inserting b and evicts c.
    result = cache_mod.embed_texts(embedder, ["a", "b"], cache=cache, identity=identity)
    assert embedder.calls[-1] == ["b"]
    assert np.array_equal(result.vectors, np.stack([_vector("a"), _vector("b")]))


def test_server_row_cap_rejects_more_than_4096_rows():
    embedder = _CountingEmbedder()
    with pytest.raises(cache_mod.EmbeddingRequestError, match="maximum is 4096"):
        cache_mod.embed_texts(embedder, ["x"] * 4097, split=False,
                              identity=cache_mod.default_identity())
    assert embedder.calls == []


def test_client_splits_5000_rows_into_2048_2048_904():
    embedder = _CountingEmbedder()
    texts = [f"row-{index}" for index in range(5000)]
    outcome = cache_mod.embed_texts(embedder, texts, split=True,
                                    identity=cache_mod.default_identity())
    assert [len(call) for call in embedder.calls] == [2048, 2048, 904]
    assert outcome.batches == 3
    assert outcome.vectors.shape == (5000, cache_mod.model.DIM)
    expected = np.stack([_vector(text) for text in texts])
    assert np.array_equal(outcome.vectors, expected)


def test_client_byte_cap_splits_request_without_truncation():
    embedder = _CountingEmbedder()
    texts = [f"row-{index}-" + ("x" * 6000) for index in range(12)]
    outcome = cache_mod.embed_texts(
        embedder, texts, split=True, identity=cache_mod.default_identity(),
        batch_bytes=32768,
    )
    assert sum(len(call) for call in embedder.calls) == 12
    assert len(embedder.calls) >= 3
    for call in embedder.calls:
        request = json.dumps({"n": cache_mod.model.DIM, "rows": call, "no_cache": False})
        assert len(request.encode("utf-8")) <= 32768
    assert outcome.vectors.shape == (12, cache_mod.model.DIM)
    assert all(len(call[0]) <= cache_mod.MAX_CHARS for call in embedder.calls)


def test_max_chars_is_enforced_not_truncated():
    embedder = _CountingEmbedder()
    oversized = "x" * (cache_mod.MAX_CHARS + 1)
    with pytest.raises(cache_mod.EmbeddingRequestError, match="maximum is 8192"):
        cache_mod.embed_texts(embedder, [oversized], identity=cache_mod.default_identity())
    assert embedder.calls == []
    exact = "y" * cache_mod.MAX_CHARS
    outcome = cache_mod.embed_texts(embedder, [exact], identity=cache_mod.default_identity())
    assert outcome.vectors.shape == (1, cache_mod.model.DIM)
    assert embedder.calls == [[exact]]


def test_cached_and_uncached_numerical_parity(monkeypatch):
    cache = cache_mod.VectorLRU(max_entries=4)
    embedder = _CountingEmbedder()
    identity = cache_mod.default_identity()
    texts = ["one", "two", "one"]
    first = cache_mod.embed_texts(embedder, texts, cache=cache, identity=identity)
    second = cache_mod.embed_texts(embedder, ["one", "three", "two"],
                                   cache=cache, identity=identity)
    monkeypatch.setenv(cache_mod.NO_CACHE_ENV, "1")
    uncached = cache_mod.embed_texts(embedder, ["one", "three", "two"],
                                     cache=cache, identity=identity)
    assert uncached.no_cache is True
    assert np.array_equal(second.vectors, uncached.vectors)
    assert np.array_equal(first.vectors, np.stack([_vector(t) for t in texts]))


def test_los_no_cache_bypasses_reads_and_writes(monkeypatch):
    cache = cache_mod.VectorLRU(max_entries=4)
    embedder = _CountingEmbedder()
    identity = cache_mod.default_identity()
    cache_mod.embed_texts(embedder, ["cached"], cache=cache, identity=identity)
    calls_before = len(embedder.calls)
    stats_before = cache.stats()
    monkeypatch.setenv(cache_mod.NO_CACHE_ENV, "1")
    outcome = cache_mod.embed_texts(embedder, ["cached"], cache=cache, identity=identity)
    assert outcome.no_cache is True
    assert len(embedder.calls) == calls_before + 1
    assert cache.stats()["entries"] == stats_before["entries"]
    assert cache.stats()["hits"] == stats_before["hits"]
    assert cache.stats()["misses"] == stats_before["misses"]
    monkeypatch.delenv(cache_mod.NO_CACHE_ENV)
    before = len(embedder.calls)
    cached = cache_mod.embed_texts(embedder, ["cached"], cache=cache, identity=identity)
    assert len(embedder.calls) == before
    assert np.array_equal(cached.vectors, outcome.vectors)


def test_lru_bounds_hold_for_entries_and_bytes():
    cache = cache_mod.VectorLRU(max_entries=5, max_bytes=cache_mod.model.DIM * 4 * 2)
    embedder = _CountingEmbedder()
    identity = cache_mod.default_identity()
    for index in range(6):
        outcome = cache_mod.embed_texts(embedder, [f"b{index}"], cache=cache,
                                        identity=identity)
        assert outcome.vectors.shape == (1, cache_mod.model.DIM)
        stats = cache.stats()
        assert stats["entries"] <= 5
        assert stats["bytes"] <= cache_mod.model.DIM * 4 * 2
        assert stats["bytes"] <= stats["max_bytes"]


def test_concurrent_requests_share_bounded_cache_safely():
    cache = cache_mod.VectorLRU(max_entries=3)
    identity = cache_mod.default_identity()
    barrier = threading.Barrier(2)
    results: list[np.ndarray] = []
    errors: list[BaseException] = []

    def worker(seed: int) -> None:
        embedder = _CountingEmbedder()
        texts = [f"{seed}-{index}" for index in range(5)] + [f"{seed}-0"]
        try:
            barrier.wait(timeout=5)
            outcome = cache_mod.embed_texts(embedder, texts, cache=cache, identity=identity)
            results.append(outcome.vectors)
        except BaseException as exc:  # pragma: no cover - failure reporting
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(seed,)) for seed in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    assert len(results) == 2
    for vector in results:
        assert vector.shape == (6, cache_mod.model.DIM)
    assert cache.stats()["entries"] <= 3


# ---------------------------------------------------------------- I-2 cache


def _embed_with_persistent(embedder, cache, item, *, identity=None, memory=None,
                           no_cache=None):
    return cache_mod.embed_items(
        embedder,
        [item],
        identity=identity or cache_mod.default_identity(),
        memory_cache=memory,
        persistent_cache=cache,
        persist=True,
        no_cache=no_cache,
    )


def _cache_for(core: Path, **kwargs):
    cache, diagnostic = cache_mod.open_private_cache(core, **kwargs)
    assert cache is not None and diagnostic is None
    return cache


def test_persistent_hit_skips_embedder_after_memory_clear(tmp_path):
    core = _core_root(tmp_path)
    cache = _cache_for(core)
    embedder = _CountingEmbedder()
    item = _item("First private card statement.")
    first = _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    assert first.embedded_rows == 1 and first.persistent_hits == 0
    assert embedder.rows_embedded == 1
    second = _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    assert second.embedded_rows == 0
    assert second.persistent_hits == 1
    assert embedder.rows_embedded == 1
    assert np.array_equal(first.vectors, second.vectors)


@pytest.mark.parametrize("trigger", [
    "note_content_change",
    "card_revision",
    "new_card",
    "removed_card_gc",
    "source_digest_provenance",
    "model_change",
    "encoder_policy_change",
    "schema_representation_change",
    "semantic_generation_change",
    "authorization_profile_change",
])
def test_every_invalidation_trigger_forces_recompute(tmp_path, trigger):
    core = _core_root(tmp_path)
    cache = _cache_for(core, profile="profile-a")
    embedder = _CountingEmbedder()
    item = _item("Stable private card statement for invalidation.", record="source-v1")
    first = _embed_with_persistent(embedder, cache, item,
                                   memory=cache_mod.VectorLRU(), identity=cache_mod.default_identity())
    assert first.embedded_rows == 1
    # Prove the same item hits before the invalidation.
    warm = _embed_with_persistent(embedder, cache, item,
                                  memory=cache_mod.VectorLRU(), identity=cache_mod.default_identity())
    assert warm.embedded_rows == 0 and embedder.rows_embedded == 1

    identity = cache_mod.default_identity()
    active_cache = cache
    changed_item = item
    memory = cache_mod.VectorLRU()
    if trigger == "note_content_change":
        changed_item = _item("Changed private note statement for invalidation.", record="source-v1")
    elif trigger == "card_revision":
        changed_item = _item(item.text, record="card-revision-v2")
    elif trigger == "new_card":
        changed_item = _item("A different new card statement.", record="new-card")
        # Exercise the new key while the old key remains a hit.
        old_hit = _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
        assert old_hit.embedded_rows == 0
    elif trigger == "removed_card_gc":
        stale_keys = [
            cache_mod.embedding_key(identity, field=item.field,
                                    record_digest=item.record_digest, chunk=item.chunk,
                                    text=item.text)
        ]
        assert cache.gc(keep_keys=set()) >= 1
        assert cache.get_many(stale_keys) == {}
    elif trigger == "source_digest_provenance":
        changed_item = _item(item.text, record="source-v2-provenance")
    elif trigger == "model_change":
        identity = replace(identity, model_revision="0" * 40)
    elif trigger == "encoder_policy_change":
        identity = replace(identity, chunk_window=chunks.WINDOW - 40)
    elif trigger == "schema_representation_change":
        identity = replace(identity, representation_version="embedding-v2")
    elif trigger == "semantic_generation_change":
        identity = replace(identity, semantic_generation="semantic-generation-2")
    elif trigger == "authorization_profile_change":
        active_cache = _cache_for(core, profile="profile-b")
        memory = cache_mod.VectorLRU()
    before = embedder.rows_embedded
    outcome = _embed_with_persistent(embedder, active_cache, changed_item,
                                     identity=identity, memory=memory)
    assert outcome.embedded_rows >= 1
    assert embedder.rows_embedded > before
    assert np.array_equal(outcome.vectors[0], _vector(changed_item.text))


def test_cross_profile_and_cross_root_isolation(tmp_path):
    core_a = _core_root(tmp_path, "a")
    core_b = _core_root(tmp_path, "b")
    embedder = _CountingEmbedder()
    item = _item("Private statement shared only within one partition.")
    profile_a = _cache_for(core_a, profile="profile-a")
    _embed_with_persistent(embedder, profile_a, item, memory=cache_mod.VectorLRU())
    assert embedder.rows_embedded == 1

    profile_b = _cache_for(core_a, profile="profile-b")
    other_profile = _embed_with_persistent(embedder, profile_b, item,
                                           memory=cache_mod.VectorLRU())
    assert other_profile.embedded_rows == 1 and other_profile.persistent_hits == 0
    other_root = _cache_for(core_b, profile="profile-a")
    other_root_outcome = _embed_with_persistent(embedder, other_root, item,
                                                 memory=cache_mod.VectorLRU())
    assert other_root_outcome.embedded_rows == 1
    assert profile_a.db_path != profile_b.db_path
    assert profile_a.db_path != other_root.db_path
    same = _embed_with_persistent(embedder, profile_a, item, memory=cache_mod.VectorLRU())
    assert same.embedded_rows == 0 and same.persistent_hits == 1


def test_private_cache_permissions_and_wrong_mode_fallback(tmp_path):
    core = _core_root(tmp_path)
    cache = _cache_for(core)
    embedder = _CountingEmbedder()
    item = _item("Permission boundary synthetic private statement.")
    outcome = _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    assert outcome.vectors.shape == (1, cache_mod.model.DIM)
    assert stat.S_IMODE(cache.store_root.stat().st_mode) == 0o700
    assert stat.S_IMODE(cache.derived_root.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(cache.derived_root.stat().st_mode) == 0o700
    assert stat.S_IMODE(cache.partition.stat().st_mode) == 0o700
    assert stat.S_IMODE(cache.db_path.stat().st_mode) == 0o600

    os.chmod(cache.partition, 0o755)
    opened, diagnostic = cache_mod.open_private_cache(core)
    assert opened is None and diagnostic is not None
    assert "EmbeddingCachePermissionError" in diagnostic
    fallback = cache_mod.embed_items(
        embedder, [item], identity=cache_mod.default_identity(),
        memory_cache=cache_mod.VectorLRU(), persistent_cache=None, persist=False,
        diagnostic=diagnostic,
    )
    assert fallback.diagnostic == diagnostic
    assert np.array_equal(fallback.vectors[0], _vector(item.text))
    os.chmod(cache.partition, 0o700)

    os.chmod(cache.db_path, 0o644)
    opened, diagnostic = cache_mod.open_private_cache(core)
    assert opened is None and diagnostic is not None
    os.chmod(cache.db_path, 0o600)
    opened, diagnostic = cache_mod.open_private_cache(core)
    assert opened is not None and diagnostic is None


def test_symlinked_private_boundary_fails_closed(tmp_path):
    target = tmp_path / "target-reading-memory"
    target.mkdir(mode=0o700)
    core = tmp_path / "repository"
    core.mkdir()
    link = core.parent / "reading-memory"
    link.symlink_to(target)
    opened, diagnostic = cache_mod.open_private_cache(core)
    assert opened is None and diagnostic is not None
    assert "EmbeddingCachePermissionError" in diagnostic


def test_persisted_bytes_contain_no_private_prose_and_backup_excludes_derived(tmp_path):
    core = _core_root(tmp_path)
    cache = _cache_for(core)
    marker = "PRIVATE_PARAPHRASE_MARKER_f0c1d2e3"
    item = _item(f"{marker} synthetic historical card prose.", field="card.paraphrase",
                 record="card-v1")
    key = cache_mod.embedding_key(cache_mod.default_identity(), field=item.field,
                                  record_digest=item.record_digest, chunk=item.chunk,
                                  text=item.text)
    assert cache_mod._SHA256_RE.fullmatch(key) is not None
    embedder = _CountingEmbedder()
    _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    derived = core.parent / "reading-memory" / "derived"
    files = [path for path in derived.rglob("*") if path.is_file()]
    assert files
    for path in files:
        assert marker.encode("utf-8") not in path.read_bytes()
        assert marker not in path.name
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
    contract = yaml.safe_load((ROOT / "system/contracts/backup-roots.yaml").read_text())
    trees = contract["roots"]["reading-memory"]["trees"]
    assert "derived" not in trees
    assert all(not str(tree).startswith("derived") for tree in trees)


def test_cache_disabled_parity_leaves_persistent_and_memory_unchanged(tmp_path, monkeypatch):
    core = _core_root(tmp_path)
    cache = _cache_for(core)
    embedder = _CountingEmbedder()
    item = _item("Cache-disabled parity synthetic statement.")
    memory = cache_mod.VectorLRU()
    _embed_with_persistent(embedder, cache, item, memory=memory)
    assert embedder.rows_embedded == 1
    persistent_stats = cache.stats()
    memory_stats = memory.stats()
    before_calls = len(embedder.calls)
    monkeypatch.setenv(cache_mod.NO_CACHE_ENV, "1")
    outcome = _embed_with_persistent(embedder, cache, item, memory=memory)
    assert outcome.no_cache is True
    assert outcome.embedded_rows == 1
    assert len(embedder.calls) == before_calls + 1
    assert cache.stats() == persistent_stats
    assert memory.stats() == memory_stats
    assert np.array_equal(outcome.vectors[0], _vector(item.text))


def test_small_persistent_caps_evict_and_stay_bounded(tmp_path):
    core = _core_root(tmp_path)
    max_bytes = cache_mod.model.DIM * 4 * 2
    cache = _cache_for(core, max_entries=2, max_bytes=max_bytes)
    embedder = _CountingEmbedder()
    outcomes = []
    for index in range(4):
        item = _item(f"Bounded cache record {index}.")
        outcomes.append(_embed_with_persistent(embedder, cache, item,
                                               memory=cache_mod.VectorLRU()))
    stats = cache.stats()
    assert stats["entries"] <= 2
    assert stats["bytes"] <= max_bytes
    assert stats["bytes"] <= stats["max_bytes"]
    assert all(outcome.vectors.shape == (1, cache_mod.model.DIM) for outcome in outcomes)
    # The oldest entries were evicted.
    old_key = cache_mod.embedding_key(
        cache_mod.default_identity(), field="card.paraphrase",
        record_digest=hashlib.sha256(b"Bounded cache record 0.").hexdigest(),
        chunk="", text="Bounded cache record 0.",
    )
    assert cache.get_many([old_key]) == {}


def test_corrupt_database_and_invalid_entry_recover(tmp_path):
    core = _core_root(tmp_path)
    cache = _cache_for(core)
    embedder = _CountingEmbedder()
    item = _item("Recoverable synthetic cache record.")
    first = _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    assert first.embedded_rows == 1
    cache.db_path.write_bytes(b"this is not a sqlite database")
    recovered = _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    assert recovered.embedded_rows == 1
    assert np.array_equal(recovered.vectors, first.vectors)
    assert cache.stats()["entries"] == 1
    import sqlite3
    with sqlite3.connect(cache.db_path) as con:
        con.execute("UPDATE vectors SET vector=zeroblob(3), nbytes=3")
    invalid = _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    assert invalid.embedded_rows == 1
    assert cache.stats()["entries"] == 1


def test_gc_prunes_old_policy_entries(tmp_path):
    core = _core_root(tmp_path)
    cache = _cache_for(core)
    embedder = _CountingEmbedder()
    item = _item("Policy pruning synthetic statement.")
    old_identity = replace(cache_mod.default_identity(), model_revision="old")
    _embed_with_persistent(embedder, cache, item, identity=old_identity,
                           memory=cache_mod.VectorLRU())
    assert cache.stats()["entries"] == 1
    new_identity = cache_mod.default_identity()
    deleted = cache.gc(policy=new_identity.policy_digest())
    assert deleted == 1
    outcome = _embed_with_persistent(embedder, cache, item, identity=new_identity,
                                     memory=cache_mod.VectorLRU())
    assert outcome.embedded_rows == 1
    assert cache.stats()["entries"] == 1


# ---------------------------------------------------- runtime integration


def test_semantic_runtime_embed_batch_uses_owned_cache_and_no_cache(monkeypatch):
    runtime.clear_embedding_cache()
    embedder = _CountingEmbedder()
    texts = ["runtime alpha", "runtime beta", "runtime alpha"]
    first = runtime.embed_batch(embedder, texts, field="runtime-test")
    assert embedder.calls == [["runtime alpha", "runtime beta"]]
    assert np.array_equal(first, np.stack([_vector(t) for t in texts]))
    second = runtime.embed_batch(embedder, texts, field="runtime-test")
    assert len(embedder.calls) == 1
    assert np.array_equal(second, first)
    monkeypatch.setenv(cache_mod.NO_CACHE_ENV, "1")
    third = runtime.embed_batch(embedder, texts, field="runtime-test")
    assert len(embedder.calls) == 2
    assert np.array_equal(third, first)
    monkeypatch.delenv(cache_mod.NO_CACHE_ENV)
    runtime.clear_embedding_cache()


def test_semantic_runtime_private_records_persist_and_fail_closed(tmp_path):
    runtime.clear_embedding_cache()
    core = _core_root(tmp_path)
    embedder = _CountingEmbedder()
    item = _item("Runtime private record synthetic text.")
    first = runtime.embed_private_records(embedder, [item], core_root=core,
                                          profile="runtime-profile")
    assert first.embedded_rows == 1 and first.diagnostic is None
    runtime.clear_embedding_cache()
    second = runtime.embed_private_records(embedder, [item], core_root=core,
                                           profile="runtime-profile")
    assert second.embedded_rows == 0 and second.persistent_hits == 1
    assert embedder.rows_embedded == 1
    assert np.array_equal(second.vectors, first.vectors)
    cache_path = core.parent / "reading-memory" / "derived" / "embeddings"
    partitions = [path for path in cache_path.iterdir() if path.is_dir()]
    assert len(partitions) == 1
    db_path = partitions[0] / "vectors-v3.sqlite3"
    os.chmod(db_path, 0o644)
    runtime.clear_embedding_cache()
    fallback = runtime.embed_private_records(embedder, [item], core_root=core,
                                              profile="runtime-profile")
    assert fallback.diagnostic is not None
    assert "EmbeddingCachePermissionError" in fallback.diagnostic
    assert fallback.embedded_rows == 1
    assert np.array_equal(fallback.vectors, first.vectors)
    runtime.clear_embedding_cache()


def test_runtime_no_cache_does_not_touch_private_cache(tmp_path, monkeypatch):
    runtime.clear_embedding_cache()
    core = _core_root(tmp_path)
    embedder = _CountingEmbedder()
    item = _item("No-cache runtime private statement.")
    monkeypatch.setenv(cache_mod.NO_CACHE_ENV, "1")
    outcome = runtime.embed_private_records(embedder, [item], core_root=core,
                                              profile="no-cache-profile")
    assert outcome.no_cache is True
    assert outcome.embedded_rows == 1
    assert not (core.parent / "reading-memory" / "derived").exists()
    monkeypatch.delenv(cache_mod.NO_CACHE_ENV)
    runtime.clear_embedding_cache()


# ------------------------------------------------- C01/C02/C12 corrections


def test_transaction_body_database_error_propagates_without_retry(tmp_path):
    import sqlite3

    core = _core_root(tmp_path)
    cache = _cache_for(core)
    with pytest.raises(sqlite3.DatabaseError, match="simulated during transaction body"):
        with cache._transaction() as _con:
            raise sqlite3.DatabaseError("simulated during transaction body")
    # The context manager closed its connection and left a usable database.
    assert cache.stats()["entries"] == 0


def test_transaction_body_failure_rolls_back_and_closes(tmp_path, monkeypatch):
    core = _core_root(tmp_path)
    cache = _cache_for(core)
    embedder = _CountingEmbedder()
    item = _item("rollback synthetic statement")
    _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    before = cache.stats()["entries"]
    import sqlite3

    real_connect = cache_mod.sqlite3.connect
    opened = []

    def tracking_connect(*args, **kwargs):
        con = real_connect(*args, **kwargs)
        opened.append(con)
        return con

    monkeypatch.setattr(cache_mod.sqlite3, "connect", tracking_connect)

    with pytest.raises(sqlite3.DatabaseError):
        with cache._transaction() as con:
            con.execute("DELETE FROM vectors")
            raise sqlite3.DatabaseError("body failure after mutation")
    assert before == cache.stats()["entries"] == 1
    # Every opened connection must be closed after the failure.
    for con in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            con.execute("SELECT 1")


def test_malformed_persisted_rows_are_rejected_and_deleted(tmp_path):
    import sqlite3

    core = _core_root(tmp_path)
    cache = _cache_for(core)
    identity = cache_mod.default_identity()
    embedder = _CountingEmbedder()
    item = _item("Malformed persisted metadata check.")
    _embed_with_persistent(embedder, cache, item, identity=identity,
                           memory=cache_mod.VectorLRU())
    key = cache_mod.embedding_key(
        identity, field=item.field, record_digest=item.record_digest,
        chunk=item.chunk, text=item.text,
    )
    cases = [
        ("dim = 'bad'", None),
        ("nbytes = 'bad'", None),
        ("dtype = 'float64'", None),
        ("dim = 999", None),
        ("nbytes = 3", None),
        ("vector = zeroblob(3), nbytes = 3", None),
        ("policy = 'not-a-digest'", None),
        ("vector = ?", np.full(cache_mod.model.DIM, np.nan, dtype="<f4").tobytes()),
    ]
    for assignment, blob in cases:
        # Seed a clean row before each corruption case.
        _embed_with_persistent(embedder, cache, item, identity=identity,
                               memory=cache_mod.VectorLRU())
        with sqlite3.connect(cache.db_path) as con:
            if blob is None:
                con.execute(f"UPDATE vectors SET {assignment} WHERE key=?", (key,))
            else:
                con.execute("UPDATE vectors SET vector=? WHERE key=?", (blob, key))
        got = cache.get_many([key], policy=identity.policy_digest())
        assert got == {}, assignment
        assert cache.stats()["entries"] == 0


def test_malformed_clock_metadata_recovers_without_fabricating(tmp_path):
    import sqlite3

    core = _core_root(tmp_path)
    cache = _cache_for(core)
    embedder = _CountingEmbedder()
    item = _item("Clock metadata sanity.")
    _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    with sqlite3.connect(cache.db_path) as con:
        con.execute("UPDATE meta SET value='bad' WHERE key='clock'")
    second = _embed_with_persistent(embedder, cache, item,
                                    memory=cache_mod.VectorLRU())
    assert second.embedded_rows == 0 and second.persistent_hits == 1
    with sqlite3.connect(cache.db_path) as con:
        clock = con.execute("SELECT value FROM meta WHERE key='clock'").fetchone()[0]
    assert int(clock) >= 1


def test_busy_locked_cache_fails_to_memory_only(tmp_path, monkeypatch):
    core = _core_root(tmp_path)
    cache = _cache_for(core)
    embedder = _CountingEmbedder()
    item = _item("Busy lock fallback statement.")
    real_connect = cache_mod.sqlite3.connect
    calls = {"count": 0}

    def locked_connect(*args, **kwargs):
        calls["count"] += 1
        exc = cache_mod.sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = cache_mod.sqlite3.SQLITE_BUSY
        raise exc

    monkeypatch.setattr(cache_mod.sqlite3, "connect", locked_connect)
    with pytest.raises(cache_mod.EmbeddingCacheError, match="busy"):
        cache.get_many(["a" * 64])
    assert calls["count"] == 1
    outcome = runtime.embed_private_records(
        embedder, [item], core_root=core, profile="busy-profile"
    )
    assert outcome.diagnostic is not None
    assert np.array_equal(outcome.vectors[0], _vector(item.text))
    monkeypatch.setattr(cache_mod.sqlite3, "connect", real_connect)


def test_corruption_recovery_is_bounded_and_coordinated(tmp_path):
    import sqlite3

    core = _core_root(tmp_path)
    cache = _cache_for(core)
    embedder = _CountingEmbedder()
    item = _item("Bounded corruption recovery statement.")
    _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    assert stat.S_IMODE(cache.recovery_lock_path.stat().st_mode) == 0o600
    cache.db_path.write_bytes(b"not a database")
    recovered = _embed_with_persistent(embedder, cache, item,
                                       memory=cache_mod.VectorLRU())
    assert recovered.embedded_rows == 1
    # A persistent body DatabaseError is retried once and raised as the
    # cache failure, never as a generator RuntimeError.
    def always_failing(_con):
        raise sqlite3.DatabaseError("persistent DatabaseError")

    with pytest.raises(cache_mod.EmbeddingCacheError, match="cannot be read"):
        cache._run_operation(always_failing)


def test_concurrent_first_creation_and_recovery_stay_safe(tmp_path):
    core = _core_root(tmp_path)
    embedder = _CountingEmbedder()
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            barrier.wait(timeout=5)
            item = _item(f"Concurrent cache creation record {index}.")
            outcome = runtime.embed_private_records(
                embedder, [item], core_root=core, profile="concurrent-profile"
            )
            assert outcome.vectors.shape == (1, cache_mod.model.DIM)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert errors == []
    cache = _cache_for(core, profile="concurrent-profile")
    assert cache.stats()["entries"] >= 1
    # Recover the same shared partition while another thread reads it.
    read_errors: list[BaseException] = []
    stop = threading.Event()

    def reader() -> None:
        try:
            while not stop.is_set():
                cache.get_many(
                    [cache_mod.embedding_key(
                        cache_mod.default_identity(), field="card.paraphrase",
                        record_digest=_item("Concurrent cache creation record 0.").record_digest,
                        chunk="", text="Concurrent cache creation record 0.",
                    )]
                )
        except BaseException as exc:
            read_errors.append(exc)

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        cache._recover_corrupt()
    finally:
        stop.set()
        thread.join(timeout=5)
    assert read_errors == []


def test_identity_validation_and_real_policy_fields():
    identity = cache_mod.default_identity()
    assert identity.representation_version != "embedding-v1"
    assert identity.semantic_generation
    for bad in (
        replace(identity, semantic_generation=""),
        replace(identity, representation_version=""),
        replace(identity, dimension=0),
        replace(identity, model_id=""),
        replace(identity, chunk_window=1, chunk_stride=2),
    ):
        with pytest.raises(cache_mod.EmbeddingRequestError):
            cache_mod.validate_identity(bad)
        with pytest.raises(cache_mod.EmbeddingRequestError):
            bad.policy_digest()
    assert cache_mod.validate_identity(identity).policy_digest() == identity.policy_digest()


def test_vector_lru_commit_uses_request_order_and_last_duplicate(tmp_path):
    cache = cache_mod.VectorLRU(max_entries=1)
    embedder = _CountingEmbedder()
    identity = cache_mod.default_identity()
    cache_mod.embed_texts(embedder, ["old"], cache=cache, identity=identity)
    cache_mod.embed_texts(embedder, ["new", "old"], cache=cache, identity=identity)
    # "old" was requested last, so it is the surviving most-recent entry.
    assert embedder.calls == [["old"], ["new"]]
    again = cache_mod.embed_texts(embedder, ["old"], cache=cache, identity=identity)
    assert embedder.calls == [["old"], ["new"]]
    assert np.array_equal(again.vectors, np.stack([_vector("old")]))

    dup_cache = cache_mod.VectorLRU(max_entries=2)
    dup_embedder = _CountingEmbedder()
    cache_mod.embed_texts(dup_embedder, ["a", "b", "a"], cache=dup_cache,
                          identity=identity)
    # Last occurrence of "a" is newest, so "b" is the evicted one when c arrives.
    cache_mod.embed_texts(dup_embedder, ["c"], cache=dup_cache, identity=identity)
    assert dup_embedder.calls[-1] == ["c"]
    before = len(dup_embedder.calls)
    cache_mod.embed_texts(dup_embedder, ["a", "c"], cache=dup_cache, identity=identity)
    assert len(dup_embedder.calls) == before
    # "b" is gone and re-embeds; requesting b and c drops a (oldest now).
    cache_mod.embed_texts(dup_embedder, ["b"], cache=dup_cache, identity=identity)
    assert dup_embedder.calls[-1] == ["b"]
    # All-fresh batch larger than bounds keeps the last requested rows.
    small = cache_mod.VectorLRU(max_entries=2)
    small_embedder = _CountingEmbedder()
    cache_mod.embed_texts(small_embedder, ["x0", "x1", "x2", "x3"],
                          cache=small, identity=identity)
    before = len(small_embedder.calls)
    cache_mod.embed_texts(small_embedder, ["x2", "x3"], cache=small,
                          identity=identity)
    assert len(small_embedder.calls) == before


def test_memory_private_partitions_include_profile_store_and_authorization(tmp_path):
    runtime.clear_embedding_cache()
    core_a = _core_root(tmp_path, "a")
    core_b = _core_root(tmp_path, "b")
    embedder = _CountingEmbedder()
    item = _item("Partitioned private memory statement.")
    first = runtime.embed_private_records(embedder, [item], core_root=core_a,
                                          profile="profile-a")
    assert first.embedded_rows == 1
    second = runtime.embed_private_records(embedder, [item], core_root=core_a,
                                           profile="profile-b")
    assert second.embedded_rows == 1 and second.persistent_hits == 0
    third = runtime.embed_private_records(embedder, [item], core_root=core_b,
                                          profile="profile-a")
    assert third.embedded_rows == 1 and third.persistent_hits == 0
    # Repeating one authorized partition still reuses memory with the same embedder.
    again = runtime.embed_private_records(embedder, [item], core_root=core_a,
                                          profile="profile-a")
    assert again.embedded_rows == 0 and embedder.rows_embedded == 3
    # Public transient embedding cache is a separate partition from private records.
    public = runtime.embed_batch(embedder, ["Partitioned private memory statement."],
                                 field="query")
    assert public.shape == (1, cache_mod.model.DIM)
    assert embedder.rows_embedded == 4
    runtime.clear_embedding_cache()


def test_private_and_public_partitions_do_not_share_vectors(tmp_path):
    runtime.clear_embedding_cache()
    core = _core_root(tmp_path)
    embedder = _CountingEmbedder()
    text = "Shared wording across public and private partitions."
    public = runtime.embed_batch(embedder, [text], field="card.paraphrase")
    assert embedder.rows_embedded == 1
    private = runtime.embed_private_records(
        embedder, [_item(text)], core_root=core, profile="default"
    )
    assert private.embedded_rows == 1
    assert embedder.rows_embedded == 2
    assert np.array_equal(public[0], private.vectors[0])
    runtime.clear_embedding_cache()


def test_persistent_disk_bound_compacts_and_leaves_no_journal(tmp_path):
    core = _core_root(tmp_path)
    cache = _cache_for(core, max_entries=8, max_bytes=cache_mod.model.DIM * 4 * 8,
                       max_db_bytes=64 * 1024)
    embedder = _CountingEmbedder()
    for index in range(60):
        item = _item(f"Disk bound synthetic record {index}.")
        _embed_with_persistent(embedder, cache, item, memory=cache_mod.VectorLRU())
    stats = cache.stats()
    assert stats["entries"] <= 8
    assert stats["bytes"] <= cache_mod.model.DIM * 4 * 8
    assert int(stats["db_bytes"]) <= 64 * 1024 + 16 * 1024
    for suffix in ("-journal", "-wal", "-shm"):
        assert not (cache.partition / f"{cache.db_path.name}{suffix}").exists()
    # Disk maintenance ran under the exclusive partition lock without errors.
    assert cache.get_many(
        [cache_mod.embedding_key(
            cache_mod.default_identity(), field="card.paraphrase",
            record_digest=_item("Disk bound synthetic record 59.").record_digest,
            chunk="", text="Disk bound synthetic record 59.",
        )],
        policy=cache_mod.default_identity().policy_digest(),
    )


def test_onx_e5_embed_bounds_internal_inference_microbatches(monkeypatch):
    import numpy as np

    embedder = object.__new__(runtime.OnnxE5Embedder)
    embedder.numpy = np
    embedder._truncation_lock = threading.Lock()
    embedder.input_types = {"input_ids": "tensor(int64)", "attention_mask": "tensor(int64)"}
    embedder.output = "last_hidden_state"
    recorded: list[tuple[int, int, int]] = []

    class _Item:
        def __init__(self, ids, mask=None):
            self.ids = ids
            self.attention_mask = mask if mask is not None else [1] * len(ids)

    class _Tokenizer:
        truncations: list[tuple[int, str]] = []

        def enable_truncation(self, limit, direction="right"):
            self.truncations.append((int(limit), str(direction)))

        def encode_batch(self, texts):
            raw = []
            for text in texts:
                length = 512 if text.startswith("long") else min(40, max(4, len(text) % 37 + 4))
                raw.append([(ord(text[0]) + i) % 97 + 1 for i in range(length)])
            width = max(len(ids) for ids in raw)
            return [
                _Item(ids + [0] * (width - len(ids)),
                      [1] * len(ids) + [0] * (width - len(ids)))
                for ids in raw
            ]

    class _Session:
        def run(self, _outputs, inputs):
            ids = inputs["input_ids"]
            rows, length = ids.shape
            recorded.append((rows, length, rows * length))
            assert rows <= runtime.MAX_INFERENCE_ROWS
            assert rows * length <= runtime.MAX_INFERENCE_TOKENS or rows == 1
            hidden = ids[:, :, None].astype(np.float32) * np.ones(
                (1, 1, cache_mod.model.DIM), dtype=np.float32
            )
            return [hidden]

    embedder.tokenizer = _Tokenizer()
    embedder.session = _Session()
    texts = [f"long-{i}" for i in range(20)] + [f"short-{i}" for i in range(300)]
    vectors = embedder.embed(texts)
    assert vectors.shape == (len(texts), cache_mod.model.DIM)
    assert len(recorded) > 1
    assert sum(tokens for _, _, tokens in recorded) <= 20 * 512 + 300 * 40
    assert all(rows <= runtime.MAX_INFERENCE_ROWS for rows, _l, _t in recorded)
    assert all(tokens <= runtime.MAX_INFERENCE_TOKENS for _r, _l, tokens in recorded)
    # Order and duplicate preservation: repeated input gives identical vector.
    duplicate = embedder.embed(["short-5", "short-5"])
    assert np.array_equal(duplicate[0], duplicate[1])
    assert np.array_equal(duplicate[0], vectors[20 + 5])
    # Empty request returns an empty matrix without touching the session.
    assert embedder.embed([]).shape == (0, cache_mod.model.DIM)
    # An explicit encoder token limit is applied and restored around inference.
    limited = embedder.embed(["short-1", "short-2"], max_len=128)
    assert limited.shape == (2, cache_mod.model.DIM)
    assert embedder.tokenizer.truncations[-2:] == [(128, "right"), (512, "right")]


def test_physical_limit_independent_of_logical_limit(tmp_path):
    cache = _cache_for(_core_root(tmp_path), max_db_bytes=65536)
    identity = cache_mod.default_identity()
    cache.put_many({hashlib.sha256(str(i).encode()).hexdigest(): _vector(str(i))
                    for i in range(128)}, policy=identity.policy_digest())
    stats = cache.stats()
    assert 0 < stats["entries"] < 128
    assert stats["db_bytes"] <= 65536


@pytest.mark.parametrize("stage", ["BEGIN IMMEDIATE", "COMMIT"])
def test_io_failure_preserves_prior_cache_and_closes(tmp_path, monkeypatch, stage):
    import sqlite3

    cache = _cache_for(_core_root(tmp_path))
    policy = cache_mod.default_identity().policy_digest()
    cache.put_many({"a" * 64: _vector("ok")}, policy=policy)
    real = sqlite3.connect
    closed = []

    class Broken(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == stage:
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *args)

        def close(self):
            super().close()
            closed.append(True)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, **k, factory=Broken))
        with pytest.raises(cache_mod.EmbeddingCacheError):
            cache.put_many({"b" * 64: _vector("fail")}, policy=policy)
    assert closed == [True]
    assert cache.get_many(["a" * 64], policy=policy)
    assert cache.get_many(["b" * 64], policy=policy) == {}


def test_stage1d_read_only_get_many_below_watermark_and_io_failure(tmp_path, monkeypatch):
    import sqlite3

    cache = _cache_for(_core_root(tmp_path))
    policy = cache_mod.default_identity().policy_digest()
    assert cache.max_entries == 262_144
    assert cache.max_bytes == 256 * 1024 * 1024

    keys = [hashlib.sha256(f"k-{i}".encode()).hexdigest() for i in range(16)]
    cache.put_many({k: _vector(k) for k in keys}, policy=policy)
    before_stat = os.stat(cache.db_path)

    # Verify O(1) capacity check: get_many() executes ZERO COUNT(*)/SUM() scans over vectors.
    real = sqlite3.connect
    executed_sql: list[str] = []

    class SpyRead(sqlite3.Connection):
        def execute(self, sql, *args):
            executed_sql.append(str(sql))
            return super().execute(sql, *args)

    with sqlite3.connect(cache.db_path) as check_con:
        dv_before = check_con.execute("PRAGMA data_version").fetchone()[0]
        with monkeypatch.context() as spy_patch:
            spy_patch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, **k, factory=SpyRead))
            got = cache.get_many(keys, policy=policy)
        dv_after = check_con.execute("PRAGMA data_version").fetchone()[0]
    after_stat = os.stat(cache.db_path)
    assert len(got) == 16
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns
    assert after_stat.st_ctime_ns == before_stat.st_ctime_ns
    assert dv_after == dv_before
    assert cache.last_near_capacity_event is None
    assert not any(
        ("COUNT(" in s.upper() or "SUM(" in s.upper()) and "VECTORS" in s.upper()
        for s in executed_sql
    ), f"get_many() ran linear vectors scan: {executed_sql}"

    # BEGIN DEFERRED failure in read-only path closes connection and fails cleanly.
    closed: list[bool] = []

    class BrokenRead(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "BEGIN DEFERRED":
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *args)

        def close(self):
            super().close()
            closed.append(True)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, **k, factory=BrokenRead))
        with pytest.raises(cache_mod.EmbeddingCacheError):
            cache.get_many([keys[0]], policy=policy)
    assert closed == [True]
    assert cache.get_many([keys[0]], policy=policy)


def test_stage1d_watermarked_epoch_lru_near_capacity_churn_and_diagnostic(tmp_path):
    """Compare Watermarked Epoch LRU vs strict per-read LRU on 75%->100% churn + latency."""
    import statistics
    import time
    from collections import OrderedDict

    max_entries = 128
    hot_count = 64
    cache = _cache_for(
        _core_root(tmp_path),
        max_entries=max_entries,
        max_bytes=cache_mod.model.DIM * 4 * max_entries,
        max_db_bytes=16 * 1024 * 1024,
    )
    policy = cache_mod.default_identity().policy_digest()
    hot_keys = [hashlib.sha256(f"hot-{i}".encode()).hexdigest() for i in range(hot_count)]
    cold_seed = [hashlib.sha256(f"cold-seed-{i}".encode()).hexdigest() for i in range(40)]

    # Reference strict per-read LRU running the identical operation trace.
    strict_lru: OrderedDict[str, None] = OrderedDict()

    def strict_put(keys_seq: list[str]) -> None:
        for k in keys_seq:
            strict_lru[k] = None
            strict_lru.move_to_end(k)
        while len(strict_lru) > max_entries:
            strict_lru.popitem(last=False)

    def strict_get(keys_seq: list[str]) -> int:
        hits = 0
        for k in keys_seq:
            if k in strict_lru:
                strict_lru.move_to_end(k)
                hits += 1
        return hits

    # Fill to 104 / 128 = 81.25% (>= 75% watermark) with hot inserted oldest.
    cache.put_many({k: _vector(k) for k in hot_keys}, policy=policy)
    cache.put_many({k: _vector(k) for k in cold_seed}, policy=policy)
    strict_put(hot_keys)
    strict_put(cold_seed)

    # Touch hot keys while at 81.25% fill -> emits near_capacity and promotes stale hot keys.
    hit_hot = cache.get_many(hot_keys, policy=policy)
    assert len(hit_hot) == hot_count
    assert strict_get(hot_keys) == hot_count
    assert cache.last_near_capacity_event is not None
    assert cache.last_near_capacity_event["entries"] == hot_count + len(cold_seed)

    # Churn 240 brand-new cold entries across the 100% cap while reading hot set and measuring latency.
    hot_hits = 0
    strict_hits = 0
    hot_queries = 0
    latencies_ms: list[float] = []
    for step in range(12):
        batch_cold = [
            hashlib.sha256(f"churn-{step}-{j}".encode()).hexdigest()
            for j in range(20)
        ]
        cache.put_many({k: _vector(k) for k in batch_cold}, policy=policy)
        strict_put(batch_cold)
        t0 = time.perf_counter()
        got = cache.get_many(hot_keys, policy=policy)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        hot_hits += len(got)
        strict_hits += strict_get(hot_keys)
        hot_queries += len(hot_keys)

    watermarked_rate = hot_hits / hot_queries
    strict_rate = strict_hits / hot_queries
    sorted_lat = sorted(latencies_ms)
    median_ms = statistics.median(sorted_lat)
    p95_ms = sorted_lat[max(0, int(len(sorted_lat) * 0.95) - 1)]
    assert strict_rate == 1.0
    assert watermarked_rate >= 0.95 * strict_rate, (
        f"watermarked hit rate {watermarked_rate:.3f} trailed strict LRU {strict_rate:.3f}"
    )
    assert median_ms < 50.0 and p95_ms < 150.0, (
        f"near-capacity get_many latency too high: median={median_ms:.2f}ms p95={p95_ms:.2f}ms"
    )
    assert cache.stats()["entries"] <= max_entries


def test_query_embeddings_expire_across_fresh_request_contexts() -> None:
    """P0-3 negative control: query embeddings NEVER survive across request boundaries."""
    import contextvars

    from learning_os.adapters.study_read_worker import _reset_module_globals

    runtime.clear_embedding_cache()
    embedder = _CountingEmbedder()

    def _run_one_request() -> np.ndarray:
        with runtime.request_query_cache():
            first = runtime.embed_batch(embedder, ["query: Chebyshev bound"], field="query")
            # Within the SAME request, identical query deduplicates.
            again = runtime.embed_batch(embedder, ["query: Chebyshev bound"], field="query")
            assert np.array_equal(first, again)
            return first

    ctx1 = contextvars.Context()
    vec1 = ctx1.run(_run_one_request)
    assert embedder.rows_embedded == 1
    _reset_module_globals(clear_caches=False)

    ctx2 = contextvars.Context()
    vec2 = ctx2.run(_run_one_request)
    assert np.array_equal(vec1, vec2)
    # Encoder MUST run a second time across the fresh request context!
    assert embedder.rows_embedded == 2

    # Even direct embed_batch(..., field="query") without request_query_cache never caches globally.
    ctx3 = contextvars.Context()
    ctx3.run(runtime.embed_batch, embedder, ["query: Chebyshev bound"], field="query")
    ctx4 = contextvars.Context()
    ctx4.run(runtime.embed_batch, embedder, ["query: Chebyshev bound"], field="query")
    assert embedder.rows_embedded == 4
    runtime.clear_embedding_cache()


def test_persistent_mixed_order_survives_restart(tmp_path):
    cache = _cache_for(_core_root(tmp_path), max_entries=2)
    a, b, c = [_item(s) for s in ("first", "second", "third")]

    def request(rows):
        return cache_mod.embed_items(_CountingEmbedder(), rows, persistent_cache=cache)

    request([a, b])
    mixed = request([a, c, b, a])
    assert mixed.persistent_hits == 2 and mixed.embedded_rows == 1
    assert request([a, b]).embedded_rows == 0
    assert request([c]).embedded_rows == 1
    policy = cache_mod.default_identity().policy_digest()
    keys = [ch * 64 for ch in "abc"]
    cache.put_many([(k, _vector(k)) for k in keys[:2]], policy=policy)
    cache.get_many([keys[1], keys[0], keys[1], keys[0]], policy=policy)
    cache.put_many({keys[2]: _vector("last")}, policy=policy)
    assert set(cache.get_many(keys, policy=policy)) == {keys[0], keys[2]}


def test_ordered_keys_match_the_matrix_with_repeats_and_one_policy_digest(monkeypatch):
    items = [_item("alpha"), _item("beta"), _item("alpha"), _item("alpha", chunk="1")]
    identity = cache_mod.default_identity()
    expected = tuple(
        cache_mod.embedding_key(identity, field=i.field, record_digest=i.record_digest,
                                chunk=i.chunk, text=i.text)
        for i in items
    )
    calls = []
    original = cache_mod.EmbeddingIdentity.policy_digest

    def counted(self):
        calls.append(self)
        return original(self)

    monkeypatch.setattr(cache_mod.EmbeddingIdentity, "policy_digest", counted)
    result = cache_mod.embed_items(_CountingEmbedder(), items, identity=identity, batch_rows=2)
    assert calls == [identity]
    assert result.ordered_keys == expected
    assert result.embedded_rows == 3
    assert np.array_equal(result.vectors, np.stack([_vector(i.text) for i in items]))


def test_same_shape_substitution_repairs_only_damaged_row(tmp_path):
    import sqlite3

    cache = _cache_for(_core_root(tmp_path))
    encoder = _CountingEmbedder()
    items = [_item("alpha"), _item("beta"), _item("alpha")]

    def read():
        return cache_mod.embed_items(
            encoder, items, memory_cache=cache_mod.VectorLRU(), persistent_cache=cache,
            persist=True,
        )

    cold = read()
    assert cold.embedded_rows == 2 and read().embedded_rows == 0
    key, other, _ = cold.ordered_keys
    with sqlite3.connect(cache.db_path) as con:
        con.execute("UPDATE vectors SET vector=(SELECT vector FROM vectors WHERE key=?) "
                    "WHERE key=?", (other, key))
    repaired = read()
    assert repaired.embedded_rows == 1 and encoder.calls[-1] == ["alpha"]
    assert np.array_equal(repaired.vectors, cold.vectors)
    warm = read()
    assert warm.embedded_rows == 0 and np.array_equal(warm.vectors, cold.vectors)


def test_row_checksum_binds_key_policy_and_bytes_without_requested_policy(tmp_path):
    import sqlite3

    cache = _cache_for(_core_root(tmp_path))
    policy = cache_mod.default_identity().policy_digest()
    original, other = "a" * 64, "b" * 64
    for sql, args, requested in (
        ("UPDATE vectors SET key=?", (other,), other),
        ("UPDATE vectors SET policy=?", (other,), original),
        ("UPDATE vectors SET checksum=zeroblob(32)", (), original),
    ):
        cache.put_many({original: _vector("A")}, policy=policy)
        with sqlite3.connect(cache.db_path) as con:
            con.execute(sql, args)
        assert cache.get_many([requested]) == {}
        assert cache.stats()["entries"] == 0


@pytest.mark.parametrize("shared", [False, True])
def test_vector_format_rolls_forward_without_opening_legacy_files(tmp_path, shared):
    import sqlite3

    core = _core_root(tmp_path)
    cls = cache_mod.SharedCanonicalCache if shared else cache_mod.PersistentEmbeddingCache
    cache = cls(core, max_db_bytes=256 * 1024)
    legacy = cache.partition / "vectors.sqlite3"
    legacy.parent.mkdir(parents=True, mode=0o700)
    # The cache enforces owner-only permissions at every level.
    for parent in legacy.parents:
        if parent == cache.store_root:
            break
        parent.chmod(0o700)
    with sqlite3.connect(legacy) as con:
        con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.execute("INSERT INTO meta VALUES('schema_version','2')")
        con.execute("CREATE TABLE vectors (key TEXT PRIMARY KEY, vector BLOB)")
        con.execute("INSERT INTO vectors VALUES(?, ?)", ("a" * 64, _vector("old").tobytes()))
    legacy.chmod(0o600)
    old_bytes = legacy.read_bytes()
    old_stat = legacy.stat()
    identity = cache_mod.default_identity()
    assert replace(identity, cache_schema_version=2).policy_digest() != identity.policy_digest()
    assert cache.db_path == cache.partition / "vectors-v3.sqlite3"
    assert cache.get_many(["a" * 64]) == {}
    assert not cache.db_path.exists()
    cache._prepare()
    assert cache.stats()["entries"] == 0
    assert cache.stats()["schema_version"] == 3
    if not shared:
        cache.put_many({"a" * 64: _vector("new")}, policy=identity.policy_digest())
        assert np.array_equal(cache.get_many(["a" * 64])["a" * 64], _vector("new"))
    cache._recover_corrupt()
    assert legacy.read_bytes() == old_bytes
    assert legacy.stat().st_mtime_ns == old_stat.st_mtime_ns
    with sqlite3.connect(legacy.as_uri() + "?mode=ro", uri=True) as con:
        assert con.execute("SELECT vector FROM vectors").fetchone()[0] == _vector("old").tobytes()


def test_legacy_space_and_sidecars_fail_to_memory_without_discard(tmp_path):
    core = _core_root(tmp_path)
    cache = _cache_for(core, max_db_bytes=128 * 1024)
    legacy = cache.partition / "vectors.sqlite3"
    legacy.write_bytes(b"v" * 8192)
    legacy.chmod(0o600)
    encoder = _CountingEmbedder()
    item = _item("keep original")
    cold = _embed_with_persistent(encoder, cache, item)
    assert cold.diagnostic is None and cold.embedded_rows == 1
    before = cache.db_path.read_bytes()
    journal = legacy.with_name(legacy.name + "-journal")
    journal.write_bytes(b"j" * 96 * 1024)
    journal.chmod(0o600)
    disabled, diagnostic = cache_mod.open_private_cache(core, max_db_bytes=128 * 1024)
    assert disabled is None and diagnostic
    fallback = _embed_with_persistent(encoder, cache, item)
    assert fallback.diagnostic and fallback.embedded_rows == 1
    assert np.array_equal(fallback.vectors, cold.vectors)
    assert journal.read_bytes() == b"j" * 96 * 1024
    assert legacy.read_bytes() == b"v" * 8192 and cache.db_path.read_bytes() == before
    journal.unlink()
    assert _embed_with_persistent(encoder, cache, item).embedded_rows == 0


def test_repair_does_not_remove_concurrently_replaced_row(tmp_path, monkeypatch):
    import sqlite3

    cache = _cache_for(_core_root(tmp_path))
    other = _cache_for(cache.core_root)
    key, policy = "d" * 64, cache_mod.default_identity().policy_digest()
    vector = _vector("concurrent")
    cache.put_many({key: vector}, policy=policy)
    with sqlite3.connect(cache.db_path) as con:
        con.execute("UPDATE vectors SET vector=zeroblob(nbytes)")
    write = cache._run_operation

    def repair_first(operation):
        other.put_many({key: vector}, policy=policy)
        return write(operation)

    monkeypatch.setattr(cache, "_run_operation", repair_first)
    assert cache.get_many([key], policy=policy) == {}
    assert np.array_equal(other.get_many([key], policy=policy)[key], vector)


def test_checksum_does_not_replace_finite_check_or_retain_other_rows(tmp_path):
    import sqlite3

    cache = _cache_for(_core_root(tmp_path))
    policy = cache_mod.default_identity().policy_digest()
    keys = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(905)]
    cache.put_many({key: _vector(key) for key in keys}, policy=policy)
    bad = np.full(cache_mod.model.DIM, np.nan, dtype="<f4").tobytes()
    digest = cache_mod._vector_checksum(keys[0], policy, cache_mod.model.DIM, bad)
    with sqlite3.connect(cache.db_path) as con:
        con.execute("UPDATE vectors SET vector=?,checksum=? WHERE key=?", (bad, digest, keys[0]))
    got = cache.get_many(keys, policy=policy)
    assert set(got) == set(keys[1:])
    assert all(v.flags.owndata and np.array_equal(v, _vector(k)) for k, v in got.items())
    assert cache.stats()["entries"] == 904


def test_onnx_e5_concurrent_bulk_embed_preserves_bytes_duplicates_partial_cache_and_errors(
    tmp_path, monkeypatch,
):
    """Verify bounded concurrent bulk embedding matches sequential bytes, errors, and thresholds."""
    import threading
    import time

    def _make_fake_embedder(*, threads: int = 2, max_bulk: int = 4, fail_groups: dict[int, tuple[float, str]] | None = None):
        embedder = object.__new__(runtime.OnnxE5Embedder)
        embedder.numpy = np
        embedder._truncation_lock = threading.Lock()
        embedder._threads = threads
        embedder._max_bulk_workers = max_bulk
        embedder.input_types = {"input_ids": "tensor(int64)", "attention_mask": "tensor(int64)"}
        embedder.output = "last_hidden_state"
        call_threads: set[int] = set()
        group_calls: list[int] = []
        call_lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0
        tok_active = 0

        class _Item:
            def __init__(self, ids: list[int], mask: list[int]) -> None:
                self.ids = ids
                self.attention_mask = mask

        class _Tokenizer:
            def enable_truncation(self, _limit: int, direction: str = "right") -> None:
                assert tok_active == 0

            def encode_batch(self, texts):
                nonlocal tok_active
                with call_lock:
                    tok_active += 1
                    assert tok_active == 1
                try:
                    raw = []
                    for text in texts:
                        # 300 tokens -> 6 rows per group (2048 // 300 = 6)
                        length = 300 if "long-" in text else 24
                        seed = sum(ord(ch) for ch in text) % 97 + 1
                        raw.append([(seed + i) % 101 + 1 for i in range(length)])
                    width = max(len(ids) for ids in raw)
                    return [
                        _Item(ids + [0] * (width - len(ids)), [1] * len(ids) + [0] * (width - len(ids)))
                        for ids in raw
                    ]
                finally:
                    with call_lock:
                        tok_active -= 1

        class _Session:
            def run(self, _outputs, inputs):
                nonlocal in_flight, max_in_flight
                ids = inputs["input_ids"]
                with call_lock:
                    call_threads.add(threading.get_ident())
                    group_calls.append(int(ids.shape[0]))
                    in_flight += 1
                    if in_flight > max_in_flight:
                        max_in_flight = in_flight
                try:
                    if fail_groups is not None:
                        # Identify group by deterministic first-row token pattern
                        first_tok = int(ids[0, 0])
                        for trigger_tok, (delay_s, msg) in fail_groups.items():
                            if first_tok == trigger_tok:
                                if delay_s:
                                    time.sleep(delay_s)
                                raise ValueError(msg)
                    time.sleep(0.004)
                    hidden = ids[:, :, None].astype(np.float32) * np.ones(
                        (1, 1, cache_mod.model.DIM), dtype=np.float32
                    )
                    return [hidden]
                finally:
                    with call_lock:
                        in_flight -= 1

        embedder.tokenizer = _Tokenizer()
        embedder.session = _Session()
        return embedder, call_threads, group_calls, lambda: max_in_flight

    # 1. CPU-aware capping & sequential threshold checks
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    e_par, threads_par, _, max_par = _make_fake_embedder(threads=2, max_bulk=4)
    assert e_par._bulk_worker_count(1) == 1
    assert e_par._bulk_worker_count(runtime.MIN_PARALLEL_GROUPS - 1) == 1
    assert e_par._bulk_worker_count(runtime.MIN_PARALLEL_GROUPS) == 4
    e_builder, _, _, _ = _make_fake_embedder(threads=8, max_bulk=4)
    assert e_builder._bulk_worker_count(10) == 1  # 12 // 8 == 1 -> builder stays single-caller
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    assert e_par._bulk_worker_count(10) == 2  # 4-core host caps 2T session to 2 callers
    monkeypatch.setattr(os, "cpu_count", lambda: 12)

    # 2. Small query stays strictly sequential on caller thread
    main_tid = threading.get_ident()
    e_small, threads_small, _, _ = _make_fake_embedder(threads=2, max_bulk=4)
    small_out = e_small.embed(["short-a", "short-b", "short-c"], max_len=128)
    assert small_out.shape == (3, cache_mod.model.DIM)
    assert threads_small == {main_tid}

    # 3. Bulk fill with duplicates + mixed lengths matches sequential byte-for-byte
    texts = [f"long-{i:03d}" for i in range(42)] + ["long-005", "short-1", "short-1", "long-012"]
    e_seq, _, _, _ = _make_fake_embedder(threads=2, max_bulk=1)
    ref = e_seq.embed(texts, max_len=320)
    got = e_par.embed(texts, max_len=320)
    assert np.array_equal(got, ref)
    assert np.array_equal(got[5], got[42])  # duplicate preserved identically
    assert np.array_equal(got[43], got[44])
    assert 1 < max_par() <= 4
    assert len(threads_par) >= 2

    # 4. Partial persistent cache fill (private & public authority partitions) matches byte-for-byte
    core = _core_root(tmp_path)
    items = [_item(t) for t in texts]
    # Pre-seed 10 items in private persistent cache, then fill remaining misses via concurrent embedder
    priv_cache = _cache_for(core, profile="t1-study")
    pre = cache_mod.embed_items(e_seq, items[:10], persistent_cache=priv_cache)
    assert pre.embedded_rows == 10
    par_priv = cache_mod.embed_items(e_par, items, persistent_cache=priv_cache)
    seq_priv = cache_mod.embed_items(e_seq, items, no_cache=True)
    assert np.array_equal(par_priv.vectors, seq_priv.vectors)
    assert par_priv.persistent_hits == 10

    # 5. Deterministic lowest-index group error even when a later group fails sooner
    # Construct 48 long rows (8 groups of 6) where group 1 fails slowly (0.04s) and group 3 fails immediately (0.0s).
    err_texts = [f"long-{chr(65 + (i // 6))}-{i:02d}" for i in range(48)]
    e_probe, _, _, _ = _make_fake_embedder(threads=2, max_bulk=1)
    enc = e_probe.tokenizer.encode_batch(err_texts)
    # All rows in err_texts have length 300 so order is [0..47]; group 1 starts at idx 6, group 3 at idx 18.
    tok_g1 = enc[6].ids[0]
    tok_g3 = enc[18].ids[0]
    assert tok_g1 != tok_g3
    e_err, _, _, _ = _make_fake_embedder(
        threads=2, max_bulk=4, fail_groups={tok_g1: (0.04, "group-1-boom"), tok_g3: (0.0, "group-3-boom")}
    )
    with pytest.raises(runtime.RuntimeUnavailable, match="group-1-boom"):
        e_err.embed(err_texts, max_len=320)


def test_onnx_e5_concurrent_bulk_embed_inverted_scheduling_preserves_sequential_first_error(
    monkeypatch,
):
    """Even when a later group completes and fails before group 0 starts, group 0's error must win."""
    import threading
    from concurrent.futures import ThreadPoolExecutor as RealPool

    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    embedder = object.__new__(runtime.OnnxE5Embedder)
    embedder.numpy = np
    embedder._truncation_lock = threading.Lock()
    embedder._threads = 2
    embedder._max_bulk_workers = 4
    embedder.input_types = {"input_ids": "tensor(int64)", "attention_mask": "tensor(int64)"}
    embedder.output = "last_hidden_state"

    class _Item:
        def __init__(self, ids: list[int], mask: list[int]) -> None:
            self.ids = ids
            self.attention_mask = mask

    class _Tok:
        def enable_truncation(self, _limit: int, direction: str = "right") -> None:
            pass

        def encode_batch(self, texts):
            return [_Item([i + 1] * 300, [1] * 300) for i, _ in enumerate(texts)]

    # 8 groups of 6 rows (indices 0..47):
    # group 0 starts at row 0 (tok 1), group 2 starts at row 12 (tok 13), groups 3..7 start at 18..42.
    group2_failed = threading.Event()
    executed_groups: list[int] = []
    exec_lock = threading.Lock()

    class _Session:
        def run(self, _outputs, inputs):
            first_tok = int(inputs["input_ids"][0, 0])
            g_idx = (first_tok - 1) // 6
            with exec_lock:
                executed_groups.append(g_idx)
            if g_idx == 2:
                raise ValueError("group-2-fast-boom")
            if g_idx == 0:
                raise ValueError("group-0-first-boom")
            hidden = inputs["input_ids"][:, :, None].astype(np.float32) * np.ones(
                (1, 1, cache_mod.model.DIM), dtype=np.float32
            )
            return [hidden]

    class _InvertedPool(RealPool):
        """Force group 2 to fail before group 0 or groups 3..7 even enter _run_one."""

        def submit(self, fn, *args, **kwargs):
            group_idx = args[0]

            def wrapped(*w_args, **w_kwargs):
                if group_idx == 0 or group_idx >= 3:
                    assert group2_failed.wait(timeout=5.0)
                try:
                    return fn(*w_args, **w_kwargs)
                finally:
                    if group_idx == 2:
                        group2_failed.set()

            return super().submit(wrapped, *args, **kwargs)

    embedder.tokenizer = _Tok()
    embedder.session = _Session()
    monkeypatch.setattr(runtime, "ThreadPoolExecutor", _InvertedPool)

    texts = [f"row-{i:02d}" for i in range(48)]
    with pytest.raises(runtime.RuntimeUnavailable, match="group-0-first-boom"):
        embedder.embed(texts, max_len=320)
    # Group 0 MUST have executed despite group 2 failing before group 0 entered _run_one,
    # whereas groups 3..7 MUST be short-circuited without invoking session.run.
    assert 0 in executed_groups
    assert 2 in executed_groups
    assert all(g < 3 for g in executed_groups)
