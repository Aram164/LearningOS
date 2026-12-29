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
    # A configured model also creates a distinct vector preparation partition.
    state_files = [PreparedStateStore(world).state_path]
    assert state_files[0].is_file()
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
    # Note content change invalidates repository snapshot.
    note = next((world / "knowledge" / "notes").rglob("*.md"))
    original_note = note.read_bytes()
    note.write_bytes(original_note + b"\nchanged\n")
    assert lookup_prepared_search_context(world).context is None
    note.write_bytes(original_note)
    _search(world)
    assert lookup_prepared_search_context(world).context is not None
    # Source registry edit invalidates the fingerprint.
    sources_file = world / "sources" / "sources.yaml"
    original_sources = sources_file.read_bytes()
    sources_file.write_bytes(original_sources + b"\n# changed\n")
    assert lookup_prepared_search_context(world).context is None
    sources_file.write_bytes(original_sources)
    _search(world)
    # Model/encoder policy change.
    original_policy = retrieval_state.model_policy_fingerprint()
    monkeypatch.setattr(retrieval_state, "model_policy_fingerprint", lambda: "changed-policy")
    assert lookup_prepared_search_context(world).context is None
    monkeypatch.setattr(retrieval_state, "model_policy_fingerprint", lambda: original_policy)
    _search(world)
    # Schema/record-representation version change.
    original_rep = retrieval_state.RECORD_REPRESENTATION_VERSION
    monkeypatch.setattr(retrieval_state, "RECORD_REPRESENTATION_VERSION", original_rep + 1)
    assert lookup_prepared_search_context(world).context is None
    monkeypatch.setattr(retrieval_state, "RECORD_REPRESENTATION_VERSION", original_rep)
    _search(world)
    # Profile/authorization isolation.
    other_profile = lookup_prepared_search_context(world, profile="research")
    assert other_profile.context is None
    # Semantic generation stat change.
    gen_dir = world / "generated" / "material-semantic"
    gen_dir.mkdir(parents=True, exist_ok=True)
    gen_file = gen_dir / "vec-e5small-614241f6-fixture.sqlite3"
    gen_file.write_bytes(b"generation")
    assert lookup_prepared_search_context(world).context is None
    gen_file.unlink()
    _search(world)
    # T4 link-index build change.
    ref_path = world / "generated" / "material-search" / "references.sqlite3"
    con = sqlite3.connect(str(ref_path))
    con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', '1')")
    con.commit()
    con.close()
    assert lookup_prepared_search_context(world).context is None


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
    # Prepared state is owner-only and the prose-free reading index carries no paraphrase.
    prepared_files = list((store_root(world) / "derived" / "prepared").rglob("state.json"))
    assert prepared_files
    payload = json.loads(prepared_files[0].read_text(encoding="utf-8"))
    reading_section = payload["sections"]["reading_index"]["data"]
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
    state_file = next(
        (store_root(world) / "derived" / "prepared").rglob("state.json")
    )
    original = json.loads(state_file.read_text(encoding="utf-8"))

    def write_state(mutator) -> None:
        payload = json.loads(json.dumps(original))
        mutator(payload)
        state_file.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(state_file, 0o600)

    # Replacing the prepared card list with [] (valid JSON) must not cause a
    # false absence: the integrity binding rejects it and the handler rebuilds.
    write_state(
        lambda p: p["sections"]["reading_index"]["data"].__setitem__("cards", [])
    )
    assert ReadingStore(world).card(card_a) is not None
    monkeypatch.setattr("learning_os.store.loading.load_repo",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("load_repo")))
    assert _card_read(world, card_a) == authoritative
    monkeypatch.undo()

    # Missing/non-list concept ids are rebuilt, never treated as empty knowledge.
    write_state(
        lambda p: p["sections"]["concepts"]["data"].__setitem__("ids", "bad")
    )
    assert _card_read(world, card_a) == authoritative

    # Wrong envelope schema version / digest / unexpected keys are cache misses.
    for mutation in (
        lambda p: p["sections"]["reading_index"].__setitem__("schema_version", 99),
        lambda p: p["sections"]["reading_index"].__setitem__("data_digest", "0" * 64),
        lambda p: p["sections"]["reading_index"].__setitem__("extra", 1),
        lambda p: p["sections"]["reading_index"]["data"].__setitem__("schema", 2),
    ):
        write_state(mutation)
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
    state_file = next(
        (store_root(world) / "derived" / "prepared").rglob("state.json")
    )
    payload = json.loads(state_file.read_text(encoding="utf-8"))
    payload["sections"]["reading_index"]["data"]["cards"] = []
    state_file.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(state_file, 0o600)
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

    def counting(self, name, fingerprint, data):
        puts["count"] += 1
        return original(self, name, fingerprint, data)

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
    rows_after_first = fake.rows
    second = rank_records(repo, docs, "Chebyshev", study=False, hybrid=True, limit=4)
    assert fake.rows == rows_after_first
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
    store.state_path.write_bytes(b"{" + b" " * 4096 + b"}")
    os.chmod(store.state_path, 0o600)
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
    # Lock/state symlink or wrong mode is refused (never served).
    os.chmod(store.lock_path, 0o644)
    with pytest.raises(rs.PreparedStatePermissionError):
        with store.lock():
            pass
    os.chmod(store.lock_path, 0o600)
    os.chmod(store.state_path, 0o644)
    assert store.load() is None
    os.chmod(store.state_path, 0o600)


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
