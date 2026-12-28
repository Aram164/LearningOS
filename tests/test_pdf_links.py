"""II-2B owned compact indexed PDF links and deterministic navigation."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import build_material_search_index as builder  # noqa: E402
import material_text  # noqa: E402
import materials_manifest  # noqa: E402
import pytest
from conftest import build_mini_repo  # noqa: E402
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    TextStringObject,
)
from repo_builders import write_minimal_pdf
from scenario_fixtures import FIXED_DAY, rich_world

from learning_os.domain.material_inventory import render_manifest  # noqa: E402
from learning_os.store.materials import pdf_links, search_index  # noqa: E402
from learning_os.store.materials.pdf_text import internal_references  # noqa: E402

needs_pdftotext = pytest.mark.skipif(
    shutil.which("pdftotext") is None, reason="pdftotext missing"
)


def _linked_pdf(path: Path, pages: int = 32) -> None:
    """A deterministic PDF with named/direct links and one >24-page reverse link."""
    texts = [
        f"Bloom filter page {number} discusses hashing and false positives."
        for number in range(1, pages + 1)
    ]
    write_minimal_pdf(path, texts)
    reader = PdfReader(str(path))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.add_named_destination("section.demo", 0)
    # Page 3 -> page 1 direct link (near).
    direct = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Link"),
        NameObject("/Rect"): ArrayObject([
            FloatObject(100), FloatObject(100), FloatObject(200), FloatObject(120),
        ]),
        NameObject("/Dest"): ArrayObject([
            writer.pages[0].indirect_reference, NameObject("/Fit"),
        ]),
        NameObject("/P"): writer.pages[2].indirect_reference,
    })
    writer.pages[2][NameObject("/Annots")] = ArrayObject([
        writer._add_object(direct),
    ])
    if pages >= 4:
        # Page 4 -> page 1 named link.
        named = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Rect"): ArrayObject([
                FloatObject(50), FloatObject(50), FloatObject(150), FloatObject(70),
            ]),
            NameObject("/A"): DictionaryObject({
                NameObject("/S"): NameObject("/GoTo"),
                NameObject("/D"): TextStringObject("section.demo"),
            }),
            NameObject("/P"): writer.pages[3].indirect_reference,
        })
        writer.pages[3][NameObject("/Annots")] = ArrayObject([
            writer._add_object(named),
        ])
    if pages >= 30:
        # Page 30 -> page 1 reverse link, 29 pages apart (>24-page scan).
        long_reverse = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Rect"): ArrayObject([
                FloatObject(20), FloatObject(20), FloatObject(120), FloatObject(40),
            ]),
            NameObject("/Dest"): ArrayObject([
                writer.pages[0].indirect_reference, NameObject("/Fit"),
            ]),
            NameObject("/P"): writer.pages[29].indirect_reference,
        })
        writer.pages[29][NameObject("/Annots")] = ArrayObject([
            writer._add_object(long_reverse),
        ])
    with path.open("wb") as handle:
        writer.write(handle)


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


def _write_outline(root: Path, sha: str, pages: int) -> None:
    sections = [
        search_index.OutlineSection("Chapter 1 Bloom", 0, (), 1, 10),
        search_index.OutlineSection("Index", 0, (), 11, pages),
    ]
    base = search_index.get_outline_base_dir(root)
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{sha}.json").write_text(
        json.dumps(search_index.outline_payload(
            sha, "linked.pdf", pages, "present", sections, "tests",
        )),
        encoding="utf-8",
    )


@pytest.fixture(scope="module")
def _template_world() -> Path:
    container = Path(tempfile.mkdtemp(prefix="los-pdf-links-tpl-"))
    root = build_mini_repo(container)
    rich_world(root)
    materials = root.parent / "materials"
    pdf_path = materials / "source-demo-book" / "linked.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    _linked_pdf(pdf_path)
    if shutil.which("pdftotext") is not None:
        _refresh_world(root)
        sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        _write_outline(root, sha, 32)
        result = pdf_links.build_link_index(root)
        assert result["status"] == "built"
    yield root
    shutil.rmtree(container, ignore_errors=True)


@pytest.fixture
def world(tmp_path: Path, _template_world: Path) -> Path:
    dest = tmp_path / "LearningOS"
    shutil.copytree(_template_world.parent, dest)
    return dest / "repository"


def _linked_sha(world: Path) -> str:
    path = world.parent / "materials" / "source-demo-book" / "linked.pdf"
    return hashlib.sha256(path.read_bytes()).hexdigest()


@needs_pdftotext
def test_compact_schema_roundtrip_and_metadata(world: Path) -> None:
    status, reader, diagnostic = pdf_links.open_link_reader(world)
    assert (status, diagnostic) == ("current", None)
    assert reader is not None
    meta = reader.meta
    assert meta["schema_version"] == str(pdf_links.LINK_SCHEMA_VERSION)
    assert int(meta["doc_count"]) >= 1
    assert int(meta["anchor_count"]) >= 1
    assert int(meta["link_count"]) >= 3
    sha = _linked_sha(world)
    doc = reader.document(sha)
    assert doc is not None and doc["status"] == "ok"
    assert doc["anchors"] == 1 and doc["links"] == 3
    con = sqlite3.connect(str(pdf_links.link_index_path(world)))
    try:
        columns = {
            table: [row[1] for row in con.execute(f"PRAGMA table_info({table})")]
            for table in ("meta", "docs", "doc_anchors", "page_links")
        }
    finally:
        con.close()
    assert columns["doc_anchors"] == [
        "doc_id", "dest_name", "target_page", "target_y",
    ]
    assert columns["page_links"][:5] == [
        "doc_id", "src_page", "dst_page", "link_kind", "dest_name",
    ]
    # Integer-keyed compact tables hold no sha/text columns in row tables.
    assert "sha256" not in columns["page_links"]
    assert "anchor_text" not in columns["page_links"]
    assert "invoking_sentence" not in columns["page_links"]


@needs_pdftotext
def test_incremental_build_reuses_unchanged_and_retries_prunes(
    world: Path, tmp_path: Path,
) -> None:
    first = pdf_links.build_link_index(world)
    assert first["status"] == "current"
    assert first["counts"]["reused"] >= 1
    materials = world.parent / "materials"
    second_pdf = materials / "source-demo-book" / "linked-two.pdf"
    _linked_pdf(second_pdf, pages=3)
    _refresh_world(world)
    # Add a second doc: only the new digest is extracted, others reuse.
    result = pdf_links.build_link_index(world)
    assert result["status"] == "built"
    assert result["counts"].get("reused", 0) >= 1
    assert result["counts"].get("ok", 0) == 1
    second_sha = hashlib.sha256(second_pdf.read_bytes()).hexdigest()
    status, reader, _ = pdf_links.open_link_reader(world)
    assert status == "current" and reader is not None
    assert reader.document(second_sha) is not None
    # Remove the second doc; rebuild prunes it and leaves the first.
    second_pdf.unlink()
    _refresh_world(world)
    result = pdf_links.build_link_index(world)
    assert result["status"] == "built"
    status, reader, _ = pdf_links.open_link_reader(world)
    assert status == "current" and reader is not None
    assert reader.document(second_sha) is None
    assert reader.document(_linked_sha(world)) is not None
    # Failed publication preserves the previous valid index and cleans temp.
    target = pdf_links.link_index_path(world)
    before = target.read_bytes()
    with patch("learning_os.store.materials.pdf_links.os.replace",
               side_effect=OSError(28, "ENOSPC")):
        with pytest.raises(OSError):
            pdf_links.build_link_index(world, force=True)
    assert target.read_bytes() == before
    assert not list(target.parent.glob(".references.*.tmp.sqlite3"))
    status, _reader, _ = pdf_links.open_link_reader(world)
    assert status == "current"


@needs_pdftotext
def test_large_pdf_isolated_in_subprocess_and_timeout_status(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf = world.parent / "materials" / "source-demo-book" / "linked.pdf"
    # Threshold 1 byte forces the subprocess path; the parent extractor is
    # patched to fail, proving the child did the extraction.
    monkeypatch.setattr(
        pdf_links, "extract_pdf_links_and_anchors",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("parent extractor called")),
    )
    data = pdf_links.extract_for_build(pdf, large_pdf_bytes=1)
    assert data.status == "ok"
    assert len(data.links) >= 3
    assert len(data.anchors) == 1
    # Bounded timeout is recorded as a status without poisoning the index.
    result = pdf_links.build_link_index(world, force=True, large_pdf_bytes=1)
    assert result["status"] == "built"
    status, reader, _ = pdf_links.open_link_reader(world)
    assert status == "current" and reader is not None


@needs_pdftotext
def test_long_window_miss_is_found_by_index_and_fallback_is_honest(world: Path) -> None:
    sha = _linked_sha(world)
    pdf = world.parent / "materials" / "source-demo-book" / "linked.pdf"
    content = pdf.read_bytes()
    fallback = internal_references(content, [1])
    assert not any("p.30" in line for line in fallback)
    payload = pdf_links.navigate_handle(
        world, f"{sha[:12]}:1", "links",
    )
    assert payload["link_index_status"] == "current"
    scope = payload["link_scope"]
    assert isinstance(scope, dict) and scope["mode"] == "indexed"
    assert scope["complete"] is True
    links = payload["links"]
    assert isinstance(links, list)
    assert any(
        row["direction"] == "incoming" and row["src_page"] == 30
        and row["target_page"] == 30 and row["kind"] == "direct"
        and row["handle"].endswith(":30")
        for row in links
    )
    # Outgoing page 3 links to page 1 and page 30 reverse is visible on 30.
    outgoing = pdf_links.navigate_handle(world, f"{sha[:12]}:30", "links")
    assert any(
        row["direction"] == "outgoing" and row["target_page"] == 1
        and row["handle"].endswith(":1")
        for row in outgoing["links"]
    )
    # Missing index falls back to the bounded 24-page scan with scope notice.
    pdf_links.link_index_path(world).unlink()
    fallback_payload = pdf_links.navigate_handle(world, f"{sha[:12]}:1", "links")
    assert fallback_payload["link_index_status"] == "missing"
    fscope = fallback_payload["link_scope"]
    assert isinstance(fscope, dict)
    assert fscope["mode"] == "bounded-fallback"
    assert fscope["complete"] is False
    assert "24-page" in str(fscope["note"])
    assert not any(
        row["direction"] == "incoming" and row["src_page"] == 30
        for row in fallback_payload["links"]
    )


@needs_pdftotext
def test_chapters_orientation_cards_scope_and_multi_book_determinism(world: Path) -> None:
    sha = _linked_sha(world)
    cards = [{
        "card": f"card-{sha[:16]}-p1-2",
        "version": 2,
        "recorded_source_digest": sha,
        "inspected_range": {"start": 1, "end": 2},
    }]
    chapters = pdf_links.navigate_handle(
        world, f"{sha[:12]}:1", "chapters", cards=cards)
    assert chapters["chapter"] == "Chapter 1 Bloom"
    assert chapters["span"] == [1, 10]
    assert chapters["cards_scope"] == "session"
    assert chapters["cards"] == [[f"card-{sha[:16]}-p1-2", 2]]
    assert chapters["covered"] == [1, 2]
    assert chapters["gaps"] == list(range(3, 11))
    no_cards = pdf_links.navigate_handle(world, f"{sha[:12]}:1", "chapters")
    assert no_cards["cards_scope"] == "none"
    # Without authorized study access no card coverage was inspected: omit
    # coverage fields instead of claiming an absence of stored knowledge.
    assert "cards" not in no_cards
    assert "gaps" not in no_cards
    assert "covered" not in no_cards
    orientation = pdf_links.navigate_handle(
        world, f"{sha[:12]}:1", "orientation", cards=cards)
    assert orientation["chapter"] == "Chapter 1 Bloom"
    assert any(row["src_page"] == 30 for row in orientation["links"])
    again = pdf_links.navigate_handle(
        world, f"{sha[:12]}:1", "orientation", cards=cards)
    assert orientation == again
    # Multi-book H4-det deterministic orientation envelope.
    multi = pdf_links.navigation_payload(
        world, [f"{sha[:12]}:1", f"{sha[:12]}:30"], "orientation", cards=cards)
    assert multi["contract"] == "material-navigation-v1"
    assert len(multi["results"]) == 2
    assert multi == pdf_links.navigation_payload(
        world, [f"{sha[:12]}:1", f"{sha[:12]}:30"], "orientation", cards=cards)
    with pytest.raises(pdf_links.NavigationError) as exc:
        pdf_links.navigate_handle(world, f"{sha[:12]}:999", "chapters")
    assert exc.value.reason == "page-out-of-range"


@needs_pdftotext
def test_source_change_and_stale_link_index_never_serve_stale_links(world: Path) -> None:
    sha = _linked_sha(world)
    pdf = world.parent / "materials" / "source-demo-book" / "linked.pdf"
    original = pdf.read_bytes()
    pdf.write_bytes(original + b"\n% changed\n")
    with pytest.raises(pdf_links.NavigationError) as exc:
        pdf_links.navigate_handle(world, f"{sha[:12]}:1", "links")
    assert exc.value.reason == "source-stale"
    # Restore the linked bytes and add another PDF; rebuilding the material
    # index moves its identity while the link index remains for the same sha.
    pdf.write_bytes(original)
    write_minimal_pdf(
        world.parent / "materials" / "source-demo-book" / "extra.pdf",
        ["extra page"],
    )
    _refresh_world(world)
    status, reader, _ = pdf_links.open_link_reader(world)
    assert status == "stale" and reader is None
    payload = pdf_links.navigate_handle(world, f"{sha[:12]}:1", "links")
    assert payload["link_index_status"] == "stale"
    assert payload["link_scope"]["mode"] == "bounded-fallback"


@needs_pdftotext
def test_sentence_extraction_stays_on_inspected_pages_only(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha = _linked_sha(world)
    calls: list[dict[int, object]] = []
    original = pdf_links.extract_invoking_sentences_for_pages

    def spy(pdf_path: Path, rects, *, timeout_s: int = 5):
        calls.append(dict(rects))
        return original(pdf_path, rects, timeout_s=timeout_s)

    monkeypatch.setattr(pdf_links, "extract_invoking_sentences_for_pages", spy)
    payload = pdf_links.navigate_handle(world, f"{sha[:12]}:1", "links")
    assert payload["links"]
    assert calls and set(calls[0]).issubset({1} | set(range(1, 33)))
    # Only inspected page 1 (no outgoing links; up to six incoming pages).
    assert len(calls[0]) <= pdf_links.INCOMING_SOURCE_LIMIT
    # A navigation without links on that page never spawns Poppler.
    calls.clear()
    pdf_links.navigate_handle(world, f"{sha[:12]}:2", "chapters")
    assert calls == []


@needs_pdftotext
def test_document_status_preserved_and_incomplete_extraction_never_complete(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha = _linked_sha(world)
    # Synthetic non-ok statuses are preserved, never reported as ok links.
    con = sqlite3.connect(str(pdf_links.link_index_path(world)))
    con.execute("UPDATE docs SET status='encrypted' WHERE sha256=?", (sha,))
    con.commit()
    con.close()
    status, reader, _ = pdf_links.open_link_reader(world)
    assert status == "current" and reader is not None
    try:
        assert reader.links_for_page(sha, 1) == ("encrypted", [])
    finally:
        reader.close()
    payload = pdf_links.navigate_handle(world, f"{sha[:12]}:1", "links")
    scope = payload["link_scope"]
    assert payload["link_index_status"] == "current"
    assert scope["mode"] == "bounded-fallback"
    assert scope["complete"] is False
    assert scope["document_status"] == "encrypted"
    assert "encrypted" in str(scope["note"])

    # Capped annotation extraction is recorded as incomplete, never as complete.
    monkeypatch.setattr(pdf_links, "MAX_ANNOTATIONS_PER_PAGE", 0)
    result = pdf_links.build_link_index(world, force=True)
    assert result["status"] == "built"
    assert int(result["meta"]["incomplete_count"]) >= 1  # type: ignore[index]
    status, reader, _ = pdf_links.open_link_reader(world)
    assert status == "current" and reader is not None
    try:
        doc = reader.document(sha)
        assert doc is not None and doc["status"] == "ok"
        assert doc["incomplete"] is True
        assert "annotation-cap" in str(doc["incomplete_reason"])
        assert reader.links_for_page(sha, 1)[0] == "ok"
    finally:
        reader.close()
    incomplete = pdf_links.navigate_handle(world, f"{sha[:12]}:1", "links")
    iscope = incomplete["link_scope"]
    assert iscope["mode"] == "indexed"
    assert iscope["complete"] is False
    assert iscope["document_incomplete"] is True
    assert "annotation-cap" in str(iscope["incomplete_reason"])
    assert "not exhaustive" in str(iscope["note"])


def test_timeout_is_not_swallowed_by_inner_catches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pypdf

    dummy = tmp_path / "fake.pdf"
    dummy.write_bytes(b"%PDF-1.4 fake")

    class _Boom:
        def get_object(self):
            raise pdf_links._PDFTimeout("simulated alarm")

    class _Annots:
        def get_object(self):
            return [_Boom()]

    class _Page:
        indirect_reference = None
        mediabox = type("_Box", (), {"height": 792.0})()

        def get(self, key):
            return _Annots() if key == "/Annots" else None

    class _FakeReader:
        is_encrypted = False
        named_destinations: dict[str, object] = {}
        pages = [_Page()]

        def __init__(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(pypdf, "PdfReader", _FakeReader)
    data = pdf_links.extract_pdf_links_and_anchors(dummy, timeout_s=5)
    assert data.status == "timeout"
    assert data.links == () and data.anchors == ()


@needs_pdftotext
def test_missing_rows_retry_corrupt_recovery_and_force_rebuild_semantics(
    world: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha = _linked_sha(world)
    target = pdf_links.link_index_path(world)
    # Missing row while meta still matches: fast path must not accept it.
    con = sqlite3.connect(str(target))
    con.execute("DELETE FROM docs WHERE sha256=?", (sha,))
    con.commit()
    con.close()
    rebuilt = pdf_links.build_link_index(world)
    assert rebuilt["status"] == "built"
    status, reader, _ = pdf_links.open_link_reader(world)
    assert status == "current" and reader is not None
    assert reader.document(sha)["status"] == "ok"  # type: ignore[index]
    reader.close()

    # Retryable timeout row on ordinary refresh is re-extracted.
    con = sqlite3.connect(str(target))
    con.execute("UPDATE docs SET status='timeout' WHERE sha256=?", (sha,))
    con.commit()
    con.close()
    retried = pdf_links.build_link_index(world)
    assert retried["status"] == "built"
    assert retried["counts"].get("ok", 0) >= 1  # type: ignore[union-attr]
    status, reader, _ = pdf_links.open_link_reader(world)
    assert status == "current" and reader is not None
    assert reader.document(sha)["status"] == "ok"  # type: ignore[index]
    reader.close()

    # A corrupt database recovers from a clean temp file.
    target.write_bytes(b"not a sqlite database")
    recovered = pdf_links.build_link_index(world)
    assert recovered["status"] == "built"
    status, reader, _ = pdf_links.open_link_reader(world)
    assert status == "current" and reader is not None
    assert reader.document(sha) is not None  # type: ignore[union-attr]
    reader.close()

    # force=True is a full rebuild: every active doc is extracted, no reuse.
    calls: list[str] = []
    original = pdf_links.extract_for_build

    def spy(pdf_path: Path, **kwargs):
        calls.append(str(pdf_path))
        return original(pdf_path, **kwargs)

    monkeypatch.setattr(pdf_links, "extract_for_build", spy)
    forced = pdf_links.build_link_index(world, force=True)
    assert forced["status"] == "built"
    assert "reused" not in forced["counts"]  # type: ignore[operator]
    assert len(calls) >= 1


@needs_pdftotext
def test_pinned_link_generation_and_navigation_option_scope(world: Path) -> None:
    sha = _linked_sha(world)
    status, reader, _ = pdf_links.open_link_reader(world)
    assert status == "current" and reader is not None
    # Replace the index while the pinned reader is open: its connection stays
    # on the generation whose metadata it reported.
    pdf_links.build_link_index(world, force=True)
    assert reader.links_for_page(sha, 1)[0] == "ok"
    assert reader.document(sha) is not None  # type: ignore[union-attr]
    reader.close()
    status2, reader2, _ = pdf_links.open_link_reader(world)
    assert status2 == "current" and reader2 is not None
    reader2.close()

    from repo_builders import run_los

    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_search
    from learning_os.store.contracts.json_schema import validate_contract
    from learning_os.store.materials.reading_cards import ReadingStore

    ctx = OpContext(root=world, operation="material.search", channel="operator",
                    invocation="query", gateway=None)
    base = {"query": f"{sha[:12]}:1", "navigation": "chapters"}
    plain = dict(material_search(ctx, base).payload)
    validate_contract(world, "material-navigation.schema.json", plain)
    result = plain["results"][0]
    assert result["cards_scope"] == "none"
    assert "cards" not in result and "gaps" not in result
    for extra in (
        {"unit": "unit-x"}, {"source": "source-x"}, {"material": "a.pdf"},
        {"mode": "hybrid"}, {"limit": 5}, {"offset": 10}, {"compact": True},
        {"reply": "text"}, {"also": "second"}, {"expected_observations": "x"},
    ):
        with pytest.raises(Exception) as exc:
            material_search(ctx, {**base, **extra})
        assert "navigation-unsupported-option" in str(
            getattr(exc.value, "site", "") or exc.value) or "does not accept" in str(exc.value)
    session = "aaaaaaaa-1111-4111-8111-111111111111"
    with ReadingStore(world).locked(create=True):
        pass
    session_payload = dict(material_search(ctx, {**base, "session": session}).payload)
    validate_contract(world, "material-navigation.schema.json", session_payload)
    scoped = session_payload["results"][0]
    assert scoped["cards_scope"] == "session"
    assert scoped["cards"] == [] and scoped["gaps"] == list(range(1, 11))
    refused = run_los(world, "material-search", f"{sha[:12]}:1",
                      "--navigation", "chapters", "--unit", "unit-x")
    assert refused.returncode != 0
    assert "does not accept --unit" in refused.stdout + refused.stderr
    accepted = run_los(world, "material-search", f"{sha[:12]}:1",
                       "--navigation", "chapters", "--session", session)
    assert accepted.returncode == 0, accepted.stderr
    out = json.loads(accepted.stdout)
    validate_contract(world, "material-navigation.schema.json", out)
    assert out["results"][0]["cards_scope"] == "session"


def test_worker_cli_and_symlink_material_refusal(tmp_path: Path) -> None:
    pdf = tmp_path / "linked.pdf"
    _linked_pdf(pdf, pages=3)
    assert pdf_links.main(["--extract-one", str(pdf), "--timeout", "5"]) == 0
    assert pdf_links.main(["--bogus"]) == 2
    # Symlink under the materials root is refused by the shared opener.
    world_container = tmp_path / "LearningOS"
    root = build_mini_repo(world_container)
    rich_world(root)
    pdf_links_dir = root.parent / "materials" / "source-demo-book"
    pdf_links_dir.mkdir(parents=True, exist_ok=True)
    target = pdf_links_dir / "linked.pdf"
    _linked_pdf(target, pages=3)
    if shutil.which("pdftotext") is not None:
        _refresh_world(root)
        pdf_links.build_link_index(root)
        sha = hashlib.sha256(target.read_bytes()).hexdigest()
        outside = tmp_path / "outside.pdf"
        shutil.copy2(target, outside)
        target.unlink()
        target.symlink_to(outside)
        with pytest.raises(pdf_links.NavigationError) as exc:
            pdf_links.navigate_handle(root, f"{sha[:12]}:1", "chapters")
        assert exc.value.reason == "source-stale"


def test_large_annotation_stream_skips_unrelated_siblings_and_checks_xref():
    from types import SimpleNamespace

    from pypdf.generic import IndirectObject, NumberObject, StreamObject

    class Stream(StreamObject):
        def get_data(self):
            return self.header + link + b"[" + b"0 " * (1 << 20) + b"]"

    link = b"<</Subtype /Link>> "
    stream = Stream()
    stream.update({"/Type": "/ObjStm", "/N": NumberObject(2)})
    stream.header = f"12 0 13 {len(link)} ".encode()
    stream.update({"/First": NumberObject(len(stream.header))})
    reader = SimpleNamespace(xref_objStm={12: (3, 0)}, get_object=lambda n: stream if n == 3 else None)
    ref = IndirectObject(12, 0, reader)
    assert pdf_links._annotation_object(reader, ref)["/Subtype"] == "/Link"
    reader.xref_objStm[12] = (3, 1)
    with pytest.raises(ValueError, match="ambiguous"):
        pdf_links._annotation_object(reader, ref)


@needs_pdftotext
def test_navigation_reuses_one_verified_digest_across_handles(world, monkeypatch):
    from learning_os.store.material_observations import LiveMaterialObservations

    observations = LiveMaterialObservations(world)
    monkeypatch.setattr(pdf_links, "LiveMaterialObservations", lambda root: observations)
    sha = _linked_sha(world)
    result = pdf_links.navigation_payload(world, [f"{sha[:12]}:1", f"{sha[:12]}:30"], "links")
    assert len(result["results"]) == 2
    assert observations.byte_hashes == 1
