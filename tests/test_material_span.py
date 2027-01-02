"""Bounded source spans report observed bytes and explicit unavailability."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest
import yaml
from gateway_helpers import run_v2_capability
from repo_builders import (
    _add_material_overview,
    add_curriculum,
    run_los,
    write_minimal_pdf,
    write_yaml,
)

from learning_os.domain.material_refs import unit_routes
from learning_os.store.contracts.json_schema import validate_contract
from learning_os.store.loader import load_repo
from learning_os.store.materials.page_text import PageText
from learning_os.store.materials.slices import SliceResolutionError, _read_pdf_part

SPAN_FLAGS = [
    pytest.param((), id="full"),
    pytest.param(("--compact",), id="compact"),
]

# The real books lie beside the repository on Aram's Mac and are never uploaded.
needs_books = pytest.mark.skipif(
    not (Path(__file__).resolve().parent.parent.parent / "materials").is_dir(),
    reason="the real books are not on this machine",
)


def _route(root: Path) -> str:
    repo = load_repo(root)
    routes = unit_routes(repo.module_source_maps["module-demo"],
                         "module-demo", "unit-demo-l01")
    assert len(routes) == 1
    return routes[0]["id"]


def test_local_span_is_observed_and_extraction_is_on_demand(mini_repo: Path):
    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(source_path, sources)
    material = mini_repo.parent / "materials/demo/lecture-01.pdf"
    write_minimal_pdf(material, ["A worked expected value example"])
    route_id = _route(mini_repo)
    brief = run_los(mini_repo, "material-span", "unit-demo-l01", route_id)
    assert brief.returncode == 0, brief.stderr
    data = json.loads(brief.stdout)
    assert data["availability"] == "local-observed"
    assert data["spans"][0]["file_sha256"].startswith("sha256:")
    assert data["spans"][0]["extraction"] == "not-requested"
    assert "excerpt" not in data["spans"][0]
    expanded = run_los(mini_repo, "material-span", "unit-demo-l01",
                       route_id, "--extract")
    assert expanded.returncode == 0, expanded.stderr
    span = json.loads(expanded.stdout)["spans"][0]
    assert span["extraction"] == "complete"
    assert "worked expected value" in span["excerpt"]
    assert span["file_sha256"] == data["spans"][0]["file_sha256"]


def _thirty_page_deck(root: Path) -> str:
    """A 30-page local deck whose relevant section sits on page 25."""
    add_curriculum(root)
    _add_material_overview(root)
    source_path = root / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(source_path, sources)
    material = root.parent / "materials/demo/lecture-01.pdf"
    texts = [f"filler page {n}" for n in range(1, 31)]
    texts[24] = "TARGET-25 expectation example"
    write_minimal_pdf(material, texts)
    return _route(root)


def test_pages_flag_reads_past_the_default_twenty_page_bound(mini_repo: Path):
    route_id = _thirty_page_deck(mini_repo)
    bounded = run_los(mini_repo, "material-span", "unit-demo-l01",
                      route_id, "--extract")
    assert bounded.returncode == 0, bounded.stderr
    default_span = json.loads(bounded.stdout)["spans"][0]
    assert default_span["extraction"] == "truncated"
    assert default_span["pages"] == list(range(1, 21))
    assert "TARGET-25" not in default_span["excerpt"]
    assert "requested_pages" not in default_span
    explicit = run_los(mini_repo, "material-span", "unit-demo-l01",
                       route_id, "--extract", "--pages", "pdf pp. 21-26")
    assert explicit.returncode == 0, explicit.stderr
    span = json.loads(explicit.stdout)["spans"][0]
    assert span["extraction"] == "complete"
    assert span["pages"] == list(range(21, 27))
    assert span["page_total"] == 30
    assert "TARGET-25" in span["excerpt"]
    # The binding fields are identical to the default span's: same bytes,
    # same recorded digest, same canonical binding block.
    assert span["file_sha256"] == default_span["file_sha256"]
    assert span["binding"] == default_span["binding"]


def test_a_path_with_its_page_opens_that_page(mini_repo: Path):
    _thirty_page_deck(mini_repo)
    by_path = run_los(mini_repo, "material-span", "demo/lecture-01.pdf:25")
    by_option = run_los(mini_repo, "material-span", "--material", "demo/lecture-01.pdf",
                        "--pages", "pdf p. 25", "--extract")
    assert by_path.returncode == 0, by_path.stderr
    assert by_path.stdout == by_option.stdout
    span = json.loads(by_path.stdout)["spans"][0]
    assert span["pages"] == [25] and "TARGET-25" in span["excerpt"]
    several = json.loads(run_los(mini_repo, "material-span", "demo/lecture-01.pdf:24-26").stdout)
    assert several["spans"][0]["pages"] == [24, 25, 26]


def test_pages_flag_keeps_the_cap_and_the_out_of_range_refusal(mini_repo: Path):
    route_id = _thirty_page_deck(mini_repo)
    capped = run_los(mini_repo, "material-span", "unit-demo-l01",
                     route_id, "--extract", "--pages", "pp. 1-25")
    assert capped.returncode == 0, capped.stderr
    span = json.loads(capped.stdout)["spans"][0]
    assert span["extraction"] == "range-truncated"
    assert span["pages"] == list(range(1, 21))
    assert span["pages_unselected"] == 5
    assert "20-page ceiling" in json.loads(capped.stdout)["next_action"]
    beyond = run_los(mini_repo, "material-span", "unit-demo-l01",
                     route_id, "--extract", "--pages", "pp. 31-40")
    assert beyond.returncode == 0, beyond.stderr
    span = json.loads(beyond.stdout)["spans"][0]
    assert span["extraction"] == "unreadable"
    assert "outside this 30-page file" in span["reason"]


def test_pages_flag_refuses_blank_and_unparseable_values(mini_repo: Path):
    route_id = _thirty_page_deck(mini_repo)
    for value in ("", "21-26", "pdf p. 1, foo", "pdf p. 1,"):
        refused = run_los(mini_repo, "material-span", "unit-demo-l01",
                          route_id, "--extract", "--pages", value)
        assert refused.returncode == 2, refused.stdout
        assert "--pages" in refused.stderr


def test_pages_flag_parses_comma_separated_pages_instead_of_dropping_tail(mini_repo: Path):
    route_id = _thirty_page_deck(mini_repo)
    multi = run_los(mini_repo, "material-span", "unit-demo-l01",
                    route_id, "--extract", "--pages", "pdf p. 1,4")
    assert multi.returncode == 0, multi.stderr
    span = json.loads(multi.stdout)["spans"][0]
    assert span["pages"] == [1, 4]
    assert "--- PDF p.1 ---" in span["excerpt"]
    assert "--- PDF p.4 ---" in span["excerpt"]
    assert "--- PDF p.2 ---" not in span["excerpt"] and "--- PDF p.3 ---" not in span["excerpt"]
    assert span["requested_pages"] == {"ranges": [[1, 1], [4, 4]], "count": 2}


def test_pages_digest_recheck_still_refuses_changed_bytes(mini_repo, monkeypatch):
    """A file swapped mid-call is refused on the --pages path too (in process:
    the re-check compares the entry digest against a fresh hash of the bytes)."""
    import argparse

    import learning_os.app.handlers.materials as materials_handler
    from learning_os.app.pipeline import run_cli

    route_id = _thirty_page_deck(mini_repo)
    real_sha256_file = materials_handler.sha256_file
    calls = {"n": 0}

    def flaky(path):
        calls["n"] += 1
        if calls["n"] >= 2:
            return "sha256:" + "ff" * 32
        return real_sha256_file(path)

    monkeypatch.setattr(materials_handler, "sha256_file", flaky)
    outcome = run_cli(mini_repo, "material.span", argparse.Namespace(
        root=str(mini_repo), unit_id="unit-demo-l01", route_id=route_id,
        stage_id=None, resource_index=None, extract=True,
        pages="pdf pp. 21-26", expected_snapshot=None))
    assert outcome.exit_code == 0, outcome.stderr
    span = json.loads(outcome.stdout)["spans"][0]
    assert span["extraction"] == "unreadable"
    assert "file changed during inspection" in span["reason"]


def test_pinned_route_never_returns_text_from_a_file_swapped_and_restored(mini_repo, monkeypatch):
    import argparse
    import hashlib

    from learning_os.app.handlers import materials
    from learning_os.app.pipeline import run_cli

    route_id = _thirty_page_deck(mini_repo)
    path = mini_repo.parent / "materials/demo/lecture-01.pdf"
    original = path.read_bytes()
    pinned = "sha256:" + hashlib.sha256(original).hexdigest()
    read_part = materials._read_part

    def swapped(*args, **kwargs):
        write_minimal_pdf(path, ["different bytes"])
        try:
            return read_part(*args, **kwargs)
        finally:
            path.write_bytes(original)

    monkeypatch.setattr(materials, "_read_part", swapped)
    result = run_cli(mini_repo, "material.span", argparse.Namespace(
        root=str(mini_repo), unit_id="unit-demo-l01", route_id=route_id, extract=True,
        pages="pdf p. 1", file_sha256=pinned, compact=True,
    ))
    assert result.exit_code == 3 and result.stdout == ""
    assert "changed since the reference was made" in result.stderr


@pytest.mark.parametrize("flags", SPAN_FLAGS)
def test_markdown_span_reports_physical_lines_of_displayed_excerpt(mini_repo: Path, flags):
    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(source_path, sources)
    map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    source_map["sources"][0]["unit_routes"][0]["locator"] = "lecture-01.md"
    write_yaml(map_path, source_map)
    material = mini_repo.parent / "materials/demo/lecture-01.md"
    material.parent.mkdir(parents=True, exist_ok=True)
    material.write_text("# Section 1\n\nFirst point\nSecond point\n", encoding="utf-8")

    result = run_los(mini_repo, "material-span", "unit-demo-l01", _route(mini_repo),
                     "--extract", *flags)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    _validate_span(data, compact=bool(flags))
    span = data["spans"][0]
    if flags:
        assert span["material"] == "demo/lecture-01.md"
    assert span["inspected_range_unit"] == "line"
    assert span["inspected_range"] == {"start": 1, "end": 4}


def test_remote_span_is_never_fetched_implicitly(mini_repo: Path):
    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0].pop("material", None)
    sources["sources"][0]["url"] = "https://example.invalid/book"
    write_yaml(source_path, sources)
    result = run_los(mini_repo, "material-span", "unit-demo-l01",
                     _route(mini_repo), "--extract")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["availability"] == "remote-unobserved"
    assert data["spans"] == []
    assert data["url"] == "https://example.invalid/book"
    assert "Open the URL explicitly" in data["next_action"]
    assert "register an authorized local copy" in data["next_action"]
    assert "make inventory" in data["next_action"]
    assert f"material-span unit-demo-l01 {_route(mini_repo)} --extract" in data["next_action"]


def test_out_of_range_pdf_locator_names_the_actual_problem(tmp_path: Path):
    material = tmp_path / "one-page.pdf"
    write_minimal_pdf(material, ["One page only"])
    with pytest.raises(SliceResolutionError, match="outside this 1-page file"):
        _read_pdf_part("route-one", "material://demo/one-page.pdf", material, "PDF pp. 8-9")


def _placement_setup(root: Path) -> str:
    add_curriculum(root)
    _add_material_overview(root)
    source_path = root / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(source_path, sources)
    source_map_path = root / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(source_map_path.read_text(encoding="utf-8"))
    route_id = _route(root)
    source_map["sources"][0]["unit_routes"][0].update(
        id=route_id, locator="All exercise sheets, topic matched")
    write_yaml(source_map_path, source_map)
    study_path = root / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    study_map = yaml.safe_load(study_path.read_text(encoding="utf-8"))
    study_map["stages"][0]["resources"] = [
        {"route_id": route_id, "source_id": "source-demo-book", "kind": "read",
         "label": name, "vault_path": f"material://demo/{name}.pdf",
         "locator": f"{name}.pdf, PDF p. 2"}
        for name in ("first", "second")]
    write_yaml(study_path, study_map)
    for name in ("first", "second"):
        write_minimal_pdf(root.parent / f"materials/demo/{name}.pdf",
                          [f"{name} outside the selected span", f"{name} exact exercise"])
    return route_id


def test_stage_span_reads_the_exact_placement_and_not_its_broad_parent(mini_repo):
    route_id = _placement_setup(mini_repo)
    before = {path: path.read_bytes() for path in mini_repo.rglob("*") if path.is_file()}
    parent = run_los(mini_repo, "material-span", "unit-demo-l01", route_id, "--extract")
    assert json.loads(parent.stdout)["availability"] == "unavailable"
    for index, name in enumerate(("first", "second")):
        result = run_los(mini_repo, "material-span", "unit-demo-l01", route_id,
                         "--stage", "stage-demo", "--resource-index", str(index), "--extract")
        assert result.returncode == 0, result.stderr + result.stdout
        data = json.loads(result.stdout)
        assert data["availability"] == "local-observed"
        assert data["route_id"] == route_id
        assert data["locator"] == f"{name}.pdf, PDF p. 2"
        span, = data["spans"]
        assert span["material_uri"] == f"material://demo/{name}.pdf"
        assert span["pages"] == [2]
        assert f"{name} exact exercise" in span["excerpt"]
        assert "outside the selected span" not in span["excerpt"]
    assert before == {path: path.read_bytes() for path in mini_repo.rglob("*") if path.is_file()}


@pytest.mark.parametrize("flags", [
    ["--stage", "stage-demo"], ["--resource-index", "0"],
    ["--stage", "stage-ghost", "--resource-index", "0"],
    ["--stage", "stage-demo", "--resource-index", "-1"],
    ["--stage", "stage-demo", "--resource-index", "2"],
])
def test_stage_span_refuses_incomplete_or_wrong_placement_identity(mini_repo, flags):
    route_id = _placement_setup(mini_repo)
    result = run_los(mini_repo, "material-span", "unit-demo-l01", route_id, *flags, "--extract")
    assert result.returncode == 2
    assert "Traceback" not in result.stderr
    assert "los: error: unrecognized arguments" not in result.stderr


def test_stage_span_refuses_a_resource_bound_to_another_route(mini_repo):
    route_id = _placement_setup(mini_repo)
    study_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    study_map = yaml.safe_load(study_path.read_text(encoding="utf-8"))
    study_map["stages"][0]["resources"][0]["route_id"] = "route-" + "f" * 24
    write_yaml(study_path, study_map)
    result = run_los(mini_repo, "material-span", "unit-demo-l01", route_id,
                     "--stage", "stage-demo", "--resource-index", "0", "--extract")
    assert result.returncode == 2
    assert "placement" in result.stderr


def test_stage_span_supports_compact_references_and_refuses_a_stale_snapshot(mini_repo):
    route_id = _placement_setup(mini_repo)
    study_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    study_map = yaml.safe_load(study_path.read_text(encoding="utf-8"))
    resource = study_map["stages"][0]["resources"][0]
    resource.pop("source_id")
    resource.pop("route_id")
    resource["material_ref"] = {"route_id": route_id, "inherit": ["source_id"]}
    write_yaml(study_path, study_map)
    args = ("material-span", "unit-demo-l01", route_id, "--stage", "stage-demo",
            "--resource-index", "0", "--extract")
    result = run_los(mini_repo, *args)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["spans"][0]["material_uri"] == "material://demo/first.pdf"
    resource["locator"] = "first.pdf, PDF p. 1"
    write_yaml(study_path, study_map)
    stale = run_los(mini_repo, *args, "--expected-snapshot", data["snapshot_id"])
    assert stale.returncode == 3


def test_stage_span_refuses_a_source_mismatch(mini_repo):
    route_id = _placement_setup(mini_repo)
    study_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    study_map = yaml.safe_load(study_path.read_text(encoding="utf-8"))
    study_map["stages"][0]["resources"][0]["source_id"] = "source-other"
    write_yaml(study_path, study_map)
    result = run_los(mini_repo, "material-span", "unit-demo-l01", route_id,
                     "--stage", "stage-demo", "--resource-index", "0", "--extract")
    assert result.returncode == 2
    assert "placement source" in result.stderr


def _placement_parts(root: Path):
    """Direct-call fixtures for ``_placement_route`` sibling tests."""
    from learning_os.app.context import OpContext

    repo = load_repo(root)
    unit = repo.units["unit-demo-l01"]
    source_map = repo.module_source_maps[unit.module_id]
    routes = unit_routes(source_map, unit.module_id, unit.id)
    assert len(routes) == 1
    ctx = OpContext(root=root, operation="material.span",
                    channel="cli", invocation="query", gateway=None)
    return ctx, repo, unit, source_map, routes, routes[0]


def test_zero_matching_stage_is_a_typed_notfound(mini_repo):
    """SPEC (cq) 3: only the zero-stage branch is typed."""
    from learning_os.app.handlers._shared import map_for_unit as _map_for_unit
    from learning_os.app.handlers.materials import _placement_route
    from learning_os.domain import suggest as suggest_mod
    from learning_os.domain.failures import NotFound

    _placement_setup(mini_repo)
    ctx, repo, unit, source_map, routes, route = _placement_parts(mini_repo)
    study_map = _map_for_unit(repo, unit.id)
    expected_ids = [row["id"] for row in study_map.data.get("stages", [])
                    if isinstance(row, dict) and row.get("id")]
    assert expected_ids == ["stage-demo"]
    with pytest.raises(NotFound) as caught:
        _placement_route(ctx, repo, unit, source_map, routes, route,
                         {"stage_id": "stage-ghost", "resource_index": 0})
    exc = caught.value
    assert type(exc) is NotFound
    assert str(exc) == "placement is missing or ambiguous in this unit"
    assert exc.site == "material.span.unknown-placement"
    assert exc.reason == "NOT_FOUND"
    assert exc.suggestions == suggest_mod.suggestions(
        "stage-ghost", expected_ids)
    assert exc.suggestions == ["stage-demo"]
    assert exc.gateway_message is None
    assert exc.exit_code is None


@pytest.mark.parametrize("mutate", ["duplicate-stage", "negative-index",
                                    "index-past-end"])
def test_duplicate_stage_and_bad_index_stay_untyped(mini_repo, mutate):
    """SPEC (cq) 3: the sibling branches keep the plain refusal."""
    from learning_os.app.handlers._shared import map_for_unit as _map_for_unit
    from learning_os.app.handlers.materials import _placement_route
    from learning_os.domain.failures import WriteRefused

    _placement_setup(mini_repo)
    ctx, repo, unit, source_map, routes, route = _placement_parts(mini_repo)
    if mutate == "duplicate-stage":
        study_map = _map_for_unit(repo, unit.id)
        study_map.data["stages"].append(
            copy.deepcopy(study_map.data["stages"][0]))
        request = {"stage_id": "stage-demo", "resource_index": 0}
    elif mutate == "negative-index":
        request = {"stage_id": "stage-demo", "resource_index": -1}
    else:
        request = {"stage_id": "stage-demo", "resource_index": 99}
    with pytest.raises(WriteRefused) as caught:
        _placement_route(ctx, repo, unit, source_map, routes, route, request)
    exc = caught.value
    assert type(exc) is WriteRefused
    assert str(exc) == "placement is missing or ambiguous in this unit"
    assert exc.site == "material.span.unknown-placement"
    assert exc.reason is None
    assert not hasattr(exc, "suggestions")


def test_foreign_placement_and_source_mismatch_stay_distinct(mini_repo):
    """SPEC (cq) 3: the later sibling guards keep site and message."""
    from learning_os.app.handlers.materials import _placement_route
    from learning_os.domain.failures import WriteRefused

    _placement_setup(mini_repo)
    study_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    study_map = yaml.safe_load(study_path.read_text(encoding="utf-8"))
    study_map["stages"][0]["resources"][0]["route_id"] = "route-" + "f" * 24
    write_yaml(study_path, study_map)
    ctx, repo, unit, source_map, routes, route = _placement_parts(mini_repo)
    with pytest.raises(WriteRefused) as caught:
        _placement_route(ctx, repo, unit, source_map, routes, route,
                         {"stage_id": "stage-demo", "resource_index": 0})
    exc = caught.value
    assert type(exc) is WriteRefused
    assert str(exc) == "placement is missing or does not belong to this route"
    assert exc.site == "material.span.placement-foreign"

    study_map["stages"][0]["resources"][0]["route_id"] = route["id"]
    study_map["stages"][0]["resources"][0]["source_id"] = "source-other"
    write_yaml(study_path, study_map)
    ctx, repo, unit, source_map, routes, route = _placement_parts(mini_repo)
    with pytest.raises(WriteRefused) as caught:
        _placement_route(ctx, repo, unit, source_map, routes, route,
                         {"stage_id": "stage-demo", "resource_index": 0})
    exc = caught.value
    assert type(exc) is WriteRefused
    assert str(exc) == "placement source does not match its route"
    assert exc.site == "material.span.placement-source-mismatch"


def test_zero_stage_cli_refusal_keeps_the_legacy_line_and_writes_nothing(mini_repo):
    """SPEC (cq) 3: the typed miss renders the legacy line; no write."""
    route_id = _placement_setup(mini_repo)
    before = {path: path.read_bytes() for path in mini_repo.rglob("*") if path.is_file()}
    result = run_los(mini_repo, "material-span", "unit-demo-l01", route_id,
                     "--stage", "stage-ghost", "--resource-index", "0")
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == (
        "los: INVALID_REQUEST: placement is missing or ambiguous in this unit\n"
        "  did you mean: stage-demo\n")
    typed = run_los(mini_repo, "material-span", "unit-demo-l01", route_id,
                    "--stage", "stage-ghost", "--resource-index", "0", "--json")
    assert typed.returncode == 2
    assert typed.stdout == ""
    error = json.loads(typed.stderr)["error"]
    assert error["code"] == "INVALID_REQUEST"
    assert error["message"] == "placement is missing or ambiguous in this unit"
    assert error["retryable"] is False
    assert error["details"] == {"reason": "NOT_FOUND",
                                "suggestions": ["stage-demo"]}
    assert before == {path: path.read_bytes() for path in mini_repo.rglob("*") if path.is_file()}


def test_span_binding_round_trips_through_prepare(mini_repo: Path, tmp_path: Path):
    """F8: each span carries a ready binding the draft accepts unchanged."""
    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(source_path, sources)
    material = mini_repo.parent / "materials/demo/lecture-01.pdf"
    write_minimal_pdf(material, ["A worked expected value example"])
    route_id = _route(mini_repo)
    brief = run_los(mini_repo, "material-span", "unit-demo-l01", route_id)
    assert brief.returncode == 0, brief.stderr
    data = json.loads(brief.stdout)
    span, = data["spans"]
    binding = span["binding"]
    assert set(binding) == {"resolution", "source_id", "material",
                            "recorded_source_digest", "live_source_digest"}
    assert binding["resolution"] == "resolved"
    assert binding["source_id"] == data["source_id"]
    assert binding["material"] == "demo/lecture-01.pdf"
    assert binding["recorded_source_digest"] == binding["live_source_digest"]
    assert binding["live_source_digest"] == span["file_sha256"].removeprefix("sha256:")
    note_id = "note-analysis-span-roundtrip"
    drafts = {"notes": [{
        "id": note_id, "title": "Span round trip",
        "path": f"knowledge/notes/mathematics/{note_id}.md",
        "binding": {**binding, "inspected_range": {"start": 1, "end": 1}},
        "body": "Analysis of the spanned page.\n",
    }]}
    drafts_file = tmp_path / "drafts-span.json"
    drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
    out = tmp_path / "staging-span"
    prepared = run_los(mini_repo, "note-analysis-prepare",
                       "--drafts", str(drafts_file), "--out", str(out))
    assert prepared.returncode == 0, prepared.stderr
    envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
    submitted = run_v2_capability(mini_repo, envelope)
    assert submitted.returncode == 0, submitted.stdout + submitted.stderr
    stored = load_repo(mini_repo).notes[note_id].meta["material_analysis"]
    assert stored["material"] == "demo/lecture-01.pdf"
    assert stored["recorded_source_digest"] == binding["recorded_source_digest"]


def test_cut_off_pdf_extract_points_at_material_search(mini_repo: Path):
    route_id = _thirty_page_deck(mini_repo)
    result = run_los(mini_repo, "material-span", "unit-demo-l01",
                     route_id, "--extract")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["spans"][0]["extraction"] == "truncated"
    hint = data["next_action"]
    assert hint is not None
    assert "This excerpt is cut off" in hint
    assert "6000 chars" in hint and "20 pages" in hint
    assert 'material-search --unit unit-demo-l01 "terms"' in hint
    assert f"material-span unit-demo-l01 {route_id}" in hint
    assert "UNIT_ID" not in hint


def test_located_pages_extract_carries_no_hint(mini_repo: Path):
    route_id = _thirty_page_deck(mini_repo)
    result = run_los(mini_repo, "material-span", "unit-demo-l01",
                     route_id, "--extract", "--pages", "pdf pp. 21-26")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["spans"][0]["extraction"] == "complete"
    assert data["next_action"] is None


def test_short_pdf_extract_carries_no_hint(mini_repo: Path):
    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(source_path, sources)
    material = mini_repo.parent / "materials/demo/lecture-01.pdf"
    write_minimal_pdf(material, ["A worked expected value example"])
    result = run_los(mini_repo, "material-span", "unit-demo-l01",
                     _route(mini_repo), "--extract")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["spans"][0]["extraction"] == "complete"
    assert data["next_action"] is None


def test_plain_text_extract_carries_no_hint(mini_repo: Path):
    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(source_path, sources)
    map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    source_map["sources"][0]["unit_routes"][0]["locator"] = "lecture-01.md"
    write_yaml(map_path, source_map)
    material = mini_repo.parent / "materials/demo/lecture-01.md"
    material.parent.mkdir(parents=True, exist_ok=True)
    material.write_text("# Section 1\n\nFirst point\nSecond point\n", encoding="utf-8")
    result = run_los(mini_repo, "material-span", "unit-demo-l01", _route(mini_repo),
                     "--extract")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["spans"][0]["format"] != "pdf"
    assert data["next_action"] is None


# ---- the PDF-only material form (Plan A step 2) -------------------------------


def _material_pdf(root: Path, relative: str, texts: list[str]) -> Path:
    path = root.parent / "materials" / relative
    write_minimal_pdf(path, texts)
    return path


def _material_span(root: Path, relative: str, *extra: str, pages: str = "pdf p. 2"):
    return run_los(root, "material-span", "--material", relative, "--pages", pages,
                   "--extract", *extra)


def _site(root: Path, req: dict) -> str:
    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_span
    from learning_os.domain.failures import WriteRefused

    ctx = OpContext(root=root, operation="material.span", channel="cli",
                    invocation="query", gateway=None)
    with pytest.raises(WriteRefused) as caught:
        material_span(ctx, {"unit_id": None, "route_id": None, **req})
    return caught.value.site


def _validate_span(payload: dict, *, compact: bool = False) -> None:
    schema = "material-span-compact.schema.json" if compact else "material-span.schema.json"
    validate_contract(Path(__file__).resolve().parents[1], schema, payload)


def test_material_form_reads_an_unrouted_pdf_page(mini_repo: Path):
    import hashlib

    add_curriculum(mini_repo)
    path = _material_pdf(mini_repo, "_unsorted/review/notes.pdf",
                         ["cover page", "naive Bayes worked example", "appendix"])
    digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    result = _material_span(mini_repo, "_unsorted/review/notes.pdf",
                            "--file-sha256", digest)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    _validate_span(data)
    assert (data["unit_id"], data["module_id"], data["route_id"]) == (None, None, None)
    assert data["source_id"] is None and data["bindings"] == [] and data["bindings_total"] == 0
    assert data["material"] == "_unsorted/review/notes.pdf"
    span = data["spans"][0]
    assert span["file_sha256"] == digest and span["extraction"] == "complete"
    assert span["pages"] == [2] and span["page_total"] == 3
    assert "naive Bayes worked example" in span["excerpt"]
    assert "cover page" not in span["excerpt"]
    assert span["binding"]["source_id"] is None
    # A bare hex pin is the same pin.
    bare = _material_span(mini_repo, "_unsorted/review/notes.pdf",
                          "--file-sha256", digest.removeprefix("sha256:"))
    assert bare.returncode == 0, bare.stderr


def test_material_form_keeps_the_page_and_excerpt_limits(mini_repo: Path):
    add_curriculum(mini_repo)
    _material_pdf(mini_repo, "_unsorted/long.pdf",
                  [f"page {n} " + "x" * 400 for n in range(1, 31)])
    result = _material_span(mini_repo, "_unsorted/long.pdf", pages="pdf pp. 1-30")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    span = data["spans"][0]
    assert span["extraction"] == "range-truncated" and span["pages"] == list(range(1, 21))
    assert len(span["excerpt"]) == 6000 and span["excerpt_truncated"] is True
    assert "fewer --pages" in data["next_action"]
    beyond = json.loads(_material_span(mini_repo, "_unsorted/long.pdf",
                                       pages="pdf p. 31").stdout)["spans"][0]
    assert beyond["extraction"] == "unreadable"
    assert "outside this 30-page file" in beyond["reason"]


def test_material_form_names_the_routes_that_bind_the_file(mini_repo: Path):
    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(source_path, sources)
    _material_pdf(mini_repo, "demo/lecture-01.pdf", ["one", "two"])
    route_id = _route(mini_repo)
    data = json.loads(_material_span(mini_repo, "demo/lecture-01.pdf").stdout)
    assert data["bindings"] == [{"module": "module-demo", "unit": "unit-demo-l01",
                                 "route": route_id, "source_id": "source-demo-book"}]
    assert data["source_id"] == "source-demo-book"
    assert data["spans"][0]["binding"]["source_id"] == "source-demo-book"


@pytest.mark.parametrize("relative", [
    "/etc/notes.pdf", "../outside.pdf", "_unsorted/../_unsorted/notes.pdf",
    "_unsorted//notes.pdf", "./_unsorted/notes.pdf", "_unsorted\\notes.pdf",
    ".flat/source-demo-book/notes.pdf", "_unsorted/notes.txt",
])
@pytest.mark.parametrize("flags", SPAN_FLAGS)
def test_material_form_refuses_paths_outside_the_physical_tree(mini_repo, relative, flags):
    add_curriculum(mini_repo)
    _material_pdf(mini_repo, "_unsorted/notes.pdf", ["a", "b"])
    result = _material_span(mini_repo, relative, *flags)
    assert result.returncode == 2, result.stdout
    assert result.stdout == ""
    assert _site(mini_repo, {"material": relative, "pages": "pdf p. 1",
                             "extract": True, "compact": bool(flags)}) == "material.span.bad-material"


@pytest.mark.parametrize("flags", SPAN_FLAGS)
def test_material_form_refuses_links_below_the_root_but_not_a_linked_root(mini_repo, tmp_path, flags):
    add_curriculum(mini_repo)
    _material_pdf(mini_repo, "_unsorted/notes.pdf", ["a", "naive Bayes"])
    materials = mini_repo.parent / "materials"
    (materials / "linked-dir").symlink_to(materials / "_unsorted", target_is_directory=True)
    (materials / "_unsorted" / "linked.pdf").symlink_to(materials / "_unsorted" / "notes.pdf")
    (materials / "_unsorted" / "folder.pdf").mkdir()
    for relative in ("linked-dir/notes.pdf", "_unsorted/linked.pdf", "_unsorted/folder.pdf"):
        assert _material_span(mini_repo, relative, *flags).returncode == 2, relative
        assert _site(mini_repo, {"material": relative, "pages": "pdf p. 1",
                                 "extract": True}) == "material.span.bad-material"
    assert _site(mini_repo, {"material": "_unsorted/absent.pdf", "pages": "pdf p. 1",
                             "extract": True}) == "material.span.material-missing"
    # A copied trial world reaches its materials through a link: the root is
    # resolved first, so reads below it still work (review D4).
    real = tmp_path / "real-materials"
    materials.rename(real)
    materials.symlink_to(real, target_is_directory=True)
    linked_root = _material_span(mini_repo, "_unsorted/notes.pdf", *flags)
    assert linked_root.returncode == 0, linked_root.stderr
    assert "naive Bayes" in json.loads(linked_root.stdout)["spans"][0]["excerpt"]


@pytest.mark.parametrize("req", [
    {"material": "_unsorted/notes.pdf", "pages": "pdf p. 1", "extract": True,
     "unit_id": "unit-demo-l01"},
    {"material": "_unsorted/notes.pdf", "pages": "pdf p. 1", "extract": True,
     "stage_id": "stage-demo", "resource_index": 0},
    {"material": "_unsorted/notes.pdf", "pages": "pdf p. 1", "extract": False},
    {"material": "_unsorted/notes.pdf", "pages": None, "extract": True},
    {"material": "_unsorted/notes.pdf", "pages": "21-26", "extract": True},
    {"material": "_unsorted/notes.pdf", "pages": "pdf p. 1", "extract": True,
     "file_sha256": "sha256:short"},
    {"unit_id": "unit-demo-l01"},
    {},
])
def test_material_span_refuses_mixed_or_incomplete_forms(mini_repo, req):
    add_curriculum(mini_repo)
    _material_pdf(mini_repo, "_unsorted/notes.pdf", ["a", "b"])
    assert _site(mini_repo, req) == "material.span.bad-form"


@pytest.mark.parametrize("flags", SPAN_FLAGS)
def test_a_stale_pin_refuses_changed_bytes_with_exit_3(mini_repo: Path, flags):
    """A reference from an earlier search never reads bytes that changed since."""
    import hashlib

    add_curriculum(mini_repo)
    path = _material_pdf(mini_repo, "_unsorted/notes.pdf", ["a", "naive Bayes"])
    pinned = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    write_minimal_pdf(path, ["a", "replaced after the search"])
    stale = _material_span(mini_repo, "_unsorted/notes.pdf", "--file-sha256", pinned, *flags)
    assert stale.returncode == 3, stale.stdout
    assert stale.stdout == ""
    assert "changed since the reference was made" in stale.stderr
    assert _site(mini_repo, {"material": "_unsorted/notes.pdf", "pages": "pdf p. 2",
                             "extract": True, "file_sha256": pinned,
                             "compact": bool(flags)}) == "material.span.file-changed"


@pytest.mark.parametrize("flags", SPAN_FLAGS)
def test_route_form_pin_reads_a_single_file_route_and_refuses_a_changed_one(mini_repo, flags):
    import hashlib

    route_id = _thirty_page_deck(mini_repo)
    path = mini_repo.parent / "materials/demo/lecture-01.pdf"
    pinned = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    plain = run_los(mini_repo, "material-span", "unit-demo-l01", route_id,
                    "--extract", "--pages", "pdf p. 25", *flags)
    pinned_run = run_los(mini_repo, "material-span", "unit-demo-l01", route_id,
                         "--extract", "--pages", "pdf p. 25", "--file-sha256", pinned, *flags)
    assert pinned_run.returncode == 0, pinned_run.stderr
    # The pin changes nothing about the answer; it only adds the refusal.
    assert json.loads(pinned_run.stdout) == json.loads(plain.stdout)
    wrong = run_los(mini_repo, "material-span", "unit-demo-l01", route_id,
                    "--extract", "--file-sha256", "sha256:" + "0" * 64, *flags)
    assert wrong.returncode == 3 and wrong.stdout == ""


def test_route_form_pin_refuses_a_route_without_exactly_one_local_file(mini_repo):
    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0].pop("material", None)
    sources["sources"][0]["url"] = "https://example.invalid/book"
    write_yaml(source_path, sources)
    route_id = _route(mini_repo)
    refused = run_los(mini_repo, "material-span", "unit-demo-l01", route_id,
                      "--extract", "--file-sha256", "sha256:" + "0" * 64)
    assert refused.returncode == 2 and "pins one file" in refused.stderr
    assert _site(mini_repo, {"unit_id": "unit-demo-l01", "route_id": route_id,
                             "extract": True,
                             "file_sha256": "sha256:" + "0" * 64}) == "material.span.bad-form"


def test_material_form_binds_routes_reaching_file_via_in_tree_source_symlink(mini_repo):
    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(source_path, sources)
    materials = mini_repo.parent / "materials"
    shared_pdf = _material_pdf(mini_repo, "shared/deck.pdf", ["a", "Bayes via shared deck"])
    demo_dir = materials / "demo"
    demo_dir.mkdir(parents=True, exist_ok=True)
    (demo_dir / "lecture-01.pdf").unlink(missing_ok=True)
    (demo_dir / "linked-shared").symlink_to(materials / "shared", target_is_directory=True)

    map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    route = source_map["sources"][0]["unit_routes"][0]
    route["locator"] = "linked-shared/deck.pdf, PDF p. 2"
    route.pop("vault_path", None)
    write_yaml(map_path, source_map)

    res = _material_span(mini_repo, "shared/deck.pdf")
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["source_id"] == "source-demo-book"
    assert payload["bindings_total"] == 1
    assert payload["bindings"][0]["route"] == _route(mini_repo)
    assert shared_pdf.is_file()


# ---- R3E-03: exact selection and delivered-page disclosure --------------------


@pytest.mark.parametrize("flags", SPAN_FLAGS)
def test_layout_view_reads_exactly_the_selected_pages(mini_repo: Path, flags):
    """A discontiguous request extracts those pages, never the interval.

    R3E-03a: layout extraction used ``min(pages)..max(pages)``, so requesting
    physical pages 1 and 4 read pages 2 and 3 as well, and a two-page request
    over a long file paid for every page between them.
    """
    import shutil

    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext missing")
    add_curriculum(mini_repo)
    _material_pdf(mini_repo, "_unsorted/gaps.pdf",
                  ["alpha one", "beta two", "gamma three", "delta four"])
    result = _material_span(mini_repo, "_unsorted/gaps.pdf",
                            "--layout", *flags, pages="pdf pp. 1, 4")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    _validate_span(data, compact=bool(flags))
    span = data["spans"][0]
    assert span["pages"] == [1, 4]
    assert span["layout_extraction"] == "pdftotext-layout"
    layout = span["layout_text"]
    assert "alpha one" in layout and "delta four" in layout
    assert "beta two" not in layout and "gamma three" not in layout
    assert "beta two" not in span["excerpt"] and "gamma three" not in span["excerpt"]
    assert span["pages_delivered"] == span["layout_pages_delivered"] == [1, 4]
    assert span["pages_partially_delivered"] == span["layout_pages_partially_delivered"] == []


def test_layout_rendering_uses_one_process_per_contiguous_run(mini_repo, monkeypatch):
    """The run is rendered once, not once per page (R3E-03a cost).

    Two requested pages in two runs cost two ``pdftotext`` invocations; a
    one-page run keeps the historical per-page call. Before the fix, pages 1
    and 4 cost four invocations and pages 1-4 cost four.
    """
    import shutil

    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext missing")
    from learning_os.store.materials import evidence_verify

    calls: list[list[str]] = []
    real_run = evidence_verify.subprocess.run

    def counting(argv, *args, **kwargs):
        calls.append(list(argv))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(evidence_verify.subprocess, "run", counting)
    add_curriculum(mini_repo)
    pdf = _material_pdf(mini_repo, "_unsorted/runs.pdf",
                        ["one", "two", "three", "four"])
    content = pdf.read_bytes()

    assert evidence_verify.pdf_layout_text(content, [1, 4]) is not None
    assert len(calls) == 2

    calls.clear()
    assert evidence_verify.pdf_layout_text(content, [2, 3]) is not None
    assert len(calls) == 1


@pytest.mark.parametrize("flags", SPAN_FLAGS)
def test_material_form_discloses_the_pages_the_excerpt_delivered(mini_repo: Path, flags):
    """Selected pages and delivered pages are different statements.

    R3E-03b: six pages were selected and one 6,000-character excerpt was
    returned; nothing said that only the first pages reached the caller, so a
    later selected page could be cited without its text ever being read.
    """
    add_curriculum(mini_repo)
    _material_pdf(mini_repo, "_unsorted/dense.pdf",
                  [f"marker{n} " + "z" * 1800 for n in range(1, 7)])
    result = _material_span(mini_repo, "_unsorted/dense.pdf", *flags, pages="pdf pp. 1-6")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    span = data["spans"][0]
    assert span["pages"] == [1, 2, 3, 4, 5, 6]
    assert span["excerpt_truncated"] is True
    assert span["excerpt_complete"] is False
    assert span["pages_delivered"] == [1, 2, 3]
    assert span["pages_partially_delivered"] == [4]
    assert span["pages_unreadable"] == []
    assert span["requested_pages"] == {"ranges": [[1, 6]], "count": 6}
    assert span["pages_unselected"] == 0
    assert "need a narrower request" in data["next_action"]
    # The disclosure matches the text: no marker from an undelivered page.
    assert "marker5" not in span["excerpt"] and "marker6" not in span["excerpt"]


@pytest.mark.parametrize("flags", SPAN_FLAGS)
def test_material_form_discloses_a_request_past_the_file_end(mini_repo: Path, flags):
    """A request clipped to the file's last page is partial fulfilment."""
    add_curriculum(mini_repo)
    _material_pdf(mini_repo, "_unsorted/short.pdf",
                  [f"page {n}" for n in range(1, 31)])
    result = _material_span(mini_repo, "_unsorted/short.pdf", *flags, pages="pdf pp. 29-31")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    span = data["spans"][0]
    assert span["pages"] == [29, 30]
    assert span["requested_pages"] == {"ranges": [[29, 31]], "count": 3}
    assert span["pages_outside_file"] == {"ranges": [[31, 31]], "count": 1}
    assert "past this 30-page file" in data["next_action"]


def test_material_form_discloses_pages_dropped_by_the_page_ceiling(mini_repo: Path):
    """The 20-page cap is reported as dropped pages, not as a silent trim."""
    add_curriculum(mini_repo)
    _material_pdf(mini_repo, "_unsorted/wide.pdf",
                  [f"page {n}" for n in range(1, 31)])
    result = _material_span(mini_repo, "_unsorted/wide.pdf", pages="pdf pp. 1-30")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    span = data["spans"][0]
    assert span["requested_pages"] == {"ranges": [[1, 30]], "count": 30}
    assert span["pages_unselected"] == 10
    assert "20-page ceiling" in data["next_action"]


def test_page_delivery_never_calls_a_blank_page_delivered():
    """A selected page with no extractable text is unreadable, not delivered."""
    from learning_os.store.materials.slices import SlicePart, describe_page_delivery

    part = SlicePart(
        material_uri="", kind="pdf", pages=(1, 2, 3), page_total=3,
        text="", page_texts=((1, "alpha"), (2, "   "), (3, "gamma")),
    )
    report = describe_page_delivery(part)
    assert report["pages_delivered"] == [1, 3]
    assert report["pages_unreadable"] == [2]
    assert report["pages_partially_delivered"] == []
    assert report["excerpt_complete"] is True


def test_blank_page_chunk_consumes_budget_before_the_next_pages_text():
    from learning_os.store.materials.slices import SlicePart, describe_page_delivery

    part = SlicePart(
        material_uri="", kind="pdf", pages=(1, 2, 3), page_total=3,
        page_texts=((1, "alpha"), (2, ""), (3, "gamma")),
    )
    budget = len("--- PDF p.1 ---\nalpha\n--- PDF p.2 ---\n\n--- PDF p.3 ---\n")
    assert describe_page_delivery(part, budget) == {
        "pages_delivered": [1], "pages_partially_delivered": [],
        "pages_unreadable": [2], "excerpt_complete": False,
    }
    assert describe_page_delivery(part, budget + 1)["pages_partially_delivered"] == [3]
    assert describe_page_delivery(part, budget + len("gamma\n"))["pages_delivered"] == [1, 3]


@pytest.mark.parametrize("outputs, pages, expected", [
    ([b"unterminated"], [1], None),
    ([b"first\fextra\f"], [1], None),
    ([b"first\fsecond", b""], [1, 2], None),
    ([b"merged\f", b"first\f", b"second\fextra\f"], [1, 2], None),
    ([b"merged\f", b"first\f", b"\f"], [1, 2], ((1, "first\f"), (2, "\f"))),
])
def test_layout_requires_attribution_for_runs_and_fallbacks(monkeypatch, outputs, pages, expected):
    import subprocess

    from learning_os.store.materials import evidence_verify

    remaining = iter(outputs)

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=next(remaining))

    monkeypatch.setattr(evidence_verify.subprocess, "run", fake_run)
    assert evidence_verify.pdf_layout_renderings(b"pinned bytes", pages) == expected
    assert next(remaining, None) is None


@pytest.mark.parametrize("pages", [[1], [1, 2]])
def test_layout_timeout_on_a_single_page_or_fallback_is_unavailable(monkeypatch, pages):
    import subprocess

    from learning_os.store.materials import evidence_verify

    def fake_run(argv, **kwargs):
        first, last = argv[3], argv[5]
        if first != last:
            return subprocess.CompletedProcess(argv, 0, stdout=b"malformed run\f")
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(evidence_verify.subprocess, "run", fake_run)
    assert evidence_verify.pdf_layout_renderings(b"pinned bytes", pages) is None


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("timeout", [False, True])
def test_layout_delivery_is_independent_of_the_excerpt(mini_repo, monkeypatch, compact, timeout):
    import subprocess

    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_span
    from learning_os.store.materials import evidence_verify
    from learning_os.store.materials.slices import MAX_EXCERPT

    add_curriculum(mini_repo)
    relative = "_unsorted/views.pdf"
    exact = _material_pdf(mini_repo, relative, ["flat one", "", "flat three", "flat four"]).read_bytes()
    real_run = subprocess.run

    def fake_run(argv, *args, **kwargs):
        if argv[0] != "pdftotext":
            return real_run(argv, *args, **kwargs)
        assert argv[1:6] == ["-layout", "-f", "1", "-l", "4"]
        assert kwargs["input"] == exact
        if timeout:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        rendered = "layout one\f\n \f" + "third page " * 900 + "\ffourth\f"
        return subprocess.CompletedProcess(argv, 0, stdout=rendered.encode())

    monkeypatch.setattr(evidence_verify.subprocess, "run", fake_run)
    ctx = OpContext(root=mini_repo, operation="material.span", channel="cli",
                    invocation="query", gateway=None)
    payload = material_span(ctx, {
        "material": relative, "pages": "pdf pp. 1-4", "extract": True,
        "layout": True, "compact": compact,
    }).payload
    _validate_span(payload, compact=compact)
    span, = payload["spans"]
    assert "flat four" in span["excerpt"] and span["excerpt_complete"]
    assert span["pages_delivered"] == [1, 3, 4]
    assert span["pages_unreadable"] == [2]
    if timeout:
        assert span["layout_extraction"] == "unavailable"
        assert "layout_text" not in span and "layout_pages_delivered" not in span
    else:
        assert len(span["layout_text"]) == MAX_EXCERPT and "fourth" not in span["layout_text"]
        assert span["layout_truncated"] and span["layout_pages_delivered"] == [1]
        assert span["layout_pages_unreadable"] == [2]
        assert span["layout_pages_partially_delivered"] == [3]
        assert "The layout view delivered pages [1] in full." in payload["next_action"]


@pytest.mark.parametrize("flags", SPAN_FLAGS)
@pytest.mark.parametrize("authored", [False, True], ids=["explicit", "locator"])
def test_route_form_discloses_a_partially_out_of_range_request(mini_repo, flags, authored):
    _thirty_page_deck(mini_repo)
    selection = "pdf pp. 29-31"
    if authored:
        map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
        source_map = yaml.safe_load(map_path.read_text(encoding="utf-8"))
        source_map["sources"][0]["unit_routes"][0]["locator"] = f"lecture-01.pdf, {selection}"
        write_yaml(map_path, source_map)
    pages = () if authored else ("--pages", selection)
    result = run_los(mini_repo, "material-span", "unit-demo-l01", _route(mini_repo),
                     "--extract", *pages, *flags)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    _validate_span(payload, compact=bool(flags))
    span, = payload["spans"]
    assert span["pages"] == span["pages_delivered"] == [29, 30]
    assert span["requested_pages"] == {"ranges": [[29, 31]], "count": 3}
    assert span["pages_outside_file"] == {"ranges": [[31, 31]], "count": 1}
    assert "past this 30-page file" in payload["next_action"]


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("reader_error", [False, True], ids=["empty-excerpt", "reader-error"])
def test_layout_can_succeed_without_a_flattened_excerpt(mini_repo, monkeypatch, compact, reader_error):
    import hashlib
    import shutil

    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_span
    from learning_os.store.materials import slices

    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext missing")
    add_curriculum(mini_repo)
    relative = "_unsorted/layout-only.pdf"
    pdf = _material_pdf(mini_repo, relative, ["Other page", "Independent layout evidence"])
    pinned = "sha256:" + hashlib.sha256(pdf.read_bytes()).hexdigest()

    def no_flattened_text(reader, page):
        assert page == 2
        if reader_error:
            raise slices.PDFTextError("Flattened reader failed on physical page 2")
        return ""

    monkeypatch.setattr(slices, "pdf_page", lambda pdf, page: PageText(no_flattened_text(pdf, page)))
    ctx = OpContext(root=mini_repo, operation="material.span", channel="cli",
                    invocation="query", gateway=None)
    payload = material_span(ctx, {
        "material": relative, "pages": "pdf p. 2", "extract": True,
        "layout": True, "compact": compact, "file_sha256": pinned,
    }).payload
    _validate_span(payload, compact=compact)
    span, = payload["spans"]
    assert span["extraction"] == "unreadable" and "excerpt" not in span
    assert span["pages"] == span["pages_unreadable"] == [2]
    assert span["page_total"] == 2 and span["file_sha256"] == pinned
    assert span["pages_delivered"] == span["pages_partially_delivered"] == []
    assert span["excerpt_complete"] is False
    assert span["layout_extraction"] == "pdftotext-layout" and span["layout_pages_delivered"] == [2]
    assert "Independent layout evidence" in span["layout_text"]
    assert "Other page" not in span["layout_text"]


@pytest.mark.parametrize("flags", SPAN_FLAGS)
@pytest.mark.parametrize("material_form", [False, True], ids=["route", "material"])
def test_entirely_out_of_range_request_keeps_structured_fulfillment(mini_repo, flags, material_form):
    route_id = _thirty_page_deck(mini_repo)
    form = ("--material", "demo/lecture-01.pdf", "--layout") if material_form else ("unit-demo-l01", route_id)
    result = run_los(mini_repo, "material-span", *form, "--extract",
                     "--pages", "pdf pp. 31-33, 1000000000", *flags)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    _validate_span(payload, compact=bool(flags))
    span, = payload["spans"]
    asked = {"ranges": [[31, 33], [1000000000, 1000000000]], "count": 4}
    assert span["extraction"] == "unreadable" and "outside this 30-page file" in span["reason"]
    assert span["page_total"] == 30 and span["pages"] == []
    assert span["requested_pages"] == span["pages_outside_file"] == asked
    assert span["pages_unselected"] == 0
    assert span["pages_delivered"] == span["pages_partially_delivered"] == []
    assert "excerpt" not in span and "layout_text" not in span
    assert "4 requested page(s) lie past this 30-page file" in payload["next_action"]


@pytest.mark.parametrize("material_form", [False, True], ids=["route", "material"])
def test_compact_span_projects_the_same_exact_evidence(mini_repo, material_form):
    route_id = _thirty_page_deck(mini_repo)
    relative = "demo/lecture-01.pdf"
    form = ("--material", relative) if material_form else ("unit-demo-l01", route_id)
    args = ("material-span", *form, "--extract", "--pages", "pdf pp. 24-26")
    full = run_los(mini_repo, *args)
    compact = run_los(mini_repo, *args, "--compact")
    assert full.returncode == compact.returncode == 0, full.stderr + compact.stderr
    full_payload, compact_payload = json.loads(full.stdout), json.loads(compact.stdout)
    _validate_span(full_payload)
    _validate_span(compact_payload, compact=True)
    assert len(compact.stdout.encode()) < len(full.stdout.encode())
    full_span, = full_payload["spans"]
    compact_span, = compact_payload["spans"]
    assert full_span["binding"]["material"] == relative
    assert compact_span == {
        **{key: value for key, value in full_span.items() if key not in {"binding", "material_uri"}},
        "material": relative,
    }
    assert compact_payload == {
        **{key: value for key, value in full_payload.items()
           if key not in {"analysis_refs", "bindings", "bindings_total", "expansion"}},
        "contract": "material-span-compact-v1", "spans": [compact_span],
    }


@pytest.mark.parametrize("compact", [False, True])
def test_span_excerpts_carry_open_url(mini_repo, compact):
    import hashlib

    from learning_os.store.materials.presentation import material_open_url

    add_curriculum(mini_repo)
    relative = "demo/lecture-01.pdf"
    pdf = _material_pdf(mini_repo, relative, ["Cover", "Theorem page", "Proof page"])
    bare = hashlib.sha256(pdf.read_bytes()).hexdigest()

    flags = ("--compact",) if compact else ()
    extracted = run_los(mini_repo, "material-span", "--material", relative,
                        "--extract", "--pages", "pdf pp. 2-3", *flags)
    assert extracted.returncode == 0, extracted.stderr
    payload = json.loads(extracted.stdout)
    _validate_span(payload, compact=compact)
    span, = payload["spans"]
    assert span["pages"] == [2, 3]
    assert span["open_url"] == material_open_url(bare, 2)

    route_id = _thirty_page_deck(mini_repo)
    unextracted = run_los(mini_repo, "material-span", "unit-demo-l01", route_id, *flags)
    assert unextracted.returncode == 0, unextracted.stderr
    unextracted_payload = json.loads(unextracted.stdout)
    _validate_span(unextracted_payload, compact=compact)
    assert all("open_url" not in item for item in unextracted_payload["spans"])


def _seed_aml_l02_fixture(
    mini_repo: Path,
    *,
    scope_locator: str = "lecture-slides/VL 02-nearest-neighbor.pdf (78 pages)",
    mount_pdf: bool = True,
    flat_alias: bool = False,
) -> tuple[list[str], str, str]:
    """Build a minimal unit-aml-l02 fixture mirroring module-hu-aml's scope_sources & routes."""
    add_curriculum(mini_repo)
    aml_rel = "lecture-slides/VL 02-nearest-neighbor.pdf"
    physical_rel = (
        f"topics/aml/{aml_rel}" if flat_alias
        else f"source-aml-ss26-lectures/{aml_rel}"
    )
    if mount_pdf:
        _material_pdf(
            mini_repo,
            physical_rel,
            ["AML Lecture 02 - k-Nearest Neighbors\nFirst slide content"],
        )
        if flat_alias:
            flat_dir = mini_repo.parent / "materials" / ".flat"
            flat_dir.mkdir(parents=True, exist_ok=True)
            (flat_dir / "source-aml-ss26-lectures").symlink_to("../topics/aml")

    sources_path = mini_repo / "sources/sources.yaml"
    sources_doc = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    base_source = copy.deepcopy(sources_doc["sources"][0])
    src_aml = copy.deepcopy(base_source)
    src_aml.update({
        "id": "source-aml-ss26-lectures",
        "title": "AML SS26 Lectures",
        "material": "material://source-aml-ss26-lectures",
    })
    src_other = copy.deepcopy(base_source)
    src_other.update({
        "id": "source-other-copy",
        "title": "Other AML Copy",
        "material": f"material://source-other-copy/{aml_rel}",
    })
    sources_doc["sources"].extend([src_aml, src_other])
    write_yaml(sources_path, sources_doc)

    unit_dir = mini_repo / "curriculum/modules/module-demo/units/unit-aml-l02"
    unit_dir.mkdir(parents=True, exist_ok=True)
    demo_unit_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    aml_unit = yaml.safe_load(demo_unit_path.read_text(encoding="utf-8"))
    aml_unit.update({
        "id": "unit-aml-l02",
        "title": "AML Lecture 02 — k-Nearest Neighbors",
        "order": 3,
        "scope": "Current 2026 L02 deck; k-NN.",
        "status": "ready",
        "knowledge_map": {
            "summary": "k-NN similarity prediction.",
            "nodes": [
                {
                    "id": "knowledge-aml-l02-representation",
                    "title": "Embeddings and neighbourhoods",
                    "summary": "Objects become feature vectors.",
                },
            ],
        },
        "scope_sources": [
            {
                "source_id": "source-aml-ss26-lectures",
                "authority": "slides",
                "locator": scope_locator,
            },
        ],
        "source_selections": [],
    })
    write_yaml(unit_dir / "unit.yaml", aml_unit)

    module_path = mini_repo / "curriculum/modules/module-demo/module.yaml"
    module_doc = yaml.safe_load(module_path.read_text(encoding="utf-8"))
    if "unit-aml-l02" not in module_doc["unit_order"]:
        module_doc["unit_order"].append("unit-aml-l02")
    write_yaml(module_path, module_doc)

    source_map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    source_map_doc = yaml.safe_load(source_map_path.read_text(encoding="utf-8"))
    source_map_doc["sources"].extend([
        {
            "source_id": "source-aml-ss26-lectures",
            "role": "teaching-spine",
            "why": "Official lecture slides and examples.",
            "priority": 1,
            "unit_routes": [
                {
                    "unit_id": "unit-aml-l02",
                    "title": "Current L02 lecture deck",
                    "format": "course-material",
                    "angle": "Scope authority deck.",
                    "covers": ["knowledge-aml-l02-representation"],
                    "depth": "derivation",
                    "scope": "current",
                    "locator": aml_rel,
                },
                {
                    "unit_id": "unit-aml-l02",
                    "title": "Current L02 deck with selector",
                    "format": "course-material",
                    "angle": "Selector anchor.",
                    "covers": ["knowledge-aml-l02-representation"],
                    "depth": "derivation",
                    "scope": "current",
                    "locator": f"{aml_rel}, PDF p. 1",
                    "vault_path": f"material://source-aml-ss26-lectures/{aml_rel}#page=1",
                },
                {
                    "unit_id": "unit-demo-l02",
                    "title": "Cross-unit deck usage",
                    "format": "course-material",
                    "angle": "Belongs to another unit.",
                    "covers": ["knowledge-demo-outcomes"],
                    "depth": "intuition",
                    "scope": "supplementary",
                    "locator": aml_rel,
                },
            ],
        },
        {
            "source_id": "source-other-copy",
            "role": "supplementary",
            "why": "Secondary copy under another source.",
            "priority": 2,
            "unit_routes": [
                {
                    "unit_id": "unit-aml-l02",
                    "title": "Different source same filename",
                    "format": "course-material",
                    "angle": "Different source_id.",
                    "covers": ["knowledge-aml-l02-representation"],
                    "depth": "intuition",
                    "scope": "supplementary",
                    "locator": aml_rel,
                },
            ],
        },
    ])
    write_yaml(source_map_path, source_map_doc)

    repo = load_repo(mini_repo)
    aml_routes = unit_routes(
        repo.module_source_maps["module-demo"],
        "module-demo",
        "unit-aml-l02",
    )
    expected_routes = sorted(
        row["id"] for row in aml_routes if row.get("source_id") == "source-aml-ss26-lectures"
    )
    other_unit_routes = unit_routes(
        repo.module_source_maps["module-demo"],
        "module-demo",
        "unit-demo-l02",
    )
    cross_unit_id = next(
        row["id"]
        for row in other_unit_routes
        if row.get("source_id") == "source-aml-ss26-lectures"
    )
    return expected_routes, cross_unit_id, physical_rel


@pytest.mark.parametrize("flat_alias", [False, True], ids=["direct", "flat-alias"])
def test_inspect_unit_gives_span_target_for_aml_l02(mini_repo: Path, flat_alias: bool):
    import shutil

    expected_routes, cross_unit_id, expected_rel = _seed_aml_l02_fixture(
        mini_repo,
        flat_alias=flat_alias,
    )
    unit_yaml_before = (
        mini_repo / "curriculum/modules/module-demo/units/unit-aml-l02/unit.yaml"
    ).read_bytes()

    inspected = run_los(mini_repo, "inspect", "unit-aml-l02")
    assert inspected.returncode == 0, inspected.stderr
    payload = json.loads(inspected.stdout)

    # I-1, I-5: exact route IDs & usable relpath; cross-unit & other-source routes excluded.
    target, = payload["scope_targets"]
    assert target == {
        "source_id": "source-aml-ss26-lectures",
        "locator": "lecture-slides/VL 02-nearest-neighbor.pdf (78 pages)",
        "route_ids": expected_routes,
        "relpath": expected_rel,
        "status": "resolved",
    }
    assert cross_unit_id not in target["route_ids"]
    assert ".flat" not in Path(target["relpath"]).parts

    # I-2: route extraction succeeds and starts with lecture title.
    route_span = run_los(
        mini_repo, "material-span", "unit-aml-l02", target["route_ids"][0],
        "--extract", "--pages", "pdf p. 1",
    )
    assert route_span.returncode == 0, route_span.stderr
    assert "AML Lecture 02 - k-Nearest Neighbors" in (
        json.loads(route_span.stdout)["spans"][0]["excerpt"]
    )

    # I-3: direct relpath extraction succeeds (even when resolved from .flat/ alias).
    direct_span = run_los(
        mini_repo, "material-span", "--material", target["relpath"],
        "--extract", "--pages", "pdf p. 1",
    )
    assert direct_span.returncode == 0, direct_span.stderr
    assert "AML Lecture 02 - k-Nearest Neighbors" in (
        json.loads(direct_span.stdout)["spans"][0]["excerpt"]
    )

    # I-7: batch inspection produces identical unit enrichment and preserves non-unit records.
    batch = run_los(mini_repo, "inspect", "unit-aml-l02", "note-demo")
    assert batch.returncode == 0, batch.stderr
    batch_records = json.loads(batch.stdout)["records"]
    assert batch_records[0]["scope_targets"] == payload["scope_targets"]
    assert "scope_targets" not in batch_records[1]

    # I-8: authored unit.yaml and generated/manifest.json record remain untouched.
    assert (
        mini_repo / "curriculum/modules/module-demo/units/unit-aml-l02/unit.yaml"
    ).read_bytes() == unit_yaml_before
    manifest = json.loads((mini_repo / "generated/manifest.json").read_text(encoding="utf-8"))
    manifest_unit = next(r for r in manifest["records"] if r.get("id") == "unit-aml-l02")
    assert "scope_targets" not in manifest_unit

    if not flat_alias:
        # I-6: unmounted materials stay structurally resolved without claiming availability.
        shutil.rmtree(mini_repo.parent / "materials")
        unmounted = run_los(mini_repo, "inspect", "unit-aml-l02")
        assert unmounted.returncode == 0, unmounted.stderr
        assert json.loads(unmounted.stdout)["scope_targets"][0] == {
            "source_id": "source-aml-ss26-lectures",
            "locator": "lecture-slides/VL 02-nearest-neighbor.pdf (78 pages)",
            "route_ids": expected_routes,
            "relpath": expected_rel,
            "status": "resolved",
        }


@pytest.mark.parametrize(
    "bad_locator",
    [
        "lecture-slides/VL 02-nearest-neighbor.pdf; exercise.pdf",
        "../lecture.pdf",
        "lecture-slides/",
        "lecture.pdf and exercise.pdf",
    ],
    ids=["semicolon", "traversal", "folder", "multi-prose"],
)
def test_inspect_scope_targets_rejects_ambiguous_locators(mini_repo: Path, bad_locator: str):
    _seed_aml_l02_fixture(mini_repo, scope_locator=bad_locator, mount_pdf=False)
    unit_path = mini_repo / "curriculum/modules/module-demo/units/unit-aml-l02/unit.yaml"
    unit_doc = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    # Even when a single-file source has a direct route, an ambiguous locator stays unresolved.
    unit_doc["scope_sources"].append({
        "source_id": "source-other-copy",
        "authority": "slides",
        "locator": bad_locator,
    })
    write_yaml(unit_path, unit_doc)

    inspected = run_los(mini_repo, "inspect", "unit-aml-l02")
    assert inspected.returncode == 0, inspected.stderr
    targets = json.loads(inspected.stdout)["scope_targets"]
    assert targets == [
        {
            "source_id": "source-aml-ss26-lectures",
            "locator": bad_locator,
            "route_ids": [],
            "relpath": None,
            "status": "unresolved",
        },
        {
            "source_id": "source-other-copy",
            "locator": bad_locator,
            "route_ids": [],
            "relpath": None,
            "status": "unresolved",
        },
    ]


def test_inspect_non_unit_preserves_payload_and_lazy_repo(mini_repo: Path, monkeypatch):
    from learning_os.app import projection as proj_mod
    from learning_os.app.context import OpContext
    from learning_os.app.handlers.platform import inspect

    _seed_aml_l02_fixture(mini_repo, mount_pdf=True)
    # Warm generated/manifest.json once, then refuse canonical loads on non-unit inspects.
    warm = run_los(mini_repo, "inspect", "note-demo")
    assert warm.returncode == 0, warm.stderr
    warm_payload = json.loads(warm.stdout)
    assert "scope_targets" not in warm_payload

    real_load_repo = proj_mod.load_repo
    calls: list[Path] = []

    def _counting_load_repo(root: Path):
        calls.append(root)
        return real_load_repo(root)

    monkeypatch.setattr(proj_mod, "load_repo", _counting_load_repo)
    ctx = OpContext(root=mini_repo, operation="inspect", channel="cli", invocation="query", gateway=None)
    note_res = inspect(ctx, {"id": "note-demo"}).payload
    stage_res = inspect(ctx, {"id": "stage-demo"}).payload
    non_unit_batch = inspect(ctx, {"id": "note-demo", "more_ids": ["stage-demo"]}).payload
    assert "scope_targets" not in note_res
    assert "scope_targets" not in stage_res
    assert all("scope_targets" not in row for row in non_unit_batch["records"])
    assert calls == [], "non-unit inspect must keep _LazyRepo deferred"

    # A batch containing multiple units triggers load_repo at most once.
    unit_batch = inspect(ctx, {"id": "unit-aml-l02", "more_ids": ["unit-demo-l01", "note-demo"]}).payload
    assert len(calls) == 1
    assert "scope_targets" in unit_batch["records"][0]
    assert "scope_targets" in unit_batch["records"][1]
    assert "scope_targets" not in unit_batch["records"][2]


def test_undecoded_glyph_threshold_and_page_delivery():
    """Pages dominated by /xNN undecoded-glyph tokens are classified unreadable."""
    from learning_os.store.materials.slices import (
        SlicePart,
        describe_page_delivery,
        is_undecoded_glyph_text,
    )

    # Below minimum token count (9 tokens): stays readable.
    nine_tokens = "/x41" * 9
    assert is_undecoded_glyph_text(nine_tokens) is False

    # At token count (10 tokens = 40 chars) but below 30% non-ws ratio (40 / 138 = 29.0%): readable.
    below_ratio = ("/x41" * 10) + ("a" * 98)
    assert is_undecoded_glyph_text(below_ratio) is False

    # At threshold (10 tokens = 40 chars, 40 / 133 = 30.08%): unreadable.
    at_threshold = ("/x41" * 10) + ("a" * 93)
    assert is_undecoded_glyph_text(at_threshold) is True

    # Realistic S15-like 90% /xNN output: unreadable.
    ninety_pct = ("/x4C/xF6/x73/x75/x6E/x67 " * 50) + "P(T|P) = 0.50"
    assert is_undecoded_glyph_text(ninety_pct) is True

    # Clean prose containing literal /x escape sequences: readable.
    literal_x = "Hex escapes such as /x41, /x42, and /xFF represent ASCII bytes in /x0a strings."
    assert is_undecoded_glyph_text(literal_x) is False

    part = SlicePart(
        material_uri="", kind="pdf", pages=(1, 2, 3, 4), page_total=4,
        page_texts=((1, literal_x), (2, at_threshold), (3, ninety_pct), (4, below_ratio)),
    )
    report = describe_page_delivery(part)
    assert report["pages_delivered"] == [1, 4]
    assert report["pages_unreadable"] == [2, 3]
    assert report["pages_undecoded"] == [2, 3]
    assert report["pages_partially_delivered"] == []
    assert report["excerpt_complete"] is True


@pytest.mark.parametrize("compact", [False, True])
def test_undecoded_glyph_page_reports_unreadable_and_discloses_verified_poppler_fallback(
    mini_repo: Path, monkeypatch, compact: bool,
):
    import hashlib

    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_span
    from learning_os.domain.validation import TEXT_CACHE_TOP_DIR
    from learning_os.store.materials import slices
    from learning_os.store.materials.pdf_text import CACHE_EXTRACTOR

    add_curriculum(mini_repo)
    relative = "demo/lecture-01.pdf"
    pdf = _material_pdf(mini_repo, relative, ["placeholder one", "clean second page"])
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    pinned = f"sha256:{sha}"
    garbled = ("/x4C/xF6/x73/x75/x6E/x67/x73/x76/x6F/x72 " * 20).strip()

    def fake_pdf_page_text(reader, page: int) -> str:
        return garbled if page == 1 else "clean second page"

    monkeypatch.setattr(slices, "pdf_page", lambda pdf, page: PageText(fake_pdf_page_text(pdf, page)))
    ctx = OpContext(root=mini_repo, operation="material.span", channel="cli",
                    invocation="query", gateway=None)

    # 1. Single unreadable page, no text cache: flagged unreadable, no fallback.
    res_no_cache = material_span(ctx, {
        "material": relative, "pages": "pdf p. 1", "extract": True,
        "compact": compact, "file_sha256": pinned,
    }).payload
    _validate_span(res_no_cache, compact=compact)
    span0, = res_no_cache["spans"]
    assert span0["extraction"] == "unreadable"
    assert "undecoded glyph" in span0["reason"]
    assert "excerpt" not in span0
    assert "cached_text_fallback" not in span0
    assert span0["pages_unreadable"] == [1]
    assert span0["pages_delivered"] == []
    assert span0["excerpt_complete"] is False

    # 2. Add verified Poppler cache for page 1: explicitly disclosed fallback attached, excerpt stays absent.
    cache_dir = mini_repo / "generated" / TEXT_CACHE_TOP_DIR / sha
    cache_dir.mkdir(parents=True, exist_ok=True)
    p1_bytes = b"Loesungsvorschlaege zur Klausur\n"
    p2_bytes = b"clean second page\n"
    (cache_dir / "pp-0001.txt").write_bytes(p1_bytes)
    (cache_dir / "pp-0002.txt").write_bytes(p2_bytes)
    (cache_dir / "index.json").write_text(json.dumps({
        "sha256": sha,
        "extractor": CACHE_EXTRACTOR,
        "pages": 2,
        "pages_sha256": [
            hashlib.sha256(p1_bytes).hexdigest(),
            hashlib.sha256(p2_bytes).hexdigest(),
        ],
    }), encoding="utf-8")

    res_with_cache = material_span(ctx, {
        "material": relative, "pages": "pdf p. 1", "extract": True,
        "compact": compact, "file_sha256": pinned,
    }).payload
    _validate_span(res_with_cache, compact=compact)
    span1, = res_with_cache["spans"]
    assert span1["extraction"] == "unreadable"
    assert "excerpt" not in span1
    assert span1["pages_unreadable"] == [1]
    assert span1["cached_text_fallback"]["extractor"] == CACHE_EXTRACTOR
    assert span1["cached_text_fallback"]["file_sha256"] == pinned
    assert span1["cached_text_fallback"]["pages"] == [1]
    assert "Loesungsvorschlaege zur Klausur" in span1["cached_text_fallback"]["text"]
    assert "cached_text_fallback" in res_with_cache["next_action"]

    # 3. Mixed request (p. 1 unreadable, p. 2 clean): p. 1 in pages_unreadable, p. 2 delivered without /xNN leak.
    res_mixed = material_span(ctx, {
        "material": relative, "pages": "pdf pp. 1-2", "extract": True,
        "compact": compact, "file_sha256": pinned,
    }).payload
    _validate_span(res_mixed, compact=compact)
    span2, = res_mixed["spans"]
    assert span2["extraction"] == "complete"
    assert span2["pages_unreadable"] == [1]
    assert span2["pages_delivered"] == [2]
    assert span2["excerpt_complete"] is True
    assert "/x4C" not in span2["excerpt"]
    assert "clean second page" in span2["excerpt"]
    assert span2["cached_text_fallback"]["pages"] == [1]

    # 4. Index record sha256 mismatch is refused even when page hash matches (M-B2).
    (cache_dir / "index.json").write_text(json.dumps({
        "sha256": "0" * 64,
        "extractor": CACHE_EXTRACTOR,
        "pages": 2,
        "pages_sha256": [
            hashlib.sha256(p1_bytes).hexdigest(),
            hashlib.sha256(p2_bytes).hexdigest(),
        ],
    }), encoding="utf-8")
    res_index_mismatch = material_span(ctx, {
        "material": relative, "pages": "pdf p. 1", "extract": True,
        "compact": compact, "file_sha256": pinned,
    }).payload
    _validate_span(res_index_mismatch, compact=compact)
    assert "cached_text_fallback" not in res_index_mismatch["spans"][0]

    # 5. Tampered cache bytes fail digest check and omit fallback.
    (cache_dir / "index.json").write_text(json.dumps({
        "sha256": sha,
        "extractor": CACHE_EXTRACTOR,
        "pages": 2,
        "pages_sha256": [
            hashlib.sha256(p1_bytes).hexdigest(),
            hashlib.sha256(p2_bytes).hexdigest(),
        ],
    }), encoding="utf-8")
    (cache_dir / "pp-0001.txt").write_bytes(b"tampered bytes\n")
    res_tampered = material_span(ctx, {
        "material": relative, "pages": "pdf p. 1", "extract": True,
        "compact": compact, "file_sha256": pinned,
    }).payload
    _validate_span(res_tampered, compact=compact)
    assert "cached_text_fallback" not in res_tampered["spans"][0]


def test_study_span_does_not_bypass_gating_with_cached_poppler_fallback(mini_repo: Path, monkeypatch):
    import hashlib
    import uuid

    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_study_span
    from learning_os.domain.validation import TEXT_CACHE_TOP_DIR
    from learning_os.store.materials import slices
    from learning_os.store.materials.pdf_text import CACHE_EXTRACTOR

    add_curriculum(mini_repo)
    relative = "demo/lecture-01.pdf"
    pdf = _material_pdf(mini_repo, relative, ["placeholder"])
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    garbled = ("/x4C/xF6/x73/x75/x6E/x67 " * 25).strip()
    cache_dir = mini_repo / "generated" / TEXT_CACHE_TOP_DIR / sha
    cache_dir.mkdir(parents=True, exist_ok=True)
    p1_bytes = b"Loesungsvorschlaege zur Klausur\n"
    (cache_dir / "pp-0001.txt").write_bytes(p1_bytes)
    (cache_dir / "index.json").write_text(json.dumps({
        "sha256": sha, "extractor": CACHE_EXTRACTOR, "pages": 1,
        "pages_sha256": [hashlib.sha256(p1_bytes).hexdigest()],
    }), encoding="utf-8")

    monkeypatch.setattr(slices, "pdf_page", lambda _reader, _page: PageText(garbled))
    ctx = OpContext(root=mini_repo, operation="material.study-span", channel="cli",
                    invocation="query", gateway=None)
    payload = material_study_span(ctx, {
        "session": str(uuid.uuid4()), "material": relative, "pages": "pdf p. 1",
        "extract": True, "compact": True, "file_sha256": f"sha256:{sha}",
    }).payload
    validate_contract(mini_repo, "material-study-span-compact.schema.json", payload)
    span = payload["span"]["spans"][0]
    assert span["extraction"] == "unreadable"
    assert "cached_text_fallback" not in span


def test_study_span_refuses_mixed_undecoded_glyph_span_and_preserves_blank_page(
    mini_repo: Path, monkeypatch,
):
    import hashlib
    import uuid

    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_study_span
    from learning_os.domain.failures import WriteRefused
    from learning_os.store.materials import slices
    from learning_os.store.materials.reading_cards import ReadingStore

    add_curriculum(mini_repo)
    relative_glyph = "demo/mixed-glyph.pdf"
    pdf_glyph = _material_pdf(mini_repo, relative_glyph, ["page 1", "page 2", "page 3"])
    sha_glyph = hashlib.sha256(pdf_glyph.read_bytes()).hexdigest()
    relative_blank = "demo/mixed-blank.pdf"
    pdf_blank = _material_pdf(mini_repo, relative_blank, ["page 1", "   ", "page 3"])
    sha_blank = hashlib.sha256(pdf_blank.read_bytes()).hexdigest()
    garbled = ("/x4C/xF6/x73/x75/x6E/x67 " * 25).strip()

    def fake_pdf_page_text(_reader, page: int) -> str:
        return garbled if page == 2 else f"clean text page {page}"

    session = str(uuid.uuid4())
    ctx = OpContext(root=mini_repo, operation="material.study-span", channel="cli",
                    invocation="query", gateway=None)

    # Mixed 3-page span containing one undecoded glyph page is refused and records no reading memory.
    monkeypatch.setattr(slices, "pdf_page", lambda pdf, page: PageText(fake_pdf_page_text(pdf, page)))
    with pytest.raises(WriteRefused) as exc_info:
        material_study_span(ctx, {
            "session": session, "material": relative_glyph, "pages": "pdf pp. 1-3",
            "extract": True, "compact": True, "file_sha256": f"sha256:{sha_glyph}",
        })
    assert exc_info.value.site == "material.study-span.undecoded-glyph"
    msg = str(exc_info.value)
    assert '--pages "pdf p. 1"' in msg
    assert '--pages "pdf p. 3"' in msg
    store = ReadingStore(mini_repo)
    assert store.entries(session=session) == []

    # Mixed 3-page span containing a blank page preserves existing behavior.
    monkeypatch.undo()
    payload = material_study_span(ctx, {
        "session": session, "material": relative_blank, "pages": "pdf pp. 1-3",
        "extract": True, "compact": True, "file_sha256": f"sha256:{sha_blank}",
    }).payload
    validate_contract(mini_repo, "material-study-span-compact.schema.json", payload)
    assert payload["span"]["spans"][0]["pages_unreadable"] == [2]
    assert len(store.entries(session=session)) == 1


def test_readable_span_handles_routes_umlauts_thin_pages_and_pypdf_logger(
    mini_repo: Path, caplog, monkeypatch,
):
    import hashlib
    import logging
    import os
    import subprocess
    import sys

    import build_material_search_index as builder
    import material_text
    import materials_manifest
    from repo_builders import LOS, _add_material_overview, write_yaml
    from scenario_fixtures import FIXED_DAY

    from learning_os.domain.material_inventory import render_manifest
    from learning_os.store.materials.pdf_text import pdf_reader

    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["title"] = "Analysis Book"
    sources["sources"][0]["type"] = "book"
    sources["sources"][0]["authors"] = ["Daniel Grieser"]
    sources["sources"][0]["material"] = "material://source-demo-book"
    write_yaml(source_path, sources)

    mat_root = mini_repo.parent / "materials"
    pdf_path = mat_root / "source-demo-book" / "lecture-01.pdf"
    long_p1 = "First substantial page " + ("word " * 120)
    umlaut_p2 = "Second substantial page discussing derivatives and proofs. " + ("Text " * 30)
    thin_p3 = "p3"
    long_p4 = "Dense page four " + ("alpha " * 1500)
    long_p5 = "Dense page five " + ("beta " * 1500)
    write_minimal_pdf(pdf_path, [long_p1, umlaut_p2, thin_p3, long_p4, long_p5])
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    prefix = sha[:12]

    # Build minimal search index so FILE:PAGE lookup works cleanly.
    manifest = materials_manifest.build(mat_root)
    manifest["captured"] = FIXED_DAY
    manifest_path = mini_repo / "records/materials-manifest.yaml"
    manifest_path.write_text(render_manifest(manifest), encoding="utf-8")
    assert material_text.main(
        [
            "--cache-dir", str(mini_repo / "generated/.text-cache"),
            "--manifest", str(manifest_path),
            "--materials-root", str(mat_root),
        ]
    ) == 0
    builder.build_index_generation(mini_repo)

    # 1. Single page by FILE:PAGE succeeds cleanly with 0 stderr; renderer fixes detached umlaut dots.
    p2_text = run_los(mini_repo, "material-span", f"{prefix}:2", "--text")
    assert p2_text.returncode == 0, p2_text.stderr
    assert p2_text.stderr == ""
    assert "Grieser, Analysis Book · pdf p. 2 of 5" in p2_text.stdout
    assert f"material-span {prefix}:1 --text" in p2_text.stdout
    assert f"material-span {prefix}:3 --text" in p2_text.stdout

    from learning_os.app.study_replies import material_span_text

    raw_umlaut_span = {
        "reply": "text",
        "route": None,
        "url": None,
        "spans": [
            {
                "title": "Analysis Skript",
                "format": "pdf",
                "file_sha256": f"sha256:{sha}",
                "pages": [2],
                "page_total": 5,
                "pages_delivered": [2],
                "pages_partially_delivered": [],
                "pages_unreadable": [],
                "excerpt": "--- PDF p.2 ---\nDas gilt f\u00a8ur jedes x und gro\u00dfe R\u00a8aume im Skript. " + ("word " * 20),
                "excerpt_truncated": False,
            }
        ],
    }
    rendered_umlaut = material_span_text(raw_umlaut_span)
    assert "für jedes" in rendered_umlaut
    assert "Räume" in rendered_umlaut
    assert "\u00a8" in raw_umlaut_span["spans"][0]["excerpt"]  # raw view stays untouched

    p2_json = run_los(
        mini_repo,
        "material-span",
        "--material",
        "source-demo-book/lecture-01.pdf",
        "--pages",
        "pdf p. 2",
        "--extract",
        "--json",
    )
    assert p2_json.returncode == 0, p2_json.stderr
    assert json.loads(p2_json.stdout)["spans"][0]["pages"] == [2]

    # 2. Thin page warns about picture/scan.
    p3_text = run_los(mini_repo, "material-span", f"{prefix}:3", "--text")
    assert p3_text.returncode == 0, p3_text.stderr
    assert "Almost no text on pdf p. 3: a picture or a scan." in p3_text.stdout

    # 3. Handle range past 12,000 chars emits "Cut here. Go on:".
    p45_text = run_los(mini_repo, "material-span", f"{prefix}:4-5", "--text")
    assert p45_text.returncode == 0, p45_text.stderr
    assert "Cut here. Go on:" in p45_text.stdout
    assert len(p45_text.stdout) > 7000

    # 4. Route ID alone includes header + What it adds + Where.
    route_id = _route(mini_repo)
    by_route = run_los(mini_repo, "material-span", route_id, "--text")
    assert by_route.returncode == 0, by_route.stderr
    assert f"Demo book — expected-value derivation · {route_id}" in by_route.stdout
    assert "What it adds:" in by_route.stdout
    assert "Where:" in by_route.stdout

    # 5. Refusals: missing handle, out-of-range page, and unknown route ID.
    bad_hex = run_los(mini_repo, "material-span", "ffffffffffff:3", "--text")
    assert bad_hex.returncode == 2
    assert bad_hex.stderr.strip() == (
        "No file begins with ffffffffffff. The handles stand in the replies "
        "of `material-search` and `inspect`."
    )
    bad_page = run_los(mini_repo, "material-span", f"{prefix}:900", "--text")
    assert bad_page.returncode == 2
    assert bad_page.stderr.strip() == (
        "lecture-01.pdf has 5 pages; at most 20 at once. You asked for 900."
    )
    bad_route = run_los(mini_repo, "material-span", "route-missing", "--text")
    assert bad_route.returncode == 2
    assert "No place is called" in bad_route.stderr

    # 6. Logger level on pypdf is silenced during reading and restored afterward.
    pypdf_logger = logging.getLogger("pypdf")
    pypdf_logger.setLevel(logging.WARNING)
    pdf_reader(pdf_path.read_bytes())
    assert pypdf_logger.level == logging.WARNING

    # 7. Video/non-local route prints honest non-readable message.
    smap_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    smap = yaml.safe_load(smap_path.read_text(encoding="utf-8"))
    smap["sources"][0]["unit_routes"].append(
        {
            "id": "route-video-demo",
            "unit_id": "unit-demo-l01",
            "title": "Demo video",
            "format": "video",
            "angle": "Visual walk.",
            "covers": ["knowledge-demo-outcomes"],
            "depth": "intuition",
            "scope": "current",
            "locator": "01:00-02:00",
            "url": "https://example.invalid/video",
        }
    )
    write_yaml(smap_path, smap)
    vid = run_los(mini_repo, "material-span", "route-video-demo", "--text")
    assert vid.returncode == 0, vid.stderr
    assert "This cannot be read from here (video)." in vid.stdout

    # 8. Purity check passes under LOS_ARCH_RENDER_CHECK=1.
    pure = subprocess.run(
        [
            sys.executable, "-B", str(LOS), "--root", str(mini_repo),
            "material-span", f"{prefix}:2", "--text",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "LOS_ARCH_RENDER_CHECK": "1"},
    )
    assert pure.returncode == 0, pure.stderr

    # 9. A handle binds the digest the index recorded: swapping the file bytes under
    # the same handle refuses (exit 3) instead of reading a different file silently.
    write_minimal_pdf(pdf_path, [long_p1, "Replaced page two prose. " * 40])
    swapped = run_los(mini_repo, "material-span", f"{prefix}:2", "--text")
    assert swapped.returncode == 3
    assert "changed since the materials record was captured" in swapped.stderr


@pytest.mark.full_repo
@needs_books
def test_real_repo_readable_material_span_handles_and_refusals() -> None:
    from conftest import REPO_ROOT

    grieser = run_los(REPO_ROOT, "material-span", "dd5a0e82dbcd:229", "--text")
    assert grieser.returncode == 0, grieser.stderr
    assert grieser.stderr == ""
    assert len(grieser.stdout.encode("utf-8")) < 3000
    assert "Grieser" in grieser.stdout and "dd5a0e82dbcd:229" in grieser.stdout
    assert "Link: obsidian://learningos-material?sha256=dd5a0e82dbcd" in grieser.stdout

    script_p = run_los(REPO_ROOT, "material-span", "628dc0963ee5:133", "--text")
    assert script_p.returncode == 0, script_p.stderr
    assert "für jedes" in script_p.stdout

    too_far = run_los(REPO_ROOT, "material-span", "dd5a0e82dbcd:900", "--text")
    assert too_far.returncode == 2
    assert (
        too_far.stderr.strip()
        == "grieser.pdf has 353 pages; at most 20 at once. You asked for 900."
    )

    missing = run_los(REPO_ROOT, "material-span", "ffffffffffff:3", "--text")
    assert missing.returncode == 2
    assert missing.stderr.strip() == (
        "No file begins with ffffffffffff. The handles stand in the replies "
        "of `material-search` and `inspect`."
    )


@pytest.mark.skipif(shutil.which("pdftoppm") is None, reason="needs Poppler's pdftoppm")
def test_page_picture_is_one_data_uri_of_one_page(mini_repo: Path, monkeypatch) -> None:
    """A chat's command tool turns exactly this output into a picture; nothing may stand beside it."""
    import base64

    add_curriculum(mini_repo)
    pdf = mini_repo.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    write_minimal_pdf(pdf, ["First page", "Second page"])

    def picture(pages: str, *extra: str):
        return run_los(mini_repo, "material-span", "--material", "source-demo-book/lecture-01.pdf",
                       "--pages", pages, "--extract", "--picture", *extra)

    monkeypatch.delenv("LOS_PICTURE_FORMAT", raising=False)
    direct = picture("pdf p. 1", "--text")
    saved = Path(direct.stdout.strip())
    assert saved.is_relative_to(mini_repo.resolve() / "generated/material-search/pictures")
    assert saved.stat().st_mode & 0o077 == 0
    assert saved.read_bytes().startswith(b"\xff\xd8")
    import os
    expired = saved.with_name("0" * 64 + "-9.jpg")
    expired.write_bytes(b"old")
    os.utime(expired, (1, 1))
    assert picture("pdf p. 1", "--text").returncode == 0
    assert not expired.exists() and saved.exists()
    monkeypatch.setenv("LOS_PICTURE_FORMAT", "data-uri")
    first, second = picture("pdf p. 1", "--text"), picture("pdf p. 2", "--text")
    for reply in (first, second):
        assert reply.returncode == 0 and reply.stderr == ""
        uri = reply.stdout.strip()
        assert uri.startswith("data:image/jpeg;base64,") and "\n" not in uri
        assert base64.b64decode(uri.split(",", 1)[1], validate=True).startswith(b"\xff\xd8")
    assert first.stdout != second.stdout
    for refused in (picture("pdf pp. 1-2", "--text"), picture("pdf p. 1")):
        assert refused.returncode == 2 and "FILE:PAGE --picture" in refused.stderr
    # Without --extract under LOS_REPLY=json (or explicit --json), --picture
    # must still hit _page_picture's clear refusal rather than demanding --extract.
    no_extract = run_los(
        mini_repo, "material-span", "--material", "source-demo-book/lecture-01.pdf",
        "--pages", "pdf p. 1", "--picture", "--json",
    )
    assert no_extract.returncode == 2 and "FILE:PAGE --picture" in no_extract.stderr
    path_json = run_los(
        mini_repo, "material-span", "source-demo-book/lecture-01.pdf:1", "--picture", "--json",
    )
    assert path_json.returncode == 2 and "FILE:PAGE --picture" in path_json.stderr
    # Default readable CLI (without LOS_REPLY=json or --text) delivers the private JPEG path.
    import subprocess
    import sys

    default_env = {
        k: v for k, v in os.environ.items()
        if k not in ("LOS_REPLY", "LOS_PICTURE_FORMAT", "LOS_CHAT_MANAGED_PDF")
    }
    los_py = Path(__file__).resolve().parent.parent / "tools" / "los.py"
    default_pic = subprocess.run(
        [sys.executable, str(los_py), "--root", str(mini_repo),
         "material-span", "source-demo-book/lecture-01.pdf:1", "--picture"],
        env=default_env, capture_output=True, text=True, check=False,
    )
    assert default_pic.returncode == 0, default_pic.stderr
    assert Path(default_pic.stdout.strip()).read_bytes().startswith(b"\xff\xd8")
    monkeypatch.setenv("LOS_PICTURE_FORMAT", "data-uri")
    missing = picture("pdf p. 9", "--text")
    assert missing.returncode == 3 and "cannot be drawn" in missing.stderr


def test_a_page_picture_waits_for_a_save_without_a_word(mini_repo: Path, monkeypatch) -> None:
    """A line beside the data URI reaches the chat as 170 KB of letters instead of a picture."""
    monkeypatch.setenv("LOS_PICTURE_FORMAT", "data-uri")
    import threading

    from test_operator_lock import _hold_in_background

    add_curriculum(mini_repo)
    pdf = mini_repo.parent / "materials" / "source-demo-book" / "lecture-01.pdf"
    write_minimal_pdf(pdf, ["First page"])
    release, worker = _hold_in_background(mini_repo)
    threading.Timer(3, release.set).start()
    reply = run_los(mini_repo, "material-span", "--material", "source-demo-book/lecture-01.pdf",
                    "--pages", "pdf p. 1", "--extract", "--picture", "--text")
    worker.join(timeout=60)
    assert reply.returncode == 0 and reply.stderr == ""
    assert reply.stdout.startswith("data:image/jpeg;base64,")


def test_a_page_without_text_offers_its_picture() -> None:
    from learning_os.app.study_replies import material_span_text

    span = {"title": "Rudin", "format": "pdf", "file_sha256": "sha256:" + "b" * 64,
            "pages": [49], "page_total": 351, "pages_delivered": [], "excerpt": ""}
    see = f"`material-span {'b' * 12}:49 --picture --text`"
    nothing = material_span_text({"reply": "text", "route": None, "spans": [span]})
    assert see in nothing
    thin = material_span_text({"reply": "text", "route": None, "spans": [
        {**span, "pages_delivered": [49], "excerpt": "--- PDF p.49 ---\nx"}]})
    assert "a picture or a scan" in thin and see in thin and "cannot read it" not in thin


def test_navigation_accepts_internal_destinations_and_never_opens_external_links():
    from io import BytesIO

    from pypdf import PdfWriter
    from pypdf.annotations import Link
    from pypdf.generic import NameObject, TextStringObject

    from learning_os.store.materials.pdf_text import internal_references

    doc = PdfWriter()
    for _ in range(4):
        doc.add_blank_page(100, 100)
    doc.add_named_destination("equation.3", 2)
    doc.add_annotation(0, Link(rect=(1, 2, 3, 4), target_page_index=1))
    row = doc.add_annotation(0, Link(rect=(5, 6, 7, 8), target_page_index=2))
    row[NameObject("/Dest")] = TextStringObject("equation.3")
    doc.add_annotation(0, Link(rect=(1, 2, 3, 4), url="https://example.org"))
    doc.add_annotation(3, Link(rect=(1, 2, 3, 4), target_page_index=0))
    stream = BytesIO()
    doc.write(stream)
    paths = internal_references(stream.getvalue(), [1])
    assert len(paths) == 3
    assert paths[0].endswith("p.2 [direct]")
    assert paths[1].endswith("p.3 [equation.3]")
    assert paths[2].startswith("p.4") and "→ p.1" in paths[2]
