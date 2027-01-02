"""Semantic identity, atomic publication, scope, fallback and deterministic fusion."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import build_material_search_index
import build_material_semantic_index as builder
import jsonschema
import material_text
import numpy as np
import pytest
from test_material_search import _validate_response
from test_research_memory import BOOK, MLE_PDF, SRC, _setup_world

from learning_os.domain.generated_reads import generated_file_findings
from learning_os.store.materials import machine_read
from learning_os.store.materials import search_index as search
from learning_os.store.materials import semantic_chunks as chunks
from learning_os.store.materials import semantic_index as semantic
from learning_os.store.materials import semantic_model as model
from learning_os.store.materials import semantic_runtime as runtime
from learning_os.store.materials.semantic_index import CacheDocument, DensePage, HashEmbedder
from learning_os.store.materials.semantic_runtime import (
    OnnxE5Embedder,
    RuntimeUnavailable,
    query_embedder,
)

SHA_A = "a" * 64
SHA_B = "b" * 64


def _cache_page(root: Path, sha: str, *texts: str) -> Path:
    directory = semantic.text_cache_dir(root) / sha
    directory.mkdir(parents=True, exist_ok=True)
    for page, text in enumerate(texts, 1):
        (directory / f"pp-{page:04d}.txt").write_text(text, encoding="utf-8")
    record = directory / "index.json"
    record.write_text(json.dumps({
        "sha256": sha,
        "pages": len(texts),
        "pages_sha256": [hashlib.sha256(text.encode()).hexdigest() for text in texts],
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
    assert not semantic.verification_path(first).exists()
    assert semantic.verification_path(second).is_file()
    assert semantic.open_semantic_index(cache)[0] == "current"


def _read_by_machine(root: Path, sha: str, pages: dict[int, str], reader: str = machine_read.READER) -> None:
    (semantic.text_cache_dir(root) / sha / machine_read.FILE_NAME).write_text(
        json.dumps({"reader": reader, "sha256": sha, "pages": pages}), encoding="utf-8")


def test_a_scanned_page_gets_a_vector_of_its_reading_and_nothing_else_is_embedded_anew(cache):
    _cache_page(cache, SHA_A, "probability weights outcomes by the known relative frequency", "", "2.41")
    builder.build_index(cache, _CountingEmbedder())

    def rebuilt(*reading) -> tuple[int, dict[str, int], dict[int, bytes], str]:
        _read_by_machine(cache, SHA_A, *reading)
        counted = _CountingEmbedder()
        path, metrics = builder.build_index(cache, counted)
        assert semantic.open_semantic_index(cache)[0] == "current"
        with semantic.read_generation(path) as con:
            vectors = dict(con.execute("SELECT page_no, vec FROM chunks WHERE sha256 = ?", (SHA_A,)))
            [(digest,)] = con.execute("SELECT pages_sha256_digest FROM docs WHERE sha256 = ?", (SHA_A,))
        return counted.encoded, metrics, vectors, digest

    def shown(digest: str) -> list[str]:
        found, _ = semantic.verify_dense_pages(
            semantic.text_cache_dir(cache), [DensePage(SHA_A, 2, 0, 20, 1.0)], {SHA_A: digest})
        return [page.verified_text for page in found]

    first = "closed and bounded subsets of the real line are compact by Heine and Borel"
    encoded, metrics, vectors, digest = rebuilt({2: first, 3: ""})
    assert (encoded, metrics["reused_chunks"], sorted(vectors)) == (1, 2, [1, 2])
    expected = HashEmbedder().embed([model.PASSAGE_PREFIX + first])
    assert np.allclose(np.frombuffer(vectors[2], dtype="<f4"), expected[0])
    assert shown(digest) == [first]

    second = "every open cover of a closed and bounded interval has a finite subcover"
    _read_by_machine(cache, SHA_A, {2: second, 3: ""})
    assert shown(digest) == []  # the reading is no longer the one the vector was made from
    encoded, metrics, again, digest = rebuilt({2: second, 3: ""})
    assert (encoded, metrics["reused_chunks"]) == (1, 2)
    assert again[1] == vectors[1] and again[2] != vectors[2] and shown(digest) == [second]

    assert sorted(rebuilt({2: second}, "another reader")[2]) == [1]


def test_a_scanned_page_found_by_meaning_alone_says_who_read_it(indexed_world, monkeypatch):
    root, embedder = indexed_world, HashEmbedder()
    sha = hashlib.sha256((root.parent / "materials" / BOOK).read_bytes()).hexdigest()
    reading = "closed and bounded subsets of the real line are compact by Heine and Borel " * 4
    _read_by_machine(root, sha, {1: reading})
    build_material_search_index.build_index_generation(root)
    builder.build_index(root, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _directory: embedder)
    found = search.execute_search(root, "compact subsets Heine Borel", mode="semantic", material=BOOK)
    best = found.hits[0]
    assert (best["page"], best["channels"], best["machine_read"]) == (1, ["semantic"], True)
    assert found.semantic["integrity"]["candidates_rejected"] == 0
    _validate_response(found.to_dict())


def _corrupt_one_vector(path: Path) -> None:
    with sqlite3.connect(path) as con:
        con.execute(
            "UPDATE chunks SET vec = ? WHERE chunk_id = 1",
            (np.full(semantic.VECTOR_BYTES // 4, np.nan, dtype="<f4").tobytes(),),
        )


def test_build_rebuilds_a_generation_it_cannot_prove_on_reuse(cache):
    path, metrics = builder.build_index(cache, HashEmbedder())
    inode = path.stat().st_ino
    semantic.verification_path(path).unlink()
    _corrupt_one_vector(path)
    assert semantic.offline_verification(path, metrics["identity"]) == "unverified"
    rebuilt, result = builder.build_index(cache, _CountingEmbedder())
    assert rebuilt == path and path.stat().st_ino != inode
    assert result["reuse_rejected_docs"] == 1 and result["reused_docs"] == 1
    assert semantic.offline_verification(rebuilt, metrics["identity"]) == "verified"
    assert semantic.offline_verification(rebuilt, metrics["identity"]) == "verified"


def test_build_does_not_reverify_a_generation_it_already_proved(cache, monkeypatch):
    path, _ = builder.build_index(cache, HashEmbedder())
    monkeypatch.setattr(builder, "_verify_database", lambda *_a, **_k: pytest.fail("re-verified"))
    embedder = _CountingEmbedder()
    again, result = builder.build_index(cache, embedder)
    assert again == path and result["unchanged"] is True
    assert result["offline"] == "verified" and result["verified_on_reuse"] is False
    assert embedder.encoded == 0


def test_build_proves_an_unverified_generation_before_reusing_it(cache):
    path, metrics = builder.build_index(cache, HashEmbedder())
    semantic.verification_path(path).unlink()
    assert semantic.offline_verification(path, metrics["identity"]) == "unverified"
    embedder = _CountingEmbedder()
    again, result = builder.build_index(cache, embedder)
    assert again == path and result["unchanged"] is True
    assert result["offline"] == "verified" and result["verified_on_reuse"] is True
    assert embedder.encoded == 0
    assert json.loads(semantic.verification_path(path).read_text())["all_ok"] is True
    assert semantic.offline_verification(path, metrics["identity"]) == "verified"


def test_build_reproves_a_generation_whose_stat_changed(cache):
    path, metrics = builder.build_index(cache, HashEmbedder())
    stamp = path.stat()
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000))
    assert semantic.offline_verification(path, metrics["identity"]) == "unverified"
    embedder = _CountingEmbedder()
    again, result = builder.build_index(cache, embedder)
    assert again == path and result["verified_on_reuse"] is True
    assert embedder.encoded == 0


def test_build_rebuilds_a_failed_generation_without_reverifying(cache, monkeypatch):
    path, metrics = builder.build_index(cache, HashEmbedder())
    inode = path.stat().st_ino
    _corrupt_one_vector(path)
    monkeypatch.setattr(builder, "E5TokenCounter", lambda _: HashEmbedder())
    assert builder.main(["--root", str(cache), "--verify"]) == 1
    assert semantic.offline_verification(path, metrics["identity"]) == "failed"
    verified: list[Path] = []
    verify = builder.verify_generation

    def counted(generation, *args, **kwargs):
        verified.append(Path(generation))
        return verify(generation, *args, **kwargs)

    monkeypatch.setattr(builder, "verify_generation", counted)
    rebuilt, result = builder.build_index(cache, _CountingEmbedder())
    assert rebuilt == path and path.stat().st_ino != inode
    assert result["reuse_rejected_docs"] == 1
    assert path not in verified
    assert path not in verified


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


def test_standalone_verify_contends_on_the_build_lock(cache, monkeypatch):
    path, _ = builder.build_index(cache, HashEmbedder())
    sidecar = semantic.verification_path(path)
    original = sidecar.read_bytes()
    monkeypatch.setattr(builder, "E5TokenCounter", lambda _: pytest.fail("verify loaded past the build lock"))
    with (path.parent / ".build.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert builder.main(["--root", str(cache), "--verify"]) == 3
    assert sidecar.read_bytes() == original


@pytest.mark.parametrize("change", ["policy", "digest", "identity", "same-mtime-edit", "same-name-replacement"])
def test_verification_record_binds_policy_and_database_identity(cache, change):
    path, metrics = builder.build_index(cache, HashEmbedder())
    sidecar = semantic.verification_path(path)
    recorded = json.loads(sidecar.read_text())
    stat = path.stat()
    expected_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert recorded["generation_sha256"] == expected_digest
    assert recorded["verifier_policy_version"] == semantic.VERIFIER_POLICY_VERSION
    assert recorded["generation_inode"] == stat.st_ino
    assert recorded["generation_device"] == stat.st_dev
    assert recorded["generation_ctime_ns"] == stat.st_ctime_ns
    assert recorded["_generated"]["generator"] == "tools/build_material_semantic_index.py"
    assert generated_file_findings(sidecar) == []
    assert semantic.offline_verification(path, metrics["identity"]) == "verified"

    if change == "same-name-replacement":
        replacement = path.with_suffix(".replacement")
        shutil.copy2(path, replacement)
        replacement.replace(path)
        assert path.stat().st_ino != stat.st_ino
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected_digest
    elif change == "same-mtime-edit":
        with sqlite3.connect(path) as con:
            con.execute("UPDATE chunks SET vec = zeroblob(1536) WHERE chunk_id = 1")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert path.stat().st_ctime_ns != stat.st_ctime_ns
        assert hashlib.sha256(path.read_bytes()).hexdigest() != expected_digest
    else:
        key, value = {
            "policy": ("verifier_policy_version", "other-policy"),
            "digest": ("generation_sha256", None),
            "identity": ("identity", SHA_A),
        }[change]
        recorded[key] = value
        sidecar.write_text(json.dumps(recorded))
    assert path.stat().st_size == stat.st_size and path.stat().st_mtime_ns == stat.st_mtime_ns
    assert semantic.offline_verification(path, metrics["identity"]) == "unverified"
    code, status = builder._status(cache)
    assert code == 1 and status["offline"] == "unverified"
    assert status["semantic_index_status"] == "current"


def test_verify_holds_the_lock_through_sidecar_publication(cache, monkeypatch):
    path, _ = builder.build_index(cache, HashEmbedder())
    select_generation = builder.generation_files
    write_sidecar = builder.atomic_write_text_exclusive

    def assert_locked():
        with (path.parent / ".build.lock").open("rb") as contender:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def select_under_lock(base_dir):
        assert_locked()
        return select_generation(base_dir)

    def write_under_lock(*args, **kwargs):
        assert_locked()
        return write_sidecar(*args, **kwargs)

    monkeypatch.setattr(builder, "generation_files", select_under_lock)
    monkeypatch.setattr(builder, "atomic_write_text_exclusive", write_under_lock)
    monkeypatch.setattr(builder, "E5TokenCounter", lambda _: HashEmbedder())
    assert builder.main(["--root", str(cache), "--verify"]) == 0


def test_interrupted_publication_cannot_reuse_same_name_verification(cache, monkeypatch):
    path, metrics = builder.build_index(cache, HashEmbedder())
    sidecar = semantic.verification_path(path)
    original = sidecar.read_bytes()
    old_stat = path.stat()

    def interrupt_sidecar(_path, *_args, **_kwargs):
        assert path.stat().st_ino != old_stat.st_ino
        os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(builder, "atomic_write_text_exclusive", interrupt_sidecar)
        with pytest.raises(KeyboardInterrupt):
            builder.build_index(cache, HashEmbedder(), clean=True)
    assert semantic.generation_files(path.parent) == [path]
    assert sidecar.read_bytes() == original
    assert semantic.offline_verification(path, metrics["identity"]) == "unverified"
    monkeypatch.setattr(builder, "E5TokenCounter", lambda _: HashEmbedder())
    assert builder.main(["--root", str(cache), "--verify"]) == 0
    assert generated_file_findings(sidecar) == []
    assert semantic.offline_verification(path, metrics["identity"]) == "verified"


def test_verify_refuses_database_replaced_during_its_checks(cache, monkeypatch):
    path, metrics = builder.build_index(cache, HashEmbedder())
    sidecar = semantic.verification_path(path)
    original = sidecar.read_bytes()
    verify = builder.verify_generation

    def replace_after_checks(generation, *args, **kwargs):
        report = verify(generation, *args, **kwargs)
        replacement = generation.with_suffix(".replacement")
        shutil.copy2(generation, replacement)
        replacement.replace(generation)
        return report

    monkeypatch.setattr(builder, "verify_generation", replace_after_checks)
    monkeypatch.setattr(builder, "E5TokenCounter", lambda _: HashEmbedder())
    assert builder.main(["--root", str(cache), "--verify"]) == 1
    assert sidecar.read_bytes() == original
    assert semantic.offline_verification(path, metrics["identity"]) == "unverified"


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
    assert fallback.semantic == {"requested_mode": "hybrid"}
    _validate_response(fallback.to_dict())


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_coverage_counts_lexical_scope_and_embedded_pages(indexed_world, monkeypatch, mode):
    root = indexed_world
    cache_dir = semantic.text_cache_dir(root)
    book_sha = hashlib.sha256((root.parent / "materials" / BOOK).read_bytes()).hexdigest()
    book_cache = cache_dir / book_sha
    (book_cache / "pp-0003.txt").write_text("short page", encoding="utf-8")
    record = book_cache / "index.json"
    payload = json.loads(record.read_text(encoding="utf-8"))
    payload["pages_sha256"][2] = hashlib.sha256(b"short page").hexdigest()
    record.write_text(json.dumps(payload), encoding="utf-8")
    mle_sha = hashlib.sha256((root.parent / "materials" / MLE_PDF).read_bytes()).hexdigest()
    (cache_dir / mle_sha / "pp-0011.txt").write_text("unverified cache entry", encoding="utf-8")
    embedder = HashEmbedder()
    builder.build_index(root, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)

    answer = search.execute_search(root, "expected value", mode=mode, source_id=SRC).to_dict()
    _validate_response(answer)
    assert answer["semantic_index_status"] == "current"
    assert answer["semantic"]["requested_mode"] == mode
    assert answer["semantic"]["coverage"] == {
        "documents_in_scope": 2, "documents_embedded": 1, "pages_in_scope": 15, "pages_embedded": 2,
    }
    scoped = search.execute_search(root, "expected value", mode=mode, material=MLE_PDF).to_dict()
    _validate_response(scoped)
    assert scoped["semantic"]["coverage"] == {
        "documents_in_scope": 1, "documents_embedded": 0, "pages_in_scope": 12, "pages_embedded": 0,
    }
    lexical = search.execute_search(root, "expected value", mode="lexical", source_id=SRC).to_dict()
    _validate_response(lexical)
    assert "semantic" not in lexical
    del answer["semantic"]
    with pytest.raises(jsonschema.ValidationError):
        _validate_response(answer)


@pytest.mark.parametrize("rewrite_page_hash", [False, True])
def test_changed_page_drops_its_entire_dense_document(indexed_world, monkeypatch, rewrite_page_hash):
    root = indexed_world
    embedder = HashEmbedder()
    sha = hashlib.sha256((root.parent / "materials" / BOOK).read_bytes()).hexdigest()
    cache_dir = semantic.text_cache_dir(root) / sha
    page = cache_dir / "pp-0001.txt"
    original_hash = hashlib.sha256(page.read_bytes()).hexdigest()
    long_page = page.read_bytes() + b" This fixture supplies enough tokens for another embedded page."
    page.write_bytes(long_page)
    index_record = cache_dir / "index.json"
    long_hash = hashlib.sha256(long_page).hexdigest()
    index_record.write_text(index_record.read_text().replace(original_hash, long_hash))
    builder.build_index(root, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)
    query = "expected value weights outcomes"
    lexical = search.execute_search(root, query, mode="lexical", material=BOOK)
    hybrid = search.execute_search(root, query, mode="hybrid", material=BOOK)
    assert lexical.hits[0]["page"] == 1
    assert hybrid.semantic["integrity"]["candidates_checked"] > 1
    new_text = b"Edited cache text that was never embedded"
    page.write_bytes(new_text)
    if rewrite_page_hash:
        stat = index_record.stat()
        updated = index_record.read_text().replace(long_hash, hashlib.sha256(new_text).hexdigest())
        index_record.write_text(updated)
        os.utime(index_record, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    after = search.execute_search(root, query, mode="hybrid", material=BOOK)
    assert after.semantic_index_status == "current"
    assert after.semantic["integrity"] == {
        "candidates_checked": hybrid.semantic["integrity"]["candidates_checked"],
        "candidates_rejected": hybrid.semantic["integrity"]["candidates_checked"],
        "documents_rejected": 1,
        "offline": "verified",
    }
    assert after.hits and [
        (hit["page"], hit["snippet"], hit["channels"]) for hit in after.hits
    ] == [(hit["page"], hit["snippet"], ["lexical"]) for hit in lexical.hits]
    assert after.observations_sha256 != hybrid.observations_sha256
    _validate_response(after.to_dict())
    both = search.execute_search(root, query, also="Erwartungswert", mode="hybrid", material=BOOK)
    assert both.semantic["integrity"] == {
        "candidates_checked": 2 * hybrid.semantic["integrity"]["candidates_checked"],
        "candidates_rejected": 2 * hybrid.semantic["integrity"]["candidates_checked"],
        "documents_rejected": 1,
        "offline": "verified",
    }
    _validate_response(both.to_dict())


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_failed_offline_verification_prevents_dense_scoring(indexed_world, monkeypatch, mode):
    root = indexed_world
    path, _ = builder.build_index(root, HashEmbedder())
    with sqlite3.connect(path) as con:
        con.execute("UPDATE chunks SET vec = zeroblob(1536) WHERE chunk_id = 1")
    monkeypatch.setattr(builder, "E5TokenCounter", lambda _: HashEmbedder())
    assert builder.main(["--root", str(root), "--verify"]) == 1
    monkeypatch.setattr(search, "query_embedder", lambda _: pytest.fail("opened model for known-invalid index"))
    monkeypatch.setattr(semantic.SemanticIndex, "dense_pages", lambda *_a, **_kw: pytest.fail("scored invalid index"))
    lexical = search.execute_search(root, "expected value", mode="lexical")
    after = search.execute_search(root, "expected value", mode=mode)
    assert after.retrieval_mode == "lexical-fallback" and after.hits == lexical.hits
    assert after.semantic_index_status == "current"
    assert after.semantic["fallback_reason"] == "verification-failed"
    assert after.semantic["integrity"] == {
        "candidates_checked": 0, "candidates_rejected": 0, "documents_rejected": 0, "offline": "failed",
    }
    _validate_response(after.to_dict())


def _writer_on_read(monkeypatch, action, *, call):
    """Run ``action`` immediately before the Nth ``read_generation`` call of a query."""
    real = semantic.read_generation
    calls: list[str] = []

    def wrapped(path):
        calls.append(sys._getframe(1).f_code.co_name)
        if len(calls) == call:
            action()
        return real(path)

    monkeypatch.setattr(semantic, "read_generation", wrapped)
    return calls


def test_replace_between_stat_check_and_matrix_load_is_stale(indexed_world, monkeypatch):
    root = indexed_world
    monkeypatch.setenv(semantic.DISABLE_MMAP_ENV, "1")
    embedder = HashEmbedder()
    builder.build_index(root, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)
    calls = _writer_on_read(
        monkeypatch, lambda: builder.build_index(root, embedder, force=True), call=2,
    )
    stale = search.execute_search(root, "expected value", mode="hybrid")
    assert calls[:2] == ["_index_header", "_matrices"]
    assert stale.semantic_index_status == "stale"
    assert stale.retrieval_mode == "lexical-fallback"
    assert stale.semantic == {"requested_mode": "hybrid"}
    assert all(hit["channels"] == ["lexical"] for hit in stale.hits)
    fresh = search.execute_search(root, "expected value", mode="hybrid")
    assert fresh.semantic_index_status == "current" and fresh.retrieval_mode == "hybrid"
    assert fresh.semantic["integrity"]["offline"] == "verified"
    assert fresh.semantic["integrity"]["candidates_checked"] > 0
    _validate_response(fresh.to_dict())


def test_replace_between_matrix_load_and_embedded_pages_is_stale(indexed_world, monkeypatch):
    root = indexed_world
    monkeypatch.setenv(semantic.DISABLE_MMAP_ENV, "1")
    embedder = HashEmbedder()
    builder.build_index(root, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)
    calls = _writer_on_read(
        monkeypatch, lambda: builder.build_index(root, embedder, force=True), call=3,
    )
    stale = search.execute_search(root, "expected value", mode="hybrid")
    assert calls[:3] == ["_index_header", "_matrices", "_embedded_pages"]
    assert stale.semantic_index_status == "stale"
    assert stale.retrieval_mode == "lexical-fallback"
    assert stale.semantic == {"requested_mode": "hybrid"}
    assert all(hit["channels"] == ["lexical"] for hit in stale.hits)


def test_stage1g2_replace_between_open_and_mmap_load_is_stale(indexed_world, monkeypatch):
    root = indexed_world
    embedder = HashEmbedder()
    builder.build_index(root, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)
    real_open_bundle = semantic._open_verified_mmap_bundle
    replaced = False

    def racing_open_bundle(*args, **kwargs):
        nonlocal replaced
        if not replaced:
            replaced = True
            builder.build_index(root, embedder, force=True)
        return real_open_bundle(*args, **kwargs)

    monkeypatch.setattr(semantic, "_open_verified_mmap_bundle", racing_open_bundle)
    semantic._matrix_cache.cache_clear()
    stale = search.execute_search(root, "expected value", mode="hybrid")
    assert replaced is True
    assert stale.semantic_index_status == "stale"
    assert stale.retrieval_mode == "lexical-fallback"
    fresh = search.execute_search(root, "expected value", mode="hybrid")
    assert fresh.semantic_index_status == "current" and fresh.retrieval_mode == "hybrid"


def test_prune_while_a_reader_holds_the_opened_generation_is_stale(indexed_world, monkeypatch):
    root = indexed_world
    embedder = HashEmbedder()
    builder.build_index(root, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)
    cache_dir = semantic.text_cache_dir(root)
    sha = hashlib.sha256((root.parent / "materials" / BOOK).read_bytes()).hexdigest()
    record = cache_dir / sha / "index.json"
    page = cache_dir / sha / "pp-0001.txt"

    def publish_a_second_identity():
        text = page.read_bytes() + b" one added sentence moves the generation identity"
        page.write_bytes(text)
        payload = json.loads(record.read_text())
        payload["pages_sha256"][0] = hashlib.sha256(text).hexdigest()
        record.write_text(json.dumps(payload))
        builder.build_index(root, embedder, force=True)

    _writer_on_read(monkeypatch, publish_a_second_identity, call=2)
    stale = search.execute_search(root, "expected value", mode="hybrid")
    assert stale.semantic_index_status == "stale"
    assert stale.retrieval_mode == "lexical-fallback"
    assert all(hit["channels"] == ["lexical"] for hit in stale.hits)


def test_generation_files_skips_a_file_pruned_mid_listing(tmp_path, monkeypatch):
    base = tmp_path / "semantic"
    base.mkdir()
    doomed = base / f"{semantic.GENERATION_PREFIX}{'a' * 16}.sqlite3"
    doomed.write_bytes(b"")
    real_iterdir = Path.iterdir

    def iterdir(self):
        if self != base:
            return real_iterdir(self)

        def listing():
            doomed.unlink()
            yield doomed

        return listing()

    monkeypatch.setattr(Path, "iterdir", iterdir)
    assert semantic.generation_files(base) == []


def test_unverified_generation_still_supports_dense_retrieval(indexed_world, monkeypatch):
    embedder = HashEmbedder()
    path, _ = builder.build_index(indexed_world, embedder)
    semantic.verification_path(path).unlink()
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)
    result = search.execute_search(indexed_world, "expected value", mode="hybrid")
    assert result.retrieval_mode == "hybrid"
    assert result.semantic["integrity"]["offline"] == "unverified"
    assert result.semantic["integrity"]["candidates_checked"] > 0
    _validate_response(result.to_dict())


@pytest.mark.parametrize("shape, value", [((2, model.DIM), 1), ((1, model.DIM - 1), 1),
                                          ((1, model.DIM), np.nan), ((1, model.DIM), np.inf)])
def test_bad_query_vectors_fall_back_before_dense_scoring(indexed_world, monkeypatch, shape, value):
    root = indexed_world
    embedder = HashEmbedder()
    builder.build_index(root, embedder)
    monkeypatch.setattr(embedder, "embed", lambda _texts: np.full(shape, value, dtype=np.float32))
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)
    monkeypatch.setattr(semantic.SemanticIndex, "dense_pages", lambda *_a, **_kw: pytest.fail("scored invalid vector"))
    answer = search.execute_search(root, "expected value", mode="hybrid")
    assert answer.retrieval_mode == "lexical-fallback" and answer.semantic_index_status == "current"
    assert answer.semantic["fallback_reason"] == "invalid-query-embedding"
    assert answer.semantic["integrity"]["candidates_checked"] == 0
    _validate_response(answer.to_dict())


@pytest.mark.parametrize(("damage", "failed_check"), [
    ("UPDATE chunks SET vec = ? WHERE chunk_id = 1", "vector_finite"),
    ("UPDATE chunks SET vec = zeroblob(1536) WHERE chunk_id = 1", "vector_normalized"),
    ("DELETE FROM chunks WHERE chunk_id = 1", "chunk_completeness_and_offsets"),
    (f"UPDATE chunks SET sha256 = '{'c' * 64}' WHERE chunk_id = 1", "no_orphan_chunks"),
    ("UPDATE chunks SET char_start = char_start + 1 WHERE chunk_id = 1", "chunk_completeness_and_offsets"),
    (f"DELETE FROM docs WHERE sha256 = '{SHA_A}'", "document_membership"),
])
def test_verify_names_corrupt_generation_checks(cache, monkeypatch, capsys, damage, failed_check):
    path, _ = builder.build_index(cache, HashEmbedder())
    intact = path.rename(cache.parent / path.name)
    shutil.copyfile(intact, path)
    with sqlite3.connect(path) as con:
        args = (np.full(model.DIM, np.nan, dtype="<f4").tobytes(),) if "?" in damage else ()
        con.execute(damage, args)
    monkeypatch.setattr(builder, "E5TokenCounter", lambda _: HashEmbedder())
    assert builder.main(["--root", str(cache), "--verify"]) == 1
    verify = json.loads(capsys.readouterr().out)
    assert failed_check in verify["failed_checks"]
    assert builder.main(["--root", str(cache), "--status"]) == 1
    assert json.loads(capsys.readouterr().out)["offline"] == "failed"


def test_reuse_rejects_bad_rows_and_clean_skips_valid_previous(cache, monkeypatch, capsys):
    path, _ = builder.build_index(cache, HashEmbedder())
    with sqlite3.connect(path) as con:
        con.execute("UPDATE chunks SET vec = zeroblob(1536) WHERE chunk_id = 1")
    embedder = _CountingEmbedder()
    rebuilt, result = builder.build_index(cache, embedder, force=True)
    assert rebuilt == path
    assert result["reuse_rejected_docs"] == result["reused_docs"] == embedder.encoded == 1
    flags = ["--root", str(cache)]
    monkeypatch.setattr(builder, "E5TokenCounter", lambda _: HashEmbedder())
    assert builder.main([*flags, "--verify"]) == 0
    assert json.loads(capsys.readouterr().out)["all_ok"]
    monkeypatch.setattr(model, "verify_model_dir", lambda *_args, **_kwargs: None)
    fresh = _CountingEmbedder()
    monkeypatch.setattr(builder, "OnnxE5Embedder", lambda *_args, **_kwargs: fresh)
    assert builder.main([*flags, "--clean"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["reused_docs"] == report["reuse_rejected_docs"] == 0
    assert fresh.encoded == 2


def test_failed_build_verification_preserves_the_old_generation(cache, monkeypatch):
    first, _ = builder.build_index(cache, HashEmbedder())
    sidecar = semantic.verification_path(first)
    original = first.read_bytes(), sidecar.read_bytes()
    _cache_page(cache, SHA_B, "another research result evaluates different methods on validation data")
    embed_batch = builder._embed_batch

    def unnormalized(batch, embedder):
        return [(sha, page, start, end, bytes(len(vec))) for sha, page, start, end, vec
                in embed_batch(batch, embedder)]

    monkeypatch.setattr(builder, "_embed_batch", unnormalized)
    with pytest.raises(ValueError, match="vector_normalized"):
        builder.build_index(cache, HashEmbedder())
    assert set(first.parent.iterdir()) == {
        first,
        sidecar,
        semantic.bundle_dir_path(first),
        first.parent / ".build.lock",
    }
    assert (first.read_bytes(), sidecar.read_bytes()) == original


def test_status_and_verify_run_without_onnxruntime(cache):
    path, _ = builder.build_index(cache, HashEmbedder())
    semantic.verification_path(path).unlink()
    script = """
import sys
import build_material_semantic_index as builder
from learning_os.store.materials.semantic_index import HashEmbedder
builder.E5TokenCounter = lambda _: HashEmbedder()
code = builder.main(sys.argv[1:])
assert "onnxruntime" not in sys.modules
raise SystemExit(code)
"""
    env = dict(os.environ, PYTHONPATH=str(Path(builder.__file__).parent))
    for action, expected_code in [("--status", 1), ("--verify", 0), ("--status", 0)]:
        proc = subprocess.run(
            [sys.executable, "-c", script, "--root", str(cache), action],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == expected_code, proc.stderr
        output = json.loads(proc.stdout)
        assert output["path"] == str(path)
    assert output["offline"] == "verified" and output["documents"] == output["chunks"] == 2
    assert output["size_bytes"] == path.stat().st_size


def test_status_missing_stale_and_usage_exit_codes(cache, tmp_path, capsys):
    assert builder.main(["--root", str(tmp_path / "empty"), "--status"]) == 2
    assert json.loads(capsys.readouterr().out)["semantic_index_status"] == "missing"
    builder.build_index(cache, HashEmbedder())
    _cache_page(cache, SHA_A, "a different source exhibits previously undocumented outcome shifts")
    assert builder.main(["--root", str(cache), "--status"]) == 1
    assert json.loads(capsys.readouterr().out)["semantic_index_status"] == "stale"
    with pytest.raises(SystemExit) as exc:
        builder.main(["--status", "--clean"])
    assert exc.value.code == 2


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


def test_one_score_joins_words_and_meaning():
    words = [search._PageCandidate(SHA_B, 1, 0.9, 5, "words"),
             search._PageCandidate(SHA_A, 1, 0.5, 6, "words")]
    meaning = [DensePage(SHA_A, 1, 0, 40, 0.88), DensePage(SHA_A, 2, 0, 40, 0.86),
               DensePage(SHA_B, 1, 1, 40, 0.80)]
    joined = {page.key: page for page in search._joined(words, meaning, 0.3)}
    # The best page by meaning counts 1, the last one 0, whatever the raw cosine.
    assert joined[SHA_B, 1].score == pytest.approx(0.7 * 0.9)
    assert joined[SHA_A, 1].score == pytest.approx(0.7 * 0.5 + 0.3)
    assert joined[SHA_A, 2].score == pytest.approx(0.3 * 0.75)
    assert joined[SHA_A, 1].channels == ["lexical", "semantic"] and joined[SHA_A, 2].channels == ["semantic"]
    assert search._joined(words, [], 0.3) == words


def test_a_page_counts_with_the_phrasing_that_fits_it_best():
    page = search._PageCandidate
    english = [page(SHA_A, 1, 0.9, 1, "en"), page(SHA_A, 2, 0.2, 2, "en")]
    german = [page(SHA_A, 2, 0.6, 2, "de"), page(SHA_B, 7, 0.4, 3, "de")]
    ranked = search._best_phrasing([english, german])
    assert [(row.key, row.fts_expression) for row in ranked] == [
        ((SHA_A, 1), "en"), ((SHA_A, 2), "de"), ((SHA_B, 7), "de")]
    # Equal scores: a page that holds words before one found by meaning alone, then by name.
    even = [page(SHA_A, 1, 0.5), page(SHA_B, 1, 0.5, 9, "w"), page(SHA_A, 3, 0.5, 8, "w")]
    assert [row.key for row in search._best_phrasing([even])] == [(SHA_A, 3), (SHA_B, 1), (SHA_A, 1)]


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
    assert embedder.counter is None
    with pytest.raises(RuntimeUnavailable, match="query path"):
        embedder.encode("test offset counting")


@pytest.mark.skipif(model.MODEL_DIR_ENV not in os.environ, reason="pinned local model was not enabled")
def test_live_e5_concurrent_bulk_embed_is_byte_identical_to_sequential(
    monkeypatch: pytest.MonkeyPatch,
):
    """Real ONNX E5 concurrent bulk inference must match sequential output byte-for-byte."""
    embedder = query_embedder(model.model_dir())
    # Build 64 mixed-length German & English passages (including exact duplicates at
    # separated positions) spanning >= MIN_PARALLEL_GROUPS inference groups.
    base_frags = [
        "Der Hauptsatz der Differential- und Integralrechnung verbindet Ableitung und Integral.",
        "Eigenvalues and eigenvectors characterize invariant subspaces of linear operators.",
        "Stochastische Konvergenz, Chebyshev-Ungleichung und das schwache Gesetz der großen Zahlen.",
        "Memory paging, virtual address translation, and translation lookaside buffers reduce latency.",
        "Convex optimization duality conditions relate primal feasibility to Karush-Kuhn-Tucker multipliers.",
        "Bayes'sche Inferenz aktualisiert A-priori-Verteilungen mittels beobachteter Likelihoods.",
    ]
    passages: list[str] = []
    for i in range(60):
        repeat = 1 + (i % 9)  # spans short (~20 tok) through long (~260 tok)
        body = " ".join(base_frags[(i + j) % len(base_frags)] for j in range(repeat))
        passages.append(f"{model.PASSAGE_PREFIX}Section {i:02d}: {body}")
    # Append exact duplicates at non-adjacent positions to exercise scatter parity.
    passages.extend([passages[3], passages[17], passages[42], passages[3]])

    encoded = embedder.tokenizer.encode_batch(passages)
    sizes = [sum(row.attention_mask) for row in encoded]
    order = sorted(range(len(encoded)), key=sizes.__getitem__, reverse=True)
    group_count = 0
    cursor = 0
    while cursor < len(order):
        longest = max(1, sizes[order[cursor]])
        count = min(runtime.MAX_INFERENCE_ROWS, runtime.MAX_INFERENCE_TOKENS // longest)
        group_count += 1
        cursor += count
    assert group_count >= runtime.MIN_PARALLEL_GROUPS

    monkeypatch.setattr(runtime, "MAX_BULK_WORKERS", 1)
    seq_vecs = embedder.embed(passages)
    monkeypatch.setattr(runtime, "MAX_BULK_WORKERS", 4)
    if (os.cpu_count() or 1) >= embedder._threads * 2:
        assert embedder._bulk_worker_count(group_count) >= 2
    par_vecs = embedder.embed(passages)

    assert seq_vecs.dtype == par_vecs.dtype == np.float32
    assert seq_vecs.shape == par_vecs.shape == (len(passages), model.DIM)
    assert par_vecs.tobytes() == seq_vecs.tobytes()
    assert par_vecs[3].tobytes() == par_vecs[60].tobytes() == par_vecs[63].tobytes()
    assert par_vecs[17].tobytes() == par_vecs[61].tobytes()
    np.testing.assert_allclose(np.linalg.norm(par_vecs, axis=1), 1.0, atol=1e-5)


def test_query_runtime_uses_bounded_threads_and_omits_token_counter(tmp_path, monkeypatch):
    seen_threads: list[int] = []
    seen_counters: list[Path] = []

    class FakeSessionOptions:
        def __init__(self):
            self.intra_op_num_threads = 0

    class FakeOutput:
        name = "last_hidden_state"

    class FakeSession:
        def get_inputs(self):
            return []

        def get_outputs(self):
            return [FakeOutput()]

    class FakeOrt:
        SessionOptions = FakeSessionOptions

        @staticmethod
        def InferenceSession(_path, sess_options, providers):
            assert providers == ["CPUExecutionProvider"]
            seen_threads.append(sess_options.intra_op_num_threads)
            return FakeSession()

    class FakeTokenizer:
        def enable_truncation(self, *_args, **_kwargs):
            pass

        def token_to_id(self, _tok):
            return 1

        def enable_padding(self, **_kwargs):
            pass

    class FakeTokenizers:
        class Tokenizer:
            @staticmethod
            def from_file(_path):
                return FakeTokenizer()

    class FakeCounter:
        def __init__(self, directory: Path) -> None:
            seen_counters.append(directory)

        def encode(self, text: str) -> tuple[list[int], list[tuple[int, int]]]:
            return [1, 2], [(0, len(text)), (0, 0)]

    monkeypatch.setattr(
        runtime.importlib,
        "import_module",
        lambda name: FakeOrt if name == "onnxruntime" else FakeTokenizers if name == "tokenizers" else np,
    )
    monkeypatch.setattr(runtime, "E5TokenCounter", FakeCounter)
    monkeypatch.setattr(runtime, "verify_model_dir", lambda _directory: None)
    runtime._runtime.cache_clear()
    try:
        query_rt = query_embedder(tmp_path)
        assert query_rt.counter is None
        assert seen_threads == [runtime.QUERY_THREADS] == [2]
        assert seen_counters == []
        with pytest.raises(RuntimeUnavailable, match="query path"):
            query_rt.encode("hello")

        builder_rt = OnnxE5Embedder(tmp_path)
        assert builder_rt.counter is not None
        assert seen_threads == [2, 8]
        assert seen_counters == [tmp_path]
        assert builder_rt.encode("hello") == ([1, 2], [(0, 5), (0, 0)])
    finally:
        runtime._runtime.cache_clear()


def test_rejected_query_in_batch_does_not_downgrade_healthy_neighbors(indexed_world, monkeypatch):
    from contextlib import closing

    embedder = HashEmbedder()
    builder.build_index(indexed_world, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)
    real = search.embed_batch
    sizes = []

    def reject(encoder, texts, **kwargs):
        sizes.append(len(texts))
        if "query: rejected" in texts:
            raise search.RuntimeUnavailable("one rejected query")
        return real(encoder, texts, **kwargs)

    monkeypatch.setattr(search, "embed_batch", reject)
    queries = ("expected value", "rejected", "variance")
    with closing(search.SearchBatch(queries=queries)) as batch:
        modes = [search.execute_search(indexed_world, q, mode="hybrid", batch=batch).retrieval_mode
                 for q in queries]
    assert modes == ["hybrid", "lexical-fallback", "hybrid"]
    assert sizes == [3, 1, 1, 1]


def test_semantic_cursor_binds_order_and_chunks_not_float_padding(indexed_world, monkeypatch):
    from dataclasses import replace

    embedder = HashEmbedder()
    builder.build_index(indexed_world, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)
    real = search._dense_candidates
    mutation = "none"

    def change(*a, **kw):
        status, rows, identity, detail = real(*a, **kw)
        assert len(rows) > 1
        if mutation == "padding":
            rows = [replace(row, score=row.score + 1e-8) for row in rows]
        if mutation == "order":
            rows = rows[::-1]
        if mutation == "chunk":
            rows[0] = replace(rows[0], char_end=rows[0].char_end + 1)
        return status, rows, identity, detail

    monkeypatch.setattr(search, "_dense_candidates", change)

    def cursor():
        return search.execute_search(indexed_world, "expected value", mode="semantic").observations_sha256

    before = cursor()
    mutation = "padding"
    assert cursor() == before
    for mutation in ("order", "chunk"):
        assert cursor() != before, mutation


@pytest.mark.parametrize("initially_present", [True, False])
def test_hypotheses_never_switch_semantic_generation(indexed_world, monkeypatch, initially_present):
    from contextlib import closing

    root = indexed_world
    encoder = HashEmbedder()
    if initially_present:
        builder.build_index(root, encoder)
    monkeypatch.setattr(search, "query_embedder", lambda _: encoder)
    actual_open = search.open_semantic_index
    observations = []

    def observe(path):
        status, index = actual_open(path)
        observations.append(index.generation_stat if index else None)
        return status, index

    monkeypatch.setattr(search, "open_semantic_index", observe)
    queries = ("expected value", "variance")
    with closing(search.SearchBatch(queries=queries)) as batch:
        first = search.execute_search(root, queries[0], mode="hybrid", batch=batch)
        assert first.semantic_index_status == ("current" if initially_present else "missing")
        # A forced rebuild publishes a new inode under the same identity.
        path, _ = builder.build_index(root, encoder, force=True)
        assert semantic.GenerationStat.read(path) != observations[0]
        second = search.execute_search(root, queries[1], mode="hybrid", batch=batch)
        assert second.semantic_index_status == ("stale" if initially_present else "missing")
        assert second.retrieval_mode == "lexical-fallback"
        assert all(hit["channels"] == ["lexical"] for hit in second.hits)
        assert len(observations) == 1
        _validate_response(second.to_dict())
    fresh = search.execute_search(root, queries[1], mode="hybrid")
    assert fresh.semantic_index_status == "current" and fresh.retrieval_mode == "hybrid"
    assert len(observations) == 2


# --------------------------------------------------- process-local model verification


def _verification_fixture(tmp_path: Path, monkeypatch):
    directory = tmp_path / "model"
    directory.mkdir()
    model_bytes = b"pinned-model-bytes"
    tokenizer_bytes = b"pinned-tokenizer-bytes"
    (directory / model.MODEL_NAME).write_bytes(model_bytes)
    (directory / model.TOKENIZER_NAME).write_bytes(tokenizer_bytes)
    monkeypatch.setenv("HOME", str(tmp_path))
    cache_dir = tmp_path / ".local/state/learningos/model-verification"
    monkeypatch.setattr(model, "MODEL_SIZE", len(model_bytes))
    monkeypatch.setattr(model, "MODEL_SHA256", hashlib.sha256(model_bytes).hexdigest())
    monkeypatch.setattr(model, "TOKENIZER_SIZE", len(tokenizer_bytes))
    monkeypatch.setattr(model, "TOKENIZER_SHA256", hashlib.sha256(tokenizer_bytes).hexdigest())
    monkeypatch.delenv("LOS_NO_CACHE", raising=False)
    model._pinned_digest.cache_clear()
    calls: list[Path] = []
    original_digest = model._digest

    def counted(path: Path, key) -> str:
        calls.append(path)
        return original_digest(path, key)

    monkeypatch.setattr(model, "_digest", counted)
    return directory, cache_dir, calls, model_bytes, tokenizer_bytes


def test_model_verification_is_process_local_and_bypass_skips_lru(tmp_path, monkeypatch):
    directory, cache_dir, calls, _, _ = _verification_fixture(tmp_path, monkeypatch)
    model.verify_model_dir(directory)
    model.verify_model_dir(directory)
    assert len(calls) == 2
    model.verify_model_dir(directory, full=True)
    assert len(calls) == 4
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    model.verify_model_dir(directory)
    model.verify_model_dir(directory)
    assert len(calls) == 8
    monkeypatch.delenv("LOS_NO_CACHE")
    model._pinned_digest.cache_clear()
    model.verify_model_dir(directory)
    assert len(calls) == 10
    assert not cache_dir.exists()


@pytest.mark.parametrize("name", [model.MODEL_NAME, model.TOKENIZER_NAME])
def test_model_verification_rejects_rewrite_and_ignores_old_proof(tmp_path, monkeypatch, name):
    directory, cache_dir, calls, _, _ = _verification_fixture(tmp_path, monkeypatch)
    cache_dir.mkdir(mode=0o700, parents=True)
    proof = cache_dir / "verified-artifacts-v1.json"
    record = {"path": "bad\ud800", "expected": SHA_A, "stat": [1] * 5}
    payload = json.dumps({"schema_version": 1, "entries": {SHA_A: record}})
    proof.write_text(payload, encoding="utf-8")
    proof.chmod(0o600)
    model.verify_model_dir(directory)
    artifact = directory / name
    before = artifact.stat()
    artifact.write_bytes(b"X" * before.st_size)
    os.utime(artifact, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(model.ModelUnavailable, match="SHA-256 does not match"):
        model.verify_model_dir(directory)
    assert len(calls) == 3
    assert proof.read_text(encoding="utf-8") == payload


def test_model_verification_rejects_change_during_digest(tmp_path, monkeypatch):
    directory, _, _, model_bytes, _ = _verification_fixture(tmp_path, monkeypatch)
    original = model._digest

    def change_after_read(path, key):
        result = original(path, key)
        path.write_bytes(b"X" * len(model_bytes))
        return result

    monkeypatch.setattr(model, "_digest", change_after_read)
    with pytest.raises(model.ModelUnavailable, match="changed"):
        model.verify_model_dir(directory)


def test_stage1g1_vectorized_dense_pages_exact_tie_breaking_and_parity(tmp_path):
    """Bit-identical ranking, (-score, sha256, page_no) tie-break, and first-max chunk per page."""
    import heapq
    from itertools import groupby

    dim = model.DIM
    rng = np.random.default_rng(20261229)
    # Build synthetic multi-doc index with intentional equal-score ties across docs, pages, and chunks.
    shas = [f"{i:064x}" for i in range(1, 6)]
    query = np.zeros(dim, dtype=np.float32)
    query[0] = 1.0
    query[1] = 0.5
    query /= np.linalg.norm(query)

    # Identical unit vector giving exact equal cosine across multiple chunks/pages/docs.
    tied_vec = query.copy()
    lower_vec = np.zeros(dim, dtype=np.float32)
    lower_vec[2] = 1.0

    # Seed SQLite semantic index directly.
    base = tmp_path / "repository" / "generated" / "material-semantic"
    base.mkdir(parents=True)
    db_path = base / f"{semantic.GENERATION_PREFIX}{'a' * 16}.sqlite3"
    with sqlite3.connect(db_path) as con:
        con.executescript(builder._TABLES)
        for sha in shas:
            con.execute("INSERT INTO docs VALUES (?, ?)", (sha, "0" * 64))
        rows = []
        for s_idx, sha in enumerate(shas):
            for page in range(1, 15):
                # 3 chunks per page; on even pages chunks 1 and 2 tie exactly with tied_vec
                # so first-max chunk (char_start=100, char_end=200) MUST win over (200, 300).
                if page % 2 == 0 and s_idx < 3:
                    vecs = [lower_vec, tied_vec, tied_vec]
                else:
                    vecs = [
                        (v := rng.standard_normal(dim).astype(np.float32)) / np.linalg.norm(v)
                        for _ in range(3)
                    ]
                for c_idx, vec in enumerate(vecs):
                    rows.append((sha, page, c_idx * 100, (c_idx + 1) * 100, vec.astype("<f4").tobytes()))
        con.executemany(builder._INSERT_CHUNK, rows)
        con.execute(builder._CHUNKS_INDEX)
        con.commit()

    idx = semantic.SemanticIndex(
        db_path, semantic.GenerationStat.read(db_path), "a" * 64, {s: "0" * 64 for s in shas}
    )
    # Reference exact legacy Python implementation.
    def legacy_dense_pages(k: int) -> list[DensePage]:
        ranked: list[DensePage] = []
        with semantic.read_generation(db_path) as con:
            qrows = con.execute(
                "SELECT sha256, page_no, char_start, char_end, vec FROM chunks "
                "ORDER BY sha256, page_no, chunk_id"
            ).fetchall()
        for sha, group in groupby(qrows, key=lambda r: str(r[0])):
            items = list(group)
            positions = [(int(p), int(s), int(e)) for _, p, s, e, _ in items]
            mat = np.frombuffer(b"".join(bytes(v) for _, _, _, _, v in items), dtype="<f4").reshape(-1, dim)
            scores = mat @ query
            for page_no, pchunks in groupby(zip(positions, scores, strict=True), key=lambda r: r[0][0]):
                (_, cs, ce), sc = max(pchunks, key=lambda r: r[1])
                ranked.append(DensePage(sha, page_no, cs, ce, float(sc)))
        return heapq.nsmallest(k, ranked, key=lambda r: (-r.score, r.sha256, r.page_no))

    for k in (1, 5, 10, 25, 50, 100):
        actual = idx.dense_pages(set(shas), set(), query, k=k)
        expected = legacy_dense_pages(k)
        assert actual == expected, f"mismatch for k={k}"
        # Verify tied pages picked first max chunk (char_start=100, char_end=200), never (200, 300).
        for row in actual:
            if row.score > 0.999:
                assert (row.char_start, row.char_end) == (100, 200)
    assert idx.dense_pages(set(shas), set(), query, k=0) == []


def test_stage1g2_atomic_mmap_bundle_integrity_bitflip_symlink_mode_nan_and_rollback(
    cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full Stage 1G-2 contract: atomic read-only bundle, bit-flip, symlink, mode, NaN, rollback."""
    import stat as stat_mod

    embedder = HashEmbedder()
    db_path, _metrics = builder.build_index(cache, embedder)
    bundle = semantic.bundle_dir_path(db_path)
    assert bundle.is_dir()
    assert stat_mod.S_IMODE(bundle.stat().st_mode) == 0o555
    for fname in ("vectors.npy", "positions.npy", "slices.json"):
        fp = bundle / fname
        assert fp.is_file() and not fp.is_symlink()
        assert stat_mod.S_IMODE(fp.stat().st_mode) == 0o444
    # slices.json satisfies generated_file_findings (has _generated header).
    assert generated_file_findings(bundle / "slices.json") == []

    # 1. Full verification passes cleanly and produces bit-identical dense_pages vs SQLite rollback.
    verified = semantic.verify_mmap_bundle(db_path)
    assert verified["full_sha256_verified"] is True
    assert verified["chunks"] == 2

    status, idx = semantic.open_semantic_index(cache)
    assert status == "current" and idx is not None
    [query] = embedder.embed(["spaceship competition contestants predict labels"])

    semantic._matrix_cache.cache_clear()
    mmap_hits = idx.dense_pages({SHA_A, SHA_B}, set(), query)
    mcache = semantic._matrix_cache(idx.path, idx.generation_stat)
    assert mcache.using_mmap is True

    monkeypatch.setenv(semantic.DISABLE_MMAP_ENV, "1")
    semantic._matrix_cache.cache_clear()
    sqlite_hits = idx.dense_pages({SHA_A, SHA_B}, set(), query)
    assert semantic._matrix_cache(idx.path, idx.generation_stat).using_mmap is False
    assert mmap_hits == sqlite_hits
    monkeypatch.delenv(semantic.DISABLE_MMAP_ENV)

    # 2. ensure_verified_mmap (used by Stage 3 ml_worker) runs full SHA-256 once and pins fds.
    semantic._matrix_cache.cache_clear()
    assert idx.ensure_verified_mmap() is True
    handle = semantic._matrix_cache(idx.path, idx.generation_stat).mmap_handle
    assert handle is not None and handle.full_sha256_verified is True
    assert handle.verify_open_fds() is True
    assert idx.dense_pages({SHA_A, SHA_B}, set(), query) == sqlite_hits
    handle.close()

    # 3. Bit-flip inside vectors.npy -> caught immediately under full verification & verify_generation.
    vec_file = bundle / "vectors.npy"
    orig_vec_bytes = vec_file.read_bytes()
    os.chmod(bundle, 0o700)
    os.chmod(vec_file, 0o600)
    flipped = bytearray(orig_vec_bytes)
    flipped[-1] ^= 0x01
    vec_file.write_bytes(bytes(flipped))
    os.chmod(vec_file, 0o444)
    os.chmod(bundle, 0o555)

    with pytest.raises(semantic.MmapBundleError) as flip_exc:
        semantic.verify_mmap_bundle(db_path)
    assert flip_exc.value.reason == "sha256_mismatch"

    report = builder.verify_generation(db_path, semantic.text_cache_dir(cache), embedder)
    assert report["all_ok"] is False
    assert report["checks"]["mmap_bundle_integrity"]["ok"] is False
    assert report["checks"]["mmap_bundle_integrity"]["reason"] == "sha256_mismatch"

    # Under LOS_SEMANTIC_MMAP_VERIFY=full, bit-flipped mmap is rejected and falls back cleanly to SQLite.
    monkeypatch.setenv(semantic.MMAP_VERIFY_ENV, "full")
    semantic._matrix_cache.cache_clear()
    fallback_hits = idx.dense_pages({SHA_A, SHA_B}, set(), query)
    mcache_flip = semantic._matrix_cache(idx.path, idx.generation_stat)
    assert mcache_flip.using_mmap is False
    assert mcache_flip.mmap_rejected == "sha256_mismatch"
    assert fallback_hits == sqlite_hits
    monkeypatch.delenv(semantic.MMAP_VERIFY_ENV)

    # Restore exact original bytes.
    os.chmod(bundle, 0o700)
    os.chmod(vec_file, 0o600)
    vec_file.write_bytes(orig_vec_bytes)
    os.chmod(vec_file, 0o444)
    os.chmod(bundle, 0o555)

    # 4. Writable mode (0666) rejected immediately.
    os.chmod(bundle, 0o700)
    os.chmod(vec_file, 0o666)
    os.chmod(bundle, 0o555)
    semantic._matrix_cache.cache_clear()
    assert idx.dense_pages({SHA_A, SHA_B}, set(), query) == sqlite_hits
    assert semantic._matrix_cache(idx.path, idx.generation_stat).mmap_rejected == "writable_mode"
    os.chmod(bundle, 0o700)
    os.chmod(vec_file, 0o444)
    os.chmod(bundle, 0o555)

    # 5. Symlinked vectors.npy rejected immediately.
    outside_vec = tmp_path / "outside-vectors.npy"
    outside_vec.write_bytes(orig_vec_bytes)
    os.chmod(outside_vec, 0o444)
    os.chmod(bundle, 0o700)
    vec_file.unlink()
    vec_file.symlink_to(outside_vec)
    os.chmod(bundle, 0o555)
    semantic._matrix_cache.cache_clear()
    assert idx.dense_pages({SHA_A, SHA_B}, set(), query) == sqlite_hits
    assert semantic._matrix_cache(idx.path, idx.generation_stat).mmap_rejected == "symlink"
    os.chmod(bundle, 0o700)
    vec_file.unlink()
    vec_file.write_bytes(orig_vec_bytes)
    os.chmod(vec_file, 0o444)
    os.chmod(bundle, 0o555)

    # 6. Truncated vectors.npy rejected cleanly and falls back to SQLite.
    os.chmod(bundle, 0o700)
    os.chmod(vec_file, 0o600)
    vec_file.write_bytes(orig_vec_bytes[:-16])
    os.chmod(vec_file, 0o444)
    os.chmod(bundle, 0o555)
    semantic._matrix_cache.cache_clear()
    assert idx.dense_pages({SHA_A, SHA_B}, set(), query) == sqlite_hits
    assert semantic._matrix_cache(idx.path, idx.generation_stat).mmap_rejected == "size_mismatch"

    # 7. NaN injection into vectors.npy (matching byte size) triggers clean fallback even in stat mode.
    os.chmod(bundle, 0o700)
    os.chmod(vec_file, 0o600)
    nan_arr = np.full((2, model.DIM), np.nan, dtype="<f4")
    np.save(vec_file, nan_arr, allow_pickle=False)
    os.chmod(vec_file, 0o444)
    os.chmod(bundle, 0o555)
    semantic._matrix_cache.cache_clear()
    nan_fallback = idx.dense_pages({SHA_A, SHA_B}, set(), query)
    assert nan_fallback == sqlite_hits
    assert semantic._matrix_cache(idx.path, idx.generation_stat).mmap_rejected == "nonfinite"

    # Cleanup writable perms so pytest tmp_path teardown succeeds smoothly.
    builder._remove_readonly_tree(bundle)


def test_stage1g2_atomic_unique_bundle_publication_and_legacy_unchanged_upgrade(
    cache: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1: immutable build-unique bundle names prevent crash races and upgrade legacy SQLite."""
    embedder = HashEmbedder()
    db_path, first_metrics = builder.build_index(cache, embedder)
    first_bundle = semantic.bundle_dir_path(db_path)
    assert first_bundle.is_dir()
    assert first_bundle.name == first_metrics["mmap_bundle_name"]
    assert first_bundle.name != f"{db_path.stem}.bundle"

    # Second normal build returns unchanged=True because the immutable bundle is present & verified.
    _, unchanged_metrics = builder.build_index(cache, embedder)
    assert unchanged_metrics["unchanged"] is True

    # Forced rebuild creates a DIFFERENT unique bundle name and sweeps the old one after os.replace.
    db_path2, forced_metrics = builder.build_index(cache, embedder, force=True)
    second_bundle = semantic.bundle_dir_path(db_path2)
    assert second_bundle.is_dir()
    assert second_bundle.name != first_bundle.name
    assert not first_bundle.exists()
    assert forced_metrics["reused_docs"] == 2

    # Simulate a crash right before os.replace(temp_path, target): existing SQLite + bundle stay intact!
    real_replace = os.replace

    def crash_on_sqlite_replace(src, dst):
        if Path(dst) == db_path2:
            raise OSError("simulated crash before SQLite atomic switch")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", crash_on_sqlite_replace)
    with pytest.raises(OSError, match="simulated crash"):
        builder.build_index(cache, embedder, force=True)
    monkeypatch.undo()
    assert second_bundle.is_dir()
    assert semantic.verify_mmap_bundle(db_path2)["full_sha256_verified"] is True

    # Simulate a legacy SQLite generation predating Stage 1G-2 (strip mmap_* meta keys + remove bundle).
    with sqlite3.connect(db_path2) as con:
        con.execute("DELETE FROM meta WHERE key LIKE 'mmap_%'")
        con.commit()
    builder._remove_readonly_tree(second_bundle)
    # Re-record offline verification sidecar matching the mutated legacy SQLite stat.
    report, st, dig = builder._verify_database(
        db_path2, semantic.text_cache_dir(cache), embedder, published_name=db_path2.name
    )
    assert report["all_ok"] is True
    builder._record_verification(cache, db_path2, st, report, dig)

    # Now build_index() MUST NOT return unchanged=True; it upgrades legacy SQLite with 0 re-embeds!
    embed_calls: list[int] = []
    orig_embed = embedder.embed

    def spy_embed(texts):
        embed_calls.append(len(texts))
        return orig_embed(texts)

    monkeypatch.setattr(embedder, "embed", spy_embed)
    upgraded_path, upgraded_metrics = builder.build_index(cache, embedder)
    assert upgraded_metrics.get("unchanged") is not True
    assert upgraded_metrics["reused_docs"] == 2
    assert embed_calls == [], f"legacy upgrade should reuse chunks with 0 embeds, got {embed_calls}"
    upgraded_bundle = semantic.bundle_dir_path(upgraded_path)
    assert upgraded_bundle.is_dir()
    assert semantic.verify_mmap_bundle(upgraded_path)["full_sha256_verified"] is True
    builder._remove_readonly_tree(upgraded_bundle)


def test_stage1g2_mmap_bundle_clean_subprocess_exit_zero_stderr(cache: Path) -> None:
    """Opening an mmap bundle in a fresh CLI process must exit cleanly with zero stderr noise."""
    embedder = HashEmbedder()
    db_path, _ = builder.build_index(cache, embedder)
    bundle = semantic.bundle_dir_path(db_path)
    try:
        code = (
            "import sys; from pathlib import Path; "
            "from learning_os.store.materials import semantic_index as s; "
            "status, idx = s.open_semantic_index(Path(sys.argv[1])); "
            "assert status == 'current' and idx is not None; "
            "assert idx.ensure_verified_mmap() is True"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code, str(cache)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stderr == "", f"unexpected stderr during mmap shutdown: {proc.stderr!r}"
    finally:
        builder._remove_readonly_tree(bundle)


def _staged_model_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, size: int = 2_097_152):
    """Create a 2 MiB synthetic model + tokenizer dir exercising the staged anonymous-buffer path."""
    directory = tmp_path / "staged-model"
    directory.mkdir()
    model_bytes = (b"M0D3L-DATA-" * (size // 11 + 1))[:size]
    tok_bytes = b'{"version":"1.0","model":"synthetic-tokenizer"}'
    model_file = directory / model.MODEL_NAME
    tok_file = directory / model.TOKENIZER_NAME
    model_file.write_bytes(model_bytes)
    tok_file.write_bytes(tok_bytes)

    monkeypatch.setattr(model, "MODEL_SIZE", len(model_bytes))
    monkeypatch.setattr(model, "MODEL_SHA256", hashlib.sha256(model_bytes).hexdigest())
    monkeypatch.setattr(model, "TOKENIZER_SIZE", len(tok_bytes))
    monkeypatch.setattr(model, "TOKENIZER_SHA256", hashlib.sha256(tok_bytes).hexdigest())
    monkeypatch.delenv("LOS_NO_CACHE", raising=False)
    runtime.invalidate_runtime_caches()

    events: list[str] = []
    created_sessions: list[object] = []

    class FakeSessionOptions:
        def __init__(self) -> None:
            self.intra_op_num_threads = 0
            self.enable_cpu_mem_arena = True
            self.enable_mem_pattern = True

    class FakeOutput:
        name = "last_hidden_state"

    class FakeSession:
        def __init__(self, path: str, threads: int) -> None:
            self.path = path
            self.threads = threads

        def get_inputs(self):
            return []

        def get_outputs(self):
            return [FakeOutput()]

    class FakeOrt:
        SessionOptions = FakeSessionOptions

        @staticmethod
        def InferenceSession(path, sess_options, providers):
            assert providers == ["CPUExecutionProvider"]
            events.append("session_init")
            sess = FakeSession(path, sess_options.intra_op_num_threads)
            created_sessions.append(sess)
            return sess

    class FakeTokenizer:
        def enable_truncation(self, *_args, **_kwargs) -> None:
            pass

        def token_to_id(self, _tok: str) -> int:
            return 1

        def enable_padding(self, **_kwargs) -> None:
            pass

    tok_hook: list = []

    class FakeTokenizers:
        class Tokenizer:
            @staticmethod
            def from_file(path: str):
                events.append("tokenizer_load")
                if tok_hook:
                    tok_hook[0](path)
                return FakeTokenizer()

    real_import = runtime.importlib.import_module

    def fake_import(name: str):
        if name == "onnxruntime":
            return FakeOrt
        if name == "tokenizers":
            return FakeTokenizers
        if name == "numpy":
            return np
        return real_import(name)

    monkeypatch.setattr(runtime.importlib, "import_module", fake_import)
    return directory, model_file, tok_file, model_bytes, tok_bytes, events, created_sessions, tok_hook


def test_query_embedder_respects_replaced_digest_for_large_model(tmp_path, monkeypatch):
    directory, model_file, _, _, _, events, sessions, _ = _staged_model_fixture(tmp_path, monkeypatch)
    calls = []

    def reject(path, key):
        calls.append(path)
        return "0" * 64

    monkeypatch.setattr(model, "_digest", reject)
    try:
        with pytest.raises(model.ModelUnavailable, match="SHA-256 does not match"):
            query_embedder(directory)
        assert calls == [model_file.resolve()]
        assert not events and not sessions
        assert runtime._runtime.cache_info().currsize == 0
    finally:
        runtime.invalidate_runtime_caches()


def test_staged_model_init_cold_and_retained_cache_and_nocache(tmp_path, monkeypatch):
    directory, _, _, _, _, events, sessions, _ = _staged_model_fixture(tmp_path, monkeypatch)
    try:
        emb1 = query_embedder(directory)
        assert len(sessions) == 1
        assert sessions[0].threads == runtime.QUERY_THREADS
        assert events == ["tokenizer_load", "session_init"]
        assert runtime._runtime.cache_info().currsize == 1

        # Retained-cache call hits _runtime without reloading tokenizer or session.
        emb2 = query_embedder(directory)
        assert emb2 is emb1
        assert events == ["tokenizer_load", "session_init"]

        # LOS_NO_CACHE=1 forces fresh verification without pinning digests.
        monkeypatch.setenv("LOS_NO_CACHE", "1")
        runtime.invalidate_runtime_caches()
        emb3 = query_embedder(directory)
        assert emb3 is not emb1
        assert len(sessions) == 2
        model_path = (directory / model.MODEL_NAME).resolve()
        assert model._pinned_digest.get(model_path, model._identity(model_path.stat())) is None
    finally:
        runtime.invalidate_runtime_caches()


def test_staged_model_init_refuses_wrong_size_and_sha_without_creating_session(tmp_path, monkeypatch):
    directory, model_file, tok_file, model_bytes, tok_bytes, events, sessions, _ = _staged_model_fixture(
        tmp_path, monkeypatch
    )
    try:
        # 1. Wrong model size refuses before tokenizer load or session init.
        model_file.write_bytes(model_bytes[:-1])
        with pytest.raises(model.ModelUnavailable, match="expected"):
            query_embedder(directory)
        assert sessions == []
        assert events == []
        assert runtime._runtime.cache_info().currsize == 0

        # 2. Wrong model SHA-256 (overlapping tokenizer load) refuses with zero sessions created.
        bad_model = b"X" + model_bytes[1:]
        model_file.write_bytes(bad_model)
        with pytest.raises(model.ModelUnavailable, match="SHA-256 does not match"):
            query_embedder(directory)
        assert sessions == []
        assert runtime._runtime.cache_info().currsize == 0
        assert model._pinned_digest.get(model_file.resolve(), model._identity(model_file.stat())) is None

        # 3. Wrong tokenizer SHA-256 refuses before tokenizer load or session init.
        model_file.write_bytes(model_bytes)
        events.clear()
        tok_file.write_bytes(b"Z" + tok_bytes[1:])
        with pytest.raises(model.ModelUnavailable, match="SHA-256 does not match"):
            query_embedder(directory)
        assert events == []
        assert sessions == []
        assert runtime._runtime.cache_info().currsize == 0
    finally:
        runtime.invalidate_runtime_caches()


def test_staged_model_init_refuses_replacement_mutation_and_path_identity_change(tmp_path, monkeypatch):
    directory, model_file, tok_file, model_bytes, _, events, sessions, tok_hook = _staged_model_fixture(
        tmp_path, monkeypatch
    )
    try:
        # 1. Atomic file replacement during overlapping tokenizer load refuses before session init.
        alt = tmp_path / "alt-model.onnx"
        alt.write_bytes(b"R" + model_bytes[1:])

        def replace_during_tok(_path: str) -> None:
            os.replace(alt, model_file)

        tok_hook.append(replace_during_tok)
        with pytest.raises(model.ModelUnavailable, match="changed during loading"):
            query_embedder(directory)
        assert sessions == []
        assert runtime._runtime.cache_info().currsize == 0

        # Restore good model and test in-place mtime-preserving mutation before read.
        tok_hook.clear()
        model_file.write_bytes(model_bytes)
        before = model_file.stat()
        with model_file.open("r+b") as handle:
            handle.seek(1024)
            handle.write(b"TAMPERED")
        os.utime(model_file, ns=(before.st_atime_ns, before.st_mtime_ns))
        with pytest.raises(model.ModelUnavailable, match="SHA-256 does not match"):
            query_embedder(directory)
        assert sessions == []

        # 2. Symlink path identity change during overlapping tokenizer load refuses.
        model_file.unlink()
        real_a = tmp_path / "real-a.onnx"
        real_b = tmp_path / "real-b.onnx"
        real_a.write_bytes(model_bytes)
        real_b.write_bytes(model_bytes)
        model_file.symlink_to(real_a)

        def swap_symlink(_path: str) -> None:
            tmp_link = tmp_path / "tmp-link"
            tmp_link.symlink_to(real_b)
            os.replace(tmp_link, model_file)

        tok_hook.append(swap_symlink)
        with pytest.raises(model.ModelUnavailable, match="path identity changed"):
            query_embedder(directory)
        assert sessions == []
        assert runtime._runtime.cache_info().currsize == 0
    finally:
        runtime.invalidate_runtime_caches()


def test_staged_model_init_handles_concurrent_truncation_without_sigbus(tmp_path, monkeypatch):
    """Concurrent truncation during model read must raise ModelUnavailable, never SIGBUS."""
    directory, model_file, _, model_bytes, _, _, sessions, _ = _staged_model_fixture(
        tmp_path, monkeypatch, size=4 * 1024 * 1024
    )
    try:
        # Wrap Path.open so the first readinto sees a concurrently truncated file.
        orig_open = Path.open

        class TruncatingStream:
            def __init__(self, inner, target: Path) -> None:
                self._inner = inner
                self._target = target
                self._truncated = False

            def fileno(self) -> int:
                return self._inner.fileno()

            def readinto(self, mv) -> int:
                if not self._truncated:
                    self._truncated = True
                    # Truncate the underlying file on disk mid-read!
                    os.truncate(self._target, 1024)
                    return self._inner.readinto(mv[:512])
                return self._inner.readinto(mv)

            def read(self, n: int = -1) -> bytes:
                return self._inner.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

        def patched_open(self_path: Path, mode: str = "r", *args, **kwargs):
            handle = orig_open(self_path, mode, *args, **kwargs)
            if self_path == model_file.resolve() and "rb" in mode:
                return TruncatingStream(handle, self_path)
            return handle

        monkeypatch.setattr(Path, "open", patched_open)
        with pytest.raises(model.ModelUnavailable, match="changed during verification"):
            query_embedder(directory)
        assert sessions == []
        assert runtime._runtime.cache_info().currsize == 0
    finally:
        runtime.invalidate_runtime_caches()


def test_staged_model_init_cleans_up_on_tokenizer_failure(tmp_path, monkeypatch):
    directory, model_file, _, _, _, _, sessions, tok_hook = _staged_model_fixture(
        tmp_path, monkeypatch
    )
    try:
        def boom(_path: str) -> None:
            raise ValueError("corrupt json parse")

        tok_hook.append(boom)
        with pytest.raises(RuntimeUnavailable, match="corrupt json parse"):
            query_embedder(directory)
        assert sessions == []
        assert runtime._runtime.cache_info().currsize == 0
        # Pinned digest cache must also be cleared after refusal.
        assert model._pinned_digest.get(model_file.resolve(), model._identity(model_file.stat())) is None
    finally:
        runtime.invalidate_runtime_caches()


def test_staged_model_init_serializes_concurrent_cold_callers(tmp_path, monkeypatch):
    """Two concurrent cold query_embedder calls must build only one buffer and one session."""
    import threading
    import time

    directory, _, _, _, _, events, sessions, tok_hook = _staged_model_fixture(
        tmp_path, monkeypatch
    )
    orig_read_anon = model.read_artifact_into_anonymous_buffer
    anon_reads = 0

    def counted_read_anon(path, expected_size):
        nonlocal anon_reads
        anon_reads += 1
        return orig_read_anon(path, expected_size)

    def slow_tok(_path: str) -> None:
        time.sleep(0.05)

    tok_hook.append(slow_tok)
    monkeypatch.setattr(model, "read_artifact_into_anonymous_buffer", counted_read_anon)
    barrier = threading.Barrier(2)
    results: list[object] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            results.append(query_embedder(directory))
        except BaseException as exc:
            errors.append(exc)

    try:
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
        assert errors == []
        assert len(results) == 2
        assert results[0] is results[1]
        assert anon_reads == 1
        assert len(sessions) == 1
        assert events == ["tokenizer_load", "session_init"]
        assert runtime._runtime.cache_info().currsize == 1
    finally:
        runtime.invalidate_runtime_caches()


def test_staged_model_init_delayed_failure_cannot_invalidate_newer_success(tmp_path, monkeypatch):
    """A delayed failing caller must not wipe a subsequently published healthy cache."""
    import threading

    directory, model_file, _, model_bytes, _, _, sessions, _ = _staged_model_fixture(
        tmp_path, monkeypatch
    )
    fail_reached_cleanup = threading.Event()
    allow_cleanup = threading.Event()
    orig_inv_gen = runtime._invalidate_runtime_caches_if_generation

    def paused_inv_gen(expected_gen: int) -> bool:
        fail_reached_cleanup.set()
        assert allow_cleanup.wait(timeout=5.0)
        return orig_inv_gen(expected_gen)

    monkeypatch.setattr(runtime, "_invalidate_runtime_caches_if_generation", paused_inv_gen)
    # Trigger fast-path ModelUnavailable for Caller A via wrong file size.
    model_file.write_bytes(model_bytes[:-1])
    caller_a_errors: list[BaseException] = []

    def caller_a() -> None:
        try:
            query_embedder(directory)
        except BaseException as exc:
            caller_a_errors.append(exc)

    try:
        t_a = threading.Thread(target=caller_a)
        t_a.start()
        assert fail_reached_cleanup.wait(timeout=5.0)

        # Restore healthy model and let Caller B succeed before Caller A cleans up.
        model_file.write_bytes(model_bytes)
        emb_b = query_embedder(directory)
        assert runtime._runtime.cache_info().currsize == 1

        # Release Caller A's delayed cleanup; generation fence must protect Caller B.
        allow_cleanup.set()
        t_a.join(timeout=5.0)
        assert len(caller_a_errors) == 1
        assert isinstance(caller_a_errors[0], model.ModelUnavailable)
        assert runtime._runtime.cache_info().currsize == 1
        assert query_embedder(directory) is emb_b
        assert len(sessions) == 1
    finally:
        allow_cleanup.set()
        runtime.invalidate_runtime_caches()


def test_staged_model_init_external_invalidation_prevents_stale_republication(tmp_path, monkeypatch):
    """External invalidate_runtime_caches() during in-flight init blocks stale cache/digest publish."""
    import threading

    directory, model_file, tok_file, _, _, _, sessions, tok_hook = _staged_model_fixture(
        tmp_path, monkeypatch
    )
    in_tok_load = threading.Event()
    resume_tok_load = threading.Event()

    def pause_in_tok(_path: str) -> None:
        in_tok_load.set()
        assert resume_tok_load.wait(timeout=5.0)

    tok_hook.append(pause_in_tok)
    results: list[object] = []
    errors: list[BaseException] = []

    def caller_a() -> None:
        try:
            results.append(query_embedder(directory))
        except BaseException as exc:
            errors.append(exc)

    try:
        t_a = threading.Thread(target=caller_a)
        t_a.start()
        assert in_tok_load.wait(timeout=5.0)

        # External invalidation runs while Caller A is mid-initialization.
        runtime.invalidate_runtime_caches()
        resume_tok_load.set()
        t_a.join(timeout=5.0)

        assert errors == []
        assert len(results) == 1
        assert len(sessions) == 1
        # Neither _runtime nor _pinned_digest may be repopulated after superseding invalidation.
        assert runtime._runtime.cache_info().currsize == 0
        assert model._pinned_digest.get(model_file.resolve(), model._identity(model_file.stat())) is None
        assert model._pinned_digest.get(tok_file.resolve(), model._identity(tok_file.stat())) is None
    finally:
        resume_tok_load.set()
        runtime.invalidate_runtime_caches()


def test_staged_model_init_rejects_replacement_during_session_open(tmp_path, monkeypatch):
    """Replacing model.onnx or swapping its symlink during InferenceSession open must refuse."""
    directory, model_file, _, model_bytes, _, _, sessions, _ = _staged_model_fixture(
        tmp_path, monkeypatch
    )
    alt = tmp_path / "alt-session-open.onnx"
    alt.write_bytes(b"S" + model_bytes[1:])

    real_import = runtime.importlib.import_module
    replace_action: list[str] = ["atomic"]

    def hooked_import(name: str):
        mod = real_import(name)
        if name != "onnxruntime":
            return mod

        orig_session = mod.InferenceSession

        class _HookedOrt:
            SessionOptions = mod.SessionOptions

            @staticmethod
            def InferenceSession(path, sess_options, providers):
                sess = orig_session(path, sess_options, providers)
                if replace_action and replace_action[0] == "atomic":
                    os.replace(alt, model_file)
                elif replace_action and replace_action[0] == "symlink":
                    tmp_link = tmp_path / "swap-session-link"
                    tmp_link.symlink_to(tmp_path / "real-session-b.onnx")
                    os.replace(tmp_link, model_file)
                return sess

        return _HookedOrt

    monkeypatch.setattr(runtime.importlib, "import_module", hooked_import)
    try:
        # 1. Atomic file replacement during InferenceSession construction.
        with pytest.raises(model.ModelUnavailable, match="changed during loading"):
            query_embedder(directory)
        assert runtime._runtime.cache_info().currsize == 0
        assert model._pinned_digest.get(model_file.resolve(), model._identity(model_file.stat())) is None

        # 2. Symlink identity swap during InferenceSession construction.
        model_file.unlink()
        real_a = tmp_path / "real-session-a.onnx"
        real_b = tmp_path / "real-session-b.onnx"
        real_a.write_bytes(model_bytes)
        real_b.write_bytes(model_bytes)
        model_file.symlink_to(real_a)
        replace_action[0] = "symlink"
        with pytest.raises(model.ModelUnavailable, match="path identity changed"):
            query_embedder(directory)
        assert runtime._runtime.cache_info().currsize == 0
        assert model._pinned_digest.get(real_a.resolve(), model._identity(real_a.stat())) is None
    finally:
        runtime.invalidate_runtime_caches()


def test_sqlite_fallback_matrix_cache_bounds_bytes_evicts_loaded_and_preserves_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded SQLite fallback LRU evicts loaded membership, remembers empty docs, bypasses oversized docs, and matches unbounded parity."""
    rng = np.random.default_rng(20261230)
    gen = tmp_path / (semantic.GENERATION_PREFIX + "fedcba9876543210.sqlite3")
    # 6 normal docs (4 chunks each = ~6.2 KiB each) + 1 oversized doc (40 chunks = ~62 KiB) + 1 empty doc (0 chunks)
    doc_specs = [(hashlib.sha256(f"d-{i}".encode()).hexdigest(), 4) for i in range(6)]
    oversized_sha = hashlib.sha256(b"d-oversized").hexdigest()
    empty_sha = hashlib.sha256(b"d-empty").hexdigest()
    all_shas = [s for s, _ in doc_specs] + [oversized_sha, empty_sha]

    con = sqlite3.connect(gen)
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("CREATE TABLE cache_records (sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL)")
    con.execute("CREATE TABLE docs (sha256 TEXT PRIMARY KEY, pages_sha256_digest TEXT NOT NULL, page_count INTEGER NOT NULL, chunk_count INTEGER NOT NULL)")
    con.execute(
        "CREATE TABLE chunks (sha256 TEXT NOT NULL, page_no INTEGER NOT NULL, chunk_id INTEGER NOT NULL, "
        "char_start INTEGER NOT NULL, char_end INTEGER NOT NULL, vec BLOB NOT NULL, PRIMARY KEY (sha256, page_no, chunk_id))"
    )
    con.execute("INSERT INTO meta VALUES ('identity', 'bound-test'), ('model_chunk_sha256', 'mc')")
    for sha, count in [*doc_specs, (oversized_sha, 40), (empty_sha, 0)]:
        con.execute("INSERT INTO docs VALUES (?, ?, ?, ?)", (sha, "0" * 64, max(1, count), count))
        if count > 0:
            vecs = rng.standard_normal((count, model.DIM)).astype(np.float32)
            vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
            rows = [(sha, c + 1, 0, 0, 80, vecs[c].astype("<f4").tobytes()) for c in range(count)]
            con.executemany("INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()

    q = rng.standard_normal(model.DIM).astype(np.float32)
    q /= np.linalg.norm(q)
    idx = semantic.SemanticIndex(
        path=gen,
        generation_stat=semantic.GenerationStat.read(gen),
        identity="bound-test",
        docs={sha: "0" * 64 for sha in all_shas},
    )

    # 1. Reference unbounded scan
    semantic.clear_semantic_index_caches()
    monkeypatch.delenv(semantic.SQLITE_CACHE_BYTES_ENV, raising=False)
    ref_hits = idx.dense_pages(set(all_shas), set(), q, k=25)
    assert any(h.sha256 == oversized_sha for h in ref_hits)

    # 2. Tight byte cap (20 KiB: fits ~3 normal docs, smaller than 62 KiB oversized doc) + small stream batch
    semantic.clear_semantic_index_caches()
    monkeypatch.setenv(semantic.SQLITE_CACHE_BYTES_ENV, str(20 * 1024))
    monkeypatch.setattr(semantic, "SQLITE_STREAM_BATCH_DOCS", 2)
    bounded_hits = idx.dense_pages(set(all_shas), set(), q, k=25)
    assert bounded_hits == ref_hits

    cache = semantic._matrix_cache(gen, idx.generation_stat)
    assert cache.sqlite_bytes <= 20 * 1024
    assert oversized_sha not in cache.scope_by_sha
    assert oversized_sha not in cache.loaded
    assert empty_sha in cache.empty_docs
    assert empty_sha in cache.loaded
    # Evicted normal docs were removed from both scope_by_sha and loaded together.
    assert (cache.loaded - cache.empty_docs) == set(cache.scope_by_sha.keys())
    assert 0 < len(cache.scope_by_sha) < 6

    # 3. Repeated query on the known-empty doc alone performs zero SQLite reads!
    sql_calls = 0
    orig_read = semantic.read_generation

    def counted_read(path):
        nonlocal sql_calls
        sql_calls += 1
        return orig_read(path)

    monkeypatch.setattr(semantic, "read_generation", counted_read)
    assert idx.dense_pages({empty_sha}, set(), q, k=5) == []
    assert sql_calls == 0

    # 4. Oversized doc alone does not evict healthy cached entries.
    kept_before = set(cache.scope_by_sha.keys())
    over_hits = idx.dense_pages({oversized_sha}, set(), q, k=5)
    assert len(over_hits) == 5
    assert set(cache.scope_by_sha.keys()) == kept_before

    # 5. Per-doc streaming inside a single SQLite batch yields strictly sorted shas while
    # maintaining the byte cap at every yield point across mixed cached/missing/empty/oversized docs.
    monkeypatch.setattr(semantic, "SQLITE_STREAM_BATCH_DOCS", 64)
    monkeypatch.setattr(semantic, "read_generation", orig_read)
    empty_sha_2 = hashlib.sha256(b"d-empty-2").hexdigest()
    con = sqlite3.connect(gen)
    con.execute("INSERT INTO docs VALUES (?, ?, ?, ?)", (empty_sha_2, "0" * 64, 1, 0))
    con.commit()
    con.close()
    all_shas_2 = [*all_shas, empty_sha_2]
    idx2 = semantic.SemanticIndex(
        path=gen,
        generation_stat=semantic.GenerationStat.read(gen),
        identity="bound-test",
        docs={sha: "0" * 64 for sha in all_shas_2},
    )
    # Seed 2 docs in cache first, then stream all docs in one 64-doc batch.
    semantic.clear_semantic_index_caches()
    seeded = sorted(s for s, _ in doc_specs)[:2]
    assert len(list(idx2._matrices(set(seeded), set()))) == 2
    cache2 = semantic._matrix_cache(gen, idx2.generation_stat)
    yielded_shas: list[str] = []
    for sha, _doc in idx2._matrices(set(all_shas_2), set()):
        yielded_shas.append(sha)
        assert cache2.sqlite_bytes <= 20 * 1024
    expected_non_empty = sorted([s for s, _ in doc_specs] + [oversized_sha])
    assert yielded_shas == expected_non_empty
    assert {empty_sha, empty_sha_2}.issubset(cache2.empty_docs)
    assert oversized_sha not in cache2.scope_by_sha

    # 6. Scan-aware admission prevents LRU thrashing on repeated oversized multi-batch scans
    # while still evicting stale entries when shifting to a smaller scope (<= cap).
    normal_shas = sorted(s for s, _ in doc_specs)  # 6 docs (~6.2 KiB each), cap 20 KiB fits 3
    ref_normal = idx2.dense_pages(set(normal_shas), set(), q, k=10)
    semantic.clear_semantic_index_caches()
    monkeypatch.setattr(semantic, "SQLITE_STREAM_BATCH_DOCS", 2)
    put_calls = 0
    orig_put = semantic._MatrixCache.put_sqlite_doc

    def counted_put(self_c, sha_k, doc_v, *, max_bytes, allow_evict=True):
        nonlocal put_calls
        put_calls += 1
        return orig_put(self_c, sha_k, doc_v, max_bytes=max_bytes, allow_evict=allow_evict)

    monkeypatch.setattr(semantic._MatrixCache, "put_sqlite_doc", counted_put)
    # Scan 1 fills the 3-doc prefix; Scan 2 must hit those 3 cached docs (3/6 = 50%, not 0%).
    assert idx2.dense_pages(set(normal_shas), set(), q, k=10) == ref_normal
    assert put_calls == 6
    put_calls = 0
    assert idx2.dense_pages(set(normal_shas), set(), q, k=10) == ref_normal
    assert put_calls == 3  # 3 prefix hits, 3 tail reloads (no thrashing)
    cache3 = semantic._matrix_cache(gen, idx2.generation_stat)
    assert set(cache3.scope_by_sha.keys()) == set(normal_shas[:3])

    # Shifting to a small 2-doc tail scope (<= cap) evicts old prefix docs cleanly from both maps.
    tail_scope = set(normal_shas[-2:])
    put_calls = 0
    idx2.dense_pages(tail_scope, set(), q, k=5)
    assert put_calls == 2
    assert tail_scope.issubset(cache3.scope_by_sha.keys())
    assert (cache3.loaded - cache3.empty_docs) == set(cache3.scope_by_sha.keys())
    assert cache3.sqlite_bytes <= 20 * 1024
    # Repeat query on the small tail scope hits 100% cache with zero SQLite reads.
    put_calls = 0
    idx2.dense_pages(tail_scope, set(), q, k=5)
    assert put_calls == 0
    semantic.clear_semantic_index_caches()


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_bilingual_rejection_excludes_the_document_in_both_phrasings(indexed_world, monkeypatch, order):
    sha = hashlib.sha256((indexed_world.parent / "materials" / BOOK).read_bytes()).hexdigest()
    text = "expected value weights outcomes by the known relative frequency"
    _cache_page(indexed_world, sha, text, text)
    embedder = HashEmbedder()
    builder.build_index(indexed_world, embedder)
    monkeypatch.setattr(search, "query_embedder", lambda _: embedder)
    # Force a different winning page per phrasing, but run the real cache checks and fusion.
    pages = iter(order)
    monkeypatch.setattr(semantic.SemanticIndex, "dense_pages",
                        lambda *args, **kwargs: [DensePage(sha, next(pages), 0, len(text), 1.0)])
    (semantic.text_cache_dir(indexed_world) / sha / "pp-0002.txt").write_text("stale")
    result = search.execute_search(indexed_world, "expected value", also="Erwartungswert",
                                   mode="hybrid", material=BOOK)
    assert result.retrieval_mode == "hybrid"
    assert result.hits and all(hit["channels"] == ["lexical"] for hit in result.hits)
    assert result.semantic["integrity"] == {
        "candidates_checked": 2, "candidates_rejected": 2, "documents_rejected": 1, "offline": "verified",
    }
    _validate_response(result.to_dict())


def test_ocr_removal_with_equal_offsets_reuses_only_identical_passages(cache):
    # Simulate a tokenizer which ignores trailing punctuation. The page changes,
    # but an unchanged native chunk ends before the ignored suffix in both cases.
    class IgnoreSuffix(_CountingEmbedder):
        def encode(self, text):
            return super().encode(text.rstrip(" !"))

    native = "probability weights outcomes by the known relative frequency"
    _cache_page(cache, SHA_A, native)
    _read_by_machine(cache, SHA_A, {1: "! " * 12})

    def build():
        encoder = IgnoreSuffix()
        db, metrics = builder.build_index(cache, encoder)
        assert semantic.offline_verification(db, metrics["identity"]) == "verified"
        with semantic.read_generation(db) as con:
            row = con.execute("SELECT char_start, char_end, vec FROM chunks WHERE sha256=?", (SHA_A,)).fetchone()
        return row, encoder.encoded

    before, _ = build()
    (semantic.text_cache_dir(cache) / SHA_A / machine_read.FILE_NAME).unlink()
    after, encoded_count = build()
    assert encoded_count == 0
    assert before[:2] == after[:2] == (0, len(native))
    expected = HashEmbedder().embed([model.PASSAGE_PREFIX + native])[0].tobytes()
    assert before[2] == after[2] == expected
    # When the suffix did contribute to the passage, removal must discard the embedding.
    _read_by_machine(cache, SHA_A, {1: "separate " * 12})
    changed, _ = build()
    assert changed[2] != expected
    (semantic.text_cache_dir(cache) / SHA_A / machine_read.FILE_NAME).unlink()
    restored, count = build()
    assert restored == after and count == 1
