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
    db_path = partitions[0] / "vectors.sqlite3"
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
