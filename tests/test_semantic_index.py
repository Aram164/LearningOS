"""Semantic identity, atomic publication, scope, fallback and deterministic fusion."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
from pathlib import Path

import build_material_search_index
import build_material_semantic_index as builder
import material_text
import numpy as np
import pytest
from test_research_memory import BOOK, MLE_PDF, _setup_world

from learning_os.store.materials import search_index as search
from learning_os.store.materials import semantic_chunks as chunks
from learning_os.store.materials import semantic_index as semantic
from learning_os.store.materials import semantic_model as model
from learning_os.store.materials.semantic_index import CacheDocument, DensePage, HashEmbedder
from learning_os.store.materials.semantic_runtime import RuntimeUnavailable, query_embedder

SHA_A = "a" * 64
SHA_B = "b" * 64


def _cache_page(root: Path, sha: str, text: str) -> Path:
    directory = semantic.text_cache_dir(root) / sha
    directory.mkdir(parents=True, exist_ok=True)
    material = directory / "pp-0001.txt"
    material.write_text(text, encoding="utf-8")
    record = directory / "index.json"
    record.write_text(json.dumps({
        "sha256": sha,
        "pages": 1,
        "pages_sha256": [hashlib.sha256(text.encode()).hexdigest()],
        "extractor": material_text.EXTRACTOR,
    }), encoding="utf-8")
    return record


@pytest.fixture
def cache(tmp_path):
    root = tmp_path / "repository"
    _cache_page(root, SHA_A, "probability weights outcomes by the known relative frequency")
    _cache_page(root, SHA_B, "spaceship competition contestants predict labels using observed outcomes")
    return root


@pytest.fixture
def indexed_world(mini_repo):
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext missing")
    root = _setup_world(mini_repo)
    assert material_text.main([
        "--cache-dir", str(semantic.text_cache_dir(root)),
        "--manifest", str(root / "records/materials-manifest.yaml"),
        "--materials-root", str(root.parent / "materials"),
    ]) == 0
    build_material_search_index.build_index_generation(root)
    return root


def test_chunk_policy_golden_uses_page_offsets_and_overlaps():
    assert chunks.CHUNK_POLICY_VERSION == 1
    text = " \t\n".join(f"w{n:03d}" for n in range(905))
    summary = [
        (chunk.char_start, chunk.char_end, len(chunk.text.split()), chunk.text[:4], chunk.text[-4:])
        for chunk in chunks.chunks_in_page(text, HashEmbedder())
    ]
    assert summary == [(0, 2249, 450, "w000", "w449"), (2000, 4249, 450, "w400", "w849"),
                       (4000, 4524, 105, "w800", "w904")]
    assert list(chunks.chunks_in_page("one two three four five six seven", HashEmbedder())) == []


@pytest.mark.parametrize(("owner", "field", "different"), [
    (model, "MODEL_ID", "other"),
    (model, "MODEL_SHA256", "0" * 64),
    (model, "MODEL_REVISION", "0" * 40),
    (model, "TOKENIZER_SHA256", "1" * 64),
    (model, "POOLING", "other"),
    (model, "NORMALIZE", "other"),
    (model, "QUERY_PREFIX", "q: "),
    (model, "PASSAGE_PREFIX", "p: "),
    (model, "MAX_TOKENS", 513),
    (model, "TRUNCATION", "left"),
    (model, "DIM", 256),
    (chunks, "CHUNK_POLICY_VERSION", 2),
    (chunks, "WINDOW", 440),
    (chunks, "STRIDE", 390),
    (chunks, "MIN_PAGE_TOKENS", 9),
    (chunks, "WHITESPACE", "other"),
])
def test_every_encoder_and_chunk_component_pins_identity(monkeypatch, owner, field, different):
    docs = [CacheDocument(SHA_A, 1, SHA_B)]
    before = semantic.index_identity(docs)
    monkeypatch.setattr(owner, field, different)
    after = semantic.index_identity(docs)
    assert after.sha256 != before.sha256
    assert after.model_chunk_sha256 != before.model_chunk_sha256


def test_identity_binds_cache_content_but_not_lexical_schema(monkeypatch):
    docs = [CacheDocument(SHA_A, 1, SHA_B), CacheDocument(SHA_B, 1, SHA_A)]
    before = semantic.index_identity(docs)
    monkeypatch.setattr(search, "SCHEMA_VERSION", search.SCHEMA_VERSION + 1)
    assert semantic.index_identity(list(reversed(docs))) == before
    changed = semantic.index_identity([docs[0], CacheDocument(SHA_B, 1, SHA_B)])
    assert changed.sha256 != before.sha256
    assert changed.model_chunk_sha256 == before.model_chunk_sha256


def test_dense_filters_out_of_scope_and_dead_chunks_before_scoring(cache):
    embedder = HashEmbedder()
    builder.build_index(cache, embedder)
    status, index = semantic.open_semantic_index(cache)
    assert status == "current" and index is not None
    [query] = embedder.embed(["spaceship competition contestants predict labels"])
    assert index.dense_pages({SHA_A, SHA_B}, set(), query)[0].sha256 == SHA_B
    # The full set was already cached. Neither restriction may score B's cached vector.
    assert [row.sha256 for row in index.dense_pages({SHA_A}, set(), query)] == [SHA_A]
    assert [row.sha256 for row in index.dense_pages({SHA_A, SHA_B}, {SHA_B}, query)] == [SHA_A]
    assert index.dense_pages({SHA_B}, {SHA_B}, query) == []


class _CountingEmbedder(HashEmbedder):
    def __init__(self) -> None:
        self.encoded = 0

    def embed(self, texts):
        self.encoded += len(texts)
        return super().embed(texts)


def test_reuses_exact_document_vectors_and_prunes_after_publication(cache):
    first, first_metrics = builder.build_index(cache, _CountingEmbedder())
    assert first_metrics["chunks"] == 2 and first_metrics["reused_docs"] == 0
    record = semantic.text_cache_dir(cache) / SHA_A / "index.json"
    old_mtime = record.stat().st_mtime_ns
    os.utime(record, ns=(record.stat().st_atime_ns, old_mtime + 1_000_000))
    assert semantic.open_semantic_index(cache)[0] == "current"
    _cache_page(cache, SHA_B, "another research result evaluates different methods on validation data")
    assert semantic.open_semantic_index(cache)[0] == "stale"
    changed = _CountingEmbedder()
    second, metrics = builder.build_index(cache, changed)
    assert changed.encoded == 1
    assert metrics["reused_docs"] == 1 and metrics["reused_chunks"] == 1
    assert first != second and second.is_file() and not first.exists()
    assert semantic.open_semantic_index(cache)[0] == "current"


def test_calibration_only_reads_and_counts_the_whole_chunk_population(cache):
    result = builder.calibrate(cache, HashEmbedder(), sample_size=1, batch_size=1)
    assert result["sample_chunks"] == 1 and result["corpus_chunks"] == 2
    assert result["chunks_per_second"] > 0
    assert not semantic.get_semantic_base_dir(cache).exists()


def test_contended_build_returns_exit_3(cache, monkeypatch):
    base = semantic.get_semantic_base_dir(cache)
    base.mkdir(parents=True)
    monkeypatch.setattr(model, "verify_model_dir", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(builder, "OnnxE5Embedder", lambda *_args, **_kwargs: HashEmbedder())
    with (base / ".build.lock").open("wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert builder.main(["--root", str(cache)]) == 3
    assert semantic.generation_files(base) == []


@pytest.mark.parametrize("status", ["missing", "stale", "model-missing", "runtime-missing"])
def test_semantic_unavailability_returns_the_same_lexical_hits(status, indexed_world, monkeypatch):
    root = indexed_world
    if status != "missing":
        builder.build_index(root, HashEmbedder())
    if status == "stale":
        _cache_page(root, SHA_A, "new unindexed material now invalidates the semantic cache")

    def refuse(_directory):
        if status == "model-missing":
            raise model.ModelUnavailable("fixture model missing")
        if status == "runtime-missing":
            raise RuntimeUnavailable("fixture runtime missing")
        pytest.fail("stale or absent generations must be rejected before attempting to open a model")

    monkeypatch.setattr(search, "query_embedder", refuse)
    lexical = search.execute_search(root, "expected value", mode="lexical")
    fallback = search.execute_search(root, "expected value", mode="hybrid")
    assert fallback.status == "ok" and fallback.hits == lexical.hits
    assert fallback.retrieval_mode == "lexical-fallback"
    assert fallback.semantic_index_status == status
    assert fallback.observations_sha256 != lexical.observations_sha256


def test_dense_only_live_scope_and_chunk_snippets(indexed_world, monkeypatch):
    root = indexed_world
    embedder = HashEmbedder()
    builder.build_index(root, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _directory: embedder)
    query = "spaceship titanic data leakage checker"
    complete = search.execute_search(root, query, mode="semantic")
    assert complete.retrieval_mode == "semantic"
    best = complete.hits[0]
    assert (best["material"], best["page"], best["channels"]) == (MLE_PDF, 11, ["semantic"])
    assert "Table" in best["snippet"] and len(best["snippet"]) <= 200
    scoped = search.execute_search(root, query, mode="semantic", material=BOOK)
    assert scoped.hits and all(hit["material"] == BOOK for hit in scoped.hits)

    (root.parent / "materials" / MLE_PDF).unlink()
    stale_pdf = search.execute_search(root, query, mode="hybrid")
    assert stale_pdf.retrieval_mode == "hybrid"
    assert stale_pdf.hits
    assert all(hit["sha256"] != best["sha256"] for hit in stale_pdf.hits)


@pytest.mark.parametrize("fusion", [("rrf", 60), ("convex", 0.5)])
def test_fusion_ties_use_lexical_rank_before_digest(fusion):
    lexical = [search._PageCandidate(SHA_B, 1, -3, 5, "words"),
               search._PageCandidate(SHA_A, 1, -1, 6, "words")]
    dense = [DensePage(SHA_A, 1, 0, 40, 0.5), DensePage(SHA_B, 1, 1, 40, 0.1)]
    ranked = search._fused_pages(lexical, dense, fusion)
    assert ranked == search._fused_pages(lexical, dense, fusion)
    assert [page.sha256 for page in ranked] == [SHA_B, SHA_A]
    assert all(page.channels == ["lexical", "semantic"] for page in ranked)


@pytest.mark.skipif(model.MODEL_DIR_ENV not in os.environ, reason="pinned local model was not enabled")
def test_live_e5_aligns_a_german_query_with_an_english_passage():
    embedder = query_embedder(model.model_dir())
    vectors = embedder.embed([
        model.QUERY_PREFIX + "Hauptsatz der Differential- und Integralrechnung",
        model.PASSAGE_PREFIX + "The fundamental theorem of calculus relates differentiation and integration.",
        model.PASSAGE_PREFIX + "Marine turtles migrate along coastal currents to their nesting beaches.",
    ])
    assert vectors.shape == (3, model.DIM)
    np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-5)
    assert vectors[0] @ vectors[1] > vectors[0] @ vectors[2]
