"""I-7 shared evidentiary completeness across text, compact/full JSON and UI.

The L4 replay fixture reproduces the recorded ``"Bloom" --limit 10`` failure:
a bounded window over >10 matching sections must not imply exhaustiveness.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path

import build_material_search_index as builder  # noqa: E402
import material_text  # noqa: E402
import materials_manifest  # noqa: E402
import pytest
from conftest import build_mini_repo  # noqa: E402
from repo_builders import run_los, write_minimal_pdf  # noqa: E402
from scenario_fixtures import FIXED_DAY, rich_world  # noqa: E402

from learning_os.app.context import OpContext  # noqa: E402
from learning_os.app.handlers.materials import (  # noqa: E402
    material_search,
    material_span,
    material_study_span,
)
from learning_os.app.study_replies import (  # noqa: E402
    material_search_text,
    material_span_text,
)
from learning_os.derive.search.two_languages import search_text_view  # noqa: E402
from learning_os.domain.material_inventory import render_manifest  # noqa: E402
from learning_os.store.contracts.json_schema import validate_contract  # noqa: E402
from learning_os.store.loading import load_repo  # noqa: E402
from learning_os.store.materials import search_index  # noqa: E402
from learning_os.store.materials.retrieval_state import build_completeness  # noqa: E402
from learning_os.store.materials.search_index import (  # noqa: E402
    OutlineSection,
    execute_search,
    get_outline_base_dir,
    outline_payload,
)

needs_pdftotext = pytest.mark.skipif(
    shutil.which("pdftotext") is None, reason="pdftotext missing"
)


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


def _write_bloom_outline(world: Path, pdf: Path) -> int:
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    page_total = 14
    sections = [OutlineSection(f"Chapter {i}", 0, (), i, i)
                for i in range(1, page_total + 1)]
    target = get_outline_base_dir(world) / f"{sha}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(outline_payload(sha, "bloom.pdf", page_total, "present",
                                   sections, "tests")),
        encoding="utf-8",
    )
    return page_total


@pytest.fixture(scope="module")
def _template_world() -> Path:
    container = Path(tempfile.mkdtemp(prefix="los-retrieval-completeness-"))
    root = build_mini_repo(container)
    rich_world(root)
    if shutil.which("pdftotext") is not None:
        bloom = root.parent / "materials" / "source-demo-book" / "bloom.pdf"
        write_minimal_pdf(
            bloom,
            [f"Bloom filter page {i} explains hashing membership." for i in range(1, 15)],
        )
        _refresh_world(root)
        _write_bloom_outline(root, bloom)
    yield root
    shutil.rmtree(container, ignore_errors=True)


@pytest.fixture
def bloom_world(tmp_path: Path, _template_world: Path) -> Path:
    dest = tmp_path / "LearningOS"
    shutil.copytree(_template_world.parent, dest)
    (dest / "reading-memory").mkdir(mode=0o700, exist_ok=True)
    return dest / "repository"


def _ctx(root: Path, operation: str = "material.search") -> OpContext:
    return OpContext(
        root=root, operation=operation, channel="operator",
        invocation="query", gateway=None,
    )


def _search(root: Path, **request: object) -> dict[str, object]:
    payload = material_search(_ctx(root), {
        "query": "Bloom", "limit": 10, "json": True, **request,
    }).payload
    return dict(payload)


@needs_pdftotext
def test_l4_bloom_bounded_window_is_never_exhaustive_and_all_surfaces_agree(
    bloom_world: Path,
) -> None:
    full = _search(bloom_world)
    compact = _search(bloom_world, compact=True)
    validate_contract(bloom_world, "material-search.schema.json", full)
    validate_contract(bloom_world, "material-search-compact.schema.json", compact)

    assert len(full["hits"]) == 10
    completeness = full["completeness"]
    assert isinstance(completeness, dict)
    assert completeness["scope"] == "bounded-window"
    assert completeness["window"] == {"offset": 0, "limit": 10, "returned": 10}
    assert completeness["has_more"] is True
    assert completeness["truncated"] is True
    assert completeness["scan_truncated"] is False
    assert completeness["total_hits_known"] is True
    total = completeness["total_hits"]
    assert isinstance(total, int) and total >= 11
    assert completeness["continuation_required"] is True
    assert completeness["continuation_reason"] == "more-results"
    continuation = completeness["continuation"]
    assert isinstance(continuation, dict)
    assert continuation["available"] is True
    assert continuation["next_offset"] == 10
    assert continuation["expected_observations_required"] is True
    notice = completeness["notice"]
    assert isinstance(notice, str)
    assert f"Showing 10 of {total} matches" in notice
    assert "More results exist" in notice and "--offset 10" in notice
    # Compact is the same answer and carries the identical completeness object.
    assert compact["completeness"] == completeness
    assert [(h["page"], h["material"]) for h in compact["hits"]] == [
        (h["page"], h["material"]) for h in full["hits"]
    ]

    # The text/UI reply view is derived from the same builder.
    view = search_text_view(
        bloom_world, load_repo(bloom_world), query="Bloom", limit=10,
    )
    assert view["completeness"] == completeness
    rendered = material_search_text(view)
    # The last line says that there is more and gives the complete way to it.
    assert rendered.splitlines()[-1].endswith(
        f"More: the same call with `--offset 10 --expected-observations {view['digest16']}`."
    )
    assert search_text_view(
        bloom_world, load_repo(bloom_world), query="Bloom", limit=10, offset=10,
        expected_observations=view["digest16"],
    )["rows"]
    # Same ordered first page: text rows name the same physical pages as full JSON.
    full_handles = [
        f"{str(hit['sha256'])[:12]}:{hit['page']}" for hit in full["hits"]
    ]
    assert [row["handle"] for row in view["rows"]] == full_handles
    assert re.findall(r"^\d+ .*?\b([0-9a-f]{12}:\d+)\b", rendered, re.M) == full_handles

    # Direct engine result preserves ranking/hits and exposes the same completeness.
    direct = execute_search(bloom_world, "Bloom", limit=10)
    assert [h["page"] for h in direct.hits] == [h["page"] for h in full["hits"]]
    assert direct.completeness == completeness
    assert direct.total_hits == total and direct.total_hits_known is True
    assert direct.to_dict()["completeness"] == completeness


@needs_pdftotext
def test_l4_cli_text_and_compact_surfaces_show_continuation(bloom_world: Path) -> None:
    text = run_los(
        bloom_world, "material-search", "Bloom", "--limit", "10", "--text",
    )
    assert text.returncode == 0, text.stderr
    assert "More: the same call with `--offset 10 --expected-observations " in text.stdout
    compact = run_los(
        bloom_world, "material-search", "Bloom", "--limit", "10",
        "--compact", "--json",
    )
    assert compact.returncode == 0, compact.stderr
    payload = json.loads(compact.stdout)
    assert payload["contract"] == "material-search-compact-v1"
    completeness = payload["completeness"]
    assert completeness["has_more"] is True
    assert completeness["continuation_required"] is True
    assert completeness["total_hits_known"] is True
    assert "Showing 10 of " in completeness["notice"]


@needs_pdftotext
def test_complete_result_has_no_false_truncation_or_notice(bloom_world: Path) -> None:
    full = _search(bloom_world, limit=50)
    compact = _search(bloom_world, limit=50, compact=True)
    validate_contract(bloom_world, "material-search.schema.json", full)
    validate_contract(bloom_world, "material-search-compact.schema.json", compact)
    completeness = full["completeness"]
    assert isinstance(completeness, dict)
    assert completeness["scope"] == "complete-matched-set"
    assert completeness["has_more"] is False
    assert completeness["truncated"] is False
    assert completeness["scan_truncated"] is False
    assert completeness["total_hits"] == len(full["hits"]) == 14
    assert completeness["total_hits_known"] is True
    assert completeness["continuation_required"] is False
    assert completeness["continuation_reason"] is None
    continuation = completeness["continuation"]
    assert isinstance(continuation, dict)
    assert continuation["available"] is False
    assert continuation["next_offset"] is None
    assert completeness["notice"] is None
    assert compact["completeness"] == completeness

    view = search_text_view(
        bloom_world, load_repo(bloom_world), query="Bloom", limit=50,
    )
    assert view["completeness"] == completeness
    rendered = material_search_text(view)
    assert "More:" not in rendered and "--offset" not in rendered


@needs_pdftotext
def test_scan_cap_and_unknown_total_emit_null_total_and_continuation(
    bloom_world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(search_index, "SCAN_PAGE_CAP", 6)
    capped = _search(bloom_world, limit=50)
    validate_contract(bloom_world, "material-search.schema.json", capped)
    completeness = capped["completeness"]
    assert isinstance(completeness, dict)
    assert completeness["scope"] == "partial-scan"
    assert completeness["scan_truncated"] is True
    assert completeness["truncated"] is True
    assert completeness["total_hits"] is None
    assert completeness["total_hits_known"] is False
    assert completeness["continuation_required"] is True
    assert completeness["continuation_reason"] == "scan-truncated"
    continuation = completeness["continuation"]
    assert isinstance(continuation, dict)
    assert continuation["next_offset"] is None
    assert "scan was capped" in str(completeness["notice"])
    compact = _search(bloom_world, limit=50, compact=True)
    assert compact["completeness"] == completeness
    validate_contract(bloom_world, "material-search-compact.schema.json", compact)

    # A bounded window from a truncated scan keeps unknown total semantics.
    window = _search(bloom_world, limit=2)
    validate_contract(bloom_world, "material-search.schema.json", window)
    wcomp = window["completeness"]
    assert isinstance(wcomp, dict)
    assert wcomp["has_more"] is True
    assert wcomp["total_hits"] is None
    assert wcomp["total_hits_known"] is False
    assert wcomp["continuation_required"] is True
    assert wcomp["continuation"]["next_offset"] == 2
    assert "total unknown" in str(wcomp["notice"])

    # A non-exhaustive bounded channel with no has_more is still not claimed complete.
    bounded = build_completeness(
        offset=0, limit=10, returned=3, has_more=False,
        total_hits=None, total_hits_known=False, exhaustive=False,
    )
    assert bounded["scope"] == "bounded-window"
    assert bounded["total_hits"] is None
    assert bounded["total_hits_known"] is False


@needs_pdftotext
def test_legacy_payloads_without_completeness_still_validate(bloom_world: Path) -> None:
    full = _search(bloom_world)
    legacy = {key: value for key, value in full.items() if key != "completeness"}
    validate_contract(bloom_world, "material-search.schema.json", legacy)
    compact = _search(bloom_world, compact=True)
    legacy_compact = {
        key: value for key, value in compact.items() if key != "completeness"
    }
    validate_contract(bloom_world, "material-search-compact.schema.json", legacy_compact)
    # The compact projection of a pre-I-7 payload omits completeness cleanly.
    from learning_os.store.materials.presentation import compact_search_payload

    assert "completeness" not in compact_search_payload(legacy)


def _text_big_pdf(root: Path) -> Path:
    path = root.parent / "materials" / "demo" / "big.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_minimal_pdf(path, [f"filler page {n}" for n in range(1, 31)])
    return path


@needs_pdftotext
def test_pdf_span_bounded_window_carries_shared_completeness_notice(
    tmp_path: Path,
) -> None:
    root = build_mini_repo(tmp_path)
    _text_big_pdf(root)
    payload = dict(material_span(_ctx(root, "material.span"), {
        "material": "demo/big.pdf", "pages": "pdf pp. 1-25", "extract": True,
    }).payload)
    validate_contract(root, "material-span.schema.json", payload)
    span = payload["spans"][0]
    assert span["pages"] == list(range(1, 21))
    assert span["pages_unselected"] == 5
    completeness = payload["completeness"]
    assert isinstance(completeness, dict)
    assert completeness["scope"] == "bounded-window"
    assert completeness["window"]["limit"] == 20
    assert completeness["window"]["returned"] <= 20
    assert completeness["has_more"] is True
    assert completeness["truncated"] is True
    assert completeness["total_hits"] == 25
    assert completeness["total_hits_known"] is True
    assert completeness["continuation_required"] is True
    assert completeness["continuation_reason"] == "more-results"
    continuation = completeness["continuation"]
    assert isinstance(continuation, dict)
    assert continuation["available"] is False
    assert continuation["next_offset"] is None
    assert "narrow the page range" in str(continuation["hint"])
    notice = completeness["notice"]
    assert isinstance(notice, str)
    assert "Showing " in notice and "of 25 matches" in notice
    assert "narrow the page range" in notice
    assert "20-page ceiling" in str(payload["next_action"])
    assert notice in str(payload["next_action"])

    compact = dict(material_span(_ctx(root, "material.span"), {
        "material": "demo/big.pdf", "pages": "pdf pp. 1-25", "extract": True,
        "compact": True,
    }).payload)
    validate_contract(root, "material-span-compact.schema.json", compact)
    assert compact["completeness"] == completeness

    view_result = material_span(_ctx(root, "material.span"), {
        "material": "demo/big.pdf", "pages": "pdf pp. 1-25", "extract": True,
        "reply": "chat",
    })
    view = dict(view_result.text_view or {})
    assert view["completeness"] == completeness
    rendered = material_span_text(view)
    assert notice in rendered
    assert rendered.index(notice) < rendered.index("filler page")

    # Legacy span payloads without completeness remain valid (additive schema).
    legacy = {k: v for k, v in payload.items() if k != "completeness"}
    validate_contract(root, "material-span.schema.json", legacy)
    legacy_compact = {k: v for k, v in compact.items() if k != "completeness"}
    validate_contract(root, "material-span-compact.schema.json", legacy_compact)


def test_completeness_distinguishes_bounded_and_incomplete_coverage() -> None:
    bounded = build_completeness(
        offset=0, limit=10, returned=2, has_more=False, exhaustive=False,
    )
    assert bounded["scope"] == "bounded-window"
    assert bounded["exhaustive"] is False
    assert bounded["evidence_complete"] is False
    assert bounded["continuation_required"] is True
    assert bounded["continuation_reason"] == "bounded-window"
    assert "bounded-window" in bounded["continuation_reasons"]
    notice = bounded["notice"]
    assert isinstance(notice, str)
    assert "not an exhaustive match set" in notice

    gap = build_completeness(
        offset=0, limit=10, returned=3, has_more=False,
        total_hits=3, total_hits_known=True,
        coverage={"documents_indexed": 2, "documents_total": 5, "scope_complete": False},
    )
    assert gap["scope"] == "incomplete-coverage"
    assert gap["coverage_complete"] is False
    assert gap["exhaustive"] is False
    assert gap["evidence_complete"] is False
    assert gap["continuation_required"] is True
    assert gap["continuation_reason"] == "incomplete-coverage"
    assert "incomplete-coverage" in gap["continuation_reasons"]
    gap_notice = gap["notice"]
    assert isinstance(gap_notice, str)
    assert "2 of 5 documents indexed" in gap_notice
    assert "not corpus-wide complete" in gap_notice

    # Complete matched set over complete coverage stays notice-free.
    complete = build_completeness(
        offset=0, limit=10, returned=3, has_more=False,
        total_hits=3, total_hits_known=True,
        coverage={"documents_indexed": 5, "documents_total": 5, "scope_complete": True},
    )
    assert complete["exhaustive"] is True
    assert complete["evidence_complete"] is True
    assert complete["notice"] is None


def test_completeness_boundary_offset_and_simultaneous_reasons() -> None:
    boundary = build_completeness(
        offset=200, limit=10, returned=10, has_more=True,
        total_hits=None, total_hits_known=False,
    )
    continuation = boundary["continuation"]
    assert continuation["available"] is False
    assert continuation["next_offset"] is None
    assert "--offset 210" not in str(boundary["notice"])
    assert "exceeds the maximum offset 200" in str(continuation["hint"])
    assert "narrow the query or filters" in str(boundary["notice"])
    both = build_completeness(
        offset=0, limit=10, returned=10, has_more=True, scan_truncated=True,
        total_hits=None, total_hits_known=False,
    )
    assert both["scope"] == "partial-scan"
    assert both["continuation_reason"] == "more-results"
    assert "more-results" in both["continuation_reasons"]
    assert "scan-truncated" in both["continuation_reasons"]
    notice = str(both["notice"])
    assert "More results exist" in notice
    assert "scan was capped" in notice
    # Zero-return/zero-progress windows never propose an impossible continuation.
    zero = build_completeness(
        offset=0, limit=10, returned=0, has_more=True,
        total_hits=None, total_hits_known=False,
    )
    assert zero["continuation"]["available"] is False
    assert zero["continuation"]["next_offset"] is None
    assert "zero-progress" in zero["continuation_reasons"]
    assert "no forward progress" in str(zero["continuation"]["hint"])
    # Custom max_offset is honored.
    capped = build_completeness(
        offset=15, limit=10, returned=10, has_more=True, max_offset=20,
    )
    assert capped["continuation"]["next_offset"] is None
    assert "--offset 25" not in str(capped["notice"])


@needs_pdftotext
def test_l4_cli_boundary_offset_never_proposes_impossible_continuation(
    bloom_world: Path,
) -> None:
    first = run_los(
        bloom_world, "material-search", "Bloom", "--limit", "10", "--json",
    )
    assert first.returncode == 0, first.stderr
    payload = json.loads(first.stdout)
    digest = payload["observations_sha256"]
    boundary = run_los(
        bloom_world, "material-search", "Bloom", "--limit", "10",
        "--offset", "200", "--expected-observations", digest, "--json",
    )
    assert boundary.returncode == 0, boundary.stderr
    out = json.loads(boundary.stdout)
    validate_contract(bloom_world, "material-search.schema.json", out)
    completeness = out["completeness"]
    assert isinstance(completeness, dict)
    assert completeness["window"]["offset"] == 200
    if completeness["continuation"]["next_offset"] is not None:
        assert completeness["continuation"]["next_offset"] <= 200
    assert "--offset 210" not in str(completeness["notice"])


@needs_pdftotext
def test_study_span_wrapper_exposes_span_completeness(tmp_path: Path) -> None:
    root = build_mini_repo(tmp_path)
    (root.parent / "reading-memory").mkdir(mode=0o700, exist_ok=True)
    _text_big_pdf(root)
    session = "aaaaaaaa-1111-4111-8111-111111111111"
    payload = dict(material_study_span(_ctx(root, "material.study-span"), {
        "material": "demo/big.pdf", "pages": "pdf pp. 1-2", "extract": True,
        "session": session,
    }).payload)
    validate_contract(root, "material-study-span.schema.json", payload)
    completeness = payload["completeness"]
    assert isinstance(completeness, dict)
    assert completeness == payload["span"]["completeness"]
    assert completeness["scope"] == "complete-matched-set"
    assert completeness["notice"] is None
    legacy = {k: v for k, v in payload.items() if k != "completeness"}
    validate_contract(root, "material-study-span.schema.json", legacy)
