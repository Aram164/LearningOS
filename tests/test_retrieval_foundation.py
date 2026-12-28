"""II-2A retrieval foundation: record sections, shared hygiene, completeness, prepared state.

The 17-trace hygiene fixture below is a synthetic reproduction of the recorded
T1 defect class (post-truncation dropping underfilled 10/17 bounded windows);
it asserts the owned upstream hygiene fills every window and keeps flagged
index/TOC/catalog pages suppressed unless explicitly requested.
"""

from __future__ import annotations

import re
from pathlib import Path

from learning_os.store.materials import record_sections
from learning_os.store.materials.record_sections import (
    ENHANCED_CARD_FIELDS,
    apply_hygiene,
    card_record,
    card_trigger_fields,
    enhanced_card_sections,
    is_index_or_catalog_page,
    material_page_record,
    note_record,
    records_digest,
)
from learning_os.store.materials.retrieval_state import (
    LIFECYCLE_PHASES,
    PreparedStateStore,
    active_lifecycle,
    build_completeness,
    completeness_notice,
    compute_fingerprint,
    lifecycle_timer,
    timed_phase,
)


def _card(**extra: object) -> dict[str, object]:
    value: dict[str, object] = {
        "card": "card-0123456789abcdef-p1-2",
        "version": 2,
        "material": "source-demo-book/book.pdf",
        "recorded_source_digest": "1" * 64,
        "inspected_range": {"start": 1, "end": 2},
        "paraphrase": "A card paraphrase that is long enough for tests.",
        "kinds": ["statement"],
        "pointers": [{"page": 1, "kind": "statement", "label": "main claim"}],
        "concepts": [],
        "review": "unreviewed",
        "written": {
            "session": "11111111-1111-4111-8111-111111111111",
            "entry": "rd-0123456789abcdef",
            "at": "2026-12-27T10:00:00+00:00",
        },
        "supersedes": 1,
    }
    value.update(extra)
    return value


def test_card_record_has_eight_trigger_fields_and_deterministic_digest() -> None:
    card = _card(
        when_useful="Use it when a bound needs a tail estimate.",
        mechanisms=["squaring the distance from the mean"],
        assumptions=["finite second moment"],
        distinctions=["statement versus proof"],
        common_traps=["forgetting the variance bound"],
        logical_direction="second moment finite => tail bound",
        equation_sketches=["P(|X|>=t) <= Var(X)/t^2"],
        claims=[{
            "claim_id": "claim-demo",
            "note_id": "note-demo",
            "logical_direction": "finite variance => tail bound",
            "conclusion": "Chebyshev bounds deviations",
            "equation_sketch": "P(|X|>=t) <= Var(X)/t^2",
            "objects": ["random variable", "tail"],
            "assumptions": ["finite variance"],
            "quantifiers": "for all t > 0",
        }],
    )
    first = card_record(card)
    second = card_record(dict(reversed(list(card.items()))))
    assert first.content_digest == second.content_digest
    assert first.fields == ENHANCED_CARD_FIELDS
    assert card_trigger_fields(card) == ENHANCED_CARD_FIELDS
    field_sections = [s for s in first.sections if s.kind == "field"]
    assert [s.trigger for s in field_sections] == list(ENHANCED_CARD_FIELDS)
    assert all(s.section_id == f"field:{s.trigger}" for s in field_sections)
    assert "book when useful: Use it when" in field_sections[0].text
    assert "claim-demo" in field_sections[-1].text
    # The same helper feeds signposts and the prepared representation.
    assert [s.heading for s in enhanced_card_sections(card)] == list(ENHANCED_CARD_FIELDS)
    changed = dict(card, when_useful="A different trigger text.")
    assert card_record(changed).content_digest != first.content_digest


def test_v1_card_has_no_enhanced_sections_and_roundtrips() -> None:
    card = _card()
    record = card_record(card)
    assert record.fields == ()
    assert [s.section_id for s in record.sections] == ["paraphrase", "pointers"]
    restored = record_sections.RecordDocument.from_dict(record.to_dict())
    assert restored == record


def test_note_and_material_records_are_deterministic_sections() -> None:
    note = note_record("note-demo", title="Demo", body="Preamble.\n\n## Claim\nBody text.\n")
    ids = [section.section_id for section in note.sections]
    assert ids == ["body", "section-2"]
    assert [section.heading for section in note.sections] == ["body", "Claim"]
    page = material_page_record(
        "a" * 64, 12, material="book.pdf", body="Bloom filter page", section_title="Hashing",
    )
    assert page.sections[0].section_id == "p.12"
    assert page.sections[0].heading == "Hashing"
    assert records_digest([note, page]) == records_digest([page, note])


def test_is_index_page_detector_covers_catalog_outline_and_dense_lines() -> None:
    assert is_index_or_catalog_page("curriculum/stupo.pdf", "body", "")[0]
    assert is_index_or_catalog_page("book.pdf", "body", "Subject Index")[1] == "outline_index_toc"
    dense = "\n".join(f"term {i}, {i + 1}, {i + 2}" for i in range(12))
    assert is_index_or_catalog_page("book.pdf", dense, "")[0]
    assert not is_index_or_catalog_page("book.pdf", "ordinary page text", "Chapter 1")[0]


def _fixture_hits(root: Path) -> tuple[list[dict[str, object]], list[int]]:
    cache = root / "generated" / ".text-cache"
    hits: list[dict[str, object]] = []
    for index in range(4):
        digest = f"{index + 1:064x}"
        page_dir = cache / digest
        page_dir.mkdir(parents=True, exist_ok=True)
        (page_dir / "pp-0001.txt").write_text("ordinary body text", encoding="utf-8")
        for page in range(1, 5):
            hits.append({
                "rank": len(hits) + 1,
                "sha256": digest,
                "handle": f"{digest[:12]}:{page}",
                "page": page,
                "material": f"book-{index}.pdf",
                "section": {"title": f"Chapter {page}"},
                "snippet": f"snippet {page}",
            })
    flagged = dict(hits[0])
    flagged["page"] = 1
    flagged["material"] = "book-0.pdf"
    flagged["section"] = {"title": "Index"}
    return hits, [0]


def test_t1_hygiene_17_trace_fixture_never_underfills(tmp_path: Path) -> None:
    """17 bounded windows; the naive post-truncation drop underfills 10/17,
    owned upstream hygiene underfills 0/17 while suppressing flagged pages."""
    root = tmp_path
    hits, _ = _fixture_hits(root)
    # Add one flagged index hit at the top (outline title) with its own sha.
    index_sha = "f" * 64
    index_dir = root / "generated" / ".text-cache" / index_sha
    index_dir.mkdir(parents=True)
    (index_dir / "pp-0001.txt").write_text("index page body", encoding="utf-8")
    flagged = {
        "rank": 0,
        "sha256": index_sha,
        "handle": f"{index_sha[:12]}:1",
        "page": 1,
        "material": "book-index.pdf",
        "section": {"title": "Subject Index"},
        "snippet": "index snippet",
    }
    naive_underfilled = 0
    owned_underfilled = 0
    for trace in range(17):
        limit = 5 if trace < 10 else 4
        # The recorded T1 class: on 10 of 17 windows a flagged page ranked
        # inside the window; the naive post-truncation drop underfilled them.
        raw = [flagged, *hits] if trace < 10 else list(hits)
        window = raw[:limit]
        naive = [hit for hit in window if hit is not flagged]
        if len(naive) < limit:
            naive_underfilled += 1
        hygienic = apply_hygiene(root, f"question {trace}", raw, limit=limit, cap=2)
        assert len(hygienic) == limit
        assert all("Index" not in str(hit.get("section")) for hit in hygienic)
        counts: dict[str, int] = {}
        for hit in hygienic:
            counts[str(hit["sha256"])] = counts.get(str(hit["sha256"]), 0) + 1
        assert all(count <= 2 for count in counts.values()) or len(counts) < limit // 2
        if len(hygienic) < limit:
            owned_underfilled += 1
    assert naive_underfilled == 10
    assert owned_underfilled == 0
    # Explicitly asking for the index keeps the flagged hit.
    explicit_raw = [flagged, *hits]
    explicit = apply_hygiene(root, "show the index", explicit_raw, limit=5, cap=2)
    assert any(hit is flagged for hit in explicit)
    # Determinism: second run identical order.
    first = apply_hygiene(root, "question", explicit_raw, limit=5, cap=2)
    second = apply_hygiene(root, "question", explicit_raw, limit=5, cap=2)
    assert [id(hit) for hit in first] == [id(hit) for hit in second]


def test_completeness_vocabulary_is_shared_and_prominent() -> None:
    bounded = build_completeness(
        offset=0, limit=10, returned=10, has_more=True,
        total_hits=37, total_hits_known=True,
        coverage={"documents_indexed": 2, "documents_total": 3, "scope_complete": False},
    )
    assert bounded["scope"] == "bounded-window"
    assert bounded["truncated"] is True
    assert bounded["continuation_required"] is True
    assert bounded["continuation_reason"] == "more-results"
    continuation = bounded["continuation"]
    assert isinstance(continuation, dict)
    assert continuation["next_offset"] == 10
    assert continuation["expected_observations_required"] is True
    assert "Showing 10 of 37 matches" in str(completeness_notice(bounded))
    complete = build_completeness(
        offset=0, limit=10, returned=3, has_more=False,
        total_hits=3, total_hits_known=True,
    )
    assert complete["scope"] == "complete-matched-set"
    assert complete["continuation_required"] is False
    assert completeness_notice(complete) is None
    unknown = build_completeness(
        offset=0, limit=10, returned=10, has_more=True,
        total_hits=None, total_hits_known=False,
    )
    assert unknown["total_hits"] is None
    assert unknown["total_hits_known"] is False
    capped = build_completeness(
        offset=0, limit=10, returned=4, has_more=False,
        scan_truncated=True, total_hits_known=False,
    )
    assert capped["scope"] == "partial-scan"
    assert capped["continuation_required"] is True
    assert capped["continuation_reason"] == "scan-truncated"
    unavailable = build_completeness(
        status="unavailable", offset=0, limit=10, returned=0, has_more=False)
    assert unavailable["scope"] == "unavailable"
    assert completeness_notice(unavailable) is None


def test_lifecycle_timer_collects_known_phases() -> None:
    with lifecycle_timer() as collector:
        with timed_phase("repo/reading_store_load"):
            pass
        with timed_phase("ranking/primary_retrieval"):
            pass
        assert active_lifecycle() is collector
    snapshot = collector.to_dict()
    phases = snapshot["phases"]
    assert isinstance(phases, dict)
    assert "repo/reading_store_load" in phases
    assert "ranking/primary_retrieval" in phases
    assert "total_wall" not in phases
    assert float(snapshot["total_wall"]) >= 0.0
    expected_missing = set(LIFECYCLE_PHASES) - set(phases) - {"total_wall"}
    assert set(snapshot["missing_phases"]) == expected_missing


def test_prepared_state_store_is_owner_only_partitioned_and_atomic(
    tmp_path: Path, monkeypatch,
) -> None:
    core = tmp_path / "LearningOS" / "repository"
    core.mkdir(parents=True)
    (core / "knowledge").mkdir()
    (core / "knowledge" / "concepts.yaml").write_text("concepts: []\n", encoding="utf-8")
    (tmp_path / "LearningOS" / "reading-memory").mkdir(mode=0o700)
    monkeypatch.delenv("LOS_PREPARED_STATE_ROOT", raising=False)
    monkeypatch.delenv("LOS_NO_PREPARED_STATE", raising=False)
    store = PreparedStateStore(core)
    reading_payload = {
        "schema": 1, "cards": [], "candidate_cards": [], "settlements": {},
    }
    store.put_section("reading_index", {"reading": "abc"}, reading_payload)
    assert store.get_section("reading_index", {"reading": "abc"}) == reading_payload
    assert store.get_section("reading_index", {"reading": "changed"}) is None
    assert oct(store.partition.stat().st_mode & 0o777) == "0o700"
    assert oct(store.state_path.stat().st_mode & 0o777) == "0o600"
    assert oct(store.lock_path.stat().st_mode & 0o777) == "0o600"
    # Wrong-mode state is never served.
    store.state_path.chmod(0o644)
    assert store.load() is None
    store.state_path.chmod(0o600)
    # Cross-profile partition isolation.
    other = PreparedStateStore(core, profile="other")
    assert other.get_section("reading_index", {"reading": "abc"}) is None
    assert other.partition != store.partition
    # Redirected root works without a reading-memory sibling and stays 0700/0600.
    redirect = tmp_path / "redirected-state"
    monkeypatch.setenv("LOS_PREPARED_STATE_ROOT", str(redirect))
    redirected = PreparedStateStore(core)
    redirected.put_section("concepts", "fp", {"ids": ["concept-demo"]})
    assert redirected.get_section("concepts", "fp") == {"ids": ["concept-demo"]}
    assert oct(redirected.base_root.stat().st_mode & 0o777) == "0o700"
    assert oct(redirected.state_path.stat().st_mode & 0o777) == "0o600"
    # Corrupt state is a cache miss, never an exception.
    redirected.state_path.write_text("{not json", encoding="utf-8")
    assert redirected.load() is None
    # Disable flag refuses writes.
    monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
    redirected.put_section("concepts", "fp", {"ids": []})
    assert redirected.load() is None


def test_fingerprint_tracks_content_invalidation_and_profile(tmp_path: Path) -> None:
    core = tmp_path / "LearningOS" / "repository"
    (core / "knowledge" / "notes").mkdir(parents=True)
    (core / "sources").mkdir()
    (core / "knowledge" / "concepts.yaml").write_text("concepts: []\n", encoding="utf-8")
    (core / "sources" / "sources.yaml").write_text("sources: []\n", encoding="utf-8")
    note = core / "knowledge" / "notes" / "demo.md"
    note.write_text("first bytes", encoding="utf-8")
    store_root = tmp_path / "LearningOS" / "reading-memory"
    store_root.mkdir(mode=0o700)
    card_file = store_root / "cards" / ("b" * 64) / "p1-1" / "v1.json"
    card_file.parent.mkdir(parents=True)
    card_file.write_text('{"record":"card"}', encoding="utf-8")
    first = compute_fingerprint(core, profile="default")
    assert first.profile == "default"
    assert compute_fingerprint(core, profile="default").digest == first.digest
    assert compute_fingerprint(core, profile="research").digest != first.digest
    # A note content change moves repo_snapshot (content digest, not mtime alone).
    note.write_text("second bytes", encoding="utf-8")
    assert compute_fingerprint(core, profile="default").repo_snapshot != first.repo_snapshot
    # A card change moves reading_store digest.
    card_file.write_text('{"record":"card","version":2}', encoding="utf-8")
    second = compute_fingerprint(core)
    assert second.reading_store != first.reading_store
    assert second.digest != first.digest


def test_hygiene_prefers_substantive_overflow_before_flagged_index(tmp_path: Path) -> None:
    root = tmp_path
    main_sha = "a" * 64
    index_sha = "b" * 64
    for sha, body in ((main_sha, "proof body"), (index_sha, "index body")):
        cache = root / "generated" / ".text-cache" / sha
        cache.mkdir(parents=True)
        for page in (1, 2, 3):
            (cache / f"pp-{page:04d}.txt").write_text(body, encoding="utf-8")
    ordinary = [
        {
            "rank": page - 1, "sha256": main_sha,
            "handle": f"{main_sha[:12]}:{page}", "page": page,
            "material": "book-main.pdf", "section": {"title": f"Chapter {page}"},
            "snippet": f"proof page {page}",
        }
        for page in (1, 2, 3)
    ]
    flagged = {
        "rank": 0, "sha256": index_sha, "handle": f"{index_sha[:12]}:1",
        "page": 1, "material": "book-index.pdf",
        "section": {"title": "Subject Index"}, "snippet": "Subject Index",
    }
    raw = [flagged, *ordinary]
    picked = apply_hygiene(root, "proof", raw, limit=3, cap=2)
    # Page 3 from the substantive document's overflow beats the flagged index.
    assert [hit["page"] for hit in picked] == [1, 2, 3]
    assert all(hit is not flagged for hit in picked)
    # Full (limit=None) ordering also puts every substantive page before the index.
    full = apply_hygiene(root, "proof", raw, limit=None, cap=2)
    assert full[-1] is flagged
    assert [hit["page"] for hit in full[:3]] == [1, 2, 3]
    # Explicit index request keeps the index page.
    explicit = apply_hygiene(root, "show the index", raw, limit=3, cap=2)
    assert flagged in explicit
    # Legitimate fallback when substantive candidates are insufficient: never underfill.
    fallback = apply_hygiene(root, "proof", [ordinary[0], flagged], limit=2, cap=2)
    assert len(fallback) == 2
    assert fallback[0] is ordinary[0] and fallback[1] is flagged


def test_only_one_owned_hygiene_and_trigger_definition() -> None:
    """No handler-specific duplicate copies of hygiene or the 8 card fields."""
    tools = Path(__file__).resolve().parents[1] / "tools"
    hygiene_definitions = []
    trigger_definitions = []
    for path in tools.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if "def apply_hygiene(" in text:
            hygiene_definitions.append(path.relative_to(tools).as_posix())
        if re.search(r"^ENHANCED_CARD_FIELDS\s*[:=]", text, re.M):
            trigger_definitions.append(path.relative_to(tools).as_posix())
    assert hygiene_definitions == ["learning_os/store/materials/record_sections.py"]
    assert trigger_definitions == ["learning_os/store/materials/record_sections.py"]
