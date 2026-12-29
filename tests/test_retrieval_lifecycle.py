"""I-3 prepared retrieval state, lifecycle instrumentation, invalidation and Option A."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import build_material_search_index as builder  # noqa: E402
import material_text  # noqa: E402
import materials_manifest  # noqa: E402
import pytest
import yaml
from conftest import build_mini_repo  # noqa: E402
from scenario_fixtures import FIXED_DAY, rich_world

from learning_os.domain.material_inventory import render_manifest  # noqa: E402
from learning_os.store.materials import (
    record_sections,
    retrieval_state,
)
from learning_os.store.materials.reading_cards import Read, ReadingStore, store_root
from learning_os.store.materials.retrieval_state import (
    RETRIEVAL_STATE_SCHEMA_VERSION,
    RUNTIME_ARCHITECTURE,
    PreparedStateStore,
    build_completeness,
    card_membership_fingerprint,
    lifecycle_timer,
    lookup_prepared_search_context,
    prepare_private_records,
)
from learning_os.store.materials.semantic_runtime import clear_embedding_cache


def _refresh_world(root: Path) -> None:
    materials_dir = root.parent / "materials"
    manifest = materials_manifest.build(materials_dir)
    manifest["captured"] = FIXED_DAY
    manifest_path = root / "records" / "materials-manifest.yaml"
    manifest_path.write_text(render_manifest(manifest), encoding="utf-8")
    cache_dir = root / "generated" / ".text-cache"
    rc = material_text.main([
        "--cache-dir", str(cache_dir),
        "--manifest", str(manifest_path),
        "--materials-root", str(materials_dir),
    ])
    assert rc == 0
    builder.build_index_generation(root)


@pytest.fixture(scope="module")
def _template_world() -> Path:
    container = Path(tempfile.mkdtemp(prefix="los-retrieval-lifecycle-"))
    root = build_mini_repo(container)
    rich_world(root)
    if shutil.which("pdftotext") is not None:
        _refresh_world(root)
    yield root
    shutil.rmtree(container, ignore_errors=True)


@pytest.fixture
def world(tmp_path: Path, _template_world: Path) -> Path:
    dest = tmp_path / "LearningOS"
    shutil.copytree(_template_world.parent, dest)
    root = dest / "repository"
    (dest / "reading-memory").mkdir(mode=0o700, exist_ok=True)
    return root


def _search_req(
    query: str = "Chebyshev", limit: int = 5, **extra: object,
) -> dict[str, object]:
    return {"query": query, "limit": limit, "json": True, **extra}


def _search(root: Path, **request: object) -> dict[str, object]:
    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_search

    ctx = OpContext(root=root, operation="material.search", channel="operator",
                    invocation="query", gateway=None)
    result = material_search(ctx, _search_req(**request))
    return dict(result.payload)


def _save_cards(root: Path) -> list[str]:
    store = ReadingStore(root)
    session_a = "aaaaaaaa-1111-4111-8111-111111111111"
    session_b = "bbbbbbbb-2222-4222-8222-222222222222"
    session_c = "cccccccc-3333-4333-8333-333333333333"
    now = dt.datetime(2026, 11, 12, 10, 0, tzinfo=dt.UTC)
    entries = store.admit(session_a, [Read(
        digest="1" * 64, material="source/book.pdf", start=2, end=3,
        text_sha256="a" * 64)])
    assert entries.refusal is None
    entry_a = entries.opened[0]["entry"]
    entries_b = store.admit(session_b, [Read(
        digest="1" * 64, material="source/book.pdf", start=2, end=3,
        text_sha256="a" * 64)])
    entry_b = entries_b.opened[0]["entry"]
    entries_c = store.admit(session_c, [Read(
        digest="2" * 64, material="source/book.pdf", start=5, end=5,
        text_sha256="b" * 64)])
    entry_c = entries_c.opened[0]["entry"]
    card = {
        "paraphrase": "Restates the result of pages two and three in plain words.",
        "kinds": ["statement"],
        "pointers": [{"page": 2, "kind": "statement", "label": "first claim"}],
        "concepts": ["concept-variance"],
        "when_useful": "Use when a tail bound is needed from variance.",
    }
    saved_a = store.save(session_a, entry_a, card, now=now)
    store.save(session_c, entry_c, {
        "paraphrase": "Restates the result of page five in plain words.",
        "kinds": ["statement"],
        "pointers": [{"page": 5, "kind": "statement", "label": "fifth claim"}],
        "concepts": ["concept-variance"],
    }, now=now)
    return [saved_a.card["card"], entry_b, session_b]


def _card_read(root: Path, card_name: str, session: str = "aaaaaaaa-1111-4111-8111-111111111111") -> dict[str, object]:
    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_card_read

    ctx = OpContext(root=root, operation="material.card.read", channel="operator",
                    invocation="query", gateway=None)
    return dict(material_card_read(ctx, {"card": card_name, "session": session}).payload)


def _cards_read(root: Path, cards: list[str],
                session: str = "aaaaaaaa-1111-4111-8111-111111111111") -> dict[str, object]:
    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_cards_read

    ctx = OpContext(root=root, operation="material.cards.read", channel="operator",
                    invocation="query", gateway=None)
    return dict(material_cards_read(ctx, {
        "cards": cards, "session": session, "projection": "full",
    }).payload)


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_prepared_search_context_parity_spy_and_cache_disabled(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _search(world)
    # Per-section prepared files replace monolithic state.json.
    store = PreparedStateStore(world)
    state_files = [store.section_path("search_context")]
    assert state_files[0].is_file()
    assert not store.state_path.exists()
    assert oct(state_files[0].stat().st_mode & 0o777) == "0o600"
    assert state_files[0].parent.stat().st_mode & 0o077 == 0
    # Warm prepared request does not reload the repo, recompute claims/bindings,
    # or re-fingerprint the snapshot through _snapshot.
    monkeypatch.setattr("learning_os.store.loading.load_repo",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("load_repo")))
    monkeypatch.setattr("learning_os.store.materials.search_index.material_bindings_with_paths",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("bindings")))
    monkeypatch.setattr("learning_os.store.materials.search_index._registered_pdf_claims",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("claims")))
    monkeypatch.setattr("learning_os.store.materials.search_index.bibliography_index",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("bib")))
    monkeypatch.setattr("learning_os.app.handlers.materials._snapshot",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("snapshot")))
    from learning_os.store.materials import retrieval_state

    walks = []
    fingerprint = retrieval_state.canonical_fingerprint

    def counted_walk(root, **kwargs):
        walks.append(kwargs.get("visit"))
        return fingerprint(root, **kwargs)

    monkeypatch.setattr(retrieval_state, "canonical_fingerprint", counted_walk)
    warm = _search(world)
    assert warm == first
    assert len(walks) == 1 and callable(walks[0])
    # Cache-disabled parity with the exact same result and observations digest.
    monkeypatch.undo()
    monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    fresh = _search(world)
    assert fresh == first
    monkeypatch.delenv("LOS_NO_PREPARED_STATE")
    # Prepared state contains no private card/note prose and validates fingerprint.
    state_text = state_files[0].read_text(encoding="utf-8")
    assert "Restates the result" not in state_text
    assert "Chebyshev" not in state_text


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_material_only_scope_uses_prepared_context_with_parity(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _search(world)
    material = str(first["hits"][0]["material"])
    prepared_scoped = _search(world, material=material)
    assert prepared_scoped["hits"]
    assert all(hit["material"] == material for hit in prepared_scoped["hits"])
    # Warm scoped request must not reload the full repository.
    from learning_os.store.loading import count_repo_loads

    monkeypatch.setattr("learning_os.store.loading.load_repo",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("load_repo")))
    with count_repo_loads() as repo_loads:
        assert _search(world, material=material) == prepared_scoped
    assert repo_loads[0] == 0
    monkeypatch.undo()
    monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    fresh_scoped = _search(world, material=material)
    assert fresh_scoped == prepared_scoped
    monkeypatch.delenv("LOS_NO_PREPARED_STATE")
    # Material scope intersects a unit filter identically in both paths.
    units = sorted({
        str(binding.get("unit"))
        for hit in first["hits"] for binding in hit.get("bindings", [])
        if binding.get("unit")
    })
    if units:
        prepared_unit = _search(world, material=material, unit=units[0])
        assert all(hit["material"] == material for hit in prepared_unit["hits"])
        monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
        try:
            fresh_unit = _search(world, material=material, unit=units[0])
        finally:
            monkeypatch.delenv("LOS_NO_PREPARED_STATE")
        assert prepared_unit == fresh_unit
    # Source + material still combines the full source scope with the material.
    key = str(first["hits"][0].get("source_id") or "")
    if key:
        source_and_material = _search(world, material=material, source=key)
        monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
        try:
            fresh_both = _search(world, material=material, source=key)
        finally:
            monkeypatch.delenv("LOS_NO_PREPARED_STATE")
        assert source_and_material == fresh_both


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_prepared_search_invalidation_matrix(world: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _search(world)
    assert lookup_prepared_search_context(world).context is not None
    # Note content change does NOT invalidate PreparedSearchContext (algebraic narrowing).
    note = next((world / "knowledge" / "notes").rglob("*.md"))
    original_note = note.read_bytes()
    note.write_bytes(original_note + b"\nchanged\n")
    assert lookup_prepared_search_context(world).context is not None
    note.write_bytes(original_note)
    # Source registry edit invalidates the fingerprint.
    sources_file = world / "sources" / "sources.yaml"
    original_sources = sources_file.read_bytes()
    sources_file.write_bytes(original_sources + b"\n# changed\n")
    assert lookup_prepared_search_context(world).context is None
    sources_file.write_bytes(original_sources)
    _search(world)
    # Concept registry edit invalidates the fingerprint.
    concepts_file = world / "knowledge" / "concepts.yaml"
    original_concepts = concepts_file.read_bytes()
    concepts_file.write_bytes(original_concepts + b"\n# changed\n")
    assert lookup_prepared_search_context(world).context is None
    concepts_file.write_bytes(original_concepts)
    _search(world)
    # Model/encoder policy change.
    original_policy = retrieval_state.model_policy_fingerprint()
    monkeypatch.setattr(retrieval_state, "model_policy_fingerprint", lambda: "changed-policy")
    assert lookup_prepared_search_context(world).context is None
    monkeypatch.setattr(retrieval_state, "model_policy_fingerprint", lambda: original_policy)
    _search(world)
    # Schema/record-representation/builder version changes.
    original_rep = retrieval_state.RECORD_REPRESENTATION_VERSION
    monkeypatch.setattr(retrieval_state, "RECORD_REPRESENTATION_VERSION", original_rep + 1)
    assert lookup_prepared_search_context(world).context is None
    monkeypatch.setattr(retrieval_state, "RECORD_REPRESENTATION_VERSION", original_rep)
    _search(world)
    original_builder = retrieval_state.SEARCH_CONTEXT_BUILDER_VERSION
    monkeypatch.setattr(retrieval_state, "SEARCH_CONTEXT_BUILDER_VERSION", original_builder + 1)
    assert lookup_prepared_search_context(world).context is None
    monkeypatch.setattr(retrieval_state, "SEARCH_CONTEXT_BUILDER_VERSION", original_builder)
    _search(world)
    # Profile/authorization isolation.
    other_profile = lookup_prepared_search_context(world, profile="research")
    assert other_profile.context is None
    # Semantic generation stat change does NOT invalidate search_context.
    gen_dir = world / "generated" / "material-semantic"
    gen_dir.mkdir(parents=True, exist_ok=True)
    gen_file = gen_dir / "vec-e5small-614241f6-fixture.sqlite3"
    gen_file.write_bytes(b"generation")
    assert lookup_prepared_search_context(world).context is not None
    gen_file.unlink()
    # T4 link-index build change does NOT invalidate search_context.
    ref_path = world / "generated" / "material-search" / "references.sqlite3"
    con = sqlite3.connect(str(ref_path))
    con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', '1')")
    con.commit()
    con.close()
    assert lookup_prepared_search_context(world).context is not None


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_prepared_card_read_and_batch_parity_spy(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    handles = _save_cards(world)
    card_a, _entry_b, _session_b = handles
    cards = store_root(world) / "cards"
    handles_all = sorted({
        f"card-{path.parent.parent.name[:16]}-{path.parent.name}"
        for path in cards.rglob("v*.json")
        if path.parent.name.startswith("p")
    })
    assert len(handles_all) == 2
    first_single = _card_read(world, card_a)
    first_batch = _cards_read(world, handles_all)
    # Warm prepared path skips repo load, full settlement scan and full card index.
    monkeypatch.setattr("learning_os.store.loading.load_repo",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("load_repo")))
    monkeypatch.setattr(ReadingStore, "settlement_map",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("settlement_map")))
    monkeypatch.setattr(ReadingStore, "all_cards",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("all_cards")))
    monkeypatch.setattr(ReadingStore, "card_version_stored",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("stored")))
    warm_single = _card_read(world, card_a)
    warm_batch = _cards_read(world, handles_all)
    assert warm_single == first_single
    assert warm_batch == first_batch
    # Cache-disabled parity.
    monkeypatch.undo()
    monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    fresh_single = _card_read(world, card_a)
    fresh_batch = _cards_read(world, handles_all)
    assert fresh_single == first_single
    assert fresh_batch == first_batch
    monkeypatch.delenv("LOS_NO_PREPARED_STATE")
    # Prepared state is owner-only per-section and carries no paraphrase.
    prepared_files = list(
        (store_root(world) / "derived" / "prepared").rglob("section-reading_index.json")
    )
    assert prepared_files
    assert not list((store_root(world) / "derived" / "prepared").rglob("state.json"))
    payload = json.loads(prepared_files[0].read_text(encoding="utf-8"))
    reading_section = payload["envelope"]["data"]
    assert "Restates the result" not in json.dumps(reading_section)
    assert "first claim" not in json.dumps(reading_section)


def _counting_embedder() -> object:
    from learning_os.store.materials.semantic_index import HashEmbedder

    class CountingEmbedder:
        def __init__(self) -> None:
            self.inner = HashEmbedder()
            self.rows = 0

        def encode(self, text: str) -> tuple[list[int], list[tuple[int, int]]]:
            return self.inner.encode(text)

        def embed(self, texts: list[str]):
            self.rows += len(texts)
            return self.inner.embed(texts)

    return CountingEmbedder()


def test_incremental_private_records_only_reembed_changed_records(tmp_path: Path) -> None:
    root = tmp_path / "LearningOS" / "repository"
    shutil.copytree(Path(__file__).resolve().parents[1] / "system" / "schema",
                    root / "system" / "schema")
    (root / "knowledge" / "notes").mkdir(parents=True)
    (root / "knowledge" / "concepts.yaml").write_text("concepts: []\n", encoding="utf-8")
    (root / "sources").mkdir()
    (root / "sources" / "sources.yaml").write_text("sources: []\n", encoding="utf-8")
    (root / "knowledge" / "notes" / "note-demo.md").write_text(
        "---\nid: note-demo\ntitle: Demo\n---\n\n# Demo\n\nA note body.\n",
        encoding="utf-8")
    (root.parent / "reading-memory").mkdir(mode=0o700)
    handles = _save_cards(root)
    card_a, entry_b, session_b = handles
    store = ReadingStore(root)
    embedder1 = _counting_embedder()
    first = prepare_private_records(root, embedder1)
    assert first.embedded_rows == first.total_items > 0
    clear_embedding_cache()
    embedder2 = _counting_embedder()
    second = prepare_private_records(root, embedder2)
    assert second.embedded_rows == 0
    assert second.persistent_hits == second.total_items
    # Single-card revision: only the changed card's record sections re-embed,
    # while the old immutable version, the other card and the note stay cached.
    revised = store.save(session_b, entry_b, {
        "paraphrase": "A revised card paraphrase for pages two and three in plain words.",
        "kinds": ["statement"],
        "pointers": [{"page": 3, "kind": "statement", "label": "revised claim"}],
        "concepts": ["concept-variance"],
        "when_useful": "Revised trigger when a tail bound is needed.",
    }, now=dt.datetime(2026, 11, 13, 10, 0, tzinfo=dt.UTC))
    assert revised.card["version"] == 2
    revised_record = record_sections.card_record(revised.card)
    clear_embedding_cache()
    embedder_rev = _counting_embedder()
    after_revision = prepare_private_records(root, embedder_rev)
    assert after_revision.embedded_rows == len(revised_record.sections)
    assert any(key.endswith("#2") for key in after_revision.records)
    assert any(key.endswith("#1") for key in after_revision.records)
    # Add one new card range and check only the affected record embeds.
    session_d = "dddddddd-4444-4444-8444-444444444444"
    entries = store.admit(session_d, [Read(
        digest="3" * 64, material="source/book.pdf", start=8, end=8,
        text_sha256="c" * 64)])
    entry_d = entries.opened[0]["entry"]
    new_save = store.save(session_d, entry_d, {
        "paraphrase": "A fresh new card for page eight in plain words.",
        "kinds": ["statement"],
        "pointers": [{"page": 8, "kind": "statement", "label": "new claim"}],
        "concepts": [],
    })
    new_record = record_sections.card_record(new_save.card)
    affected_sections = len(new_record.sections)
    clear_embedding_cache()
    embedder3 = _counting_embedder()
    third = prepare_private_records(root, embedder3)
    assert third.embedded_rows == affected_sections
    assert third.total_items == after_revision.total_items + affected_sections
    # No-cache bypass computes all rows but never changes the persistent cache.
    from learning_os.store.materials.embedding_cache import open_private_cache

    cache, _diag = open_private_cache(root)
    assert cache is not None
    before_stats = cache.stats()
    clear_embedding_cache()
    embedder4 = _counting_embedder()
    no_cache = prepare_private_records(root, embedder4, no_cache=True)
    assert no_cache.embedded_rows == no_cache.total_items
    assert cache.stats() == before_stats
    # Removing a card version updates membership.
    version_file = (store_root(root) / "cards" / ("1" * 64) / "p2-3" / "v2.json")
    version_file.unlink()
    clear_embedding_cache()
    embedder5 = _counting_embedder()
    removed = prepare_private_records(root, embedder5)
    assert removed.embedded_rows == 0
    assert not any("#2" in key for key in removed.records)


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_lifecycle_marks_are_emitted_and_sum_consistently(world: Path) -> None:
    with lifecycle_timer() as cold:
        _search(world)
    cold_dict = cold.to_dict()
    phases = cold_dict["phases"]
    assert isinstance(phases, dict)
    assert "prepared_state_load" in phases
    assert "ranking/primary_retrieval" in phases
    assert "response_serialization" in phases
    assert sum(float(value) for value in phases.values()) <= float(
        cold_dict["total_wall"]) + 1.0
    with lifecycle_timer() as warm:
        _search(world)
    warm_dict = warm.to_dict()
    warm_phases = warm_dict["phases"]
    assert isinstance(warm_phases, dict)
    assert "prepared_state_load" in warm_phases
    assert "ranking/primary_retrieval" in warm_phases
    assert sum(float(value) for value in warm_phases.values()) <= float(
        warm_dict["total_wall"]) + 1.0


def test_metadata_capabilities_never_init_model_or_block_on_cold_init(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from learning_os.app.context import OpContext
    from learning_os.app.handlers.reads import capabilities
    from learning_os.store.materials import semantic_runtime

    def _no_model(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("capabilities/help initialized the embedding model")

    monkeypatch.setattr(semantic_runtime.OnnxE5Embedder, "__init__", _no_model)
    monkeypatch.setattr(semantic_runtime, "query_embedder", _no_model)
    started = time.perf_counter()
    ctx = OpContext(root=world, operation="capabilities.read", channel="operator",
                    invocation="query", gateway=None)
    result = capabilities(ctx, {"compact": True, "json": True})
    elapsed = time.perf_counter() - started
    assert elapsed < 0.5
    assert result.payload
    # A concurrent simulated cold initialization in another thread does not
    # block a metadata call.
    blocker = threading.Event()
    release = threading.Event()

    def cold_init() -> None:
        blocker.set()
        release.wait(timeout=2.0)

    thread = threading.Thread(target=cold_init)
    thread.start()
    assert blocker.wait(timeout=1.0)
    started = time.perf_counter()
    ctx2 = OpContext(root=world, operation="capabilities.read", channel="operator",
                     invocation="query", gateway=None)
    capabilities(ctx2, {"compact": True, "json": True})
    assert time.perf_counter() - started < 0.5
    release.set()
    thread.join(timeout=2.0)
    assert RUNTIME_ARCHITECTURE == "option-a-prepared-state"
    assert not (Path(__file__).resolve().parents[1] / "tools" / "learning_os"
                / "adapters" / "retrieval_service.py").exists()


def test_prepared_completeness_builder_shared_vocabulary() -> None:
    result = build_completeness(
        offset=0, limit=10, returned=10, has_more=True,
        total_hits=37, total_hits_known=True,
        coverage={"documents_indexed": 2, "documents_total": 2, "scope_complete": True},
    )
    assert result["scope"] == "bounded-window"
    assert result["continuation"]["next_offset"] == 10


# ----------------------------------------------------------- C03 corrections


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_prepared_reading_index_corrupt_payload_never_causes_false_absence(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    handles = _save_cards(world)
    card_a = handles[0]
    authoritative = _card_read(world, card_a)
    reading_file = next(
        (store_root(world) / "derived" / "prepared").rglob("section-reading_index.json")
    )
    concepts_file = next(
        (store_root(world) / "derived" / "prepared").rglob("section-concepts.json")
    )
    original_reading = json.loads(reading_file.read_text(encoding="utf-8"))
    original_concepts = json.loads(concepts_file.read_text(encoding="utf-8"))

    def write_reading(mutator) -> None:
        payload = json.loads(json.dumps(original_reading))
        mutator(payload)
        reading_file.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(reading_file, 0o600)

    def write_concepts(mutator) -> None:
        payload = json.loads(json.dumps(original_concepts))
        mutator(payload)
        concepts_file.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(concepts_file, 0o600)

    # Replacing the prepared card list with [] (valid JSON) must not cause a
    # false absence: the integrity binding rejects it and the handler rebuilds.
    write_reading(
        lambda p: p["envelope"]["data"].__setitem__("cards", [])
    )
    assert ReadingStore(world).card(card_a) is not None
    monkeypatch.setattr("learning_os.store.loading.load_repo",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("load_repo")))
    assert _card_read(world, card_a) == authoritative
    monkeypatch.undo()

    # Missing/non-list concept ids are rebuilt, never treated as empty knowledge.
    write_concepts(
        lambda p: p["envelope"]["data"].__setitem__("ids", "bad")
    )
    assert _card_read(world, card_a) == authoritative

    # Wrong envelope schema version / digest / unexpected keys are cache misses.
    for mutation in (
        lambda p: p["envelope"].__setitem__("schema_version", 99),
        lambda p: p["envelope"].__setitem__("data_digest", "0" * 64),
        lambda p: p["envelope"].__setitem__("extra", 1),
        lambda p: p["envelope"]["data"].__setitem__("schema", 2),
    ):
        write_reading(mutation)
        assert _card_read(world, card_a) == authoritative

    # A *validly enveloped* but stale/empty prepared payload (e.g. crafted via
    # the store API) still cannot create a false absence: the prepared miss is
    # checked against the authoritative store and the index is refreshed.
    store = ReadingStore(world)
    prepared_store = PreparedStateStore(world)
    fp = {
        "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
        "reading_store": card_membership_fingerprint(store.root),
    }
    empty_payload = {
        "schema": 1, "cards": [], "candidate_cards": [], "settlements": {},
    }
    prepared_store.put_section("reading_index", fp, empty_payload)
    assert _card_read(world, card_a) == authoritative
    # After the authoritative fallback the index was refreshed with the card.
    refreshed = prepared_store.get_section("reading_index", fp)
    assert refreshed is not None and refreshed["cards"]

    # Wrong record digest binding inside a valid entry triggers authoritative
    # fallback, not a wrong or missing card.
    payload = store.prepared_index_payload()
    payload["cards"][0]["record_sha256"] = "f" * 64
    try:
        prepared_store.put_section("reading_index", fp, payload)
        # Handler rejects the mismatch and resolves authoritatively.
        assert _card_read(world, card_a) == authoritative
    except Exception:
        raise


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_prepared_batch_read_corruption_and_ambiguity_parity(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save_cards(world)
    cards = store_root(world) / "cards"
    all_handles = sorted({
        f"card-{path.parent.parent.name[:16]}-{path.parent.name}"
        for path in cards.rglob("v*.json") if path.parent.name.startswith("p")
    })
    first_batch = _cards_read(world, all_handles)
    reading_file = next(
        (store_root(world) / "derived" / "prepared").rglob("section-reading_index.json")
    )
    payload = json.loads(reading_file.read_text(encoding="utf-8"))
    payload["envelope"]["data"]["cards"] = []
    reading_file.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(reading_file, 0o600)
    assert _cards_read(world, all_handles) == first_batch
    monkeypatch.undo()
    assert _cards_read(world, all_handles) == first_batch


def test_prepare_private_records_never_persists_private_prose(tmp_path: Path) -> None:
    root = tmp_path / "LearningOS" / "repository"
    shutil.copytree(Path(__file__).resolve().parents[1] / "system" / "schema",
                    root / "system" / "schema")
    (root / "knowledge" / "notes").mkdir(parents=True)
    (root / "knowledge" / "concepts.yaml").write_text("concepts: []\n", encoding="utf-8")
    (root / "sources").mkdir()
    (root / "sources" / "sources.yaml").write_text("sources: []\n", encoding="utf-8")
    note_marker = "NOTE_PROSE_MARKER_9b8a7c"
    (root / "knowledge" / "notes" / "note-demo.md").write_text(
        f"---\nid: note-demo\ntitle: Demo\n---\n\n# Demo\n\n{note_marker}\n",
        encoding="utf-8")
    (root.parent / "reading-memory").mkdir(mode=0o700)
    handles = _save_cards(root)
    card_a = handles[0]
    store = ReadingStore(root)
    # Add an enhanced claim-bearing card version with distinct prose markers.
    entry_b = handles[1]
    session_b = handles[2]
    markers = [
        "PRIVATE_PARAPHRASE_MARKER_1a2b3c",
        "PRIVATE_POINTER_MARKER_4d5e6f",
        "PRIVATE_WHEN_USEFUL_MARKER_7a8b9c",
        "PRIVATE_CLAIM_CONCLUSION_MARKER_0d1e2f",
    ]
    revised = store.save(session_b, entry_b, {
        "paraphrase": f"{markers[0]} a card paraphrase with enough characters.",
        "kinds": ["statement"],
        "pointers": [{"page": 3, "kind": "statement", "label": markers[1]}],
        "concepts": [],
        "when_useful": markers[2],
        "claims": [{
            "claim_id": "claim-secret", "note_id": "note-demo",
            "logical_direction": "a implies b", "conclusion": markers[3],
            "equation_sketch": "a = b", "objects": ["x"],
            "assumptions": ["y"], "quantifiers": "all",
        }],
    }, now=dt.datetime(2026, 11, 13, 10, 0, tzinfo=dt.UTC))
    assert revised.outcome == "saved"
    embedder = _counting_embedder()
    outcome = prepare_private_records(root, embedder)
    assert outcome.total_items > 0
    # Every vector reference is an actual 64-hex content-addressed key.
    for keys in outcome.vectors_by_record.values():
        for key in keys:
            assert len(key) == 64 and all(ch in "0123456789abcdef" for ch in key)
    derived = root.parent / "reading-memory" / "derived"
    files = [path for path in derived.rglob("*") if path.is_file()]
    assert files
    for path in files:
        data = path.read_bytes()
        for marker in [*markers, note_marker, "Restates the result"]:
            assert marker.encode() not in data, (path, marker)
            assert marker.encode() not in path.name.encode()
        assert path.stat().st_mode & 0o077 == 0
    records_section = PreparedStateStore(root).get_section(
        "records", outcome.section_fingerprint)
    assert records_section is not None
    assert "record_membership" in records_section
    assert "sections" not in json.dumps(records_section)
    # Canonical private records themselves are untouched.
    assert store.card(card_a) is not None


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_prepared_settlement_map_matches_canonical_setdefault(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save_cards(world)
    store = ReadingStore(world)
    settled = store.entries(settled=True)
    assert settled
    first = settled[0]
    duplicate = dict(first, entry="rd-ffffffffffffffff")
    original = ReadingStore.entries

    def duplicated_entries(self, *, session=None, settled=False):
        rows = original(self, session=session, settled=settled)
        if settled:
            return [duplicate, *rows]
        return rows

    monkeypatch.setattr(ReadingStore, "entries", duplicated_entries)
    canonical = store.settlement_map()
    payload = store.prepared_index_payload()
    prepared = payload["settlements"]
    # Same authoritative card/version key set as canonical settlement_map.
    assert set(prepared) == {f"{name}#{version}" for name, version in canonical}
    # setdefault keeps the first settled entry identically in both views.
    key = f"{first['settlement']['card']['card']}#{first['settlement']['card']['version']}"
    assert prepared[key] == "rd-ffffffffffffffff"


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_search_context_fingerprint_ignores_reading_store_churn(world: Path) -> None:
    from learning_os.store.materials.retrieval_state import (
        compute_fingerprint,
        search_context_fingerprint,
    )

    _search(world)
    before = search_context_fingerprint(world, profile="default")
    assert before is not None
    assert lookup_prepared_search_context(world).context is not None
    full_before = compute_fingerprint(world)
    # Session heartbeat and log churn in the private reading store never
    # invalidates the public prepared search context.
    sessions = store_root(world) / "sessions"
    log = store_root(world) / "log"
    sessions.mkdir(parents=True, exist_ok=True)
    log.mkdir(parents=True, exist_ok=True)
    (sessions / "bbbbbbbb-2222-4222-8222-222222222222.json").write_text(
        '{"record":"session"}', encoding="utf-8")
    (log / "bbbbbbbb-2222-4222-8222-222222222222.jsonl").write_text(
        '{"record":"log"}\n', encoding="utf-8")
    for path in (sessions / "bbbbbbbb-2222-4222-8222-222222222222.json",
                 log / "bbbbbbbb-2222-4222-8222-222222222222.jsonl"):
        os.chmod(path, 0o600)
    after = search_context_fingerprint(world, profile="default")
    assert after == before
    assert lookup_prepared_search_context(world).context is not None
    # The full private-store fingerprint still changes (other consumers keep it).
    full_after = compute_fingerprint(world)
    assert full_after.reading_store != full_before.reading_store
    assert full_after.digest != full_before.digest
    _search(world)


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_prepared_card_read_survives_session_and_log_churn(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    handles = _save_cards(world)
    card_a = handles[0]
    first = _card_read(world, card_a)
    sessions = store_root(world) / "sessions"
    log = store_root(world) / "log"
    sessions.mkdir(parents=True, exist_ok=True)
    log.mkdir(parents=True, exist_ok=True)
    session_file = sessions / "bbbbbbbb-2222-4222-8222-222222222222.json"
    log_file = log / "bbbbbbbb-2222-4222-8222-222222222222.jsonl"
    session_file.write_text('{"record":"session"}', encoding="utf-8")
    log_file.write_text('{"record":"log"}\n', encoding="utf-8")
    os.chmod(session_file, 0o600)
    os.chmod(log_file, 0o600)
    monkeypatch.setattr(ReadingStore, "all_cards",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("all_cards")))
    monkeypatch.setattr(ReadingStore, "card_version_stored",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("stored")))
    monkeypatch.setattr(ReadingStore, "settlement_map",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("settlement_map")))
    assert _card_read(world, card_a) == first


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_material_search_session_json_uses_prepared_context(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = "aaaaaaaa-1111-4111-8111-111111111111"
    first = _search(world, session=session)
    assert "study" in first
    monkeypatch.setattr("learning_os.app.context.load_repo",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("load_repo")))
    monkeypatch.setattr("learning_os.app.handlers.materials._snapshot",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("snapshot")))
    warm = _search(world, session=session)
    assert warm == first
    monkeypatch.undo()
    monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    fresh = _search(world, session=session)
    assert fresh == first
    monkeypatch.delenv("LOS_NO_PREPARED_STATE")


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_material_search_actual_cli_path_collects_and_emits_lifecycle(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from learning_os.store.diagnostics import tracer

    captured: list[dict[str, object]] = []

    def capture(name, *, stage=None, status="ok", span_id=None, attrs=None, context=None):
        captured.append({"name": name, "stage": stage, "attrs": attrs or {}})

    monkeypatch.setattr(tracer, "emit_event", capture)
    _search(world)
    events = [e for e in captured if e["name"] == "retrieval.lifecycle"]
    assert events
    attrs = events[-1]["attrs"]
    assert isinstance(attrs, dict)
    assert "phase:prepared_state_load" in attrs
    assert "phase:ranking/primary_retrieval" in attrs
    assert "phase:response_serialization" in attrs
    assert "total_wall_ms" in attrs
    assert "missing_phases" in attrs
    # Only bounded phase names and numbers are emitted (no prose).
    for key, value in attrs.items():
        assert isinstance(key, str)
        if key.startswith("phase:"):
            assert isinstance(value, (int, float))


def test_prepare_private_records_warm_call_does_not_rewrite_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "LearningOS" / "repository"
    shutil.copytree(Path(__file__).resolve().parents[1] / "system" / "schema",
                    root / "system" / "schema")
    (root / "knowledge" / "notes").mkdir(parents=True)
    (root / "knowledge" / "concepts.yaml").write_text("concepts: []\n", encoding="utf-8")
    (root / "sources").mkdir()
    (root / "sources" / "sources.yaml").write_text("sources: []\n", encoding="utf-8")
    (root / "knowledge" / "notes" / "note-demo.md").write_text(
        "---\nid: note-demo\ntitle: Demo\n---\n\n# Demo\n\nA note body.\n",
        encoding="utf-8")
    (root.parent / "reading-memory").mkdir(mode=0o700)
    _save_cards(root)
    puts = {"count": 0}
    original = PreparedStateStore.put_section

    def counting(self, name, fingerprint, data, **kwargs):
        puts["count"] += 1
        return original(self, name, fingerprint, data, **kwargs)

    monkeypatch.setattr(PreparedStateStore, "put_section", counting)
    embedder = _counting_embedder()
    prepare_private_records(root, embedder)
    after_first = puts["count"]
    prepare_private_records(root, embedder)
    after_second = puts["count"]
    prepare_private_records(root, embedder)
    after_third = puts["count"]
    assert after_first >= 1
    assert after_third == after_second


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_t1_ranker_reuses_persistent_vectors_and_separates_public_private(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import numpy as np

    from learning_os.derive.search.t1_ranking import rank_records
    from learning_os.store.loading import load_repo
    from learning_os.store.materials import semantic_runtime
    from learning_os.store.materials.reading_cards import Read
    from learning_os.store.materials.search_index import open_index

    reader = open_index(world)
    docs = {sha: (doc.material, doc.pages_total) for sha, doc in reader.docs.items()}
    sha = next(iter(reader.docs))
    material = reader.docs[sha].material
    reader.close()
    session = "aaaaaaaa-1111-4111-8111-111111111111"
    store = ReadingStore(world)
    with store.locked():
        opened = store.admit(session, [Read(sha, material, 1, 1, "c" * 64)]).opened
        store.save(session, str(opened[0]["entry"]), {
            "paraphrase": "PRIVATE_MARKER_T1_CARD holds unique wording here.",
            "kinds": ["statement"],
            "pointers": [{"page": 1, "kind": "statement", "label": "marker"}],
            "concepts": [],
        })

    class FakeEmbedder:
        def __init__(self) -> None:
            self.rows = 0
            self.texts: list[str] = []

        def embed(self, texts, *, max_len=None):
            self.rows += len(texts)
            self.texts.extend(texts)
            out = []
            for text in texts:
                digest = hashlib.sha256(f"{max_len}:{text}".encode()).digest()
                data = (digest * (384 // len(digest) + 1))[:384]
                out.append(np.frombuffer(data, dtype=np.uint8).astype(np.float32) / 255.0)
            return np.stack(out)

    fake = FakeEmbedder()
    monkeypatch.setattr(semantic_runtime, "query_embedder", lambda _d: fake)
    semantic_runtime.clear_embedding_cache()
    repo = load_repo(world)
    first = rank_records(repo, docs, "Chebyshev", study=False, hybrid=True, limit=4)
    assert fake.rows > 0
    public_texts = list(fake.texts)
    assert all("PRIVATE_MARKER_T1_CARD" not in text for text in public_texts)
    passages_after_first = [t for t in fake.texts if t.startswith("passage: ")]
    queries_after_first = [t for t in fake.texts if t.startswith("query: ")]
    assert len(passages_after_first) > 0 and len(queries_after_first) == 1
    second = rank_records(repo, docs, "Chebyshev", study=False, hybrid=True, limit=4)
    # Record passages are reused with 0 re-embeds; query embedding expires across requests (P0-3).
    assert [t for t in fake.texts if t.startswith("passage: ")] == passages_after_first
    assert len([t for t in fake.texts if t.startswith("query: ")]) == 2
    assert [r.id for r in second.leads] == [r.id for r in first.leads]
    # Authorized study traffic adds private card vectors through the private path.
    semantic_runtime.clear_embedding_cache()
    rank_records(repo, docs, "Chebyshev", study=True, hybrid=True, limit=4)
    assert any("PRIVATE_MARKER_T1_CARD" in text for text in fake.texts)
    derived = store_root(world) / "derived"
    for derived_file in derived.rglob("*"):
        if derived_file.is_file():
            assert b"PRIVATE_MARKER_T1_CARD" not in derived_file.read_bytes()
    semantic_runtime.clear_embedding_cache()


def test_prepared_state_store_bounds_short_writes_and_partial_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import learning_os.store.materials.retrieval_state as rs

    core = tmp_path / "LearningOS" / "repository"
    core.mkdir(parents=True)
    (core / "knowledge").mkdir()
    (core / "knowledge" / "concepts.yaml").write_text("concepts: []\n", encoding="utf-8")
    (tmp_path / "LearningOS" / "reading-memory").mkdir(mode=0o700)
    monkeypatch.delenv("LOS_PREPARED_STATE_ROOT", raising=False)
    monkeypatch.delenv("LOS_NO_PREPARED_STATE", raising=False)
    store = rs.PreparedStateStore(core)
    concepts = {"ids": ["concept-demo"]}
    store.put_section("concepts", "fp", concepts)
    # Short-write loop writes the complete file even if os.write returns 1 byte.
    real_write = os.write
    calls = {"count": 0}

    def one_byte_write(fd, data):
        calls["count"] += 1
        chunk = bytes(data)[:1]
        return real_write(fd, chunk)

    monkeypatch.setattr(rs.os, "write", one_byte_write)
    store.put_section("concepts", "fp", concepts)
    assert calls["count"] > 1
    assert store.get_section("concepts", "fp") == concepts
    monkeypatch.setattr(rs.os, "write", real_write)
    # Partial/stale temp files are ignored and cleaned on the next write.
    stale_temp = store.partition / f".state.{os.getpid()}.123.tmp"
    stale_temp.write_text("{partial", encoding="utf-8")
    store.put_section("concepts", "fp", concepts)
    assert not stale_temp.exists()
    assert store.get_section("concepts", "fp") == concepts
    # Oversized state is refused on write and ignored on load.
    monkeypatch.setattr(rs, "MAX_PREPARED_STATE_BYTES", 1024)
    huge = {"ids": ["concept-" + "x" * 2000]}
    with pytest.raises(rs.PreparedStateError):
        store.put_section("concepts", "fp", huge)
    concepts_file = store.section_path("concepts")
    concepts_file.write_bytes(b"{" + b" " * 4096 + b"}")
    os.chmod(concepts_file, 0o600)
    assert store.load() is None
    monkeypatch.setattr(rs, "MAX_PREPARED_STATE_BYTES", 8 * 1024 * 1024)
    # Prose-bearing or malformed record payloads violate the contract.
    prose_payload = {
        "schema_version": 2,
        "record_membership": {
            "card:x": {
                "record_kind": "card", "record_id": "x", "version": 1,
                "content_digest": "a" * 64, "section_ids": ["paraphrase"],
                "fields": [], "material": None, "page": None,
                "source_digest": None, "text": "PRIVATE PROSE",
            }
        },
        "vector_keys": {}, "reused_records": [],
    }
    with pytest.raises(rs.PreparedStateError):
        store.put_section("records", "fp", prose_payload)
    with pytest.raises(rs.PreparedStateError):
        store.put_section("records", "fp", {
            "schema_version": 2,
            "record_membership": {},
            "vector_keys": {"card:x": ["not-a-key"]},
            "reused_records": [],
        })
    # Lock/section symlink or wrong mode is refused (never served).
    os.chmod(store.lock_path, 0o644)
    with pytest.raises(rs.PreparedStatePermissionError):
        with store.lock():
            pass
    os.chmod(store.lock_path, 0o600)
    store.put_section("concepts", "fp", concepts)
    os.chmod(concepts_file, 0o644)
    assert store.load() is None
    os.chmod(concepts_file, 0o600)


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_operational_search_leads_and_public_dependencies(world, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("public context read private history")

    monkeypatch.setattr(retrieval_state, "reading_store_fingerprint", forbidden)
    assert lookup_prepared_search_context(world).expected_fingerprint
    session = "aaaaaaaa-1111-4111-8111-111111111111"
    result = _search(world, session=session)
    assert "leads" in result
    assert _search(world, session=session, compact=True)["leads"] == result["leads"]


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_semantic_only_discovery_reaches_study_json(world, monkeypatch):
    import numpy as np

    from learning_os.store.contracts import json_schema
    from learning_os.store.materials import semantic_runtime
    from learning_os.store.materials.search_index import open_index

    reader = open_index(world)
    sha, doc = next((k, v) for k, v in reader.docs.items() if v.pages_total >= 8)
    reader.close()
    session = "aaaaaaaa-1111-4111-8111-111111111111"
    store = ReadingStore(world)
    with store.locked():
        for i in range(1, 9):
            opened = store.admit(session, [Read(sha, doc.material, i, i, "c" * 64)]).opened
            row = store.save(session, str(opened[0]["entry"]), {
                "paraphrase": "This is a neutral synthetic passage.",
                "kinds": ["statement"],
                "pointers": [{"page": i, "kind": "statement", "label": "marker"}],
                "concepts": [],
                "when_useful": "quasarneedle" if i == 8 else "neutral",
            })
        target = row.card["card"]

    class Encoder:
        def __init__(self):
            self.passages = 0

        def embed(self, texts, *, max_len=None):
            data = np.zeros((len(texts), 384), dtype=np.float32)
            for i, t in enumerate(texts):
                self.passages += t.startswith("passage:")
                data[i, int("quasarneedle" in t or t.startswith("query:"))] = 1
            return data

    registers = []
    original = json_schema.schema_registry

    def counted(path):
        registers.append(path)
        return original(path)

    monkeypatch.setattr(json_schema, "schema_registry", counted)
    encoder = Encoder()
    monkeypatch.setattr(semantic_runtime, "query_embedder", lambda _: encoder)
    result = _search(world, query="xenonparadox", session=session)
    assert result["lead_mode"] == "hybrid"
    assert result["leads"][0]["id"] == target
    assert result["leads"][0]["coverage_evidence"] is False
    assert result["leads"][0]["version"] == 1
    assert "quasarneedle" not in json.dumps(result)
    assert len(registers) <= 2
    assert encoder.passages >= 8
    encoder.passages = 0
    semantic_runtime.clear_embedding_cache()
    assert _search(world, query="xenonparadox", session=session, compact=True)["leads"] == result["leads"]
    assert encoder.passages == 0
    assert not _search(world, query="xenonparadox", session=session, mode="lexical")["leads"]
    assert all(r["origin"] != "private_card" for r in _search(world, query="xenonparadox")["leads"])
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    assert _search(world, query="xenonparadox", session=session)["leads"] == result["leads"]
    assert encoder.passages >= 8


def test_thousands_of_sections_restart_one_edit_and_delete(world: Path):
    from dataclasses import replace

    import numpy as np

    seed = record_sections.RecordDocument(
        record_kind="note", record_id="note-synthetic", version=None,
        content_digest="a" * 64, sections=(),
    )

    def build(i):
        key = f"note-synthetic-{i}"
        return replace(
            seed, record_id=key, content_digest=hashlib.sha256(key.encode()).hexdigest(),
            sections=(record_sections.RecordSection("body", "Section", key),),
        )

    records = {r.record_id: r for r in map(build, range(2049))}
    cold = prepare_private_records(world, _counting_embedder(), records=records)
    assert cold.embedded_rows == 2049
    clear_embedding_cache()
    warm = prepare_private_records(world, _counting_embedder(), records=records)
    assert warm.embedded_rows == 0 and warm.persistent_hits == 2049
    assert np.array_equal(warm.vectors, cold.vectors)
    first, second = list(records)[:2]
    records[first] = replace(build(3000), record_id=first)
    del records[second]
    clear_embedding_cache()
    changed = prepare_private_records(world, _counting_embedder(), records=records)
    assert changed.embedded_rows == 1 and changed.persistent_hits == 2047
    assert second not in changed.vectors_by_record
    assert changed.vectors_by_record[first] != cold.vectors_by_record[first]


def test_scope_and_current_binding_are_required_for_bound_notes(world):
    from types import SimpleNamespace

    from learning_os.derive.search.t1_ranking import build_canonical_records
    from learning_os.store.loading import load_repo

    repo = load_repo(world)
    digest = "f" * 64
    meta = {"material_analysis": {
        "recorded_source_digest": digest, "inspected_range": {"start": 2, "end": 4}
    }}
    repo.notes = {"note-test": SimpleNamespace(id="note-test", body="Text", meta=meta)}
    repo.unit_material_syntheses = {}
    for scoped in (True, False):
        assert not build_canonical_records(repo, {"c" * 64: ("other.pdf", 9)}, scoped=scoped)
        assert not build_canonical_records(repo, {digest: ("demo.pdf", 3)}, scoped=scoped)
        assert [r.id for r in build_canonical_records(
            repo, {digest: ("demo.pdf", 4)}, scoped=scoped
        )] == ["note-test"]
    meta["superseded_by"] = "note-new"
    assert not build_canonical_records(repo, {digest: ("demo.pdf", 4)})


def test_dossier_identity_is_distinct_from_owning_unit(world):
    from repo_builders import _sliced_route, _sliced_unit, _valid_dossier

    from learning_os.derive.search.t1_ranking import build_canonical_records
    from learning_os.store.loader import load_repo

    _sliced_unit(world, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    dossier = _valid_dossier(world, "route-demo-book", "lecture-01.pdf")
    repo = load_repo(world)
    repo.notes = {}
    repo.unit_material_syntheses = {dossier["id"]: dossier}
    material = "source-demo-book/lecture-01.pdf"
    file = world.parent / "materials" / material
    sha = hashlib.sha256(file.read_bytes()).hexdigest()
    docs = {sha: (material, 1)}
    rows = build_canonical_records(repo, docs, unit="unit-demo-l01", scoped=True)
    assert [row.id for row in rows] == ["dossier:material-synthesis-demo-l01"]
    assert not build_canonical_records(repo, docs, unit="unit-other", scoped=True)
    assert not build_canonical_records(repo, {}, source="source-demo-book", scoped=True)
    file.write_bytes(b"changed material")
    assert not build_canonical_records(repo, docs)


def test_warm_batch_uses_one_ranking_load_and_only_dossier_owners(world, monkeypatch):
    from repo_builders import _sliced_route, _sliced_unit, _valid_dossier

    from learning_os.derive.material_synthesis import synthesis_destination
    from learning_os.store import loading
    from learning_os.store.loading import curriculum

    _sliced_unit(world, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    dossier = _valid_dossier(world, "route-demo-book", "lecture-01.pdf")
    synthesis_destination(world, "unit-demo-l01").write_text(yaml.safe_dump(dossier), encoding="utf-8")
    _refresh_world(world)
    request = dict(query="expected value", mode="lexical", hypotheses=["weighted average"])
    _search(world, **request)
    assert lookup_prepared_search_context(world).context is not None

    with monkeypatch.context() as patch:
        patch.setattr(loading, "load_retrieval_records", lambda root, **kwargs: loading.load_repo(root))
        full = _search(world, **request)

    curriculum_reads = []
    real_yaml = curriculum._load_yaml

    def trace(file, *args):
        curriculum_reads.append(file)
        return real_yaml(file, *args)

    loads = []
    real_rank_load = loading.load_retrieval_records

    def trace_rank_load(*args, **kwargs):
        loads.append(kwargs.get("owner_inventory"))
        return real_rank_load(*args, **kwargs)

    monkeypatch.setattr(curriculum, "_load_yaml", trace)
    monkeypatch.setattr(loading, "load_retrieval_records", trace_rank_load)
    projected = _search(world, **request)
    assert projected == full
    assert len(loads) == 1 and loads[0] is not None
    assert {path.name for path in curriculum_reads} == {"module.yaml", "source-map.yaml", "unit.yaml",
                                                       "material-synthesis.yaml"}
    assert [path.parent.name for path in curriculum_reads if path.name == "unit.yaml"] == ["unit-demo-l01"]


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
@pytest.mark.parametrize("during_delivery", [False, True])
@pytest.mark.parametrize("pages_only", [False, True])
def test_prepared_route_tracks_logical_alias(
    world: Path, monkeypatch: pytest.MonkeyPatch, during_delivery: bool, pages_only: bool,
) -> None:
    from repo_builders import _sliced_route, _sliced_unit, write_minimal_pdf

    from learning_os.store.material_observations import LiveMaterialObservations

    _sliced_unit(world, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    materials = world.parent / "materials"
    other = materials / "other" / "lecture-01.pdf"
    other.parent.mkdir()
    write_minimal_pdf(other, ["Expected value is the mean of this other distribution."])
    _refresh_world(world)
    alias = materials / ".flat" / "source-demo-book"
    alias.parent.mkdir(exist_ok=True)
    # Retarget the second link, leaving the .flat entry itself untouched.
    alias.symlink_to("../links/current", target_is_directory=True)
    target = materials / "links" / "current"
    target.parent.mkdir()
    target.symlink_to("../source-demo-book", target_is_directory=True)
    request = dict(query="expected value", mode="lexical", unit="unit-demo-l01", pages_only=pages_only)

    def paths(result):
        return [hit["material"] for hit in result["hits"]]

    before = _search(world, **request)
    assert paths(before) == ["source-demo-book/lecture-01.pdf"]
    assert lookup_prepared_search_context(world).context is not None
    assert _search(world, **request) == before

    def retarget():
        target.unlink()
        target.symlink_to("../other", target_is_directory=True)

    validate = LiveMaterialObservations.validate
    checks = []

    def change_at_delivery(observations):
        if not checks:
            retarget()
        checks.append(validate(observations))
        return checks[-1]

    with monkeypatch.context() as change:
        if during_delivery:
            change.setattr(LiveMaterialObservations, "validate", change_at_delivery)
        else:
            retarget()
        warm = _search(world, **request)
    if during_delivery:
        assert checks == [False, True]
    with monkeypatch.context() as fresh:
        fresh.setenv("LOS_NO_PREPARED_STATE", "1")
        uncached = _search(world, **request)
    assert paths(uncached) == ["other/lecture-01.pdf"]
    assert paths(warm) == paths(uncached)
    assert warm == uncached
    assert lookup_prepared_search_context(world).context is not None
    assert _search(world, **request) == uncached
    assert before["observations_sha256"] != warm["observations_sha256"]


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_prepared_bibliography_renews_a_missing_registered_file(world: Path, monkeypatch) -> None:
    from repo_builders import write_minimal_pdf, write_yaml

    materials = world.parent / "materials"
    target = materials / "alternate" / "book.pdf"
    target.parent.mkdir()
    write_minimal_pdf(target, ["Riemannexample illustrates a measure."])
    _refresh_world(world)
    alias = materials / "shelf" / "missing.pdf"
    alias.parent.mkdir()
    registry = world / "sources/sources.yaml"
    sources = yaml.safe_load(registry.read_text())
    sources["sources"][0]["material"] = "material://shelf/missing.pdf"
    write_yaml(registry, sources)
    request = dict(query="Riemannexample", mode="lexical")
    before = _search(world, **request)
    assert lookup_prepared_search_context(world).context is not None
    alias.symlink_to("../alternate/book.pdf")
    assert lookup_prepared_search_context(world).context is None
    warm = _search(world, **request)
    monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    assert warm == _search(world, **request)
    assert warm["hits"][0]["bibliographic"]["source_ids"] == ["source-demo-book"]
    assert before["observations_sha256"] != warm["observations_sha256"]


def test_prepared_binding_entries_do_not_follow_cached_links(tmp_path, monkeypatch):
    from learning_os.store.material_observations import LiveMaterialObservations

    materials = tmp_path / "materials"
    materials.mkdir()
    link = materials / "alias"
    link.symlink_to("../other", target_is_directory=True)
    pins = LiveMaterialObservations(tmp_path / "repository")
    pins.observe_binding(materials / ".flat")
    pins.observe_binding(link)
    entries = pins.binding_entries()
    assert set(entries) == {".", ".flat", "alias"}
    assert pins.renew_bindings(entries)
    real_stat = pins._instance

    def inside(path):
        assert link not in path.parents
        assert path.is_relative_to(materials) and ".." not in path.parts
        return real_stat(path)

    monkeypatch.setattr(pins, "_instance", inside)
    for path in ("../other", "alias/book.pdf", "/absolute", "sub/../book.pdf"):
        assert not pins.renew_bindings({**entries, path: None})
    assert not pins.renew_bindings(None)


# ------------------------------------------------------- Stage 2 tests (2A/2B/2C)


def _deterministic_embedder():
    import numpy as np

    class DeterministicEmbedder:
        def __init__(self) -> None:
            self.rows = 0
            self.texts: list[str] = []

        def embed(self, texts, *, max_len=None):
            self.rows += len(texts)
            self.texts.extend(texts)
            out = []
            for text in texts:
                digest = hashlib.sha256(f"{max_len}:{text}".encode()).digest()
                data = (digest * (384 // len(digest) + 1))[:384]
                vec = np.frombuffer(data, dtype=np.uint8).astype(np.float32) / 255.0
                norm = float(np.linalg.norm(vec))
                out.append(vec / max(norm, 1e-12))
            return np.stack(out)

    return DeterministicEmbedder()


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_stage2a_shared_canonical_canary_non_interference_and_cross_partition_reuse(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Private canary non-interference + public->study cross-partition canonical reuse."""
    from learning_os.derive.search.t1_ranking import rank_records
    from learning_os.store.loading import load_repo
    from learning_os.store.materials import semantic_runtime
    from learning_os.store.materials.embedding_cache import (
        SharedCanonicalCache,
        embedding_key,
    )
    from learning_os.store.materials.search_index import open_index

    reader = open_index(world)
    docs = {sha: (doc.material, doc.pages_total) for sha, doc in reader.docs.items()}
    sha = next(iter(reader.docs))
    material = reader.docs[sha].material
    reader.close()

    # 1. Public search embeds canonical records into shared-canonical and NEVER creates private DB.
    fake_pub = _deterministic_embedder()
    monkeypatch.setattr(semantic_runtime, "query_embedder", lambda _d: fake_pub)
    semantic_runtime.clear_embedding_cache()
    repo = load_repo(world)
    pub_outcome = rank_records(repo, docs, "Chebyshev", study=False, hybrid=True, limit=4)
    assert fake_pub.rows > 0

    emb_root = store_root(world) / "derived" / "embeddings"
    shared_cache = SharedCanonicalCache(world)
    assert shared_cache.db_path.is_file()
    # Public search must NOT have created any non-shared private partition.
    non_shared_dbs = [
        p for p in emb_root.rglob("vectors*.sqlite3")
        if p != shared_cache.db_path
    ]
    assert non_shared_dbs == []

    def _dump_shared_rows() -> list[tuple[str, str, int, str, bytes]]:
        con = sqlite3.connect(f"file:{shared_cache.db_path}?mode=ro", uri=True)
        try:
            return list(
                con.execute(
                    "SELECT key, policy, dim, dtype, vector FROM vectors ORDER BY key"
                ).fetchall()
            )
        finally:
            con.close()

    rows_without_cards = _dump_shared_rows()
    assert len(rows_without_cards) > 0

    # 2. Plant private cards with unique canary prose AND session log, run confined study search.
    canary = "PRIVATE_CANARY_9f3c7e2b_NON_INTERFERENCE"
    session_id = "aaaaaaaa-1111-4111-8111-111111111111"
    store = ReadingStore(world)
    with store.locked():
        opened = store.admit(session_id, [Read(sha, material, 1, 1, "c" * 64)]).opened
        store.save(session_id, str(opened[0]["entry"]), {
            "paraphrase": f"{canary} paraphrase body text.",
            "kinds": ["statement"],
            "pointers": [{"page": 1, "kind": "statement", "label": f"{canary} pointer"}],
            "concepts": [],
            "when_useful": f"{canary} trigger field.",
        })
    sessions_dir = store_root(world) / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / f"{session_id}.json").write_text(
        json.dumps({"session": session_id, "note": canary}), encoding="utf-8",
    )

    monkeypatch.setenv("LOS_SESSION_ID", session_id)
    fake_study = _deterministic_embedder()
    monkeypatch.setattr(semantic_runtime, "query_embedder", lambda _d: fake_study)
    semantic_runtime.clear_embedding_cache()
    study_outcome = rank_records(repo, docs, "Chebyshev", study=True, hybrid=True, limit=4)
    assert study_outcome.dense_used

    # Only private card sections + 1 query were embedded (100% canonical reuse!).
    passage_texts = [t for t in fake_study.texts if t.startswith("passage: ")]
    assert len(passage_texts) == 3  # paraphrase + pointers + when_useful
    assert all(canary in t for t in passage_texts)

    # Exact bit-for-bit non-interference on shared-canonical!
    rows_with_cards = _dump_shared_rows()
    assert rows_with_cards == rows_without_cards
    shared_keys = {row[0] for row in rows_with_cards}
    assert canary.encode("utf-8") not in shared_cache.db_path.read_bytes()

    # Zero keys in shared-canonical match any private card text digest.
    from dataclasses import replace as _replace

    from learning_os.store.materials.embedding_cache import default_identity

    doc_id = _replace(default_identity(), max_tokens=320)
    for t in passage_texts:
        for fake_kind in ("card", "note"):
            k = embedding_key(
                doc_id, field=f"record:{fake_kind}:body",
                record_digest=hashlib.sha256(t.encode()).hexdigest(),
                chunk="part:0", text=t,
            )
            assert k not in shared_keys

    # Also verify exact parity with LOS_NO_CACHE=1.
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    semantic_runtime.clear_embedding_cache()
    cold_pub = rank_records(repo, docs, "Chebyshev", study=False, hybrid=True, limit=4)
    cold_study = rank_records(repo, docs, "Chebyshev", study=True, hybrid=True, limit=4)
    assert cold_pub.leads == pub_outcome.leads
    assert cold_study.leads == study_outcome.leads
    semantic_runtime.clear_embedding_cache()


def test_stage2a_forged_provenance_rejected_fail_closed(tmp_path: Path) -> None:
    """SharedCanonicalCache refuses missing, private, symlink, card, or unauthorized inputs."""
    from learning_os.store.materials.embedding_cache import (
        CanonicalEmbeddingItem,
        CanonicalInputProvenance,
        EmbeddingCachePermissionError,
        EmbeddingItem,
        ProvenanceFile,
        SharedCanonicalCache,
        embed_canonical_items,
    )

    core = tmp_path / "LearningOS" / "repository"
    notes_dir = core / "knowledge" / "notes"
    notes_dir.mkdir(parents=True)
    note_file = notes_dir / "note-ok.md"
    note_file.write_text("# OK\nBody\n", encoding="utf-8")
    note_sha = hashlib.sha256(note_file.read_bytes()).hexdigest()

    rm = tmp_path / "LearningOS" / "reading-memory"
    rm.mkdir(mode=0o700)
    private_card = rm / "cards" / ("a" * 64) / "p1-1" / "v1.json"
    private_card.parent.mkdir(parents=True)
    private_card.write_text('{"card":"secret"}', encoding="utf-8")
    priv_sha = hashlib.sha256(private_card.read_bytes()).hexdigest()

    symlink_escape = notes_dir / "evil-link.md"
    symlink_escape.symlink_to(private_card)

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("outside", encoding="utf-8")
    outside_sha = hashlib.sha256(outside_file.read_bytes()).hexdigest()

    cache = SharedCanonicalCache(core)
    embedder = _deterministic_embedder()
    valid_item = EmbeddingItem(
        text="passage: ok", field="record:note:body",
        record_digest="a" * 64, chunk="part:0",
    )

    # Unauthorized scope rejected immediately.
    with pytest.raises(EmbeddingCachePermissionError):
        SharedCanonicalCache(core, authorization="untrusted-scope")

    bad_provenances: list[object] = [
        None,
        # Points inside reading-memory
        CanonicalInputProvenance(
            core_root=str(core.resolve()), record_kind="note", record_id="note-ok",
            version=None, files=(ProvenanceFile(str(private_card.resolve()), priv_sha),),
        ),
        # Symlink inside core_root pointing to reading-memory
        CanonicalInputProvenance(
            core_root=str(core.resolve()), record_kind="note", record_id="note-ok",
            version=None, files=(ProvenanceFile(str(symlink_escape), priv_sha),),
        ),
        # File outside canonical roots
        CanonicalInputProvenance(
            core_root=str(core.resolve()), record_kind="note", record_id="note-ok",
            version=None, files=(ProvenanceFile(str(outside_file.resolve()), outside_sha),),
        ),
        # Private card handle forged as record_kind="note"
        CanonicalInputProvenance(
            core_root=str(core.resolve()), record_kind="note",
            record_id=f"card-{'a' * 16}-p1-1",
            version=None, files=(ProvenanceFile(str(note_file.resolve()), note_sha),),
        ),
        # record_kind="card"
        CanonicalInputProvenance(
            core_root=str(core.resolve()), record_kind="card", record_id="note-ok",
            version=None, files=(ProvenanceFile(str(note_file.resolve()), note_sha),),
        ),
        # Non-None version
        CanonicalInputProvenance(
            core_root=str(core.resolve()), record_kind="note", record_id="note-ok",
            version=1, files=(ProvenanceFile(str(note_file.resolve()), note_sha),),
        ),
        # Empty files
        CanonicalInputProvenance(
            core_root=str(core.resolve()), record_kind="note", record_id="note-ok",
            version=None, files=(),
        ),
        # Concept provenance outside knowledge/concepts*
        CanonicalInputProvenance(
            core_root=str(core.resolve()), record_kind="note", record_id="note-ok",
            version=None,
            files=(ProvenanceFile(str(note_file.resolve()), note_sha),),
            concept_files=(ProvenanceFile(str(note_file.resolve()), note_sha),),
        ),
    ]
    for bad in bad_provenances:
        with pytest.raises(EmbeddingCachePermissionError):
            embed_canonical_items(
                embedder,
                [CanonicalEmbeddingItem(item=valid_item, provenance=bad)],  # type: ignore[arg-type]
                core_root=core,
                persistent_cache=cache,
            )

    # Card field name rejected even with valid file provenance.
    good_prov = CanonicalInputProvenance(
        core_root=str(core.resolve()), record_kind="note", record_id="note-ok",
        version=None, files=(ProvenanceFile(str(note_file.resolve()), note_sha),),
    )
    card_field_item = EmbeddingItem(
        text="passage: ok", field="record:card:body",
        record_digest="a" * 64, chunk="part:0",
    )
    with pytest.raises(EmbeddingCachePermissionError):
        embed_canonical_items(
            embedder,
            [CanonicalEmbeddingItem(item=card_field_item, provenance=good_prov)],
            core_root=core,
            persistent_cache=cache,
        )

    # P0-1 negative control A: valid canonical path with fabricated SHA-256 MUST fail closed.
    forged_sha_prov = CanonicalInputProvenance(
        core_root=str(core.resolve()), record_kind="note", record_id="note-ok",
        version=None, files=(ProvenanceFile(str(note_file.resolve()), "b" * 64),),
    )
    real_note_doc = record_sections.note_record("note-ok", title="note-ok", body="# OK\nBody\n")
    real_sec = real_note_doc.sections[0]
    derived_item = EmbeddingItem(
        text="passage: " + real_sec.text,
        field=f"record:note:{real_sec.kind}",
        record_digest=real_sec.section_digest,
        chunk="part:0",
    )
    with pytest.raises(EmbeddingCachePermissionError, match="SHA-256 mismatch"):
        cache.verify_items([CanonicalEmbeddingItem(item=derived_item, provenance=forged_sha_prov)])
    with pytest.raises(EmbeddingCachePermissionError, match="SHA-256 mismatch"):
        embed_canonical_items(
            embedder,
            [CanonicalEmbeddingItem(item=derived_item, provenance=forged_sha_prov)],
            core_root=core,
            persistent_cache=cache,
        )

    # P0-1 negative control B: genuine canonical file digest with unrelated/private text MUST fail closed.
    unrelated_item = EmbeddingItem(
        text="passage: PRIVATE_UNRELATED_SECRET_PROSE",
        field="record:note:body",
        record_digest=record_sections.RecordSection("s0", "OK", "PRIVATE_UNRELATED_SECRET_PROSE").section_digest,
        chunk="part:0",
    )
    with pytest.raises(EmbeddingCachePermissionError, match="does not match verified derivation"):
        cache.verify_items([CanonicalEmbeddingItem(item=unrelated_item, provenance=good_prov)])
    with pytest.raises(EmbeddingCachePermissionError, match="does not match verified derivation"):
        embed_canonical_items(
            embedder,
            [CanonicalEmbeddingItem(item=unrelated_item, provenance=good_prov)],
            core_root=core,
            persistent_cache=cache,
        )

    # P0-1 negative control C: direct SharedCanonicalCache.put_many() & embed_items() bypass MUST fail closed.
    import numpy as np

    from learning_os.store.materials.embedding_cache import default_identity, embed_items

    with pytest.raises(EmbeddingCachePermissionError, match="put_many"):
        cache.put_many(
            {"c" * 64: np.zeros(384, dtype=np.float32)},
            policy=default_identity().policy_digest(),
        )
    with pytest.raises(EmbeddingCachePermissionError, match="SharedCanonicalCache"):
        embed_items(embedder, [unrelated_item], persistent_cache=cache)

    # Positive control: genuinely derived section from note-ok.md succeeds.
    ok_outcome = embed_canonical_items(
        embedder,
        [CanonicalEmbeddingItem(item=derived_item, provenance=good_prov)],
        core_root=core,
        persistent_cache=cache,
    )
    assert ok_outcome.embedded_rows == 1


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_stage2b_section_granular_reembed_counts_and_cold_parity(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Section-granular keys eliminate 3x-15x amplification with 100% cold parity."""
    import numpy as np

    from learning_os.derive.search.t1_ranking import (
        _record_documents,
        build_canonical_records,
    )
    from learning_os.store.loading import load_repo
    from learning_os.store.materials.retrieval_state import (
        prepare_canonical_records,
        prepare_private_card_records,
    )
    from learning_os.store.materials.search_index import open_index

    # Add a 14-heading (15-section with header) note referencing concept-variance.
    notes_dir = world / "knowledge" / "notes"
    filler = (
        "Detailed mathematical exposition covering probability spaces, measurable "
        "functions, finite second moments, tail probabilities, and Chebyshev bounds "
        "with concrete numerical examples and explicit domain conditions. "
    )
    section_blocks = [
        f"## Section {i}\n\nUnique paragraph content for section number {i}. {filler}\n"
        for i in range(1, 15)
    ]
    big_note = notes_dir / "note-fifteen.md"
    big_note.write_text(
        "---\nid: note-fifteen\ntitle: Fifteen Section Note\nconcepts:\n  - concept-variance\n---\n\n"
        + "\n".join(section_blocks),
        encoding="utf-8",
    )

    reader = open_index(world)
    docs = {sha: (doc.material, doc.pages_total) for sha, doc in reader.docs.items()}
    reader.close()

    def _run_canonical(embedder, *, no_cache: bool = False):
        repo = load_repo(world)
        recs = build_canonical_records(repo, docs)
        doc_map = _record_documents(recs)
        provs = {r.id: r.provenance for r in recs}
        assert all(p is not None for p in provs.values())
        return prepare_canonical_records(
            world, embedder, records=doc_map, provenances=provs,  # type: ignore[arg-type]
            text_prefix="passage: ", no_cache=no_cache,
        )

    # Cold populate.
    clear_embedding_cache()
    cold = _run_canonical(_deterministic_embedder())
    assert cold.embedded_rows == cold.total_items > 15
    assert len(cold.records["note-fifteen"].sections) == 15

    # 1. Edit 1 body section of 15-section note -> ONLY 1 re-embed!
    edited_blocks = list(section_blocks)
    edited_blocks[6] = (
        f"## Section 7\n\nEdited sentence inside section seven only. {filler}\n"
    )
    big_note.write_text(
        "---\nid: note-fifteen\ntitle: Fifteen Section Note\nconcepts:\n  - concept-variance\n---\n\n"
        + "\n".join(edited_blocks),
        encoding="utf-8",
    )
    clear_embedding_cache()
    after_edit = _run_canonical(_deterministic_embedder())
    assert after_edit.embedded_rows == 1
    cold_edit = _run_canonical(_deterministic_embedder(), no_cache=True)
    assert np.array_equal(after_edit.vectors, cold_edit.vectors)

    # 2. Prepend a new section to 15-section note -> ONLY 1 re-embed (no positional cascade!).
    prepended_blocks = [
        f"## Section 0\n\nBrand new prepended opening section. {filler}\n",
        *edited_blocks,
    ]
    big_note.write_text(
        "---\nid: note-fifteen\ntitle: Fifteen Section Note\nconcepts:\n  - concept-variance\n---\n\n"
        + "\n".join(prepended_blocks),
        encoding="utf-8",
    )
    clear_embedding_cache()
    after_prepend = _run_canonical(_deterministic_embedder())
    assert after_prepend.embedded_rows == 1
    cold_prepend = _run_canonical(_deterministic_embedder(), no_cache=True)
    assert np.array_equal(after_prepend.vectors, cold_prepend.vectors)

    # 3. Concept alias edit -> 0 re-embeds; concept label edit -> ONLY header sections!
    concepts_path = world / "knowledge" / "concepts.yaml"
    concepts_doc = yaml.safe_load(concepts_path.read_text(encoding="utf-8"))
    for c in concepts_doc.get("concepts", []):
        if c.get("id") == "concept-variance":
            c.setdefault("aliases", []).append("Varianz-Secondary-Alias")
    concepts_path.write_text(yaml.safe_dump(concepts_doc, sort_keys=False), encoding="utf-8")
    clear_embedding_cache()
    after_alias = _run_canonical(_deterministic_embedder())
    assert after_alias.embedded_rows == 0

    for c in concepts_doc.get("concepts", []):
        if c.get("id") == "concept-variance":
            c["label"] = "Variance Renamed Label"
    concepts_path.write_text(yaml.safe_dump(concepts_doc, sort_keys=False), encoding="utf-8")
    clear_embedding_cache()
    after_label = _run_canonical(_deterministic_embedder())
    repo_now = load_repo(world)
    referencing = [
        r for r in build_canonical_records(repo_now, docs)
        if "concept-variance" in r.concepts
    ]
    # Exactly 1 header section per referencing note, never all body sections!
    assert after_label.embedded_rows == len(referencing)
    assert after_label.embedded_rows < sum(len(r.sections) for r in referencing)
    cold_label = _run_canonical(_deterministic_embedder(), no_cache=True)
    assert np.array_equal(after_label.vectors, cold_label.vectors)

    # 4. Private card revision editing ONLY paraphrase -> 1 re-embed (pointers & trigger cached!).
    handles = _save_cards(world)
    _card_a, entry_b, session_b = handles
    store = ReadingStore(world)
    v1_cards = {
        f"card:{r['card']}": record_sections.card_record(r)
        for r in store.all_cards()
    }
    clear_embedding_cache()
    first_cards = prepare_private_card_records(
        world, _deterministic_embedder(), records=v1_cards, text_prefix="passage: ",
    )
    assert first_cards.embedded_rows == first_cards.total_items
    store.save(session_b, entry_b, {
        "paraphrase": "Revised paraphrase ONLY while pointers and trigger stay identical.",
        "kinds": ["statement"],
        "pointers": [{"page": 2, "kind": "statement", "label": "first claim"}],
        "concepts": ["concept-variance"],
        "when_useful": "Use when a tail bound is needed from variance.",
    }, now=dt.datetime(2026, 11, 14, 10, 0, tzinfo=dt.UTC))
    v2_cards = {
        f"card:{r['card']}": record_sections.card_record(r)
        for r in store.all_cards()
    }
    clear_embedding_cache()
    revised_cards = prepare_private_card_records(
        world, _deterministic_embedder(), records=v2_cards, text_prefix="passage: ",
    )
    assert revised_cards.embedded_rows == 1
    cold_cards = prepare_private_card_records(
        world, _deterministic_embedder(), records=v2_cards, text_prefix="passage: ", no_cache=True,
    )
    assert np.array_equal(revised_cards.vectors, cold_cards.vectors)


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_stage2c_algebraic_search_context_mutations_and_file_open_audit(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every true dependency (including absent roots & .flat) invalidates; non-deps do not."""
    from repo_builders import _sliced_route, _sliced_unit, _valid_dossier

    from learning_os.derive.material_synthesis import synthesis_destination
    from learning_os.store.loading import load_retrieval_pages
    from learning_os.store.materials.retrieval_state import (
        build_search_context_data,
        search_context_inputs_fingerprint,
    )
    from learning_os.store.materials.search_index import open_index

    _sliced_unit(world, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    dossier_path = synthesis_destination(world, "unit-demo-l01")
    dossier_path.write_text(
        yaml.safe_dump(_valid_dossier(world, "route-demo-book", "lecture-01.pdf")),
        encoding="utf-8",
    )
    _refresh_world(world)
    _search(world)
    assert lookup_prepared_search_context(world).context is not None
    fp_base = search_context_inputs_fingerprint(world)
    assert fp_base is not None

    # Non-dependency: editing approved dossier material-synthesis.yaml keeps sc_hit=True!
    orig_dossier = dossier_path.read_bytes()
    dossier_path.write_bytes(orig_dossier + b"\n# dossier comment\n")
    assert search_context_inputs_fingerprint(world) == fp_base
    assert lookup_prepared_search_context(world).context is not None
    dossier_path.write_bytes(orig_dossier)

    # Dependency 1: creating a previously absent partitioned concept dir & file invalidates!
    concepts_dir = world / "knowledge" / "concepts"
    assert not concepts_dir.exists()
    concepts_dir.mkdir()
    fp_empty_dir = search_context_inputs_fingerprint(world)
    assert fp_empty_dir != fp_base
    extra_concept = concepts_dir / "extra.yaml"
    extra_concept.write_text("concepts: []\n", encoding="utf-8")
    fp_with_file = search_context_inputs_fingerprint(world)
    assert fp_with_file != fp_empty_dir
    assert lookup_prepared_search_context(world).context is None
    shutil.rmtree(concepts_dir)
    assert search_context_inputs_fingerprint(world) == fp_base

    # Dependency 2: creating a previously absent conditional curriculum root invalidates!
    for cond_rel in ("curriculum/units", "curriculum/study-maps"):
        cond_dir = world / cond_rel
        assert not cond_dir.exists()
        cond_dir.mkdir(parents=True)
        assert search_context_inputs_fingerprint(world) != fp_base
        assert lookup_prepared_search_context(world).context is None
        cond_dir.rmdir()
        assert search_context_inputs_fingerprint(world) == fp_base

    # Dependency 3: editing curriculum module/source-map/unit/study-map invalidates!
    study_map = dossier_path.parent / "study-map.yaml"
    orig_study_map = study_map.read_bytes() if study_map.exists() else None
    study_map.write_text("id: sm-temp\nstages: []\n", encoding="utf-8")
    assert search_context_inputs_fingerprint(world) != fp_base
    assert lookup_prepared_search_context(world).context is None
    if orig_study_map is not None:
        study_map.write_bytes(orig_study_map)
    else:
        study_map.unlink()
    assert search_context_inputs_fingerprint(world) == fp_base

    # Dependency 4: creating a previously absent sources/registry file invalidates!
    reg_dir = world / "sources" / "registry"
    reg_dir.mkdir(exist_ok=True)
    extra_src = reg_dir / "extra.yaml"
    extra_src.write_text("sources: []\n", encoding="utf-8")
    assert search_context_inputs_fingerprint(world) != fp_base
    extra_src.unlink()
    reg_dir.rmdir()
    assert search_context_inputs_fingerprint(world) == fp_base

    # Dependency 5: runtime filesystem audit via sys.addaudithook (not builtins.open alone)
    # during load_retrieval_pages + build_search_context_data.
    import sys

    accessed_in_core: dict[str, set[str]] = {}
    resolved_core = world.resolve()
    audit_active = [True]
    watched_events = {
        "open",
        "os.scandir",
        "os.listdir",
        "os.stat",
        "os.lstat",
        "os.readlink",
        "sqlite3.connect",
    }

    def _audit_hook(event: str, args: tuple[object, ...]) -> None:
        if not audit_active[0] or event not in watched_events or not args:
            return
        raw_target = args[0]
        if isinstance(raw_target, bytes):
            try:
                raw_target = raw_target.decode("utf-8", errors="ignore")
            except Exception:
                return
        if not isinstance(raw_target, (str, os.PathLike)):
            return
        target_str = os.fspath(raw_target)
        if isinstance(target_str, str) and target_str.startswith("file:"):
            target_str = target_str.removeprefix("file:").split("?", 1)[0]
        try:
            p = Path(target_str).resolve()
            if p.is_relative_to(resolved_core):
                rel = p.relative_to(resolved_core).as_posix()
                accessed_in_core.setdefault(event, set()).add(rel)
        except (TypeError, OSError, ValueError):
            pass

    from learning_os.store import digests

    digests.clear()
    reader = open_index(world)
    sys.addaudithook(_audit_hook)
    try:
        repo_pages = load_retrieval_pages(world)
        build_search_context_data(repo_pages, reader)
    finally:
        audit_active[0] = False
        reader.close()

    allowed_open_prefixes = (
        "knowledge/concepts.yaml",
        "knowledge/concepts/",
        "sources/",
        "curriculum/modules/",
        "curriculum/units/",
        "curriculum/study-maps/",
        "generated/",
    )
    allowed_dir_nav = {".", "knowledge", "curriculum", "sources", "generated", "tools"}
    unmodeled_opened: list[str] = []
    for rel in sorted(accessed_in_core.get("open", set()) | accessed_in_core.get("sqlite3.connect", set())):
        if rel.startswith("tools/"):
            continue
        if not any(rel == pref or rel.startswith(pref) for pref in allowed_open_prefixes):
            unmodeled_opened.append(rel)
    assert unmodeled_opened == [], (
        f"unmodeled core files opened during search_context build: {unmodeled_opened}"
    )
    unmodeled_listed: list[str] = []
    for ev in ("os.scandir", "os.listdir"):
        for rel in sorted(accessed_in_core.get(ev, set())):
            if rel in allowed_dir_nav or rel.startswith("tools/"):
                continue
            if not any(
                rel == pref.rstrip("/") or rel.startswith(pref)
                for pref in allowed_open_prefixes
            ):
                unmodeled_listed.append(f"{ev}:{rel}")
    assert unmodeled_listed == [], (
        f"unmodeled core directories scanned during search_context build: {unmodeled_listed}"
    )


def test_stage2c_prepared_section_i4_expected_parent_digest_cas(tmp_path: Path) -> None:
    """P1-4 (I4): concurrent put_section with stale expected_parent_digest transitions Staged->Discarded."""
    core = tmp_path / "LearningOS" / "repository"
    core.mkdir(parents=True)
    (tmp_path / "LearningOS" / "reading-memory").mkdir(mode=0o700)
    store = PreparedStateStore(core)

    # Initial publish expects parent_digest=None -> succeeds.
    assert store.put_section("concepts", "fp-1", {"ids": ["c-1"]}, expected_parent_digest=None) is True
    data1, digest1 = store.get_section_with_digest("concepts", "fp-1")
    assert data1 == {"ids": ["c-1"]} and isinstance(digest1, str)

    # Writer B observes digest1 and advances section to digest2 -> succeeds.
    assert store.put_section("concepts", "fp-2", {"ids": ["c-1", "c-2"]}, expected_parent_digest=digest1) is True
    data2, digest2 = store.get_section_with_digest("concepts", "fp-2")
    assert data2 == {"ids": ["c-1", "c-2"]} and digest2 != digest1

    # Writer A (stale, still holding digest1) tries to publish -> Staged->Discarded (returns False)
    # and MUST NOT clobber Writer B's committed digest2!
    assert store.put_section("concepts", "fp-stale", {"ids": ["c-stale"]}, expected_parent_digest=digest1) is False
    assert store.get_section("concepts", "fp-2") == {"ids": ["c-1", "c-2"]}
    assert store.get_section("concepts", "fp-stale") is None


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_stage2c_source_filter_uses_prepared_context_with_exact_parity(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--source uses PreparedSearchContext (0 load_repo) with byte-for-byte parity."""
    from learning_os.store.loading import count_repo_loads

    # Point source-demo-book at its folder so --source matches Chebyshev hits too,
    # and verify exact parity for BOTH matching and non-matching --source queries.
    sources_path = world / "sources" / "sources.yaml"
    sources_doc = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    sources_doc["sources"][0]["material"] = "material://source-demo-book"
    sources_path.write_text(yaml.safe_dump(sources_doc, sort_keys=False), encoding="utf-8")

    target_source = "source-demo-book"
    first = _search(world, source=target_source, pages_only=True)
    assert first["status"] == "ok"
    assert first["hits"]
    assert first["scope"]["source_id"] == target_source
    assert first["scope"]["state"] == "indexed"

    # Warm --source hits prepared context without calling load_repo.
    monkeypatch.setattr(
        "learning_os.store.loading.load_repo",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("load_repo")),
    )
    with count_repo_loads() as loads:
        warm = _search(world, source=target_source, pages_only=True)
    assert loads[0] == 0
    assert warm == first

    # Exact parity against LOS_NO_PREPARED_STATE=1 for both --json and --text.
    monkeypatch.undo()
    monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    uncached = _search(world, source=target_source, pages_only=True)
    assert uncached == first

    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_search

    def _text_source(no_prepared: bool) -> dict[str, object]:
        if no_prepared:
            monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
        else:
            monkeypatch.delenv("LOS_NO_PREPARED_STATE", raising=False)
        ctx = OpContext(root=world, operation="material.search", channel="operator",
                        invocation="query", gateway=None)
        res = material_search(ctx, {
            "query": "Chebyshev", "limit": 5, "source": target_source,
            "reply": "text", "pages_only": True,
        })
        return dict(res.text_view or {})

    assert _text_source(False) == _text_source(True)


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_stage2c_discovery_and_memory_explore_split_zero_thrashing(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alternating study discovery and --explore memory causes 0 section rewrites."""
    from learning_os.derive.search.t1_ranking import rank_records
    from learning_os.store.loading import load_repo
    from learning_os.store.materials import semantic_runtime
    from learning_os.store.materials.search_index import open_index

    reader = open_index(world)
    docs = {sha: (doc.material, doc.pages_total) for sha, doc in reader.docs.items()}
    sha = next(iter(reader.docs))
    material = reader.docs[sha].material
    reader.close()

    session_id = "aaaaaaaa-1111-4111-8111-111111111111"
    store = ReadingStore(world)
    with store.locked():
        opened = store.admit(session_id, [Read(sha, material, 1, 1, "c" * 64)]).opened
        store.save(session_id, str(opened[0]["entry"]), {
            "paraphrase": "Chebyshev variance bound card paraphrase.",
            "kinds": ["statement"],
            "pointers": [{"page": 1, "kind": "statement", "label": "bound"}],
            "concepts": [],
        })

    fake = _deterministic_embedder()
    monkeypatch.setattr(semantic_runtime, "query_embedder", lambda _d: fake)
    semantic_runtime.clear_embedding_cache()
    repo = load_repo(world)
    rows = store.all_cards()

    # Warm both discovery (canonical + private) and --explore memory (cards_only).
    rank_records(repo, docs, "Chebyshev", study=True, card_rows=rows, hybrid=True)
    rank_records(repo, docs, "Chebyshev", study=True, cards_only=True, card_rows=rows, hybrid=True)

    prepared_root = store_root(world) / "derived" / "prepared"
    assert not list(prepared_root.rglob("state.json"))
    assert list(prepared_root.rglob("section-records_canonical.json"))
    assert list(prepared_root.rglob("section-records.json"))
    assert list(prepared_root.rglob("section-records_memory.json"))

    # Now count put_section writes while alternating discovery <-> memory explore!
    writes: list[str] = []
    orig_put = PreparedStateStore.put_section

    def counting_put(self, name, fingerprint, data, **kwargs):
        writes.append(name)
        return orig_put(self, name, fingerprint, data, **kwargs)

    monkeypatch.setattr(PreparedStateStore, "put_section", counting_put)
    for _ in range(3):
        rank_records(repo, docs, "Chebyshev", study=True, card_rows=rows, hybrid=True)
        rank_records(repo, docs, "Chebyshev", study=True, cards_only=True, card_rows=rows, hybrid=True)
    assert writes == []
    semantic_runtime.clear_embedding_cache()


def test_phase2_canonical_provenance_dedup_concepts_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 2: _verify_canonical_items parses concepts.yaml once, checks disk bytes even on cache hit."""
    from learning_os.derive.search.t1_ranking import _record_documents, build_canonical_records
    from learning_os.store.loading import load_repo
    from learning_os.store.materials import embedding_cache as ec

    core = tmp_path / "LearningOS" / "repository"
    notes_dir = core / "knowledge" / "notes"
    notes_dir.mkdir(parents=True)
    concepts_file = core / "knowledge" / "concepts.yaml"
    concepts_file.write_text(
        "concepts:\n  - id: concept-alpha\n    label: Alpha Concept\n",
        encoding="utf-8",
    )
    (core / "sources").mkdir(parents=True)
    (core / "sources" / "sources.yaml").write_text("sources: []\n", encoding="utf-8")
    (tmp_path / "LearningOS" / "reading-memory").mkdir(mode=0o700)

    note_paths: list[Path] = []
    for idx in range(8):
        note_id = f"note-dedup-{idx}"
        note_file = notes_dir / f"{note_id}.md"
        note_file.write_text(
            f"---\nid: {note_id}\ntitle: Note {idx}\nconcepts: [concept-alpha]\n---\n\n"
            f"# Section {idx}\n\nUnique theorem body {idx}.\n",
            encoding="utf-8",
        )
        note_paths.append(note_file)

    repo = load_repo(core)
    records = build_canonical_records(repo, {})
    assert len(records) == 8
    docs = _record_documents(records)
    items: list[ec.CanonicalEmbeddingItem] = []
    for rec in records:
        assert rec.provenance is not None
        doc = docs[rec.id]
        for sec in doc.sections:
            items.append(
                ec.CanonicalEmbeddingItem(
                    item=ec.EmbeddingItem(
                        text="passage: " + sec.text,
                        field=f"record:note:{sec.kind}",
                        record_digest=sec.section_digest,
                        chunk="part:0",
                    ),
                    provenance=rec.provenance,
                )
            )

    # Also test lazy generic markdown_sections fallback (body heading not matching t1 format).
    generic_file = notes_dir / "note-generic.md"
    generic_file.write_text("# Generic Heading\nGeneric content line.\n", encoding="utf-8")
    generic_sha = hashlib.sha256(generic_file.read_bytes()).hexdigest()
    generic_doc = record_sections.note_record(
        "note-generic", title="note-generic", body="# Generic Heading\nGeneric content line.\n",
    )
    generic_sec = generic_doc.sections[0]
    items.append(
        ec.CanonicalEmbeddingItem(
            item=ec.EmbeddingItem(
                text="passage: " + generic_sec.text,
                field=f"record:note:{generic_sec.kind}",
                record_digest=generic_sec.section_digest,
                chunk="part:0",
            ),
            provenance=ec.CanonicalInputProvenance(
                core_root=str(core.resolve()),
                record_kind="note",
                record_id="note-generic",
                version=None,
                files=(ec.ProvenanceFile(str(generic_file.resolve()), generic_sha),),
            ),
        )
    )

    ec.clear_canonical_derivation_cache()
    yaml_calls = {"count": 0}
    real_parsed_yaml = ec.parsed_yaml

    def counting_yaml(text: str):
        if "concept-alpha" in text:
            yaml_calls["count"] += 1
        return real_parsed_yaml(text)

    monkeypatch.setattr(ec, "parsed_yaml", counting_yaml)
    cache = ec.SharedCanonicalCache(core)
    # Cold call: 8 notes reference concepts.yaml, yet concepts.yaml is parsed ONLY ONCE!
    cache.verify_items(items)
    assert yaml_calls["count"] == 1

    # Second call hits _VERIFIED_DERIVATION_CACHE (0 YAML parses) while STILL reading disk bytes.
    yaml_calls["count"] = 0
    cache.verify_items(items)
    assert yaml_calls["count"] == 0

    # LOS_NO_CACHE=1 bypasses _VERIFIED_DERIVATION_CACHE (and parses concepts.yaml once).
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    cache.verify_items(items)
    assert yaml_calls["count"] == 1
    monkeypatch.delenv("LOS_NO_CACHE")

    # Warm cache hit MUST STILL fail closed if an underlying note or concept file changes on disk!
    note_paths[0].write_text("tampered note bytes\n", encoding="utf-8")
    with pytest.raises(ec.EmbeddingCachePermissionError, match="SHA-256 mismatch"):
        cache.verify_items(items)

    # Restore note 0 and tamper with concepts.yaml -> MUST ALSO fail closed!
    note_paths[0].write_text(
        "---\nid: note-dedup-0\ntitle: Note 0\nconcepts: [concept-alpha]\n---\n\n"
        "# Section 0\n\nUnique theorem body 0.\n",
        encoding="utf-8",
    )
    concepts_file.write_text("concepts:\n  - id: concept-alpha\n    label: Tampered\n", encoding="utf-8")
    with pytest.raises(ec.EmbeddingCachePermissionError, match="SHA-256 mismatch"):
        cache.verify_items(items)
    ec.clear_canonical_derivation_cache()


def test_phase2_single_pass_fingerprint_and_scandir_store_parity(tmp_path: Path) -> None:
    """Phase 2: single-pass canonical/search-context fingerprints match standalone calls bit-for-bit."""
    from learning_os.store import fingerprint as fp_mod
    from learning_os.store.materials import retrieval_state as rs

    core = tmp_path / "LearningOS" / "repository"
    (core / "knowledge" / "notes").mkdir(parents=True)
    (core / "knowledge" / "concepts.yaml").write_text("concepts: []\n", encoding="utf-8")
    (core / "knowledge" / "notes" / "note-a.md").write_text("# A\nbody\n", encoding="utf-8")
    (core / "knowledge" / "notes" / ".hidden.md").write_text("hidden\n", encoding="utf-8")
    (core / "curriculum" / "modules" / "mod-1").mkdir(parents=True)
    (core / "curriculum" / "modules" / "mod-1" / "module.yaml").write_text("id: mod-1\n", encoding="utf-8")
    (core / "curriculum" / "units" / "unit-1").mkdir(parents=True)
    (core / "curriculum" / "units" / "unit-1" / "unit.yaml").write_text("id: unit-1\n", encoding="utf-8")
    # material-synthesis.yaml is in canonical_fingerprint but excluded from search_context_inputs_fingerprint!
    (core / "curriculum" / "units" / "unit-1" / "material-synthesis.yaml").write_text(
        "id: ms-1\n", encoding="utf-8",
    )
    (core / "sources" / "registry").mkdir(parents=True)
    (core / "sources" / "sources.yaml").write_text("sources: []\n", encoding="utf-8")
    (core / "sources" / "registry" / "s1.yaml").write_text("id: s1\n", encoding="utf-8")
    (core / "sources" / "extra.yaml").write_text("extra: true\n", encoding="utf-8")
    # Include an empty directory under curriculum/study-maps to verify empty-dir sentinel parity.
    (core / "curriculum" / "study-maps").mkdir(parents=True)

    standalone_canonical = fp_mod.canonical_fingerprint(core)
    observed_files: dict[str, tuple[str, str]] = {}
    observed_dirs: set[str] = set()
    single_pass_canonical = fp_mod.canonical_fingerprint(
        core, observed_files=observed_files, observed_dirs=observed_dirs,
    )
    assert single_pass_canonical == standalone_canonical
    assert "curriculum/units/unit-1/material-synthesis.yaml" in observed_files
    assert "curriculum/study-maps" in observed_dirs

    standalone_ctx = rs.search_context_inputs_fingerprint(core)
    single_pass_ctx = rs.search_context_inputs_fingerprint(
        core, observed_repo_files=(observed_files, observed_dirs),
    )
    assert single_pass_ctx == standalone_ctx

    # Also verify symlink sentinel parity inside curriculum/modules/.
    sym = core / "curriculum" / "modules" / "link.yaml"
    sym.symlink_to("mod-1/module.yaml")
    obs_f2: dict[str, tuple[str, str]] = {}
    obs_d2: set[str] = set()
    assert fp_mod.canonical_fingerprint(core, observed_files=obs_f2, observed_dirs=obs_d2) == (
        fp_mod.canonical_fingerprint(core)
    )
    assert rs.search_context_inputs_fingerprint(
        core, observed_repo_files=(obs_f2, obs_d2),
    ) == rs.search_context_inputs_fingerprint(core)
    sym.unlink()

    # Verify _store_fingerprint (scandir) reacts to card creation, modification, deletion, and top-level symlinks.
    rm = tmp_path / "LearningOS" / "reading-memory"
    rm.mkdir(mode=0o700)
    fp_empty = rs.card_membership_fingerprint(rm)
    card_file = rm / "cards" / ("a" * 64) / "p1-1" / "v1.json"
    card_file.parent.mkdir(parents=True)
    card_file.write_text('{"v":1}', encoding="utf-8")
    fp_one = rs.card_membership_fingerprint(rm)
    assert fp_one != fp_empty
    card_file.write_text('{"v":2}', encoding="utf-8")
    fp_mod_card = rs.card_membership_fingerprint(rm)
    assert fp_mod_card != fp_one
    # Unrelated sessions/log churn does NOT change card_membership_fingerprint.
    (rm / "sessions").mkdir()
    (rm / "sessions" / "s.json").write_text("{}", encoding="utf-8")
    assert rs.card_membership_fingerprint(rm) == fp_mod_card
    # Top-level subtree symlink changes card_membership_fingerprint deterministically.
    settled_link = rm / "settled"
    settled_link.symlink_to(rm / "cards")
    assert rs.card_membership_fingerprint(rm) != fp_mod_card


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_phase4_card_validation_cache_hits_isolates_and_invalidates(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 4: ReadingStore caches schema validation by content digest while isolating dicts."""
    from learning_os.store.contracts import json_schema
    from learning_os.store.derived import cache_registry
    from learning_os.store.materials import reading_cards as rc

    _save_cards(world)
    rc.clear_validated_card_cache()
    store = ReadingStore(world)

    validate_calls = {"count": 0}
    orig_validate = json_schema.validate_contract

    def counted_validate(*args, **kwargs):
        validate_calls["count"] += 1
        return orig_validate(*args, **kwargs)

    monkeypatch.setattr(json_schema, "validate_contract", counted_validate)

    # First read validates every active card once.
    first = store.all_cards()
    assert len(first) >= 2
    assert validate_calls["count"] == len(first)

    # Mutate returned dicts -> must NOT pollute cached JSON.
    first[0]["paraphrase"] = "CALLER_MUTATION_LEAK"

    # Second read hits _VALIDATED_CARD_CACHE with zero schema re-validations and fresh dicts.
    validate_calls["count"] = 0
    second = store.all_cards()
    assert validate_calls["count"] == 0
    assert second[0]["paraphrase"] != "CALLER_MUTATION_LEAK"

    # LOS_NO_CACHE=1 forces fresh validation.
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    third = store.all_cards()
    assert validate_calls["count"] == len(third)
    assert third == second
    monkeypatch.delenv("LOS_NO_CACHE")

    # Editing one schema file invalidates the validation cache immediately.
    validate_calls["count"] = 0
    schema_path = world / "system" / "schema" / rc.SCHEMA_NAME
    schema_path.write_text(schema_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    fourth = store.all_cards()
    assert validate_calls["count"] == len(fourth)
    assert fourth == second

    # Central cache_registry clears the card validation cache cleanly.
    validate_calls["count"] = 0
    cache_registry.clear_all_caches()
    fifth = store.all_cards()
    assert validate_calls["count"] == len(fifth)
    assert fifth == second


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_phase4_incremental_lexical_note_and_zero_ulp_dense_parity(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 4: incremental note/lexical/doc caches achieve 1-edit incrementalism and 0.0 ULP parity."""
    import numpy as np

    from learning_os.derive.search import incremental_store as inc
    from learning_os.derive.search import t1_ranking
    from learning_os.store.derived import cache_registry
    from learning_os.store.loading import load_repo
    from learning_os.store.materials import semantic_runtime
    from learning_os.store.materials.search_index import open_index

    _save_cards(world)
    notes_dir = world / "knowledge" / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(5):
        (notes_dir / f"note-inc-{idx}.md").write_text(
            f"---\nid: note-inc-{idx}\ntitle: Incremental Note {idx}\n"
            f"concepts: [concept-expected-value]\n---\n\n"
            f"# Theorem {idx}\n\nChebyshev bound incremental test note {idx}.\n",
            encoding="utf-8",
        )
    fake = _deterministic_embedder()
    monkeypatch.setattr(semantic_runtime, "query_embedder", lambda _d: fake)
    cache_registry.clear_all_caches()

    reader = open_index(world)
    docs = {sha: (doc.material, doc.pages_total) for sha, doc in reader.docs.items()}
    reader.close()
    store = ReadingStore(world)
    cards = store.all_cards()
    repo = load_repo(world)

    # 1. Cold run populates caches.
    inc.cache_stats(reset=True)
    first = t1_ranking.rank_records(
        repo, docs, "Chebyshev incremental", study=True, card_rows=cards, hybrid=True,
    )
    st1 = inc.cache_stats(reset=True)
    assert st1["population_misses"] == 1
    assert st1["record_lexical_misses"] >= 5

    # 2. Warm unchanged run hits population, note templates, lexical features, and docs with 0 misses.
    second = t1_ranking.rank_records(
        repo, docs, "Chebyshev incremental", study=True, card_rows=cards, hybrid=True,
    )
    st2 = inc.cache_stats(reset=True)
    assert st2["population_hits"] == 1 and st2["population_misses"] == 0
    assert st2["record_lexical_misses"] == 0 and st2["record_lexical_hits"] >= 5
    assert st2["note_template_misses"] == 0 and st2["note_template_hits"] >= 5
    assert st2["record_doc_misses"] == 0
    assert second == first

    # 3. Bit-exact parity against LOS_NO_CACHE=1.
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    uncached = t1_ranking.rank_records(
        repo, docs, "Chebyshev incremental", study=True, card_rows=cards, hybrid=True,
    )
    monkeypatch.delenv("LOS_NO_CACHE")
    assert first == uncached

    # 4. Edit ONE single note -> ONLY 1 record_lexical_miss, all unchanged notes hit!
    (notes_dir / "note-inc-0.md").write_text(
        "---\nid: note-inc-0\ntitle: Incremental Note 0\n"
        "concepts: [concept-expected-value]\n---\n\n"
        "# Theorem 0\n\nUpdated Markov Chebyshev inequality proof.\n",
        encoding="utf-8",
    )
    repo_edited = load_repo(world)
    inc.cache_stats(reset=True)
    after_edit = t1_ranking.rank_records(
        repo_edited, docs, "Markov Chebyshev", study=True, card_rows=cards, hybrid=True,
    )
    st_edit = inc.cache_stats(reset=True)
    assert st_edit["record_lexical_misses"] == 1
    assert st_edit["record_lexical_hits"] >= 4
    assert st_edit["note_template_misses"] == 1
    assert st_edit["note_template_hits"] >= 4
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    after_edit_uncached = t1_ranking.rank_records(
        repo_edited, docs, "Markov Chebyshev", study=True, card_rows=cards, hybrid=True,
    )
    monkeypatch.delenv("LOS_NO_CACHE")
    assert after_edit == after_edit_uncached

    # 5. Relabel concept -> invalidates note templates/features and matches uncached bit-for-bit.
    concepts_path = world / "knowledge" / "concepts.yaml"
    concepts_path.write_text(
        concepts_path.read_text(encoding="utf-8").replace("Expected Value", "Expected Value Renamed"),
        encoding="utf-8",
    )
    repo_relabeled = load_repo(world)
    relabeled = t1_ranking.rank_records(
        repo_relabeled, docs, "Expected Value Renamed", study=True, card_rows=cards, hybrid=True,
    )
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    relabeled_uncached = t1_ranking.rank_records(
        repo_relabeled, docs, "Expected Value Renamed", study=True, card_rows=cards, hybrid=True,
    )
    monkeypatch.delenv("LOS_NO_CACHE")
    assert relabeled == relabeled_uncached

    # 6. Zero-copy view helper produces 0.0 ULP bit-exact equality vs np.stack.
    rng = np.random.default_rng(42)
    big = rng.standard_normal((10, 384)).astype(np.float32)
    q = rng.standard_normal(384).astype(np.float32)
    for indices in ([0], [2, 3, 4], [7, 1, 5]):
        mat_new = t1_ranking._slice_or_stack_record_vectors(big, indices)
        mat_old = np.stack([big[i] for i in indices])
        assert np.array_equal(mat_new @ q, mat_old @ q)

    # 7. Authority partitioning: public and private domains never share cache keys.
    assert inc.authority_domain_for("/repo", origin="canonical_note") != (
        inc.authority_domain_for("/repo", origin="private_card")
    )
    cache_registry.clear_all_caches()


def test_issue5_canonical_fingerprint_refuses_ancestor_symlink_swap_mid_walk(
    tmp_path: Path,
) -> None:
    """Issue 5: single-pass scandir(dir_fd) O_DIRECTORY|O_NOFOLLOW defeats all swap timings."""
    from learning_os.store import digests
    from learning_os.store import fingerprint as fp_mod

    core = tmp_path / "LearningOS" / "repository"
    notes_dir = core / "knowledge" / "notes"
    sub = notes_dir / "sub"
    sub.mkdir(parents=True)
    target_note = sub / "note-a.md"
    legit_bytes = b"# Legit\ninside repo\n"
    target_note.write_bytes(legit_bytes)

    external_dir = tmp_path / "external_secret"
    external_dir.mkdir()
    secret_file = external_dir / "note-a.md"
    secret_file.write_text("TOP_SECRET_EXTERNAL_CONTENT\n", encoding="utf-8")
    secret_sha = hashlib.sha256(secret_file.read_bytes()).hexdigest()
    legit_sha = hashlib.sha256(legit_bytes).hexdigest()

    digests.clear()
    legit_digest = fp_mod.canonical_fingerprint(core)

    # Case A: ancestor ``sub`` swapped to external symlink right before entering ``sub``
    # (when visiting parent directory ``knowledge/notes``).
    swapped_a = {"done": False}
    backup_a = tmp_path / "sub_backup_a"

    def swap_before_entering_sub(visited: Path) -> None:
        if not swapped_a["done"] and visited == notes_dir:
            swapped_a["done"] = True
            shutil.move(str(sub), str(backup_a))
            sub.symlink_to(external_dir, target_is_directory=True)

    digests.clear()
    observed_a: dict[str, tuple[str, str]] = {}
    raced_a = fp_mod.canonical_fingerprint(
        core, visit=swap_before_entering_sub, observed_files=observed_a,
    )
    assert swapped_a["done"] is True
    assert secret_sha not in str(observed_a)
    assert "knowledge/notes/sub/note-a.md" not in observed_a
    assert observed_a.get("knowledge/notes/sub") == ("symlink", str(external_dir))
    assert raced_a != legit_digest

    # Restore real ``sub`` for Case B.
    sub.unlink()
    shutil.move(str(backup_a), str(sub))

    # Case B: ancestor ``sub`` swapped AFTER ``sub``'s dir_fd was pinned, right
    # before opening ``note-a.md``. The pinned dir_fd stays bound to the original
    # in-repo inode and never reads ``external_secret/note-a.md``.
    swapped_b = {"done": False}
    backup_b = tmp_path / "sub_backup_b"

    def swap_after_pinning_sub(visited: Path) -> None:
        if not swapped_b["done"] and visited == target_note:
            swapped_b["done"] = True
            shutil.move(str(sub), str(backup_b))
            sub.symlink_to(external_dir, target_is_directory=True)

    digests.clear()
    observed_b: dict[str, tuple[str, str]] = {}
    raced_b = fp_mod.canonical_fingerprint(
        core, visit=swap_after_pinning_sub, observed_files=observed_b,
    )
    assert swapped_b["done"] is True
    assert secret_sha not in str(observed_b)
    assert observed_b.get("knowledge/notes/sub/note-a.md") == ("file", legit_sha)
    assert raced_b == legit_digest

    # Restore real ``sub`` for Case C.
    sub.unlink()
    shutil.move(str(backup_b), str(sub))

    # Case C: leaf ``note-a.md`` itself swapped to an external symlink mid-walk.
    swapped_c = {"done": False}

    def swap_leaf_to_symlink(visited: Path) -> None:
        if not swapped_c["done"] and visited == target_note:
            swapped_c["done"] = True
            target_note.unlink()
            target_note.symlink_to(secret_file)

    digests.clear()
    observed_c: dict[str, tuple[str, str]] = {}
    raced_c = fp_mod.canonical_fingerprint(
        core, visit=swap_leaf_to_symlink, observed_files=observed_c,
    )
    assert swapped_c["done"] is True
    assert secret_sha not in str(observed_c)
    assert observed_c.get("knowledge/notes/sub/note-a.md") == ("unreadable", "")
    assert raced_c != legit_digest





def test_shared_canonical_substituted_vector_reverified_before_repair(tmp_path):
    import numpy as np

    from learning_os.store.materials import embedding_cache as ec

    core = tmp_path / "repository"
    path = core / "knowledge" / "notes" / "note-ok.md"
    path.parent.mkdir(parents=True)
    (tmp_path / "reading-memory").mkdir(mode=0o700)
    body = "# OK\nBody\n"
    path.write_text(body, encoding="utf-8")
    prov = ec.CanonicalInputProvenance(
        core_root=str(core.resolve()), record_kind="note", record_id="note-ok",
        version=None, files=(ec.ProvenanceFile(str(path.resolve()), hashlib.sha256(path.read_bytes()).hexdigest()),),
    )
    section = record_sections.note_record("note-ok", title="note-ok", body=body).sections[0]
    item = ec.EmbeddingItem(text="passage: " + section.text, field=f"record:note:{section.kind}",
                            record_digest=section.section_digest, chunk="part:0")
    cache = ec.SharedCanonicalCache(core)
    encoder = _deterministic_embedder()

    def read():
        return ec.embed_canonical_items(
            encoder, [ec.CanonicalEmbeddingItem(item, prov)], core_root=core,
            persistent_cache=cache, memory_cache=ec.VectorLRU(),
        )

    cold = read()
    assert cold.embedded_rows == 1 and read().embedded_rows == 0
    with sqlite3.connect(cache.db_path) as con:
        con.execute("UPDATE vectors SET vector=?", (np.roll(cold.vectors[0], 1).astype("<f4").tobytes(),))
    path.write_text("changed", encoding="utf-8")
    with pytest.raises(ec.EmbeddingCachePermissionError):
        read()
    assert encoder.rows == 1
    path.write_text(body, encoding="utf-8")
    repaired = read()
    assert repaired.embedded_rows == 1 and np.array_equal(repaired.vectors, cold.vectors)
    assert read().embedded_rows == 0


def test_repeated_sections_verify_each_owner_and_recheck_root(tmp_path, monkeypatch):
    from dataclasses import replace

    from learning_os.store.materials import embedding_cache as ec

    root = tmp_path.resolve()
    file = root / "knowledge" / "notes" / "note-example.md"
    file.parent.mkdir(parents=True)
    file.write_text("# Example\nOriginal text\n", encoding="utf-8")
    prov = ec.CanonicalInputProvenance(
        str(root), "note", "note-example", None,
        (ec.ProvenanceFile(str(file), hashlib.sha256(file.read_bytes()).hexdigest()),),
    )
    section = record_sections.note_record(
        "note-example", title="note-example", body=file.read_text(),
    ).sections[0]
    item = ec.EmbeddingItem("passage: " + section.text, f"record:note:{section.kind}",
                            section.section_digest, "part:0")
    entry = ec.CanonicalEmbeddingItem(item, prov)
    cache = ec.SharedCanonicalCache(root)
    checks = []
    validate = ec._validate_canonical_provenance_structure

    def counted(value, **kwargs):
        checks.append(value)
        return validate(value, **kwargs)

    monkeypatch.setattr(ec, "_validate_canonical_provenance_structure", counted)
    assert cache.verify_items([entry] * 5) == [item] * 5
    assert len(checks) == 1
    assert cache.verify_items([entry, replace(entry, provenance=replace(prov))]) == [item, item]
    assert len(checks) == 3
    with pytest.raises(ec.EmbeddingCachePermissionError, match="core_root"):
        cache.verify_items([entry, replace(entry, provenance=replace(prov, core_root=str(root.parent)))])
    with pytest.raises(ec.EmbeddingCachePermissionError, match="verified derivation"):
        cache.verify_items([entry, replace(entry, item=replace(item, text="unverified"))])
    with pytest.raises(ec.EmbeddingCachePermissionError, match="private card"):
        cache.verify_items([entry, replace(entry, item=replace(item, field="record:card:body"))])

    # Keep the changed binding visible through the final admission guard.
    with monkeypatch.context() as scoped:
        original = os.path.realpath
        switched = False

        def rebound(path, *args, **kwargs):
            if switched and str(path) == str(root):
                return str(root.parent)
            return original(path, *args, **kwargs)

        def changed_items():
            nonlocal switched
            yield entry
            switched = True
            yield entry

        scoped.setattr(os.path, "realpath", rebound)
        with pytest.raises(ec.EmbeddingCachePermissionError, match="core_root"):
            cache.verify_items(changed_items())
    file.write_text("changed", encoding="utf-8")
    with pytest.raises(ec.EmbeddingCachePermissionError, match="SHA-256 mismatch"):
        cache.verify_items([entry] * 5)


def test_section_digest_and_projection_keys_are_content_exact(monkeypatch):
    from dataclasses import replace

    from learning_os.derive.search import incremental_store as inc

    original = record_sections.content_digest_value
    calls = []

    def counted(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(record_sections, "content_digest_value", counted)
    row = record_sections.RecordSection("s0", "Heading", "Original")
    before = row.to_dict()
    assert row.section_digest == row.section_digest
    assert len(calls) == 1 and row.to_dict() == before
    assert replace(row, section_id="s9").section_digest == row.section_digest
    for changes in (dict(text="New"), dict(heading="New"), dict(kind="trigger")):
        assert replace(row, **changes).section_digest != row.section_digest

    key = inc._record_lexical_content_key
    assert key("a", "bc", "", "", "") != key("ab", "c", "", "", "")
    assert key("a", "\0b", "", "", "") != key("a\0", "b", "", "", "")
    args = dict(authority_domain="public:test", record_kind="note", record_id="n", version=None,
                title="Title", concepts=("c1",), fields=(), material=None, source_digest=None,
                sections=[("heading", "body")])
    inc.clear_incremental_search_caches()
    try:
        doc = inc.get_or_build_record_document(**args)
        assert inc.get_or_build_record_document(**args) is doc
        for changes in (
            dict(authority_domain="private:test"), dict(record_kind="card"),
            dict(record_id="other"), dict(version=1), dict(title="New"),
            dict(concepts=("c2",)), dict(fields=("body",)), dict(material="m"),
            dict(source_digest="d" * 64), dict(sections=[("other", "body")]),
            dict(sections=[("heading", "body2")]),
        ):
            assert inc.get_or_build_record_document(**(args | changes)) is not doc
        assert doc.sections[0].text == "body"
    finally:
        inc.clear_incremental_search_caches()
