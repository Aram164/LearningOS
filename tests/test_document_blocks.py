"""R3.1 document-aware search index: layout blocks and structure coverage.

The parser on synthetic ``pdftotext -layout`` text (captions, numbered
statements, headings, and lines that only look like them), the MLE-STAR p. 11
shape where Table 6's caption sits under Table 5's numbers, and the builder
and search end to end on the R1 world: blocks on hits carry
``block_attribution: "layout-heuristic"`` (D-R3-5), ``structure_coverage``
counts what was searched, a missing or misaligned layout falls back to page
text, parsed blocks are reused by digest, and an index another schema built is
"rebuild", never "corrupt".
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_material_search_index as builder  # noqa: E402
import material_text  # noqa: E402
from conftest import build_mini_repo  # noqa: E402
from test_research_memory import BOOK, MLE_PDF, _setup_world  # noqa: E402

from learning_os.store.materials.document_blocks import (  # noqa: E402
    BLOCK_PARSER,
    MAX_HIT_BLOCKS,
    hit_blocks,
    parse_document_blocks,
    parse_page_blocks,
)
from learning_os.store.materials.search_index import (  # noqa: E402
    SCHEMA_VERSION,
    execute_search,
    get_search_base_dir,
    open_index,
)

needs_pdftotext = pytest.mark.skipif(shutil.which("pdftotext") is None,
                                     reason="pdftotext missing")
RESPONSE_SCHEMA = json.loads(
    (ROOT / "system" / "schema" / "material-search.schema.json").read_text(encoding="utf-8"))

# The shape of MLE-STAR p. 11 under pdftotext -layout: Table 5's caption and
# numbers, then Table 6's caption directly under them (R1 C10).
MLE_P11_LAYOUT = """\
Table 5: Improvement failure when not using data leakage checker A_leakage
on spaceship-titanic competition.
   Metric      Validation        Test
   Accuracy    0.8188 -> 0.8677  0.8033 -> 0.7343

Table 6: Ablation study of data usage checker A_data on nomad2018-predicting.
   Model             RMSLE
   MLE-STAR (no)     0.0591
   MLE-STAR (yes)    0.0559

4.3 Discussion of the ablations
"""


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def test_captions_statements_and_headings_open_blocks():
    page = "\n".join([
        "Satz 6.12 (Hauptsatz) Sei f stetig.",
        "  Dann gilt die Aussage.",
        "",
        "Abb. 3 Ein Graph",
        "Fig.4b Detail",
        "Tab. 2 Werte",
        "Exercise 2.6.5 Show that the sum converges.",
        "Algorithm 1 Greedy selection",
        "3.2 Method",
    ])
    blocks = parse_page_blocks(page, 7)
    assert [(b.kind, b.label) for b in blocks] == [
        ("statement", "Satz 6.12"),
        ("figure", "Abbildung 3"),
        ("figure", "Figure 4b"),
        ("table", "Table 2"),
        ("statement", "Exercise 2.6.5"),
        ("algorithm", "Algorithm 1"),
        ("heading", "3.2 Method"),
    ]
    assert blocks[0].snippet == "Satz 6.12 (Hauptsatz) Sei f stetig. Dann gilt die Aussage.", (
        "a block keeps the lines under its label up to the next blank line")
    # Zero-padded, so ordering by id is reading order.
    assert [b.block_id for b in blocks][:2] == ["p7-b01", "p7-b02"]
    assert {b.page_no for b in blocks} == {7}


def test_lines_that_only_look_like_labels_open_nothing():
    page = "\n".join([
        "Table of contents",          # no number
        "Tables 5 and 6 compare",     # plural, not a caption
        "Figure5x is a name",         # no space before the number
        "Figure 5x2 is a name",       # the number runs into a word
        "12.5 13.4 0.8033 0.7343",    # a data row, not a heading
        "2.1 " + "word " * 30,        # too long for a heading
        "1 Introduction",             # a single number is not a section number
    ])
    assert parse_page_blocks(page, 1) == []


def test_mle_star_p11_shape_keeps_both_captions_and_their_lines():
    blocks = parse_page_blocks(MLE_P11_LAYOUT, 11)
    labels = [b.label for b in blocks]
    assert labels == ["Table 5", "Table 6", "4.3 Discussion of the ablations"]
    table5, table6 = blocks[0], blocks[1]
    assert "0.8033 -> 0.7343" in table5.snippet and "0.0591" not in table5.snippet
    assert "0.0591" in table6.snippet
    # A query for Table 6's value finds the Table 6 block (the lone "0" of
    # "0.0591" matches nothing); the label says where a caption is printed,
    # never which table a value belongs to.
    [found] = hit_blocks(blocks, ["0", "0591"])
    assert found == {"block_id": table6.block_id, "kind": "table", "label": "Table 6"}
    # Naming a label beats sharing words with another block.
    named = hit_blocks(blocks, ["table", "6", "accuracy"])
    assert [item["label"] for item in named] == ["Table 6", "Table 5"]


def test_hit_blocks_rank_by_matched_words_and_stop_at_three():
    page = "\n\n".join(f"Table {n}: accuracy and loss" + (" bonus" if n == 4 else "")
                       for n in range(1, 6))
    blocks = parse_page_blocks(page, 2)
    assert len(blocks) == 5
    chosen = hit_blocks(blocks, ["accuracy", "bonus"])
    assert len(chosen) == MAX_HIT_BLOCKS
    assert chosen[0]["label"] == "Table 4", "the block holding both words ranks first"
    assert all(set(item) == {"block_id", "kind", "label"} for item in chosen)
    assert hit_blocks(blocks, ["absent"]) == []


def test_document_pages_are_numbered_from_one():
    blocks = parse_document_blocks(["no labels here", "Figure 2 A plot"])
    assert [(b.page_no, b.label) for b in blocks] == [(2, "Figure 2")]


# ---------------------------------------------------------------------------
# Builder and search
# ---------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path: Path) -> Path:
    root = _setup_world(build_mini_repo(tmp_path))
    assert material_text.main([
        "--cache-dir", str(root / "generated" / ".text-cache"),
        "--manifest", str(root / "records" / "materials-manifest.yaml"),
        "--materials-root", str(root.parent / "materials")]) == 0
    return root


def _sha(world: Path, rel: str) -> str:
    return hashlib.sha256((world.parent / "materials" / rel).read_bytes()).hexdigest()


def _validated(result: object) -> dict[str, object]:
    payload = result.to_dict()  # type: ignore[attr-defined]
    doc = dict(payload)
    doc.setdefault("snapshot_id", "sha256:" + "0" * 64)
    jsonschema.validate(doc, RESPONSE_SCHEMA)
    return payload


def _layout_rows(world: Path) -> dict[str, tuple[str, int, str]]:
    reader = open_index(world)
    try:
        return {str(sha): (str(status), int(pages), str(parser)) for sha, status, pages, parser
                in reader.connect().execute("SELECT sha256, status, pages, parser FROM doc_layout")}
    finally:
        reader.close()


@needs_pdftotext
def test_build_parses_layout_and_hits_carry_heuristic_blocks(world: Path):
    _f16, _path, meta = builder.build_index_generation(world)
    rows = _layout_rows(world)
    mle = _sha(world, MLE_PDF)
    assert rows[mle] == ("parsed", 12, BLOCK_PARSER)
    assert meta["block_parser"] == BLOCK_PARSER
    assert int(meta["structured_pages"]) == int(meta["pages_total"])
    assert int(meta["fallback_pages"]) == 0

    payload = _validated(execute_search(world, "Table 5 improvement failure", limit=3))
    top = payload["hits"][0]
    assert (top["sha256"], top["page"]) == (mle, 11)
    assert top["blocks"] == [
        {"block_id": "p11-b01", "kind": "table", "label": "Table 5"},
        {"block_id": "p11-b02", "kind": "table", "label": "Table 6"},
    ]
    assert top["block_attribution"] == "layout-heuristic"
    coverage = payload["structure_coverage"]
    assert coverage["fallback_pages"] == 0 and coverage["structured_pages"] > 0
    assert coverage["attribution"] == "layout-heuristic"

    # A hit on a page without a block carries none and no attribution.
    plain = _validated(execute_search(world, "bounded error discussion", limit=1))
    assert plain["hits"][0]["blocks"] == []
    assert plain["hits"][0]["block_attribution"] is None


@needs_pdftotext
def test_structure_coverage_counts_only_the_searched_scope(world: Path):
    builder.build_index_generation(world)
    reader = open_index(world)
    try:
        docs = dict(reader.docs)
    finally:
        reader.close()
    def _pages(**scope: str) -> int:
        payload = _validated(execute_search(world, "validation score empirical ablation",
                                            **scope))
        coverage = payload["structure_coverage"]
        return coverage["structured_pages"] + coverage["fallback_pages"]

    assert _pages(material=BOOK) == docs[_sha(world, BOOK)].pages_total
    assert _pages() == sum(doc.pages_total for doc in docs.values())
    assert _pages(material=BOOK) < _pages()


@needs_pdftotext
@pytest.mark.parametrize(("layout", "status"), [
    (lambda content: None, "layout-unavailable"),
    (lambda content: ["only one page"], "page-count-mismatch"),
])
def test_missing_or_misaligned_layout_falls_back_to_page_text(world, monkeypatch, layout, status):
    monkeypatch.setattr(builder, "pdf_layout_pages", layout)
    _f16, _path, meta = builder.build_index_generation(world)
    assert {row[0] for row in _layout_rows(world).values()} == {status}
    assert int(meta["structured_pages"]) == 0
    assert int(meta["fallback_pages"]) == int(meta["pages_total"])
    payload = _validated(execute_search(world, "Table 5 improvement failure", limit=1))
    assert payload["hits"][0]["blocks"] == [], "search still answers, from page text"
    assert payload["hits"][0]["block_attribution"] is None
    assert payload["structure_coverage"]["structured_pages"] == 0


@needs_pdftotext
def test_parsed_layouts_are_reused_by_digest_and_failures_are_retried(world, monkeypatch):
    monkeypatch.setattr(builder, "pdf_layout_pages", lambda content: None)
    builder.build_index_generation(world)
    assert {row[0] for row in _layout_rows(world).values()} == {"layout-unavailable"}
    monkeypatch.undo()

    builder.build_index_generation(world, force=True)
    parsed = _layout_rows(world)
    assert {row[0] for row in parsed.values()} == {"parsed"}, "an unparsed digest is retried"

    def _never(content: bytes) -> list[str]:
        raise AssertionError("a parsed digest must not run pdftotext again")

    monkeypatch.setattr(builder, "pdf_layout_pages", _never)
    builder.build_index_generation(world, force=True)
    assert _layout_rows(world) == parsed
    payload = _validated(execute_search(world, "Table 5 improvement failure", limit=1))
    assert payload["hits"][0]["blocks"][0]["label"] == "Table 5"


def test_an_index_from_the_previous_schema_is_rebuild_not_corrupt(tmp_path: Path):
    base = get_search_base_dir(tmp_path)
    base.mkdir(parents=True)
    old = base / "index-1111111111111111.sqlite3"
    con = sqlite3.connect(str(old))
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);")
    con.executemany("INSERT INTO meta VALUES (?, ?);", [
        ("schema_version", str(SCHEMA_VERSION - 1)),
        ("tokenizer", "unicode61 remove_diacritics 2"), ("fingerprint", "1" * 64),
        ("extractor", "pdftotext+pypdf"), ("built_at", "2026-12-06T00:00:00Z"),
        *((key, "0") for key in ("documents_indexed", "documents_total",
                                 "documents_without_text", "pages_indexed",
                                 "pages_without_text", "pages_total")),
    ])
    con.commit()
    con.close()
    result = execute_search(tmp_path, "anything", index_path=old)
    assert (result.status, result.reason) == ("unavailable", "index_incompatible")
    assert "Rebuild" in (result.message or "")
