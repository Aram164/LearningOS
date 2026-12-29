"""Explicit prose-free memory exploration tests (II-2C)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import build_material_search_index as builder
import jsonschema
import material_text
import materials_manifest
import numpy as np
import pytest
from conftest import build_mini_repo
from scenario_fixtures import FIXED_DAY, rich_world

from learning_os.adapters.study_broker import StudyBroker
from learning_os.app.context import OpContext
from learning_os.app.handlers.materials import material_search
from learning_os.app.study_replies import material_search_text
from learning_os.derive.search import t1_ranking
from learning_os.domain.failures import WriteRefused
from learning_os.domain.material_inventory import render_manifest
from learning_os.store.loading import load_repo
from learning_os.store.materials.reading_cards import Read, ReadingStore
from learning_os.store.materials.search_index import open_index

SESSION = "11111111-2222-4333-8444-555555555555"
REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads(
    (REPO_ROOT / "system/schema/material-memory-explore.schema.json").read_text(encoding="utf-8")
)


def _ctx(repo_root: Path) -> OpContext:
    return OpContext(
        root=repo_root,
        operation="material.search",
        channel="cli",
        invocation="test",
        gateway="test",
    )


def _build_indexed_world(tmp_path: Path) -> tuple[Path, str, str, int]:
    os.umask(0o077)
    container = tmp_path / "world"
    container.mkdir(parents=True, mode=0o700)
    root = build_mini_repo(container)
    rich_world(root)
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
    reader = open_index(root)
    try:
        sha, doc = next(iter(sorted(reader.docs.items())))
        rel, pages_total = doc.material, doc.pages_total
    finally:
        reader.close()
    return root, sha, rel, pages_total


def _seed_memory_repo(tmp_path: Path, *, num_cards: int = 12) -> tuple[Path, list[str], list[str]]:
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext unavailable")
    repo_root, sha, rel, pages_total = _build_indexed_world(tmp_path)
    store = ReadingStore(repo_root)
    handles: list[str] = []
    prose_sentinels: list[str] = []
    # Use distinct non-overlapping (start, end) ranges within pages_total so every card has a unique handle.
    # For pages_total >= 12 we pick single pages; otherwise distinct ranges using multiple digests isn't needed
    # if we pick (1,1)..(p,p) and distinct multi-page spans (1,2), (1,3), (2,3), etc.
    spans: list[tuple[int, int]] = []
    for a in range(1, pages_total + 1):
        for b in range(a, pages_total + 1):
            spans.append((a, b))
            if len(spans) >= num_cards:
                break
        if len(spans) >= num_cards:
            break
    if len(spans) < num_cards:
        # Ensure at least num_cards unique spans by adding synthetic PDFs if needed
        pytest.fail(f"Fixture PDF has only {pages_total} pages; need {num_cards} unique spans")

    with store.locked(create=True):
        for i, (start, end) in enumerate(spans[:num_cards], 1):
            sentinel_para = f"SECRET_PARAPHRASE_SENTINEL_{i:02d}"
            sentinel_when = f"SECRET_WHEN_USEFUL_SENTINEL_{i:02d}"
            sentinel_mech = f"SECRET_MECHANISM_SENTINEL_{i:02d}"
            sentinel_trap = f"SECRET_TRAP_SENTINEL_{i:02d}"
            sentinel_claim = f"SECRET_CLAIM_CONCL_SENTINEL_{i:02d}"
            prose_sentinels.extend(
                [sentinel_para, sentinel_when, sentinel_mech, sentinel_trap, sentinel_claim]
            )
            adm = store.admit(SESSION, [Read(sha, rel, start, end, f"{i:064x}")])
            entry = str(adm.opened[0]["entry"])
            saved = store.save(
                SESSION,
                entry,
                {
                    "paraphrase": (
                        f"Chebyshev symmetry tail bound variance explanation {i} "
                        f"containing {sentinel_para}."
                    ),
                    "kinds": ["statement"],
                    "pointers": [
                        {"page": start, "kind": "statement", "label": f"Chebyshev Lemma {i}"}
                    ],
                    "concepts": [],
                    "when_useful": f"Use for one-sided Chebyshev tail checks {sentinel_when}",
                    "mechanisms": [f"Cantelli variance mechanism {sentinel_mech}"],
                    "common_traps": [f"Halving without symmetry {sentinel_trap}"],
                    "claims": [
                        {
                            "claim_id": f"claim-cheb-{i}",
                            "note_id": "note-demo",
                            "logical_direction": "symmetric => half bound",
                            "conclusion": f"Needs symmetry {sentinel_claim}",
                            "equation_sketch": "P(X-mu>=t) <= var/(2t^2)",
                            "objects": ["chebyshev", "variance"],
                            "assumptions": ["finite variance", "symmetry"],
                            "quantifiers": "for all t > 0",
                        }
                    ],
                },
            )
            assert saved.card is not None
            handles.append(str(saved.card["card"]))
    return repo_root, handles, prose_sentinels


def test_memory_explore_returns_up_to_10_prose_free_cards_matching_schema(
    tmp_path: Path,
) -> None:
    repo_root, handles, sentinels = _seed_memory_repo(tmp_path, num_cards=12)
    ctx = _ctx(repo_root)

    res = material_search(
        ctx,
        {
            "query": "chebyshev symmetry variance",
            "explore": "memory",
            "session": SESSION,
            "limit": 10,
            "mode": "lexical",
            "json": True,
        },
    )
    payload = res.payload
    jsonschema.validate(payload, SCHEMA)
    assert payload["contract"] == "material-memory-explore-v1"
    assert payload["store_status"] == "ok"
    assert payload["cards_total_in_scope"] == 12
    assert len(payload["cards"]) == 10
    assert payload["completeness"]["has_more"] is True
    assert payload["completeness"]["total_hits"] == 12
    assert payload["completeness"]["total_hits_known"] is True

    # Strict prose-absence check across JSON and rendered --text
    serialized = json.dumps(payload)
    for secret in sentinels:
        assert secret not in serialized

    for card in payload["cards"]:
        assert card["card"] in handles
        assert card["review"] == "unreviewed"
        assert card["coverage_evidence"] is False
        assert card["claims_count"] == 1
        assert sorted(card["trigger_fields_present"]) == [
            "claims", "common_traps", "mechanisms", "when_useful",
        ]
        assert "paraphrase" not in card
        assert "when_useful" not in card

    text_res = material_search(
        ctx,
        {
            "query": "chebyshev symmetry variance",
            "explore": "memory",
            "session": SESSION,
            "limit": 5,
            "mode": "lexical",
            "reply": "text",
        },
    )
    assert text_res.text_view is not None
    rendered = material_search_text(text_res.text_view)
    assert "Compact metadata only" in rendered
    for secret in sentinels:
        assert secret not in rendered


def test_memory_explore_abstains_cleanly_on_unrelated_query(tmp_path: Path) -> None:
    repo_root, _handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=4)
    ctx = _ctx(repo_root)
    res = material_search(
        ctx,
        {
            "query": "xylophone submarine archipelago",
            "explore": "memory",
            "session": SESSION,
            "mode": "lexical",
            "json": True,
        },
    )
    jsonschema.validate(res.payload, SCHEMA)
    assert res.payload["cards"] == []
    assert res.payload["store_status"] == "ok"
    assert res.payload["cards_total_in_scope"] == 4


def test_memory_explore_distinguishes_empty_store_from_inaccessible_or_corrupt_store(
    tmp_path: Path,
) -> None:
    # 1. Truly absent reading-memory store -> store_status="empty"
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext unavailable")
    empty_root, _sha, _rel, _pages = _build_indexed_world(tmp_path / "empty")
    ctx = _ctx(empty_root)
    res = material_search(
        ctx,
        {
            "query": "chebyshev",
            "explore": "memory",
            "session": SESSION,
            "mode": "lexical",
            "json": True,
        },
    )
    jsonschema.validate(res.payload, SCHEMA)
    assert res.payload["store_status"] == "empty"
    assert res.payload["cards"] == []
    assert res.payload["cards_total_in_scope"] == 0

    # 2. Group-readable reading-memory store -> FAIL CLOSED (exit 2), NEVER "empty"!
    bad_root, _handles, _sentinels = _seed_memory_repo(tmp_path / "bad", num_cards=2)
    rm_dir = bad_root.parent / "reading-memory"
    rm_dir.chmod(0o755)
    try:
        with pytest.raises(WriteRefused) as exc:
            material_search(
                _ctx(bad_root),
                {
                    "query": "chebyshev",
                    "explore": "memory",
                    "session": SESSION,
                    "mode": "lexical",
                    "json": True,
                },
            )
        assert exc.value.exit_code == 2
        assert exc.value.site == "material.search.store-unavailable"
    finally:
        rm_dir.chmod(0o700)

    # 3. Corrupt card JSON -> FAIL CLOSED (exit 2), NEVER masked as empty!
    card_file = next((rm_dir / "cards").rglob("*.json"))
    card_file.write_text("{corrupt-json", encoding="utf-8")
    with pytest.raises(WriteRefused) as exc_corrupt:
        material_search(
            _ctx(bad_root),
            {
                "query": "chebyshev",
                "explore": "memory",
                "session": SESSION,
                "mode": "lexical",
                "json": True,
            },
        )
    assert exc_corrupt.value.exit_code == 2
    assert exc_corrupt.value.site == "material.search.store-unavailable"


def test_memory_explore_requires_study_session_and_broker_refuses_non_study_profiles(
    tmp_path: Path,
) -> None:
    repo_root, _handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=2)
    ctx = _ctx(repo_root)
    with pytest.raises(WriteRefused) as exc:
        material_search(ctx, {"query": "chebyshev", "explore": "memory", "json": True})
    assert exc.value.exit_code == 2
    assert exc.value.site == "material.search.session-required"

    with pytest.raises(WriteRefused) as exc_nav:
        material_search(
            ctx,
            {
                "query": "chebyshev",
                "explore": "memory",
                "navigation": "links",
                "session": SESSION,
            },
        )
    assert exc_nav.value.exit_code == 2

    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    for profile in ("keeper", "research"):
        broker = StudyBroker(
            core_root=repo_root,
            scratch_dir=scratch,
            session_id=SESSION,
            profile=profile,
        )
        reply = broker.handle_request(
            {
                "tool": "los",
                "argv": ["material-search", "chebyshev", "--explore", "memory", "--json"],
                "cwd": str(repo_root),
            }
        )
        assert reply.exit_code == 2
        assert "study mode" in reply.stderr


def test_memory_explore_cache_off_parity_and_card_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=3)
    ctx = _ctx(repo_root)
    on_res = material_search(
        ctx,
        {
            "query": "chebyshev symmetry variance",
            "explore": "memory",
            "session": SESSION,
            "mode": "lexical",
            "json": True,
        },
    )
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    off_res = material_search(
        ctx,
        {
            "query": "chebyshev symmetry variance",
            "explore": "memory",
            "session": SESSION,
            "mode": "lexical",
            "json": True,
        },
    )
    assert [c["card"] for c in on_res.payload["cards"]] == [
        c["card"] for c in off_res.payload["cards"]
    ]
    assert [c["score"] for c in on_res.payload["cards"]] == [
        c["score"] for c in off_res.payload["cards"]
    ]

    rm_cards = repo_root.parent / "reading-memory/cards"
    removed_handle = handles[0]
    for path in list(rm_cards.rglob("*.json")):
        if json.loads(path.read_text(encoding="utf-8")).get("card") == removed_handle:
            path.unlink()
    after = material_search(
        ctx,
        {
            "query": "chebyshev symmetry variance",
            "explore": "memory",
            "session": SESSION,
            "mode": "lexical",
            "json": True,
        },
    )
    assert after.payload["cards_total_in_scope"] == 2
    assert removed_handle not in {c["card"] for c in after.payload["cards"]}


def _explore(repo_root: Path, **extra: object) -> dict[str, object]:
    return material_search(
        _ctx(repo_root),
        {
            "query": "chebyshev symmetry variance",
            "explore": "memory",
            "session": SESSION,
            "json": True,
            **extra,
        },
    ).payload


def _synthetic_dense(cosines: dict[str, float]):
    """Stand-in for the encoder: each card gets exactly the cosine it is given, notes 0.80."""

    def fake(_repo, records, _query):
        return (
            [
                [np.asarray([cosines.get(r.id, 0.80), 0.0], dtype=np.float32) for _ in r.sections]
                for r in records
            ],
            np.asarray([1.0, 0.0], dtype=np.float32),
        )

    return fake


def _use_cosines(
    monkeypatch: pytest.MonkeyPatch, handles: list[str], cosines: list[float],
) -> dict[str, float]:
    table = dict(zip(handles, cosines, strict=True))
    monkeypatch.setattr(t1_ranking, "_dense_vectors", _synthetic_dense(table))
    return table


def test_memory_gate_needs_absolute_evidence_not_only_relative_score() -> None:
    gate = t1_ranking.passes_memory_gate
    # Weak absolute match that median/MAD normalisation makes look strong.
    assert not gate(fused=5.52, cos=0.821, cov=0.17, max_idf=4.8)
    assert gate(fused=4.0, cos=0.835, cov=0.0, max_idf=0.0)
    assert not gate(fused=3.99, cos=0.835, cov=0.0, max_idf=0.0)
    # A rare exact term is enough without semantic agreement, but only when it
    # carries most of the query.
    assert gate(fused=6.0, cos=0.78, cov=1.0, max_idf=6.9)
    assert not gate(fused=6.0, cos=0.78, cov=0.49, max_idf=6.9)
    assert not gate(fused=6.0, cos=0.78, cov=1.0, max_idf=4.9)
    # A strong absolute match may have a depressed relative score.
    assert gate(fused=3.0, cos=0.8425, cov=0.0, max_idf=0.0)
    assert not gate(fused=3.0, cos=0.842, cov=0.0, max_idf=0.0)
    assert not gate(fused=2.99, cos=0.95, cov=0.0, max_idf=0.0)


def test_memory_explore_limit_slices_one_complete_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=24)
    # Eleven strong matches: more than any limit, and more than a per-channel
    # candidate window would have let through.
    strong = [0.99 - 0.005 * step for step in range(11)]
    _use_cosines(monkeypatch, handles, [0.80] * 13 + strong)
    full = _explore(repo_root, limit=10)
    jsonschema.validate(full, SCHEMA)
    assert full["mode"] == "hybrid"
    ids = [card["card"] for card in full["cards"]]
    total = full["completeness"]["total_hits"]
    assert total == 11
    assert full["completeness"]["total_hits_known"] is True
    for limit in (1, 3, 5, 7):
        part = _explore(repo_root, limit=limit)
        assert [card["card"] for card in part["cards"]] == ids[:limit]
        assert part["completeness"]["total_hits"] == total
        assert part["completeness"]["has_more"] is True
        assert part["completeness"]["exhaustive"] is False


def _one_card_in_a_second_pdf(
    repo_root: Path, handle: str,
) -> tuple[dict[str, tuple[str, int]], list[dict[str, object]], str]:
    """The indexed library plus a second PDF that holds only ``handle``."""
    reader = open_index(repo_root)
    try:
        library = {sha: (doc.material, doc.pages_total) for sha, doc in reader.docs.items()}
    finally:
        reader.close()
    other = "f" * 64
    library[other] = ("other.pdf", 9)
    rows = [dict(row) for row in ReadingStore(repo_root).all_cards()]
    next(row for row in rows if row["card"] == handle)["recorded_source_digest"] = other
    return library, rows, other


def test_memory_explore_scope_filters_without_changing_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=8)
    library, rows, other = _one_card_in_a_second_pdf(repo_root, handles[0])
    first = next(str(row["recorded_source_digest"]) for row in rows if row["card"] == handles[1])
    _use_cosines(monkeypatch, handles, [0.99, 0.97, 0.80, 0.80, 0.80, 0.80, 0.80, 0.80])
    repo = load_repo(repo_root)

    def rank(scope: set[str]):
        return t1_ranking.rank_records(
            repo, {sha: library[sha] for sha in scope}, "chebyshev symmetry variance",
            study=True, cards_only=True, card_rows=rows, library=library, limit=10,
        )

    everything = {lead.id: lead.score for lead in rank(set(library)).leads}
    assert handles[0] in everything
    scoped = rank({other})
    assert {lead.id: lead.score for lead in scoped.leads} == {handles[0]: everything[handles[0]]}
    assert scoped.total_above_floor == 1
    assert handles[0] not in {lead.id for lead in rank({first}).leads}
    assert rank(set()).leads == ()


@pytest.mark.parametrize("hybrid", [True, False])
def test_ordinary_search_scope_filters_without_changing_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hybrid: bool,
) -> None:
    repo_root, handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=8)
    library, rows, other = _one_card_in_a_second_pdf(repo_root, handles[0])
    _use_cosines(monkeypatch, handles, [0.99, 0.97, 0.80, 0.80, 0.80, 0.80, 0.80, 0.80])
    repo = load_repo(repo_root)

    def rank(documents: dict[str, tuple[str, int]], **extra: object):
        return t1_ranking.rank_records(
            repo, documents, "chebyshev symmetry variance", study=True, card_rows=rows,
            library=library, hybrid=hybrid, capture_pool=True, **extra,
        )

    unscoped = rank(library)
    scoped = rank({other: library[other]}, scoped=True)
    assert unscoped.pool is not None and scoped.pool is not None
    assert [(lead.id, lead.score) for lead in scoped.leads] == [
        (handles[0], unscoped.pool.by_id[handles[0]].fused_score)
    ]
    # Associative and complementary passes read the pool, so it obeys the scope too.
    assert set(scoped.pool.by_id) == {handles[0]}
    assert scoped.pool.margin_suppressed == ()


def test_every_scoped_search_path_scores_against_the_whole_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, _handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=2)
    reader = open_index(repo_root)
    try:
        every = set(reader.docs)
        sha, doc = next(iter(sorted(reader.docs.items())))
    finally:
        reader.close()
    assert len(every) > 1
    seen: list[tuple[set[str], set[str]]] = []
    real = t1_ranking.rank_records

    def spy(repo, documents, query, **kwargs):
        seen.append((set(documents), set(kwargs["library"])))
        return real(repo, documents, query, **kwargs)

    monkeypatch.setattr(t1_ranking, "rank_records", spy)
    for form in ({"json": True}, {"reply": "text"}, {"json": True, "explore": "memory"}):
        material_search(_ctx(repo_root), {
            "query": "chebyshev symmetry variance", "session": SESSION,
            "material": doc.material, "mode": "lexical", **form,
        })
    assert seen == [({sha}, every)] * 3


def test_memory_explore_ranks_and_projects_one_card_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=3)
    before = _explore(repo_root, mode="lexical")
    real = t1_ranking.rank_records

    def remove_cards_then_rank(*args, **kwargs):
        for path in (repo_root.parent / "reading-memory/cards").rglob("*.json"):
            path.unlink()
        return real(*args, **kwargs)

    monkeypatch.setattr(t1_ranking, "rank_records", remove_cards_then_rank)
    during = _explore(repo_root, mode="lexical")
    assert during["cards"] == before["cards"]
    assert during["completeness"]["total_hits"] == len(during["cards"]) == len(handles)
    monkeypatch.setattr(t1_ranking, "rank_records", real)
    assert _explore(repo_root, mode="lexical")["cards"] == []


@pytest.mark.parametrize(
    ("break_index", "site"),
    [
        (lambda path: path.unlink(), "index-missing"),
        (lambda path: path.write_bytes(b"not a database"), "index-corrupt"),
        (
            lambda path: _set_index_meta(path, "schema_version", "1"),
            "index-incompatible",
        ),
    ],
)
def test_memory_explore_refuses_a_broken_index_instead_of_reporting_no_cards(
    tmp_path: Path, break_index, site: str,
) -> None:
    repo_root, _handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=2)
    reader = open_index(repo_root)
    db_path = reader.db_path
    reader.close()
    db_path.chmod(0o600)
    break_index(db_path)
    with pytest.raises(WriteRefused) as exc:
        _explore(repo_root, mode="lexical")
    assert exc.value.exit_code == 2
    assert exc.value.site == f"material.search.{site}"


def _set_index_meta(path: Path, key: str, value: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("UPDATE meta SET value=? WHERE key=?", (value, key))
        con.commit()
    finally:
        con.close()


def test_memory_explore_reports_cards_whose_pdf_is_not_indexed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, _handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=3)
    complete = _explore(repo_root, mode="lexical")
    assert complete["cards_without_indexed_source"] == 0
    assert complete["completeness"]["coverage_complete"] is True

    real = ReadingStore.all_cards

    def with_unindexed(self):
        rows = [dict(row) for row in real(self)]
        rows[0]["recorded_source_digest"] = "e" * 64
        return rows

    monkeypatch.setattr(ReadingStore, "all_cards", with_unindexed)
    partial = _explore(repo_root, mode="lexical")
    jsonschema.validate(partial, SCHEMA)
    assert partial["cards_total_in_scope"] == 2
    assert partial["cards_without_indexed_source"] == 1
    assert partial["completeness"]["coverage_complete"] is False
    assert partial["completeness"]["exhaustive"] is False
    view = material_search(
        _ctx(repo_root),
        {"query": "chebyshev", "explore": "memory", "session": SESSION,
         "mode": "lexical", "reply": "text"},
    ).text_view
    assert "1 saved cards were not searched" in material_search_text(view)


def test_memory_explore_without_a_model_uses_the_lexical_gate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LEARNINGOS_SEMANTIC_MODEL_DIR", str(tmp_path / "missing"))
    repo_root, _handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=3)
    asked = _explore(repo_root)
    lexical = _explore(repo_root, mode="lexical")
    assert asked["dense_used"] is False
    assert asked["mode"] == "lexical"
    assert asked["cards"] == lexical["cards"]
    assert asked["completeness"] == lexical["completeness"]


def test_ranking_pool_capture_and_repetition_do_not_change_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root, handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=6)
    # Two exact ties: order must come from the record id, not from input order.
    table = _use_cosines(monkeypatch, handles, [0.95, 0.95, 0.99, 0.80, 0.80, 0.80])
    real = t1_ranking._dense_vectors

    def with_notes(repo, records, query):
        for record in records:
            table.setdefault(record.id, 0.70)
        return real(repo, records, query)

    monkeypatch.setattr(t1_ranking, "_dense_vectors", with_notes)
    repo = load_repo(repo_root)
    reader = open_index(repo_root)
    try:
        docs = {sha: (doc.material, doc.pages_total) for sha, doc in reader.docs.items()}
    finally:
        reader.close()
    rows = ReadingStore(repo_root).all_cards()

    def rank(cards, **extra):
        return t1_ranking.rank_records(
            repo, docs, "chebyshev symmetry variance", study=True, card_rows=cards, **extra,
        )

    for options in ({}, {"cards_only": True, "limit": 10}):
        plain = rank(rows, **options)
        pooled = rank(rows, capture_pool=True, **options)
        assert plain.pool is None
        assert pooled.pool is not None
        assert (plain.leads, plain.top_score, plain.total_above_floor) == (
            pooled.leads, pooled.top_score, pooled.total_above_floor,
        )
    ranked = rank(rows, cards_only=True, limit=10)
    assert rank(list(reversed(rows)), cards_only=True, limit=10).leads == ranked.leads


@pytest.mark.parametrize("off", [False, True])
def test_memory_rechecks_physical_bytes_without_reindexing(tmp_path, monkeypatch, off):
    if off:
        monkeypatch.setenv("LOS_NO_CACHE", "1")
        monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    root, handles, _ = _seed_memory_repo(tmp_path, num_cards=2)
    with open_index(root) as index:
        sha, doc = next(iter(sorted(index.docs.items())))
        paths = [root.parent / "materials" / p for p, snap in index.files.items()
                 if snap.sha256 == sha]
    assert paths
    original = paths[0].read_bytes()
    assert _explore(root, mode="lexical")["cards_total_in_scope"] == 2
    for path in paths:
        path.unlink()
    assert _explore(root, mode="lexical")["cards_total_in_scope"] == 0
    paths[0].write_bytes(b"%PDF-1.7 replacement")
    assert _explore(root, mode="lexical")["cards_total_in_scope"] == 0
    alias = paths[0].with_name("relocated.pdf")
    alias.write_bytes(original)
    result = material_search(_ctx(root), {
        "query": "chebyshev", "explore": "memory", "session": SESSION,
        "mode": "lexical", "material": alias.relative_to(root.parent / "materials").as_posix(),
    })
    assert result.payload["cards_total_in_scope"] == 2
    alias.replace(paths[0])
    assert _explore(root, mode="lexical")["cards_total_in_scope"] == len(handles)


@pytest.mark.parametrize("form", [{"json": True}, {"json": True, "compact": True}, {"reply": "text"}])
def test_batch_snapshot_and_single_query_parity(tmp_path, monkeypatch, form):
    from unittest.mock import patch

    root, _, _ = _seed_memory_repo(tmp_path, num_cards=3)
    queries = ["Chebyshev", "variance", "nonexistentword", "symmetry", "Chebyshev"]
    opts = dict(session=SESSION, mode="lexical", associate=True, alternatives=True, **form)
    expected = [material_search(_ctx(root), dict(query=q, **opts)) for q in queries]
    reads = []
    real = ReadingStore.all_cards

    def snapshot(store):
        reads.append(1)
        return real(store)

    monkeypatch.setattr(ReadingStore, "all_cards", snapshot)
    with patch.object(t1_ranking, "build_unified_records", wraps=t1_ranking.build_unified_records) as build:
        result = material_search(_ctx(root), dict(query=queries[0], hypotheses=queries[1:], **opts))
    assert build.call_count == len(reads) == 1
    assert [item["result"] for item in result.payload["items"]] == [e.payload for e in expected]
    if "reply" not in form:
        jsonschema.validate(result.payload, json.loads(
            (REPO_ROOT / "system/schema/material-search-batch.schema.json").read_text(),
        ))
    if "reply" in form:
        assert result.text_view["hypotheses"] == [e.text_view for e in expected]
        assert "Hypothesis 5" in material_search_text(result.text_view)
    assert all(len(item["shared_with_hypothesis"]) >= 2 for item in result.payload["shared_pages"])


@pytest.mark.parametrize("extras", [[], [" "], [23], ["too"] * 5, ["x" * 501]])
def test_batch_fails_before_loading_any_state(tmp_path, extras):
    with pytest.raises(WriteRefused) as exc:
        material_search(_ctx(tmp_path), {"query": "first", "hypotheses": extras})
    assert exc.value.site == "material.search.bad-form"


@pytest.mark.parametrize("form", [{"json": True}, {"json": True, "compact": True}, {"reply": "text"}])
def test_rejected_seeds_do_no_identity_or_graph_work(tmp_path, monkeypatch, form):
    from learning_os.derive.search import associative
    from learning_os.store.materials import registry

    root, _, _ = _seed_memory_repo(tmp_path, num_cards=2)

    def unexpected(*args, **kwargs):
        pytest.fail("unnecessary associative preparation")

    monkeypatch.setattr(registry, "build_material_identity_index", unexpected)
    monkeypatch.setattr(associative, "build_associative_graph", unexpected)
    monkeypatch.setattr(associative, "open_link_reader", unexpected)
    monkeypatch.setattr(t1_ranking, "rank_records", lambda *a, **k: t1_ranking.RankOutcome(
        (), False, None, 4.8,
    ))
    for extra in ({}, {"associate": True}, {"associate": True, "alternatives": True}):
        material_search(_ctx(root), {"query": "variance", "mode": "lexical", **form, **extra})


@pytest.mark.parametrize("off", [False, True])
def test_real_cli_and_broker_memory_observe_replaced_deleted_restored_bytes(tmp_path, monkeypatch, off):
    import subprocess
    import sys

    if off:
        monkeypatch.setenv("LOS_NO_CACHE", "1")
        monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    root, _, _ = _seed_memory_repo(tmp_path, num_cards=2)
    (root / "tools").mkdir(exist_ok=True)
    shutil.copyfile(REPO_ROOT / "tools/los.py", root / "tools/los.py")
    if not (root / "tools/learning_os").exists():
        (root / "tools/learning_os").symlink_to(REPO_ROOT / "tools/learning_os", target_is_directory=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=Path(sys.executable))
    argv = ["material-search", "chebyshev", "--explore", "memory", "--mode", "lexical", "--json"]
    with open_index(root) as index:
        sha = min(index.docs)
        paths = [root.parent / "materials" / p for p, snap in index.files.items() if snap.sha256 == sha]
        db = index.db_path
    original = paths[0].read_bytes()

    def check(count, *flags):
        args = [*argv, *flags]
        reply = broker.handle_request({"tool": "los", "cwd": str(root), "argv": args})
        run = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "tools/los.py"), "--root", str(root),
             *args, "--session", SESSION],
            capture_output=True, timeout=30,
        )
        expected = 2 if count is None else 0
        assert reply.exit_code == expected, reply.stderr
        assert run.returncode == expected, run.stderr
        if count is None:
            assert "index" in (reply.stderr + reply.stdout).lower()
            assert b"index" in (run.stderr + run.stdout).lower()
            return
        for output in (reply.stdout, run.stdout):
            data = json.loads(output)
            assert data["cards_total_in_scope"] == count
            if count == 0:
                assert data["cards_without_indexed_source"] == 2
                assert not data["completeness"]["coverage_complete"]

    check(2)
    for path in paths:
        path.unlink()
    check(0)
    paths[0].write_bytes(b"%PDF-1.6 replacement")
    check(0)
    alias = paths[0].with_name("relocated.pdf")
    alias.write_bytes(original)
    scope = ("--material", alias.relative_to(root.parent / "materials").as_posix())
    check(2, *scope)
    paths[0].write_bytes(original)
    check(2, *scope)
    alias.unlink()
    check(2)
    db.chmod(0o600)
    db.write_bytes(b"not a database")
    check(None)
    db.unlink()
    check(None)


def test_batch_runtime_refusal_preserves_other_items(tmp_path, monkeypatch):
    from learning_os.store.materials import search_index

    root, _, _ = _seed_memory_repo(tmp_path, num_cards=2)
    real = search_index.execute_search

    def fail_one(*args, **kwargs):
        if kwargs["query"] == "broken":
            raise WriteRefused("private diagnostic", site="material.search.bad-form")
        return real(*args, **kwargs)

    monkeypatch.setattr(search_index, "execute_search", fail_one)
    batch = material_search(_ctx(root), {
        "query": "variance", "hypotheses": ["broken", "variance"], "json": True, "mode": "lexical",
    }).payload
    assert batch["items"][0]["result"] == batch["items"][2]["result"]
    assert batch["items"][1] == {"id": 2, "error": {"code": "material.search.bad-form"}}


@pytest.mark.parametrize("change", ["addition", "revision", "removal"])
def test_scoped_search_observes_one_snapshot_through_concurrent_change(tmp_path, monkeypatch, change):
    from concurrent.futures import ThreadPoolExecutor

    root, _, _ = _seed_memory_repo(tmp_path, num_cards=3)
    files = sorted((root.parent / "reading-memory/cards").rglob("*.json"))
    saved = files[-1].read_bytes()
    if change == "addition":
        files[-1].unlink()
    with open_index(root) as index:
        doc = index.docs[min(index.docs)]
    args = {"query": "chebyshev symmetry variance", "material": doc.material, "json": True,
            "session": SESSION, "mode": "lexical", "associate": True, "alternatives": True}
    before = material_search(_ctx(root), args).payload
    real = t1_ranking.rank_records
    reads = []
    original = ReadingStore.all_cards

    def snapshot(store):
        reads.append(1)
        return original(store)

    def update():
        with ReadingStore(root).locked(create=False):
            if change == "addition":
                files[-1].write_bytes(saved)
                files[-1].chmod(0o600)
            elif change == "revision":
                row = json.loads(saved)
                row["paraphrase"] = "Independent concurrent revision."
                files[-1].write_text(json.dumps(row))
            else:
                files[-1].unlink()

    def rank(*a, **kw):
        assert len(kw["card_rows"]) == 3 - (change == "addition")
        with ThreadPoolExecutor(1) as pool:
            pool.submit(update).result(timeout=5)
        return real(*a, **kw)

    monkeypatch.setattr(ReadingStore, "all_cards", snapshot)
    monkeypatch.setattr(t1_ranking, "rank_records", rank)
    during = material_search(_ctx(root), args).payload
    assert reads == [1]
    assert before == during


@pytest.mark.parametrize("view", [{"json": True}, {"json": True, "compact": True}, {"reply": "text"}])
def test_pages_only_matches_pages_and_bypasses_knowledge_and_private_reads(tmp_path, monkeypatch, view):
    from dataclasses import replace

    from retrieval_reference import SemanticStep
    from retrieval_reference import batch as oracle_batch
    from test_retrieval_reference import LEXICAL, POSTINGS, PUBLIC, READY

    from learning_os.app.handlers import materials
    from learning_os.store import loading

    root, _, _ = _seed_memory_repo(tmp_path, num_cards=2)
    args = {"query": "Chebyshev", "session": SESSION, "mode": "lexical", **view}
    discovery = material_search(_ctx(root), args)
    assert material_search(_ctx(root), dict(args, pages_only=False)) == discovery

    def unexpected(*args, **kwargs):
        pytest.fail("A page-only request performed discovery or private-memory work")

    for name in ("_search_cards", "_study_hit_cards", "_optional_leads"):
        monkeypatch.setattr(materials, name, unexpected)
    for name in ("rank_records", "build_unified_records", "CorpusDF", "RankingBatch"):
        monkeypatch.setattr(t1_ranking, name, unexpected)
    monkeypatch.setattr(loading, "load_retrieval_records", unexpected)
    monkeypatch.setattr(ReadingStore, "all_cards", unexpected)

    lookup_args = dict(args, pages_only=True)
    lookup = material_search(_ctx(root), lookup_args)
    assert lookup.payload["pages_only"] is True
    is_text = "reply" in view
    marker = lookup.text_view if is_text else lookup.payload
    prior = discovery.text_view if is_text else discovery.payload
    page_field = "rows" if is_text else "hits"
    assert marker[page_field]
    assert marker[page_field] == [{k: v for k, v in hit.items() if k != "cards"}
                                  for hit in prior[page_field]]
    guard_field = "digest16" if is_text else "observations_sha256"
    assert marker[guard_field] != prior[guard_field]
    assert not set(marker) & {"leads", "study", "associative", "complementary_leads", "lead_mode"}
    if is_text:
        assert "Pages only. Knowledge and reading memory were not searched." in material_search_text(marker)
    elif view.get("compact"):
        jsonschema.validate(lookup.payload, json.loads(
            (REPO_ROOT / "system/schema/material-search-compact.schema.json").read_text(),
        ))

    queries = ["Chebyshev", "variance", "Chebyshev"]
    items = material_search(_ctx(root), dict(lookup_args, hypotheses=queries[1:])).payload
    assert items["pages_only"] is True
    assert [item["result"] for item in items["items"]] == [
        material_search(_ctx(root), dict(lookup_args, query=query)).payload for query in queries
    ]
    error, expected, _ = oracle_batch(
        READY, PUBLIC, (replace(LEXICAL, intent="lookup"),) * len(queries),
        semantic_steps=(SemanticStep(None, None),) * len(queries), postings=POSTINGS,
    )
    assert error is None
    assert [item["result"]["pages_only"] for item in items["items"]] == [row.pages_only for row in expected]
    if not is_text:
        jsonschema.validate(items, json.loads((REPO_ROOT / "system/schema/material-search-batch.schema.json").read_text()))
    with pytest.raises(WriteRefused) as exc:
        material_search(_ctx(root), dict(lookup_args, expected_observations=prior[guard_field]))
    assert exc.value.gateway_code == "STALE_SNAPSHOT"
    assert material_search(_ctx(root), dict(lookup_args, expected_observations=marker[guard_field])) == lookup
    with pytest.raises(WriteRefused) as exc:
        material_search(_ctx(root), dict(args, offset=1, expected_observations=marker[guard_field]))
    assert exc.value.gateway_code == "STALE_SNAPSHOT"


@pytest.mark.parametrize("extra", [{"associate": True}, {"alternatives": True},
                                 {"navigation": "links"}, {"explore": "memory"}])
def test_pages_only_rejects_incompatible_form_before_loading(tmp_path, monkeypatch, extra):
    def unexpected(*args, **kwargs):
        pytest.fail("A bad lookup form loaded repository state")

    monkeypatch.setattr(OpContext, "repo", unexpected)
    with pytest.raises(WriteRefused) as exc:
        material_search(_ctx(tmp_path), {"query": "Chebyshev", "pages_only": True, **extra})
    assert exc.value.site == "material.search.bad-form"


def test_pages_only_unavailable_is_marked(tmp_path, monkeypatch):
    from learning_os.app.handlers import materials

    root, _, _ = _seed_memory_repo(tmp_path, num_cards=1)
    for path in (root / "generated/material-search").glob("index-*.sqlite3"):
        path.unlink()

    def unexpected(*args, **kwargs):
        pytest.fail("An unavailable page-only request accessed private cards")

    monkeypatch.setattr(materials, "_search_cards", unexpected)
    result = material_search(_ctx(root), {"query": "Chebyshev", "pages_only": True, "compact": True,
                                         "json": True, "session": SESSION})
    assert result.payload["status"] == "unavailable"
    assert result.payload["pages_only"] is True
    assert "study" not in result.payload


def test_cold_scoped_lookup_loads_no_note_or_dossier_population(tmp_path, monkeypatch):
    from learning_os.store import loading
    from learning_os.store.loading import curriculum

    root, _, relative, _ = _build_indexed_world(tmp_path)

    def unexpected(*args, **kwargs):
        pytest.fail("A cold lookup loaded an unrelated repository domain")

    for name in ("load_notes", "load_programs", "load_repo"):
        monkeypatch.setattr(loading, name, unexpected)
    for name in ("_load_material_synthesis", "_load_study_map"):
        monkeypatch.setattr(curriculum, name, unexpected)
    payload = material_search(_ctx(root), {
        "query": "Chebyshev", "pages_only": True, "json": True, "material": relative,
    }).payload
    assert payload["pages_only"] is True and payload["hits"]


def test_phase2_memory_explore_uses_prepared_context_with_exact_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 2: warm --explore memory hits PreparedSearchContext (0 load_repo / 0 route resolution)."""
    from learning_os.store.materials import retrieval_state, search_index

    repo_root, _handles, _sentinels = _seed_memory_repo(tmp_path, num_cards=4)

    # 1. Cold run populates PreparedSearchContext; compare against LOS_NO_PREPARED_STATE=1.
    monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    uncached_json = _explore(repo_root, mode="lexical")
    uncached_text = material_search(
        _ctx(repo_root),
        {"query": "chebyshev symmetry variance", "explore": "memory", "session": SESSION,
         "mode": "lexical", "reply": "text"},
    ).text_view
    monkeypatch.delenv("LOS_NO_PREPARED_STATE")

    cold_json = _explore(repo_root, mode="lexical")
    assert cold_json == uncached_json
    assert retrieval_state.lookup_prepared_search_context(repo_root).context is not None

    # 2. Warm run MUST NOT call load_repo() or resolve_route_material_files().
    monkeypatch.setattr(
        "learning_os.app.context.load_repo",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("unexpected load_repo")),
    )
    monkeypatch.setattr(
        search_index,
        "resolve_route_material_files",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("unexpected route resolution")),
    )
    warm_json = _explore(repo_root, mode="lexical")
    assert warm_json == uncached_json

    warm_text = material_search(
        _ctx(repo_root),
        {"query": "chebyshev symmetry variance", "explore": "memory", "session": SESSION,
         "mode": "lexical", "reply": "text"},
    ).text_view
    assert warm_text == uncached_text

    # 3. Scoped warm --explore memory (--material) matches uncached bit-for-bit too.
    with open_index(repo_root) as index:
        material = next(iter(sorted(doc.material for doc in index.docs.values())))
    warm_scoped = _explore(repo_root, mode="lexical", material=material)
    monkeypatch.undo()
    monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    uncached_scoped = _explore(repo_root, mode="lexical", material=material)
    assert warm_scoped == uncached_scoped

