"""Fixture-world tests for material.search and the self-describing FTS5 index (ADR-020)."""

from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from unittest.mock import patch

import jsonschema
import pytest
import yaml

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
TOOLS_DIR = REPO_ROOT / "tools"
for _p in (str(TESTS_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import build_material_search_index as builder  # noqa: E402
import material_outline  # noqa: E402
import material_text  # noqa: E402
import materials_manifest  # noqa: E402
from conftest import build_mini_repo  # noqa: E402
from repo_builders import run_los, write_minimal_pdf, write_yaml  # noqa: E402
from scenario_fixtures import FIXED_DAY, rich_world  # noqa: E402

from learning_os.app.context import OpContext  # noqa: E402
from learning_os.app.handlers import load_all  # noqa: E402
from learning_os.app.registry import REGISTRY  # noqa: E402
from learning_os.derive.projection.outputs import generate_all, write_outputs  # noqa: E402
from learning_os.domain.failures import NotFound, StaleSnapshot, WriteRefused  # noqa: E402
from learning_os.domain.material_inventory import render_manifest  # noqa: E402
from learning_os.store.loading import load_repo  # noqa: E402
from learning_os.store.materials import search_index  # noqa: E402
from learning_os.store.materials.search_index import (  # noqa: E402
    SCHEMA_VERSION,
    OutlineSection,
    build_expression,
    check_index_integrity,
    execute_search,
    expand_query_names,
    get_outline_base_dir,
    get_search_base_dir,
    load_outline,
    normalize_outline,
    open_index,
    outline_payload,
    parse_outline_payload,
    span_pages_for,
)

load_all()

needs_pdftotext = pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
# The real books lie beside the repository on Aram's Mac and are never uploaded.
needs_books = pytest.mark.skipif(
    not (REPO_ROOT.parent / "materials").is_dir(), reason="the real books are not on this machine",
)

RESPONSE_SCHEMA = json.loads(
    (REPO_ROOT / "system" / "schema" / "material-search.schema.json").read_text(encoding="utf-8")
)
DUMMY_SNAPSHOT = "sha256:" + "0" * 64


def _validate_response(payload: dict[str, object]) -> None:
    doc = dict(payload)
    doc.setdefault("snapshot_id", DUMMY_SNAPSHOT)
    jsonschema.validate(doc, RESPONSE_SCHEMA)


def _cached_pdf(world: Path, pdf: Path) -> tuple[str, int]:
    """(digest, page count) of a materials PDF, from its text-cache record."""
    import hashlib

    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    record = json.loads(
        (world / "generated" / ".text-cache" / sha / "index.json").read_text(encoding="utf-8")
    )
    return sha, int(record["pages"])


def _write_outline(
    world: Path, sha: str, page_total: int, sections: list[OutlineSection], status: str = "present"
) -> Path:
    base = get_outline_base_dir(world)
    base.mkdir(parents=True, exist_ok=True)
    target = base / f"{sha}.json"
    target.write_text(
        json.dumps(
            outline_payload(sha, "fixture.pdf", page_total, status, sections, "tests"), indent=1
        ),
        encoding="utf-8",
    )
    return target


def _write_page_outline(world: Path, pdf: Path) -> str:
    """One section per page, as a slide deck with per-slide bookmarks has."""
    sha, pages = _cached_pdf(world, pdf)
    _write_outline(
        world,
        sha,
        pages,
        [OutlineSection(f"Slide {page}", 0, (), page, page) for page in range(1, pages + 1)],
    )
    return sha


def _refresh_manifest_and_text_cache(root: Path) -> None:
    materials_dir = root.parent / "materials"
    manifest = materials_manifest.build(materials_dir)
    manifest["captured"] = FIXED_DAY
    manifest_path = root / "records" / "materials-manifest.yaml"
    manifest_path.write_text(render_manifest(manifest), encoding="utf-8")

    cache_dir = root / "generated" / ".text-cache"
    rc = material_text.main(
        [
            "--cache-dir",
            str(cache_dir),
            "--manifest",
            str(manifest_path),
            "--materials-root",
            str(materials_dir),
        ]
    )
    assert rc == 0


@pytest.fixture(scope="module")
def _template_world() -> Path:
    """Build the rich_world + text-cache + FTS5 index once per module."""
    container = Path(tempfile.mkdtemp(prefix="los-mat-search-tpl-"))
    root = build_mini_repo(container)
    rich_world(root, wide=True)
    if shutil.which("pdftotext") is not None:
        _refresh_manifest_and_text_cache(root)
        builder.build_index_generation(root)
    yield root
    shutil.rmtree(container, ignore_errors=True)


@pytest.fixture
def world(tmp_path: Path, _template_world: Path) -> Path:
    """Copy the pre-built fixture world into a fresh per-test directory."""
    dest = tmp_path / "LearningOS"
    shutil.copytree(_template_world.parent, dest)
    return dest / "repository"


def test_one_expression_asks_for_phrase_all_words_and_any_word() -> None:
    """Terms are escaped, and filler words count only inside the phrase."""
    assert build_expression("der Beweis für die vollständige Induktion").split(" OR ") == [
        '"der beweis für die vollständige induktion"',
        '"beweis für die vollständige induktion"',
        '("beweis" AND "vollständige" AND "induktion")',
        '"beweis"', '"vollständige"', '"induktion"',
    ]
    assert '"""' not in build_expression('lim sup_{n -> \\infty} a_n <= "M"')
    assert build_expression("Chebyshev") == '"chebyshev"'
    # A question of nothing but filler words still asks for something.
    assert '"der die das"' in build_expression("der die das")


@needs_pdftotext
def test_build_search_and_span_reference_integration(world: Path) -> None:
    """Row 1 (L5, D17, N1): build -> search ok; span_reference resolves through material.span --extract."""
    ctx_search = OpContext(
        root=world,
        operation="material.search",
        channel="cli",
        invocation="query",
        gateway=None,
    )
    outcome = REGISTRY["material.search"].handler(ctx_search, {"query": "Chebyshev", "limit": 5})
    assert outcome is not None
    payload = outcome.payload
    _validate_response(payload)

    assert payload["status"] == "ok"
    assert payload["contract"] == "material-search-v1"
    assert payload["schema_version"] == 1
    assert len(payload["hits"]) >= 1

    hit = payload["hits"][0]
    assert hit["rank"] == 1
    assert hit["page"] == 19
    assert hit["material"] == "source-demo-book/lecture-01.pdf"
    assert hit["is_mapped"] is True
    assert hit["bindings_total"] >= 1
    assert "source_id" not in hit

    span_ref = hit["span_reference"]
    assert span_ref is not None
    assert span_ref["pages"] == "pdf p. 19"
    assert span_ref["extract"] is True
    assert span_ref["file_sha256"] == f"sha256:{hit['sha256']}"

    ctx_span = OpContext(
        root=world,
        operation="material.span",
        channel="cli",
        invocation="query",
        gateway=None,
    )
    span_res = REGISTRY["material.span"].handler(
        ctx_span,
        {
            "unit_id": span_ref["unit"],
            "route_id": span_ref["route"],
            "pages": span_ref["pages"],
            "extract": span_ref["extract"],
        },
    )
    assert span_res is not None
    spans = span_res.payload["spans"]
    assert len(spans) == 1
    assert "Chebyshev squares the deviation bound" in spans[0]["excerpt"]


@needs_pdftotext
def test_index_survives_projection_publication(world: Path) -> None:
    """Row 2 (B1, D15): build -> projection publication -> index file intact -> search ok."""
    before_files = sorted(p.name for p in get_search_base_dir(world).iterdir())
    assert any(name.startswith("index-") for name in before_files)

    repo = load_repo(world)
    write_outputs(repo, generate_all(repo, generated_at="T1"))

    after_files = sorted(p.name for p in get_search_base_dir(world).iterdir())
    assert before_files == after_files

    res = execute_search(world, "Chebyshev", limit=5)
    _validate_response(res.to_dict())
    assert res.status == "ok"
    assert len(res.hits) == 1


@needs_pdftotext
def test_bound_pdf_replaced_excludes_old_hits_and_reports_coverage(world: Path) -> None:
    """Row 3 (B4, snapshot): bound PDF replaced -> old hits excluded and route appears in coverage."""
    res_before = execute_search(world, "Chebyshev", limit=5)
    assert res_before.status == "ok"
    assert len(res_before.hits) == 1
    old_sha = res_before.hits[0]["sha256"]

    lecture_pdf = world.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    write_minimal_pdf(lecture_pdf, ["Replacement lecture page one without old keywords"])

    res_after = execute_search(world, "Chebyshev", limit=5)
    _validate_response(res_after.to_dict())
    assert res_after.status == "ok"
    assert all(h["sha256"] != old_sha for h in res_after.hits)
    assert res_after.hits == []

    unindexed = res_after.coverage["unindexed_route_materials"]
    assert any(
        item["material"] == "source-demo-book/lecture-01.pdf"
        and item["reason"] == "not-in-text-cache"
        for item in unindexed
    )
    assert res_after.coverage["scope_complete"] is False


@needs_pdftotext
def test_canonical_write_keeps_matches_text_cache_true(world: Path) -> None:
    """Row 4 (B4, over-invalidation): canonical write + projection rebuild -> matches_text_cache stays true."""
    repo_before = load_repo(world)
    note_path = repo_before.notes["note-demo"].path
    note_path.write_text(
        note_path.read_text(encoding="utf-8") + "\nAdditional learner sentence.\n",
        encoding="utf-8",
    )
    # Also add a non-PDF working file under materials/
    (world.parent / "materials" / "scratch-notes.md").write_text(
        "# Working notes\n", encoding="utf-8"
    )
    repo = load_repo(world)
    write_outputs(repo, generate_all(repo, generated_at="T2"))

    res = execute_search(world, "Chebyshev", limit=5)
    _validate_response(res.to_dict())
    assert res.status == "ok"
    assert res.freshness == {"matches_text_cache": True, "changed_shas": []}
    assert len(res.hits) == 1


@needs_pdftotext
def test_cache_entry_added_serves_results_with_matches_text_cache_false(
    world: Path,
) -> None:
    """Row 5 (D6): cache entry added -> results still served (status ok), matches_text_cache false."""
    extra_sha = "e" * 64
    extra_dir = world / "generated" / ".text-cache" / extra_sha
    extra_dir.mkdir(parents=True)
    (extra_dir / "index.json").write_text(
        json.dumps({"sha256": extra_sha, "pages": 1, "extractor": "page-text-1"}),
        encoding="utf-8",
    )

    res = execute_search(world, "Chebyshev", limit=5)
    _validate_response(res.to_dict())
    assert res.status == "ok"
    assert len(res.hits) == 1
    assert res.freshness["matches_text_cache"] is False
    assert extra_sha in res.freshness["changed_shas"]


def test_missing_meta_and_incompatible_schema_or_tokenizer(tmp_path: Path) -> None:
    """Row 6 (B4, fail-open): missing index, missing meta, wrong schema_version or tokenizer."""
    res_missing = execute_search(tmp_path, "Chebyshev")
    _validate_response(res_missing.to_dict())
    assert res_missing.status == "unavailable"
    assert res_missing.reason == "index_missing"

    # 1. Database without schema_version in meta -> index_corrupt
    db_missing_meta = tmp_path / "index-1111111111111111.sqlite3"
    con = sqlite3.connect(str(db_missing_meta))
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);")
    con.execute("INSERT INTO meta VALUES ('tokenizer', 'unicode61 remove_diacritics 2');")
    con.commit()
    con.close()
    res_corrupt = execute_search(tmp_path, "Chebyshev", index_path=db_missing_meta)
    _validate_response(res_corrupt.to_dict())
    assert res_corrupt.status == "unavailable"
    assert res_corrupt.reason == "index_corrupt"

    # 2. Database with wrong schema_version -> index_incompatible
    db_incompat = tmp_path / "index-2222222222222222.sqlite3"
    con = sqlite3.connect(str(db_incompat))
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);")
    meta_rows = {
        "schema_version": "99",
        "tokenizer": "unicode61 remove_diacritics 2",
        "fingerprint": "2" * 64,
        "extractor": "page-text-1",
        "built_at": "2026-11-08T00:00:00Z",
        "documents_indexed": "0",
        "documents_total": "0",
        "documents_without_text": "0",
        "pages_indexed": "0",
        "pages_without_text": "0",
        "pages_total": "0",
    }
    con.executemany("INSERT INTO meta VALUES (?, ?);", list(meta_rows.items()))
    con.commit()
    con.close()
    res_incompat = execute_search(tmp_path, "Chebyshev", index_path=db_incompat)
    _validate_response(res_incompat.to_dict())
    assert res_incompat.status == "unavailable"
    assert res_incompat.reason == "index_incompatible"

    # 3. Database with wrong tokenizer -> index_incompatible
    con = sqlite3.connect(str(db_incompat))
    con.execute("UPDATE meta SET value = ? WHERE key = 'schema_version';", (str(SCHEMA_VERSION),))
    con.execute("UPDATE meta SET value = 'porter' WHERE key = 'tokenizer';")
    con.commit()
    con.close()
    res_tok = execute_search(tmp_path, "Chebyshev", index_path=db_incompat)
    _validate_response(res_tok.to_dict())
    assert res_tok.status == "unavailable"
    assert res_tok.reason == "index_incompatible"


@needs_pdftotext
def test_corrupted_cache_page_excluded_before_build(world: Path) -> None:
    """Row 7 (B4, cache validation): page corrupted before build -> entry excluded and reported."""
    res_initial = execute_search(world, "Chebyshev", limit=5)
    lecture_sha = str(res_initial.hits[0]["sha256"])

    page_19 = world / "generated" / ".text-cache" / lecture_sha / "pp-0019.txt"
    page_19.write_text("CORRUPTED_PROBE_TOKEN_B4\n", encoding="utf-8")

    # Rebuild without --force: fingerprint changes because lecture_sha becomes excluded
    builder.build_index_generation(world, force=False)

    res_probe = execute_search(world, "CORRUPTED_PROBE_TOKEN_B4", limit=5)
    _validate_response(res_probe.to_dict())
    assert res_probe.status == "ok"
    assert res_probe.hits == []
    assert any(
        ex["sha256"] == lecture_sha and ex["reason"] == "cache-entry-invalid"
        for ex in res_probe.coverage["excluded_cache_entries"]
    )
    assert any(
        u["sha256"] == lecture_sha and u["reason"] == "cache-entry-invalid"
        for u in res_probe.coverage["unindexed_route_materials"]
    )


@needs_pdftotext
def test_zero_filled_or_damaged_db_returns_ok_or_index_corrupt_json(
    world: Path,
) -> None:
    """Row 8 (H3, D14): zero-filled or damaged region -> ok or index_corrupt, always valid JSON."""
    fp, active_db, _meta = check_index_integrity(world)
    assert fp.startswith(active_db.stem.removeprefix("index-"))

    # 1. Overwrite mid-file / FTS shadow data and header
    raw_bytes = active_db.read_bytes()

    # Overwrite header -> index_corrupt via both execute_search and CLI
    active_db.write_bytes(b"X" * 100 + raw_bytes[100:])
    res_hdr = execute_search(world, "Chebyshev")
    _validate_response(res_hdr.to_dict())
    assert res_hdr.status == "unavailable"
    assert res_hdr.reason == "index_corrupt"

    cli_proc = run_los(world, "material-search", "Chebyshev", "--json")
    assert cli_proc.returncode == 0
    cli_payload = json.loads(cli_proc.stdout)
    _validate_response(cli_payload)
    assert cli_payload["status"] == "unavailable"
    assert cli_payload["reason"] == "index_corrupt"

    assert builder.main(["--root", str(world), "--check"]) == 1

    # 2. Restore DB, then corrupt FTS5 _data shadow table so connect() succeeds but MATCH fails
    active_db.write_bytes(raw_bytes)
    con = sqlite3.connect(str(active_db))
    con.execute("DELETE FROM material_fts_data;")
    con.commit()
    con.close()

    res_fts = execute_search(world, "Chebyshev")
    _validate_response(res_fts.to_dict())
    assert res_fts.status in ("ok", "unavailable")
    if res_fts.status == "unavailable":
        assert res_fts.reason == "index_corrupt"


@needs_pdftotext
def test_os_replace_failure_preserves_old_index_and_busy_lock_exits_3(
    world: Path,
) -> None:
    """Row 9 (M1, L4): os.replace fails -> old index still served; busy lock -> exit 3."""
    active_db = open_index(world).db_path

    with patch("build_material_search_index.os.replace", side_effect=OSError(28, "ENOSPC")):
        with pytest.raises(OSError):
            builder.build_index_generation(world, force=True)

    assert active_db.is_file()
    leftovers = [
        p.name for p in get_search_base_dir(world).iterdir() if p.name.startswith(".build-")
    ]
    assert leftovers == []

    res = execute_search(world, "Chebyshev", limit=5)
    assert res.status == "ok"
    assert len(res.hits) == 1

    # Busy lock exits 3 and deletes nothing
    lock_path = get_search_base_dir(world) / ".build.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        rc = builder.main(["--root", str(world), "--force"])
        assert rc == 3
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert active_db.is_file()


@needs_pdftotext
def test_shared_pdf_across_units_and_sql_pre_limit_filtering(world: Path) -> None:
    """Row 10 (H1, D8): two units share one PDF; > 3*limit matches outside filter."""
    # Bind unit-demo-l02's route in source-map.yaml to the same lecture-01.pdf as unit-demo-l01
    smap_path = world / "curriculum" / "modules" / "module-demo" / "source-map.yaml"
    smap = yaml.safe_load(smap_path.read_text(encoding="utf-8"))
    for src in smap.get("sources", []):
        for route in src.get("unit_routes", []):
            if route.get("unit_id") == "unit-demo-l02":
                route["id"] = "route-demo-l02-shared"
                route["locator"] = "lecture-01.pdf"
    write_yaml(smap_path, smap)

    # Create an unbound distraction PDF with 20 pages (> 3 * limit for limit=5) matching "Expected"
    distractor_pdf = world.parent / "materials" / "source-demo-book" / "distractor.pdf"
    write_minimal_pdf(
        distractor_pdf,
        [f"Expected Expected Expected Expected distractor page {i}" for i in range(1, 21)],
    )
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world, force=True)
    # Hits are section groups: per-page sections keep every matching page its
    # own group, so the distractor's 20 sections still crowd a limit of 5 and
    # only a filter applied inside SQL before LIMIT can surface lecture-01.
    lecture_pdf = world.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    _write_page_outline(world, lecture_pdf)
    _write_page_outline(world, distractor_pdf)

    # Unfiltered search at limit=5 is dominated by distractor.pdf
    res_unfiltered = execute_search(world, "Expected", limit=5)
    assert res_unfiltered.status == "ok"
    assert any(h["material"].endswith("distractor.pdf") for h in res_unfiltered.hits)

    # Filtered by the second unit sharing lecture-01.pdf: returns 5 hits from lecture-01.pdf
    res_u2 = execute_search(world, "Expected", limit=5, unit_id="unit-demo-l02")
    _validate_response(res_u2.to_dict())
    assert res_u2.status == "ok"
    assert len(res_u2.hits) == 5
    for hit in res_u2.hits:
        assert hit["material"] == "source-demo-book/lecture-01.pdf"
        assert hit["bindings_total"] >= 2
        units_bound = {b["unit"] for b in hit["bindings"]}
        assert {"unit-demo-l01", "unit-demo-l02"}.issubset(units_bound)

    # Unknown unit / module refuses with NotFound
    with pytest.raises(NotFound) as exc_u:
        execute_search(world, "Expected", unit_id="unit-does-not-exist")
    assert exc_u.value.site == "material.search.unknown-unit"

    with pytest.raises(NotFound) as exc_m:
        execute_search(world, "Expected", module_id="module-does-not-exist")
    assert exc_m.value.site == "material.search.unknown-module"


@needs_pdftotext
def test_schema_refusals_term_cap_and_vm_step_budget(world: Path) -> None:
    """Row 11 (M3, D10): schema refusals, 32-term cap, and VM-step budget backstop."""
    with pytest.raises(WriteRefused) as exc_empty:
        execute_search(world, "   ")
    assert exc_empty.value.site == "material.search.empty-query"

    with pytest.raises(WriteRefused) as exc_long:
        execute_search(world, "x" * 501)
    assert exc_long.value.site == "material.search.query-too-long"

    with pytest.raises(WriteRefused) as exc_off:
        execute_search(world, "Expected", offset=201)
    assert exc_off.value.site == "material.search.offset-too-large"

    with pytest.raises(WriteRefused) as exc_lim:
        execute_search(world, "Expected", limit=51)
    assert exc_lim.value.site == "material.search.offset-too-large"

    with pytest.raises(WriteRefused) as exc_terms:
        execute_search(world, " ".join(f"term{i}" for i in range(33)))
    assert exc_terms.value.site == "material.search.too-many-terms"

    with pytest.raises(WriteRefused) as exc_budget:
        execute_search(world, "Expected", vm_step_budget=1)
    assert exc_budget.value.site == "material.search.query-too-expensive"


@needs_pdftotext
def test_nfd_input_punctuation_refusal_has_more_and_deterministic_order(
    world: Path,
) -> None:
    """Row 12 (L1-L3, D11, D12): NFD input, punctuation-only refusal, has_more, deterministic paging."""
    with pytest.raises(WriteRefused) as exc_punct:
        execute_search(world, "?!...")
    assert exc_punct.value.site == "material.search.no-terms"

    # Inject a diaeresis token into page 1 of lecture-01 cache and rebuild to test NFC vs NFD
    res0 = execute_search(world, "Chebyshev", limit=1)
    lecture_sha = str(res0.hits[0]["sha256"])
    cache_dir = world / "generated" / ".text-cache"
    p1_path = cache_dir / lecture_sha / "pp-0001.txt"
    p1_path.write_text(
        p1_path.read_text(encoding="utf-8") + "\nÜbung zur Induktion\n",
        encoding="utf-8",
    )
    # Update pages_sha256 in index.json so cache entry stays valid
    idx_file = cache_dir / lecture_sha / "index.json"
    idx_data = json.loads(idx_file.read_text(encoding="utf-8"))
    del idx_data["pages_sha256"]
    idx_file.write_text(json.dumps(idx_data), encoding="utf-8")
    material_text._heal_index(cache_dir, lecture_sha, int(idx_data["pages"]))
    builder.build_index_generation(world, force=True)

    nfc_res = execute_search(world, unicodedata.normalize("NFC", "Übung"), limit=5)
    nfd_res = execute_search(world, unicodedata.normalize("NFD", "Übung"), limit=5)
    assert len(nfc_res.hits) == 1
    assert [(h["sha256"], h["page"]) for h in nfc_res.hits] == [
        (h["sha256"], h["page"]) for h in nfd_res.hits
    ]

    # Paging and deterministic order across pages 1-3 at limit=5 vs one call at limit=15.
    # Per-page sections make each matching page its own group (one hit each).
    _write_page_outline(world, world.parent / "materials" / "source-demo-book" / "lecture-01.pdf")
    one_15 = execute_search(world, "Expected", limit=15, offset=0)
    assert len(one_15.hits) == 15
    assert one_15.has_more is True

    paged_15 = []
    for off in (0, 5, 10):
        page_res = execute_search(
            world,
            "Expected",
            limit=5,
            offset=off,
            expected_observations_arg=None if off == 0 else one_15.observations_sha256,
        )
        _validate_response(page_res.to_dict())
        assert page_res.has_more is True
        paged_15.extend((h["sha256"], h["page"]) for h in page_res.hits)

    assert [(h["sha256"], h["page"]) for h in one_15.hits] == paged_15

    # Final page (20 pages contain "Expected" out of 24)
    tail_res = execute_search(
        world, "Expected", limit=10, offset=15, expected_observations_arg=one_15.observations_sha256
    )
    assert len(tail_res.hits) == 5
    assert tail_res.has_more is False


@needs_pdftotext
def test_open_reader_survives_prune_and_search_writes_no_file(world: Path) -> None:
    """Row 13 (pinning, read-only): an open reader survives a prune; a search writes no file."""
    reader_a = open_index(world)
    db_a = reader_a.db_path
    con_a = reader_a.connect()

    # Read-only mode enforced
    with pytest.raises(sqlite3.OperationalError):
        con_a.execute("CREATE TABLE mutation_attempt (id INT);")

    # Add a new PDF and rebuild so a new index-<F16>.sqlite3 is published and db_a is pruned
    log = db_a.parent / "refresh.log"
    log.write_text("progress")
    pictures = db_a.parent / "pictures"
    pictures.mkdir(exist_ok=True)
    extra_pdf = world.parent / "materials" / "source-demo-book" / "extra.pdf"
    write_minimal_pdf(extra_pdf, ["Extra generation beta content"])
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world, force=True)

    assert log.read_text() == "progress" and pictures.is_dir()
    assert not db_a.exists()
    # Open reader_a still queries the unlinked inode cleanly
    rows_a = con_a.execute(
        "SELECT count(*) FROM material_fts WHERE material_fts MATCH '\"Chebyshev\"';"
    ).fetchone()
    assert rows_a[0] == 1
    reader_a.close()

    # Snapshot all file mtimes and paths before search; verify search writes nothing
    def _tree_state(base: Path) -> dict[str, int]:
        return {
            str(p.relative_to(base)): p.stat().st_mtime_ns
            for p in sorted(base.rglob("*"))
            if p.is_file()
        }

    before_state = _tree_state(world.parent)
    res_b = execute_search(world, "Extra", limit=5)
    after_state = _tree_state(world.parent)
    assert res_b.status == "ok"
    assert len(res_b.hits) == 1
    assert before_state == after_state


@needs_pdftotext
def test_legacy_cache_records_labeled_and_empty_index_refused(
    world: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Legacy cache entries (missing pages_sha256) are labeled 'legacy — run --refresh',
    and the builder refuses to publish when no valid cache record remains.
    """
    res_initial = execute_search(world, "Chebyshev", limit=5)
    lecture_sha = str(res_initial.hits[0]["sha256"])
    cache_dir = world / "generated" / ".text-cache"

    # Add a second valid PDF so one valid record remains when lecture_sha is made legacy
    second_pdf = world.parent / "materials" / "source-demo-book" / "second-valid.pdf"
    write_minimal_pdf(second_pdf, ["Second valid textbook page"])
    _refresh_manifest_and_text_cache(world)

    # Strip pages_sha256 from lecture_sha's index.json to simulate a pre-refresh legacy record
    lecture_idx = cache_dir / lecture_sha / "index.json"
    lecture_data = json.loads(lecture_idx.read_text(encoding="utf-8"))
    del lecture_data["pages_sha256"]
    lecture_idx.write_text(json.dumps(lecture_data), encoding="utf-8")

    builder.build_index_generation(world, force=True)
    res_mixed = execute_search(world, "Second", limit=5)
    _validate_response(res_mixed.to_dict())
    assert res_mixed.status == "ok"
    assert any(
        ex["sha256"] == lecture_sha and ex["reason"] == "legacy — run --refresh"
        for ex in res_mixed.coverage["excluded_cache_entries"]
    )
    assert any(
        u["sha256"] == lecture_sha and u["reason"] == "legacy — run --refresh"
        for u in res_mixed.coverage["unindexed_route_materials"]
    )

    # Now make every cache entry legacy (no pages_sha256) -> builder must refuse to publish
    active_db = open_index(world).db_path
    for entry in cache_dir.iterdir():
        idx = entry / "index.json"
        if idx.is_file():
            data = json.loads(idx.read_text(encoding="utf-8"))
            data.pop("pages_sha256", None)
            idx.write_text(json.dumps(data), encoding="utf-8")

    capsys.readouterr()
    rc = builder.main(["--root", str(world), "--force"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "legacy — run --refresh" in captured.err
    assert active_db.is_file()


def test_outline_normalization_owns_pages_and_keeps_ancestors() -> None:
    """The last heading on a page owns it; ancestors come from outline order."""
    rows = [
        (0, "Front matter", 1),
        (0, "6 Probability", 10),
        (1, "6.1 Big idea", 11),
        (1, "6.2 Fundamentals", 12),
        (2, "6.2.1  Bayes\u2019 Theorem", 14),
        (2, "6.2.2 Prediction", 17),
        (1, "dangling", None),  # unresolvable destination: dropped
        (1, "out of range", 99),  # outside the document: dropped
        (0, "", 18),  # untitled: dropped
        (0, "7 Errors", 20),
        (1, "7.1 Same page child", 20),  # same start page: the later row owns it
    ]
    status, sections = normalize_outline(rows, 25)
    assert status == "present"
    owned = [(row.title, row.start_page, row.end_page) for row in sections]
    assert owned == [
        ("Front matter", 1, 9),
        ("6 Probability", 10, 10),
        ("6.1 Big idea", 11, 11),
        ("6.2 Fundamentals", 12, 13),
        ("6.2.1 Bayes\u2019 Theorem", 14, 16),
        ("6.2.2 Prediction", 17, 19),
        ("7.1 Same page child", 20, 25),
    ]
    bayes = sections[4]
    assert bayes.level == 2 and bayes.path == ("6 Probability", "6.2 Fundamentals")
    assert normalize_outline([], 10) == ("absent", [])
    assert normalize_outline([(0, "x", None), (0, "y", 50)], 10) == ("unusable", [])

    record = search_index.OutlineRecord("present", 25, tuple(sections[1:]))
    assert record.locate(3) == (None, "before-first-heading")
    assert record.locate(15) == (3, None)
    assert search_index.OutlineRecord("absent", 25).locate(3) == (None, "no-outline")
    assert search_index.OutlineRecord("not-harvested").locate(3) == (None, "not-harvested")

    # The widest range equals material-span's page cap, and grows only
    # through neighbouring matched pages.
    from learning_os.store.materials.slices import MAX_SLICE_PAGES

    assert search_index.MAX_SPAN_PAGES == MAX_SLICE_PAGES
    assert span_pages_for(288, [287, 288, 289]) == "pdf pp. 287-289"
    assert span_pages_for(288, [288, 300]) == "pdf p. 288"
    assert span_pages_for(5, [1, 3, 5, 7]) == "pdf pp. 1-7"
    assert span_pages_for(1, list(range(1, 60))) == "pdf pp. 1-20"


def test_outline_payload_validation_fails_closed() -> None:
    sha = "a" * 64
    good = outline_payload(
        sha,
        "x.pdf",
        10,
        "present",
        [OutlineSection("One", 0, (), 1, 4), OutlineSection("Two", 0, (), 5, 10)],
        "tests",
    )
    assert parse_outline_payload(good, sha) is not None
    assert parse_outline_payload(good, "b" * 64) is None
    for mutate in (
        lambda d: d.update(schema_version=True),
        lambda d: d.update(normalizer="material-outline-0"),
        lambda d: d.update(status="mystery"),
        lambda d: d.update(status="absent"),  # sections contradict status
        lambda d: d["sections"][1].update(start_page=4),  # overlap
        lambda d: d["sections"][1].update(end_page=11),  # beyond the page count
        lambda d: d["sections"][0].update(level=-1),
        lambda d: d["sections"][0].update(path="not-a-list"),
        lambda d: d["sections"][0].update(title=""),
    ):
        broken = json.loads(json.dumps(good))
        mutate(broken)
        assert parse_outline_payload(broken, sha) is None, broken


def test_query_names_expand_only_on_an_exact_concept_name() -> None:
    concepts = {
        "concept-bayes-theorem": {
            "label": "Bayes' theorem",
            "aliases": ["Satz von Bayes", "Bayes rule"],
        },
        "concept-other": {"label": "Other", "aliases": ["PDF"]},
    }
    names, ids = expand_query_names("Satz  von BAYES", concepts)
    assert ids == ["concept-bayes-theorem"]
    assert names == ["satz von bayes", "bayes theorem", "bayes rule"]
    assert expand_query_names("Bayes theorem", concepts)[0] == [
        "bayes theorem",
        "satz von bayes",
        "bayes rule",
    ]
    # A concept name inside a longer question is not a request for the concept.
    assert expand_query_names("Satz von Bayes Beispiel", concepts) == (
        ["satz von bayes beispiel"],
        [],
    )
    assert expand_query_names("pdf", None) == (["pdf"], [])
    # Another registered name of the concept is one more phrase in the same expression.
    assert build_expression("Satz von Bayes", []) == build_expression("Satz von Bayes")
    assert build_expression("Erwartungswert", ["expected value"]) == '"expected value" OR "erwartungswert"'


@needs_pdftotext
def test_hits_group_by_outline_section_with_explicit_unsectioned_groups(world: Path) -> None:
    """One hit per section group; pages before the first heading and pages of
    documents without an outline each stand for themselves, with a reason."""
    lecture = world.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    lecture_sha, pages = _cached_pdf(world, lecture)
    _write_outline(
        world,
        lecture_sha,
        pages,
        [
            OutlineSection("1 Expectation", 0, (), 3, 9),
            OutlineSection("2 Tail bounds", 0, (), 10, 24),
        ],
    )
    res = execute_search(world, "Expected value", limit=10)
    _validate_response(res.to_dict())
    groups = [
        (
            h["section"]["title"] if h["section"] else None,
            h["unsectioned"],
            h["pages"],
            h["pages_total"],
        )
        for h in res.hits
    ]
    assert sorted(groups, key=lambda group: group[2]) == [
        (None, "before-first-heading", [1], 1),
        (None, "before-first-heading", [2], 1),
        ("1 Expectation", None, [3, 4, 5, 6, 7, 8, 9], 7),
        ("2 Tail bounds", None, list(range(10, 21)), 11),
    ]
    assert [h["rank"] for h in res.hits] == [1, 2, 3, 4]
    for hit in res.hits:
        assert hit["page"] in hit["pages"]
        assert (hit["section"] is None) != (hit["unsectioned"] is None)
        # span_reference still opens the best page, as before grouping.
        assert hit["span_reference"]["pages"] == f"pdf p. {hit['page']}"
    tail = next(h for h in res.hits if h["section"] and h["section"]["title"] == "2 Tail bounds")
    assert tail["section"] == {
        "title": "2 Tail bounds",
        "level": 0,
        "path": [],
        "start_page": 10,
        "end_page": 24,
    }
    assert tail["span_pages"] == "pdf pp. 10-20"

    # A cache file that fails validation, an outline-less document, and a
    # digest never harvested each say so.
    outline_file = get_outline_base_dir(world) / f"{lecture_sha}.json"
    outline_file.write_text("{not json", encoding="utf-8")
    assert {h["unsectioned"] for h in execute_search(world, "Expected", limit=5).hits} == {
        "cache-invalid"
    }
    assert load_outline(world, lecture_sha).status == "cache-invalid"
    _write_outline(world, lecture_sha, pages, [], status="absent")
    assert {h["unsectioned"] for h in execute_search(world, "Expected", limit=5).hits} == {
        "no-outline"
    }
    outline_file.unlink()
    # A book without bookmarks shows its pages, not one page for all of them.
    only = execute_search(world, "Expected", limit=25).hits
    assert [(h["unsectioned"], h["pages_total"]) for h in only] == [("not-harvested", 1)] * 20
    assert sorted(h["page"] for h in only) == list(range(1, 21))


@needs_pdftotext
def test_group_paging_is_stable_across_offsets(world: Path) -> None:
    """limit/offset count groups over one fixed scan: no group repeats or moves."""
    lecture = world.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    lecture_sha, pages = _cached_pdf(world, lecture)
    _write_outline(
        world,
        lecture_sha,
        pages,
        [
            OutlineSection(f"Part {i}", 0, (), start, min(start + 2, pages))
            for i, start in enumerate(range(1, pages + 1, 3), start=1)
        ],
    )
    whole = execute_search(world, "Expected", limit=50)
    keys = [(h["sha256"], h["section"]["title"]) for h in whole.hits]
    assert len(keys) == len(set(keys)) == 7 and whole.has_more is False
    paged: list[tuple[str, str]] = []
    for offset in range(0, 7, 2):
        window = execute_search(
            world,
            "Expected",
            limit=2,
            offset=offset,
            expected_observations_arg=None if offset == 0 else whole.observations_sha256,
        )
        _validate_response(window.to_dict())
        assert window.has_more is (offset + 2 < 7)
        assert [h["rank"] for h in window.hits] == list(
            range(offset + 1, offset + 1 + len(window.hits))
        )
        paged.extend((h["sha256"], h["section"]["title"]) for h in window.hits)
    assert paged == keys
    assert sum(h["pages_total"] for h in whole.hits) == 20


@needs_pdftotext
def test_scan_cap_bounds_candidates_and_reports_truncation(
    world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_page_outline(world, world.parent / "materials" / "source-demo-book" / "lecture-01.pdf")
    full = execute_search(world, "Expected", limit=50)
    assert full.scan_truncated is False and len(full.hits) == 20
    monkeypatch.setattr(search_index, "SCAN_PAGE_CAP", 6)
    capped = execute_search(world, "Expected", limit=50)
    _validate_response(capped.to_dict())
    assert capped.scan_truncated is True and capped.has_more is False
    assert [h["page"] for h in capped.hits] == [h["page"] for h in full.hits[:6]]


@needs_pdftotext
def test_concept_alias_finds_the_same_material_in_both_languages(world: Path) -> None:
    """`Erwartungswert` (alias) and `Expected value` (label) find the same pages."""
    german = world.parent / "materials" / "source-demo-book" / "skript-de.pdf"
    write_minimal_pdf(
        german, ["Der Erwartungswert gewichtet jedes Ergebnis", "Varianz und Streuung"]
    )
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world, force=True)

    by_alias = execute_search(world, "Erwartungswert", limit=50)
    by_label = execute_search(world, "Expected value", limit=50)
    for res in (by_alias, by_label):
        _validate_response(res.to_dict())
        assert res.expansion is not None
        assert res.expansion["concepts"] == ["concept-expected-value"]
    assert by_alias.expansion["names"] == ["erwartungswert", "expected value"]
    assert by_label.expansion["names"] == ["expected value", "erwartungswert"]
    found = {h["material"] for h in by_alias.hits}
    assert {"source-demo-book/skript-de.pdf", "source-demo-book/lecture-01.pdf"} <= found
    assert {h["material"] for h in by_label.hits} == found

    # No exact concept name, no expansion: the German page stays out of reach.
    plain = execute_search(world, "Erwartungswert gewichtet", limit=50)
    assert plain.expansion is None
    assert {h["material"] for h in plain.hits} == {"source-demo-book/skript-de.pdf"}


@needs_pdftotext
def test_material_outline_tool_harvests_bookmarks_and_skips_changed_bytes(world: Path) -> None:
    from pypdf import PdfReader, PdfWriter

    lecture = world.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    writer = PdfWriter(clone_from=PdfReader(str(lecture)))
    chapter = writer.add_outline_item("1 Expectation", 0)
    writer.add_outline_item("1.1 Weights", 1, parent=chapter)
    writer.add_outline_item("2 Bounds", 16)
    with lecture.open("wb") as handle:
        writer.write(handle)
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world, force=True)
    sha, pages = _cached_pdf(world, lecture)

    paths = {
        "text_cache": world / "generated" / ".text-cache",
        "outline_dir": get_outline_base_dir(world),
        "materials_root": world.parent / "materials",
    }
    pending = material_outline.run(refresh=False, **paths)
    assert pending["outcomes"].get("not-harvested", 0) >= 1
    first = material_outline.run(refresh=True, **paths)
    assert first["outcomes"]["written-present"] == 1
    record = load_outline(world, sha)
    assert [(s.title, s.path, s.start_page, s.end_page) for s in record.sections] == [
        ("1 Expectation", (), 1, 1),
        ("1.1 Weights", ("1 Expectation",), 2, 16),
        ("2 Bounds", (), 17, pages),
    ]
    assert material_outline.main(["--check", "--repo", str(world)]) == 0
    again = material_outline.run(refresh=True, **paths)
    assert not any(name.startswith("written") for name in again["outcomes"])

    hit = execute_search(world, "Chebyshev", limit=1).hits[0]
    assert hit["section"]["title"] == "2 Bounds" and hit["section"]["start_page"] == 17

    # An orphaned entry is pruned; bytes that no longer match the digest are
    # never cached under it.
    orphan = get_outline_base_dir(world) / f"{'e' * 64}.json"
    orphan.write_text("{}", encoding="utf-8")
    (get_outline_base_dir(world) / f"{sha}.json").unlink()
    lecture.write_bytes(lecture.read_bytes() + b"\n% changed\n")
    changed = material_outline.run(refresh=True, **paths)
    assert changed["outcomes"]["skipped-changed-file"] == 1 and changed["pruned"] == 1
    assert not (get_outline_base_dir(world) / f"{sha}.json").exists()


def _open_material_reference(world: Path, ref: dict[str, object]) -> dict[str, object]:
    ctx = OpContext(
        root=world, operation="material.span", channel="cli", invocation="query", gateway=None
    )
    outcome = REGISTRY["material.span"].handler(
        ctx,
        {
            "unit_id": None,
            "route_id": None,
            "material": ref["material"],
            "pages": ref["pages"],
            "extract": ref["extract"],
            "file_sha256": ref["file_sha256"],
        },
    )
    assert outcome is not None
    return outcome.payload


@needs_pdftotext
def test_every_verified_hit_carries_a_material_reference_that_opens(world: Path) -> None:
    """Unrouted and routed hits alike can be opened by path, pinned to their bytes."""
    unrouted = world.parent / "materials" / "_unsorted" / "review" / "loose.pdf"
    write_minimal_pdf(unrouted, ["intro", "Chebyshev bound in an unrouted review"])
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world, force=True)
    res = execute_search(world, "Chebyshev", limit=10)
    _validate_response(res.to_dict())
    by_material = {h["material"]: h for h in res.hits}
    loose = by_material["_unsorted/review/loose.pdf"]
    assert loose["span_reference"] is None and loose["is_mapped"] is False
    assert loose["material_reference"] == {
        "material": "_unsorted/review/loose.pdf",
        "pages": "pdf p. 2",
        "extract": True,
        "file_sha256": f"sha256:{loose['sha256']}",
    }
    opened = _open_material_reference(world, loose["material_reference"])
    assert opened["source_id"] is None and opened["route_id"] is None
    assert "Chebyshev bound in an unrouted review" in opened["spans"][0]["excerpt"]
    routed = by_material["source-demo-book/lecture-01.pdf"]
    assert routed["span_reference"] is not None
    assert routed["material_reference"]["material"] == "source-demo-book/lecture-01.pdf"
    opened = _open_material_reference(world, routed["material_reference"])
    assert opened["source_id"] == "source-demo-book" and opened["bindings_total"] >= 1


@needs_pdftotext
def test_a_hit_reference_refuses_a_file_replaced_after_the_search(world: Path) -> None:
    """Risk row 1: the file changes between search and read; the stale pin refuses."""
    res = execute_search(world, "Chebyshev", limit=1)
    ref = res.hits[0]["material_reference"]
    lecture = world.parent / "materials" / str(ref["material"])
    write_minimal_pdf(lecture, ["replaced after the search"] * 24)
    with pytest.raises(WriteRefused) as caught:
        _open_material_reference(world, ref)
    assert caught.value.site == "material.span.file-changed"
    assert caught.value.exit_code == 3


@needs_pdftotext
def test_no_live_hits_without_observed_bytes(world: Path) -> None:
    materials = world.parent / "materials"
    materials.rename(world.parent / "materials-away")
    res = execute_search(world, "Chebyshev", limit=5)
    _validate_response(res.to_dict())
    assert res.hits == []
    assert res.coverage["scope_complete"] is False


@needs_pdftotext
def test_symlinked_parent_directory_under_materials_is_not_verified(world: Path) -> None:
    unrouted_dir = world.parent / "materials" / "_unsorted" / "review"
    unrouted = unrouted_dir / "loose.pdf"
    write_minimal_pdf(unrouted, ["intro", "Chebyshev bound in an unrouted review"])
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world, force=True)

    moved_dir = world.parent / "materials" / "_unsorted" / "review-real"
    unrouted_dir.rename(moved_dir)
    unrouted_dir.symlink_to(moved_dir, target_is_directory=True)

    res = execute_search(world, "Chebyshev", limit=10)
    _validate_response(res.to_dict())
    assert all(h["material"] != "_unsorted/review/loose.pdf" for h in res.hits)


@needs_pdftotext
def test_indexed_material_search_returns_schema_valid_ok_hits(world: Path) -> None:
    """Deterministic indexed search over a fixture PDF returns schema-valid ok hits."""
    notes_dir = world.parent / "materials" / "_unsorted" / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    write_minimal_pdf(
        notes_dir / "mittelwertsatz.pdf",
        ["Mittelwertsatz der Differentialrechnung", "Folgerung und Beweis"],
    )
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world, force=True)

    res = execute_search(world, "Mittelwertsatz", limit=3)
    _validate_response(res.to_dict())
    assert res.status == "ok"
    assert any(h["material"] == "_unsorted/notes/mittelwertsatz.pdf" for h in res.hits)


@needs_pdftotext
def test_f2_study_search_compact_pointer_labels_and_card_read(world: Path) -> None:
    """Study-scoped material-search surfaces pointer_labels without full pointers, and material-card expands it."""
    lecture = world.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    long_paraphrase = (
        "Derives the Chebyshev inequality directly from Markov's bound applied to squared "
        "deviations around the expectation, then demonstrates explicit numerical tail bounds "
        "across four example distributions including Bernoulli sums and sample averages so "
        "readers can see every constant without re-opening the full derivation pages."
    )
    assert len(long_paraphrase) > 300
    session = "11111111-1111-4111-8111-111111111111"
    other_session = "22222222-2222-4222-8222-222222222222"

    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world, force=True)

    span_proc = run_los(
        world,
        "material-study-span",
        "--material",
        "source-demo-book/lecture-01.pdf",
        "--pages",
        "pdf pp. 18-20",
        "--extract",
        "--session",
        session,
    )
    assert span_proc.returncode == 0, span_proc.stderr
    entry_id = json.loads(span_proc.stdout)["study"]["reads"][0]["entry"]

    card_req = {
        "paraphrase": long_paraphrase,
        "kinds": ["statement", "derivation", "worked-example"],
        "pointers": [
            {"page": 18, "kind": "statement", "label": "variance notation recap"},
            {"page": 19, "kind": "derivation", "label": "Chebyshev tail bound proof"},
            {"page": 20, "kind": "worked-example", "label": "Chebyshev Bernoulli tail example"},
            {"page": 20, "kind": "statement", "label": "sample average corollary"},
        ],
    }
    settle_proc = run_los(
        world,
        "material-card-settle",
        entry_id,
        "--card",
        json.dumps(card_req),
        "--session",
        session,
    )
    assert settle_proc.returncode == 0, settle_proc.stderr
    card_id = json.loads(settle_proc.stdout)["card"]["card"]
    assert lecture.is_file()

    search_proc = run_los(world, "material-search", "Chebyshev", "--session", other_session)
    assert search_proc.returncode == 0, search_proc.stderr
    payload = json.loads(search_proc.stdout)
    _validate_response(payload)
    cheb_hits = [h for h in payload["hits"] if h.get("cards")]
    assert cheb_hits, payload
    compact = cheb_hits[0]["cards"][0]
    assert "pointers" not in compact
    assert compact["paraphrase_truncated"] is True
    assert compact["pointers_total"] == 4
    assert compact["pointer_labels"][:2] == [
        "Chebyshev tail bound proof",
        "Chebyshev Bernoulli tail example",
    ]
    assert len(compact["pointer_labels"]) == 3

    read_proc = run_los(world, "material-card", card_id, "--session", other_session)
    assert read_proc.returncode == 0, read_proc.stderr
    full = json.loads(read_proc.stdout)
    assert full["card"]["paraphrase"] == long_paraphrase
    assert len(full["card"]["pointers"]) == 4


def test_outline_refuses_protected_cache_dir(tmp_path, capsys):
    target = tmp_path / "records" / "outlines"
    assert (
        material_outline.main(
            [
                "--refresh",
                "--repo",
                str(tmp_path),
                "--outline-dir",
                str(target),
            ]
        )
        == 2
    )
    assert "protected root records/" in capsys.readouterr().err
    assert not target.exists()


# ---------------------------------------------------------------------------
# LG-03: source- and material-scoped retrieval (`--source`, `--material`)
# ---------------------------------------------------------------------------


def _register_sources(world: Path, entries: dict[str, str | None]) -> None:
    """Register extra sources by cloning the fixture's entry shape."""
    path = world / "sources" / "sources.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    template = data["sources"][0]
    known = {entry["id"] for entry in data["sources"]}
    for source_id, material in entries.items():
        assert source_id not in known, source_id
        entry = copy.deepcopy(template)
        entry.update(id=source_id, title=source_id.replace("-", " ").title())
        if material is None:
            entry.pop("material", None)
        else:
            entry["material"] = material
        data["sources"].append(entry)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _publish(world: Path) -> None:
    """Rebuild the manifest, the text cache and the index from current files."""
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world, force=True)


def _lab_pdf(world: Path, relative: str, texts: list[str]) -> Path:
    target = world.parent / "materials" / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    write_minimal_pdf(target, texts)
    return target


@needs_pdftotext
def test_a_topic_gets_the_tasks_of_books_and_sheets_by_what_they_ask_for(world: Path) -> None:
    """Tasks on the topic are told from prose about it, and a changed file is not offered."""
    from learning_os.app.study_replies import render_practice_topic
    from learning_os.domain.topic_names import build_topic_index
    from learning_os.store.materials.page_tasks import page_tasks

    names = build_topic_index(
        {"concept-entropy": {"label": "Entropy", "aliases": ["Entropie"]}}
    ).patterns["concept-entropy"]
    assert page_tasks(world.parent / "nowhere", names) is None  # no index, no claim

    _lab_pdf(world, "books/information.pdf", [
        "In this chapter we show that the entropy grows with every toss.",
        "Exercises 3.1. Show that the entropy is positive. "
        "3.2. Explain why. 3.3. The entropy of a die.",
        "Exercises 4.1. Prove that the cross-entropy is not symmetric.",
    ])
    sheet = _lab_pdf(world, "course/blatt-03.pdf", [
        "Hier berechnen Sie die Entropie der Verteilung. Solution: one bit"])
    _publish(world)

    rows = page_tasks(world, names)
    assert rows is not None
    assert [(row["asks"], row["material"], row["page"]) for row in rows] == [
        ("prove", "books/information.pdf", 2), ("compute", "course/blatt-03.pdf", 1)]
    assert rows[0]["task"] == "3.1. Show that the entropy is positive."
    assert "Solution" not in str(rows[1]["task"])

    reply = render_practice_topic(
        {"kind": "practice_topic", "id": "concept-entropy", "label": "Entropy", "page_tasks": rows,
         "page_tasks_missing": ["explain", "build"]}, {"reply": True})
    assert f"information p. 2 · {rows[0]['handle']}" in reply
    assert "No task found in the books and sheets that asks to explain, build." in reply

    write_minimal_pdf(sheet, ["Another sheet."])
    assert [row["asks"] for row in page_tasks(world, names) or []] == ["prove"]


@needs_pdftotext
def test_an_exam_collection_says_what_each_paper_asks(world: Path) -> None:
    """The papers of a mixed folder, by their own numbering, without points and solved copies."""
    from learning_os.app.study_replies import practice_text
    from learning_os.store.materials.page_tasks import paper_tasks

    paper = ["Aufgabe 1 2 3 Erreicht", "Aufgabe 1: Fluss 1 + 7 = 8 Punkte in G.",
             "Aufgabe 2: Sortieren 7 Punkte", "Aufgabe 3: Sprachen und Automaten"]
    _lab_pdf(world, "exam-bank/Klausur-2021.pdf", paper)
    _lab_pdf(world, "exam-bank/Klausur-2021-loesung.pdf", [*paper, "Solution 1: 4"])
    _lab_pdf(world, "exam-bank/script.pdf", ["Aufgabe 1: a. Aufgabe 2: b. Aufgabe 3: c."])
    _publish(world)
    repo = load_repo(world)
    repo.sources["source-exams"] = {"title": "Exams", "material": "material://exam-bank"}

    papers = paper_tasks(world, repo, "source-exams")
    assert [(row["title"], row["pages"]) for row in papers] == [("Klausur-2021", 4)]
    assert [words.split()[0] for _, words in papers[0]["tasks"]] == [
        "Fluss", "Sortieren", "Sprachen"]
    reply = practice_text({"reply": True, "item": {
        "kind": "papers", "id": "source-exams", "title": "Exams", "papers": papers}})
    assert "Klausur-2021 (4 pp.): 1 Fluss in G." in reply
    assert 'material-span "exam-bank/Klausur-2021.pdf":1' in reply

    repo.sources["source-gone"] = {"title": "Gone", "material": "material://nowhere"}
    assert paper_tasks(world, repo, "source-gone") == []


@needs_pdftotext
def test_source_scope_comes_from_the_registry_not_from_routes(world: Path) -> None:
    """A source's scope is its declared material, never its route bindings."""
    unscoped = execute_search(world, "Chebyshev", limit=10)
    assert any(h["material"] == "source-demo-book/lecture-01.pdf" for h in unscoped.hits)

    scoped = execute_search(world, "Chebyshev", limit=10, source_id="source-demo-book")
    _validate_response(scoped.to_dict())
    assert scoped.hits == []
    assert scoped.scope == {
        "source_id": "source-demo-book",
        "material": None,
        "state": "indexed",
        "requested_documents": 1,
        "indexed_documents": 1,
        "unindexed_total": 0,
        "unindexed": [],
        "unavailable_reason": None,
        "explanation": (
            "the one requested PDF is indexed with text and covered by this "
            "request; an empty result is a no-match, not a coverage gap"
        ),
    }
    assert scoped.coverage["scope_complete"] is True
    # Global coverage stays the index's own totals, not the scope's.
    assert scoped.coverage["documents_indexed"] == unscoped.coverage["documents_indexed"]


@needs_pdftotext
def test_material_scope_names_the_requested_path_and_opens(world: Path) -> None:
    """A scoped hit names the file the caller asked for, and material-span opens it."""
    material = "source-demo-book/lecture-01.pdf"
    res = execute_search(world, "Chebyshev", limit=5, material=material)
    _validate_response(res.to_dict())
    assert res.scope["material"] == material and res.scope["state"] == "indexed"
    assert res.scope["requested_documents"] == 1 and res.scope["indexed_documents"] == 1
    assert res.coverage["scope_complete"] is True

    hit = res.hits[0]
    assert hit["page"] == 19
    assert hit["material"] == material
    assert hit["material_reference"] == {
        "material": material,
        "pages": "pdf p. 19",
        "extract": True,
        "file_sha256": f"sha256:{hit['sha256']}",
    }
    opened = _open_material_reference(world, hit["material_reference"])
    assert opened["source_id"] == "source-demo-book"
    assert "Chebyshev" in opened["spans"][0]["excerpt"]


@needs_pdftotext
def test_multi_file_source_reports_partial_and_the_unindexed_member(world: Path) -> None:
    """A folder source says how much of itself the index can search, and why not."""
    _lab_pdf(world, "material-lab/bregman.pdf", ["Bregman projection onto a convex set"])
    _publish(world)
    _lab_pdf(world, "material-lab/added-later.pdf", ["Bregman divergence added after the build"])
    _register_sources(world, {"source-lab": "material://material-lab/"})

    res = execute_search(world, "Bregman", limit=5, source_id="source-lab")
    _validate_response(res.to_dict())
    assert [h["material"] for h in res.hits] == ["material-lab/bregman.pdf"]
    assert res.scope == {
        "source_id": "source-lab",
        "material": None,
        "state": "partial",
        "requested_documents": 2,
        "indexed_documents": 1,
        "unindexed_total": 1,
        "unindexed": [{"material": "material-lab/added-later.pdf", "reason": "not-in-text-cache"}],
        "unavailable_reason": None,
        "explanation": ("1 of 2 requested PDFs are searchable; the others are listed in unindexed"),
    }
    assert res.coverage["scope_complete"] is False


@needs_pdftotext
def test_source_without_curriculum_routes_is_searchable(world: Path) -> None:
    """Research material with no unit or module binding is reachable by source."""
    _lab_pdf(world, "material-lab/bregman.pdf", ["Bregman projection onto a convex set"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})

    hit = execute_search(world, "Bregman", limit=5, source_id="source-lab").hits[0]
    assert hit["material"] == "material-lab/bregman.pdf"
    assert hit["span_reference"] is None and hit["is_mapped"] is False
    assert _open_material_reference(world, hit["material_reference"])["spans"][0]["excerpt"]


@needs_pdftotext
def test_two_sources_with_the_same_basename_stay_separate(world: Path) -> None:
    """`chapter.pdf` in two sources is two materials; each scope sees only its own."""
    _lab_pdf(world, "material-one/chapter.pdf", ["Kullback directs the first chapter"])
    _lab_pdf(world, "material-two/chapter.pdf", ["Leibler directs the second chapter"])
    _publish(world)
    _register_sources(
        world,
        {
            "source-one": "material://material-one/chapter.pdf",
            "source-two": "material://material-two/chapter.pdf",
        },
    )

    first = execute_search(world, "directs", limit=5, source_id="source-one")
    second = execute_search(world, "directs", limit=5, source_id="source-two")
    assert [h["material"] for h in first.hits] == ["material-one/chapter.pdf"]
    assert [h["material"] for h in second.hits] == ["material-two/chapter.pdf"]
    assert first.hits[0]["sha256"] != second.hits[0]["sha256"]
    both = execute_search(world, "directs", limit=5)
    assert {"material-one/chapter.pdf", "material-two/chapter.pdf"} <= {
        h["material"] for h in both.hits
    }


@needs_pdftotext
def test_duplicate_bytes_scope_names_a_path_inside_the_scope(world: Path) -> None:
    """Identical bytes under two paths: each scope names its own file, same digest."""
    attached = "source-scenario-bare/attached.pdf"
    book = "source-demo-book/book.pdf"
    _register_sources(world, {"source-scenario-bare": f"material://{attached}"})

    scoped = execute_search(world, "Fixture book", limit=5, source_id="source-scenario-bare")
    assert [h["material"] for h in scoped.hits] == [attached]
    assert scoped.hits[0]["material_reference"]["material"] == attached
    by_material = execute_search(world, "Fixture book", limit=5, material=book)
    assert [h["material"] for h in by_material.hits] == [book]
    assert scoped.hits[0]["sha256"] == by_material.hits[0]["sha256"]
    opened = _open_material_reference(world, scoped.hits[0]["material_reference"])
    assert opened["material"] == attached and opened["availability"] == "local-observed"
    assert "Fixture book" in opened["spans"][0]["excerpt"]


@needs_pdftotext
def test_source_and_material_intersection_selects_one_member(world: Path) -> None:
    """`--source` and `--material` compose by digest; the answer covers one file."""
    _lab_pdf(world, "material-lab/bregman.pdf", ["Bregman projection onto a convex set"])
    _lab_pdf(world, "material-lab/divergence.pdf", ["Bregman divergence of a convex function"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})

    res = execute_search(
        world,
        "divergence",
        limit=5,
        source_id="source-lab",
        material="material-lab/divergence.pdf",
    )
    _validate_response(res.to_dict())
    assert res.scope["requested_documents"] == 1
    assert [h["material"] for h in res.hits] == ["material-lab/divergence.pdf"]
    assert res.coverage["scope_complete"] is True


@needs_pdftotext
def test_incompatible_filters_are_an_explained_empty_intersection(world: Path) -> None:
    """A material outside the source's declared material is empty, never unrestricted."""
    lecture = "source-demo-book/lecture-01.pdf"
    assert execute_search(world, "Chebyshev", limit=5).hits

    res = execute_search(
        world, "Chebyshev", limit=5, source_id="source-demo-book", material=lecture
    )
    _validate_response(res.to_dict())
    assert res.status == "ok" and res.hits == [] and res.has_more is False
    assert res.scope["state"] == "empty-intersection"
    assert res.scope["explanation"] == (
        "the requested material is not part of source 'source-demo-book'; "
        "the intersection is empty, not an unrestricted search"
    )
    assert res.coverage["scope_complete"] is False


@needs_pdftotext
def test_source_folder_with_unit_filter_marks_outside_filter_members(world: Path) -> None:
    """A folder source narrowed by --unit reports what the filter removed."""
    _register_sources(world, {"source-demo-folder": "material://source-demo-book/"})

    res = execute_search(
        world, "Chebyshev", limit=5, source_id="source-demo-folder", unit_id="unit-demo-l01"
    )
    _validate_response(res.to_dict())
    assert res.scope["requested_documents"] == 2 and res.scope["indexed_documents"] == 1
    assert res.scope["unindexed"] == [
        {"material": "source-demo-book/book.pdf", "reason": "outside-filter"}
    ]
    assert res.scope["state"] == "partial"
    assert res.scope["explanation"] == (
        "1 of 2 requested PDFs are searchable after the unit filter; "
        "the others are listed in unindexed"
    )
    assert [h["material"] for h in res.hits] == ["source-demo-book/lecture-01.pdf"]

    # A source with no route at all intersects the unit filter to nothing.
    _lab_pdf(world, "material-lab/bregman.pdf", ["Bregman projection onto a convex set"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})
    blocked = execute_search(
        world, "Bregman", limit=5, source_id="source-lab", unit_id="unit-demo-l01"
    )
    assert blocked.hits == [] and blocked.scope["state"] == "empty-intersection"
    assert blocked.scope["explanation"] == (
        "the requested scope and the unit filter share no indexed material; "
        "the intersection is empty, not an unrestricted search"
    )


@needs_pdftotext
def test_unknown_source_refuses_and_bad_material_matches_material_span(world: Path) -> None:
    """A typo is the caller's error; a path refusal speaks material-span's grammar."""
    with pytest.raises(NotFound) as unknown:
        execute_search(world, "Chebyshev", limit=5, source_id="source-not-registered")
    assert unknown.value.site == "material.search.unknown-source"
    assert unknown.value.exit_code == 2

    ctx = OpContext(
        root=world, operation="material.search", channel="cli", invocation="query", gateway=None
    )
    with pytest.raises(NotFound) as via_handler:
        REGISTRY["material.search"].handler(
            ctx, {"query": "Chebyshev", "limit": 5, "source": "source-not-registered"}
        )
    assert via_handler.value.site == "material.search.unknown-source"

    for bad, site in (
        ("source-demo-book", "material.search.bad-material"),
        ("source-demo-book/notes.txt", "material.search.bad-material"),
        (".flat/source-demo-book/lecture-01.pdf", "material.search.bad-material"),
        ("source-demo-book/../source-demo-book/lecture-01.pdf", "material.search.bad-material"),
        ("/absolute/lecture-01.pdf", "material.search.bad-material"),
        ("source-demo-book/nope.pdf", "material.search.material-missing"),
    ):
        with pytest.raises(WriteRefused) as refused:
            execute_search(world, "Chebyshev", limit=5, material=bad)
        assert refused.value.site == site, bad
        assert refused.value.exit_code == 2

    link = world.parent / "materials" / "source-demo-book" / "linked.pdf"
    link.symlink_to(world.parent / "materials" / "source-demo-book" / "lecture-01.pdf")
    with pytest.raises(WriteRefused) as linked:
        execute_search(world, "Chebyshev", limit=5, material="source-demo-book/linked.pdf")
    assert linked.value.site == "material.search.bad-material"

    # The same spelling material-span refuses is the one material-search refuses.
    span_ctx = OpContext(
        root=world, operation="material.span", channel="cli", invocation="query", gateway=None
    )
    with pytest.raises(WriteRefused) as span_refusal:
        REGISTRY["material.span"].handler(
            span_ctx,
            {
                "unit_id": None,
                "route_id": None,
                "material": "source-demo-book/linked.pdf",
                "pages": "pdf p. 1",
                "extract": True,
                "file_sha256": None,
            },
        )
    with pytest.raises(WriteRefused) as search_refusal:
        execute_search(world, "Chebyshev", limit=5, material="source-demo-book/linked.pdf")
    assert str(span_refusal.value) == str(search_refusal.value)


@needs_pdftotext
def test_unavailable_sources_are_explained_not_refused(world: Path) -> None:
    """A registered source with nothing local is repository state, not a refusal."""
    (world.parent / "materials" / "material-empty").mkdir()
    (world.parent / "materials" / "material-empty" / "notes.txt").write_text("x", encoding="utf-8")
    _register_sources(
        world,
        {
            "source-shelf-only": None,
            "source-gone": "material://material-gone/missing.pdf",
            "source-escape": "material://../../etc/passwd",
            "source-empty": "material://material-empty/",
        },
    )
    expected = {
        "source-shelf-only": "no-local-material",
        "source-gone": "material-missing",
        "source-escape": "material-unresolved",
        "source-empty": "no-searchable-material",
    }
    for source_id, reason in expected.items():
        res = execute_search(world, "Chebyshev", limit=5, source_id=source_id)
        _validate_response(res.to_dict())
        assert res.status == "ok" and res.hits == [], source_id
        assert res.scope["state"] == "unavailable", source_id
        assert res.scope["unavailable_reason"] == reason, source_id
        assert res.scope["explanation"], source_id
        assert res.coverage["scope_complete"] is False, source_id

    mixed = execute_search(
        world,
        "Chebyshev",
        limit=5,
        source_id="source-shelf-only",
        material="source-demo-book/lecture-01.pdf",
    )
    _validate_response(mixed.to_dict())
    assert mixed.hits == [] and mixed.scope["state"] == "empty-intersection"
    assert mixed.scope["unavailable_reason"] == "no-local-material"
    assert mixed.scope["explanation"] == (
        "source 'source-shelf-only' has no searchable local material "
        "(no-local-material); the material scope intersects to nothing"
    )


@needs_pdftotext
def test_changed_and_textless_members_are_reported_not_served(world: Path) -> None:
    """No stale page text under current bytes, and a textless PDF says so."""
    _lab_pdf(world, "material-lab/bregman.pdf", ["Bregman projection onto a convex set"])
    _lab_pdf(world, "material-lab/blank.pdf", [""])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})
    assert execute_search(world, "Bregman", limit=5, source_id="source-lab").hits

    _lab_pdf(world, "material-lab/bregman.pdf", ["Replaced after the build"])
    res = execute_search(world, "Bregman", limit=5, source_id="source-lab")
    _validate_response(res.to_dict())
    assert res.hits == []
    assert execute_search(world, "Bregman", limit=5).hits == []
    assert res.scope["state"] == "not-indexed"
    assert res.scope["unindexed"] == [
        {"material": "material-lab/blank.pdf", "reason": "no-text"},
        {"material": "material-lab/bregman.pdf", "reason": "changed-since-index"},
    ]
    assert res.scope["explanation"] == (
        "none of the 2 requested PDFs is searchable; each reason is listed in unindexed"
    )


@needs_pdftotext
def test_scoped_filter_applies_before_the_candidate_limit(world: Path) -> None:
    """Out-of-scope pages cannot exhaust the window the in-scope page lives in."""
    decoy = [
        f"Chebyshev Chebyshev Chebyshev Chebyshev Chebyshev Chebyshev decoy page {page}"
        for page in range(1, 31)
    ]
    for index in range(4):
        _lab_pdf(world, f"_unsorted/decoy-{index}.pdf", decoy)
    _publish(world)
    unscoped = execute_search(world, "Chebyshev", limit=1)
    assert unscoped.hits[0]["material"].startswith("_unsorted/decoy-")

    scoped = execute_search(world, "Chebyshev", limit=1, material="source-demo-book/lecture-01.pdf")
    _validate_response(scoped.to_dict())
    assert len(scoped.hits) == 1
    assert scoped.hits[0]["material"] == "source-demo-book/lecture-01.pdf"
    assert scoped.hits[0]["page"] == 19


@needs_pdftotext
def test_scoped_paging_is_stable_across_offsets(world: Path) -> None:
    """Limit and offset keep their meaning inside a scope, and repeats agree."""
    _lab_pdf(world, "material-lab/bregman.pdf", ["Bregman projection onto a convex set"])
    _lab_pdf(world, "material-lab/divergence.pdf", ["Bregman divergence of a convex function"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})

    first = execute_search(world, "Bregman", limit=1, offset=0, source_id="source-lab")
    second = execute_search(
        world,
        "Bregman",
        limit=1,
        offset=1,
        source_id="source-lab",
        expected_observations_arg=first.observations_sha256,
    )
    assert first.has_more is True and second.has_more is False
    assert first.hits[0]["material"] != second.hits[0]["material"]
    again = execute_search(world, "Bregman", limit=1, offset=0, source_id="source-lab")
    assert again.to_dict() == first.to_dict()


@needs_pdftotext
def test_scoped_response_is_additive_and_unscoped_shape_is_unchanged(world: Path) -> None:
    """No contract bump: `scope` appears only when asked for, coverage keys are stable."""
    unscoped = execute_search(world, "Chebyshev", limit=5)
    scoped = execute_search(world, "Chebyshev", limit=5, material="source-demo-book/lecture-01.pdf")
    _validate_response(unscoped.to_dict())
    _validate_response(scoped.to_dict())

    assert "scope" not in unscoped.to_dict()
    assert set(scoped.coverage) == set(unscoped.coverage)
    assert scoped.to_dict()["contract"] == unscoped.to_dict()["contract"] == "material-search-v1"
    assert scoped.to_dict()["schema_version"] == unscoped.to_dict()["schema_version"] == 1
    assert scoped.coverage["documents_indexed"] == unscoped.coverage["documents_indexed"]
    assert scoped.coverage["pages_indexed"] == unscoped.coverage["pages_indexed"]


@needs_pdftotext
def test_scoped_hit_keeps_the_same_reading_card_and_digest(world: Path) -> None:
    """Scope narrows the candidate set; card attachment and digest binding stay."""
    lecture = "source-demo-book/lecture-01.pdf"
    session = "11111111-1111-4111-8111-111111111111"
    reader_session = "33333333-3333-4333-8333-333333333333"
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world, force=True)

    span_proc = run_los(
        world,
        "material-study-span",
        "--material",
        lecture,
        "--pages",
        "pdf p. 19",
        "--extract",
        "--session",
        session,
    )
    assert span_proc.returncode == 0, span_proc.stderr
    entry_id = json.loads(span_proc.stdout)["study"]["reads"][0]["entry"]
    card_req = {
        "paraphrase": (
            "The Chebyshev inequality bounds the deviation of a variable from its "
            "expectation by dividing the variance by the squared threshold, so a larger "
            "bound makes the tail estimate small without knowing the distribution."
        ),
        "kinds": ["statement"],
        "pointers": [{"page": 19, "kind": "statement", "label": "Chebyshev tail bound proof"}],
    }
    settle_proc = run_los(
        world,
        "material-card-settle",
        entry_id,
        "--card",
        json.dumps(card_req),
        "--session",
        session,
    )
    assert settle_proc.returncode == 0, settle_proc.stderr
    card_id = json.loads(settle_proc.stdout)["card"]["card"]

    scoped = run_los(
        world, "material-search", "Chebyshev", "--material", lecture, "--session", reader_session
    )
    assert scoped.returncode == 0, scoped.stderr
    scoped_payload = json.loads(scoped.stdout)
    _validate_response(scoped_payload)
    hit = next(h for h in scoped_payload["hits"] if h["material"] == lecture)
    assert [card["card"] for card in hit["cards"]] == [card_id]
    assert scoped_payload["study"]["cards"] == 1

    plain = json.loads(
        run_los(world, "material-search", "Chebyshev", "--session", reader_session).stdout
    )
    same = next(h for h in plain["hits"] if h["material"] == lecture)
    assert (same["sha256"], same["page"], same["span_pages"]) == (
        hit["sha256"],
        hit["page"],
        hit["span_pages"],
    )
    assert [card["card"] for card in same["cards"]] == [card_id]

    opened = _open_material_reference(world, hit["material_reference"])
    assert "Chebyshev" in opened["spans"][0]["excerpt"]


# ---------------------------------------------------------------------------
# P2-R: physical identity, one eligibility model, routed provenance, coverage
# ---------------------------------------------------------------------------


@needs_pdftotext
def test_source_and_material_intersect_by_physical_file_not_by_digest(world: Path) -> None:
    """R01/R04: identical bytes in another source are not part of this source.

    The two files really do share one digest (asserted first), so the old
    digest-equality test admitted the pair and answered as if the material
    belonged to the source. Physical membership refuses it, and the empty
    intersection reports zero searched documents instead of one.
    """
    attached = "source-scenario-bare/attached.pdf"
    book = "source-demo-book/book.pdf"
    _register_sources(world, {"source-scenario-bare": f"material://{attached}"})
    in_book = execute_search(world, "Fixture book", limit=5, material=book)
    in_attached = execute_search(world, "Fixture book", limit=5, material=attached)
    assert in_book.hits[0]["sha256"] == in_attached.hits[0]["sha256"]

    for source_id, material in (
        ("source-demo-book", attached),
        ("source-scenario-bare", book),
    ):
        res = execute_search(world, "Fixture book", limit=5, source_id=source_id, material=material)
        _validate_response(res.to_dict())
        assert res.hits == [] and res.has_more is False
        assert res.scope["state"] == "empty-intersection"
        assert res.scope["indexed_documents"] == 0
        assert res.scope["unindexed"] == [{"material": material, "reason": "outside-filter"}]
        assert res.scope["explanation"] == (
            f"the requested material is not part of source {source_id!r}; "
            "the intersection is empty, not an unrestricted search"
        )
        assert res.coverage["scope_complete"] is False

    own = execute_search(
        world, "Fixture book", limit=5, source_id="source-demo-book", material=book
    )
    assert [h["material"] for h in own.hits] == [book]
    assert own.scope["state"] == "indexed"
    assert own.scope["indexed_documents"] == 1 and own.scope["unindexed"] == []


@needs_pdftotext
def test_member_changed_to_an_indexed_digest_stays_searchable(world: Path) -> None:
    """R02.1: eligibility follows the live digest, not this path's history."""
    _lab_pdf(world, "material-lab/one.pdf", ["Bregman projection onto a convex set"])
    _lab_pdf(world, "material-lab/two.pdf", ["Bregman divergence of a convex function"])
    _lab_pdf(world, "material-lab/three.pdf", ["Bregman ball of radius r"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})
    before = execute_search(world, "Bregman", limit=5, source_id="source-lab")
    assert before.scope["indexed_documents"] == 3

    # one.pdf now holds three.pdf's bytes: a digest the index already has.
    _lab_pdf(world, "material-lab/one.pdf", ["Bregman ball of radius r"])
    res = execute_search(world, "Bregman", limit=5, source_id="source-lab")
    _validate_response(res.to_dict())
    assert res.scope["state"] == "indexed"
    assert res.scope["requested_documents"] == 3
    assert res.scope["indexed_documents"] == 3
    assert res.scope["unindexed"] == []
    # The digest one.pdf now holds is named by one.pdf, the first sorted path.
    assert [h["material"] for h in res.hits] == ["material-lab/one.pdf", "material-lab/two.pdf"]


@needs_pdftotext
def test_new_copy_of_a_dead_digest_is_searchable_again(world: Path) -> None:
    """R02.2: a verified live file proves its digest is not dead."""
    _lab_pdf(world, "material-lab/only.pdf", ["Bregman projection onto a convex set"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})
    assert execute_search(world, "Bregman", limit=5).hits

    (world.parent / "materials" / "material-lab" / "only.pdf").unlink()
    assert execute_search(world, "Bregman", limit=5).hits == []

    _lab_pdf(world, "material-lab/copy.pdf", ["Bregman projection onto a convex set"])
    res = execute_search(world, "Bregman", limit=5, source_id="source-lab")
    _validate_response(res.to_dict())
    assert [h["material"] for h in res.hits] == ["material-lab/copy.pdf"]
    assert res.scope["state"] == "indexed" and res.scope["indexed_documents"] == 1
    assert res.hits[0]["material_reference"] is not None


@needs_pdftotext
def test_two_members_with_one_digest_agree_and_name_one_path(world: Path) -> None:
    """R02.3: duplicate bytes in one scope share one eligibility and one identity."""
    _lab_pdf(world, "material-lab/a.pdf", ["Bregman ball of radius r"])
    _lab_pdf(world, "material-lab/b.pdf", ["Bregman ball of radius r"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})

    res = execute_search(world, "Bregman", limit=5, source_id="source-lab")
    _validate_response(res.to_dict())
    assert res.scope["requested_documents"] == 2
    assert res.scope["indexed_documents"] == 2
    assert res.scope["unindexed"] == [] and res.scope["state"] == "indexed"
    assert [h["material"] for h in res.hits] == ["material-lab/a.pdf"]
    assert res.hits[0]["span_reference"] is None
    assert res.hits[0]["is_mapped"] is False


@needs_pdftotext
def test_unsearchable_member_never_contributes_candidates(world: Path) -> None:
    """R02.4: a member with a reason is not a candidate, even beside a good one."""
    _lab_pdf(world, "material-lab/good.pdf", ["Bregman ball of radius r"])
    _lab_pdf(world, "material-lab/moved.pdf", ["Bregman projection onto a convex set"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})

    _lab_pdf(world, "material-lab/moved.pdf", ["Bregman words never indexed anywhere"])
    res = execute_search(world, "Bregman", limit=5, source_id="source-lab")
    _validate_response(res.to_dict())
    assert res.scope["requested_documents"] == 2
    assert res.scope["indexed_documents"] == 1
    assert res.scope["unindexed"] == [
        {"material": "material-lab/moved.pdf", "reason": "changed-since-index"}
    ]
    assert [h["material"] for h in res.hits] == ["material-lab/good.pdf"]


@needs_pdftotext
def test_unit_filter_counts_only_the_documents_it_searched(world: Path) -> None:
    """R04: an empty unit intersection reports zero searched documents."""
    _lab_pdf(world, "material-lab/bregman.pdf", ["Bregman projection onto a convex set"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})
    res = execute_search(world, "Bregman", limit=5, source_id="source-lab", unit_id="unit-demo-l01")
    _validate_response(res.to_dict())
    assert res.hits == [] and res.scope["state"] == "empty-intersection"
    assert res.scope["indexed_documents"] == 0
    assert res.scope["unindexed"] == [
        {"material": "material-lab/bregman.pdf", "reason": "outside-filter"}
    ]


@needs_pdftotext
def test_scoped_span_reference_names_only_a_file_inside_the_scope(world: Path) -> None:
    """R03: a route reading a different byte-identical file is not this hit's route."""
    lecture = "source-demo-book/lecture-01.pdf"
    copy = "material-lab/copy.pdf"
    target = world.parent / "materials" / copy
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(world.parent / "materials" / lecture, target)
    _publish(world)
    _register_sources(world, {"source-lab": f"material://{copy}"})

    scoped = execute_search(world, "Chebyshev", limit=5, material=copy)
    _validate_response(scoped.to_dict())
    assert [h["material"] for h in scoped.hits] == [copy]
    hit = scoped.hits[0]
    assert hit["span_reference"] is None
    assert hit["is_mapped"] is True and hit["bindings_total"] == 1
    assert hit["bindings"][0]["path"] == lecture
    assert hit["bindings"][0]["single_file"] is True
    opened = _open_material_reference(world, hit["material_reference"])
    assert opened["material"] == copy
    assert "Chebyshev" in opened["spans"][0]["excerpt"]

    unscoped = execute_search(world, "Chebyshev", limit=5)
    routed = next(h for h in unscoped.hits if h["sha256"] == hit["sha256"])
    assert routed["span_reference"] is not None
    assert routed["span_reference"]["route"] == hit["bindings"][0]["route"]


@needs_pdftotext
def test_continuation_is_bound_to_the_observed_state(world: Path) -> None:
    """R05: a page two request must present page one's observation digest."""
    lecture = world.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    _write_page_outline(world, lecture)
    first = execute_search(world, "Expected", limit=2)
    assert first.has_more is True
    digest = first.observations_sha256
    assert isinstance(digest, str) and digest.startswith("sha256:")

    # Page size is not an observation: the same world answers a different
    # window with the same digest.
    same = execute_search(world, "Expected", limit=3)
    assert same.observations_sha256 == digest

    second = execute_search(world, "Expected", limit=2, offset=2, expected_observations_arg=digest)
    assert [h["rank"] for h in second.hits] == [3, 4]

    with pytest.raises(WriteRefused) as missing:
        execute_search(world, "Expected", limit=2, offset=2)
    assert missing.value.site == "material.search.offset-needs-observations"
    assert missing.value.exit_code == 2

    with pytest.raises(StaleSnapshot):
        execute_search(
            world,
            "Expected",
            limit=2,
            offset=2,
            expected_observations_arg=digest,
            material="source-demo-book/lecture-01.pdf",
        )

    write_minimal_pdf(lecture, ["Replaced between pages"])
    with pytest.raises(StaleSnapshot) as changed:
        execute_search(world, "Expected", limit=2, offset=2, expected_observations_arg=digest)
    assert "search again without --offset" in str(changed.value)


@needs_pdftotext
def test_continuation_refuses_when_the_scope_stops_being_searchable(world: Path) -> None:
    """A page two whose scope just became unsearchable is stale, not empty.

    The empty effective set takes an early return in ``execute_search``; the
    continuation guard must still compare the digest before it answers, or the
    one case where live scope eligibility *vanished* is the one case the
    change detector silently passes.
    """
    first_pdf = _lab_pdf(world, "material-lab/scope-a.pdf", ["Chebyshev alpha"])
    second_pdf = _lab_pdf(world, "material-lab/scope-b.pdf", ["Chebyshev beta"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})
    first = execute_search(world, "Chebyshev", limit=1, offset=0, source_id="source-lab")
    assert first.has_more is True
    digest = first.observations_sha256

    # Same paths, different bytes: the scope resolves but nothing in it is the
    # indexed bytes any more, so the effective set — and the continuation —
    # must see that the observed world moved.
    write_minimal_pdf(first_pdf, ["Replaced between pages, no longer searchable"])
    write_minimal_pdf(second_pdf, ["Also replaced, no longer searchable"])
    with pytest.raises(StaleSnapshot) as changed:
        execute_search(
            world,
            "Chebyshev",
            limit=1,
            offset=1,
            source_id="source-lab",
            expected_observations_arg=digest,
        )
    assert "search again without --offset" in str(changed.value)


@needs_pdftotext
def test_empty_continuation_remains_valid_only_while_its_scope_is_empty(world: Path) -> None:
    existing = _lab_pdf(world, "material-lab/existing.pdf", ["Chebyshev alpha"])
    _publish(world)
    _register_sources(world, {"source-lab": "material://material-lab/"})
    original = existing.read_bytes()
    write_minimal_pdf(existing, ["This replacement has no index entry"])
    args = {"source_id": "source-lab", "limit": 1}

    first = execute_search(world, "Chebyshev", **args)
    assert first.status == "ok" and not first.hits and not first.has_more
    digest = first.observations_sha256
    assert isinstance(digest, str)
    same = execute_search(world, "Chebyshev", offset=1, expected_observations_arg=digest, **args)
    assert same.status == "ok" and not same.hits and not same.has_more
    assert same.observations_sha256 == digest

    existing.write_bytes(original)
    with pytest.raises(StaleSnapshot, match="search again without --offset"):
        execute_search(world, "Chebyshev", offset=1, expected_observations_arg=digest, **args)


@needs_pdftotext
def test_continuation_is_bound_to_alias_expansion(world: Path) -> None:
    """A registry edit that renames the query re-ranks rows without moving bytes."""
    lecture = world.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    _write_page_outline(world, lecture)
    first = execute_search(world, "Expected value", limit=2)
    assert first.expansion is not None
    assert first.expansion["names"] == ["expected value", "erwartungswert"]
    digest = first.observations_sha256

    registry_path = world / "knowledge" / "concepts.yaml"
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    (concept,) = [row for row in registry["concepts"] if row["id"] == "concept-expected-value"]
    concept["aliases"].append("mathematical expectation")
    write_yaml(registry_path, registry)

    with pytest.raises(StaleSnapshot):
        execute_search(world, "Expected value", limit=2, offset=2, expected_observations_arg=digest)

    # The new expansion names a usable continuation: refusing the old digest
    # is not a refusal to page at all.
    fresh = execute_search(world, "Expected value", limit=2)
    assert fresh.expansion["names"][-1] == "mathematical expectation"
    second = execute_search(
        world,
        "Expected value",
        limit=2,
        offset=2,
        expected_observations_arg=fresh.observations_sha256,
    )
    assert [h["rank"] for h in second.hits] == [3, 4]


@needs_pdftotext
def test_continuation_is_bound_to_route_associations(world: Path) -> None:
    """Re-pointing a route at identical bytes changes what a hit would report."""
    lecture = world.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    _write_page_outline(world, lecture)
    digest = execute_search(world, "Expected", limit=2).observations_sha256

    # Same bytes under a second name, no manifest or index change; only the
    # route association moves.
    shutil.copyfile(lecture, lecture.with_name("expected-value-deck.pdf"))
    smap_path = world / "curriculum" / "modules" / "module-demo" / "source-map.yaml"
    smap = yaml.safe_load(smap_path.read_text(encoding="utf-8"))
    moved = 0
    for source in smap.get("sources", []):
        for route in source.get("unit_routes", []):
            if route.get("locator") == "lecture-01.pdf":
                route["locator"] = "expected-value-deck.pdf"
                moved += 1
    assert moved == 1
    write_yaml(smap_path, smap)

    with pytest.raises(StaleSnapshot):
        execute_search(world, "Expected", limit=2, offset=2, expected_observations_arg=digest)


@needs_pdftotext
def test_continuation_is_bound_to_harvested_grouping(world: Path) -> None:
    """Re-harvesting an outline regroups pages with no FTS row touched."""
    lecture = world.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    sha, pages = _cached_pdf(world, lecture)
    _write_page_outline(world, lecture)
    digest = execute_search(world, "Expected", limit=2).observations_sha256

    _write_outline(world, sha, pages, [OutlineSection("Whole deck", 0, (), 1, pages)])

    with pytest.raises(StaleSnapshot):
        execute_search(world, "Expected", limit=2, offset=2, expected_observations_arg=digest)


# ---- R3E-02: registry-backed bibliographic identity -------------------------


def _set_source_material(world: Path, material: str, **extra: object) -> None:
    registry_path = world / "sources/sources.yaml"
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    registry["sources"][0]["material"] = material
    registry["sources"][0].update(extra)
    write_yaml(registry_path, registry)


@needs_pdftotext
def test_hit_projects_the_registered_identity_of_the_exact_file(world: Path) -> None:
    """A source that names this exact PDF supplies its title, authors and year."""
    _set_source_material(world, "material://source-demo-book/lecture-01.pdf", year=2009)
    result = execute_search(world, "Chebyshev", limit=5, repo=load_repo(world))
    assert result.status == "ok" and result.hits
    hit = result.hits[0]
    assert hit["material"] == "source-demo-book/lecture-01.pdf"
    # "Demo Book", not the filename-derived "Lecture 01".
    assert hit["title"] == "Demo Book"
    assert hit["bibliographic"] == {
        "source_ids": ["source-demo-book"],
        "material_binding": "exact-file",
        "metadata_basis": "registered-source",
        "title": "Demo Book",
        "authors": ["A. Author"],
        "year": 2009,
        "organization": None,
    }
    _validate_response({**result.to_dict(), "snapshot_id": DUMMY_SNAPSHOT})


@needs_pdftotext
def test_folder_registration_never_lends_its_title_to_a_file_inside_it(world: Path) -> None:
    """A folder source owns the file; its title describes the folder (R3E-02)."""
    _set_source_material(world, "material://source-demo-book/")
    result = execute_search(world, "Chebyshev", limit=5, repo=load_repo(world))
    hit = result.hits[0]
    assert hit["title"] == "Lecture 01"
    assert hit["bibliographic"]["material_binding"] == "folder"
    assert hit["bibliographic"]["source_ids"] == ["source-demo-book"]
    assert hit["bibliographic"]["title"] is None
    assert hit["bibliographic"]["authors"] == []


@needs_pdftotext
def test_two_exact_file_owners_disclose_the_ambiguity(world: Path) -> None:
    """Two sources naming the same exact PDF project no metadata at all."""
    import copy as _copy

    registry_path = world / "sources/sources.yaml"
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    registry["sources"][0]["material"] = "material://source-demo-book/lecture-01.pdf"
    rival = _copy.deepcopy(registry["sources"][0])
    rival["id"] = "source-rival"
    rival["title"] = "Rival Book"
    # A second source naming the same physical file: the file itself is
    # claimed twice, which is what "ambiguous identity" means.
    rival["material"] = "material://source-demo-book/lecture-01.pdf"
    registry["sources"].append(rival)
    write_yaml(registry_path, registry)
    result = execute_search(world, "Chebyshev", limit=5, repo=load_repo(world))
    hit = result.hits[0]
    assert hit["title"] == "Lecture 01"
    assert hit["bibliographic"]["material_binding"] == "multiple-sources"
    assert hit["bibliographic"]["source_ids"] == ["source-demo-book", "source-rival"]
    assert hit["bibliographic"]["title"] is None
    assert hit["bibliographic"]["authors"] == []


@needs_pdftotext
def test_exact_file_identity_takes_precedence_over_a_folder_and_keeps_missing_authors(world):
    registry_path = world / "sources/sources.yaml"
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    folder = registry["sources"][0]
    folder["material"] = "material://source-demo-book/"
    exact = {
        **folder,
        "id": "source-exact",
        "title": "Registered Paper",
        "material": "material://source-demo-book/lecture-01.pdf",
        "year": 2025,
        "organization": "Example University",
    }
    exact.pop("authors", None)
    registry["sources"].append(exact)
    write_yaml(registry_path, registry)

    hit = execute_search(world, "Chebyshev", limit=1, repo=load_repo(world)).hits[0]
    assert hit["title"] == "Registered Paper"
    assert hit["bibliographic"] == {
        "source_ids": ["source-exact"],
        "material_binding": "exact-file",
        "metadata_basis": "registered-source",
        "title": "Registered Paper",
        "authors": [],
        "year": 2025,
        "organization": "Example University",
    }


@needs_pdftotext
def test_bibliography_ignores_stale_exact_paths_and_discloses_ambiguous_folders(world):
    registry_path = world / "sources/sources.yaml"
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    first = registry["sources"][0]
    first["material"] = "material://source-demo-book/"
    registry["sources"].extend(
        [
            {**first, "id": "source-folder", "title": "Other Folder"},
            {
                **first,
                "id": "source-stale",
                "title": "Stale Title",
                "material": "material://source-demo-book/renamed.pdf",
            },
        ]
    )
    write_yaml(registry_path, registry)
    repo = load_repo(world)
    assert "source-demo-book/renamed.pdf" not in search_index.bibliography_index(repo)
    hit = execute_search(world, "Chebyshev", limit=1, repo=repo).hits[0]
    assert hit["title"] == "Lecture 01"
    assert hit["bibliographic"] == {
        "source_ids": ["source-demo-book", "source-folder"],
        "material_binding": "multiple-sources",
        "metadata_basis": "registered-source",
        "title": None,
        "authors": [],
        "year": None,
        "organization": None,
    }
    scoped = execute_search(world, "Chebyshev", source_id="source-stale", repo=repo)
    assert scoped.status == "ok" and scoped.hits == []


@needs_pdftotext
def test_continuation_is_bound_to_the_bibliographic_identity(world: Path) -> None:
    """A registry title edit between pages refuses the shift, never relabels it."""
    from learning_os.store.materials.search_index import ObservationsChanged

    _set_source_material(world, "material://source-demo-book/lecture-01.pdf")
    first = execute_search(world, "Chebyshev", limit=1, repo=load_repo(world))
    _set_source_material(world, "material://source-demo-book/lecture-01.pdf", title="Retitled Book")
    second = execute_search(world, "Chebyshev", limit=1, repo=load_repo(world))
    assert second.hits[0]["title"] == "Retitled Book"
    assert second.observations_sha256 != first.observations_sha256
    with pytest.raises(ObservationsChanged):
        execute_search(
            world,
            "Chebyshev",
            limit=1,
            offset=1,
            repo=load_repo(world),
            expected_observations_arg=first.observations_sha256,
        )


# ---- R3E-01: compact research presentation ---------------------------------

COMPACT_SCHEMA = json.loads(
    (REPO_ROOT / "system" / "schema" / "material-search-compact.schema.json").read_text(
        encoding="utf-8"
    )
)


def _search_payload(world: Path, **request: object) -> dict[str, object]:
    ctx = OpContext(
        root=world, operation="material.search", channel="cli", invocation="query", gateway=None
    )
    outcome = REGISTRY["material.search"].handler(
        ctx, {"query": "Chebyshev", "limit": 5, **request}
    )
    return dict(outcome.payload)


@needs_pdftotext
def test_compact_is_a_presentation_of_the_same_answer(world: Path) -> None:
    """Same ordered hits, identities and pages; a smaller contract."""
    full = _search_payload(world)
    compact = _search_payload(world, compact=True)
    jsonschema.validate(compact, COMPACT_SCHEMA)
    assert compact["contract"] == "material-search-compact-v1"
    assert full["contract"] == "material-search-v1"
    assert [(h["rank"], h["material"], h["page"]) for h in compact["hits"]] == [
        (h["rank"], h["material"], h["page"]) for h in full["hits"]
    ]
    for key in (
        "has_more",
        "scope",
        "observations_sha256",
        "retrieval_mode",
        "semantic_index_status",
        "snapshot_id",
    ):
        assert compact.get(key) == full.get(key)
    assert compact["observations_sha256"] == full["observations_sha256"]
    assert compact["coverage"]["scope_complete"] == full["coverage"]["scope_complete"]
    assert compact["freshness"]["matches_text_cache"] == full["freshness"]["matches_text_cache"]


@needs_pdftotext
def test_compact_drops_navigation_bookkeeping_and_keeps_the_evidence(world: Path) -> None:
    """The omitted fields are re-derivable; the kept ones open the page."""
    full = _search_payload(world)
    compact = _search_payload(world, compact=True)
    dropped = {
        "sha256",
        "score",
        "is_mapped",
        "bindings",
        "bindings_total",
        "span_reference",
        "pages",
        "pages_total",
        "blocks",
        "block_attribution",
    }
    assert dropped.isdisjoint(compact["hits"][0])
    assert dropped.issubset(full["hits"][0])
    hit = compact["hits"][0]
    assert (
        hit["material_reference"]["file_sha256"]
        == full["hits"][0]["material_reference"]["file_sha256"]
    )
    assert hit["span_pages"] == full["hits"][0]["span_pages"]
    if hit["section"] is None:
        assert hit["unsectioned"] and full["hits"][0]["section"] is None
    else:
        assert set(hit["section"]) == {"title", "start_page", "end_page"}
    assert hit["bibliographic"] == full["hits"][0]["bibliographic"]
    assert compact["structure_coverage"] == full.get("structure_coverage")
    assert "fingerprint" not in compact


@needs_pdftotext
def test_compact_response_is_materially_smaller(world: Path) -> None:
    """The accepted target is at least 40% smaller, measured per response.

    Measured at the default ``limit`` of 8 by repeating the fixture's one real
    hit: with a single hit the fixed per-response overhead dominates and the
    saving is about 38%, which is why the target is stated over a window of
    hits rather than over one.
    """
    from learning_os.store.materials.presentation import compact_search_payload

    full = _search_payload(world)
    full["hits"] = [{**full["hits"][0], "rank": rank} for rank in range(1, 9)]
    compact = compact_search_payload({**full, "hits": full["hits"]})
    full_bytes = len(json.dumps(full, ensure_ascii=False))
    compact_bytes = len(json.dumps(compact, ensure_ascii=False))
    assert compact_bytes <= 0.6 * full_bytes, (compact_bytes, full_bytes)


def test_compact_presentation_keeps_study_cards_and_the_summary() -> None:
    """A session's cards are contextual content, not presentation overhead."""
    from learning_os.store.materials.presentation import compact_search_payload

    payload = {
        "schema_version": 1,
        "contract": "material-search-v1",
        "status": "ok",
        "query": "q",
        "has_more": False,
        "snapshot_id": "sha256:" + "1" * 64,
        "retrieval_mode": "lexical",
        "semantic_index_status": "not-requested",
        "fingerprint": "0" * 64,
        "observations_sha256": "sha256:" + "2" * 64,
        "freshness": {"matches_text_cache": True, "changed_shas": []},
        "coverage": {
            "documents_indexed": 1,
            "documents_total": 1,
            "pages_indexed": 1,
            "pages_total": 1,
            "pages_without_text": 0,
            "scope_complete": True,
            "documents_without_text": [],
            "excluded_cache_entries": [],
            "unindexed_route_materials": [],
        },
        "scope": {"state": "indexed"},
        "expansion": None,
        "scan_truncated": False,
        "study": {"session": "s", "cards": 1},
        "hits": [
            {
                "rank": 1,
                "page": 2,
                "material": "m.pdf",
                "title": "M",
                "bibliographic": None,
                "snippet": "s",
                "span_pages": "pdf p. 2",
                "section": None,
                "unsectioned": "no-outline",
                "channels": ["lexical"],
                "material_reference": None,
                "cards": [{"card_id": "c1"}],
            }
        ],
    }
    compact = compact_search_payload(payload)
    assert compact["hits"][0]["cards"] == [{"card_id": "c1"}]
    assert compact["study"] == {"session": "s", "cards": 1}


def test_compact_presentation_keeps_an_unavailable_answer_explained() -> None:
    """A failed search says why in the compact contract too."""
    from learning_os.store.materials.presentation import compact_search_payload

    compact = compact_search_payload(
        {
            "schema_version": 1,
            "contract": "material-search-v1",
            "status": "unavailable",
            "query": "q",
            "has_more": False,
            "snapshot_id": "sha256:" + "1" * 64,
            "reason": "index_missing",
            "message": "rebuild it",
            "hits": [],
            "study": {"session": "s", "cards": 0},
        }
    )
    assert (compact["status"], compact["reason"], compact["message"]) == (
        "unavailable",
        "index_missing",
        "rebuild it",
    )
    assert compact["hits"] == []
    assert compact["study"] == {"session": "s", "cards": 0}
    jsonschema.validate(compact, COMPACT_SCHEMA)


def test_also_requires_text_mode_and_refuses_json(world: Path) -> None:
    """--also belongs strictly to readable output and never changes the JSON contract."""
    as_json = run_los(world, "material-search", "variance", "--also", "Varianz", "--json")
    assert as_json.returncode == 2
    err = json.loads(as_json.stderr)["error"]
    assert "readable" in err["message"] and "--json" in err["message"]

    plain = run_los(world, "material-search", "variance", "--also", "Varianz")
    assert plain.returncode == 2
    assert "readable" in plain.stderr


def test_two_language_readable_search_pagination_and_rebuilt_index_refusal(
    world: Path,
) -> None:
    """Readable two-language search deduplicates, sorts lists last, pages cleanly, and guards index rebuilds."""
    from learning_os.derive.search.two_languages import book_name

    # book_name formats registered books with surnames and strips trailing hashes on filenames.
    sources = {
        "s1": {"type": "book", "title": "Analysis", "authors": ["Daniel Grieser"]},
        "s2": {"type": "notes", "title": "Ignored Deck", "authors": ["Ada Lovelace"]},
    }
    assert book_name(sources, "math/analysis.pdf", ["s1"]) == "Grieser, Analysis"
    assert (
        book_name(sources, "ml/lecture_01_0123456789abcdef0123456789abcdef.pdf", ["s2"])
        == "lecture_01"
    )

    # Seed 14 distinct pages across two PDFs (13 regular sections + 1 Index section) to exercise paging.
    mat_root = world.parent / "materials"
    p_en = [
        f"Chain rule page {i} discusses total differentiation and proof." for i in range(1, 8)
    ] + ["Index alphabetical chain proof listing."]
    p_de = [f"Kettenregel Beweis Seite {i} erklaert totale Ableitung." for i in range(1, 8)]
    write_minimal_pdf(mat_root / "source-demo-book" / "multi-en.pdf", p_en)
    write_minimal_pdf(mat_root / "source-demo-book" / "multi-de.pdf", p_de)
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world)

    sha_en, n_en = _cached_pdf(world, mat_root / "source-demo-book" / "multi-en.pdf")
    sha_de, n_de = _cached_pdf(world, mat_root / "source-demo-book" / "multi-de.pdf")
    _write_outline(
        world,
        sha_en,
        n_en,
        [OutlineSection(f"Section {i}", 0, (), i, i) for i in range(1, 8)]
        + [OutlineSection("Index", 0, (), 8, 8)],
    )
    _write_outline(
        world,
        sha_de,
        n_de,
        [OutlineSection(f"Abschnitt {i}", 0, (), i, i) for i in range(1, 8)],
    )

    # Single-language search prints missing --also hint.
    one_lang = run_los(world, "material-search", "Chain rule", "--text")
    assert one_lang.returncode == 0, one_lang.stderr
    assert 'Add `--also "the same in the other language"`' in one_lang.stdout

    # Empty hits print "No page found." while retaining Searched coverage line.
    empty = run_los(
        world, "material-search", "nonexistentxyztoken", "--also", "unbekanntxyztoken", "--text"
    )
    assert empty.returncode == 0, empty.stderr
    assert "Searched " in empty.stdout
    assert "No page found." in empty.stdout

    # Two-language first page prints 10 rows and --offset 10 --expected-observations continuation.
    page1 = run_los(
        world,
        "material-search",
        "Kettenregel Beweis",
        "--also",
        "chain rule proof",
        "--text",
    )
    assert page1.returncode == 0, page1.stderr
    assert "Only one language searched" not in page1.stdout
    import re as _re

    m = _re.search(r"--offset 10 --expected-observations ([0-9a-f]{16})", page1.stdout)
    assert m is not None, page1.stdout
    obs16 = m.group(1)
    # Index section must not land ahead of substantive sections on page 1.
    assert " · Index · " not in page1.stdout

    # Page 2 returns rows 11.. without duplicates.
    page2 = run_los(
        world,
        "material-search",
        "Kettenregel Beweis",
        "--also",
        "chain rule proof",
        "--offset",
        "10",
        "--expected-observations",
        obs16,
        "--text",
    )
    assert page2.returncode == 0, page2.stderr
    handles1 = set(_re.findall(r"[0-9a-f]{12}:\d+", page1.stdout))
    handles2 = set(_re.findall(r"[0-9a-f]{12}:\d+", page2.stdout))
    assert len(handles2) >= 4
    assert not (handles1 & handles2)
    assert " · Index · " in page2.stdout

    # Purity check passes under LOS_ARCH_RENDER_CHECK=1.
    import subprocess as _sub

    pure = _sub.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "tools/los.py"),
            "--root",
            str(world),
            "material-search",
            "Kettenregel Beweis",
            "--also",
            "chain rule proof",
            "--text",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "LOS_ARCH_RENDER_CHECK": "1"},
    )
    assert pure.returncode == 0, pure.stderr

    # Rebuilding the index invalidates the continuation token -> exit 3, "search again".
    write_minimal_pdf(
        mat_root / "source-demo-book" / "extra-de.pdf",
        ["Zusatz Kettenregel Beweis."],
    )
    _refresh_manifest_and_text_cache(world)
    builder.build_index_generation(world)
    stale = run_los(
        world,
        "material-search",
        "Kettenregel Beweis",
        "--also",
        "chain rule proof",
        "--offset",
        "10",
        "--expected-observations",
        obs16,
        "--text",
    )
    assert stale.returncode == 3
    assert "search again" in stale.stderr


@pytest.mark.full_repo
@needs_books
def test_real_repo_two_language_search_and_own_slides() -> None:
    import re as _re

    r1 = run_los(
        REPO_ROOT,
        "material-search",
        "Kettenregel Beweis",
        "--also",
        "chain rule proof",
        "--text",
    )
    assert r1.returncode == 0, r1.stderr
    assert _re.search(r"Labs/Schreyer.* pdf p\. 460 ", r1.stdout)
    assert _re.search(r"Abbott.* pdf p\. 161 |Grieser.*\b22[89]\b", r1.stdout)
    m = _re.search(r"--offset 10 --expected-observations ([0-9a-f]{16})", r1.stdout)
    assert m is not None
    r2 = run_los(
        REPO_ROOT,
        "material-search",
        "Kettenregel Beweis",
        "--also",
        "chain rule proof",
        "--offset",
        "10",
        "--expected-observations",
        m.group(1),
        "--text",
    )
    assert r2.returncode == 0, r2.stderr
    first_handles = set(_re.findall(r"^\d+ .* · ([0-9a-f]{12}:\d+)", r1.stdout, _re.M))
    second_handles = set(_re.findall(r"^\d+ .* · ([0-9a-f]{12}:\d+)", r2.stdout, _re.M))
    assert len(first_handles) == 10 and len(second_handles) == 10
    assert not (first_handles & second_handles)

    stale = run_los(
        REPO_ROOT,
        "material-search",
        "Kettenregel Beweis",
        "--also",
        "chain rule proof",
        "--offset",
        "10",
        "--expected-observations",
        "0" * 16,
        "--text",
    )
    assert stale.returncode == 3 and "search again" in stale.stderr

    r_lec = run_los(
        REPO_ROOT,
        "material-search",
        "verschwindender Gradient",
        "--also",
        "vanishing gradient",
        "--lecture",
        "unit-aml-l09",
        "--text",
    )
    assert r_lec.returncode == 0, r_lec.stderr
    assert "Your slides first." in r_lec.stdout
    top3_block = "\n".join(r_lec.stdout.splitlines()[:7])
    assert "VL 09-neural-networks · pdf p. 69" in top3_block
    for line in r_lec.stdout.splitlines():
        if line[:2].strip().isdigit():
            assert " · Index · " not in line and " · Literatur" not in line


@needs_pdftotext
def test_two_languages_rank_by_how_much_of_the_question_a_page_holds(world: Path) -> None:
    """The page that holds the question leads, whichever language found it."""
    _lab_pdf(world, "source-demo-book/deutsch.pdf",
             [f"Stichprobe Nummer {n} ohne das andere Wort" for n in range(1, 5)])
    _lab_pdf(world, "source-demo-book/english.pdf",
             ["Asking one city only is a sampling bias", "Nothing about the topic here"])
    _publish(world)

    def found(words: str, also: str | None = None) -> list[tuple[str, int]]:
        hits = execute_search(world, words, also=also, limit=50).hits
        return [(str(hit["material"]).rsplit("/", 1)[-1], int(str(hit["page"]))) for hit in hits]

    german = [("deutsch.pdf", n) for n in range(1, 5)]
    assert found("verzerrte Stichprobe") == german
    # Only one word of the German question is on its pages; the English one is held whole.
    assert found("verzerrte Stichprobe", "sampling bias") == [("english.pdf", 1), *german]
    # Which language is typed first changes nothing.
    assert found("sampling bias", "verzerrte Stichprobe") == [("english.pdf", 1), *german]


@needs_pdftotext
def test_the_answer_says_which_words_stand_nowhere_and_what_the_best_page_lacks(world: Path) -> None:
    from learning_os.app.study_replies import material_search_text
    from learning_os.derive.search.two_languages import search_text_view

    _lab_pdf(world, "source-demo-book/tests.pdf", ["The kolmogorov axioms", "A hyperparameter of a model"])
    _publish(world)
    words = execute_search(world, "kolmogorov smirnov hyperparameter").words
    assert words.nowhere == ["smirnov"] and words.share < 0.6
    assert {*words.held, *words.missing} == {"kolmogorov", "smirnov", "hyperparameter"}
    assert len(words.held) == 1
    whole = execute_search(world, "kolmogorov axioms").words
    assert (whole.nowhere, whole.missing, whole.share) == ([], [], 1.0)

    def reply(query: str) -> str:
        return material_search_text(search_text_view(world, load_repo(world), query=query))

    assert 'On no page of the library: "smirnov".' in reply("kolmogorov smirnov hyperparameter")
    assert "No page holds the whole question. The best one has " in reply("kolmogorov smirnov hyperparameter")
    assert "On no page" not in reply("kolmogorov axioms")
    assert "No page holds" not in reply("kolmogorov axioms")


@needs_pdftotext
def test_the_answer_names_its_range_and_says_when_it_ends_early(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from learning_os.app.study_replies import material_search_text
    from learning_os.derive.search.two_languages import search_text_view

    _lab_pdf(world, "source-demo-book/range.pdf", [f"Kernel trick number {n}" for n in range(4)])
    _publish(world)

    def reply(**filters: object) -> str:
        return material_search_text(search_text_view(world, load_repo(world), query="kernel trick", **filters))

    assert reply().startswith('Searched 3 of 3 documents for "kernel trick".')
    assert reply(material="source-demo-book/range.pdf").startswith(
        "Searched only the 1 document of the range you named for ")
    assert "The list ends here" not in reply(limit=10)
    monkeypatch.setattr(search_index, "SCAN_PAGE_CAP", 2)
    assert reply(limit=10).endswith("Weaker pages were not looked at; ask with more words.")


@needs_pdftotext
def test_open_lecture_leads_only_with_slides_that_hold_the_whole_question(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A question about something else is not answered with three slides of the open lecture."""
    from learning_os.derive.search import two_languages

    _lab_pdf(world, "source-demo-book/slides.pdf", [
        "Convergence of training", "Absolute error",
        *(f"Absolute convergence of a series, slide {n} with words of its own {n}x {n}y" for n in range(4)),
    ])
    _lab_pdf(world, "source-demo-book/analysis.pdf", [
        "Conditional convergence theorem", "Conditional convergence example",
        "Absolute convergence absolute convergence absolute convergence",
    ])
    _publish(world)
    repo = load_repo(world)
    monkeypatch.setattr(
        two_languages, "own_files", lambda repo, uid, files: ["source-demo-book/slides.pdf"])

    def found(words: str) -> tuple[list[str], int]:
        view = two_languages.search_text_view(world, repo, query=words, lecture_id="unit-demo")
        return [f"{row['book']}:{row['page']}" for row in view["rows"]], view["own_count"]

    rows, own = found("absolute convergence")
    # Three slides stand in front. The fourth is not lost, it has its place by fit.
    assert own == 3 and {row.split(":")[0] for row in rows[:3]} == {"slides"}
    assert rows[3] == "analysis:3" and len(set(rows)) == len(rows) == 9
    rows, own = found("conditional convergence")
    assert own == 0 and set(rows[:2]) == {"analysis:1", "analysis:2"}
    assert any(row.startswith("slides") for row in rows)


@needs_pdftotext
def test_scanned_pages_are_found_by_their_machine_reading(world: Path, monkeypatch) -> None:
    """A page without text is found by what the recogniser read, says so, and is never quotable."""
    from learning_os.app.study_replies import material_search_text
    from learning_os.derive.search.two_languages import search_text_view
    from learning_os.store.materials import machine_read

    own_text = "Bregman projection onto a convex set is a page that brings its own words"
    _lab_pdf(world, "material-lab/scan.pdf", ["", own_text])
    _publish(world)
    assert execute_search(world, "Heine Borel compact", limit=5).hits == []

    asked: list[int] = []

    def recognise(pictures: list[bytes]) -> list[str]:
        asked.append(len(pictures))
        return ["2.41 Theorem Heine Borel: closed and bounded means compact" for _ in pictures]

    monkeypatch.setattr(machine_read, "available", lambda: True)
    monkeypatch.setattr(machine_read, "_recognise", recognise)
    assert builder.read_scanned_pages(world) == sum(asked) > 0
    kept = list((world / "generated/.text-cache").glob(f"*/{machine_read.FILE_NAME}"))
    assert kept and all("_generated" in json.loads(one.read_text(encoding="utf-8")) for one in kept)
    builder.build_index_generation(world)
    asked.clear()
    assert builder.read_scanned_pages(world) == 0 and asked == []

    found = execute_search(world, "Heine Borel compact", limit=5, material="material-lab/scan.pdf")
    _validate_response(found.to_dict())
    assert [(hit["page"], hit["machine_read"]) for hit in found.hits] == [(1, True)]
    own = execute_search(world, "Bregman", limit=5, material="material-lab/scan.pdf")
    assert [(hit["page"], "machine_read" in hit) for hit in own.hits] == [(2, False)]

    view = search_text_view(world, load_repo(world), query="Heine Borel compact")
    reply = material_search_text(view)
    assert "· read by machine" in reply and "Look at it before you use it" in reply
    page = run_los(world, "material-span", "--material", "material-lab/scan.pdf",
                   "--pages", "pdf p. 1", "--extract", "--text")
    assert "Heine" not in page.stdout


def test_without_the_recogniser_the_search_stays_as_it_was(world: Path, monkeypatch) -> None:
    from learning_os.store.materials import machine_read

    monkeypatch.setattr(machine_read, "available", lambda: False)
    assert builder.read_scanned_pages(world) == 0
    assert not list((world / "generated/.text-cache").glob(f"*/{machine_read.FILE_NAME}"))


def test_the_recogniser_of_this_mac_reads_a_page_picture(tmp_path: Path) -> None:
    from learning_os.store.materials import machine_read
    from learning_os.store.materials.evidence_verify import pdf_page_picture

    if not machine_read.available():
        pytest.skip("needs macOS and Poppler")
    write_minimal_pdf(tmp_path / "page.pdf", ["Heine Borel", "Bregman projection"])
    content = (tmp_path / "page.pdf").read_bytes()
    texts = machine_read._recognise([pdf_page_picture(content, page) or b"" for page in (2, 1)])
    assert texts is not None
    assert "Bregman" in texts[0] and "Heine" in texts[1]


def test_a_recogniser_that_stands_still_is_started_again(monkeypatch) -> None:
    from learning_os.store.materials import machine_read

    tries: list[float] = []

    def run(*_args, timeout: float, **_kwargs) -> subprocess.CompletedProcess[str]:
        tries.append(timeout)
        if len(tries) == 1:
            raise subprocess.TimeoutExpired("osascript", timeout)
        return subprocess.CompletedProcess([], 0, stdout='["Heine Borel"]')

    monkeypatch.setattr(machine_read.subprocess, "run", run)
    assert machine_read._recognise([b"picture"]) == ["Heine Borel"]
    assert len(tries) == 2


def test_a_qualifier_between_two_words_stays_part_of_the_phrase():
    parts = build_expression("Was ist die Kettenregel ohne Stetigkeit?").split(" OR ")
    assert '"kettenregel ohne stetigkeit"' in parts
    assert '("kettenregel" AND "stetigkeit")' in parts


def test_private_text_discovery_without_pdf_word_and_with_scope(world):
    from learning_os.store.materials.reading_cards import Read, ReadingStore

    session = "aaaa1111-1111-4111-8111-111111111111"
    filename = "source-demo-book/lecture-01.pdf"
    sha, _ = _cached_pdf(world, world.parent / "materials" / filename)
    store = ReadingStore(world)
    with store.locked():
        row = store.admit(session, [Read(sha, filename, 19, 19, "b" * 64)]).opened[0]
        store.save(session, str(row["entry"]), {
            "paraphrase": "A unique hint called bluemoonlemma for a conditional bound.",
            "kinds": ["proof"], "pointers": [{"page": 19, "kind": "proof", "label": "tail bound"}],
        })
    ctx = OpContext(root=world, operation="material.search", channel="cli", invocation="query", gateway=None)
    def lookup(**kw):
        result = REGISTRY["material.search"].handler(ctx, {"query": "bluemoonlemma conditional", "reply": "text", **kw})
        return result.text_view

    assert not lookup().get("leads")
    view = lookup(session=session)
    assert not view["rows"]
    assert sha[:12] + ":19" in view["leads"][0]
    assert "private card" in view["leads"][0]
    (world.parent / "materials" / filename).write_bytes(b"replaced")
    assert not lookup(session=session).get("leads")


@needs_pdftotext
def test_cache_eviction_preserves_the_order_and_text_paging(world: Path) -> None:
    from learning_os.derive.search.two_languages import search_text_view

    pdf = _lab_pdf(world, "material-lab/cache-eviction.pdf", [
        "Index\nZephyrneedle Zephyrneedle Zephyrneedle Zephyrneedle",
        "Zephyrneedle denotes a particular mathematical relation.",
    ])
    _publish(world)
    sha, _ = _cached_pdf(world, pdf)
    _write_page_outline(world, pdf)
    first = execute_search(world, "Zephyrneedle", mode="lexical", limit=1)
    # The printed list fits the word better and still comes second.
    assert first.hits[0]["page"] == 2 and first.has_more
    view = search_text_view(world, load_repo(world), query="Zephyrneedle", mode="lexical", limit=1)
    assert view["rows"][0]["page"] == 2
    (world / "generated" / ".text-cache" / sha / "pp-0001.txt").unlink()

    second = execute_search(
        world, "Zephyrneedle", mode="lexical", limit=1, offset=1,
        expected_observations_arg=first.observations_sha256,
    )
    assert second.hits[0]["page"] == 1
    assert second.observations_sha256 == first.observations_sha256
    next_view = search_text_view(
        world, load_repo(world), query="Zephyrneedle", mode="lexical", limit=1,
        offset=1, expected_observations=view["digest16"],
    )
    assert next_view["rows"][0]["page"] == 1 and next_view["digest16"] == view["digest16"]


@needs_pdftotext
@pytest.mark.parametrize("text", [True, False])
def test_continued_windows_join_to_the_whole_answer(world: Path, text: bool) -> None:
    """Window by window gives exactly the whole list: the same order, nothing twice, nothing lost."""
    _lab_pdf(world, "material-lab/ordered.pdf", [
        "Index\nZebraordering Zebraordering",
        *(f"Zebraordering evidence number {n} with its own words {n}a {n}b {n}c" for n in range(6)),
    ])
    _lab_pdf(world, "material-lab/other.pdf", ["Zebraordering in another document altogether"])
    _publish(world)

    def read(**opts):
        ctx = OpContext(root=world, operation="material.search", channel="cli", invocation="query", gateway=None)
        result = REGISTRY["material.search"].handler(ctx, {
            "query": "Zebraordering", "mode": "lexical",
            **({"reply": "text"} if text else {"json": True}), **opts,
        })
        if text:
            return [row["handle"] for row in result.text_view["rows"]], result.text_view["digest16"]
        return ([f"{hit['sha256'][:12]}:{hit['page']}" for hit in result.payload["hits"]],
                result.payload["observations_sha256"])

    whole, guard = read(limit=50)
    assert len(whole) == len(set(whole)) == 8
    parts = [read(limit=3, offset=at, **({"expected_observations": guard} if at else {}))[0]
             for at in (0, 3, 6)]
    assert [handle for part in parts for handle in part] == whole


@pytest.mark.parametrize("lookup", [False, True])
def test_text_missing_index_is_unavailable_not_empty(world: Path, lookup: bool) -> None:
    shutil.rmtree(get_search_base_dir(world), ignore_errors=True)
    flags = ["--pages-only"] if lookup else []
    result = run_los(world, "material-search", "Expected", "--text", *flags)
    assert result.returncode == 0, result.stderr
    assert "Search unavailable" in result.stdout
    assert "No page found" not in result.stdout and "Searched None" not in result.stdout
    assert "Next:" not in result.stdout
    if lookup:
        assert "Knowledge and reading memory were not searched." in result.stdout


@needs_pdftotext
@pytest.mark.parametrize("view", ["full", "compact", "text"])
@pytest.mark.parametrize("pages_only", [True, False])
def test_search_order_survives_page_cache_loss(world, view, pages_only):
    """The index still contains the original heading when a page file disappears."""
    pdf = _lab_pdf(world, "books/priority.pdf", [
        "Contents\n" + "foo " * 21 + "delta " * 10,
        "Intro delta example", "Math delta approach", "More delta notes",
    ])
    # Fit the heading and a later match outside its 20-token snippet on one line.
    pdf.write_bytes(pdf.read_bytes().replace(b"24 Tf", b"04 Tf"))
    _publish(world)
    sha, _ = _cached_pdf(world, pdf)
    page_file = world / "generated/.text-cache" / sha / "pp-0001.txt"
    text = view == "text"
    field = "rows" if text else "hits"
    guard = "digest16" if text else "observations_sha256"

    def read(**opts):
        ctx = OpContext(root=world, operation="material.search", channel="cli", invocation="query", gateway=None)
        result = REGISTRY["material.search"].handler(ctx, {
            "query": "delta", "mode": "lexical", "limit": 1, "pages_only": pages_only,
            **({"reply": "text"} if text else {"json": True, "compact": view == "compact"}), **opts,
        })
        return result.text_view if text else result.payload

    first = read()
    continuation = dict(offset=1, expected_observations=first[guard])
    second = read(**continuation)
    assert [first[field][0]["page"], second[field][0]["page"]] == [2, 3]
    page_file.unlink()
    assert read(**continuation)[field] == second[field]
    assert read()[guard] == first[guard]
    page_file.write_text("Wrong heading", encoding="utf-8")
    assert read()[field] == first[field]


@needs_pdftotext
@pytest.mark.parametrize("pages_only", [True, False])
def test_readable_search_unavailable_is_not_empty(world, pages_only):
    from learning_os.app.study_replies import material_search_text

    ctx = OpContext(root=world, operation="material.search", channel="cli", invocation="query", gateway=None)
    search = REGISTRY["material.search"].handler
    req = {"query": "Chebyshev", "reply": "text", "mode": "lexical", "pages_only": pages_only}
    guard = search(ctx, req).text_view["digest16"]
    for index in get_search_base_dir(world).glob("index-*.sqlite3"):
        index.unlink()
    with pytest.raises(StaleSnapshot):
        search(ctx, dict(req, offset=1, expected_observations=guard))
    view = search(ctx, req).text_view
    rendered = material_search_text(view)
    assert view["completeness"]["scope"] == "unavailable"
    assert not view["completeness"]["continuation"]["available"]
    assert "unavailable" in rendered.lower()
    assert "None" not in rendered and "No page found" not in rendered and "Searched " not in rendered
    assert ("Pages only." in rendered) == pages_only
    batch = material_search_text(search(ctx, dict(req, hypotheses=["variance"])).text_view)
    assert batch.lower().count("unavailable") == 2
    assert "No page found" not in batch


@needs_pdftotext
@pytest.mark.parametrize("persistent", [False, True])
def test_shared_conflict_discards_batch(world, monkeypatch, persistent):
    seen = []
    original = search_index.execute_search

    def conflict(*args, **kwargs):
        seen.append(kwargs["query"])
        if len(seen) == 2 or (persistent and len(seen) == 4):
            raise search_index.ObservationsChanged("shared page pin lost")
        return original(*args, **kwargs)

    monkeypatch.setattr(search_index, "execute_search", conflict)
    queries = ["Chebyshev", "variance", "Chebyshev"]
    req = dict(query=queries[0], hypotheses=queries[1:], pages_only=True, mode="lexical")
    if persistent:
        with pytest.raises(StaleSnapshot) as exc:
            _search_payload(world, **req)
        assert exc.value.site == "material.search.observations-changed"
        assert seen == queries[:2] * 2
    else:
        batch = _search_payload(world, **req)
        assert seen == queries[:2] + queries
        assert [item["result"]["query"] for item in batch["items"]] == queries
        assert batch["shared_pages"][0]["shared_with_hypothesis"] == [1, 3]


@needs_pdftotext
def test_scope_cannot_add_to_ranking_population(world, monkeypatch):
    from learning_os.derive.search import t1_ranking

    src = _lab_pdf(world, "material-lab/old.pdf", ["Bregman projection onto a convex set"])
    _publish(world)
    sha, _ = _cached_pdf(world, src)
    _register_sources(world, {"source-lab": "material://material-lab/"})
    moved = src.with_name("new.pdf")
    src.rename(moved)
    libraries = []
    rank = t1_ranking.rank_records

    def capture(*args, **kwargs):
        libraries.append(dict(kwargs["library"]))
        return rank(*args, **kwargs)

    monkeypatch.setattr(t1_ranking, "rank_records", capture)
    for scope in ({}, {"source": "source-lab"}, {"material": "material-lab/new.pdf"}):
        _search_payload(world, query="Bregman", mode="lexical", **scope)
    assert len(libraries) == 3
    assert libraries[0] == libraries[1] == libraries[2]
    assert libraries[0][sha] == ("material-lab/new.pdf", 1)


@needs_pdftotext
@pytest.mark.parametrize("missing", [False, True])
def test_source_alias_changes_before_delivery(world, monkeypatch, missing):
    from learning_os.store.material_observations import LiveMaterialObservations

    _lab_pdf(world, "shelf/left/book.pdf", ["Bregman divergence"])
    _lab_pdf(world, "shelf/right/other.pdf", ["Bregman projection"])
    _publish(world)
    alias = world.parent / "materials" / "aliases" / "current"
    alias.parent.mkdir()
    if not missing:
        alias.symlink_to("../shelf/left")
    _register_sources(world, {"source-lab": "material://aliases/current/"})
    validate = LiveMaterialObservations.validate
    checks = []

    def change_at_delivery(self):
        if not checks:
            alias.unlink(missing_ok=True)
            alias.symlink_to("../shelf/right")
        checks.append(validate(self))
        return checks[-1]

    monkeypatch.setattr(LiveMaterialObservations, "validate", change_at_delivery)
    result = _search_payload(world, query="Bregman", mode="lexical", source="source-lab", pages_only=True)
    assert checks == [False, True]
    assert [hit["material"] for hit in result["hits"]] == ["shelf/right/other.pdf"]


@needs_pdftotext
def test_what_one_reader_saw_on_a_page_reaches_the_next(world: Path, monkeypatch) -> None:
    """ADR-035: keep a versioned interpretation without attesting to inspection."""
    from learning_os.app.handlers import materials as handler
    from learning_os.app.study_replies import material_span_text
    from learning_os.domain.failures import WriteRefused
    from learning_os.store.materials import slices
    from learning_os.store.materials.page_text import PageText
    from learning_os.store.materials.reading_cards import ReadingStoreError

    sha, _ = _cached_pdf(world, world.parent / "materials/source-demo-book/lecture-01.pdf")
    place = f"{sha[:12]}:1"
    torn = PageText("sum f(e)", ("parts of a formula found no place in the text",))
    monkeypatch.setattr(slices, "pdf_page", lambda _reader, _page: torn)

    def ask(operation: str, request: dict):
        ctx = OpContext(root=world, operation=operation, channel="cli", invocation="query", gateway=None)
        return REGISTRY[operation].handler(ctx, request)

    def read() -> str:
        return material_span_text(ask("material.span", {"unit_id": place, "reply": "text"}).text_view)

    routed = {"unit_id": "unit-demo-l01", "route_id": "route-b2f1f80014860a929a3af0bc", "extract": True, "pages": "pdf p. 1"}

    def read_route() -> str:
        return material_span_text(ask("material.span", {**routed, "reply": "text"}).text_view)

    def keep(says: str, at: str = place) -> dict:
        return ask("material.page.card", {"page": at, "says": says}).payload

    first = read()
    assert "LOOK FIRST. Parts of a formula found no place" in first
    assert f"material-span {place} --picture" in first
    assert f"page-card {place} --says" in first
    assert first.index("LOOK FIRST") < first.index("sum f(e)")
    assert "LOOK FIRST. Parts of a formula found no place" in read_route()
    machine = ask("material.span", routed).payload
    assert "LOOK FIRST" in machine["next_action"] and machine["spans"][0]["glyph_advisory"]

    assert (keep("f(e), e in E")["version"], keep("f(e), e in E")["replayed"]) == (1, True)
    assert keep("f(e), e in F")["version"] == 2
    second = read()
    assert "LOOK FIRST" not in second
    assert "Image inspection unknown" in second and "from its picture" not in second
    monkeypatch.setenv("LOS_PAGE_READINGS", "1")
    assert "Image inspection unknown" in ask("material.span", routed).payload["next_action"]
    assert second.index("SAVED READING") < second.index("f(e), e in F") < second.index("sum f(e)")
    assert "text of page 1 is still doubtful (parts of a formula" in second
    via_route = read_route()
    assert "LOOK FIRST" not in via_route and "f(e), e in F" in via_route and "still doubtful" in via_route

    # A card made for an older reader counts only as long as the page is in doubt.
    monkeypatch.setattr(handler, "CACHE_EXTRACTOR", "page-text-next")
    assert "SAVED READING" in read()
    monkeypatch.setattr(slices, "pdf_page", lambda _reader, _page: PageText("the sum of f(e)"))
    assert "LOOK" not in read() and "doubtful" not in read() and "LOOK" not in read_route()

    for says, at, site in (("x", "p. 1", "bad-form"), (" ", place, "bad-form"),
                           ("x", f"{sha[:12]}:999", "page-missing"), ("x", "ffffffffffff:1", "page-missing")):
        with pytest.raises(WriteRefused) as refused:
            keep(says, at)
        assert refused.value.site == f"material.page.card.{site}"

    def full(*_args, **_kwargs):
        raise ReadingStoreError("no space left")

    monkeypatch.setattr(handler.ReadingStore, "save_page", full)
    with pytest.raises(WriteRefused, match="no space left") as refused:
        keep("x")
    assert refused.value.site == "material.page.card.store-unavailable"


@needs_pdftotext
def test_typed_chats_keep_one_page_and_reject_other_fields(world: Path) -> None:
    from learning_os.adapters.obsidian_chat_gemini_read import ReadEndpoint
    from learning_os.adapters.research_tool_server import page_card_reply
    from learning_os.store.materials.reading_cards import ReadingStore

    sha, _ = _cached_pdf(world, world.parent / "materials/source-demo-book/lecture-01.pdf")
    args = {"page": f"{sha[:12]}:1", "says": "A checked symbol."}
    assert page_card_reply(world, {**args, "path": "/tmp"})["isError"]
    assert page_card_reply(world, {**args, "page": "../../escape:1"})["isError"]
    assert not page_card_reply(world, args)["isError"]
    endpoint = ReadEndpoint(world, "", "", "")
    again = endpoint.dispatch("tools/call", {"name": "page_card", "arguments": args})
    assert not again["isError"]
    card = ReadingStore(world).page_cards(sha, [1])[1]
    assert card["version"] == 1 and card["text"] == args["says"]


def test_phrase_and_alias_bm25_have_one_ceiling():
    import sqlite3

    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE VIRTUAL TABLE material_fts USING fts5(sha256 UNINDEXED, page_no UNINDEXED, body)")
        con.executemany("INSERT INTO material_fts VALUES ('abc', ?, ?)", enumerate(
            ["expected value mean " * 50] + ["expected another value"] * 9, 1))
        ranking = search_index._rank_by_words(con.cursor(), "expected value", ["mean"], None, set(), 10)
        assert ranking.pages[0].page_no == 1
        assert all(0 < page.score <= 1 for page in ranking.pages)
    finally:
        con.close()


def test_quote_must_be_contiguous_in_one_reading(monkeypatch):
    from types import SimpleNamespace

    from learning_os.store.materials import evidence_verify as verify

    monkeypatch.setattr(verify, "pdf_reader", lambda _: SimpleNamespace(pages=[1]))
    monkeypatch.setattr(verify, "pdf_page_text", lambda *_: "first ending")
    monkeypatch.setattr(verify, "pdf_page_plain", lambda *_: "next word")
    monkeypatch.setattr(verify, "_extract_page_layout_fallback", lambda *_: None)

    def check(quote):
        return verify.verify_pdf_evidence(b"", evidence_type="text-quote",
                                          spec={"page_start": 1, "exact_quote": quote})
    assert check("next word")[0] == "text-matched"
    with pytest.raises(verify.EvidenceVerifyError):
        check("ending next")


def test_page_card_isolation_recovery_and_versions(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from learning_os.store.materials.reading_cards import ReadingStore, ReadingStoreError
    from learning_os.store.private_journal import PrivateJournalStore

    root = tmp_path / "repository"
    root.mkdir()
    digest = "f" * 64
    store = ReadingStore(root)
    def save(text):
        return ReadingStore(root).save_page(digest, 1, text, reader="reader")[0]["version"]

    # A missing store, interrupted journal and unrelated journal.
    with monkeypatch.context() as patcher:
        patcher.setattr(PrivateJournalStore, "apply_operations",
                        lambda *_: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(ReadingStoreError):
            save("one")
    sibling = store.root / ".journal"
    sibling.mkdir()
    (sibling / "private.json").write_text("private")
    assert save("one") == 1
    assert (sibling / "private.json").read_text() == "private"
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sorted(pool.map(save, ["two", "three", "four"])) == [2, 3, 4]
    folder = store.root / "pages" / "records" / digest / "p1"
    (folder / "v1.json").unlink()
    assert save("five") == 5
    latest = folder / "v5.json"
    assert latest.stat().st_mode & 0o077 == 0
    latest.write_text('{"schema_version":true}')
    with pytest.raises(ReadingStoreError):
        save("six")
    latest.unlink()
    latest.symlink_to(sibling / "private.json")
    with pytest.raises(ReadingStoreError):
        store.page_cards(digest, [1])
    folder.rename(folder.with_name("old"))
    folder.symlink_to(sibling)
    with pytest.raises(ReadingStoreError):
        save("seven")
    assert sorted(p.name for p in sibling.iterdir()) == ["private.json"]


def test_reader_drift_warns_without_hiding_hits(world, monkeypatch):
    from learning_os.store.materials import search_index

    monkeypatch.setattr(search_index, "CACHE_EXTRACTOR", "a newer reader")
    result = execute_search(world, "Chebyshev")
    assert result.hits and result.freshness["matches_text_cache"] is False


def test_machine_reading_binds_document_and_retries_only_failures(tmp_path, monkeypatch):
    from learning_os.store.materials import evidence_verify, machine_read

    pdf = tmp_path / "test.pdf"
    pdf.write_bytes(b"synthetic pdf")
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    entry = tmp_path / "generated/.text-cache" / digest
    entry.mkdir(parents=True)
    for page in range(1, 5):
        (entry / f"pp-{page:04d}.txt").write_text("")
    sidecar = entry / machine_read.FILE_NAME
    record = {"reader": machine_read.READER, "pages": {"1": "text", "2": ""}}
    for invalid in (record, dict(record, sha256="a" * 64), dict(record, sha256=digest, pages={"1": None})):
        sidecar.write_text(json.dumps(invalid))
        assert not machine_read.readings(entry)
    sidecar.write_text(json.dumps(dict(record, sha256=digest)))
    assert machine_read.unread_pages(entry) == [2, 3, 4]
    monkeypatch.setattr(evidence_verify, "pdf_page_picture", lambda _, n, size: None if n == 4 else b"image")
    monkeypatch.setattr(machine_read, "_recognise", lambda images: ["", None])
    with pytest.raises(OSError, match="Machine reading failed"):
        machine_read.read_document(tmp_path, digest, pdf)
    assert machine_read.readings(entry) == {1: "text", 2: ""}
    assert machine_read.unread_pages(entry) == [3, 4]
    assert json.loads(sidecar.read_text())["failed"] == [3, 4]
    monkeypatch.setattr(evidence_verify, "pdf_page_picture", lambda *_: b"image")
    monkeypatch.setattr(machine_read, "_recognise", lambda images: ["ok"] * len(images))
    assert machine_read.read_document(tmp_path, digest, pdf) == 2
    assert machine_read.unread_pages(entry) == []
    sidecar.write_text(sidecar.read_text().replace('"ok"', '"no"'))
    assert not machine_read.readings(entry)
    pdf.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="PDF changed"):
        machine_read.read_document(tmp_path, digest, pdf)
