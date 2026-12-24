"""Regression tests for the unit-revision friction (Steps 1-3).

Each test pins a failure observed during the L04 revision: schema/generator
divergence, preflight/live perimeter disagreement, and the route/synthesis
ordering trap. Later steps build the compact revise path on top of these.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from repo_builders import (
    SLICED_LECTURE_TEXT,
    _audit,
    _compact_revision,
    _compact_setup,
    _plan_contract,
    _sliced_route,
    _sliced_unit,
    _valid_dossier,
)

from learning_os.store.contracts import perimeter as pm

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIR = REPO_ROOT / "system" / "schema" / "capabilities"
ENVELOPE_OWNED = {"approve", "apply_reviewed_sha256", "report_out",
                  "review_report", "expected_snapshot", "expected_revision",
                  "expected_revisions"}


def test_generated_schemas_never_expose_envelope_owned_fields():
    schemas = sorted(SCHEMA_DIR.glob("*.schema.json"))
    assert schemas, "no generated capability schemas found"
    leaked = []
    for path in schemas:
        schema = json.loads(path.read_text(encoding="utf-8"))
        props = set(schema.get("properties", {}))
        required = set(schema.get("required", []))
        hit = (props | required) & ENVELOPE_OWNED
        if hit:
            leaked.append(f"{path.name}: {sorted(hit)}")
    assert not leaked, "envelope-owned fields leaked into payload schemas:\n" + "\n".join(leaked)
    # `check` is a per-command dry-run mode the gateway honors — it must stay
    # a payload field where the CLI defines it, or gateway dry runs silently
    # become live writes.
    for name in ("module.plan.import", "unit.plan.revise"):
        schema = json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text(encoding="utf-8"))
        assert "check" in schema.get("properties", {}), name


def test_unit_revision_schema_requires_inline_reviewed_content():
    from jsonschema import Draft202012Validator

    schema = json.loads((SCHEMA_DIR / "unit.plan.revise.schema.json").read_text())
    validator = Draft202012Validator(schema)
    # The inline record carries the declared accepted fields; plan_contract
    # is required here exactly as the handler requires it.
    inline = {"unit_id": "unit-test", "record": {"plan_contract": {}}}
    assert not list(validator.iter_errors(inline))
    assert list(validator.iter_errors({"unit_id": "unit-test", "record": {}}))
    file_input = {"unit_id": "unit-test", "file": "revision.yaml",
                  "file_sha256": "sha256:" + "0" * 64}
    assert list(validator.iter_errors(file_input))
    assert list(validator.iter_errors({**file_input, "record": {}}))


def test_gateway_refuses_smuggled_approval(mini_repo: Path):
    """A hand-built V2 payload containing `approve` must be refused."""
    from learning_os.app.gateway import prepare_dispatch
    from learning_os.store.contracts.capability_catalog import command_definitions

    definitions = command_definitions(mini_repo)
    definition = definitions["capture.create"]

    envelope = {
        "schema_version": 2,
        "request_id": "request-smuggled-approve",
        "idempotency_key": "smuggled-approve-001",
        "capability": "capture.create",
        "channel": "codex",
        "expected_snapshot": "sha256:" + "0" * 64,
        "expected_revisions": {},
        "approval": {"kind": "operator-approval",
                     "subject_sha256": "sha256:" + "0" * 64},
    }
    with pytest.raises(Exception, match="(?i)approv"):
        prepare_dispatch(mini_repo, definition, envelope,
                         {"text": "x", "approve": True})


def test_preflight_sees_the_same_perimeter_as_live(mini_repo: Path):
    """An undeclared wrapper sibling must fail `--check`, not just live apply."""
    from learning_os.app._plan_gate import (
        module_plan_validation_errors as _module_plan_validation_errors,
    )

    wrapper = mini_repo.parent
    for anchor in ("obsidian-ui", "workbench", "archive"):
        (wrapper / anchor).mkdir(parents=True, exist_ok=True)
    (mini_repo / "system" / "contracts").mkdir(parents=True, exist_ok=True)
    (mini_repo / pm.PERIMETER_RELATIVE).write_text(
        yaml.safe_dump({
            "perimeter_version": 1,
            "roots": {"wrapper": ".", "umbrella": "LearningOS"},
            "applies_when_present": ["LearningOS/obsidian-ui",
                                     "LearningOS/workbench",
                                     "LearningOS/archive"],
            "material_suffixes": [".pdf"],
            "ephemera": [".DS_Store"],
            "entries": [
                {"path": "LearningOS", "kind": "directory", "owner": "learningos"},
                {"path": "LearningOS/repository", "kind": "nested_repo",
                 "owner": "learningos"},
                {"path": "LearningOS/obsidian-ui", "kind": "nested_repo",
                 "owner": "learningos"},
                {"path": "LearningOS/workbench", "kind": "directory",
                 "owner": "workbench"},
                {"path": "LearningOS/archive", "kind": "directory",
                 "owner": "archive"},
            ],
            "pending_disposition": [],
        }, sort_keys=False),
        encoding="utf-8",
    )
    (wrapper / "Claude outputs").mkdir(parents=True, exist_ok=True)
    ((wrapper / "Claude outputs") / "stray.md").write_text("x\n", encoding="utf-8")

    assert any(i.code == "UNDECLARED" for i in pm.check(mini_repo))
    failures = _module_plan_validation_errors(mini_repo, {})
    assert any("PERIMETER-UNDECLARED" in line for line in failures), failures


def test_stale_dossier_names_each_expected_basis_value(mini_repo: Path):
    from copy import deepcopy

    from learning_os.derive.material_synthesis import (
        MaterialSynthesisError,
        validate_unit_material_synthesis,
    )

    _sliced_unit(mini_repo, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    good = _valid_dossier(mini_repo, "route-demo-book", "lecture-01.pdf")
    stale = deepcopy(good)
    stale["basis"]["source_map_checksum"] = "sha256:" + "0" * 64
    stale["basis"]["route_set_checksum"] = "sha256:" + "0" * 64

    with pytest.raises(MaterialSynthesisError) as caught:
        validate_unit_material_synthesis(mini_repo, "unit-demo-l01", stale)
    message = str(caught.value)
    assert '"source_map_checksum": ' in message
    assert good["basis"]["source_map_checksum"] in message
    assert '"route_set_checksum": ' in message
    assert good["basis"]["route_set_checksum"] in message


def test_compact_preflight_emits_post_change_basis(mini_repo: Path, tmp_path: Path):
    from repo_builders import run_los, write_yaml

    from learning_os.derive.material_synthesis import current_unit_material_basis

    good = _compact_setup(mini_repo)
    live = current_unit_material_basis(mini_repo, "unit-demo-l01")
    covers = ["knowledge-demo-expectation", "knowledge-demo-outcomes"]
    revision = _compact_revision(
        mini_repo,
        route_changes={"update": [{"route_id": "route-demo-book",
                                   "fields": {"covers": covers}}]},
        material_synthesis=good,
        claim_evidence=[{"claim_id": "covers:route-demo-book",
                         "evidence": [{"kind": "quote", "ref": "material://source-demo-book/lecture-01.pdf",
                               "page": 1, "text": SLICED_LECTURE_TEXT}]}],
    )
    path = tmp_path / "staged-basis.yaml"
    write_yaml(path, revision)

    result = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01", "--file",
                     str(path), "--check", "--staged-basis", "unit-demo-l01")
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["validated"] is False
    assert output["basis"]["route_set_checksum"] != live["route_set_checksum"]


def test_route_change_with_stale_dossier_fails_closed(mini_repo: Path):
    """Adding a route without a replacement dossier must keep failing."""
    from learning_os.derive.material_synthesis import (
        MaterialSynthesisError,
        validate_unit_material_synthesis,
    )

    _sliced_unit(mini_repo, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    good = _valid_dossier(mini_repo, "route-demo-book", "lecture-01.pdf")
    assert validate_unit_material_synthesis(mini_repo, "unit-demo-l01", good)

    stale = dict(good)
    stale["route_assessments"] = [{**good["route_assessments"][0],
                                   "route_id": "route-that-does-not-exist"}]
    with pytest.raises(MaterialSynthesisError, match="coverage mismatch"):
        validate_unit_material_synthesis(mini_repo, "unit-demo-l01", stale)

    from repo_builders import run_los

    from learning_os.derive.material_synthesis import synthesis_destination
    synthesis_destination(mini_repo, "unit-demo-l01").write_text(
        yaml.safe_dump(stale, sort_keys=False), encoding="utf-8")
    context = run_los(mini_repo, "plan-edit-context", "unit-demo-l01", "--brief")
    assert context.returncode == 0, context.stderr
    synthesis = json.loads(context.stdout)["unit_audit"]["synthesis"]
    assert synthesis["present"] is True
    assert synthesis["fresh"] is False
    assert synthesis["replacement_required_if_evidential_routes_change"] is True


def _changed_scope_map(mini_repo: Path) -> dict:
    source_map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(source_map_path.read_text(encoding="utf-8"))
    source_map["sources"][0]["unit_routes"][0]["scope"] = "complementary"
    return source_map


def test_route_change_without_replacement_demands_a_dossier(mini_repo, tmp_path):
    """An evidential route edit with an old dossier fails with one diagnostic."""

    from repo_builders import run_los, write_yaml

    _sliced_unit(mini_repo, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    good = _valid_dossier(mini_repo, "route-demo-book", "lecture-01.pdf")
    from learning_os.derive.material_synthesis import synthesis_destination
    synthesis_destination(mini_repo, "unit-demo-l01").write_text(
        yaml.safe_dump(good, sort_keys=False), encoding="utf-8")

    audit_rel = _audit(mini_repo)
    from learning_os.app.validation_service import collect
    from learning_os.store.warning_baseline import write_baseline
    write_baseline(mini_repo, collect(mini_repo)[0], "unit revision fixture")
    unit_data = yaml.safe_load(
        (mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml")
        .read_text(encoding="utf-8"))
    package = tmp_path / "scope-change.yaml"
    write_yaml(package, {
        "module_id": "module-demo",
        "plan_contract": _plan_contract(audit_rel),
        "module_patch": {},
        "source_map": _changed_scope_map(mini_repo),
        "units": [{"unit": unit_data, "study_map": None}],
    })
    proc = run_los(mini_repo, "module-plan-import", "module-demo",
                   "--file", str(package), "--check")
    assert proc.returncode == 1, proc.stderr
    assert "no replacement dossier was supplied" in proc.stderr


def test_route_change_with_replacement_applies_atomically(mini_repo, tmp_path):
    """New map, unchanged placements and replacement dossier validate together."""
    import copy
    import json

    from repo_builders import run_los, write_yaml

    from learning_os.derive.material_synthesis import (
        current_unit_material_basis,
        synthesis_destination,
    )

    _sliced_unit(mini_repo, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    good = _valid_dossier(mini_repo, "route-demo-book", "lecture-01.pdf")
    destination = synthesis_destination(mini_repo, "unit-demo-l01")
    destination.write_text(yaml.safe_dump(good, sort_keys=False), encoding="utf-8")
    audit_rel = _audit(mini_repo)
    from learning_os.app.validation_service import collect
    from learning_os.store.warning_baseline import write_baseline
    write_baseline(mini_repo, collect(mini_repo)[0], "unit revision fixture")

    source_map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    original = source_map_path.read_text(encoding="utf-8")
    try:
        source_map_path.write_text(
            yaml.safe_dump(_changed_scope_map(mini_repo), sort_keys=False),
            encoding="utf-8")
        changed_basis = current_unit_material_basis(mini_repo, "unit-demo-l01")
    finally:
        source_map_path.write_text(original, encoding="utf-8")
    replacement = copy.deepcopy(good)
    replacement["basis"] = {**changed_basis, "ai_provenance": good["basis"]["ai_provenance"]}

    unit_data = yaml.safe_load(
        (mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml")
        .read_text(encoding="utf-8"))
    package = tmp_path / "scope-change.yaml"
    body = {
        "module_id": "module-demo",
        "plan_contract": _plan_contract(audit_rel),
        "module_patch": {},
        "source_map": _changed_scope_map(mini_repo),
        "units": [{"unit": unit_data, "study_map": None}],
        "material_syntheses": [{"unit_id": "unit-demo-l01", "dossier": replacement}],
    }
    write_yaml(package, body)
    missing_ack = run_los(mini_repo, "module-plan-import", "module-demo",
                          "--file", str(package), "--check")
    assert missing_ack.returncode == 1, missing_ack.stderr
    assert "semantic review required (demotion route-demo-book)" in missing_ack.stderr

    body["acknowledgments"] = [{
        "kind": "demotion",
        "target": "route-demo-book",
        "reason": "Superseded by the new derivation; tutorial keeps the drill.",
    }]
    write_yaml(package, body)
    proc = run_los(mini_repo, "module-plan-import", "module-demo",
                   "--file", str(package), "--check")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["canonical_files_written"] == 0
    assert report["routes_updated"] == ["route-demo-book"]
    assert report["synthesis"]["unit-demo-l01"]["after"]["fresh"] is True
    assert report["expected_snapshot"].startswith("sha256:")
    assert report["semantic_ack_required"] == []

    from gateway_helpers import approved_v2_call, file_sha256

    from learning_os.derive.semantics.claim_status import live_evidence_digest
    from learning_os.derive.semantics.lineage import (
        CONTRACT_VERSION,
        effective_statuses,
        load_ledger,
    )

    assert not (mini_repo / "operations/transactions/lineage.yaml").exists()
    applied = approved_v2_call(
        mini_repo, capability="module.plan.import",
        payload={"module_id": "module-demo", "file": str(package),
                 "file_sha256": file_sha256(package)},
        artifact_ids=report["commit_artifact_ids"], idempotency_key="module-dossier-scope")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    records = load_ledger(mini_repo)
    claim_id = f"dossier:{replacement['id']}"
    claim = records[claim_id]
    hashes = {key: live_evidence_digest(mini_repo, key, {})
              for key, _ in claim.derived_from.source_hashes}
    assert effective_statuses(records, CONTRACT_VERSION, {}, hashes)[claim_id].status == "supported"


def test_compact_revision_checks_one_lecture(mini_repo, tmp_path):
    """One context-sized patch, one preflight, no full-map copy in the input."""
    import json

    from repo_builders import run_los, write_yaml

    _compact_setup(mini_repo)
    context = run_los(mini_repo, "plan-edit-context", "unit-demo-l01", "--brief")
    assert context.returncode == 0, context.stderr
    synthesis = json.loads(context.stdout)["unit_audit"]["synthesis"]
    assert synthesis["present"] is True
    assert synthesis["fresh"] is True
    assert synthesis["replacement_required_if_evidential_routes_change"] is True
    revision_file = tmp_path / "l04-revision.yaml"
    write_yaml(revision_file, _compact_revision(
        mini_repo,
        route_changes={"update": [{
            "route_id": "route-demo-book",
            "fields": {"angle": "A sharper lecture-specific angle.",
                       "angle_detail": "A sharper long form for this lecture."}}]},
    ))
    assert revision_file.stat().st_size < 2048
    assert "unit_routes" not in revision_file.read_text(encoding="utf-8")
    proc = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                   "--file", str(revision_file), "--check")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["canonical_files_written"] == 0
    assert report["routes_updated"] == ["route-demo-book"]
    assert report["synthesis"]["unit-demo-l01"]["after"]["fresh"] is True
    assert report["expected_revisions"] == {"module-demo": 0}


@pytest.mark.parametrize("command,version,accepted", [
    ("unit-plan-revise", 1, True),
    ("unit-plan-revise", 2, False),
    ("module-plan-import", 2, True),
    ("module-plan-import", 1, False),
])
def test_package_contract_version_matches_its_mutation_path(
    mini_repo, tmp_path, command, version, accepted,
):
    """The documented package versions pass; crossing them refuses, read-only."""
    from repo_builders import run_los, write_yaml

    from learning_os.store.fingerprint import canonical_fingerprint

    _compact_setup(mini_repo)
    revision = _compact_revision(mini_repo, route_changes={"update": [{
        "route_id": "route-demo-book",
        "fields": {"angle": "A reviewed explanation for this lecture."},
    }]})
    revision["plan_contract"]["version"] = version
    target = "unit-demo-l01"
    if command == "module-plan-import":
        revision = {
            "module_id": "module-demo",
            "plan_contract": revision["plan_contract"],
            "unit_revisions": [{
                "unit_id": target, "route_changes": revision["route_changes"],
            }],
        }
        target = "module-demo"
    draft = tmp_path / "version-example.yaml"
    write_yaml(draft, revision)
    before = canonical_fingerprint(mini_repo)
    result = run_los(mini_repo, command, target, "--file", str(draft), "--check")
    assert canonical_fingerprint(mini_repo) == before
    assert (result.returncode == 0) is accepted, result.stdout + result.stderr
    if accepted:
        assert json.loads(result.stdout)["canonical_files_written"] == 0
    else:
        expected = 1 if command == "unit-plan-revise" else 2
        diagnostic = result.stdout + result.stderr
        assert f"plan_contract.version must be {expected}" in diagnostic
        assert "unit.plan.revise" in diagnostic
        assert "module.plan.import" in diagnostic


def test_missing_dossier_does_not_require_replacement_for_route_addition(
    mini_repo, tmp_path,
):
    """The briefing and real revision preflight agree on an absent dossier."""
    from repo_builders import run_los, write_yaml

    _sliced_unit(mini_repo, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    from learning_os.app.validation_service import collect
    from learning_os.store.warning_baseline import write_baseline
    write_baseline(mini_repo, collect(mini_repo)[0], "unit revision fixture")
    context = run_los(mini_repo, "plan-edit-context", "unit-demo-l01", "--brief")
    assert context.returncode == 0, context.stderr
    synthesis = json.loads(context.stdout)["unit_audit"]["synthesis"]
    assert synthesis["present"] is False
    assert synthesis["fresh"] is False
    assert synthesis["replacement_required_if_evidential_routes_change"] is False
    assert "no existing dossier" in synthesis["replacement_reason"]

    route = _sliced_route("route-demo-new", "lecture-01.pdf, PDF p. 1",
                          scope="complementary")
    revision = _compact_revision(mini_repo, route_changes={"add": [
        {"source_id": "source-demo-book", "route": route},
    ]}, claim_evidence=[{
        "claim_id": "covers:route-demo-new",
        "evidence": [{"kind": "quote", "ref": "material://source-demo-book/lecture-01.pdf",
                               "page": 1, "text": SLICED_LECTURE_TEXT}],
    }])
    path = tmp_path / "add-without-dossier.yaml"
    write_yaml(path, revision)
    checked = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                      "--file", str(path), "--check")
    assert checked.returncode == 0, checked.stderr
    assert json.loads(checked.stdout)["routes_added"] == ["route-demo-new"]


def test_compact_revision_route_ops_fail_closed(mini_repo, tmp_path):
    from repo_builders import run_los, write_yaml

    _compact_setup(mini_repo)
    cases = [
        {"update": [{"route_id": "route-missing",
                     "fields": {"angle": "x"}}]},
        {"update": [{"route_id": "route-demo-book",
                     "fields": {"unit_id": "unit-demo-l02"}}]},
        {"remove": [{"route_id": "route-demo-book"}]},
        {"add": [{"source_id": "source-demo-book",
                  "route": {"id": "route-demo-book", "unit_id": "unit-demo-l01",
                            "title": "Dup", "format": "book", "angle": "a",
                            "covers": [], "depth": "orientation",
                            "scope": "optional", "locator": "p. 1"}}]},
    ]
    for changes in cases:
        revision_file = tmp_path / "bad-revision.yaml"
        write_yaml(revision_file, _compact_revision(mini_repo, route_changes=changes))
        proc = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                       "--file", str(revision_file), "--check")
        assert proc.returncode == 2, (changes, proc.stderr)


def test_compact_revision_applies_through_the_gateway(mini_repo, tmp_path):
    """One governed application, one receipt, synthesis stays current."""
    import json

    from gateway_helpers import approved_v2_cli

    _compact_setup(mini_repo)
    revision = _compact_revision(
        mini_repo,
        route_changes={"update": [{
            "route_id": "route-demo-book",
            "fields": {"angle": "A sharper lecture-specific angle."}}]},
    )
    proc = approved_v2_cli(
        mini_repo, "unit-plan-revise", "unit-demo-l01",
        "--record", json.dumps(revision),
        artifact_ids=["module-demo"],
        idempotency_key="unit-revise-angle-001",
    )
    assert proc.returncode == 0, proc.stderr
    response = json.loads(proc.stdout)
    assert response["ok"] is True
    # An angle-only edit touches the module source map, so the module owns
    # the revision; the unit artifact is untouched — no false churn.
    assert response["result"]["artifact_revisions"]["module-demo"] == 1
    assert "unit-demo-l01" not in response["result"]["artifact_revisions"]
    from learning_os.store.loader import load_repo
    live_map = load_repo(mini_repo).module_source_maps["module-demo"]
    row = next(r for s in live_map["sources"] for r in s["unit_routes"]
               if r.get("id") == "route-demo-book")
    assert row["angle"] == "A sharper lecture-specific angle."


@pytest.mark.parametrize("rejudge", [False, True])
def test_reviewed_apply_needs_no_hand_built_envelope(mini_repo, tmp_path, rejudge):
    """--check, review the SHA, apply it: one receipt, operator approval."""
    import json

    from gateway_helpers import file_sha256
    from repo_builders import run_los, write_yaml

    _compact_setup(mini_repo)
    evidence = []
    if rejudge:
        from learning_os.derive.semantics.claim_status import observe_claims
        from learning_os.derive.semantics.lineage import (
            dump_ledger,
            emit_route_covers,
            route_content_digest,
        )
        from learning_os.store.loader import load_repo

        row = load_repo(mini_repo).module_source_maps["module-demo"]["sources"][0]["unit_routes"][0]
        prior = emit_route_covers(route_id=row["id"], covers=row["covers"], read_revisions={},
                                 judged_by="prior", admitted_by={"request_id": "prior", "idempotency_key": "prior"},
                                 source_hashes={"route-content:" + row["id"]: route_content_digest(
                                     module_id="module-demo", source_id="source-demo-book", route=row)})
        ledger = mini_repo / "operations/transactions/lineage.yaml"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(dump_ledger({prior.claim_id: prior}))
        assert observe_claims(mini_repo)[prior.claim_id].status == "supported"
        evidence = [{"claim_id": prior.claim_id, "evidence": [{"kind": "quote",
                     "ref": "material://source-demo-book/lecture-01.pdf", "page": 1, "text": SLICED_LECTURE_TEXT}]}]
    revision_file = tmp_path / "l04-revision.yaml"
    write_yaml(revision_file, _compact_revision(
        mini_repo,
        route_changes={"update": [{
            "route_id": "route-demo-book",
            "fields": {"angle": "A sharper lecture-specific angle."}}]},
        claim_evidence=evidence,
    ))
    checked = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                      "--file", str(revision_file), "--check")
    assert checked.returncode == 0, checked.stderr
    report = json.loads(checked.stdout)
    sha = report["reviewed_file_sha256"]
    assert sha == file_sha256(revision_file)
    assert report["assembled_package_sha256"] != sha
    report_file = tmp_path / "review.json"
    report_file.write_text(checked.stdout, encoding="utf-8")
    applied = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                      "--file", str(revision_file),
                      "--apply-reviewed-sha256", sha,
                      "--review-report", str(report_file))
    assert applied.returncode == 0, applied.stderr
    response = json.loads(applied.stdout)
    assert response["ok"] is True
    assert response["capability"] == "unit.plan.revise"
    receipt = yaml.safe_load(
        (mini_repo / response["receipt_path"]).read_text(encoding="utf-8"))
    assert receipt["capability"] == "unit.plan.revise"
    assert receipt["request"]["approval"]["kind"] == "operator-approval"
    assert receipt["request"]["intent_sha256"].startswith("sha256:")
    grants = [g["capability"] for g in receipt["authority"]["grants"]]
    assert grants == ["unit.plan.revise"]
    assert response["snapshot_after"] == receipt["snapshot_after"]
    from learning_os.store.loader import load_repo
    live_map = load_repo(mini_repo).module_source_maps["module-demo"]
    row = next(r for s in live_map["sources"] for r in s["unit_routes"]
               if r.get("id") == "route-demo-book")
    assert row["angle"] == "A sharper lecture-specific angle."
    if rejudge:
        from learning_os.derive.semantics.lineage import load_ledger

        assert observe_claims(mini_repo)[prior.claim_id].status == "supported"
        assert load_ledger(mini_repo)[prior.claim_id].supersedes is not None
        assert "operations/transactions/lineage.yaml" in {row["path"] for row in receipt["writes"]}


def test_verify_plan_receipt_checks_projection(mini_repo, tmp_path):
    """Receipt, checksums, counts, synthesis and artifact scope agree."""
    import json
    import subprocess
    import sys

    from repo_builders import run_los, write_yaml

    _compact_setup(mini_repo)
    revision = _compact_revision(
        mini_repo,
        route_changes={"update": [{
            "route_id": "route-demo-book",
            "fields": {"angle": "A sharper lecture-specific angle."}}]},
    )
    revision_file = tmp_path / "l04-revision.yaml"
    write_yaml(revision_file, revision)
    checked = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                      "--file", str(revision_file), "--check")
    assert checked.returncode == 0, checked.stderr
    report_file = tmp_path / "check-report.json"
    report_file.write_text(checked.stdout, encoding="utf-8")
    proc = run_los(
        mini_repo, "unit-plan-revise", "unit-demo-l01",
        "--file", str(revision_file), "--review-report", str(report_file),
        "--apply-reviewed-sha256", json.loads(checked.stdout)["reviewed_file_sha256"],
    )
    assert proc.returncode == 0, proc.stderr
    response = json.loads(proc.stdout)
    generated = subprocess.run(
        [sys.executable,
         str(Path(__file__).resolve().parents[1] / "tools" / "generate.py"),
         "--root", str(mini_repo)],
        text=True, capture_output=True,
    )
    assert generated.returncode == 0, generated.stderr
    script = Path(__file__).resolve().parents[1] / "tools" / "verify_plan_receipt.py"
    verify = subprocess.run(
        [sys.executable, str(script), "--root", str(mini_repo),
         "--receipt", response["receipt_path"], "--unit", "unit-demo-l01",
         "--report", str(report_file), "--expect-artifacts", "module-demo"],
        text=True, capture_output=True,
    )
    assert verify.returncode == 0, verify.stderr


def _seal_one(root: Path, *, capability: str, payload: dict, key: str):
    seal = Path(__file__).resolve().parents[1] / "tools" / "seal_envelope.py"
    import subprocess
    import sys
    import tempfile

    import seal_envelope
    if capability in seal_envelope.REVIEW_REQUIRED_CAPABILITIES:
        with tempfile.TemporaryDirectory() as tmp:
            check_rec = Path(tmp) / "check.json"
            checked = subprocess.run(
                [sys.executable, str(seal), "--root", str(root),
                 "--capability", capability, "--payload", json.dumps(payload),
                 "--key", key, "--guards", "auto", "--check-out", str(check_rec)],
                text=True, capture_output=True, timeout=120)
            if checked.returncode != 0:
                return checked
            return subprocess.run(
                [sys.executable, str(seal), "--root", str(root),
                 "--guards-from", str(check_rec), "--submit"],
                text=True, capture_output=True, timeout=120)
    return subprocess.run(
        [sys.executable, str(seal), "--root", str(root),
         "--capability", capability, "--payload", json.dumps(payload),
         "--key", key, "--submit"],
        text=True, capture_output=True, timeout=120)


def _verify(root: Path, *extra: str):
    import subprocess
    import sys
    script = Path(__file__).resolve().parents[1] / "tools" / "verify_plan_receipt.py"
    return subprocess.run(
        [sys.executable, str(script), "--root", str(root), *extra],
        text=True, capture_output=True, timeout=120)


def _map_with_one_more_resource(root: Path) -> Path:
    """A v1-conformant map gaining one route-bound resource row."""
    import yaml
    from repo_builders import _structural_fixture
    map_path, _data = _structural_fixture(root)
    data = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    data["stages"][0]["resources"].append(
        {"id": "resource-demo-book-ch02", "kind": "read",
         "scope_triage": "required-now",
         "material_ref": {"route_id": "route-demo-book",
                          "inherit": ["label", "source_id", "locator",
                                      "angle", "angle_detail"]}})
    map_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8")
    return map_path


def test_verify_envelope_mode_admits_a_sealed_unit_map_import(
        mini_repo, tmp_path):
    """The sealed envelope is the evidence: the apply never produced a report."""
    from repo_builders import add_curriculum

    from learning_os.store.session_ledger import sealed_request_path

    add_curriculum(mini_repo)
    edited = _map_with_one_more_resource(mini_repo)
    applied = _seal_one(mini_repo, capability="unit.map.import",
                        payload={"unit_id": "unit-demo-l01",
                                 "file": str(edited), "replace": True},
                        key="verify-envelope-map-001")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    envelope = sealed_request_path(mini_repo, "verify-envelope-map-001")
    verify = _verify(mini_repo, "--envelope", str(envelope),
                     "--unit", "unit-demo-l01")
    assert verify.returncode == 0, verify.stdout + verify.stderr
    assert "state: committed-and-verified" in verify.stdout


def test_verify_envelope_mode_refuses_another_unit(mini_repo, tmp_path):
    from repo_builders import add_curriculum

    from learning_os.store.session_ledger import sealed_request_path

    add_curriculum(mini_repo)
    edited = _map_with_one_more_resource(mini_repo)
    applied = _seal_one(mini_repo, capability="unit.map.import",
                        payload={"unit_id": "unit-demo-l01",
                                 "file": str(edited), "replace": True},
                        key="verify-envelope-unit-001")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    envelope = sealed_request_path(mini_repo, "verify-envelope-unit-001")
    verify = _verify(mini_repo, "--envelope", str(envelope),
                     "--unit", "unit-demo-other")
    assert verify.returncode == 2
    assert "state: invalid-evidence" in verify.stdout


def test_verify_envelope_mode_refuses_a_non_plan_capability(mini_repo):
    from repo_builders import add_curriculum

    from learning_os.store.session_ledger import sealed_request_path

    add_curriculum(mini_repo)
    applied = _seal_one(mini_repo, capability="capture.create",
                        payload={"text": "not a plan revision"},
                        key="verify-envelope-cap-001")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    envelope = sealed_request_path(mini_repo, "verify-envelope-cap-001")
    verify = _verify(mini_repo, "--envelope", str(envelope),
                     "--unit", "unit-demo-l01")
    assert verify.returncode == 2
    assert "not for a supported plan revision" in verify.stderr


def test_verify_envelope_mode_reports_drift_as_committed_but_failed(
        mini_repo, tmp_path):
    from repo_builders import add_curriculum

    from learning_os.store.session_ledger import sealed_request_path

    add_curriculum(mini_repo)
    edited = _map_with_one_more_resource(mini_repo)
    applied = _seal_one(mini_repo, capability="unit.map.import",
                        payload={"unit_id": "unit-demo-l01",
                                 "file": str(edited), "replace": True},
                        key="verify-envelope-drift-001")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    map_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    map_path.write_text(map_path.read_text(encoding="utf-8") + "\n# drifted\n",
                        encoding="utf-8")
    envelope = sealed_request_path(mini_repo, "verify-envelope-drift-001")
    verify = _verify(mini_repo, "--envelope", str(envelope),
                     "--unit", "unit-demo-l01")
    assert verify.returncode == 1
    assert "state: committed-but-verification-failed" in verify.stdout
    assert "receipt write changed after commit" in verify.stderr


def test_verify_envelope_mode_refuses_an_envelope_that_never_committed(
        mini_repo, tmp_path):
    from repo_builders import add_curriculum

    add_curriculum(mini_repo)
    seal = Path(__file__).resolve().parents[1] / "tools" / "seal_envelope.py"
    import subprocess
    import sys
    edited = _map_with_one_more_resource(mini_repo)
    check_record = tmp_path / "check-record.json"
    envelope = tmp_path / "never-submitted.json"
    checked = subprocess.run(
        [sys.executable, str(seal), "--root", str(mini_repo),
         "--capability", "unit.map.import",
         "--payload", json.dumps({"unit_id": "unit-demo-l01",
                                  "file": str(edited), "replace": True}),
         "--key", "verify-envelope-never-001", "--guards", "auto",
         "--check-out", str(check_record)],
        text=True, capture_output=True, timeout=120)
    assert checked.returncode == 0, checked.stderr
    sealed = subprocess.run(
        [sys.executable, str(seal), "--root", str(mini_repo),
         "--guards-from", str(check_record),
         "--out", str(envelope)],
        text=True, capture_output=True, timeout=120)
    assert sealed.returncode == 0, sealed.stderr
    verify = _verify(mini_repo, "--envelope", str(envelope),
                     "--unit", "unit-demo-l01")
    assert verify.returncode == 3
    assert "state: not-applied-or-stale-preflight" in verify.stdout


def _acceptance_locator(rid):
    return "lecture-01.pdf" if rid == "route-demo-book" else f"lecture-01.pdf, PDF p. 1, {rid} worked example"


def _live_study_map() -> dict:
    def resource(rid, triage):
        return {"kind": "read", "label": f"Resource {rid}",
                "source_id": "source-demo-book", "locator": _acceptance_locator(rid),
                "route_id": rid, "scope_triage": triage}

    def stage(sid, number, title, resources):
        return {"id": sid, "number": number, "title": title, "status": "pending",
                "objective": f"Objective for {title}.",
                "done_when": [f"Done when {title} is understood."],
                "exam_critical": False, "concepts": [],
                "scope_triage": "required-now", "resources": resources,
                "working_note": "curriculum/modules/module-demo/units/unit-demo-l01"
                                f"/stages/{sid}/notes.md",
                "attachments": [], "source_feedback": []}

    return {"id": "study-map-demo-l01", "type": "study-map",
            "plan_template_version": 1, "unit_id": "unit-demo-l01",
            "status": "ready", "current_stage": "stage-demo-intro",
            "source_plan": {"path": "work/active/workspace-demo/CONTEXT.md",
                            "provenance": "operator"},
            "detours": [], "shelving": {"state": "none"},
            "stages": [
                stage("stage-demo-intro", 1, "Intro",
                      [resource("route-demo-book", "required-now"),
                       resource("route-demo-old", "required-now")]),
                stage("stage-demo-drill", 2, "Drill",
                      [resource("route-demo-sup", "helpful-now")]),
            ]}


def _acceptance_setup(mini_repo: Path):
    from repo_builders import write_yaml

    _sliced_unit(mini_repo, [
        _sliced_route("route-demo-book", "lecture-01.pdf"),
        _sliced_route("route-demo-old", _acceptance_locator("route-demo-old")),
        _sliced_route("route-demo-sup", _acceptance_locator("route-demo-sup"), scope="complementary"),
    ])
    unit_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    unit = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    unit["current_study_map"] = "study-map-demo-l01"
    write_yaml(unit_path, unit)
    live_map_doc = _live_study_map()
    write_yaml(mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml",
               live_map_doc)
    for _stage in live_map_doc["stages"]:
        note = mini_repo / _stage["working_note"]
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("", encoding="utf-8")
    resume_path = mini_repo / "curriculum/resume.yaml"
    resume = yaml.safe_load(resume_path.read_text(encoding="utf-8"))
    resume["stage_id"] = "stage-demo-intro"
    write_yaml(resume_path, resume)
    good = _valid_dossier(mini_repo, "route-demo-book", "lecture-01.pdf")
    from learning_os.derive.material_synthesis import (
        current_unit_material_basis,
        synthesis_destination,
    )
    basis = current_unit_material_basis(mini_repo, "unit-demo-l01")
    assessments = []
    for rid, status in (("route-demo-book", "deep-reviewed"),
                        ("route-demo-old", "deep-reviewed"),
                        ("route-demo-sup", "screened")):
        row = dict(good["route_assessments"][0])
        if status == "screened":
            row = {k: row[k] for k in ("route_id", "source_id", "locator",
                                       "review_status", "concept_ids")}
            row["reason"] = "Complementary background; screened, not deeply reviewed."
        row.update(route_id=rid, locator=_acceptance_locator(rid), review_status=status,
                   evidence=[{"locator": "lecture-01.pdf p.1",
                              "checksum": basis["material_checksums"][rid]}])
        assessments.append(row)
    good["basis"] = {**basis, "ai_provenance": good["basis"]["ai_provenance"]}
    good["route_assessments"] = assessments
    synthesis_destination(mini_repo, "unit-demo-l01").write_text(
        yaml.safe_dump(good, sort_keys=False), encoding="utf-8")
    _audit(mini_repo)
    from learning_os.app.validation_service import collect
    from learning_os.store.warning_baseline import write_baseline
    write_baseline(mini_repo, collect(mini_repo)[0], "acceptance fixture")
    return good


def test_acceptance_one_lecture_revision_end_to_end(mini_repo, tmp_path):
    """The L04 shape: add one, remove one, re-angle, re-triage, one receipt."""
    import copy
    import json

    from repo_builders import run_los, write_yaml

    from learning_os.derive.material_synthesis import current_unit_material_basis

    _acceptance_setup(mini_repo)
    new_route = _sliced_route("route-demo-new", _acceptance_locator("route-demo-new"))
    revision = _compact_revision(
        mini_repo,
        route_changes={
            "add": [{"source_id": "source-demo-book", "route": new_route}],
            "update": [{"route_id": "route-demo-book",
                        "fields": {"angle": "A sharper lecture-specific angle."}}],
            "remove": [{"route_id": "route-demo-old",
                        "reason": "Superseded by route-demo-new."}],
        },
        acknowledgments=[{
            "kind": "demotion", "target": "route-demo-old",
            "reason": "Superseded by route-demo-new; coverage retained.",
        }],
        claim_evidence=[
            {"claim_id": "covers:route-demo-old",
             "evidence": [{"kind": "quote", "ref": "material://source-demo-book/lecture-01.pdf",
                               "page": 1, "text": SLICED_LECTURE_TEXT}]},
            {"claim_id": "covers:route-demo-new",
             "evidence": [{"kind": "quote", "ref": "material://source-demo-book/lecture-01.pdf",
                               "page": 1, "text": SLICED_LECTURE_TEXT}]},
        ],
    )
    final_map = _live_study_map()
    intro = next(s for s in final_map["stages"] if s["id"] == "stage-demo-intro")
    intro["resources"] = [r for r in intro["resources"]
                          if r["route_id"] != "route-demo-old"]
    intro["resources"].append({"kind": "read", "label": "Resource route-demo-new",
                               "source_id": "source-demo-book",
                               "locator": new_route["locator"],
                               "route_id": "route-demo-new",
                               "scope_triage": "required-now"})
    revision["study_map"] = final_map

    source_map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    original = source_map_path.read_text(encoding="utf-8")
    try:
        staged = yaml.safe_load(original)
        staged["sources"][0]["unit_routes"] = [
            r for r in staged["sources"][0]["unit_routes"]
            if r.get("id") != "route-demo-old"]
        staged["sources"][0]["unit_routes"].append(
            {k: v for k, v in new_route.items()})
        staged["sources"][0]["unit_routes"][0]["angle"] = \
            "A sharper lecture-specific angle."
        source_map_path.write_text(yaml.safe_dump(staged, sort_keys=False),
                                   encoding="utf-8")
        changed_basis = current_unit_material_basis(mini_repo, "unit-demo-l01")
    finally:
        source_map_path.write_text(original, encoding="utf-8")
    old_dossier = yaml.safe_load(
        (mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/material-synthesis.yaml")
        .read_text(encoding="utf-8"))
    replacement = copy.deepcopy(old_dossier)
    replacement["basis"] = {**changed_basis,
                            "ai_provenance": old_dossier["basis"]["ai_provenance"]}
    kept = [a for a in old_dossier["route_assessments"]
            if a["route_id"] != "route-demo-old"]
    new_assessment = copy.deepcopy(kept[0])
    new_assessment.update(
        route_id="route-demo-new", locator=new_route["locator"], review_status="deep-reviewed",
        evidence=[{"locator": "lecture-01.pdf p.1",
                   "checksum": changed_basis["material_checksums"]["route-demo-new"]}])
    replacement["route_assessments"] = kept + [new_assessment]
    revision["material_synthesis"] = replacement

    revision_file = tmp_path / "l04-revision.yaml"
    write_yaml(revision_file, revision)
    assert revision_file.stat().st_size < 12288
    before = {p.name for p in (mini_repo / "operations" / "transactions").glob("transaction-*.yaml")}
    checked = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                      "--file", str(revision_file), "--check")
    assert checked.returncode == 0, checked.stderr
    report = json.loads(checked.stdout)
    assert sorted(report["routes_added"]) == ["route-demo-new"]
    assert sorted(report["routes_removed"]) == ["route-demo-old"]
    assert report["routes_updated"] == ["route-demo-book"]
    unit_diff = report["units"]["unit-demo-l01"]
    assert unit_diff["triage_after"] == {"required-now": 2, "helpful-now": 1}
    assert unit_diff["learner_state_changes"] == {}
    assert unit_diff["learner_state_preserved"]["stage-demo-intro"] == [
        "status", "completed", "working_note", "progress", "attachments",
        "source_feedback", "detour_id", "runtime_review"]
    assert report["synthesis"]["unit-demo-l01"]["after"]["fresh"] is True
    assert report["semantic_ack_required"] == []

    from gateway_helpers import file_sha256
    report_file = tmp_path / "acceptance-review.json"
    report_file.write_text(checked.stdout, encoding="utf-8")
    applied = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                      "--file", str(revision_file),
                      "--apply-reviewed-sha256", file_sha256(revision_file),
                      "--review-report", str(report_file))
    assert applied.returncode == 0, applied.stderr
    response = json.loads(applied.stdout)
    assert response["ok"] is True
    after = {p.name for p in (mini_repo / "operations" / "transactions").glob("transaction-*.yaml")}
    assert len(after - before) == 1
    from learning_os.store.loader import load_repo
    live_map = load_repo(mini_repo).module_source_maps["module-demo"]
    live_ids = sorted(r.get("id") for s in live_map["sources"]
                      for r in s["unit_routes"])
    assert live_ids == ["route-demo-book", "route-demo-new", "route-demo-sup"]


def test_plan_edit_context_audit_reports_shape(mini_repo):
    """The deterministic audit names counts, triage gaps and freshness."""
    import json

    from repo_builders import run_los

    _compact_setup(mini_repo)
    proc = run_los(mini_repo, "plan-edit-context", "unit-demo-l01", "--audit")
    assert proc.returncode == 0, proc.stderr
    audit = json.loads(proc.stdout)["unit_audit"]
    assert audit["routes"] == 1
    assert audit["routes_by_scope"] == {"current": 1}
    assert audit["synthesis"]["fresh"] is True
    assert audit["synthesis"]["deep_reviewed"] == 1
    assert audit["unplaced_routes"] == ["route-demo-book"]
    assert audit["current_or_prerequisite_unplaced"] == ["route-demo-book"]
    assert audit["exact_routes_with_unresolved_siblings"] == []


def test_reviewed_apply_refuses_changed_bytes(mini_repo, tmp_path):
    from repo_builders import run_los, write_yaml

    _compact_setup(mini_repo)
    revision_file = tmp_path / "l04-revision.yaml"
    write_yaml(revision_file, _compact_revision(mini_repo))
    from gateway_helpers import file_sha256
    sha = file_sha256(revision_file)
    revision_file.write_text(
        revision_file.read_text(encoding="utf-8") + "\n# edited after review\n",
        encoding="utf-8",
    )
    applied = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                      "--file", str(revision_file),
                      "--apply-reviewed-sha256", sha)
    assert applied.returncode == 2
    assert "changed since --check" in applied.stderr


def _reviewed_fixture(mini_repo, tmp_path, *, structural=False):
    from repo_builders import run_los, write_yaml

    _compact_setup(mini_repo)
    revision = _compact_revision(mini_repo, route_changes={"update": [{
        "route_id": "route-demo-book", "fields": {"angle": "Reviewed precise explanation."}}]})
    command, target = "unit-plan-revise", "unit-demo-l01"
    if structural:
        import copy

        from learning_os.store.loader import load_repo

        repo = load_repo(mini_repo)
        source_map = copy.deepcopy(repo.module_source_maps["module-demo"])
        source_map["sources"][0]["unit_routes"][0]["angle"] = "Reviewed precise explanation."
        revision = {"module_id": "module-demo", "plan_contract": _plan_contract(_audit(mini_repo)),
                    "source_map": source_map, "units": [{"unit": repo.units[target].data}]}
        command, target = "module-plan-import", "module-demo"
    revision_file = tmp_path / "revision.yaml"
    write_yaml(revision_file, revision)
    checked = run_los(mini_repo, command, target, "--file", str(revision_file), "--check")
    assert checked.returncode == 0, checked.stderr
    report = json.loads(checked.stdout)
    report_file = tmp_path / "review.json"
    report_file.write_text(checked.stdout, encoding="utf-8")
    apply_args = (command, target, "--file", str(revision_file),
                  "--apply-reviewed-sha256", report["reviewed_file_sha256"],
                  "--review-report", str(report_file))
    return report, report_file, revision_file, apply_args


def _ledger_only_fixture(mini_repo, tmp_path):
    from repo_builders import run_los, write_yaml

    from learning_os.derive.semantics.lineage import dump_ledger, emit_route_covers

    _compact_setup(mini_repo)
    prior = emit_route_covers(
        route_id="route-demo-book", covers=["knowledge-demo-expectation"], read_revisions={},
        judged_by="prior-review", admitted_by={"request_id": "prior", "idempotency_key": "prior"},
        source_hashes={"route-content:route-demo-book": "sha256:" + "0" * 64})
    ledger = mini_repo / "operations/transactions/lineage.yaml"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(dump_ledger({prior.claim_id: prior}))
    revision = _compact_revision(mini_repo, claim_evidence=[{
        "claim_id": prior.claim_id,
        "evidence": [{"kind": "quote", "ref": "material://source-demo-book/lecture-01.pdf",
                      "text": SLICED_LECTURE_TEXT, "page": 1}]}])
    draft = tmp_path / "rejudge.yaml"
    write_yaml(draft, revision)
    checked = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01", "--file", str(draft), "--check")
    assert checked.returncode == 0, checked.stderr
    report_file = tmp_path / "rejudge-check.json"
    report_file.write_text(checked.stdout)
    report = json.loads(checked.stdout)
    args = ("unit-plan-revise", "unit-demo-l01", "--file", str(draft),
            "--review-report", str(report_file), "--apply-reviewed-sha256", report["reviewed_file_sha256"])
    return report, report_file, args


def test_ledger_only_rejudgment_preserves_authored_bytes_and_verifies_receipt(mini_repo, tmp_path):
    import subprocess
    import sys

    from repo_builders import run_los

    from learning_os.derive.semantics.lineage import load_ledger
    from learning_os.store.revisions import load_revisions

    report, report_file, args = _ledger_only_fixture(mini_repo, tmp_path)
    assert report["expected_write_paths"] == ["operations/transactions/lineage.yaml"]
    assert report["commit_artifact_ids"] == ["file:operations/transactions/lineage.yaml"]
    assert report["expected_write_sha256"] == {}
    authored = {path: path.read_bytes() for path in (mini_repo / "curriculum/modules/module-demo").rglob("*") if path.is_file()}
    before_revisions = load_revisions(mini_repo)
    applied = run_los(mini_repo, *args)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    response = json.loads(applied.stdout)
    assert {path: path.read_bytes() for path in authored} == authored
    revisions = load_revisions(mini_repo)
    assert revisions == {**before_revisions, "file:operations/transactions/lineage.yaml": 1}
    record = load_ledger(mini_repo)["covers:route-demo-book"]
    assert record.supersedes is not None
    # Excerpts appear in the outside review file, never in committed effects.
    receipt = yaml.safe_load((mini_repo / response["receipt_path"]).read_text())
    for row in receipt["writes"]:
        assert SLICED_LECTURE_TEXT.encode() not in (mini_repo / row["path"]).read_bytes()
    replay = run_los(mini_repo, *args)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert json.loads(replay.stdout)["replayed"] is True
    generated = subprocess.run([sys.executable, str(REPO_ROOT / "tools/generate.py"), "--root", str(mini_repo)],
                               capture_output=True, text=True)
    assert generated.returncode == 0, generated.stderr
    verified = subprocess.run([sys.executable, str(REPO_ROOT / "tools/verify_plan_receipt.py"),
                               "--root", str(mini_repo), "--unit", "unit-demo-l01", "--report", str(report_file)],
                              capture_output=True, text=True)
    assert verified.returncode == 0, verified.stdout + verified.stderr


@pytest.mark.parametrize("capability", ["route.patch", "module.plan.import", "unit.plan.revise", "source.record.revise",
                                        "unit.material-synthesis.publish", "lineage.restamp"])
def test_reviewed_ledger_only_repair_refuses_each_interposed_lineage_writer(mini_repo, tmp_path, capability):
    from repo_builders import run_los

    from learning_os.store.transactions import TransactionService, artifact_revision

    _, _, args = _ledger_only_fixture(mini_repo, tmp_path)
    path = mini_repo / "operations/transactions/lineage.yaml"
    # Exercise the shared artifact using each existing writer's actual grant.
    TransactionService(mini_repo, _unmediated_test_only=True).commit(capability=capability,
        writes={path: path.read_bytes()}, artifact_ids=["file:operations/transactions/lineage.yaml"])
    before = path.read_bytes()
    refused = run_los(mini_repo, *args)
    assert refused.returncode != 0
    assert "REVISION_CONFLICT" in refused.stdout + refused.stderr
    assert path.read_bytes() == before
    assert artifact_revision(mini_repo, "file:operations/transactions/lineage.yaml") == 1


@pytest.mark.parametrize("structural", [False, True])
def test_reviewed_request_retries_exactly_once(mini_repo, tmp_path, structural):
    from repo_builders import run_los

    report, _, _, args = _reviewed_fixture(mini_repo, tmp_path, structural=structural)
    first = run_los(mini_repo, *args)
    assert first.returncode == 0, first.stdout + first.stderr
    second = run_los(mini_repo, *args)
    assert second.returncode == 0, second.stdout + second.stderr
    one, two = json.loads(first.stdout), json.loads(second.stdout)
    assert two["replayed"] is True
    assert two["transaction_id"] == one["transaction_id"]
    assert one["request_id"] == report["gateway_envelope"]["request_id"]
    assert len(list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))) == 1


@pytest.mark.parametrize("structural", [False, True])
def test_reviewed_request_refuses_intervening_changes(mini_repo, tmp_path, structural):
    from repo_builders import run_los

    from learning_os.store.fingerprint import canonical_fingerprint

    _, _, _, args = _reviewed_fixture(mini_repo, tmp_path, structural=structural)
    (mini_repo / "work/inbox/intervening.md").write_text("New learner input.\n", encoding="utf-8")
    before = canonical_fingerprint(mini_repo)
    refused = run_los(mini_repo, *args)
    assert refused.returncode != 0
    assert "STALE_SNAPSHOT" in refused.stdout
    assert canonical_fingerprint(mini_repo) == before
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


def test_reviewed_apply_uses_only_the_verified_read(mini_repo, tmp_path, monkeypatch):
    import los
    from learning_os.app.handlers import plan as module

    _, _, revision_file, args = _reviewed_fixture(mini_repo, tmp_path)
    original = module._read_content_bound_file
    calls = []

    def swapped(path, *a, **kw):
        result = original(path, *a, **kw)
        if Path(path) == revision_file:
            calls.append(path)
            revision_file.write_text("unit_id: not-the-reviewed-unit\n", encoding="utf-8")
        return result

    monkeypatch.setattr(module, "_read_content_bound_file", swapped)
    namespace = los.build_parser().parse_args(["--root", str(mini_repo), *args])
    assert namespace.func(namespace) == 0
    assert len(calls) == 1
    from learning_os.store.loader import load_repo
    route = load_repo(mini_repo).module_source_maps["module-demo"]["sources"][0]["unit_routes"][0]
    assert route["angle"] == "Reviewed precise explanation."


def test_removed_stage_is_refused_even_with_acknowledgment(mini_repo, tmp_path):
    from repo_builders import run_los, write_yaml

    _acceptance_setup(mini_repo)
    final_map = _live_study_map()
    final_map["stages"].pop()
    revision = _compact_revision(mini_repo, study_map=final_map, acknowledgments=[{
        "kind": "learner-state", "target": "unit-demo-l01", "reason": "Attempt to delete stage."}])
    path = tmp_path / "drop.yaml"
    write_yaml(path, revision)
    checked = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01", "--file", str(path), "--check")
    assert checked.returncode != 0
    assert "learner-state preservation" in checked.stderr
    assert "stage-demo-drill removed" in checked.stderr


@pytest.mark.parametrize("change", ["remove", "replace", "duplicate", "move"])
def test_resource_evidence_preservation_is_per_stage_and_occurrence(change):
    import copy

    from learning_os.app._plan_gate import _unit_semantic_diff

    before = _live_study_map()
    resource = before["stages"][0]["resources"][0]
    resource["independent_evidence"] = {"reviewed_by": "operator"}
    if change == "duplicate":
        before["stages"][0]["resources"].append(copy.deepcopy(resource))
    after = copy.deepcopy(before)
    if change == "replace":
        after["stages"][0]["resources"][0]["independent_evidence"] = {}
    else:
        removed = after["stages"][0]["resources"].pop(0)
        if change == "move":
            after["stages"][1]["resources"].append(removed)
    diff = _unit_semantic_diff({}, {}, before, after)
    assert diff["destructive_learner_changes"]
    assert diff["resource_learner_changes"]


@pytest.mark.parametrize("change", ["new", "depth", "triage", "duplicate-placement", "unchanged"])
def test_advanced_promotion_uses_staged_routes_and_every_placement(change):
    import copy

    from learning_os.app._plan_gate import _unit_semantic_diff

    route = _sliced_route("route-demo-book", "lecture-01.pdf")
    route["depth"] = "advanced-reference"
    after_map = {"sources": [{"source_id": "source-demo-book", "unit_routes": [route]}]}
    before_map = copy.deepcopy(after_map)
    after = _live_study_map()
    before = copy.deepcopy(after)
    if change == "new":
        before_map["sources"][0]["unit_routes"] = []
        before["stages"][0]["resources"] = []
    elif change == "depth":
        before_map["sources"][0]["unit_routes"][0]["depth"] = "course-aligned"
    elif change in {"triage", "duplicate-placement"}:
        before["stages"][0]["resources"][0]["scope_triage"] = "reference-only"
    if change == "duplicate-placement":
        extra = copy.deepcopy(after["stages"][0]["resources"][0])
        extra["scope_triage"] = "reference-only"
        after["stages"][1]["resources"].append(extra)
    diff = _unit_semantic_diff(before_map, after_map, before, after)
    assert diff["promoted_advanced_reference"] == ([] if change == "unchanged" else ["route-demo-book"])


@pytest.mark.parametrize("damage", ["missing-manifest", "wrong-unit", "wrong-request", "wrong-hash", "wrong-artifacts", "unsafe-path", "malformed-report", "missing-hash"])
def test_receipt_verifier_fails_closed(mini_repo, tmp_path, damage):
    import subprocess
    import sys

    from repo_builders import run_los

    report, report_file, _, args = _reviewed_fixture(mini_repo, tmp_path)
    applied = run_los(mini_repo, *args)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    response = json.loads(applied.stdout)
    unit = "unit-demo-l01"
    if damage == "missing-manifest":
        (mini_repo / "generated/manifest.json").unlink()
    elif damage == "wrong-unit":
        unit = "unit-demo-l02"
    elif damage == "wrong-request":
        report["gateway_envelope"]["request_id"] = "request-another"
    elif damage == "wrong-hash":
        key = next(iter(report["expected_write_sha256"]))
        report["expected_write_sha256"][key] = "0" * 64
    elif damage == "wrong-artifacts":
        report["commit_artifact_ids"].append("unit-unrelated")
    elif damage == "malformed-report":
        report["gateway_envelope"]["schema_version"] = "invalid"
    elif damage == "missing-hash":
        report["expected_write_sha256"] = {}
    elif damage == "unsafe-path":
        path = mini_repo / response["receipt_path"]
        receipt = yaml.safe_load(path.read_text())
        receipt["writes"][0]["path"] = "../outside.yaml"
        path.write_text(yaml.safe_dump(receipt), encoding="utf-8")
    report_file.write_text(json.dumps(report), encoding="utf-8")
    proc = subprocess.run([sys.executable, str(REPO_ROOT / "tools/verify_plan_receipt.py"),
                           "--root", str(mini_repo), "--receipt", response["receipt_path"],
                           "--unit", unit, "--report", str(report_file)], capture_output=True, text=True)
    assert proc.returncode != 0, proc.stdout
    assert "Traceback" not in proc.stderr


def test_make_entrypoints_parse(repo_root):
    import subprocess

    # "setup" carries shell conditionals (stale-venv recovery, JF-01):
    # a quoting slip breaks every fresh clone, so it parses here.
    for target in ("help", "plan-check", "system-check", "setup", "setup-lean",
                   "check-python"):
        result = subprocess.run(["make", "-n", target], cwd=repo_root, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_setup_lean_overrides_no_pip_environment_option(repo_root):
    import re
    import subprocess

    # make exports a command-line override into every recipe's environment,
    # and pip reads PIP_<OPTION> variables as option defaults. The first
    # setup-lean passed PIP_EDITABLE=., so `pip install --upgrade pip` and
    # pip's own build-dependency install also installed `-e .`, and every
    # fresh clone failed. `make -n` parses fine either way, hence this check.
    result = subprocess.run(["make", "-n", "setup-lean"], cwd=repo_root,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not re.search(r"\bPIP_[A-Z_]+=", result.stdout), result.stdout


def test_check_python_refuses_an_unusable_interpreter(repo_root):
    import subprocess

    # F-s13-verify-01: a bogus PYTHON must fail in the viability gate,
    # before `setup` may touch the existing .venv. The gate itself never
    # writes, so this runs against the repo under test with no fixture.
    result = subprocess.run(["make", "check-python", "PYTHON=python9.9-nonexistent"],
                            cwd=repo_root, capture_output=True, text=True)
    assert result.returncode != 0
    assert "refusing to touch" in result.stdout + result.stderr


def test_check_python_accepts_the_running_interpreter(repo_root):
    import subprocess
    import sys

    result = subprocess.run(["make", "check-python", f"PYTHON={sys.executable}"],
                            cwd=repo_root, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr + result.stdout


def test_reviewed_apply_rolls_back_all_writes_on_publish_failure(mini_repo, tmp_path, monkeypatch):
    import los
    from learning_os.app import commit as commit_module
    from learning_os.store.fingerprint import canonical_fingerprint

    _, _, _, args = _reviewed_fixture(mini_repo, tmp_path)
    before = canonical_fingerprint(mini_repo)
    prepare = commit_module.prepare_repo
    calls = []

    def fail_once(repo, *, inputs_before, canonical_before):
        calls.append(repo)
        if len(calls) == 1:
            raise OSError("injected projection failure")
        return prepare(repo, inputs_before=inputs_before, canonical_before=canonical_before)

    monkeypatch.setattr(commit_module, "prepare_repo", fail_once)
    namespace = los.build_parser().parse_args(["--root", str(mini_repo), *args])
    assert namespace.func(namespace) != 0
    assert canonical_fingerprint(mini_repo) == before
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))
    # Retrying the same reviewed request after a proven rollback is safe.
    assert namespace.func(namespace) == 0
    assert len(list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))) == 1


def test_route_only_coverage_revision_pins_route_and_nodes_not_owners(mini_repo, tmp_path):
    import copy

    from repo_builders import run_los, write_yaml

    from learning_os.app.check import staged_shadow as _staged_shadow
    from learning_os.derive.material_synthesis import current_unit_material_basis
    from learning_os.derive.semantics.lineage import load_ledger
    from learning_os.store.revisions import load_revisions

    good = _compact_setup(mini_repo)
    map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    staged = yaml.safe_load(map_path.read_text())
    covers = ["knowledge-demo-expectation", "knowledge-demo-outcomes"]
    staged["sources"][0]["unit_routes"][0]["covers"] = covers
    with _staged_shadow(mini_repo, {map_path: yaml.safe_dump(staged, sort_keys=False)}) as shadow:
        basis = current_unit_material_basis(shadow, "unit-demo-l01")
    dossier = copy.deepcopy(good)
    dossier["basis"] = {**basis, "ai_provenance": good["basis"]["ai_provenance"]}
    revision = _compact_revision(mini_repo,
        route_changes={"update": [{"route_id": "route-demo-book", "fields": {"covers": covers}}]},
        material_synthesis=dossier,
        claim_evidence=[{"claim_id": "covers:route-demo-book",
                         "evidence": [{"kind": "quote", "ref": "material://source-demo-book/lecture-01.pdf",
                               "page": 1, "text": SLICED_LECTURE_TEXT}]}])
    file = tmp_path / "coverage.yaml"
    write_yaml(file, revision)
    checked = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01", "--file", str(file), "--check")
    assert checked.returncode == 0, checked.stderr
    report = json.loads(checked.stdout)
    assert "unit-demo-l01" not in report["expected_revisions"]
    saved = tmp_path / "coverage-report.json"
    saved.write_text(checked.stdout, encoding="utf-8")
    applied = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01", "--file", str(file),
                      "--apply-reviewed-sha256", report["reviewed_file_sha256"],
                      "--review-report", str(saved))
    assert applied.returncode == 0, applied.stdout + applied.stderr
    claim = load_ledger(mini_repo)["covers:route-demo-book"]
    revisions = load_revisions(mini_repo)
    # Covers claims stamp no artifact revisions — not even the owners the
    # transaction incremented. The claim reads its route row plus the two
    # covered nodes; the module revision below only proves the commit
    # itself still bumped its owner.
    assert revisions["module-demo"] == 1
    assert dict(claim.derived_from.revisions) == {}
    hashes = dict(claim.derived_from.source_hashes)
    assert "route-content:route-demo-book" in hashes
    assert "node-content:knowledge-demo-expectation" in hashes
    assert "node-content:knowledge-demo-outcomes" in hashes
    records = load_ledger(mini_repo)
    assert f"dossier:{dossier['id']}" in records
    from learning_os.derive.semantics.claim_status import live_evidence_digest
    from learning_os.derive.semantics.lineage import CONTRACT_VERSION, effective_statuses

    dossier_claim = records[f"dossier:{dossier['id']}"]
    hashes = {key: live_evidence_digest(mini_repo, key, {})
              for key, _ in dossier_claim.derived_from.source_hashes}
    assert effective_statuses(records, CONTRACT_VERSION, revisions, hashes)[dossier_claim.claim_id].status == "supported"


def _report_out_revision(mini_repo, tmp_path):
    """A valid angle-only revision file for --report-out tests."""
    from repo_builders import write_yaml

    _compact_setup(mini_repo)
    draft = tmp_path / "revision.yaml"
    write_yaml(draft, _compact_revision(
        mini_repo,
        route_changes={"update": [{
            "route_id": "route-demo-book",
            "fields": {"angle": "A sharper lecture-specific angle."}}]},
    ))
    return draft


def test_report_out_saves_complete_report_with_compact_stdout(mini_repo, tmp_path):
    """--report-out saves the bare-check bytes; stdout keeps the review only."""
    import hashlib

    from gateway_helpers import file_sha256
    from repo_builders import run_los

    draft = _report_out_revision(mini_repo, tmp_path)
    bare = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                   "--file", str(draft), "--check")
    assert bare.returncode == 0, bare.stderr
    saved_path = tmp_path / "check.json"
    proc = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                   "--file", str(draft), "--check",
                   "--report-out", str(saved_path))
    assert proc.returncode == 0, proc.stderr
    saved_bytes = saved_path.read_bytes()
    saved = json.loads(saved_bytes)
    # The saved report is the bare-check report: identical except the fresh
    # per-run envelope identity (request_id, idempotency_key) each preflight
    # mints. Everything else, including the inline reviewed record, matches.
    bare_report = json.loads(bare.stdout)
    for report in (bare_report, saved):
        assert report["gateway_envelope"].pop("request_id").startswith("request-")
        assert report["gateway_envelope"].pop("idempotency_key")
    assert saved == bare_report
    assert saved["gateway_envelope"]["capability"] == "unit.plan.revise"
    compact = json.loads(proc.stdout)
    assert "gateway_envelope" not in compact
    assert "approval" not in proc.stdout.lower()
    pointer = compact.pop("saved_report")
    assert pointer["path"] == str(saved_path.resolve())
    assert pointer["sha256"] == "sha256:" + hashlib.sha256(saved_bytes).hexdigest()
    assert pointer["bytes"] == len(saved_bytes)
    assert compact == {key: value for key, value in saved.items()
                       if key != "gateway_envelope"}
    assert compact["canonical_files_written"] == 0
    assert compact["reviewed_file_sha256"] == file_sha256(draft)


def test_report_out_ignores_unchanged_content_growth(mini_repo, tmp_path):
    """A 50 KB unchanged study map stays in the saved envelope, not stdout."""
    import copy

    from repo_builders import run_los, write_yaml

    _acceptance_setup(mini_repo)
    live = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    study_map = yaml.safe_load(live.read_text(encoding="utf-8"))
    for stage in study_map["stages"]:
        stage["objective"] = "UNCHANGED-PREFLIGHT-CONTEXT. " * 800
    write_yaml(live, study_map)
    from learning_os.app.validation_service import collect
    from learning_os.store.warning_baseline import write_baseline
    write_baseline(mini_repo, collect(mini_repo)[0], "report-out volume fixture")
    revision = _compact_revision(
        mini_repo,
        study_map=copy.deepcopy(study_map),
        route_changes={"update": [{
            "route_id": "route-demo-book",
            "fields": {"angle": "A sharper lecture-specific angle."}}]},
    )
    draft = tmp_path / "revision.yaml"
    write_yaml(draft, revision)
    saved_path = tmp_path / "check.json"
    proc = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                   "--file", str(draft), "--check",
                   "--report-out", str(saved_path))
    assert proc.returncode == 0, proc.stderr
    assert len(proc.stdout.encode("utf-8")) < 5 * 1024
    assert "UNCHANGED-PREFLIGHT-CONTEXT" not in proc.stdout
    saved_text = saved_path.read_text(encoding="utf-8")
    assert saved_text.count("UNCHANGED-PREFLIGHT-CONTEXT") > 500
    assert json.loads(saved_text)["canonical_files_written"] == 0


def test_report_out_saved_report_applies_retries_and_refuses_tamper(mini_repo, tmp_path):
    """Apply, exact retry, and tamper refusal all run against the saved report."""
    from gateway_helpers import file_sha256
    from repo_builders import run_los

    from learning_os.store.fingerprint import canonical_fingerprint
    from learning_os.store.loader import load_repo

    draft = _report_out_revision(mini_repo, tmp_path)
    saved_path = tmp_path / "check.json"
    checked = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                      "--file", str(draft), "--check",
                      "--report-out", str(saved_path))
    assert checked.returncode == 0, checked.stderr
    sha = json.loads(saved_path.read_bytes())["reviewed_file_sha256"]
    assert sha == file_sha256(draft)
    before = canonical_fingerprint(mini_repo)
    transactions = mini_repo / "operations/transactions"

    def _apply(report):
        return run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                       "--file", str(draft), "--apply-reviewed-sha256", sha,
                       "--review-report", str(report))

    tampered = json.loads(saved_path.read_text(encoding="utf-8"))
    tampered["reviewed_file_sha256"] = "sha256:" + "f" * 64
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    refused = _apply(tampered_path)
    assert refused.returncode != 0
    assert canonical_fingerprint(mini_repo) == before
    assert list(transactions.glob("transaction-*.yaml")) == []

    compact_as_report = tmp_path / "compact.json"
    compact_as_report.write_text(checked.stdout, encoding="utf-8")
    refused = _apply(compact_as_report)
    assert refused.returncode == 2
    assert "no prepared gateway envelope" in refused.stderr
    assert canonical_fingerprint(mini_repo) == before

    applied = _apply(saved_path)
    assert applied.returncode == 0, applied.stderr
    first = json.loads(applied.stdout)
    assert first["ok"] is True
    assert first["capability"] == "unit.plan.revise"
    assert len(list(transactions.glob("transaction-*.yaml"))) == 1
    live_map = load_repo(mini_repo).module_source_maps["module-demo"]
    row = next(route for source in live_map["sources"]
               for route in source["unit_routes"]
               if route.get("id") == "route-demo-book")
    assert row["angle"] == "A sharper lecture-specific angle."

    replayed = _apply(saved_path)
    assert replayed.returncode == 0, replayed.stderr
    second = json.loads(replayed.stdout)
    assert second["replayed"] is True
    assert second["transaction_id"] == first["transaction_id"]
    assert len(list(transactions.glob("transaction-*.yaml"))) == 1


def test_report_out_refuses_bad_combinations_and_bad_targets(mini_repo, tmp_path):
    """Apply/staged-basis/non-check combos and dangerous targets fail closed."""
    from gateway_helpers import file_sha256
    from repo_builders import run_los

    from learning_os.store.fingerprint import canonical_fingerprint

    draft = _report_out_revision(mini_repo, tmp_path)
    before = canonical_fingerprint(mini_repo)
    target = tmp_path / "check.json"
    base = ["unit-plan-revise", "unit-demo-l01", "--file", str(draft)]

    proc = run_los(mini_repo, *base,
                   "--apply-reviewed-sha256", file_sha256(draft),
                   "--review-report", str(target),
                   "--report-out", str(target))
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "--report-out" in proc.stderr

    proc = run_los(mini_repo, *base, "--check",
                   "--staged-basis", "unit-demo-l01",
                   "--report-out", str(target))
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "staged-basis" in proc.stderr

    proc = run_los(mini_repo, *base,
                   "--expected-snapshot", "sha256:" + "0" * 64,
                   "--report-out", str(target))
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "--report-out" in proc.stderr

    in_repo = mini_repo / "check.json"
    proc = run_los(mini_repo, *base, "--check", "--report-out", str(in_repo))
    assert proc.returncode == 2
    assert not in_repo.exists()

    draft_bytes = draft.read_bytes()
    proc = run_los(mini_repo, *base, "--check", "--report-out", str(draft))
    assert proc.returncode == 2
    assert draft.read_bytes() == draft_bytes

    sentinel = tmp_path / "existing.json"
    sentinel.write_text("SENTINEL", encoding="utf-8")
    proc = run_los(mini_repo, *base, "--check", "--report-out", str(sentinel))
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert sentinel.read_text(encoding="utf-8") == "SENTINEL"

    proc = run_los(mini_repo, *base, "--check",
                   "--report-out", str(tmp_path / "missing-dir" / "check.json"))
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert canonical_fingerprint(mini_repo) == before


def test_report_out_stays_out_of_gateway_payloads(mini_repo: Path):
    """The CLI-only output flag is not part of the unit.plan.revise contract."""
    from learning_os.app.gateway import prepare_dispatch
    from learning_os.store.contracts.capability_catalog import command_definitions
    from learning_os.store.contracts.payloads import payload_schema

    repo_root = Path(__file__).resolve().parent.parent
    assert "report_out" not in payload_schema(
        "unit.plan.revise", repo_root)["properties"]

    definitions = command_definitions(mini_repo)
    envelope = {
        "schema_version": 2,
        "request_id": "request-smuggled-report-out",
        "idempotency_key": "smuggled-report-out-001",
        "capability": "unit.plan.revise",
        "channel": "codex",
        "expected_snapshot": "sha256:" + "0" * 64,
        "expected_revisions": {},
        "approval": {"kind": "operator-approval",
                     "subject_sha256": "sha256:" + "0" * 64},
    }

    with pytest.raises(Exception, match="report_out"):
        prepare_dispatch(mini_repo, definitions["unit.plan.revise"], envelope,
                         {"unit_id": "unit-demo-l01", "record": {},
                          "report_out": "/tmp/check.json"})


def test_overnight_legacy_route_update_remove_and_collision():
    from learning_os.domain.plan_import import (
        apply_unit_route_changes,
        source_map_routes_with_source,
    )
    from learning_os.domain.route_identity import deterministic_route_id
    route = {"unit_id": "unit-demo", "title": "Old", "locator": "book.pdf, PDF p. 1"}
    rid = deterministic_route_id("module-demo", "source-demo", route)
    original = {"module_id": "module-demo", "sources": [{"source_id": "source-demo", "unit_routes": [route]}]}
    assert rid in source_map_routes_with_source(original)
    updated, summary, errors = apply_unit_route_changes(original, "module-demo", "unit-demo",
        {"update": [{"route_id": rid, "fields": {"title": "Changed"}}]})
    assert not errors and summary["updated"] == [rid]
    assert updated["sources"][0]["unit_routes"][0]["id"] == rid
    assert "id" not in route
    removed, _, errors = apply_unit_route_changes(original, "module-demo", "unit-demo",
        {"remove": [{"route_id": rid, "reason": "Reviewed removal"}]})
    assert not errors and removed["sources"][0]["unit_routes"] == []
    _, _, errors = apply_unit_route_changes(original, "module-demo", "unit-demo",
        {"add": [{"source_id": "source-demo", "route": {**route, "id": rid}}]})
    assert any("duplicates existing route" in error for error in errors)


def test_overnight_plan_check_shares_one_shadow_and_two_loaded_models(mini_repo, tmp_path, monkeypatch, capsys):
    import contextlib

    import los
    from learning_os.app import _plan_gate, context
    from learning_os.app.handlers import plan
    from learning_os.derive import material_synthesis
    from learning_os.store.loader import load_repo
    draft = _report_out_revision(mini_repo, tmp_path)
    loads, shadows = [], []
    original_shadow = _plan_gate._staged_shadow
    def counted(root):
        loads.append(root)
        return load_repo(root)
    @contextlib.contextmanager
    def shadow(root, writes):
        shadows.append(root)
        with original_shadow(root, writes) as staged:
            yield staged
    for module in (context, _plan_gate, material_synthesis):
        monkeypatch.setattr(module, "load_repo", counted)
    monkeypatch.setattr(plan, "_staged_shadow", shadow)
    monkeypatch.setattr(_plan_gate, "_staged_shadow", shadow)
    args = los.build_parser().parse_args(["--root", str(mini_repo), "unit-plan-revise", "unit-demo-l01", "--file", str(draft), "--check"])
    assert args.func(args) == 0
    assert len(loads) == 2 and len(shadows) == 1


# ------------------------------------------------ compact stage/unit fields
def _stamp_template(mini_repo: Path) -> None:
    from repo_builders import write_yaml as _write_yaml

    path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["plan_template_version"] = 1
    data["stages"][0].update(number=1, exam_critical=False, concepts=[])
    _write_yaml(path, data)


def _two_stage_unit(mini_repo: Path) -> None:
    """Give the sliced unit a second stage so order changes are real."""
    import copy as _copy

    from repo_builders import write_yaml as _write_yaml

    _compact_setup(mini_repo)
    path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["plan_template_version"] = 1
    first = data["stages"][0]
    first.update(number=1, exam_critical=False, concepts=[],
                 knowledge_node_id="knowledge-demo-expectation")
    second = _copy.deepcopy(first)
    second.update(
        id="stage-demo-2", number=2, title="Second stage", status="pending",
        knowledge_node_id="knowledge-demo-outcomes",
        resources=[], working_note=(
            "curriculum/modules/module-demo/units/unit-demo-l01/"
            "stages/stage-demo-2/notes.md"))
    note = mini_repo / second["working_note"]
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("", encoding="utf-8")
    data["stages"].append(second)
    _write_yaml(path, data)


def _check_revision(mini_repo, tmp_path, revision, name="revision.yaml"):
    from repo_builders import run_los
    from repo_builders import write_yaml as _write_yaml

    draft = tmp_path / name
    _write_yaml(draft, revision)
    return run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                   "--file", str(draft), "--check")


def test_unit_revision_stage_patches_patch_in_place(mini_repo, tmp_path):
    _compact_setup(mini_repo)
    _stamp_template(mini_repo)
    revision = _compact_revision(mini_repo, stage_patches=[
        {"stage_id": "stage-demo", "fields": {"title": "Patched stage title"}}])
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["canonical_files_written"] == 0


def test_unit_revision_unit_patch_and_stage_addition(mini_repo, tmp_path):
    _compact_setup(mini_repo)
    _stamp_template(mini_repo)
    revision = _compact_revision(
        mini_repo,
        unit_patch={"title": "Retitled lecture"},
        stage_additions=[{
            "after_stage_id": "stage-demo",
            "stage": {"id": "stage-demo-extra", "title": "Extra stage",
                      "objective": "Practise the derivation.",
                      "knowledge_node_id": "knowledge-demo-expectation",
                      "concepts": [], "exam_critical": False,
                      "scope_triage": "required-now",
                      "done_when": ["Show the working."], "resources": []},
        }])
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode == 0, proc.stderr


def test_unit_revision_unit_patch_refuses_identity_fields(mini_repo, tmp_path):
    _compact_setup(mini_repo)
    _stamp_template(mini_repo)
    revision = _compact_revision(mini_repo, unit_patch={"status": "complete"})
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode != 0
    assert "unit_patch" in proc.stderr


def test_unit_revision_stage_order_needs_a_declaration(mini_repo, tmp_path):
    _two_stage_unit(mini_repo)
    revision = _compact_revision(
        mini_repo, stage_order=["stage-demo-2", "stage-demo"])
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode != 0
    assert "reorders existing stages" in proc.stderr


def test_unit_revision_addition_positioned_by_order_needs_no_declaration(mini_repo, tmp_path):
    _compact_setup(mini_repo)
    _stamp_template(mini_repo)
    revision = _compact_revision(
        mini_repo,
        stage_additions=[{
            "after_stage_id": "stage-demo",
            "stage": {"id": "stage-demo-extra", "title": "Extra stage",
                      "objective": "Practise the derivation.",
                      "knowledge_node_id": "knowledge-demo-expectation",
                      "concepts": [], "exam_critical": False,
                      "scope_triage": "required-now",
                      "done_when": ["Show the working."], "resources": []},
        }],
        stage_order=["stage-demo-extra", "stage-demo"])
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode == 0, proc.stderr


def test_unit_revision_stage_order_with_a_declaration(mini_repo, tmp_path):
    _two_stage_unit(mini_repo)
    revision = _compact_revision(
        mini_repo, stage_order=["stage-demo-2", "stage-demo"])
    revision["plan_contract"]["intentional_reorder"] = "Work the second stage first."
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode == 0, proc.stderr


def test_unit_revision_full_map_and_compact_fields_refuse_together(mini_repo, tmp_path):
    _compact_setup(mini_repo)
    _stamp_template(mini_repo)
    revision = _compact_revision(
        mini_repo, stage_patches=[
            {"stage_id": "stage-demo", "fields": {"title": "Patched"}}])
    revision["study_map"] = {"unit_id": "unit-demo-l01"}
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode != 0
    assert "cannot combine" in proc.stderr


def test_unit_revision_report_out_allows_venv_scratch(mini_repo, tmp_path):
    from repo_builders import run_los
    from repo_builders import write_yaml as _write_yaml

    from learning_os.store.fingerprint import canonical_fingerprint

    _compact_setup(mini_repo)
    draft = tmp_path / "revision.yaml"
    _write_yaml(draft, _compact_revision(mini_repo, route_changes={
        "update": [{"route_id": "route-demo-book",
                    "fields": {"angle": "A sharper angle."}}]}))
    before = canonical_fingerprint(mini_repo)
    scratch = mini_repo / ".venv"
    scratch.mkdir(exist_ok=True)
    proc = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                   "--file", str(draft), "--check",
                   "--report-out", str(scratch / "scratch-report.json"))
    assert proc.returncode == 0, proc.stderr
    assert (scratch / "scratch-report.json").is_file()
    assert canonical_fingerprint(mini_repo) == before
    inside = run_los(mini_repo, "unit-plan-revise", "unit-demo-l01",
                     "--file", str(draft), "--check",
                     "--report-out", str(mini_repo / "work" / "report.json"))
    assert inside.returncode == 2, inside.stdout
    assert "must be outside the repository" in inside.stderr


def test_verify_envelope_mode_admits_a_unit_revision_with_route_changes(
        mini_repo, tmp_path):
    """Envelope verification must accept the module source-map write and a
    pre-existing dossier the revision did not rewrite."""
    from learning_os.store.session_ledger import sealed_request_path

    _compact_setup(mini_repo)
    revision = _compact_revision(mini_repo, route_changes={
        "update": [{"route_id": "route-demo-book",
                    "fields": {"angle": "A sharper angle."}}]})
    applied = _seal_one(mini_repo, capability="unit.plan.revise",
                        payload={"unit_id": "unit-demo-l01", "record": revision},
                        key="verify-envelope-revise-001")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    envelope = sealed_request_path(mini_repo, "verify-envelope-revise-001")
    verify = _verify(mini_repo, "--envelope", str(envelope),
                     "--unit", "unit-demo-l01")
    assert verify.returncode == 0, verify.stdout + verify.stderr
    assert "state: committed-and-verified" in verify.stdout


def test_routing_problems_see_the_live_map_when_a_revision_omits_it(mini_repo):
    """A package entry without study_map must not blind routing to the
    live map's stage resources."""
    from learning_os.domain.plan_import import module_plan_routing_problems
    from learning_os.store.loader import load_repo

    _compact_setup(mini_repo)
    repo = load_repo(mini_repo)
    unit_data = __import__("copy").deepcopy(repo.units["unit-demo-l01"].data)
    unit_data.pop("scope_sources", None)
    unit_data.pop("source_selections", None)
    package = {
        "source_map": {"module_id": "module-demo", "sources": []},
        "units": [{"unit": unit_data, "study_map": None}],
    }
    problems = module_plan_routing_problems(repo, "module-demo", package)
    assert any("source-demo-book" in problem for problem in problems), problems


def test_noop_unit_revision_refuses_at_check(mini_repo, tmp_path):
    """A revision that changes no canonical bytes refuses on --check,
    not only when its sealed envelope is applied."""
    _compact_setup(mini_repo)
    _stamp_template(mini_repo)
    revision = _compact_revision(mini_repo, route_changes={
        "update": [{"route_id": "route-demo-book",
                    "fields": {"angle": "A synthetic angle."}}]})
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode != 0
    assert "changes no canonical bytes" in proc.stderr


def test_full_map_revision_honours_the_singular_reorder_declaration(
        mini_repo, tmp_path):
    """plan_contract.intentional_reorder applies to a full study_map
    revision, not only to compact stage_order revisions."""
    _two_stage_unit(mini_repo)
    path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["stages"] = list(reversed(data["stages"]))
    for number, stage in enumerate(data["stages"], 1):
        stage["number"] = number
    revision = _compact_revision(mini_repo, study_map=data)
    revision["plan_contract"]["intentional_reorder"] = "Work the second stage first."
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode == 0, proc.stderr


def test_route_and_stage_patch_on_a_compact_map_stays_bound(mini_repo, tmp_path):
    """Route updates plus stage patches over material_ref rows: the
    revision starts from the authored map, so bound reviews match the
    staged expansion against the new source map."""
    _compact_setup(mini_repo)
    _stamp_template(mini_repo)
    path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["stages"][0].update(knowledge_node_id="knowledge-demo-expectation")
    data["stages"][0]["resources"] = [{
        "id": "resource-reviewed", "kind": "read",
        "material_ref": {"route_id": "route-demo-book",
                         "inherit": ["label", "source_id", "locator",
                                     "angle", "angle_detail"]},
        "angle_review": {"kind": "refinement", "reviewed_by": "operator-test",
                         "reviewed_on": "2026-09-30",
                         "rationale": "Deliberate refinement."},
    }]
    from repo_builders import write_yaml as _write_yaml

    _write_yaml(path, data)
    from learning_os.app.validation_service import collect
    from learning_os.store.warning_baseline import write_baseline
    write_baseline(mini_repo, collect(mini_repo)[0], "compact bound fixture")
    revision = _compact_revision(
        mini_repo,
        route_changes={"update": [{"route_id": "route-demo-book", "fields": {
            "angle": "A revised route angle.",
            "angle_detail": "A revised route angle in long form."}}]},
        stage_patches=[{"stage_id": "stage-demo",
                        "fields": {"title": "Patched stage title"}}])
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode == 0, proc.stderr


def test_removing_a_route_used_by_an_untouched_compact_map_refuses_cleanly(
        mini_repo, tmp_path):
    """Removing a route an untouched compact map references is a clean
    routing refusal, not a Broken material_ref crash in the shadow load."""

    from repo_builders import _structural_fixture
    from repo_builders import run_los as _run
    from repo_builders import write_yaml as _wy

    _structural_fixture(mini_repo)
    revision = _compact_revision(
        mini_repo,
        route_changes={
            "add": [{"source_id": "source-demo-book", "route": {
                "id": "route-demo-book-2", "unit_id": "unit-demo-l01",
                "title": "Second route", "format": "book",
                "angle": "Another angle.", "covers": ["knowledge-demo-expectation"],
                "depth": "derivation", "scope": "current",
                "locator": "lecture-01.pdf"}}],
            "remove": [{"route_id": "route-demo-book",
                        "reason": "Superseded by the second route."}],
        })
    draft = tmp_path / "remove-route.yaml"
    _wy(draft, revision)
    proc = _run(mini_repo, "unit-plan-revise", "unit-demo-l01",
                "--file", str(draft), "--check")
    assert proc.returncode != 0
    assert "material_ref route-demo-book is missing" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_stage_patches_patch_and_remove_resources(mini_repo, tmp_path):
    """resources_patch edits one row; resources_remove drops one row."""
    _compact_setup(mini_repo)
    _stamp_template(mini_repo)
    revision = _compact_revision(mini_repo, stage_patches=[{
        "stage_id": "stage-demo",
        "resources_patch": [{
            "resource_id": "resource-demo-book-ch01",
            "fields": {"angle": "A patched placement angle."},
        }],
        "resources_remove": ["resource-demo-book-appendix"],
    }])
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode == 0, proc.stderr


def test_stage_patches_patch_a_material_ref_row_and_add_a_review(mini_repo, tmp_path):
    """Overriding angle on a compact row prunes inherit and binds the review."""
    _compact_setup(mini_repo)
    _stamp_template(mini_repo)
    path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["stages"][0].update(knowledge_node_id="knowledge-demo-expectation")
    data["stages"][0]["resources"] = [{
        "id": "resource-reviewed", "kind": "read",
        "material_ref": {"route_id": "route-demo-book",
                         "inherit": ["label", "source_id", "locator",
                                     "angle", "angle_detail"]},
    }]
    from repo_builders import write_yaml as _wy

    _wy(path, data)
    from learning_os.app.validation_service import collect
    from learning_os.store.warning_baseline import write_baseline
    write_baseline(mini_repo, collect(mini_repo)[0], "resources_patch fixture")
    revision = _compact_revision(mini_repo, stage_patches=[{
        "stage_id": "stage-demo",
        "resources_patch": [{
            "resource_id": "resource-reviewed",
            "fields": {
                "angle": "A locally overridden angle.",
                "angle_review": {"kind": "refinement",
                                 "reviewed_by": "operator-test",
                                 "reviewed_on": "2026-09-30",
                                 "rationale": "Deliberate refinement."},
            },
        }],
    }])
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode == 0, proc.stderr


def test_full_synthesis_without_basis_or_checksums_auto_binds(mini_repo, tmp_path):
    """A replacement dossier may omit basis and evidence checksums; the
    import binds them against the staged writes."""
    _compact_setup(mini_repo)
    dossier = _valid_dossier(mini_repo, "route-demo-book", "lecture-01.pdf")
    dossier.pop("basis", None)
    for row in dossier.get("route_assessments", []):
        for evidence in row.get("evidence", []) or []:
            evidence.pop("checksum", None)
    revision = _compact_revision(mini_repo, material_synthesis=dossier)
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode == 0, proc.stderr


def test_route_locator_change_with_synthesis_patch_in_one_pass(mini_repo, tmp_path):
    """A route update plus a dossier patch needs no staged-basis trip."""
    _compact_setup(mini_repo)
    revision = _compact_revision(
        mini_repo,
        route_changes={"update": [{"route_id": "route-demo-book",
                                   "fields": {"angle": "A revised route angle."}}]},
        material_synthesis_patch={"route_assessments_patch": [{
            "route_id": "route-demo-book",
            "fields": {"contribution": "Revised contribution."}}]})
    proc = _check_revision(mini_repo, tmp_path, revision)
    assert proc.returncode == 0, proc.stderr


def test_seal_envelope_accepts_a_report_out_check_report(mini_repo, tmp_path):
    """One reviewed file: --check --report-out feeds seal --guards-from."""
    import subprocess
    import sys

    from repo_builders import run_los as _run
    from repo_builders import write_yaml as _wy

    _compact_setup(mini_repo)
    _stamp_template(mini_repo)
    revision = _compact_revision(mini_repo, route_changes={
        "update": [{"route_id": "route-demo-book",
                    "fields": {"angle": "A sharper angle."}}]})
    draft = tmp_path / "revision.yaml"
    _wy(draft, revision)
    scratch = mini_repo / ".venv"
    scratch.mkdir(exist_ok=True)
    report = scratch / "report.json"
    checked = _run(mini_repo, "unit-plan-revise", "unit-demo-l01",
                   "--file", str(draft), "--check",
                   "--report-out", str(report))
    assert checked.returncode == 0, checked.stderr
    seal = Path(__file__).resolve().parents[1] / "tools" / "seal_envelope.py"
    applied = subprocess.run(
        [sys.executable, str(seal), "--root", str(mini_repo),
         "--guards-from", str(report), "--key", "report-out-seal-001",
         "--submit"],
        text=True, capture_output=True, timeout=120)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    from learning_os.store.session_ledger import sealed_request_path

    envelope = sealed_request_path(mini_repo, "report-out-seal-001")
    verify = _verify(mini_repo, "--envelope", str(envelope),
                     "--unit", "unit-demo-l01")
    assert verify.returncode == 0, verify.stdout + verify.stderr
    assert "state: committed-and-verified" in verify.stdout


def _learner_stage(stage_id="stage-demo"):
    return {
        "id": stage_id,
        "status": "active",
        "completed": None,
        "working_note": "curriculum/modules/module-demo/units/unit-demo-l01/stages/stage-demo/notes.md",
        "progress": {"updated": "2026-10-01", "summary": "did the reading", "next": "write notes"},
        "attachments": [{"path": "a.pdf", "sha256": "sha256:" + "0" * 64}],
        "source_feedback": [{"source_id": "source-demo-book", "feedback": "useful"}],
        "detour_id": "detour-1",
        "runtime_review": {"reviewed_by": "aram", "reviewed_on": "2026-10-01"},
        "objective": "old objective",
        "resources": [],
    }


def test_learner_field_policy_is_single_sourced():
    from learning_os.app._plan_gate import _LEARNER_STAGE_FIELDS
    from learning_os.app.handlers.maps import _PRESERVED_STAGE_STATE
    from learning_os.domain.curriculum.learner_state import (
        LEARNER_STAGE_FIELDS,
        MAP_PRESERVED_STAGE_FIELDS,
    )

    assert tuple(_LEARNER_STAGE_FIELDS) == tuple(LEARNER_STAGE_FIELDS)
    assert tuple(_PRESERVED_STAGE_STATE) == tuple(MAP_PRESERVED_STAGE_FIELDS)
    assert "progress" in LEARNER_STAGE_FIELDS
    assert "detour_id" in LEARNER_STAGE_FIELDS
    # Runtime review is watched by plan import but never carried forward by
    # map replacement, so a structural renewal wins over the old attestation.
    assert "runtime_review" in LEARNER_STAGE_FIELDS
    assert "runtime_review" not in MAP_PRESERVED_STAGE_FIELDS


def test_map_replacement_lets_structural_renewal_win(tmp_path):
    from learning_os.app.handlers.maps import _plan_map_replacement

    current_stage = _learner_stage("stage-demo")
    incoming_stage = _learner_stage("stage-demo")
    incoming_stage["runtime_review"] = {"reviewed_by": "Aram", "reviewed_on": "2026-10-30"}
    current = {
        "id": "study-map-demo-l01",
        "status": "active",
        "current_stage": "stage-demo",
        "stages": [current_stage],
    }
    incoming = {
        "id": "study-map-demo-l01",
        "status": "active",
        "current_stage": "stage-demo",
        "stages": [incoming_stage],
    }
    merged, _diff, problems, _decisions = _plan_map_replacement(
        tmp_path, current, incoming,
        reorder_reason=None, reset_reason=None,
        retire_stage_ids=[], retire_reason=None,
    )
    assert problems == []
    row = next(s for s in merged["stages"] if s["id"] == "stage-demo")
    assert row["runtime_review"] == {"reviewed_by": "Aram", "reviewed_on": "2026-10-30"}
    assert row["progress"]["summary"] == "did the reading"


def test_map_replacement_preserves_progress_and_detour(tmp_path):
    from learning_os.app.handlers.maps import _plan_map_replacement

    current = {
        "id": "study-map-demo-l01",
        "status": "active",
        "current_stage": "stage-demo",
        "stages": [_learner_stage()],
    }
    incoming_stage = dict(_learner_stage())
    for field in ("status", "completed", "working_note", "progress",
                  "attachments", "source_feedback", "detour_id", "runtime_review"):
        incoming_stage.pop(field, None)
    incoming_stage["objective"] = "new objective"
    incoming = {
        "id": "study-map-demo-l01",
        "status": "active",
        "current_stage": "stage-demo",
        "stages": [incoming_stage],
    }
    merged, _diff, problems, _decisions = _plan_map_replacement(
        tmp_path, current, incoming,
        reorder_reason=None, reset_reason=None,
        retire_stage_ids=[], retire_reason=None,
    )
    assert problems == []
    row = next(s for s in merged["stages"] if s["id"] == "stage-demo")
    assert row["objective"] == "new objective"
    assert row["progress"] == {"updated": "2026-10-01", "summary": "did the reading", "next": "write notes"}
    assert row["detour_id"] == "detour-1"
    assert row["working_note"].endswith("notes.md")


def test_plan_import_diff_flags_progress_and_detour_changes():
    from learning_os.app._plan_gate import _unit_semantic_diff

    live_stage = _learner_stage()
    staged_stage = dict(_learner_stage())
    staged_stage["progress"] = {"updated": "2026-10-02", "summary": "changed"}
    staged_stage.pop("detour_id", None)
    live_study = {"unit_id": "unit-demo-l01", "stages": [live_stage]}
    staged_study = {"unit_id": "unit-demo-l01", "stages": [staged_stage]}
    diff = _unit_semantic_diff({}, {}, live_study, staged_study, "unit-demo-l01")
    assert "progress" in diff["learner_state_changes"]["stage-demo"]
    assert "detour_id" in diff["learner_state_changes"]["stage-demo"]
    assert any("stage-demo.progress" in item for item in diff["destructive_learner_changes"])
    assert any("stage-demo.detour_id" in item for item in diff["destructive_learner_changes"])


def test_structural_resource_move_preserves_progress(tmp_path):
    from learning_os.app.handlers.maps import _plan_map_replacement
    from learning_os.domain.plan_import import apply_structural_edit

    first = _learner_stage("stage-one")
    first["resources"] = [{"id": "res-a"}, {"id": "res-b"}]
    second = _learner_stage("stage-two")
    current = {
        "id": "study-map-demo-l01",
        "status": "active",
        "current_stage": "stage-one",
        "stages": [first, second],
    }
    edited = apply_structural_edit(current, {
        "reason": "reorder for study",
        "resource_move": {"stage_id": "stage-one", "resource_id": "res-b", "before_id": "res-a"},
    })
    merged, _diff, problems, _decisions = _plan_map_replacement(
        tmp_path, current, edited,
        reorder_reason=None, reset_reason=None,
        retire_stage_ids=[], retire_reason=None,
    )
    assert problems == []
    row = next(s for s in merged["stages"] if s["id"] == "stage-one")
    assert [r["id"] for r in row["resources"]] == ["res-b", "res-a"]
    assert row["progress"]["summary"] == "did the reading"
    assert row["detour_id"] == "detour-1"


def test_retired_stage_evidence_names_learner_state(tmp_path):
    from learning_os.app.handlers.maps import _plan_map_replacement

    current = {
        "id": "study-map-demo-l01",
        "status": "active",
        "current_stage": "stage-demo",
        "stages": [_learner_stage("stage-demo"), _learner_stage("stage-gone")],
    }
    incoming = {
        "id": "study-map-demo-l01",
        "status": "active",
        "current_stage": "stage-demo",
        "stages": [_learner_stage("stage-demo")],
    }
    _merged, diff, _problems, _decisions = _plan_map_replacement(
        tmp_path, current, incoming,
        reorder_reason=None, reset_reason=None,
        retire_stage_ids=["stage-gone"], retire_reason="no longer taught",
    )
    assert [row["stage_id"] for row in diff["retired_stage_evidence"]] == ["stage-gone"]
    row = diff["retired_stage_evidence"][0]
    assert row["progress"] == {"updated": "2026-10-01", "summary": "did the reading", "next": "write notes"}
    assert row["detour_id"] == "detour-1"
    assert row["working_note"].endswith("notes.md")



def test_concept_links_only_revision_passes_without_a_coverage_audit(mini_repo, tmp_path):
    """Changing only lecture-point concept_ids needs no coverage audit; any other edit still does."""
    from repo_builders import _compact_revision, _compact_setup

    _compact_setup(mini_repo)
    unit_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    unit = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    knowledge_map = unit["knowledge_map"]
    nodes = knowledge_map["nodes"]
    nodes[1]["concept_ids"] = ["concept-expected-value"]
    revision = _compact_revision(mini_repo, unit_patch={"knowledge_map": knowledge_map})
    revision["plan_contract"] = {"version": 1, "plan_template_version": 1}
    revision.pop("route_changes")

    proc = _check_revision(mini_repo, tmp_path, revision, "links-only.yaml")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert json.loads(proc.stdout)["canonical_files_written"] == 0

    changed = yaml.safe_load(yaml.safe_dump(knowledge_map))
    changed["nodes"][1]["summary"] = "A changed summary is not a concept link."
    revision["unit_patch"] = {"knowledge_map": changed}
    proc = _check_revision(mini_repo, tmp_path, revision, "links-and-words.yaml")
    assert proc.returncode != 0
    assert "plan_contract.coverage_audit must name the completed audit" in proc.stderr


def test_one_to_three_new_places_need_only_their_proof(mini_repo, tmp_path):
    """One sentence adds a video or chapter; any other change still asks for the audit."""
    from repo_builders import _audit, _sliced_route, _sliced_unit

    _sliced_unit(mini_repo, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    _audit(mini_repo)
    from learning_os.app.validation_service import collect
    from learning_os.store.warning_baseline import write_baseline

    write_baseline(mini_repo, collect(mini_repo)[0], "one place fixture")
    registry_path = mini_repo / "sources/sources.yaml"
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    registry["sources"].extend([
        {"id": "source-demo-video", "title": "Demo video channel", "type": "video"},
        {"id": "source-demo-new-video", "title": "Another video channel", "type": "video"},
    ])
    registry_path.write_text(yaml.safe_dump(registry, sort_keys=False), encoding="utf-8")
    source_map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(source_map_path.read_text(encoding="utf-8"))
    source_map["sources"].append({
        "source_id": "source-demo-video", "role": "reference", "why": "Videos for this lecture.",
        "priority": 1, "unit_routes": [],
    })
    source_map_path.write_text(yaml.safe_dump(source_map, sort_keys=False), encoding="utf-8")

    def place(number: int, **overrides) -> dict:
        route = {
            "id": f"route-demo-place-{number}", "unit_id": "unit-demo-l01",
            "title": f"Try {number}", "format": "video",
            "angle": "One full backward pass with numbers.",
            "angle_detail": "Contribution: one backward pass with numbers. Depth: intuition, no proof.",
            "covers": ["knowledge-demo-expectation"], "depth": "intuition",
            "scope": "complementary", "locator": "12:30–15:10",
            "url": f"https://example.org/v{number}",
        }
        route.update(overrides)
        return route

    def evidence(*numbers: int) -> list[dict]:
        return [{
            "claim_id": f"covers:route-demo-place-{number}",
            "evidence": [{"kind": "external", "ref": f"https://example.org/v{number}",
                          "note": "Opened 2026-12-24; it computes the backward pass."}],
        } for number in numbers]

    def revision(record: dict) -> dict:
        return {
            "unit_id": "unit-demo-l01",
            "plan_contract": {"version": 1, "plan_template_version": 1},
            **record,
        }

    def check(record: dict, name: str):
        return _check_revision(mini_repo, tmp_path, revision(record), name)

    # 1. One place, known channel, no coverage audit.
    known = check({
        "route_changes": {"add": [{"source_id": "source-demo-video", "route": place(11)}]},
        "claim_evidence": evidence(11),
    }, "place-known.yaml")
    assert known.returncode == 0, known.stderr + known.stdout

    # 2. One place, a registered channel the course does not have yet: it joins.
    new_channel = check({
        "route_changes": {"add": [{"source_id": "source-demo-new-video", "route": place(12)}]},
        "claim_evidence": evidence(12),
    }, "place-new-channel.yaml")
    assert new_channel.returncode == 0, new_channel.stderr + new_channel.stdout
    applied = _seal_one(mini_repo, capability="unit.plan.revise",
                        payload={"unit_id": "unit-demo-l01", "record": revision({
                            "route_changes": {"add": [
                                {"source_id": "source-demo-new-video", "route": place(12)}]},
                            "claim_evidence": evidence(12),
                        })}, key="one-place-new-channel")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    source_map = yaml.safe_load(
        (mini_repo / "curriculum/modules/module-demo/source-map.yaml").read_text(encoding="utf-8"))
    assert any(row["source_id"] == "source-demo-new-video"
               and any(r.get("id") == "route-demo-place-12" for r in row.get("unit_routes") or [])
               for row in source_map["sources"])

    # 3. No proof.
    no_proof = check({
        "route_changes": {"add": [{"source_id": "source-demo-video", "route": place(13)}]},
    }, "place-no-proof.yaml")
    assert no_proof.returncode != 0
    assert "covers:route-demo-place-13" in no_proof.stderr

    # 4. Source not registered.
    unregistered = check({
        "route_changes": {"add": [{"source_id": "source-nobody", "route": place(14)}]},
        "claim_evidence": evidence(14),
    }, "place-unregistered.yaml")
    assert unregistered.returncode != 0
    assert "unknown source: source-nobody" in unregistered.stderr

    # 5. Four places at once ask for the coverage audit.
    four = check({
        "route_changes": {"add": [
            {"source_id": "source-demo-video", "route": place(number)} for number in (15, 16, 17, 18)
        ]},
        "claim_evidence": evidence(15, 16, 17, 18),
    }, "place-four.yaml")
    assert four.returncode != 0
    assert "coverage_audit" in four.stderr

    # 6. A place together with a removed place asks for the audit.
    removed = check({
        "route_changes": {
            "add": [{"source_id": "source-demo-video", "route": place(19)}],
            "remove": [{"route_id": "route-demo-book", "reason": "x"}],
        },
        "claim_evidence": evidence(19),
    }, "place-and-remove.yaml")
    assert removed.returncode != 0
    assert "coverage_audit" in removed.stderr

    # 7. A place together with another order of steps asks for the audit.
    reordered = check({
        "route_changes": {"add": [{"source_id": "source-demo-video", "route": place(20)}]},
        "claim_evidence": evidence(20),
        "stage_order": ["stage-demo"],
    }, "place-and-order.yaml")
    assert reordered.returncode != 0
    assert "coverage_audit" in reordered.stderr

    # 8. A place that covers no lecture point.
    empty = check({
        "route_changes": {"add": [
            {"source_id": "source-demo-video", "route": place(21, covers=[])}]},
        "claim_evidence": evidence(21),
    }, "place-no-cover.yaml")
    assert empty.returncode != 0

    # 9. A locator that names no time and no exact place.
    vague = check({
        "route_changes": {"add": [
            {"source_id": "source-demo-book",
             "route": place(22, locator="somewhere in the middle")}]},
        "claim_evidence": evidence(22),
    }, "place-vague.yaml")
    assert vague.returncode != 0


def test_narrow_revision_exemptions_reject_unrelated_payloads(mini_repo, tmp_path):
    """The admission perimeter, not only the predicate, keeps small changes narrow."""
    import copy

    from learning_os.app._plan_gate import module_plan_contract_problems
    from learning_os.store.loader import load_repo

    # --- topic-only revision perimeter (unit.plan.revise) ---
    _compact_setup(mini_repo)
    unit_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    unit = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    knowledge_map = unit["knowledge_map"]
    knowledge_map["nodes"][1]["concept_ids"] = ["concept-expected-value"]
    topic_only = _compact_revision(mini_repo, unit_patch={"knowledge_map": knowledge_map})
    topic_only["plan_contract"] = {"version": 1, "plan_template_version": 1}
    topic_only.pop("route_changes")

    # Unrelated module/unit structural field through unit_patch.
    unrelated_unit = copy.deepcopy(topic_only)
    unrelated_unit["unit_patch"]["title"] = "Unrelated retitle"
    proc = _check_revision(mini_repo, tmp_path, unrelated_unit, "links-unrelated-unit.yaml")
    assert proc.returncode != 0 and "coverage_audit" in proc.stderr

    # A source-map change alongside a topic-only unit change asks for the audit.
    unrelated_map = copy.deepcopy(topic_only)
    unrelated_map["route_changes"] = {"update": [
        {"route_id": "route-demo-book", "fields": {"angle": "Changed angle."}}]}
    proc = _check_revision(mini_repo, tmp_path, unrelated_map, "links-unrelated-map.yaml")
    assert proc.returncode != 0 and "coverage_audit" in proc.stderr

    # Unexpected extra payload field is refused before any exemption.
    extra_field = copy.deepcopy(topic_only)
    extra_field["module_patch"] = {"status": "paused"}
    proc = _check_revision(mini_repo, tmp_path, extra_field, "links-extra.yaml")
    assert proc.returncode != 0

    # --- direct module.plan.import package cannot ride unrelated changes on the same exemption ---
    _stamp_template(mini_repo)
    repo = load_repo(mini_repo)
    study_map = copy.deepcopy(next(iter(repo.study_maps.values())).data)
    package = {
        "module_id": "module-demo",
        "plan_contract": {"version": 2, "plan_template_version": 1},
        "module_patch": {},
        "source_map": copy.deepcopy(repo.module_source_maps["module-demo"]),
        "source_patches": [],
        "units": [{"unit": copy.deepcopy(unit), "study_map": study_map}],
        "material_syntheses": [],
        "claim_evidence": [],
        "acknowledgments": [],
        "workspace_updates": [],
    }
    assert module_plan_contract_problems(mini_repo, package) == []
    for field, value in (
        ("module_patch", {"status": "paused"}),
        ("source_patches", [{"id": "source-demo-book", "title": "Changed"}]),
        ("workspace_updates", [{"id": "workspace-demo"}]),
        ("claim_evidence", [{"claim_id": "covers:route-demo-book", "evidence": []}]),
        ("acknowledgments", [{"kind": "x", "text": "y"}]),
    ):
        mutated = copy.deepcopy(package)
        mutated[field] = value
        problems = module_plan_contract_problems(mini_repo, mutated)
        assert any("coverage_audit" in problem for problem in problems), (field, problems)
    changed_map = copy.deepcopy(package)
    changed_map["source_map"]["sources"][0]["unit_routes"][0]["angle"] = "Unrelated map edit."
    problems = module_plan_contract_problems(mini_repo, changed_map)
    assert any("coverage_audit" in problem for problem in problems), problems
    changed_unit = copy.deepcopy(package)
    changed_unit["units"][0]["unit"]["title"] = "Unrelated module edit"
    problems = module_plan_contract_problems(mini_repo, changed_unit)
    assert any("coverage_audit" in problem for problem in problems), problems

    # --- small material addition perimeter ---
    _sliced_unit(mini_repo, [_sliced_route("route-demo-book", "lecture-01.pdf")])
    _audit(mini_repo)
    def place(number: int, **overrides) -> dict:
        route = {
            "id": f"route-perimeter-{number}", "unit_id": "unit-demo-l01",
            "title": f"Try {number}", "format": "video",
            "angle": "One full backward pass with numbers.",
            "angle_detail": "Contribution: one backward pass. Depth: intuition.",
            "covers": ["knowledge-demo-expectation"], "depth": "intuition",
            "scope": "complementary", "locator": "12:30–15:10",
            "url": f"https://example.org/perimeter-{number}",
        }
        route.update(overrides)
        return route
    def proof(number: int, claim_id: str | None = None) -> list[dict]:
        return [{
            "claim_id": claim_id or f"covers:route-perimeter-{number}",
            "evidence": [{"kind": "external", "ref": f"https://example.org/perimeter-{number}",
                          "note": "Opened and checked."}],
        }]
    def place_revision(record: dict, **extra) -> dict:
        return {
            "unit_id": "unit-demo-l01",
            "plan_contract": {"version": 1, "plan_template_version": 1},
            **record, **extra,
        }
    valid_place = {
        "route_changes": {"add": [{"source_id": "source-demo-book",
                                   "route": place(31)}]},
        "claim_evidence": proof(31),
    }
    # Missing/mismatched supporting evidence is still refused.
    missing = _check_revision(mini_repo, tmp_path, place_revision({
        "route_changes": valid_place["route_changes"],
    }), "place-missing-proof.yaml")
    assert missing.returncode != 0
    mismatched = _check_revision(mini_repo, tmp_path, place_revision({
        "route_changes": valid_place["route_changes"],
        "claim_evidence": proof(31, "covers:route-unrelated"),
    }), "place-wrong-proof.yaml")
    assert mismatched.returncode != 0
    # Adding a place while also changing a unit field or whole study map needs the audit.
    with_unit = _check_revision(mini_repo, tmp_path, place_revision(valid_place, unit_patch={
        "knowledge_map": knowledge_map}), "place-and-unit.yaml")
    assert with_unit.returncode != 0 and "coverage_audit" in with_unit.stderr
    with_map = _check_revision(mini_repo, tmp_path, place_revision(valid_place, study_map={
        "id": "study-map-demo-l01", "type": "study-map", "unit_id": "unit-demo-l01",
        "status": "active", "current_stage": "stage-demo", "stages": []}), "place-and-map.yaml")
    assert with_map.returncode != 0 and "coverage_audit" in with_map.stderr
    # A route addition cannot replace or duplicate an existing route's identity.
    replacement = _check_revision(mini_repo, tmp_path, place_revision({
        "route_changes": {"add": [{"source_id": "source-demo-book", "route": place(
            32, id="route-demo-book", title="Replacement disguised as addition")}]},
        "claim_evidence": proof(32, "covers:route-demo-book"),
    }), "place-replacement.yaml")
    assert replacement.returncode != 0
