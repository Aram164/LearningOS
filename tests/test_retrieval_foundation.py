"""II-2A retrieval foundation: record sections, shared hygiene, completeness, prepared state.

The order rule is one lazy function (``record_sections.arrange``). It never drops a
place, so a bounded window is always full and a continued one always complete (the
recorded T1 defect was a drop after the cut, which left 10 of 17 windows short).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from learning_os.store.materials import record_sections
from learning_os.store.materials.record_sections import (
    ENHANCED_CARD_FIELDS,
    FoundPlace,
    arrange,
    asks_for_a_list,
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
    # Most books print the page number above the word "Index".
    assert is_index_or_catalog_page("book.pdf", "•\n736\nIndex\nFIFO queues. See First-in", "")[0]
    entries = "\n".join(f"{word} method, {300 + i}–{302 + i}" for i, word in enumerate("abcdefghijkl"))
    assert is_index_or_catalog_page("book.pdf", entries, "Graphs")[1] == "dense_index_lines"


@pytest.mark.parametrize("title", [
    "Index Structures", "Index einer Untergruppe", "The Gini Index", "Contents of a Cell", "Indexing",
])
def test_a_page_about_an_index_is_not_a_printed_index(title: str) -> None:
    assert is_index_or_catalog_page("book.pdf", f"{title}\nHere the subject itself is explained.", title) \
        == (False, "")


def test_references_are_a_list_of_sources_only_with_years() -> None:
    chapter = "References\nA reference is another name for an object. int& r = x; binds r to x."
    assert not is_index_or_catalog_page("cpp.pdf", chapter, "References")[0]
    sources = "References\nKnuth 1968. The Art. Codd 1970. A model. Bayer 1972. B-trees."
    assert is_index_or_catalog_page("db.pdf", sources, "References")[0]


@pytest.mark.parametrize(("question", "wanted"), [
    ("show the index", True), ("Inhaltsverzeichnis Lineare Algebra", True), ("Modulhandbuch Informatik", True),
    ("B-tree index", False), ("index of a subgroup", False), ("rvalue references", False),
])
def test_only_a_request_for_a_list_asks_for_a_list(question: str, wanted: bool) -> None:
    assert asks_for_a_list(question) is wanted


def _place(document: str, page: int, title: str = "", body: str = "") -> FoundPlace[str]:
    return FoundPlace(
        key=f"{document}:{page}", document=document, material=f"{document}.pdf", title=title,
        body=lambda: body or " ".join(f"{document}{page}word{n}" for n in range(12)),
    )


def test_every_document_gets_three_places_before_one_gets_a_fourth() -> None:
    found = [_place("a", page) for page in range(1, 6)] + [_place("b", 1), _place("c", 1)]
    assert list(arrange(found)) == ["a:1", "a:2", "a:3", "b:1", "c:1", "a:4", "a:5"]
    # One document alone keeps its plain order, whatever the window.
    assert list(arrange(found[:5])) == ["a:1", "a:2", "a:3", "a:4", "a:5"]


def test_lists_and_copies_come_last_and_nothing_is_lost() -> None:
    text = "A closed and bounded subset of the real line is compact, as Heine and Borel showed."
    found = [
        _place("book", 300, "Subject Index"), _place("slides", 4, body=text),
        _place("reprint", 9, body=text + " 9"), _place("book", 12),
    ]
    assert list(arrange(found)) == ["slides:4", "book:12", "book:300", "reprint:9"]
    assert list(arrange(found, asks_for_list=True)) == ["book:300", "slides:4", "book:12", "reprint:9"]
    # Where only a list is left, the window still gets it.
    assert list(arrange([found[0]])) == ["book:300"]


def test_lead_places_stand_in_front_and_count_for_their_document() -> None:
    own = [_place("own", page) for page in (7, 8)]
    found = [_place("book", 1), _place("own", 1), _place("own", 2), _place("book", 2)]
    assert list(arrange(found, lead=own)) == ["own:7", "own:8", "book:1", "own:1", "book:2", "own:2"]


def test_the_order_rule_reads_no_more_pages_than_the_window_needs() -> None:
    read: list[int] = []

    def body(page: int) -> str:
        read.append(page)
        return " ".join(f"p{page}w{n}" for n in range(12))

    found = (
        FoundPlace(key=page, document=str(page), material="x.pdf", title="", body=lambda page=page: body(page))
        for page in range(1000)
    )
    order = arrange(found)
    assert [next(order) for _ in range(3)] == [0, 1, 2]
    assert set(read) == {0, 1, 2}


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
    reading_file = store.section_path("reading_index")
    assert oct(reading_file.stat().st_mode & 0o777) == "0o600"
    assert not store.state_path.exists()
    assert oct(store.lock_path.stat().st_mode & 0o777) == "0o600"
    # Wrong-mode section file is never served.
    reading_file.chmod(0o644)
    assert store.load() is None
    assert store.get_section("reading_index", {"reading": "abc"}) is None
    reading_file.chmod(0o600)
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
    concepts_file = redirected.section_path("concepts")
    assert oct(concepts_file.stat().st_mode & 0o777) == "0o600"
    # Corrupt section file is a cache miss, never an exception.
    concepts_file.write_text("{not json", encoding="utf-8")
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


def test_only_one_owned_order_rule_and_trigger_definition() -> None:
    """No handler-specific duplicate copies of the order rule or the 8 card fields."""
    tools = Path(__file__).resolve().parents[1] / "tools"
    order_rules = []
    trigger_definitions = []
    for path in tools.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"^def (arrange|is_index_or_catalog_page)\b", text, re.M):
            order_rules.append(path.relative_to(tools).as_posix())
        if re.search(r"^ENHANCED_CARD_FIELDS\s*[:=]", text, re.M):
            trigger_definitions.append(path.relative_to(tools).as_posix())
    assert order_rules == ["learning_os/store/materials/record_sections.py"]
    assert trigger_definitions == ["learning_os/store/materials/record_sections.py"]


# ------------------------------------ Stage 1B, 1C, 1E negative & parity tests


def _build_test_search_index(root: Path, pdf_relpath: str, pages: list[str]) -> None:
    import hashlib
    import json

    import build_material_search_index
    import material_text
    from repo_builders import write_minimal_pdf

    pdf_path = root.parent / "materials" / pdf_relpath
    write_minimal_pdf(pdf_path, pages)
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    cache_dir = root / "generated" / ".text-cache" / sha
    cache_dir.mkdir(parents=True, exist_ok=True)
    hashes: list[str] = []
    for idx, text in enumerate(pages, 1):
        raw = text.encode("utf-8")
        (cache_dir / f"pp-{idx:04d}.txt").write_bytes(raw)
        hashes.append(hashlib.sha256(raw).hexdigest())
    (cache_dir / "index.json").write_text(
        json.dumps({
            "sha256": sha,
            "material": pdf_relpath,
            "pages": len(pages),
            "pages_sha256": hashes,
            "extractor": material_text.EXTRACTOR,
        }),
        encoding="utf-8",
    )
    build_material_search_index.build_index_generation(root)


def test_stage1b_corpus_df_uses_meta_pages_and_fails_closed_on_generation_change_or_corrupt(
    mini_repo: Path, tmp_path: Path,
) -> None:
    import shutil

    from repo_builders import add_curriculum

    from learning_os.derive.search.t1_ranking import CorpusDF
    from learning_os.store.materials.search_index import GenerationError, open_index

    add_curriculum(mini_repo)
    _build_test_search_index(
        mini_repo,
        "source-demo-book/book.pdf",
        ["Chebyshev inequality on page one.", "Markov inequality on page two."],
    )

    # 1. Valid index: CorpusDF reads reader.meta["pages_indexed"] without scanning material_fts.
    with open_index(mini_repo) as reader:
        assert reader._opened_stat is not None
        expected_pages = int(reader.meta["pages_indexed"])
        assert expected_pages == sum(d.pages_indexed for d in reader.docs.values())
        assert expected_pages == 2
        cdf = CorpusDF(mini_repo, [set()], reader=reader)
        try:
            assert cdf.n_pdf_pages == expected_pages
        finally:
            cdf.close()

        # 2. Tamper meta["pages_indexed"] to disagree with docs -> GenerationError("index_corrupt").
        reader.meta["pages_indexed"] = str(expected_pages + 99)
        with pytest.raises(GenerationError) as corrupt_exc:
            CorpusDF(mini_repo, [set()], reader=reader)
        assert corrupt_exc.value.reason == "index_corrupt"
        reader.meta["pages_indexed"] = str(expected_pages)

        # 3a. Atomic os.replace with a newer index generation preserves POSIX open-fd pin
        # semantics (matching test_material_observation_port.test_index_and_corpus_df_keep_the_same_pin).
        replacement = tmp_path / "replacement.sqlite3"
        shutil.copy2(reader.db_path, replacement)
        os.replace(replacement, reader.db_path)
        pinned_cdf = CorpusDF(mini_repo, [set()], reader=reader)
        try:
            assert pinned_cdf.n_pdf_pages == expected_pages
        finally:
            pinned_cdf.close()

    # 3b. In-place mutation of the SAME pinned inode fails closed with index_changed.
    with open_index(mini_repo) as reader2:
        reader2.db_path.chmod(0o600)
        with reader2.db_path.open("r+b") as fh:
            fh.seek(0, os.SEEK_END)
            fh.write(b"\x00" * 4096)
        with pytest.raises(GenerationError) as changed_exc:
            CorpusDF(mini_repo, [set()], reader=reader2)
        assert changed_exc.value.reason == "index_changed"


def test_stage1c_schema_validator_cache_invalidates_on_target_sibling_symlink_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from learning_os.store.contracts import json_schema

    schema_dir = tmp_path / "system" / "schema"
    schema_dir.mkdir(parents=True)
    sibling = schema_dir / "sibling.schema.json"
    target = schema_dir / "target.schema.json"
    sibling.write_text(
        json.dumps({
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://learningos.local/schema/sibling.schema.json",
            "type": "integer",
            "minimum": 1,
        }),
        encoding="utf-8",
    )
    target.write_text(
        json.dumps({
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://learningos.local/schema/target.schema.json",
            "type": "object",
            "properties": {"n": {"$ref": "https://learningos.local/schema/sibling.schema.json"}},
            "required": ["n"],
        }),
        encoding="utf-8",
    )

    json_schema._cached_contract_validator.cache_clear()
    json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 5})
    info1 = json_schema._cached_contract_validator.cache_info()
    json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 6})
    info2 = json_schema._cached_contract_validator.cache_info()
    assert info2.hits == info1.hits + 1

    # Mutate $ref'd sibling schema -> immediate invalidation in same process.
    sibling.write_text(
        json.dumps({
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://learningos.local/schema/sibling.schema.json",
            "type": "integer",
            "minimum": 10,
        }),
        encoding="utf-8",
    )
    with pytest.raises(json_schema.ContractValidationError):
        json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 5})
    json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 12})

    # Break target schema -> raises ContractValidationError and never poisons cache on repair.
    broken_saved = target.read_text(encoding="utf-8")
    target.write_text("{not-valid-json", encoding="utf-8")
    with pytest.raises(json_schema.ContractValidationError):
        json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 12})
    target.write_text(broken_saved, encoding="utf-8")
    json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 12})

    # Delete sibling schema -> raises ContractValidationError (unresolvable $ref).
    sibling_saved = sibling.read_text(encoding="utf-8")
    sibling.unlink()
    with pytest.raises(json_schema.ContractValidationError):
        json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 12})
    sibling.write_text(sibling_saved, encoding="utf-8")
    json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 12})

    # Symlink schema fails closed.
    outside = tmp_path / "outside.schema.json"
    outside.write_text(sibling_saved, encoding="utf-8")
    sym = schema_dir / "sym.schema.json"
    sym.symlink_to(outside)
    with pytest.raises(json_schema.ContractValidationError):
        json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 12})
    sym.unlink()

    # Inside request_schema_stat_cache(), scandir runs once across repeated calls.
    scandir_calls = 0
    real_scandir = os.scandir

    def counted_scandir(path):
        nonlocal scandir_calls
        if Path(path).resolve() == schema_dir.resolve():
            scandir_calls += 1
        return real_scandir(path)

    monkeypatch.setattr(json_schema.os, "scandir", counted_scandir)
    with json_schema.request_schema_stat_cache():
        for _ in range(10):
            json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 12})
    assert scandir_calls == 1
    # Next request outside that context runs a fresh scandir.
    json_schema.validate_contract(tmp_path, "target.schema.json", {"n": 12})
    assert scandir_calls == 2


def test_stage1e_prepared_text_parity_across_flags(
    mini_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import sys

    from repo_builders import LOS, add_curriculum

    add_curriculum(mini_repo)
    _build_test_search_index(
        mini_repo,
        "source-demo-book/book.pdf",
        [
            "Expected value and linearity of expectation on page one.",
            "Variance and Chebyshev inequality on page two.",
            "Markov bound and tail probability on page three.",
        ],
    )
    rm = mini_repo.parent / "reading-memory"
    rm.mkdir(mode=0o700, exist_ok=True)
    os.chmod(rm, 0o700)

    def run_cli(*extra: str, no_prepared: bool) -> tuple[int, str, str]:
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        if no_prepared:
            env["LOS_NO_PREPARED_STATE"] = "1"
        else:
            env.pop("LOS_NO_PREPARED_STATE", None)
        proc = subprocess.run(
            [sys.executable, str(LOS), "--root", str(mini_repo), "material-search", *extra],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        return proc.returncode, proc.stdout, proc.stderr

    # Warm prepared state once.
    warm_rc, warm_out, warm_err = run_cli("expected value", "--text", "--mode", "lexical", no_prepared=False)
    assert warm_rc == 0, warm_err

    flag_cases = [
        ("expected value", "--text", "--mode", "lexical"),
        ("expected value", "--text", "--pages-only", "--mode", "lexical"),
        ("expected value", "--text", "--also", "variance", "--mode", "lexical"),
        ("expected value", "--text", "--unit", "unit-demo-l01", "--mode", "lexical"),
        ("expected value", "--text", "--material", "source-demo-book/book.pdf", "--mode", "lexical"),
        ("expected value", "--text", "--lecture", "unit-demo-l01", "--mode", "lexical"),
        ("expected value", "--text", "--limit", "1", "--mode", "lexical"),
        ("nonexistentxyzterm999", "--text", "--mode", "lexical"),
    ]
    for flags in flag_cases:
        prepared_res = run_cli(*flags, no_prepared=False)
        unprepared_res = run_cli(*flags, no_prepared=True)
        assert prepared_res == unprepared_res, f"mismatch for {flags}"
    assert warm_out == run_cli("expected value", "--text", "--mode", "lexical", no_prepared=True)[1]
