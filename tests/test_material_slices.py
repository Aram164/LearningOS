"""Bounded material slices for unit.compare-materials (Commit 1 test suite)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
import yaml
from repo_builders import (
    add_curriculum,
    reidentify_knowledge_map,
    remap_covers,
    run_los,
    write_minimal_pdf,
    write_yaml,
)

from learning_os.app.ai_actions import AIActionService
from learning_os.derive.material_synthesis import (
    MaterialSynthesisError,
    current_unit_material_basis,
    inspected_material_by_route,
    inspected_pages_by_route,
    validate_synthesis_page_provenance,
    validate_unit_material_synthesis,
)
from learning_os.domain.ai_errors import (
    ActionPolicyError,
    AIActionError,
    ConceptNotFound,
    ContinuationRefusedError,
    RouteNotFound,
    UnresolvedMaterialError,
)
from learning_os.domain.codes import INVALID_REQUEST
from learning_os.domain.failures import NotFound, WriteRefused
from learning_os.store.loader import load_repo
from learning_os.store.materials import slices as material_slices
from learning_os.store.materials.resolution import resolve_route_material_files
from learning_os.store.materials.slices import (
    MAX_SLICE_PAGES,
    MAX_SLICE_PASSES,
    ContinuationError,
    SliceResolutionError,
    UnknownConceptIds,
    build_unit_slices,
    continuation_record_dict,
    parse_explicit_page_ranges,
    parse_locator_page_ranges,
    plan_continuation,
)


def _add_sliced_unit(root: Path, routes: list[dict], files: dict[str, list[str] | bytes]) -> None:
    add_curriculum(root)
    unit_path = root / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    unit = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    unit["knowledge_map"] = {
        "summary": "Expected value connects outcomes to probability weights.",
        "nodes": [
            {"id": "knowledge-demo-outcomes", "title": "Outcomes",
             "summary": "A variable maps outcomes to values."},
            {"id": "knowledge-demo-expectation", "title": "Expectation",
             "summary": "Expectation is a probability-weighted average."},
        ],
    }
    write_yaml(unit_path, unit)

    source_map_path = root / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(source_map_path.read_text(encoding="utf-8"))
    source_map["sources"][0]["unit_routes"] = routes
    write_yaml(source_map_path, source_map)

    registry_path = root / "sources/sources.yaml"
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    registry["sources"][0]["material"] = "material://source-demo-book/"
    write_yaml(registry_path, registry)
    for rel, content in files.items():
        target = root.parent / "materials/source-demo-book" / rel
        if isinstance(content, list):
            write_minimal_pdf(target, content)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)


def _route(route_id: str, locator: str, scope: str = "current") -> dict:
    return {
        "id": route_id,
        "unit_id": "unit-demo-l01",
        "source_id": "source-demo-book",
        "title": f"Route {route_id}",
        "format": "book",
        "angle": "A synthetic angle.",
        "covers": ["knowledge-demo-expectation"],
        "depth": "derivation",
        "scope": scope,
        "locator": locator,
    }


def _basis(root: Path) -> dict:
    return current_unit_material_basis(root, "unit-demo-l01")


def _slices(root: Path, routes: list[dict]) -> list:
    return build_unit_slices(load_repo(root), routes, basis=_basis(root))


@pytest.mark.parametrize(("locator", "expected"), [
    ("book.pdf, pdf pp. 310-322", [(310, 322)]),
    ("book.pdf p. 3-5", [(3, 5)]),
    ("book.pdf PDF p. 13–15", [(13, 15)]),
    ("book.pdf p. 3 and 5", [(3, 3), (5, 5)]),
    ("book.pdf p. 9, pp. 1-2", [(9, 9), (1, 2)]),
    ("UE5.pdf, slides 20-38", [(20, 38)]),
    ("Statistics_And_Data_Science.pdf, pp. 1 and 3, Aufgaben 1 and 3", [(1, 1), (3, 3)]),
    ("Physical PDF p. 132 (printed p. 127), Aufgabe 6.19(a-b) only", [(132, 132)]),
    ("Ch 5 the normal distribution, pdf pp. 74-75", [(74, 75)]),
    ("Official PDF, Ch 8, PDF pp. 313-332, and Ch 9, PDF pp. 333-372",
     [(313, 332), (333, 372)]),
    ("Leuphana-Uebungsbuch.pdf, pp. 11-16, Aufgabenblatt 2", [(11, 16)]),
    ("Maximum Likelihood, Clearly Explained (≈12 min each)", []),
    ("The CLT, Clearly Explained, 01:06-04:04 for both demos", []),
    ("08_normal_distribution.pdf, 38 slides", []),
    ("Lectures 4-5 (maximum likelihood estimation)", []),
    ("08_normal_distribution_no_notes.pdf", []),
])
def test_locator_page_ranges_parse_only_pdf_house_style(locator, expected):
    assert parse_locator_page_ranges(locator) == expected


def test_locator_page_ranges_rejects_non_strings():
    assert parse_locator_page_ranges(None) == []


@pytest.mark.parametrize(("pages_arg", "expected"), [
    ("pdf p. 4", [(4, 4)]),
    ("pdf pp. 21-26", [(21, 26)]),
    ("PDF p. 13\u201315", [(13, 15)]),
    ("pdf p. 1,4", [(1, 1), (4, 4)]),
    ("pdf pp. 1-2, 4, 6-7", [(1, 2), (4, 4), (6, 7)]),
    ("pdf p. 3 and 5", [(3, 3), (5, 5)]),
    ("p. 9, pp. 1-2", [(9, 9), (1, 2)]),
    ("slides 20-38", [(20, 38)]),
    ("Physical PDF p. 132", [(132, 132)]),
    ("pdf p. 1, pdf p. 4", [(1, 1), (4, 4)]),
    ("", []),
    ("21-26", []),
    ("pdf p. 1, foo", []),
    ("pdf p. 1, 0", []),
    ("pdf pp. 5-2", []),
    ("pdf p. 1,", []),
    ("pdf p. 1 (printed p. 1)", []),
    (None, []),
])
def test_explicit_page_ranges_parse_strictly(pages_arg, expected):
    assert parse_explicit_page_ranges(pages_arg) == expected


@pytest.mark.parametrize("locator, expected", [
    ("part-a.pdf pp. 8-10; part-b.pdf", [(8, 9, 10), (1, 2, 3, 4)]),
    ("part-a.pdf p. 1-2; part-b.pdf pp. 3-4", [(1, 2), (3, 4)]),
])
def test_multi_file_initial_slices_keep_each_files_locator(mini_repo, locator, expected):
    routes = [_route("route-demo-multi", locator)]
    _add_sliced_unit(mini_repo, routes, {
        "part-a.pdf": [f"alpha {n}" for n in range(1, 11)],
        "part-b.pdf": [f"beta {n}" for n in range(1, 5)],
    })
    slice_, _ = _slices(mini_repo, routes)[0]
    assert [part.pages for part in slice_.parts] == expected
    inspected = inspected_material_by_route([material_slices.slice_index_entry(slice_)])
    for name, pages in zip(("part-a.pdf", "part-b.pdf"), expected, strict=True):
        assert inspected["route-demo-multi"][f"material://source-demo-book/{name}"]["pages"] == list(pages)


def test_singular_range_keeps_unrelated_note_pages_out_of_direct_evidence(mini_repo):
    routes = [_route("route-demo-book", "book.pdf p. 3-5")]
    _add_sliced_unit(mini_repo, routes, {"book.pdf": ["readable page"] * 10})
    binding = {"source_id": "source-demo-book", "material": "source-demo-book/book.pdf",
               "inspected_range": {"start": 50, "end": 60}}
    assert material_slices.unit_note_scope(load_repo(mini_repo), binding, [("source-demo-book", routes[0])]) == "related"


def test_evidence_scaffold_has_exact_file_scopes_without_coarse_revision_pins(mini_repo):
    from learning_os.app.claim_admission import claim_evidence_scaffolds
    from learning_os.store.revisions import dump_revisions

    routes = [_route("route-demo-multi", "part-a.pdf p. 1-2; part-b.pdf pp. 3-4")]
    _add_sliced_unit(mini_repo, routes, {name: ["readable page"] * 4 for name in ("part-a.pdf", "part-b.pdf")})
    ledger = mini_repo / "operations/transactions/revisions.yaml"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(dump_revisions({"module-demo": 3, "unit-demo-l01": 7, "unrelated": 4}))
    draft = claim_evidence_scaffolds(mini_repo, load_repo(mini_repo), "module-demo", ["covers:route-demo-multi"])
    scaffold = draft["covers:route-demo-multi"]
    entry = scaffold["claim_evidence"][0]
    assert entry["reads"] == {}
    assert [quote["page"] for quote in entry["evidence"]] == [1, 3]
    assert all(quote["text"] == "" for quote in entry["evidence"])
    assert [scope["page_ranges"] for scope in scaffold["material_scope"]] == [[[1, 2]], [[3, 4]]]


def test_scaffold_reports_vault_locator_mismatch_without_widening_evidence(mini_repo):
    from learning_os.app.claim_admission import prepare_claim_admission
    from learning_os.store.fingerprint import canonical_fingerprint

    route = _route("route-demo-bound", "target.pdf pp. 1-2")
    _add_sliced_unit(mini_repo, [route], {"target.pdf": ["readable page"] * 4})
    repo = load_repo(mini_repo)
    proposed = copy.deepcopy(repo.module_source_maps["module-demo"])
    changed = proposed["sources"][0]["unit_routes"][0]
    changed.update(vault_path="material://source-demo-book/target.pdf",
                   locator="other-a.pdf pp. 1-2; other-b.pdf pp. 3-4")
    before = canonical_fingerprint(mini_repo)
    admission = prepare_claim_admission(mini_repo, repo, "module-demo", {"source_map": proposed})
    assert any("without claim evidence" in problem for problem in admission.problems)
    diagnostic = next(problem for problem in admission.problems if problem.startswith("claim_evidence scaffold"))
    scaffold = json.loads(diagnostic.split(": ", 1)[1])
    assert scaffold["claim_evidence"][0]["evidence"] == []
    scope = scaffold["material_scope"][0]
    assert scope["ref"] == changed["vault_path"]
    assert scope["locator"] == changed["locator"]
    assert scope["page_ranges"] == []
    assert "does not identify" in scope["scope_error"]
    assert admission.evidence == {} and canonical_fingerprint(mini_repo) == before


def test_pdf_parser_and_extraction_errors_are_distinct_from_no_text(tmp_path, monkeypatch):
    from learning_os.store.materials import pdf_text
    from learning_os.store.materials.pdf_text import PDFTextError, pdf_page_text, pdf_reader

    with pytest.raises(PDFTextError, match="cannot be parsed"):
        pdf_reader(b"not a PDF")
    path = tmp_path / "book.pdf"
    write_minimal_pdf(path, ["A genuine page with a text layer."])
    reader = pdf_reader(path.read_bytes())
    original_page = reader.pages[0]

    def broken(*args, **kwargs):
        raise RuntimeError("synthetic extraction failure")

    monkeypatch.setattr(pdf_text, "read_page", broken)
    assert "A genuine page" in pdf_page_text(reader, 1)      # the plain reading steps in
    assert pdf_text.pdf_page(reader, 1).doubts
    monkeypatch.setattr(type(original_page), "extract_text", broken)
    with pytest.raises(PDFTextError, match="extraction failed"):
        pdf_page_text(reader, 1)


def test_pdf_slice_hashes_the_same_bytes_it_extracts(mini_repo, monkeypatch):
    import hashlib

    _add_sliced_unit(mini_repo, [_route("route-demo-snapshot", "book.pdf, PDF p. 1")],
                     {"book.pdf": ["Original text observed by the admission reader."]})
    path = mini_repo.parent / "materials/source-demo-book/book.pdf"
    original = path.read_bytes()
    real_reader = material_slices.pdf_reader

    def replaced_after_open(content):
        write_minimal_pdf(path, ["Replacement after the immutable snapshot was captured."])
        return real_reader(content)

    monkeypatch.setattr(material_slices, "pdf_reader", replaced_after_open)
    part = material_slices._read_pdf_part("route-demo-snapshot", "material://source-demo-book/book.pdf",
                                           path, "PDF p. 1")
    assert "Original text" in part.text
    assert part.file_sha256 == "sha256:" + hashlib.sha256(original).hexdigest()
    assert part.file_sha256 != "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def test_text_slice_hashes_the_same_bytes_it_extracts(mini_repo, monkeypatch):
    import hashlib

    _add_sliced_unit(mini_repo, [_route("route-demo-note", "note.md")],
                     {"note.md": b"Original text observed by the reader."})
    path = mini_repo.parent / "materials/source-demo-book/note.md"
    original = path.read_bytes()
    real_hash = material_slices.sha256_file

    def swapped_before_hash(path_arg):
        path.write_bytes(b"Replacement after the immutable snapshot was captured.")
        return real_hash(path_arg)

    monkeypatch.setattr(material_slices, "sha256_file", swapped_before_hash)
    part = material_slices._read_text_part(
        "route-demo-note", "material://source-demo-book/note.md", path)
    assert "Original text" in part.text
    assert part.file_sha256 == "sha256:" + hashlib.sha256(original).hexdigest()


def test_continuation_binds_observed_bytes_not_a_reread_digest(mini_repo, monkeypatch):
    import hashlib

    app, _ = _prepared_long_route(mini_repo)
    path = mini_repo.parent / "materials/source-demo-book/long.pdf"
    original = path.read_bytes()
    real_reader = material_slices.pdf_reader

    def swapped_after_open(content):
        write_minimal_pdf(path, ["Replacement after the immutable snapshot was captured."])
        return real_reader(content)

    monkeypatch.setattr(material_slices, "pdf_reader", swapped_after_open)
    _append(app)
    record = yaml.safe_load(
        (_bundle(mini_repo) / "attachments/slices/continuations/pass-2-route-demo-long.yaml"
         ).read_text(encoding="utf-8"))
    assert record["file_sha256"] == "sha256:" + hashlib.sha256(original).hexdigest()


def test_resolver_is_centralized_single_multi_and_garbage(mini_repo):
    _add_sliced_unit(mini_repo, [_route("route-demo-a", "lecture-01.pdf")],
                     {"lecture-01.pdf": ["page one"]})
    repo = load_repo(mini_repo)
    single = resolve_route_material_files(repo, _route("route-demo-a", "lecture-01.pdf"))
    assert [row.material_uri for row in single] == ["material://source-demo-book/lecture-01.pdf"]
    assert single[0].path.is_file()

    write_minimal_pdf(
        mini_repo.parent / "materials/source-demo-book/lecture-02.pdf", ["exercises"])
    multi = resolve_route_material_files(
        repo, _route("route-demo-a", "lecture-01.pdf, reviewed; lecture-02.pdf"))
    assert len(multi) == 2

    assert resolve_route_material_files(repo, _route("route-demo-a", "gone.pdf")) == []


def test_slice_truncates_long_pdf_and_records_total(mini_repo):
    pages = [f"content line {n}" for n in range(1, 26)]
    _add_sliced_unit(mini_repo, [_route("route-demo-long", "long.pdf")], {"long.pdf": pages})
    [(slice_, _)] = _slices(mini_repo, [_route("route-demo-long", "long.pdf")])
    (part,) = slice_.parts
    assert part.pages == tuple(range(1, MAX_SLICE_PAGES + 1))
    assert part.page_total == 25
    assert part.status == "truncated"
    assert "content line 1" in part.text
    assert "content line 20" in part.text
    assert "content line 25" not in part.text


def test_first_pass_can_contain_twenty_pages(mini_repo):
    pages = [f"content line {n}" for n in range(1, 21)]
    locator = "full.pdf"
    _add_sliced_unit(mini_repo, [_route("route-demo-twenty", locator)], {"full.pdf": pages})
    [(slice_, _)] = _slices(mini_repo, [_route("route-demo-twenty", locator)])
    (part,) = slice_.parts
    assert part.pages == tuple(range(1, 21))
    assert part.status == "complete"


def test_slice_prefers_locator_ranges(mini_repo):
    pages = [f"content line {n}" for n in range(1, 11)]
    locator = "book.pdf, pdf pp. 2-4"
    _add_sliced_unit(mini_repo, [_route("route-demo-ranged", locator)], {"book.pdf": pages})
    [(slice_, _)] = _slices(mini_repo, [_route("route-demo-ranged", locator)])
    (part,) = slice_.parts
    assert part.pages == (2, 3, 4)
    assert part.status == "complete"
    assert "content line 2" in part.text
    assert "content line 5" not in part.text


def test_slice_range_truncates_beyond_cap_with_status(mini_repo):
    pages = [f"content line {n}" for n in range(1, 31)]
    locator = "book.pdf, pdf pp. 1-30"
    _add_sliced_unit(mini_repo, [_route("route-demo-big", locator)], {"book.pdf": pages})
    [(slice_, _)] = _slices(mini_repo, [_route("route-demo-big", locator)])
    (part,) = slice_.parts
    assert part.pages == tuple(range(1, MAX_SLICE_PAGES + 1))
    assert part.status == "range-truncated"


def test_explicit_pages_replace_the_locator_selection(mini_repo):
    pages = [f"content line {n}" for n in range(1, 31)]
    locator = "book.pdf, pdf pp. 2-4"
    route = _route("route-demo-explicit", locator)
    _add_sliced_unit(mini_repo, [route], {"book.pdf": pages})
    resolved = resolve_route_material_files(load_repo(mini_repo), route)[0]
    part = material_slices._read_pdf_part(
        "route-demo-explicit", resolved.material_uri, resolved.path, locator,
        pages=[(21, 26)])
    # Explicit operator pages replace the locator's 2-4 — never a silent union.
    assert part.pages == tuple(range(21, 27))
    assert part.status == "complete"
    assert "content line 21" in part.text
    assert "content line 4" not in part.text


def test_explicit_pages_keep_the_per_call_cap(mini_repo):
    pages = [f"content line {n}" for n in range(1, 31)]
    route = _route("route-demo-explicit-cap", "book.pdf")
    _add_sliced_unit(mini_repo, [route], {"book.pdf": pages})
    resolved = resolve_route_material_files(load_repo(mini_repo), route)[0]
    part = material_slices._read_pdf_part(
        "route-demo-explicit-cap", resolved.material_uri, resolved.path,
        "book.pdf", pages=[(1, 30)])
    assert part.pages == tuple(range(1, MAX_SLICE_PAGES + 1))
    assert part.status == "range-truncated"


def test_explicit_pages_out_of_range_refuse(mini_repo):
    pages = [f"content line {n}" for n in range(1, 31)]
    route = _route("route-demo-explicit-oob", "book.pdf")
    _add_sliced_unit(mini_repo, [route], {"book.pdf": pages})
    resolved = resolve_route_material_files(load_repo(mini_repo), route)[0]
    with pytest.raises(SliceResolutionError, match="outside this 30-page file"):
        material_slices._read_pdf_part(
            "route-demo-explicit-oob", resolved.material_uri, resolved.path,
            "book.pdf", pages=[(31, 40)])


def test_without_explicit_pages_the_locator_selection_is_unchanged(mini_repo):
    pages = [f"content line {n}" for n in range(1, 11)]
    locator = "book.pdf, pdf pp. 2-4"
    route = _route("route-demo-locator-default", locator)
    _add_sliced_unit(mini_repo, [route], {"book.pdf": pages})
    resolved = resolve_route_material_files(load_repo(mini_repo), route)[0]
    part = material_slices._read_pdf_part(
        "route-demo-locator-default", resolved.material_uri, resolved.path, locator)
    assert part.pages == (2, 3, 4)
    assert part.status == "complete"


def test_non_mandatory_routes_get_no_slice(mini_repo):
    routes = [
        _route("route-demo-current", "current.pdf"),
        _route("route-demo-optional", "gone.pdf", scope="optional"),
    ]
    _add_sliced_unit(mini_repo, routes, {"current.pdf": ["current content"]})
    slices = _slices(mini_repo, routes)
    assert [slice_.route_id for slice_, _ in slices] == ["route-demo-current"]


def test_unresolvable_mandatory_route_fails_naming_it(mini_repo):
    routes = [_route("route-demo-missing", "gone.pdf")]
    _add_sliced_unit(mini_repo, routes, {})
    with pytest.raises(SliceResolutionError, match="route-demo-missing"):
        _slices(mini_repo, routes)


def test_unreadable_pdf_fails_naming_it(mini_repo):
    routes = [_route("route-demo-broken", "broken.pdf")]
    _add_sliced_unit(mini_repo, routes, {"broken.pdf": b"not a pdf at all"})
    with pytest.raises(SliceResolutionError, match="route-demo-broken"):
        _slices(mini_repo, routes)


def test_blank_pdf_fails_for_lack_of_grounding(mini_repo):
    routes = [_route("route-demo-blank", "blank.pdf")]
    _add_sliced_unit(mini_repo, routes, {"blank.pdf": ["", ""]})
    with pytest.raises(SliceResolutionError, match="no extractable text"):
        _slices(mini_repo, routes)


def test_unsupported_format_fails_naming_it(mini_repo):
    routes = [_route("route-demo-deck", "deck.pptx")]
    _add_sliced_unit(mini_repo, routes, {"deck.pptx": b"fake slides"})
    with pytest.raises(SliceResolutionError, match="route-demo-deck"):
        _slices(mini_repo, routes)


def test_text_slice_is_bounded(mini_repo):
    routes = [_route("route-demo-note", "note.md")]
    _add_sliced_unit(mini_repo, routes, {"note.md": b"x" * 300_000})
    [(slice_, _)] = _slices(mini_repo, routes)
    (part,) = slice_.parts
    assert part.kind == "text"
    assert part.status == "truncated"


def test_bundle_budget_names_the_tipping_route(mini_repo, monkeypatch):
    routes = [
        _route("route-demo-first", "first.pdf"),
        _route("route-demo-second", "second.pdf"),
    ]
    _add_sliced_unit(mini_repo, routes,
                     {"first.pdf": ["first content"], "second.pdf": ["second content"]})
    monkeypatch.setattr(material_slices, "MAX_SLICE_BYTES_TOTAL", 0)
    with pytest.raises(SliceResolutionError, match="route-demo-first"):
        _slices(mini_repo, routes)


def test_prepare_fails_closed_on_unresolvable_mandatory(mini_repo):
    _add_sliced_unit(mini_repo, [_route("route-demo-missing", "gone.pdf")], {})
    with pytest.raises(UnresolvedMaterialError, match="route-demo-missing"):
        AIActionService(mini_repo).prepare(
            action_id="unit.compare-materials",
            target_kind="unit",
            target_id="unit-demo-l01",
            provider="manual-bundle",
            request_id="ai-request-slice-fail",
        )
    assert not (mini_repo / "operations/ai-actions/requests/ai-request-slice-fail").exists()


def test_prepare_succeeds_with_unresolvable_optional(mini_repo):
    routes = [
        _route("route-demo-current", "current.pdf"),
        _route("route-demo-optional", "gone.pdf", scope="optional"),
    ]
    _add_sliced_unit(mini_repo, routes, {"current.pdf": ["current content"]})
    AIActionService(mini_repo).prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-slice-mixed",
    )
    bundle = mini_repo / "operations/ai-actions/requests/ai-request-slice-mixed"
    assert (bundle / "attachments/slices/route-demo-current.md").is_file()
    assert not (bundle / "attachments/slices/route-demo-optional.md").exists()
    index = json.loads((bundle / "attachments/slices/index.json").read_text(encoding="utf-8"))
    assert [entry["route_id"] for entry in index] == ["route-demo-current"]
    assert "route-demo-optional" in (bundle / "context.md").read_text(encoding="utf-8")


def test_slice_checksum_is_not_valid_evidence(mini_repo):
    _add_sliced_unit(mini_repo, [_route("route-demo-book", "lecture-01.pdf")],
                     {"lecture-01.pdf": ["expected-value lecture"]})
    request_id = "ai-request-slice-checksum"
    AIActionService(mini_repo).prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id=request_id,
    )
    bundle = mini_repo / f"operations/ai-actions/requests/{request_id}"
    index = json.loads((bundle / "attachments/slices/index.json").read_text(encoding="utf-8"))
    entry = index[0]
    assert entry["material_checksum"] != entry["slice_sha256"]

    basis = _basis(mini_repo)
    value = {
        "schema_version": 1,
        "id": "material-synthesis-demo-l01",
        "type": "unit-material-synthesis",
        "unit_id": "unit-demo-l01",
        "status": "approved",
        "basis": {**basis, "ai_provenance": {
            "request_id": request_id, "delivery_id": "ai-delivery-demo",
            "provider": "manual-bundle",
        }},
        "route_assessments": [{
            "route_id": "route-demo-book",
            "source_id": "source-demo-book",
            "locator": "lecture-01.pdf",
            "review_status": "deep-reviewed",
            "concept_ids": ["concept-expected-value"],
            "contribution": "A direct derivation of the weighted sum.",
            "assumptions": "Finite discrete outcomes are assumed.",
            "notation": "Uses uppercase X and lowercase outcome values.",
            "exercise_value": "Includes a small worked calculation.",
            "best_for": "Checking the lecture's core derivation.",
            "limitations": "Does not cover continuous variables.",
            "scope_of_absence": "lecture-01.pdf, PDF p. 1 of 1",
            "evidence": [{"locator": "lecture-01.pdf p.1",
                          "checksum": entry["slice_sha256"]}],
        }],
        "comparisons": [],
        "concept_groups": [
            {
                "concept_id": "concept-variance",
                "local_node_ids": ["knowledge-demo-outcomes"],
                "related_unit_ids": [],
                "bridge_note_ids": [],
                "narrative": "Outcome values are the inputs to later dispersion measures.",
            },
            {
                "concept_id": "concept-expected-value",
                "local_node_ids": ["knowledge-demo-expectation"],
                "related_unit_ids": ["unit-demo-l01"],
                "bridge_note_ids": ["note-demo"],
                "narrative": "The local derivation is the canonical expectation concept.",
            },
        ],
    }
    with pytest.raises(ValueError, match="evidence checksum"):
        validate_unit_material_synthesis(mini_repo, "unit-demo-l01", value)


LONG_PAGES = [f"content line {n}" for n in range(1, 31)]

LONG_REQUEST = "ai-request-long"


def _prepared_long_route(root: Path, request_id: str = LONG_REQUEST):
    routes = [_route("route-demo-long", "long.pdf")]
    _add_sliced_unit(root, routes, {"long.pdf": LONG_PAGES})
    app = AIActionService(root)
    request = app.prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id=request_id,
    )
    return app, request


def _append(app: AIActionService, **overrides):
    args = {
        "request_id": LONG_REQUEST,
        "route_id": "route-demo-long",
        "start": 21,
        "end": 30,
        "kind": "example",
        "concept_ids": ["concept-expected-value"],
        "reason": "worked examples follow the definition section",
    }
    args.update(overrides)
    return app.append_slices(**args)


def _bundle(root: Path, request_id: str = LONG_REQUEST) -> Path:
    return root / "operations/ai-actions/requests" / request_id


def test_short_source_needs_no_second_pass(mini_repo):
    _add_sliced_unit(mini_repo, [_route("route-demo-short", "short.pdf")],
                     {"short.pdf": ["only page one", "only page two"]})
    app = AIActionService(mini_repo)
    request = app.prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-short",
    )
    assert request.get("reading_passes") is None
    bundle = _bundle(mini_repo, "ai-request-short")
    assert not (bundle / "attachments/slices/continuations").exists()
    index = json.loads((bundle / "attachments/slices/index.json").read_text(encoding="utf-8"))
    assert [(entry["pass"], entry["route_id"]) for entry in index] == [
        (1, "route-demo-short")]


def test_sufficient_first_pass_validates_without_continuation(mini_repo):
    _add_sliced_unit(mini_repo, [_route("route-demo-book", "lecture-01.pdf")],
                     {"lecture-01.pdf": ["expected-value lecture"]})
    AIActionService(mini_repo).prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-solo",
    )
    bundle = _bundle(mini_repo, "ai-request-solo")
    index = json.loads((bundle / "attachments/slices/index.json").read_text(encoding="utf-8"))
    inspected = inspected_pages_by_route(index)
    assert inspected == {"route-demo-book": [1]}
    material_map = {
        "route-demo-book": {
            "material://source-demo-book/lecture-01.pdf": {
                "kind": "pdf", "pages": inspected["route-demo-book"],
                "file_sha256": "sha256:book",
            }
        }
    }
    validate_synthesis_page_provenance(material_map, {
        "id": "material-synthesis-demo-l01",
        "unit_id": "unit-demo-l01",
        "route_assessments": [{
            "route_id": "route-demo-book",
            "review_status": "deep-reviewed",
            "evidence": [{"locator": "lecture-01.pdf p.1"}],
        }],
        "comparisons": [],
    })


def test_explicit_gap_triggers_targeted_second_pass(mini_repo):
    app, _ = _prepared_long_route(mini_repo)
    result = _append(app)
    assert result["pass"] == 2
    assert result["pages"] == list(range(21, 31))
    bundle = _bundle(mini_repo)
    assert (bundle / result["bundle_path"]).is_file()
    record = yaml.safe_load(
        (bundle / "attachments/slices/continuations/pass-2-route-demo-long.yaml"
         ).read_text(encoding="utf-8"))
    assert record["pass_number"] == 2
    assert record["unresolved_claim"]["kind"] == "example"
    assert record["unresolved_claim"]["concept_ids"] == ["concept-expected-value"]
    assert "examples follow" in record["unresolved_claim"]["reason"]
    assert record["requested_pages"] == {"start": 21, "end": 30}
    assert record["prior_inspected_pages"] == list(range(1, 21))
    index = json.loads((bundle / "attachments/slices/index.json").read_text(encoding="utf-8"))
    assert [(entry["pass"], entry["route_id"]) for entry in index] == [
        (1, "route-demo-long"), (2, "route-demo-long")]
    request = app.repository.get_request(LONG_REQUEST)
    assert request["reading_passes"] == [{
        "route_id": "route-demo-long", "pass": 2,
        "bundle_path": result["bundle_path"],
        "continuation": "attachments/slices/continuations/pass-2-route-demo-long.yaml",
    }]


def test_second_pass_uses_only_the_requested_range(mini_repo):
    app, _ = _prepared_long_route(mini_repo)
    result = _append(app)
    body = (_bundle(mini_repo) / result["bundle_path"]).read_text(encoding="utf-8")
    assert "content line 25" in body
    assert "content line 5" not in body
    assert "PDF pp. 21-30 of 30" in body


def test_pass_cap_refuses_a_fourth_pass(mini_repo):
    app, _ = _prepared_long_route(mini_repo)
    _append(app, start=21, end=25)
    _append(app, start=26, end=30)
    with pytest.raises(ContinuationRefusedError, match=f"{MAX_SLICE_PASSES} passes"):
        _append(app, start=21, end=25)


def test_bundle_budget_is_enforced_on_append(mini_repo, monkeypatch):
    app, _ = _prepared_long_route(mini_repo)
    monkeypatch.setattr("learning_os.app.ai_actions.service.MAX_SLICE_BYTES_TOTAL", 0)
    with pytest.raises(ContinuationRefusedError, match="byte ceiling"):
        _append(app)


def test_out_of_range_continuation_fails_clearly(mini_repo):
    app, _ = _prepared_long_route(mini_repo)
    with pytest.raises(ContinuationRefusedError, match="outside this 30-page file"):
        _append(app, start=28, end=35)
    with pytest.raises(ContinuationRefusedError, match="not an explicit bounded range"):
        _append(app, start=1, end=MAX_SLICE_PAGES + 1)
    with pytest.raises(ContinuationRefusedError, match="not an explicit bounded range"):
        _append(app, start=0, end=5)


def test_continuation_needs_a_known_kind_and_gap(mini_repo):
    app, _ = _prepared_long_route(mini_repo)
    with pytest.raises(ContinuationRefusedError, match="unknown gap kind"):
        _append(app, kind="vibes")
    with pytest.raises(ContinuationRefusedError, match="unknown concept ids"):
        _append(app, concept_ids=["concept-nope"])
    with pytest.raises(ContinuationRefusedError, match="stated evidence gap"):
        _append(app, reason="   ")


def test_changed_material_between_passes_refuses_reprepare(mini_repo):
    app, _ = _prepared_long_route(mini_repo)
    write_minimal_pdf(
        mini_repo.parent / "materials/source-demo-book/long.pdf",
        ["replaced content"] * 30)
    with pytest.raises(ContinuationRefusedError, match="changed since pass 1"):
        _append(app)


def test_multi_file_continuation_uses_route_hash_not_file_hash(mini_repo):
    locator = "part-a.pdf, reviewed section; part-b.pdf"
    routes = [_route("route-demo-multi", locator)]
    _add_sliced_unit(mini_repo, routes, {
        "part-a.pdf": [f"alpha line {n}" for n in range(1, 26)],
        "part-b.pdf": [f"beta line {n}" for n in range(1, 26)],
    })
    app = AIActionService(mini_repo)
    request = app.prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-multi",
    )
    with pytest.raises(ContinuationRefusedError, match="several files"):
        app.append_slices(
            request_id=request["id"], route_id="route-demo-multi",
            start=21, end=24, kind="example", concept_ids=["concept-expected-value"],
            reason="examples in the second file")
    result = app.append_slices(
        request_id=request["id"], route_id="route-demo-multi",
        start=21, end=24, kind="example", concept_ids=["concept-expected-value"],
        reason="examples in the second file",
        material_uri="material://source-demo-book/part-b.pdf")
    assert result["pass"] == 2
    bundle = _bundle(mini_repo, request["id"])
    body = (bundle / result["bundle_path"]).read_text(encoding="utf-8")
    assert "beta line 23" in body
    assert "alpha line" not in body
    record = yaml.safe_load(
        (bundle / "attachments/slices/continuations/pass-2-route-demo-multi.yaml"
         ).read_text(encoding="utf-8"))
    assert record["material_uri"] == "material://source-demo-book/part-b.pdf"
    assert record["file_sha256"].startswith("sha256:")
    assert record["material_checksum"] != record["file_sha256"]
    # The same page numbers in the other file are still unread.
    with pytest.raises(ContinuationRefusedError, match="already inspected"):
        app.append_slices(
            request_id=request["id"], route_id="route-demo-multi",
            start=21, end=24, kind="example", concept_ids=[], reason="repeat",
            material_uri="material://source-demo-book/part-b.pdf")
    third = app.append_slices(
        request_id=request["id"], route_id="route-demo-multi",
        start=21, end=24, kind="example", concept_ids=[], reason="examples in first file",
        material_uri="material://source-demo-book/part-a.pdf")
    assert third["pass"] == 3
    record = yaml.safe_load((bundle / "attachments/slices/continuations/pass-3-route-demo-multi.yaml").read_text())
    assert record["prior_inspected_pages"] == list(range(1, 21))
    index = material_slices.read_bundle_slice_index(bundle)
    inspected = inspected_material_by_route(index)["route-demo-multi"]
    assert all(22 in entry["pages"] for entry in inspected.values())


def test_continuation_refuses_fully_inspected_ranges(mini_repo):
    app, _ = _prepared_long_route(mini_repo)
    _append(app, start=21, end=25)
    with pytest.raises(ContinuationRefusedError, match="already inspected"):
        _append(app, start=21, end=25)
    result = _append(app, start=24, end=28)
    assert result["pass"] == 3


def test_continuation_without_first_pass_is_refused(mini_repo):
    routes = [
        _route("route-demo-current", "current.pdf"),
        _route("route-demo-optional", "gone.pdf", scope="optional"),
    ]
    _add_sliced_unit(mini_repo, routes, {"current.pdf": ["current content"]})
    app = AIActionService(mini_repo)
    app.prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-nofirst",
    )
    with pytest.raises(ContinuationRefusedError, match="no first-pass slice"):
        app.append_slices(
            request_id="ai-request-nofirst", route_id="route-demo-optional",
            start=1, end=2, kind="example", concept_ids=["concept-expected-value"],
            reason="optional route follow-up without a first pass")


def test_continuation_refuses_requests_predating_slice_basis_binding(mini_repo):
    """Old requests without a material basis get the re-prepare instruction."""
    app, _ = _prepared_long_route(mini_repo)
    request = app.repository.get_request(LONG_REQUEST)
    del request["material_basis"]
    app.repository.update_request(request)
    with pytest.raises(ContinuationRefusedError, match="predates.*re-prepare"):
        _append(app)


def test_append_refuses_non_compare_requests_and_delivered_ones(mini_repo):
    _prepared_long_route(mini_repo)
    app = AIActionService(mini_repo)
    with pytest.raises(ActionPolicyError, match="not part of this request's unit"):
        app.append_slices(
            request_id=LONG_REQUEST, route_id="route-demo-ghost",
            start=1, end=2, kind="example", concept_ids=["concept-expected-value"],
            reason="unknown route")
    request = app.repository.get_request(LONG_REQUEST)
    request["status"] = "delivery-ready"
    app.repository.update_request(request)
    with pytest.raises(ActionPolicyError, match="only prepared requests"):
        _append(app)


def _pdf_material(pages, uri="material://demo/book.pdf"):
    return {uri: {"kind": "pdf", "pages": list(pages), "file_sha256": "sha256:pdf"}}


def _text_material(uri="material://demo/notes.md"):
    return {uri: {"kind": "text", "pages": [], "file_sha256": "sha256:text"}}


def _dossier(assessments, comparisons=()):
    return {
        "id": "material-synthesis-x", "unit_id": "unit-demo-l01",
        "route_assessments": assessments, "comparisons": list(comparisons),
    }


def _assessment(route_id, evidence, status="deep-reviewed"):
    row = {"route_id": route_id, "review_status": status}
    if status == "deep-reviewed":
        row["evidence"] = [{"locator": locator} for locator in evidence]
    else:
        row["reason"] = "metadata only"
    return row


def test_page_provenance_accepts_inspected_and_prose():
    inspected = {
        "route-demo-a": _pdf_material([1, 2, 3]),
        "route-demo-b": _text_material(),
    }
    validate_synthesis_page_provenance(inspected, _dossier([
        _assessment("route-demo-a", ["book.pdf, pdf pp. 1-3"]),
        _assessment("route-demo-b", ["Aufgabe 6.19(a-b) only"]),
        _assessment("route-demo-c", ["other.pdf p.99"]),
        _assessment("route-demo-a", [], status="screened"),
    ], comparisons=[{
        "left_route_id": "route-demo-a", "right_route_id": "route-demo-b",
        "evidence": {
            "left": [{"locator": "book.pdf p.2"}],
            "right": [{"locator": "notes.md, section 3"}],
        },
    }]))


def test_scope_of_absence_is_checked_against_the_inspected_pages():
    """A stated bound is a claim about the attachment, so it is checked as one.

    The published L04 UE3 assessment said a 54-page exercise set contained no
    sheet solution on the strength of 24 inspected pages. Nothing could see
    that, because the claim lived in prose while only `evidence` was bound.
    """
    inspected = {"route-demo-a": _pdf_material([1, 2, 3])}
    row = _assessment("route-demo-a", ["book.pdf, pdf pp. 1-3"])
    row["scope_of_absence"] = "book.pdf, PDF pp. 1-3 of 54"
    validate_synthesis_page_provenance(inspected, _dossier([row]))

    overreaching = dict(row, scope_of_absence="book.pdf, PDF pp. 1-54 of 54")
    with pytest.raises(MaterialSynthesisError, match="scope_of_absence"):
        validate_synthesis_page_provenance(inspected, _dossier([overreaching]))


def test_page_provenance_refuses_uninspected_pages():
    inspected = {"route-demo-a": _pdf_material([1, 2])}
    with pytest.raises(MaterialSynthesisError, match="never inspected"):
        validate_synthesis_page_provenance(inspected, _dossier([
            _assessment("route-demo-a", ["book.pdf, pdf pp. 1-9"]),
        ]))


def test_page_provenance_refuses_pageless_pdf_evidence():
    inspected = {"route-demo-a": _pdf_material([1, 2])}
    with pytest.raises(MaterialSynthesisError, match="must cite exact PDF pages"):
        validate_synthesis_page_provenance(inspected, _dossier([
            _assessment("route-demo-a", ["the later chapter develops it further"]),
        ]))


def test_page_provenance_refuses_pages_from_text_material():
    inspected = {"route-demo-b": _text_material()}
    with pytest.raises(MaterialSynthesisError, match="no page model"):
        validate_synthesis_page_provenance(inspected, _dossier([
            _assessment("route-demo-b", ["notes.md p.5"]),
        ]))


def test_page_provenance_checks_both_comparison_sides():
    inspected = {
        "route-demo-a": _pdf_material([1]),
        "route-demo-b": _pdf_material([1]),
    }
    with pytest.raises(MaterialSynthesisError, match="comparison right"):
        validate_synthesis_page_provenance(inspected, _dossier([], comparisons=[{
            "left_route_id": "route-demo-a", "right_route_id": "route-demo-b",
            "evidence": {
                "left": [{"locator": "a.pdf p.1"}],
                "right": [{"locator": "b.pdf p.7"}],
            },
        }]))


def test_page_provenance_distinguishes_files_of_one_route():
    inspected = {"route-demo-multi": {
        "material://demo/part-a.pdf": {"kind": "pdf", "pages": [1, 2],
                                       "file_sha256": "sha256:a"},
        "material://demo/part-b.pdf": {"kind": "pdf", "pages": [1, 2, 22],
                                       "file_sha256": "sha256:b"},
    }}
    validate_synthesis_page_provenance(inspected, _dossier([
        _assessment("route-demo-multi", ["part-b.pdf, PDF p.22"]),
    ]))
    with pytest.raises(MaterialSynthesisError, match="part-a.pdf pages never inspected"):
        validate_synthesis_page_provenance(inspected, _dossier([
            _assessment("route-demo-multi", ["part-a.pdf, PDF p.22"]),
        ]))


def test_page_provenance_names_ambiguous_multi_file_evidence():
    inspected = {"route-demo-multi": {
        "material://demo/part-a.pdf": {"kind": "pdf", "pages": [1],
                                       "file_sha256": "sha256:a"},
        "material://demo/part-b.pdf": {"kind": "pdf", "pages": [1],
                                       "file_sha256": "sha256:b"},
    }}
    with pytest.raises(MaterialSynthesisError, match="must name exactly one"):
        validate_synthesis_page_provenance(inspected, _dossier([
            _assessment("route-demo-multi", ["the worked example shows it"]),
        ]))
    with pytest.raises(MaterialSynthesisError, match="must name exactly one"):
        validate_synthesis_page_provenance(inspected, _dossier([
            _assessment("route-demo-multi", ["murphy.pdf p.1"]),
        ]))


def test_page_provenance_accepts_mixed_pdf_text_evidence():
    inspected = {"route-demo-mixed": {
        "material://demo/slides.pdf": {"kind": "pdf", "pages": [2, 3],
                                       "file_sha256": "sha256:s"},
        **_text_material("material://demo/notes.md"),
    }}
    validate_synthesis_page_provenance(inspected, _dossier([
        _assessment("route-demo-mixed", ["slides.pdf, PDF pp. 2-3"]),
        _assessment("route-demo-mixed", ["notes.md, section on variance"]),
    ]))
    with pytest.raises(MaterialSynthesisError, match="must name exactly one"):
        validate_synthesis_page_provenance(inspected, _dossier([
            _assessment("route-demo-mixed", ["the introduction motivates it"]),
        ]))


def test_inspected_material_by_route_keeps_file_identity():
    index = [
        {"pass": 1, "route_id": "route-demo-multi", "material_checksum": "sha256:m",
         "slice_sha256": "sha256:s1", "bundle_path": "attachments/slices/route-demo-multi.md",
         "parts": [
             {"material_uri": "material://demo/part-a.pdf", "kind": "pdf",
              "pages": [1, 2], "page_total": 25, "status": "truncated",
              "chars": 10, "file_sha256": "sha256:a"},
             {"material_uri": "material://demo/part-b.pdf", "kind": "pdf",
              "pages": [1, 2], "page_total": 25, "status": "truncated",
              "chars": 10, "file_sha256": "sha256:b"},
         ]},
        {"pass": 2, "route_id": "route-demo-multi", "material_checksum": "sha256:m",
         "slice_sha256": "sha256:s2",
         "bundle_path": "attachments/slices/route-demo-multi--pass2.md",
         "parts": [
             {"material_uri": "material://demo/part-b.pdf", "kind": "pdf",
              "pages": [21, 22], "page_total": 25, "status": "complete",
              "chars": 10, "file_sha256": "sha256:b"},
         ]},
    ]
    assert inspected_material_by_route(index) == {"route-demo-multi": {
        "material://demo/part-a.pdf": {"kind": "pdf", "pages": [1, 2],
                                       "file_sha256": "sha256:a"},
        "material://demo/part-b.pdf": {"kind": "pdf", "pages": [1, 2, 21, 22],
                                       "file_sha256": "sha256:b"},
    }}


def test_continuation_record_round_trips_through_yaml(mini_repo):
    _prepared_long_route(mini_repo)
    repo = load_repo(mini_repo)
    route = _route("route-demo-long", "long.pdf")
    record, _, _ = plan_continuation(
        repo, route, basis=_basis(mini_repo), inspected=list(range(1, 21)),
        passes_used=1, start=21, end=30, kind="derivation",
        concept_ids=["concept-expected-value"],
        reason="the derivation continues past page 20")
    as_yaml = yaml.safe_dump(continuation_record_dict(record), sort_keys=False)
    reloaded = yaml.safe_load(as_yaml)
    assert reloaded["route_id"] == "route-demo-long"
    assert reloaded["pass_number"] == 2
    assert reloaded["unresolved_claim"] == {
        "kind": "derivation",
        "concept_ids": ["concept-expected-value"],
        "reason": "the derivation continues past page 20",
    }
    assert reloaded["requested_pages"] == {"start": 21, "end": 30}
    assert reloaded["prior_inspected_pages"] == list(range(1, 21))


def test_append_slices_cli_reports_the_new_pass(mini_repo):
    _prepared_long_route(mini_repo, request_id="ai-request-cli")
    routes_before = _bundle(mini_repo, "ai-request-cli")
    assert routes_before.is_dir()
    proc = run_los(
        mini_repo, "ai-action-append-slices",
        "--request-id", "ai-request-cli", "--route-id", "route-demo-long",
        "--start", "21", "--end", "30", "--kind", "derivation",
        "--concept-id", "concept-expected-value",
        "--reason", "the derivation continues past page 20")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["continuation"]["pass"] == 2
    assert payload["continuation"]["pages"] == list(range(21, 31))


def _add_noisy_module(root: Path):
    """A sibling unit's routes, named-but-routeless sources, one unrelated."""
    module_dir = root / "curriculum/modules/module-demo"
    unit_path = module_dir / "units/unit-demo-l01/unit.yaml"
    unit = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    other = copy.deepcopy(unit)
    other.update({"id": "unit-demo-l02", "title": "Variance", "order": 2,
                  "status": "needs-map"})
    other.pop("current_study_map", None)
    knowledge = reidentify_knowledge_map(other, "demo-l02")
    write_yaml(module_dir / "units/unit-demo-l02/unit.yaml", other)
    module_path = module_dir / "module.yaml"
    module = yaml.safe_load(module_path.read_text(encoding="utf-8"))
    module["unit_order"].append("unit-demo-l02")
    write_yaml(module_path, module)
    unit["scope_sources"].append({"source_id": "source-demo-extra",
                                  "authority": "slides", "locator": "Lecture 9"})
    unit["source_selections"].append({"source_id": "source-demo-selected",
                                      "locator": "§9 Chosen chapter",
                                      "purpose": "Named selection"})
    write_yaml(unit_path, unit)
    other_route = _route("route-demo-other", "other.pdf")
    other_route["unit_id"] = "unit-demo-l02"
    remap_covers(other_route, knowledge)
    other_route["angle"] = "Other-unit angle that must not ship."
    map_path = module_dir / "source-map.yaml"
    source_map = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    source_map["sources"][0]["unit_routes"].append(other_route)
    source_map["sources"][0]["unit_routes"].append("unit-demo-l02")
    source_map["sources"][0]["unit_routes"].append("unit-demo-l01")

    def _foreign(source_id, route_id):
        foreign = _route(route_id, "foreign.pdf")
        foreign["unit_id"] = "unit-demo-l02"
        return {"source_id": source_id, "role": "reference",
                "why": f"{source_id} serves only the sibling unit.",
                "priority": 3, "unit_routes": [foreign]}

    source_map["sources"].append(_foreign("source-demo-extra", "route-demo-extra-l02"))
    source_map["sources"].append(_foreign("source-demo-selected", "route-demo-selected-l02"))
    source_map["sources"].append(_foreign("source-demo-unrelated", "route-demo-unrelated"))
    write_yaml(map_path, source_map)


def _prepare_view(root: Path, request_id: str):
    _add_sliced_unit(root, [_route("route-demo-current", "current.pdf")],
                     {"current.pdf": ["current content"]})
    _add_noisy_module(root)
    request = AIActionService(root).prepare(
        action_id="unit.compare-materials", target_kind="unit",
        target_id="unit-demo-l01", provider="manual-bundle",
        request_id=request_id)
    return request, root / f"operations/ai-actions/requests/{request_id}"


def _view_body(bundle: Path):
    return (bundle / "attachments/unit-source-map.yaml").read_bytes()


def test_compare_materials_attaches_a_scoped_source_map_view(mini_repo):
    import hashlib

    _request, bundle = _prepare_view(mini_repo, "ai-request-scoped-view")
    assert not (bundle / "attachments/source-map.yaml").exists()
    body = _view_body(bundle)
    view = yaml.safe_load(body.decode("utf-8"))
    assert view["view"]["kind"] == "unit-source-map-view"
    assert view["view"]["target_unit_id"] == "unit-demo-l01"
    assert view["view"]["canonical_path"] == (
        "curriculum/modules/module-demo/source-map.yaml")
    canonical_bytes = (mini_repo / view["view"]["canonical_path"]).read_bytes()
    assert view["view"]["canonical_sha256"] == (
        "sha256:" + hashlib.sha256(canonical_bytes).hexdigest())
    assert view["module_id"] == "module-demo"
    assert b"route-demo-other" not in body
    assert b"Other-unit angle" not in body
    assert b"route-demo-unrelated" not in body
    assert b"unit-demo-l02" not in body
    book = next(row for row in view["sources"]
                if row["source_id"] == "source-demo-book")
    assert book["role"] == "spine" and book["priority"] == 0
    assert "unit_routes" not in book
    assert book["unit_route_ids"] == ["route-demo-current", "unit-demo-l01"]
    # Route bodies live once in context.md, never duplicated here.
    assert b"A synthetic angle" not in body
    assert b"current.pdf" not in body
    named = {row["source_id"]: row for row in view["sources"]}
    assert set(named) == {"source-demo-book", "source-demo-extra",
                          "source-demo-selected"}
    assert named["source-demo-extra"]["unit_route_ids"] == []
    assert named["source-demo-selected"]["unit_route_ids"] == []
    assert view["view"]["routes_included"] == 2
    assert view["view"]["routes_omitted"] == 5


@pytest.mark.parametrize("member", [
    "attachments/unit-source-map.yaml",
    "attachments/slices/index.json",
    "attachments/slices/route-demo-current.md",
])
def test_status_withholds_prepare_proof_for_a_damaged_compare_materials_bundle(
    mini_repo, member,
):
    request, bundle = _prepare_view(mini_repo, "ai-request-view-unconfirmed")
    app = AIActionService(mini_repo)
    request_id = request["id"]
    assert "verified_prepare_snapshot" in app.request_status(
        request_id, include_prepare_proof=True,
    )
    path = bundle / member
    assert path.is_file()
    path.unlink()

    status = app.request_status(request_id, include_prepare_proof=True)
    assert status["status"] == "prepared"
    assert "verified_prepare_snapshot" not in status


def test_scoped_view_keeps_canonical_basis_and_transport_identities(mini_repo):
    import hashlib

    request, bundle = _prepare_view(mini_repo, "ai-request-view-basis")
    body = _view_body(bundle)
    context_md = (bundle / "context.md").read_text(encoding="utf-8")
    payload = json.loads(context_md.split("```json\n")[1].split("\n```")[0])
    assert [row["id"] for row in payload["routes"]] == ["route-demo-current"]
    identity = payload["source_map_view"]
    assert identity["bundle_path"] == "attachments/unit-source-map.yaml"
    assert identity["view_sha256"] == (
        "sha256:" + hashlib.sha256(body).hexdigest())
    assert identity["canonical_sha256"] == yaml.safe_load(
        body.decode("utf-8"))["view"]["canonical_sha256"]
    assert request["material_basis"] == current_unit_material_basis(
        mini_repo, "unit-demo-l01")
    assert (request["material_basis"]["source_map_checksum"]
            != identity["view_sha256"])
    assert request["preconditions"]["snapshot_id"]
    index = json.loads((bundle / "attachments/slices/index.json").read_text(
        encoding="utf-8"))
    assert [entry["route_id"] for entry in index] == ["route-demo-current"]
    instructions = (bundle / "instructions.md").read_text(encoding="utf-8")
    assert "attachments/unit-source-map.yaml" in instructions


def test_scoped_view_ignores_sibling_route_growth(mini_repo):
    _request, first_bundle = _prepare_view(mini_repo, "ai-request-view-small")
    first = yaml.safe_load(_view_body(first_bundle).decode("utf-8"))
    map_path = (mini_repo / "curriculum/modules/module-demo/source-map.yaml")
    source_map = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    for number in range(20):
        grown = _route(f"route-demo-noise-{number:02d}", "noise.pdf")
        grown["unit_id"] = "unit-demo-l02"
        source_map["sources"][0]["unit_routes"].append(grown)
    write_yaml(map_path, source_map)
    AIActionService(mini_repo).prepare(
        action_id="unit.compare-materials", target_kind="unit",
        target_id="unit-demo-l01", provider="manual-bundle",
        request_id="ai-request-view-grown")
    second_bundle = mini_repo / "operations/ai-actions/requests/ai-request-view-grown"
    second_body = _view_body(second_bundle)
    second = yaml.safe_load(second_body.decode("utf-8"))
    assert second["sources"] == first["sources"]
    assert second["view"]["routes_included"] == first["view"]["routes_included"]
    assert (second["view"]["routes_omitted"]
            == first["view"]["routes_omitted"] + 20)
    assert b"route-demo-noise" not in second_body
    assert len(second_body) - len(_view_body(first_bundle)) < 200


def test_compare_bundle_holds_each_route_body_once(mini_repo):
    """#107: context.md owns bodies; the view holds ids only."""
    _request, bundle = _prepare_view(mini_repo, "ai-request-once")
    context_md = (bundle / "context.md").read_text(encoding="utf-8")
    payload = json.loads(context_md.split("```json\n")[1].split("\n```")[0])
    context_ids = [row["id"] for row in payload["routes"]]
    assert context_ids == ["route-demo-current"]
    assert payload["routes"][0]["locator"] == "current.pdf"

    body = _view_body(bundle)
    view = yaml.safe_load(body.decode("utf-8"))
    assert b"unit_routes" not in body
    view_ids: list[str] = []
    for source in view["sources"]:
        assert "unit_routes" not in source
        ids = source.get("unit_route_ids", [])
        assert all(isinstance(item, str) for item in ids)
        view_ids.extend(ids)
    for route_id in context_ids:
        assert route_id in view_ids
    instructions = (bundle / "instructions.md").read_text(encoding="utf-8")
    assert "context.md" in instructions
    assert "unit_route_ids" in instructions


# --- typed append-slices lookup misses (Task-32 D4) ------------------------------

def test_unknown_route_miss_is_a_typed_policy_refusal(mini_repo):
    """RouteNotFound keeps the exact complaint in the policy family."""
    app, _ = _prepared_long_route(mini_repo)
    with pytest.raises(RouteNotFound) as caught:
        _append(app, route_id="route-demo-ghost")
    exc = caught.value
    assert isinstance(exc, ActionPolicyError)
    assert isinstance(exc, AIActionError)
    assert isinstance(exc, NotFound)
    assert isinstance(exc, WriteRefused)
    assert type(exc) is RouteNotFound
    assert str(exc) == "route route-demo-ghost is not part of this request's unit"
    assert "(did you mean" not in str(exc)
    assert exc.reason == "NOT_FOUND"
    assert exc.site is None


def test_unknown_route_suggests_the_units_own_routes(mini_repo):
    """The route domain is exactly the request unit's source-map routes."""
    app, _ = _prepared_long_route(mini_repo)
    with pytest.raises(RouteNotFound) as caught:
        _append(app, route_id="route-demo-lon")
    assert caught.value.suggestions == ["route-demo-long"]


def test_unknown_concept_miss_is_a_typed_continuation_refusal(mini_repo):
    """ConceptNotFound keeps the exact complaint in the continuation family."""
    app, _ = _prepared_long_route(mini_repo)
    with pytest.raises(ConceptNotFound) as caught:
        _append(app, concept_ids=["concept-nope"])
    exc = caught.value
    assert isinstance(exc, ContinuationRefusedError)
    assert isinstance(exc, AIActionError)
    assert isinstance(exc, NotFound)
    assert isinstance(exc, WriteRefused)
    assert type(exc) is ConceptNotFound
    assert str(exc) == ("route route-demo-long continuation refused: "
                        "unknown concept ids: ['concept-nope']")
    assert "(did you mean" not in str(exc)
    assert exc.reason == "NOT_FOUND"
    assert exc.site is None
    assert exc.suggestions == ["concept-variance"]


def test_unknown_concept_keeps_order_and_first_value_domain(mini_repo):
    """Unknown ids stay ordered; suggestions use the first miss."""
    app, _ = _prepared_long_route(mini_repo)
    with pytest.raises(ConceptNotFound) as caught:
        _append(app, concept_ids=["concept-expected-valu", "concept-nope"])
    exc = caught.value
    assert str(exc) == ("route route-demo-long continuation refused: "
                        "unknown concept ids: "
                        "['concept-expected-valu', 'concept-nope']")
    assert exc.suggestions == ["concept-expected-value"]
    with pytest.raises(ConceptNotFound) as second:
        _append(app, concept_ids=["concept-varianc"])
    assert second.value.suggestions == ["concept-variance"]


def test_unknown_concept_ids_keeps_complaint_order_and_domain():
    """The lower miss keeps the complaint, the order and the domain."""
    exc = UnknownConceptIds("route-x", ["b", "a"], {"a", "c"})
    assert isinstance(exc, ContinuationError)
    assert type(exc) is UnknownConceptIds
    assert str(exc) == ("route route-x continuation refused: "
                        "unknown concept ids: ['b', 'a']")
    assert exc.unknown_ids == ["b", "a"]
    assert exc.known_ids == {"a", "c"}


def test_typed_misses_keep_invalid_request_and_exit_one(mini_repo):
    """Both typed misses classify exactly like their legacy legs."""
    from learning_os.app.outcomes import classify, resolve
    from learning_os.app.pipeline import _cli_error_code

    app, _ = _prepared_long_route(mini_repo)
    with pytest.raises(RouteNotFound) as route_caught:
        _append(app, route_id="route-demo-ghost")
    with pytest.raises(ConceptNotFound) as concept_caught:
        _append(app, concept_ids=["concept-nope"])
    for exc in (route_caught.value, concept_caught.value):
        row = classify(exc, "cli")
        assert row is not None
        assert resolve(row, exc)["exit"] == 1
        gateway = classify(exc, "gateway.refusal")
        assert gateway is not None
        resolved = resolve(gateway, exc)
        assert resolved["code"] == INVALID_REQUEST
        assert resolved["retryable"] is False
    assert _cli_error_code(route_caught.value) == (INVALID_REQUEST, False)
    assert _cli_error_code(concept_caught.value) == (INVALID_REQUEST, False)
    assert _cli_error_code(route_caught.value) == _cli_error_code(
        ActionPolicyError("legacy"))
    assert _cli_error_code(concept_caught.value) == _cli_error_code(
        ContinuationRefusedError("legacy"))


def test_typed_miss_cli_carries_only_d16_adjuncts(mini_repo):
    """Refusal streams keep the complaint; only D16 lines are added."""
    _prepared_long_route(mini_repo, request_id="ai-request-typed")
    bundle = _bundle(mini_repo, "ai-request-typed")
    index_path = bundle / "attachments/slices/index.json"
    index_before = index_path.read_text(encoding="utf-8")
    base = ["--request-id", "ai-request-typed", "--start", "21", "--end",
            "30", "--kind", "example", "--reason",
            "worked examples follow the definition section"]
    route_proc = run_los(
        mini_repo, "ai-action-append-slices", *base,
        "--route-id", "route-demo-ghost",
        "--concept-id", "concept-expected-value")
    assert route_proc.returncode == 1
    assert route_proc.stdout == ""
    assert route_proc.stderr.splitlines() == [
        "los: INVALID_REQUEST: "
        "route route-demo-ghost is not part of this request's unit",
        "  did you mean: route-demo-long",
    ]
    concept_proc = run_los(
        mini_repo, "ai-action-append-slices", *base,
        "--route-id", "route-demo-long", "--concept-id", "concept-nope")
    assert concept_proc.returncode == 1
    assert concept_proc.stdout == ""
    assert concept_proc.stderr.splitlines() == [
        "los: INVALID_REQUEST: route route-demo-long continuation refused: "
        "unknown concept ids: ['concept-nope']",
        "  did you mean: concept-variance",
    ]
    assert index_path.read_text(encoding="utf-8") == index_before
    assert not (bundle / "attachments/slices/continuations").exists()
    request = AIActionService(mini_repo).repository.get_request(
        "ai-request-typed")
    assert request["status"] == "prepared"


def test_non_lookup_refusals_stay_untyped_and_siteless(mini_repo):
    """Policy/continuation negatives keep their exact legacy type."""
    app, _ = _prepared_long_route(mini_repo)
    request = app.repository.get_request(LONG_REQUEST)
    request["status"] = "delivery-ready"
    app.repository.update_request(request)
    with pytest.raises(ActionPolicyError) as policy_caught:
        _append(app)
    assert type(policy_caught.value) is ActionPolicyError
    assert not hasattr(policy_caught.value, "site")
    assert not hasattr(policy_caught.value, "suggestions")
    app, _ = _prepared_long_route(mini_repo, request_id="ai-request-neg2")
    with pytest.raises(ContinuationRefusedError) as gap_caught:
        app.append_slices(
            request_id="ai-request-neg2", route_id="route-demo-long",
            start=21, end=30, kind="example",
            concept_ids=["concept-expected-value"], reason="   ")
    assert type(gap_caught.value) is ContinuationRefusedError
    assert not hasattr(gap_caught.value, "site")
    assert not hasattr(gap_caught.value, "suggestions")


def test_handler_sites_only_the_two_lookup_misses(mini_repo, tmp_path,
                                                  monkeypatch):
    """The handler assigns its literal sites to typed misses alone."""
    import arch_audit_hook
    from arch_audit_hook import SITE_WITNESS_ENV

    import los
    from learning_os.app.handlers import load_all

    load_all()
    from learning_os.app import pipeline as pipeline_module

    _prepared_long_route(mini_repo, request_id="ai-request-sites")
    log = tmp_path / "audit.jsonl"
    witness = tmp_path / "sites.jsonl"
    witness.touch()
    arch_audit_hook.install(str(log))
    monkeypatch.setenv(SITE_WITNESS_ENV, str(witness))
    try:
        def attempt(*argv):
            args = los.build_parser().parse_args(
                ["ai-action-append-slices", *argv])
            return pipeline_module.run_cli(
                mini_repo, "ai-action.append-slices", args)

        base = ["--request-id", "ai-request-sites", "--start", "21",
                "--end", "30", "--kind", "example"]
        route_out = attempt(
            *base, "--route-id", "route-demo-ghost",
            "--concept-id", "concept-expected-value",
            "--reason", "worked examples follow the definition section")
        assert route_out.exit_code == 1
        concept_out = attempt(
            *base, "--route-id", "route-demo-long",
            "--concept-id", "concept-nope",
            "--reason", "worked examples follow the definition section")
        assert concept_out.exit_code == 1
        gap_out = attempt(
            *base, "--route-id", "route-demo-long",
            "--concept-id", "concept-expected-value", "--reason", "   ")
        assert gap_out.exit_code == 1
        request = AIActionService(mini_repo).repository.get_request(
            "ai-request-sites")
        request["status"] = "delivery-ready"
        AIActionService(mini_repo).repository.update_request(request)
        policy_out = attempt(
            *base, "--route-id", "route-demo-long",
            "--concept-id", "concept-expected-value",
            "--reason", "worked examples follow the definition section")
        assert policy_out.exit_code == 1
    finally:
        arch_audit_hook.uninstall()
    assert route_out.stderr.splitlines()[0] == (
        "los: INVALID_REQUEST: "
        "route route-demo-ghost is not part of this request's unit")
    lines = [json.loads(line)
             for line in witness.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    assert lines == [
        {"operation": "ai-action.append-slices", "kind": "failure",
         "site": "ai-action.append-slices.unknown-route",
         "class": "RouteNotFound", "exit_code": None},
        {"operation": "ai-action.append-slices", "kind": "failure",
         "site": "ai-action.append-slices.unknown-concept",
         "class": "ConceptNotFound", "exit_code": None},
        {"operation": "ai-action.append-slices", "kind": "failure",
         "site": None, "class": "ContinuationRefusedError",
         "exit_code": None},
        {"operation": "ai-action.append-slices", "kind": "failure",
         "site": None, "class": "ActionPolicyError", "exit_code": None},
    ]


def test_overnight_relative_paths_and_multi_file_absence_scopes():
    from learning_os.derive.material_synthesis import (
        MaterialSynthesisError,
        validate_synthesis_page_provenance,
    )
    inspected = {"route-demo": {
        "material://source-demo/a/book.pdf": {"kind": "pdf", "pages": [1, 2]},
        "material://source-demo/b/book.pdf": {"kind": "pdf", "pages": [3, 4]}}}
    record = {"route_assessments": [{"route_id": "route-demo", "review_status": "deep-reviewed",
        "evidence": [{"locator": "a/book.pdf, PDF pp. 1-2"}],
        "scope_of_absence": "a/book.pdf, PDF pp. 1-2; b/book.pdf, PDF pp. 3-4"}]}
    validate_synthesis_page_provenance(inspected, record)
    record["route_assessments"][0]["evidence"][0]["locator"] = "book.pdf, PDF p. 1"
    with pytest.raises(MaterialSynthesisError, match="exactly one"):
        validate_synthesis_page_provenance(inspected, record)
    record["route_assessments"][0]["evidence"][0]["locator"] = "b/book.pdf, PDF p. 1"
    with pytest.raises(MaterialSynthesisError, match="never inspected"):
        validate_synthesis_page_provenance(inspected, record)


def test_overnight_continuation_ignores_unrelated_note_but_checks_target(mini_repo):
    from learning_os.domain.ai_errors import DeliveryValidationError
    app, _ = _prepared_long_route(mini_repo)
    note = mini_repo / "knowledge/notes/mathematics/note-demo.md"
    note.write_text(note.read_text() + "Unrelated note edit.\n")
    _append(app)
    unit = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    unit.write_text(unit.read_text().replace("title:", "title: Changed ", 1))
    with pytest.raises(DeliveryValidationError, match="original artifact changed"):
        _append(app)


def test_overnight_compare_prepare_reuses_one_loaded_repo(mini_repo, monkeypatch):
    from learning_os.app.ai_actions import service as module
    original = module.load_repo
    calls = []
    def counted(root):
        calls.append(root)
        return original(root)
    monkeypatch.setattr(module, "load_repo", counted)
    _prepared_long_route(mini_repo)
    assert len(calls) == 1


def test_multi_file_route_missing_file_with_reading_cards_fails_closed_all_paths(
    mini_repo: Path, tmp_path: Path,
):
    """Finding 1: partial multi-file resolution must never trigger empty-memory bypass."""
    import datetime as dt
    import hashlib
    import uuid

    from learning_os.app._plan_gate import staged_synthesis_errors
    from learning_os.app.check import staged_shadow
    from learning_os.app.handlers import synthesis as synthesis_handler
    from learning_os.domain.ai_errors import DeliveryValidationError
    from learning_os.store.materials.reading_cards import Read, ReadingStore

    locator = "part-a.pdf; part-b.pdf"
    routes = [_route("route-demo-multi", locator)]
    _add_sliced_unit(mini_repo, routes, {"part-a.pdf": ["alpha line 1"], "part-b.pdf": ["beta line 1"]})
    pdf_a = mini_repo.parent / "materials/source-demo-book/part-a.pdf"
    pdf_b = mini_repo.parent / "materials/source-demo-book/part-b.pdf"

    # Prepare ai-actions requests while both files exist, then remove part-b.pdf
    # and clear bundle slices so resolve_route_material_files returns [] cleanly.
    app = AIActionService(mini_repo)
    reqs = {}
    for tag in ("zero", "partial"):
        r = app.prepare(
            action_id="unit.compare-materials",
            target_kind="unit",
            target_id="unit-demo-l01",
            provider="manual-bundle",
            request_id=f"ai-request-partial-multi-{tag}",
        )
        slices_idx = (
            mini_repo
            / "operations/ai-actions/requests"
            / r["id"]
            / "attachments/slices/index.json"
        )
        slices_idx.write_text("[]\n", encoding="utf-8")
        reqs[tag] = r
    pdf_b.unlink()
    repo = load_repo(mini_repo)
    assert resolve_route_material_files(repo, routes[0]) == []

    basis = _basis(mini_repo)
    checksum = basis["material_checksums"]["route-demo-multi"]
    base_dossier = {
        "schema_version": 1,
        "id": "material-synthesis-demo-l01",
        "type": "unit-material-synthesis",
        "unit_id": "unit-demo-l01",
        "status": "approved",
        "basis": {
            **basis,
            "ai_provenance": {
                "request_id": "ai-request-demo",
                "delivery_id": "ai-delivery-demo",
                "provider": "manual-bundle",
            },
        },
        "route_assessments": [{
            "route_id": "route-demo-multi",
            "source_id": "source-demo-book",
            "locator": locator,
            "review_status": "deep-reviewed",
            "concept_ids": ["concept-expected-value"],
            "contribution": "Derives expectation on part-a.",
            "assumptions": "Discrete outcomes.",
            "notation": "Standard notation.",
            "exercise_value": "Includes worked exercise.",
            "best_for": "Checking core expectation derivation.",
            "limitations": "Introductory only.",
            "scope_of_absence": f"{locator}, PDF p. 1",
            "evidence": [{"locator": "part-a.pdf p.1", "checksum": checksum}],
        }],
        "comparisons": [],
        "concept_groups": [
            {
                "concept_id": "concept-variance",
                "local_node_ids": ["knowledge-demo-outcomes"],
                "related_unit_ids": [],
                "bridge_note_ids": [],
                "narrative": "Outcomes feed variance.",
            },
            {
                "concept_id": "concept-expected-value",
                "local_node_ids": ["knowledge-demo-expectation"],
                "related_unit_ids": ["unit-demo-l01"],
                "bridge_note_ids": ["note-demo"],
                "narrative": "Expectation definition.",
            },
        ],
    }

    def _run_deliv(tag: str) -> str:
        tag_req = reqs[tag]
        deliv_id = f"ai-delivery-{tag}"
        deliv_dossier = copy.deepcopy(base_dossier)
        deliv_dossier["basis"]["ai_provenance"] = {
            "request_id": tag_req["id"],
            "delivery_id": deliv_id,
            "provider": "manual-bundle",
        }
        src = tmp_path / f"src-{tag}"
        (src / "artifacts").mkdir(parents=True)
        write_yaml(src / "artifacts/material-synthesis.yaml", deliv_dossier)
        write_yaml(src / "delivery.yaml", {
            "schema_version": 1,
            "id": deliv_id,
            "type": "ai-action-delivery",
            "request_id": tag_req["id"],
            "action_id": "unit.compare-materials",
            "status": "ready",
            "producer": {"provider": "manual", "adapter": "manual-bundle"},
            "approval": {"user_approved": True, "approved_at": "2026-10-01T09:05:00+00:00"},
            "operations": [{
                "capability": "unit.material-synthesis.publish",
                "target_id": "unit-demo-l01",
                "artifact_ref": "artifacts/material-synthesis.yaml",
            }],
            "preconditions": tag_req["preconditions"],
        })
        try:
            deliv = app.import_delivery(src)
            app.preview_delivery(deliv["id"])
            return "ok"
        except DeliveryValidationError as exc:
            return str(exc)

    # With ZERO reading memory on any candidate, legacy compatibility still passes.
    synthesis_handler._validate_publication_synthesis(mini_repo, "unit-demo-l01", base_dossier)
    with staged_shadow(mini_repo, {}) as shadow:
        assert staged_synthesis_errors(
            mini_repo, "module-demo", load_repo(mini_repo),
            shadow, load_repo(shadow), [("unit-demo-l01", base_dossier)],
        ) == []
    assert _run_deliv("zero") == "ok"

    # Adding reading cards on part-a.pdf (while part-b.pdf remains missing so
    # resolve_route_material_files returns []) MUST fail closed on ALL 3 paths!
    store = ReadingStore(mini_repo)
    sess = str(uuid.UUID("aaaaaaaa-1111-4111-8111-111111111111"))
    admission = store.admit(
        sess,
        [Read(
            digest=hashlib.sha256(pdf_a.read_bytes()).hexdigest(),
            material="source-demo-book/part-a.pdf",
            start=1,
            end=1,
            text_sha256="0" * 64,
        )],
        now=dt.datetime(2026, 10, 1, 9, 0, tzinfo=dt.UTC),
    )
    store.save(
        sess,
        admission.opened[0]["entry"],
        {
            "paraphrase": "Covers the expectation formula on page one cleanly.",
            "kinds": ["statement"],
            "pointers": [{"page": 1, "kind": "statement", "label": "main claim"}],
            "concepts": ["concept-expected-value"],
        },
        now=dt.datetime(2026, 10, 1, 9, 1, tzinfo=dt.UTC),
    )

    with pytest.raises(MaterialSynthesisError, match="partially resolved|unresolved"):
        synthesis_handler._validate_publication_synthesis(mini_repo, "unit-demo-l01", base_dossier)
    with staged_shadow(mini_repo, {}) as shadow:
        errs = staged_synthesis_errors(
            mini_repo, "module-demo", load_repo(mini_repo),
            shadow, load_repo(shadow), [("unit-demo-l01", base_dossier)],
        )
        assert errs and any("partially resolved" in err or "unresolved" in err for err in errs)
    deliv_err = _run_deliv("partial")
    assert "partially resolved" in deliv_err or "unresolved" in deliv_err


def test_cited_span_exceeding_max_refuses_explicitly(mini_repo, tmp_path):
    """#35: oversized page ranges refuse with MaterialSynthesisError instead of sampling."""
    import datetime as dt
    import hashlib
    import uuid

    from learning_os.derive.material_synthesis import _MAX_CITED_SPAN, resolve_route_provenance
    from learning_os.store.materials.reading_cards import Read, ReadingStore

    widest = _MAX_CITED_SPAN + 2
    _add_sliced_unit(
        mini_repo,
        [_route("route-demo-oversized", "part-a.pdf, PDF pp. 1-5")],
        {"part-a.pdf": ["page 1"]},
    )
    pdf_a = mini_repo.parent / "materials/source-demo-book/part-a.pdf"
    checksum = f"sha256:{hashlib.sha256(pdf_a.read_bytes()).hexdigest()}"
    inspected = {
        "route-demo-oversized": {
            "source-demo-book/part-a.pdf": {"kind": "pdf", "pages": [1]},
        }
    }
    synthesis = {
        "route_assessments": [
            {
                "route_id": "route-demo-oversized",
                "review_status": "deep-reviewed",
                "scope_of_absence": "part-a.pdf, PDF p. 1",
                "evidence": [
                    {
                        "locator": f"part-a.pdf, PDF pp. 1-{widest}",
                        "checksum": checksum,
                    }
                ],
            }
        ],
        "comparisons": [],
    }
    with pytest.raises(MaterialSynthesisError, match="exceeds maximum"):
        validate_synthesis_page_provenance(inspected, synthesis)

    store = ReadingStore(mini_repo)
    sess = str(uuid.UUID("bbbbbbbb-1111-4111-8111-111111111111"))
    admission = store.admit(
        sess,
        [Read(
            digest=hashlib.sha256(pdf_a.read_bytes()).hexdigest(),
            material="source-demo-book/part-a.pdf",
            start=1,
            end=widest,
            text_sha256="0" * 64,
        )],
        now=dt.datetime(2026, 10, 1, 9, 0, tzinfo=dt.UTC),
    )
    store.save(
        sess,
        admission.opened[0]["entry"],
        {
            "paraphrase": "Covers oversized span.",
            "kinds": ["statement"],
            "pointers": [{"page": 1, "kind": "statement", "label": "main claim"}],
            "concepts": ["concept-expected-value"],
        },
        now=dt.datetime(2026, 10, 1, 9, 1, tzinfo=dt.UTC),
    )
    repo = load_repo(mini_repo)
    with pytest.raises(MaterialSynthesisError, match="exceeds maximum"):
        resolve_route_provenance(repo, repo, "unit-demo-l01", ["route-demo-oversized"])


def test_continuation_tamper_and_interrupted_publication_are_refused(
    mini_repo: Path, tmp_path: Path,
):
    """D-6: continuation digests, admission enforcement, and interrupted publication."""
    from learning_os.domain.ai_errors import DeliveryValidationError

    app, req = _prepared_long_route(mini_repo, request_id="ai-request-d6-tamper")
    res = app.append_slices(
        request_id=req["id"],
        route_id="route-demo-long",
        start=21,
        end=25,
        kind="example",
        concept_ids=["concept-expected-value"],
        reason="worked examples follow the definition section",
    )
    bundle = _bundle(mini_repo, req["id"])
    loaded_req = app.repository.get_request(req["id"])

    # 1. Tampering with continuation slice markdown must fail request bundle verification.
    slice_path = bundle / res["bundle_path"]
    saved_slice = slice_path.read_bytes()
    slice_path.write_bytes(saved_slice + b"\nforged page text\n")
    with pytest.raises(DeliveryValidationError, match="continuation|checksum|slice"):
        app._verify_request_bundle(loaded_req)
    slice_path.write_bytes(saved_slice)

    # 2. Tampering with index.json continuation row (e.g. inflating inspected pages)
    # must fail both bundle verification and synthesis delivery admission.
    index_path = bundle / "attachments/slices/index.json"
    saved_index = index_path.read_bytes()
    tampered_index = json.loads(saved_index)
    tampered_index[-1]["parts"][0]["pages"] = list(range(1, 31))
    index_path.write_text(json.dumps(tampered_index, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(DeliveryValidationError, match="continuation|checksum|index"):
        app._verify_request_bundle(loaded_req)

    basis = _basis(mini_repo)
    checksum = basis["material_checksums"]["route-demo-long"]
    dossier = {
        "schema_version": 1,
        "id": "material-synthesis-demo-l01",
        "type": "unit-material-synthesis",
        "unit_id": "unit-demo-l01",
        "status": "approved",
        "basis": {
            **basis,
            "ai_provenance": {
                "request_id": req["id"],
                "delivery_id": "ai-delivery-d6",
                "provider": "manual-bundle",
            },
        },
        "route_assessments": [{
            "route_id": "route-demo-long",
            "source_id": "source-demo-book",
            "locator": "long.pdf",
            "review_status": "deep-reviewed",
            "concept_ids": ["concept-expected-value"],
            "contribution": "Derives expectation.",
            "assumptions": "Discrete.",
            "notation": "Standard.",
            "exercise_value": "Worked example.",
            "best_for": "Expectation.",
            "limitations": "Intro only.",
            "scope_of_absence": "long.pdf, PDF pp. 1-25",
            "evidence": [{"locator": "long.pdf, PDF p. 22", "checksum": checksum}],
        }],
        "comparisons": [],
        "concept_groups": [
            {
                "concept_id": "concept-variance",
                "local_node_ids": ["knowledge-demo-outcomes"],
                "related_unit_ids": [],
                "bridge_note_ids": [],
                "narrative": "Outcomes.",
            },
            {
                "concept_id": "concept-expected-value",
                "local_node_ids": ["knowledge-demo-expectation"],
                "related_unit_ids": ["unit-demo-l01"],
                "bridge_note_ids": ["note-demo"],
                "narrative": "Expectation.",
            },
        ],
    }
    src = tmp_path / "d6-delivery"
    (src / "artifacts").mkdir(parents=True)
    write_yaml(src / "artifacts/material-synthesis.yaml", dossier)
    write_yaml(src / "delivery.yaml", {
        "schema_version": 1,
        "id": "ai-delivery-d6",
        "type": "ai-action-delivery",
        "request_id": req["id"],
        "action_id": "unit.compare-materials",
        "status": "ready",
        "producer": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {"user_approved": True, "approved_at": "2026-10-01T09:05:00+00:00"},
        "operations": [{
            "capability": "unit.material-synthesis.publish",
            "target_id": "unit-demo-l01",
            "artifact_ref": "artifacts/material-synthesis.yaml",
        }],
        "preconditions": loaded_req["preconditions"],
    })
    with pytest.raises(DeliveryValidationError, match="continuation|checksum|index"):
        app.import_delivery(src)

    # 3. Interrupted continuation publication (pass 2 written to index.json,
    # omitted from request.yaml reading_passes) must refuse admission at delivery import.
    index_path.write_bytes(saved_index)
    stale_req = copy.deepcopy(loaded_req)
    stale_req.pop("reading_passes", None)
    stale_req.pop("continuation_locks", None)
    app.repository.update_request(stale_req)
    with pytest.raises(DeliveryValidationError, match="continuation|unrecorded"):
        app.import_delivery(src)


@pytest.mark.parametrize(
    ("locator", "expected"),
    [
        (
            "unser skript.pdf Kapitel 1, printed p. 1 (PDF p. 11)–printed p. 6 (PDF p. 16); "
            "§1.1 printed p. 2 (PDF p. 12)",
            [(11, 16)],
        ),
        ("Ch 2, PDF pp. 54-58; Ch 3, pp. 101-103,120-122,128-132", [(54, 58), (101, 103), (120, 122), (128, 132)]),
        ("Fluent Python 2e, PDF pp. 194-198, 203-205, 887-889, 414-416, 418", [(194, 198), (203, 205), (887, 889), (414, 416), (418, 418)]),
        ("Leuphana.pdf, PDF pp. 6-7,9-10, Aufgaben 1.3.1-1.3.2", [(6, 7), (9, 10)]),
    ],
)
def test_locator_page_ranges_supports_printed_pairs_and_comma_lists(locator, expected):
    assert parse_locator_page_ranges(locator) == expected


@pytest.mark.full_repo
def test_real_repo_22_improved_routes_and_other_routes_unchanged(real_repo):
    from learning_os.domain.material_refs import unit_routes

    expected_22 = {
        "route-an-ch01-analysisskript": [(11, 16)],
        "route-an-ch02-analysisskript": [(17, 50)],
        "route-an-ch03-analysisskript": [(51, 89)],
        "route-an-ch04-analysisskript": [(90, 107)],
        "route-an-ch05-analysisskript": [(108, 146)],
        "route-an-ch06-analysisskript": [(147, 200)],
        "route-an-ch07-analysisskript": [(201, 235)],
        "route-8de21f881a829cb3dec1d55d": [(54, 58), (101, 103), (120, 122), (128, 132)],
        "route-fa2f72cfc8de281124afb34d": [(83, 89), (101, 106), (111, 112)],
        "route-64aa48498fe151c8b1c69305": [(4, 7), (12, 17)],
        "route-sad-l06-covariance": [(1, 4), (9, 9)],
        "route-e5bf24802d93851f78b83c03": [(6, 7), (9, 10)],
        "route-python-classes-inheritance-fp-1": [(394, 399), (412, 414), (419, 420), (518, 529), (540, 543)],
        "route-python-dataclasses-properties-fp-1": [(194, 198), (203, 205), (209, 216), (220, 221), (887, 889), (414, 416), (418, 418)],
        "route-python-decorators-registration-fp-1": [(334, 338), (347, 350), (359, 362)],
        "route-python-everyday-data-fp-1": [(55, 67), (77, 80), (86, 88), (108, 110), (113, 124), (131, 140)],
        "route-python-functions-scope-fp-1": [(262, 279), (338, 340), (342, 343), (345, 347)],
        "route-python-interfaces-dispatch-fp-1": [(462, 470), (472, 488), (496, 506), (354, 358)],
        "route-python-iterators-with-fp-1": [(624, 645), (649, 660), (662, 668), (688, 698)],
        "route-python-names-mutation-fp-1": [(232, 248), (80, 85)],
        "route-python-special-methods-fp-1": [(33, 46), (404, 407), (900, 902)],
        "route-python-type-hints-fp-1": [(284, 326), (571, 574)],
    }
    by_id: dict[str, str] = {}
    for uid, u in real_repo.units.items():
        sm = real_repo.module_source_maps.get(u.module_id)
        if not sm:
            continue
        for route in unit_routes(sm, u.module_id, uid):
            by_id[route["id"]] = route.get("locator") or ""
    assert set(expected_22) <= set(by_id)
    for rid, want in expected_22.items():
        assert parse_locator_page_ranges(by_id[rid]) == want, rid


def test_place_tool_call_matches_material_pages_evidence(mini_repo: Path):
    import hashlib

    import build_material_search_index as builder
    import material_text
    import materials_manifest
    from scenario_fixtures import FIXED_DAY

    from learning_os.adapters.obsidian_chat_evidence import ManagedReadCollector
    from learning_os.adapters.research_executor import (
        ResearchExecutor,
        parse_material_span_request,
        result_corresponds,
    )
    from learning_os.adapters.research_tool_server import (
        render_evidence_v1,
    )
    from learning_os.domain.material_inventory import render_manifest

    add_curriculum(mini_repo)
    mat_root = mini_repo.parent / "materials"
    rel = "source-demo-book/book.pdf"
    pdf = mat_root / rel
    write_minimal_pdf(pdf, ["Place handle evidence page one.", "Second page."])
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()

    manifest = materials_manifest.build(mat_root)
    manifest["captured"] = FIXED_DAY
    manifest_path = mini_repo / "records/materials-manifest.yaml"
    manifest_path.write_text(render_manifest(manifest), encoding="utf-8")
    assert material_text.main([
        "--cache-dir", str(mini_repo / "generated/.text-cache"),
        "--manifest", str(manifest_path),
        "--materials-root", str(mat_root),
    ]) == 0
    builder.build_index_generation(mini_repo)

    executor = ResearchExecutor(mini_repo)
    by_material = executor.execute({"material": rel, "pages": "pdf p. 1"})
    by_place = executor.execute({"place": f"{sha[:12]}:1"})
    assert by_material.result is not None
    assert by_place.result is not None
    assert by_place.result["material"] == by_material.result["material"]
    assert by_place.result["spans"] == by_material.result["spans"]

    for args, outcome in (
        ({"material": rel, "pages": "pdf p. 1"}, by_material),
        ({"place": f"{sha[:12]}:1"}, by_place),
    ):
        assert result_corresponds(outcome.result, parse_material_span_request(args))
        env, is_err = render_evidence_v1(outcome)
        assert not is_err
        collector = ManagedReadCollector()
        collector.observe("turn.started", {})
        collector.observe("item.started", {
            "type": "mcp_tool_call",
            "id": "call-1",
            "server": "learningos_research",
            "tool": "material_span",
            "arguments": args,
            "result": None,
            "error": None,
            "status": "in_progress",
        })
        collector.observe("item.completed", {
            "type": "mcp_tool_call",
            "id": "call-1",
            "server": "learningos_research",
            "tool": "material_span",
            "arguments": args,
            "status": "completed",
            "error": None,
            "result": {
                "content": [{"type": "text", "text": json.dumps(env)}],
                "structured_content": None,
            },
        })
        snap = collector.snapshot()
        assert snap.reliable
        assert snap.pages == frozenset({(f"sha256:{sha}", 1)})
