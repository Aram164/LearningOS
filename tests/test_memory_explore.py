"""Explicit prose-free memory exploration tests (II-2C)."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import build_material_search_index as builder
import jsonschema
import material_text
import materials_manifest
import pytest
from conftest import build_mini_repo
from scenario_fixtures import FIXED_DAY, rich_world

from learning_os.adapters.study_broker import StudyBroker
from learning_os.app.context import OpContext
from learning_os.app.handlers.materials import material_search
from learning_os.app.study_replies import material_search_text
from learning_os.domain.failures import WriteRefused
from learning_os.domain.material_inventory import render_manifest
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
