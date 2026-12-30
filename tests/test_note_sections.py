"""Tests for Milestone 3 retrieval-time section-selective note retrieval (Phase 3)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from learning_os.app.agent_projections import (
    NOTE_SECTION_READ_CONTRACT,
    NOTE_TOC_CONTRACT,
    rank_note_sections_for_query,
    split_note_sections,
)
from learning_os.app.context import OpContext
from learning_os.app.handlers.notes import note_read
from learning_os.domain.failures import StaleSnapshot, WriteRefused
from learning_os.store.fingerprint import snapshot as current_snapshot


def _write_multi_section_note(repo_root: Path) -> tuple[str, Path, str]:
    note_id = "note-demo-sections"
    rel = Path("knowledge/notes/note-demo-sections.md")
    full_path = repo_root / rel
    full_path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        "---\n"
        "id: note-demo-sections\n"
        "title: Query Optimization and Storage Layout\n"
        "state: evolving\n"
        "authorship: user\n"
        "semantic_review: reviewed\n"
        "concepts: []\n"
        "sources: []\n"
        "---\n"
        "# Query Optimization and Storage Layout\n\n"
        "This note shows how algebraic pushdown interacts with columnar Parquet storage.\n"
        "Needs: relational algebra basics.\n"
        "Leaves out: distributed consensus protocols.\n\n"
        "## 1. Selection and Projection Pushdown\n\n"
        "Moving selections below joins cuts intermediate cardinality.\n"
        "```python\n"
        "# Not a markdown heading inside a code fence\n"
        "## Also not a heading\n"
        "```\n\n"
        "## 2. Columnar Parquet and Random Shuffling\n\n"
        "Columnar Parquet reads only referenced columns in analytical scans.\n"
        "Random mini-batch shuffling in ML training destroys column-group locality.\n\n"
        "## 3. Roofline and Operator Fusion\n\n"
        "On H100 hardware (~295 FLOP/byte ridge), memory bandwidth dominates FLOPs.\n"
        "Operator fusion eliminates intermediate HBM round-trips.\n"
    )
    full_path.write_text(text, encoding="utf-8")
    return note_id, full_path, text


def _ctx(root: Path) -> OpContext:
    return OpContext(root=root, operation="note.content", channel="cli", invocation="test", gateway=None)


def _base_req(note_id: str, **overrides: object) -> dict[str, object]:
    req: dict[str, object] = {
        "note_id": note_id,
        "offset": 0,
        "limit": 8000,
        "expected_snapshot": None,
        "toc": False,
        "section": None,
        "query": None,
        "context_sections": 0,
        "omit_frontmatter": False,
        "projection": "full",
    }
    req.update(overrides)
    return req


def test_default_note_read_is_unchanged(mini_repo: Path) -> None:
    note_id, full_path, text = _write_multi_section_note(mini_repo)
    res = note_read(_ctx(mini_repo), _base_req(note_id)).payload
    assert res["contract"] == "note-content"
    assert res["note_id"] == note_id
    assert res["content"] == text
    assert "toc" not in res
    assert "frontmatter_omitted" not in res
    expected_sha = "sha256:" + hashlib.sha256(full_path.read_bytes()).hexdigest()
    assert res["content_sha256"] == expected_sha


def test_note_read_toc_returns_exact_lines_bytes_and_section_digests(mini_repo: Path) -> None:
    note_id, full_path, text = _write_multi_section_note(mini_repo)
    raw = full_path.read_bytes()
    res = note_read(_ctx(mini_repo), _base_req(note_id, toc=True)).payload

    assert res["contract"] == NOTE_TOC_CONTRACT
    assert res["content_sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert res["sections_total"] == 4  # H1 preamble + 3 H2 sections (code fence ignored!)
    toc = res["toc"]
    assert isinstance(toc, list) and len(toc) == 4
    headings = [row["heading"] for row in toc]
    assert headings == [
        "Query Optimization and Storage Layout",
        "1. Selection and Projection Pushdown",
        "2. Columnar Parquet and Random Shuffling",
        "3. Roofline and Operator Fusion",
    ]
    # Verify exact byte slices and per-section SHA-256 against the raw file bytes
    for row in toc:
        sliced = raw[row["start_byte"]:row["end_byte"]]
        assert len(sliced) == row["bytes"]
        assert row["section_sha256"] == "sha256:" + hashlib.sha256(sliced).hexdigest()
        # Verify 1-based start_line points to the heading line
        lines = text.splitlines()
        assert row["heading"] in lines[row["start_line"] - 1]
    assert "expand" in res and "--section <index>" in res["expand"]["section"]


def test_note_read_section_by_index_list_heading_and_context(mini_repo: Path) -> None:
    note_id, full_path, text = _write_multi_section_note(mini_repo)
    raw = full_path.read_bytes()

    # By index
    res_idx = note_read(_ctx(mini_repo), _base_req(note_id, section="2")).payload
    assert res_idx["contract"] == NOTE_SECTION_READ_CONTRACT
    assert res_idx["selection_basis"] == "explicit-section"
    assert res_idx["sections_returned"] == [0, 2]  # preamble (0) + requested (2)
    assert res_idx["frontmatter_omitted"] is True
    assert res_idx["frontmatter_bytes"] > 0
    assert len(res_idx["toc"]) == 4
    sec2 = [s for s in res_idx["sections"] if s["index"] == 2][0]
    assert "Random mini-batch shuffling" in sec2["text"]
    assert raw[sec2["start_byte"]:sec2["end_byte"]].decode("utf-8") == sec2["text"]
    assert sec2["section_sha256"] == "sha256:" + hashlib.sha256(sec2["text"].encode("utf-8")).hexdigest()

    # By heading substring
    res_head = note_read(_ctx(mini_repo), _base_req(note_id, section="Roofline")).payload
    assert res_head["sections_returned"] == [0, 3]
    assert "295 FLOP/byte" in res_head["sections"][-1]["text"]

    # By index with --context-sections 1 (section 2 ± 1 -> 1, 2, 3 plus preamble 0)
    res_ctx = note_read(
        _ctx(mini_repo), _base_req(note_id, section="2", context_sections=1),
    ).payload
    assert res_ctx["sections_returned"] == [0, 1, 2, 3]

    # By comma-separated list
    res_list = note_read(_ctx(mini_repo), _base_req(note_id, section="1,3")).payload
    assert res_list["sections_returned"] == [0, 1, 3]


def test_note_read_query_uses_pure_retrieval_time_bm25(mini_repo: Path) -> None:
    note_id, _full_path, _text = _write_multi_section_note(mini_repo)
    res = note_read(
        _ctx(mini_repo),
        _base_req(note_id, query="columnar parquet random shuffling locality"),
    ).payload
    assert res["contract"] == NOTE_SECTION_READ_CONTRACT
    assert res["selection_basis"] == "query-bm25"
    assert res["query"] == "columnar parquet random shuffling locality"
    assert 2 in res["sections_returned"]
    # Verify rank_note_sections_for_query determinism directly
    _fm, secs = split_note_sections(_full_path.read_text(encoding="utf-8"))
    assert 2 in rank_note_sections_for_query(secs, "parquet shuffling", top_k=1)


def test_note_read_omit_frontmatter_and_agent_projection(mini_repo: Path) -> None:
    note_id, full_path, _text = _write_multi_section_note(mini_repo)
    raw = full_path.read_bytes()
    expected_sha = "sha256:" + hashlib.sha256(raw).hexdigest()

    # omit-frontmatter preserves full-file content_sha256 while stripping YAML header
    res_omit = note_read(_ctx(mini_repo), _base_req(note_id, omit_frontmatter=True)).payload
    assert res_omit["content_sha256"] == expected_sha
    assert res_omit["frontmatter_omitted"] is True
    assert not res_omit["content"].startswith("---")
    assert res_omit["content"].startswith("# Query Optimization")

    # agent projection with tight limit appends compact TOC outline + --section expand hint
    res_agent = note_read(
        _ctx(mini_repo), _base_req(note_id, projection="agent", limit=180),
    ).payload
    assert res_agent["frontmatter_omitted"] is True
    assert res_agent["next_offset"] == 180
    assert isinstance(res_agent.get("toc"), list) and len(res_agent["toc"]) == 4
    assert "--section <idx>" in res_agent["expand"]["section"]


def test_note_read_refuses_invalid_flag_combinations_and_bad_sections(mini_repo: Path) -> None:
    note_id, _full_path, _text = _write_multi_section_note(mini_repo)
    ctx = _ctx(mini_repo)

    with pytest.raises(WriteRefused):
        note_read(ctx, _base_req(note_id, toc=True, section="1"))
    with pytest.raises(WriteRefused):
        note_read(ctx, _base_req(note_id, section="1", query="parquet"))
    with pytest.raises(WriteRefused):
        note_read(ctx, _base_req(note_id, context_sections=1))
    with pytest.raises(WriteRefused):
        note_read(ctx, _base_req(note_id, section="1", context_sections=9))
    with pytest.raises(WriteRefused):
        note_read(ctx, _base_req(note_id, section="99"))
    with pytest.raises(WriteRefused):
        note_read(ctx, _base_req(note_id, section="nonexistent heading"))
    with pytest.raises(WriteRefused):
        note_read(ctx, _base_req(note_id, query="   "))

    # Stale snapshot guard still enforced on section reads
    snap = current_snapshot(mini_repo)
    res_ok = note_read(ctx, _base_req(note_id, section="1", expected_snapshot=snap)).payload
    assert res_ok["snapshot_id"] == snap
    with pytest.raises(StaleSnapshot):
        note_read(ctx, _base_req(note_id, section="1", expected_snapshot="sha256:" + "0" * 64))


def test_note_read_section_works_on_garden_seed(mini_repo: Path) -> None:
    garden_file = mini_repo / "knowledge" / "garden" / "seed-cache.md"
    garden_file.parent.mkdir(parents=True, exist_ok=True)
    garden_file.write_text(
        "---\ntitle: Cache Notes\n---\n# Cache Notes\n\nIntro.\n\n## Eviction\n\nLRU vs LFU.\n",
        encoding="utf-8",
    )
    res = note_read(_ctx(mini_repo), _base_req("garden-note-seed-cache", section="Eviction")).payload
    assert res["contract"] == NOTE_SECTION_READ_CONTRACT
    assert res["note_id"] == "garden-note-seed-cache"
    assert any("LRU vs LFU" in sec["text"] for sec in res["sections"])
