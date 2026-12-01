"""Real parser, byte-snapshot and exact-place evidence in disposable materials."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from repo_builders import add_curriculum, write_minimal_pdf, write_yaml

from learning_os.domain.verbatim import Quote
from learning_os.store.loader import load_repo
from learning_os.store.materials import anchors
from learning_os.store.materials.anchors import AnchorError, AnchorReader, RouteMaterial

TEXT = "The expected value is the probability weighted sum of the possible outcomes."
OTHER = "A different chapter explains conditional distributions and independence."
URI = "material://source-demo-book/"


@pytest.fixture
def material_world(mini_repo):
    add_curriculum(mini_repo)
    registry = mini_repo / "sources/sources.yaml"
    data = yaml.safe_load(registry.read_text())
    data["sources"][0]["material"] = URI
    write_yaml(registry, data)
    folder = mini_repo.parent / "materials/source-demo-book"
    write_minimal_pdf(folder / "book.pdf", [TEXT, OTHER])
    write_minimal_pdf(folder / "other.pdf", [OTHER])
    manifest = {f"source-demo-book/{path.name}": {
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for path in folder.iterdir()}
    return mini_repo, folder, manifest


def reader(world):
    root, _, manifest = world
    return AnchorReader(load_repo(root), manifest)


def route(**changes):
    return replace(RouteMaterial("route-test", "source-demo-book",
                                 "book.pdf, PDF pp. 1-2", URI + "book.pdf"), **changes)


def test_right_file_page_and_digest(material_world):
    proof = reader(material_world).verify_quote(route(), Quote(URI + "book.pdf", TEXT, page=1))
    assert proof.manifest_path == "source-demo-book/book.pdf"
    assert proof.quote_sha256.startswith("sha256:")
    assert proof.trail.startswith("quote:" + URI + "book.pdf#p1 sha256:")
    assert TEXT not in proof.trail


@pytest.mark.parametrize(("quote", "message"), [
    (Quote(URI + "other.pdf", OTHER, page=1), "wrong file"),
    (Quote(URI + "book.pdf", TEXT, page=3), "locator span"),
    (Quote(URI + "book.pdf", OTHER, page=1), "not found"),
    (Quote(URI + "book.pdf", TEXT, window="00:00-00:30"), "explicit page"),
])
def test_wrong_file_page_or_quote_refuses(material_world, quote, message):
    with pytest.raises(AnchorError, match=message):
        reader(material_world).verify_quote(route(), quote)


def test_page_beyond_file_and_page_outside_own_span(material_world):
    with pytest.raises(AnchorError, match="outside this 2-page file"):
        reader(material_world).verify_quote(route(locator="book.pdf"),
                                            Quote(URI + "book.pdf", TEXT, page=3))
    with pytest.raises(AnchorError, match="locator span"):
        reader(material_world).verify_quote(route(locator="book.pdf, PDF p. 2"),
                                            Quote(URI + "book.pdf", TEXT, page=1))


def test_quote_can_cross_one_page_break(material_world):
    quote = Quote(URI + "book.pdf", TEXT[-30:] + " " + OTHER[:35], page=1, page_end=2)
    assert reader(material_world).verify_quote(route(), quote).place == "p1-2"


@pytest.mark.parametrize(("quote", "message"), [
    (Quote(URI + "book.pdf", TEXT, page=2, page_end=1), "invalid quotation page range"),
    (Quote(URI + "book.pdf", TEXT, page=1, page_end=3), "invalid quotation page range"),
    (Quote(URI + "book.pdf", TEXT, page=0), "positive page number"),
])
def test_directly_constructed_bad_page_ranges_refuse(material_world, quote, message):
    with pytest.raises(AnchorError, match=message):
        reader(material_world).verify_quote(route(), quote)


def test_manifest_digest_mismatch_refuses(material_world):
    material_world[2]["source-demo-book/book.pdf"]["sha256"] = "0" * 64
    with pytest.raises(AnchorError, match="digest differs"):
        reader(material_world).verify_quote(route(), Quote(URI + "book.pdf", TEXT, page=1))


def test_unmounted_and_unresolved_local_material_are_explicit(material_world):
    root, folder, _ = material_world
    observed = reader(material_world)
    assert observed.materials(route(vault_path="", locator="missing.pdf")).kind == "local-unresolved"
    folder.rename(folder.with_name("unmounted-source"))
    assert observed.materials(route()).kind == "local-unresolved"
    root.parent.joinpath("materials").rename(root.parent / "offline-materials")
    assert observed.materials(route()).kind == "offline"
    with pytest.raises(AnchorError, match="offline"):
        observed.verify_quote(route(), Quote(URI + "book.pdf", TEXT, page=1))


def test_removing_binding_or_ambiguous_locator_cannot_downgrade_local_claim(material_world):
    observed = reader(material_world)
    before = route()
    for after in (route(vault_path="", locator=""),
                  route(vault_path="", locator="book.pdf through other.pdf")):
        assert observed.materials(after, before).kind == "local-unresolved"
        with pytest.raises(AnchorError, match="cannot downgrade"):
            observed.verify_quote(after, Quote(URI + "book.pdf", TEXT, page=1), before)


def test_partial_multi_file_resolution_refuses_even_a_correct_quote(material_world):
    observed = reader(material_world)
    partial = route(vault_path="", locator="book.pdf, PDF p. 1; missing.pdf, PDF p. 1")
    assert observed.materials(partial).kind == "local-unresolved"
    with pytest.raises(AnchorError, match="cannot downgrade"):
        observed.verify_quote(partial, Quote(URI + "book.pdf", TEXT, page=1))


def test_multi_file_page_span_belongs_to_the_named_file(material_world):
    both = route(vault_path="", locator="book.pdf, PDF p. 1; other.pdf, PDF p. 2")
    with pytest.raises(AnchorError, match="locator span"):
        reader(material_world).verify_quote(both, Quote(URI + "other.pdf", OTHER, page=1))


def test_disjoint_locator_refuses_a_quote_in_the_gap(material_world):
    _, folder, manifest = material_world
    write_minimal_pdf(folder / "book.pdf", [TEXT] * 10)
    manifest["source-demo-book/book.pdf"]["sha256"] = hashlib.sha256((folder / "book.pdf").read_bytes()).hexdigest()
    selected = route(locator="book.pdf pp. 1-2, pp. 9-10")
    with pytest.raises(AnchorError, match="locator span"):
        reader(material_world).verify_quote(selected, Quote(URI + "book.pdf", TEXT, page=5))
    assert reader(material_world).verify_quote(selected, Quote(URI + "book.pdf", TEXT, page=9))


@pytest.mark.parametrize("names", [("book.pdf", "lecture_book.pdf"), ("a/book.pdf", "b/book.pdf")])
def test_multi_file_anchor_matches_exact_relative_path(material_world, names):
    _, folder, manifest = material_world
    for name in names:
        write_minimal_pdf(folder / name, [TEXT, OTHER])
        manifest["source-demo-book/" + name] = {"sha256": hashlib.sha256((folder / name).read_bytes()).hexdigest()}
    selected = route(vault_path="", locator=f"{names[0]} p. 1; {names[1]} p. 2")
    assert reader(material_world).verify_quote(selected, Quote(URI + names[0], TEXT, page=1))
    with pytest.raises(AnchorError, match="locator span"):
        reader(material_world).verify_quote(selected, Quote(URI + names[1], TEXT, page=1))


def test_no_text_fallback_needs_explicit_place_and_note(material_world):
    _, folder, manifest = material_world
    write_minimal_pdf(folder / "book.pdf", [""])
    manifest["source-demo-book/book.pdf"]["sha256"] = hashlib.sha256((folder / "book.pdf").read_bytes()).hexdigest()
    observed = reader(material_world)
    with pytest.raises(AnchorError, match="no text layer"):
        observed.verify_quote(route(), Quote(URI + "book.pdf", TEXT, page=1))
    for page, note in ((None, "reviewed image page"), (1, ""), (True, "reviewed image page")):
        with pytest.raises(AnchorError):
            observed.verify_unreadable(route(), "source-demo-book/book.pdf", note, page)
    proof = observed.verify_unreadable(route(), "source-demo-book/book.pdf", "reviewed image page", 1)
    assert proof.place == "p1" and not proof.quote_sha256


def test_parser_failure_is_never_the_no_text_fallback(material_world):
    _, folder, manifest = material_world
    (folder / "book.pdf").write_bytes(b"broken PDF bytes")
    manifest["source-demo-book/book.pdf"]["sha256"] = hashlib.sha256(b"broken PDF bytes").hexdigest()
    with pytest.raises(AnchorError, match="cannot be parsed"):
        reader(material_world).verify_unreadable(route(), "source-demo-book/book.pdf", "inspected", 1)


def test_readable_pdf_cannot_use_manifest_only_evidence(material_world):
    with pytest.raises(AnchorError, match="readable and requires"):
        reader(material_world).verify_unreadable(route(), "source-demo-book/book.pdf", "inspected", 1)


def test_unsupported_format_has_explicit_digest_bound_fallback(material_world):
    _, folder, manifest = material_world
    (folder / "lesson.ipynb").write_bytes(b'{"cells": []}')
    manifest["source-demo-book/lesson.ipynb"] = {"sha256": hashlib.sha256(b'{"cells": []}').hexdigest()}
    notebook = route(vault_path=URI + "lesson.ipynb", locator="lesson.ipynb")
    observed = reader(material_world)
    assert observed.verify_unreadable(notebook, "source-demo-book/lesson.ipynb", "inspected externally").place == "unsupported-format"
    with pytest.raises(AnchorError, match="wrong file"):
        observed.verify_unreadable(notebook, "source-demo-book/book.pdf", "inspected externally")


def _transcript(world, *, video_id="video-demo"):
    _, folder, manifest = world
    content = (f"- video_id: `{video_id}`\n- duration: 20:00\n- window: 30s\n\n"
               f"[00:00] {TEXT}\n[00:30] {OTHER}\n[15:00] {TEXT}\n").encode()
    path = folder / "transcript.md"
    path.write_bytes(content)
    manifest["source-demo-book/transcript.md"] = {"sha256": hashlib.sha256(content).hexdigest()}
    return URI + "transcript.md"


def test_transcript_window_and_explicit_authority_fallback(material_world):
    ref = _transcript(material_world)
    video = route(vault_path="", locator="Video section 00:00-00:30", url="https://youtu.be/video-demo")
    proof = reader(material_world).verify_quote(video, Quote(ref, TEXT, window="00:00-00:30"))
    assert proof.place == "t00:00-00:30"
    assert "lang=en" in proof.trail


@pytest.mark.parametrize("window", ["00:00-06:00", "15:00-15:30", "19:30-20:30", "00:01-00:31"])
def test_transcript_rejects_wide_distant_outside_or_off_grid_windows(material_world, window):
    ref = _transcript(material_world)
    video = route(vault_path=ref, locator="transcript.md, video 00:00-00:30", url="https://youtu.be/video-demo")
    with pytest.raises(AnchorError):
        reader(material_world).verify_quote(video, Quote(ref, TEXT, window=window))


def test_transcript_video_identity_must_match(material_world):
    ref = _transcript(material_world, video_id="different-video")
    video = route(vault_path="", locator="00:00-00:30", url="https://youtube.com/watch?v=video-demo")
    with pytest.raises(AnchorError, match="video_id differs"):
        reader(material_world).verify_quote(video, Quote(ref, TEXT, window="00:00-00:30"))


def test_replacement_during_extraction_is_detected(material_world, monkeypatch):
    _, folder, _ = material_world
    original = anchors.pdf_page_text

    def replace_after_extract(pdf, page):
        text = original(pdf, page)
        write_minimal_pdf(folder / "book.pdf", [OTHER])
        return text

    monkeypatch.setattr(anchors, "pdf_page_text", replace_after_extract)
    with pytest.raises(AnchorError, match="changed during admission"):
        reader(material_world).verify_quote(route(), Quote(URI + "book.pdf", TEXT, page=1))


def test_apply_uses_a_new_observation_and_refuses_changed_bytes(material_world):
    _, folder, _ = material_world
    assert reader(material_world).verify_quote(route(), Quote(URI + "book.pdf", TEXT, page=1))
    write_minimal_pdf(folder / "book.pdf", [OTHER])
    with pytest.raises(AnchorError, match="digest differs"):
        reader(material_world).verify_quote(route(), Quote(URI + "book.pdf", TEXT, page=1))


def test_unique_file_is_read_and_parsed_once_per_request(material_world, monkeypatch):
    _, folder, _ = material_world
    counts = {"read": 0, "parse": 0, "page": 0}
    original_open, original_reader, original_page = Path.open, anchors.pdf_reader, anchors.pdf_page_text

    def opened(path, *args, **kwargs):
        if path == (folder / "book.pdf").resolve():
            counts["read"] += 1
        return original_open(path, *args, **kwargs)

    def parsed(content):
        counts["parse"] += 1
        return original_reader(content)

    def page_text(pdf, page):
        counts["page"] += 1
        return original_page(pdf, page)

    observed = reader(material_world)
    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(anchors, "pdf_reader", parsed)
    monkeypatch.setattr(anchors, "pdf_page_text", page_text)
    for page, text in ((1, TEXT), (1, TEXT), (2, OTHER)):
        observed.verify_quote(route(), Quote(URI + "book.pdf", text, page=page))
    assert counts == {"read": 1, "parse": 1, "page": 2}


def _patch_world(root):
    from repo_builders import SLICED_LECTURE_TEXT, _sliced_route, _sliced_unit

    from learning_os.app.validation_service import collect
    from learning_os.store.warning_baseline import write_baseline

    _sliced_unit(root, [_sliced_route("route-test", "lecture-01.pdf")])
    write_baseline(root, collect(root)[0], "route patch claim fixture")
    return {"claim_id": "covers:route-test", "evidence": [{
        "kind": "quote", "ref": URI + "lecture-01.pdf", "page": 1, "text": SLICED_LECTURE_TEXT}]}


def test_route_patch_material_change_requires_evidence_before_writing(mini_repo):
    import json

    from repo_builders import run_los

    from learning_os.store.fingerprint import canonical_fingerprint

    _patch_world(mini_repo)
    before = canonical_fingerprint(mini_repo)
    result = run_los(mini_repo, "route-patch", "unit-demo-l01", "route-test", "--changes",
                     json.dumps({"locator": "lecture-01.pdf, PDF p. 1"}), "--check")
    assert result.returncode == 1
    assert "without claim evidence" in result.stderr
    assert "claim_evidence scaffold (unfilled)" in result.stderr
    assert '"ref": "material://source-demo-book/lecture-01.pdf"' in result.stderr
    assert canonical_fingerprint(mini_repo) == before
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


@pytest.mark.parametrize("field", ["locator", "angle"])
def test_route_patch_uses_shared_admission_guard_and_atomic_lineage(mini_repo, field):
    import json

    from gateway_helpers import approved_v2_envelope, run_v2_capability
    from repo_builders import SLICED_LECTURE_TEXT, run_los

    from learning_os.derive.semantics.claim_status import observe_claims
    from learning_os.derive.semantics.lineage import (
        dump_ledger,
        emit_route_covers,
        load_ledger,
        route_content_digest,
    )

    evidence = _patch_world(mini_repo)
    changes = {field: "lecture-01.pdf, PDF p. 1" if field == "locator" else "A reviewed sharper angle."}
    if field == "angle":
        repo = load_repo(mini_repo)
        row = repo.module_source_maps["module-demo"]["sources"][0]["unit_routes"][0]
        prior = emit_route_covers(route_id="route-test", covers=row["covers"], read_revisions={},
                                 judged_by="prior", admitted_by={"request_id": "prior", "idempotency_key": "prior"},
                                 source_hashes={"route-content:route-test": route_content_digest(
                                     module_id="module-demo", source_id="source-demo-book", route=row)})
        ledger = mini_repo / "operations/transactions/lineage.yaml"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(dump_ledger({prior.claim_id: prior}))
        assert observe_claims(mini_repo)[prior.claim_id].status == "supported"
        warning = run_los(mini_repo, "route-patch", "unit-demo-l01", "route-test", "--changes",
                          json.dumps(changes), "--check")
        assert warning.returncode == 0, warning.stderr
        scaffold = json.loads(warning.stdout)["claims"][0]["claim_evidence_scaffold"]
        item = scaffold["claim_evidence"][0]
        assert item["evidence"][0]["ref"] == URI + "lecture-01.pdf"
        assert item["evidence"][0]["text"] == ""
        blank = run_los(mini_repo, "route-patch", "unit-demo-l01", "route-test", "--changes",
                        json.dumps(changes), "--claim-evidence", json.dumps(item), "--check")
        assert blank.returncode != 0 and "quote text needs" in blank.stderr
    checked = run_los(mini_repo, "route-patch", "unit-demo-l01", "route-test", "--changes",
                      json.dumps(changes), "--claim-evidence", json.dumps(evidence), "--check")
    assert checked.returncode == 0, checked.stderr + checked.stdout
    report = json.loads(checked.stdout)
    assert "operations/transactions/lineage.yaml" in report["affected_files"]
    assert "file:operations/transactions/lineage.yaml" in report["expected_revisions"]
    assert report["claim_anchors"][0]["classification"] == "anchored"
    envelope = approved_v2_envelope(mini_repo, capability="route.patch", payload=report["next"]["payload"],
                                    artifact_ids=report["artifact_ids"], idempotency_key="patch-anchored")
    applied = run_v2_capability(mini_repo, envelope)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    response = json.loads(applied.stdout)
    lineage = load_ledger(mini_repo)["covers:route-test"]
    assert observe_claims(mini_repo)[lineage.claim_id].status == "supported"
    assert any(trail.startswith("quote:") for trail in lineage.derived_from.evidence)
    receipt = yaml.safe_load((mini_repo / response["receipt_path"]).read_text())
    for row in receipt["writes"]:
        assert SLICED_LECTURE_TEXT.encode() not in (mini_repo / row["path"]).read_bytes()
    repeated = run_v2_capability(mini_repo, envelope)
    assert repeated.returncode == 0, repeated.stdout + repeated.stderr
    assert json.loads(repeated.stdout)["replayed"] is True


def test_route_patch_cannot_supply_another_routes_evidence(mini_repo):
    import json

    from repo_builders import run_los

    evidence = _patch_world(mini_repo)
    evidence["claim_id"] = "covers:route-other"
    result = run_los(mini_repo, "route-patch", "unit-demo-l01", "route-test", "--changes",
                     json.dumps({"locator": "lecture-01.pdf, PDF p. 1"}),
                     "--claim-evidence", json.dumps(evidence), "--check")
    assert result.returncode == 1
    assert "exactly this route" in result.stderr


def _source_patch_admission(root, material, evidence=None):
    """The route inherits the source's exact-file binding, without a row edit."""
    from learning_os.app.claim_admission import prepare_claim_admission

    _patch_world(root)
    registry = root / "sources/sources.yaml"
    data = yaml.safe_load(registry.read_text())
    data["sources"][0]["material"] = URI + "lecture-01.pdf"
    write_yaml(registry, data)
    source_map = root / "curriculum/modules/module-demo/source-map.yaml"
    data = yaml.safe_load(source_map.read_text())
    data["sources"][0]["unit_routes"][0]["locator"] = "Chapter on expectation"
    write_yaml(source_map, data)
    repo = load_repo(root)
    package = {"source_patches": [{"id": "source-demo-book", "material": material}]}
    if evidence is not None:
        package["claim_evidence"] = [{"claim_id": "covers:route-test", "evidence": evidence}]
    return prepare_claim_admission(root, repo, "module-demo", package), repo


def test_source_material_change_requires_readmission_without_route_edit(mini_repo):
    result, repo = _source_patch_admission(mini_repo, URI + "replacement.pdf")
    assert any("without claim evidence" in problem for problem in result.problems)
    assert repo.sources["source-demo-book"]["material"] == URI + "lecture-01.pdf"


@pytest.mark.parametrize("material", ["", "https://example.test/remote", URI + "missing.pdf"])
def test_source_material_removal_cannot_downgrade_to_remote(mini_repo, material):
    result, _ = _source_patch_admission(mini_repo, material, [
        {"kind": "external", "ref": "https://example.test/remote", "note": "reviewed"}])
    assert any("local claim requires" in problem for problem in result.problems)


def test_source_material_replacement_checks_proposed_file_not_old_binding(mini_repo):
    from repo_builders import SLICED_LECTURE_TEXT

    folder = mini_repo.parent / "materials/source-demo-book"
    write_minimal_pdf(folder / "replacement.pdf", [OTHER])
    manifest_path = mini_repo / "records/materials-manifest.yaml"
    write_yaml(manifest_path, {"files": {"source-demo-book/replacement.pdf": {
        "sha256": hashlib.sha256((folder / "replacement.pdf").read_bytes()).hexdigest()}}})
    result, _ = _source_patch_admission(mini_repo, URI + "replacement.pdf", [{
        "kind": "quote", "ref": URI + "lecture-01.pdf", "page": 1, "text": SLICED_LECTURE_TEXT}])
    assert any("wrong file" in problem for problem in result.problems)
    from learning_os.app.claim_admission import prepare_claim_admission

    repo = load_repo(mini_repo)
    result = prepare_claim_admission(mini_repo, repo, "module-demo", {
        "source_patches": [{"id": "source-demo-book", "material": URI + "replacement.pdf"}],
        "claim_evidence": [{"claim_id": "covers:route-test", "evidence": [{
            "kind": "quote", "ref": URI + "replacement.pdf", "page": 1, "text": OTHER}]}]})
    assert not result.problems
    assert result.evidence["covers:route-test"].anchors[0].material_uri.endswith("replacement.pdf")


@pytest.mark.parametrize(("path", "content", "message"), [
    ("operations/transactions/lineage.yaml", "records: [broken", "cannot read"),
    ("records/materials-manifest.yaml", "files: [broken", "cannot read materials manifest"),
    ("operations/transactions/revisions.yaml", "revisions: [broken", "revision ledger is unreadable"),
])
def test_admission_returns_named_problem_for_malformed_inputs(mini_repo, path, content, message):
    from learning_os.app.claim_admission import prepare_claim_admission

    _patch_world(mini_repo)
    repo = load_repo(mini_repo)
    target = mini_repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    result = prepare_claim_admission(mini_repo, repo, "module-demo", {})
    assert any(message in problem for problem in result.problems)


@pytest.mark.parametrize(("kind", "message"), [("none", "without claim evidence"),
    ("donor", "wrong file"), ("wrong-text", "not found"), ("genuine", "ROUTE-LOCATOR-DUPLICATE")])
def test_broadcast_replay_refuses_in_admission_or_staged_validation(mini_repo, monkeypatch, kind, message):
    import copy
    import json

    from repo_builders import _sliced_route, _sliced_unit, run_los

    from learning_os.app.validation_service import collect
    from learning_os.store.fingerprint import canonical_fingerprint
    from learning_os.store.warning_baseline import write_baseline

    script = {**_sliced_route("route-script", "script.pdf, PDF pp. 1-2"), "vault_path": URI + "script.pdf"}
    sheet = {**_sliced_route("route-sheet", "sheet.pdf, PDF p. 1"), "vault_path": URI + "sheet.pdf"}
    _sliced_unit(mini_repo, [script, sheet])
    folder = mini_repo.parent / "materials/source-demo-book"
    write_minimal_pdf(folder / "script.pdf", [TEXT, OTHER])
    write_minimal_pdf(folder / "sheet.pdf", [OTHER])
    manifest_path = mini_repo / "records/materials-manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text())
    for name in ["script.pdf", "sheet.pdf"]:
        path = folder / name
        manifest["files"]["source-demo-book/" + name] = {"size": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    write_yaml(manifest_path, manifest)
    write_baseline(mini_repo, collect(mini_repo)[0], "broadcast fixture")
    before = canonical_fingerprint(mini_repo)
    args = ["route-patch", "unit-demo-l01", "route-script", "--changes", json.dumps({
        "locator": sheet["locator"], "angle_detail": sheet["angle_detail"]}), "--check"]
    evidence = None
    if kind != "none":
        evidence = {"claim_id": "covers:route-script", "evidence": [{"kind": "quote",
            "ref": URI + ("sheet.pdf" if kind == "donor" else "script.pdf"),
            "page": 1, "text": TEXT if kind == "genuine" else OTHER}]}
        args += ["--claim-evidence", json.dumps(evidence)]
    result = run_los(mini_repo, *args)
    assert result.returncode == (2 if kind == "genuine" else 1) and message in result.stderr
    if kind == "genuine":
        assert "ROUTE-VAULT-LOCATOR-MISMATCH" in result.stderr
    assert canonical_fingerprint(mini_repo) == before
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))
    from learning_os.app import claim_admission
    from learning_os.derive.validation import plan_rigor
    repo = load_repo(mini_repo)
    source_map = copy.deepcopy(repo.module_source_maps["module-demo"])
    changed = source_map["sources"][0]["unit_routes"][0]
    changed.update(locator=sheet["locator"], angle_detail=sheet["angle_detail"])
    assert claim_admission.prepare_claim_admission(mini_repo, repo, "module-demo", {"source_map": source_map}).problems
    with monkeypatch.context() as disabled:
        disabled.setattr(claim_admission, "IDENTITY_FIELDS", ())
        assert not claim_admission.prepare_claim_admission(mini_repo, repo, "module-demo", {"source_map": source_map}).problems
    corrected = run_los(mini_repo, "route-patch", "unit-demo-l01", "route-script", "--changes",
        json.dumps({"angle_detail": "A reviewed explanation specific to the script's expectation derivation."}), "--check")
    assert corrected.returncode == 0, corrected.stderr
    # Replay the actual bad authored rows; disable only the new binding rules
    # and run the production validator again, retaining all other checks.
    write_yaml(mini_repo / "curriculum/modules/module-demo/source-map.yaml", source_map)
    errors = collect(mini_repo)[1]
    assert len(errors) == 2
    assert all(any(code in error for error in errors) for code in {"ROUTE-LOCATOR-DUPLICATE", "ROUTE-VAULT-LOCATOR-MISMATCH"})
    with monkeypatch.context() as disabled:
        disabled.setattr(plan_rigor, "locator_binding_findings", lambda *_: [])
        assert collect(mini_repo)[1] == []


def test_source_binding_change_stales_an_admitted_claim(mini_repo):
    import json

    from gateway_helpers import approved_v2_envelope, run_v2_capability
    from repo_builders import run_los

    from learning_os.derive.semantics.claim_status import observe_claims

    evidence = _patch_world(mini_repo)
    result = run_los(mini_repo, "route-patch", "unit-demo-l01", "route-test", "--changes",
        json.dumps({"locator": "lecture-01.pdf, PDF p. 1"}), "--claim-evidence", json.dumps(evidence), "--check")
    report = json.loads(result.stdout)
    envelope = approved_v2_envelope(mini_repo, capability="route.patch", payload=report["next"]["payload"],
        artifact_ids=report["artifact_ids"], idempotency_key="source-binding-pin")
    applied = run_v2_capability(mini_repo, envelope)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert observe_claims(mini_repo)["covers:route-test"].status == "supported"
    registry = mini_repo / "sources/sources.yaml"
    data = yaml.safe_load(registry.read_text())
    data["sources"][0]["material"] = "https://example.test/rebound"
    write_yaml(registry, data)
    status = observe_claims(mini_repo)["covers:route-test"]
    assert status.status == "stale" and "source-material:source-demo-book" in status.moved


def test_overnight_scaffold_hint_is_exact_and_does_not_fill_claim_evidence(material_world):
    from learning_os.app.claim_admission import claim_evidence_scaffolds
    root, _, manifest = material_world
    write_yaml(root / "records/materials-manifest.yaml", {"files": manifest})
    repo = load_repo(root)
    repo.module_source_maps["module-demo"] = {"module_id": "module-demo", "sources": [{
        "source_id": "source-demo-book", "unit_routes": [route().row()]}]}
    scaffold = claim_evidence_scaffolds(root, repo, "module-demo", ["covers:route-test"])["covers:route-test"]
    assert scaffold["material_scope"][0]["candidate_excerpt"]["text"] == TEXT
    assert scaffold["claim_evidence"][0]["evidence"][0]["text"] == ""


def test_overnight_transcript_hint_uses_the_exact_locator_window(material_world):
    from learning_os.store.materials.resolution import ResolvedMaterialFile
    ref = _transcript(material_world)
    file = ResolvedMaterialFile(ref, material_world[1] / "transcript.md")
    candidate = reader(material_world).candidate_excerpt(file, "transcript.md, video 00:00-00:30")
    assert candidate == {"text": TEXT, "window": "00:00-00:30"}



def _plain_text(world, content=None):
    _, folder, manifest = world
    payload = (content if content is not None else f"# Guide\n{TEXT}\n{OTHER}\n").encode()
    (folder / "guide.md").write_bytes(payload)
    manifest["source-demo-book/guide.md"] = {"sha256": hashlib.sha256(payload).hexdigest()}
    return route(vault_path=URI + "guide.md", locator="guide.md, lines 2-2")


def test_plain_markdown_quote_binds_its_exact_lines_and_digest(material_world):
    selected = _plain_text(material_world)
    quote = Quote(URI + "guide.md", TEXT, line_start=2, line_end=2)
    observed = reader(material_world)
    proof = observed.verify_quote(selected, quote)
    assert proof.place == "L2-L2"
    assert proof.manifest_path == "source-demo-book/guide.md"
    assert proof.trail.startswith("quote:" + URI + "guide.md#L2-L2 sha256:")
    candidate = observed.candidate_excerpt(observed.materials(selected).files[0], selected.locator)
    assert candidate == {"text": TEXT, "line_start": 2, "line_end": 2}
    assert observed.verify_quote(replace(selected, locator="guide.md#L2-L2"), quote)


@pytest.mark.parametrize(("quote", "message"), [
    (Quote(URI + "guide.md", TEXT, line_start=0, line_end=2), "one-based"),
    (Quote(URI + "guide.md", TEXT, line_start=2, line_end=4), "outside this 3-line file"),
    (Quote(URI + "guide.md", OTHER, line_start=3, line_end=3), "locator span"),
    (Quote(URI + "guide.md", OTHER, line_start=2, line_end=2), "not found"),
    (Quote(URI + "other.pdf", TEXT, line_start=2, line_end=2), "wrong file"),
])
def test_plain_text_wrong_lines_text_or_file_refuses(material_world, quote, message):
    selected = _plain_text(material_world)
    with pytest.raises(AnchorError, match=message):
        reader(material_world).verify_quote(selected, quote)


def test_plain_text_still_rejects_manifest_only_and_changed_bytes(material_world):
    selected = _plain_text(material_world)
    observed = reader(material_world)
    quote = Quote(URI + "guide.md", TEXT, line_start=2, line_end=2)
    assert observed.verify_quote(selected, quote)
    with pytest.raises(AnchorError, match="requires a quotation"):
        observed.verify_unreadable(selected, "source-demo-book/guide.md", "opened guide")
    (material_world[1] / "guide.md").write_text("# Changed\n" + OTHER)
    with pytest.raises(AnchorError, match="cannot be read safely|changed during admission"):
        observed.verify_quote(selected, quote)
    with pytest.raises(AnchorError, match="digest differs"):
        reader(material_world).verify_quote(selected, quote)


@pytest.mark.parametrize("content", [
    f"- video_id: `broken`\n{TEXT}\n",
    f"[00:00] {TEXT}\n",
])
def test_malformed_transcripts_cannot_be_reclassified_as_plain_lines(material_world, content):
    selected = _plain_text(material_world, content)
    with pytest.raises(AnchorError, match="transcripts require a transcript window"):
        reader(material_world).verify_quote(
            selected, Quote(URI + "guide.md", TEXT, line_start=1, line_end=2))


def test_valid_transcript_and_video_binding_cannot_use_line_quotes(material_world):
    ref = _transcript(material_world)
    with pytest.raises(AnchorError, match="transcripts require a transcript window"):
        reader(material_world).verify_quote(
            route(vault_path=ref, locator="transcript.md"),
            Quote(ref, TEXT, line_start=5, line_end=5))
    selected = _plain_text(material_world)
    with pytest.raises(AnchorError, match="video quotations require"):
        reader(material_world).verify_quote(
            replace(selected, url="https://youtu.be/video-demo"),
            Quote(URI + "guide.md", TEXT, line_start=2, line_end=2))


def test_plain_markdown_quote_runs_through_gateway_and_persists_digest_only(mini_repo):
    import json

    from gateway_helpers import approved_v2_envelope, run_v2_capability
    from repo_builders import run_los

    from learning_os.derive.semantics.lineage import load_ledger

    _patch_world(mini_repo)
    folder = mini_repo.parent / "materials/source-demo-book"
    payload = f"# Guide\n{TEXT}\n{OTHER}\n"
    (folder / "guide.md").write_text(payload)
    manifest_path = mini_repo / "records/materials-manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text())
    manifest["files"]["source-demo-book/guide.md"] = {
        "size": len(payload.encode()), "sha256": hashlib.sha256(payload.encode()).hexdigest()}
    write_yaml(manifest_path, manifest)
    changes = {"locator": "guide.md, lines 2-2", "vault_path": URI + "guide.md"}
    evidence = {"claim_id": "covers:route-test", "evidence": [{
        "kind": "quote", "ref": URI + "guide.md", "text": TEXT,
        "line_start": 2, "line_end": 2}]}
    checked = run_los(mini_repo, "route-patch", "unit-demo-l01", "route-test", "--changes",
                      json.dumps(changes), "--claim-evidence", json.dumps(evidence), "--check")
    assert checked.returncode == 0, checked.stdout + checked.stderr
    report = json.loads(checked.stdout)
    quoted = report["claim_anchors"][0]["quotes"][0]
    assert quoted["line_start"] == 2 and quoted["line_end"] == 2 and quoted["matched"]
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))
    envelope = approved_v2_envelope(
        mini_repo, capability="route.patch", payload=report["next"]["payload"],
        artifact_ids=report["artifact_ids"], idempotency_key="patch-plain-text")
    applied = run_v2_capability(mini_repo, envelope)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    lineage = load_ledger(mini_repo)["covers:route-test"]
    assert any(trail.startswith("quote:" + URI + "guide.md#L2-L2 ")
               for trail in lineage.derived_from.evidence)
    assert TEXT not in (mini_repo / "operations/transactions/lineage.yaml").read_text()



def test_unsupported_binary_has_no_text_quote_candidate(material_world):
    _, folder, manifest = material_world
    payload = b"\xff\xfe\x00binary"
    path = folder / "data.bin"
    path.write_bytes(payload)
    manifest["source-demo-book/data.bin"] = {"sha256": hashlib.sha256(payload).hexdigest()}
    file = anchors.ResolvedMaterialFile(URI + "data.bin", path)
    assert reader(material_world).candidate_excerpt(file, "data.bin") is None



def test_non_utf8_text_candidate_and_quote_fail_with_typed_anchor_error(material_world):
    _, folder, manifest = material_world
    payload = b"\xff\xfe\x00not UTF-8"
    path = folder / "broken.md"
    path.write_bytes(payload)
    manifest["source-demo-book/broken.md"] = {"sha256": hashlib.sha256(payload).hexdigest()}
    file = anchors.ResolvedMaterialFile(URI + "broken.md", path)
    selected = route(vault_path=file.material_uri, locator="broken.md")
    observed = reader(material_world)
    with pytest.raises(AnchorError, match="not UTF-8"):
        observed.candidate_excerpt(file, selected.locator)
    with pytest.raises(AnchorError, match="not UTF-8"):
        observed.verify_quote(selected, Quote(file.material_uri, TEXT, line_start=1, line_end=1))


def _repo_owned_exercise(root, name="exercise.md"):
    rel = f"curriculum/modules/module-demo/units/unit-demo-l01/{name}"
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("Prove that expectation is linear.\n", encoding="utf-8")
    return rel


def test_repo_owned_vault_path_with_matching_evidence_is_not_a_mount_binding(material_world):
    from learning_os.app.claim_admission import admit_evidence

    root, _, _ = material_world
    rel = _repo_owned_exercise(root)
    observed = reader(material_world)
    exercise = route(vault_path=rel, locator="exercise.md, section 1")
    assert observed.materials(exercise).kind == "local-unresolved"
    assert observed.materials(exercise, repo_files=frozenset({rel})).kind == "remote-unanchored"
    admitted = admit_evidence(
        root, observed, "covers:route-test", exercise, None,
        [{"kind": "repo-file", "ref": rel}], {}, {}, positive=True)
    assert admitted.classification == "remote-unanchored"
    assert ("file:" + rel) in dict(admitted.source_hashes)
    # An explicit materials-mount binding still refuses when unresolvable,
    # even beside repository evidence for another path.
    explicit = route(vault_path=URI + "missing.pdf", locator="missing.pdf")
    assert observed.materials(explicit, repo_files=frozenset({rel})).kind == "local-unresolved"


@pytest.mark.parametrize(("vault_path", "refs", "create"), [
    ("curriculum/modules/module-demo/units/unit-demo-l01/exercise.md",
     ["curriculum/modules/module-demo/units/unit-demo-l01/other.md"], True),
    ("../outside.md", ["../outside.md"], False),
    ("curriculum/modules/module-demo/units/unit-demo-l01/missing.md",
     ["curriculum/modules/module-demo/units/unit-demo-l01/missing.md"], False),
])
def test_repo_owned_vault_path_without_matching_evidence_still_refuses(material_world, vault_path, refs, create):
    from learning_os.app.claim_admission import admit_evidence

    root, _, _ = material_world
    if create:
        _repo_owned_exercise(root, Path(vault_path).name)
    observed = reader(material_world)
    exercise = route(vault_path=vault_path, locator="exercise.md, section 1")
    assert observed.materials(exercise, repo_files=frozenset(refs)).kind == "local-unresolved"
    with pytest.raises(AnchorError, match="local claim requires|unreadable repo file"):
        admit_evidence(
            root, observed, "covers:route-test", exercise, None,
            [{"kind": "repo-file", "ref": ref} for ref in refs], {}, {}, positive=True)


@pytest.mark.parametrize("filename", ["GUIDE.md", "index.html"])
def test_remote_document_filename_is_not_an_unregistered_local_binding(material_world, filename):
    root, _, manifest = material_world
    registry = root / "sources/sources.yaml"
    data = yaml.safe_load(registry.read_text())
    data["sources"][0].pop("material")
    write_yaml(registry, data)
    observed = AnchorReader(load_repo(root), manifest)
    remote = route(vault_path="", locator=f'"{filename}"',
                   url=f"https://example.test/docs/{filename}")
    assert observed.materials(remote).kind == "remote-unanchored"
    # A previous explicit local file remains authoritative after a remote edit.
    assert observed.materials(remote, route()).kind == "local-unresolved"
