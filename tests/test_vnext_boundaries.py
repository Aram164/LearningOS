"""Synthetic-only tests for the vNext comparison and planning boundaries."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from repo_builders import add_curriculum, run_los, write_minimal_pdf, write_yaml

from learning_os.app.admin.masters_planning import (
    candidate_set_checksum,
    masters_planning_dashboard,
    validate_candidate_comparison,
)
from learning_os.app.ai_actions import AIActionService
from learning_os.app.backup_manifest import (
    BackupManifestError,
    CredentialBearingPluginStateError,
    build_backup_manifest,
    undeclared_canonical_inputs,
    verify_backup_manifest,
    verify_restored_system,
)
from learning_os.derive.masters_catalog import MastersPlanningError, validate_master_catalog
from learning_os.derive.material_synthesis import (
    current_unit_material_basis,
    material_synthesis_freshness,
    validate_unit_material_synthesis,
)
from learning_os.domain.ai_errors import DeliveryValidationError
from learning_os.store.contracts.gateway import intent_sha256
from learning_os.store.fingerprint import canonical_fingerprint
from learning_os.store.legacy_archive import LegacyArchiveError, inspect_legacy_archive
from learning_os.store.transactions import artifact_revision


def _add_routed_unit(root: Path) -> None:
    add_curriculum(root)
    unit_path = root / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    unit = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    unit["knowledge_map"] = {
        "summary": "Expected value connects outcomes to probability weights.",
        "nodes": [
            {"id": "knowledge-demo-outcomes", "title": "Outcomes",
             "summary": "A variable maps outcomes to values."},
            {"id": "knowledge-demo-expectation", "title": "Expectation",
             "summary": "Expectation is a probability-weighted average.",
             "builds_on": ["knowledge-demo-outcomes"]},
        ],
    }
    write_yaml(unit_path, unit)

    source_map_path = root / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(source_map_path.read_text(encoding="utf-8"))
    source_map["sources"][0]["unit_routes"] = [{
        "id": "route-demo-l01-book",
        "unit_id": "unit-demo-l01",
        "title": "Demo Book — expectation",
        "format": "book",
        "angle": "Derives the weighted sum with one discrete example.",
        "covers": ["knowledge-demo-outcomes", "knowledge-demo-expectation"],
        "depth": "derivation",
        "scope": "current",
        "locator": "lecture-01.pdf",
    }]
    write_yaml(source_map_path, source_map)

    registry_path = root / "sources/sources.yaml"
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    registry["sources"][0]["material"] = "material://source-demo-book/book.pdf"
    write_yaml(registry_path, registry)
    write_minimal_pdf(
        root.parent / "materials/source-demo-book/lecture-01.pdf",
        ["synthetic expected-value lecture",
         "the weighted sum over finite outcomes"],
    )


def _synthesis(root: Path) -> dict:
    basis = current_unit_material_basis(root, "unit-demo-l01")
    checksum = basis["material_checksums"]["route-demo-l01-book"]
    return {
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
            "route_id": "route-demo-l01-book",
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
            "evidence": [{"locator": "lecture-01.pdf p.1", "checksum": checksum}],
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


def test_material_synthesis_covers_routes_and_derives_staleness(mini_repo):
    _add_routed_unit(mini_repo)
    value = _synthesis(mini_repo)
    assert validate_unit_material_synthesis(mini_repo, "unit-demo-l01", value) == value
    assert material_synthesis_freshness(mini_repo, "unit-demo-l01", value) == {
        "status": "current", "reasons": [],
    }

    # Prose is outside the basis. Rewording an angle is how a wrong judgment
    # gets corrected in the canonical place, and it must not cost a whole
    # unit's reviewed dossier — the old whole-row hash made exactly that edit
    # stale everything, so corrections migrated into the ungoverned study map.
    source_map = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    changed = yaml.safe_load(source_map.read_text(encoding="utf-8"))
    changed["sources"][0]["unit_routes"][0]["angle"] = "A changed route judgment."
    write_yaml(source_map, changed)
    assert material_synthesis_freshness(mini_repo, "unit-demo-l01", value) == {
        "status": "current", "reasons": [],
    }

    # A canonical prose fix travels through a gateway transaction, which bumps
    # the module's logical revision. The dossier must survive that too: the
    # old compared-revision guard staled every dossier in the module at this
    # point, including units the edit never touched.
    from learning_os.store.revisions import (
        dump_revisions,
        load_revisions,
        revision_ledger_path,
    )
    ledger_path = revision_ledger_path(mini_repo)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    revisions = load_revisions(mini_repo)
    revisions["module-demo"] = revisions.get("module-demo", 0) + 1
    ledger_path.write_text(dump_revisions(revisions), encoding="utf-8")
    assert material_synthesis_freshness(mini_repo, "unit-demo-l01", value) == {
        "status": "current", "reasons": [],
    }

    # What the dossier does rest on still stales it: a coverage claim the
    # assessments were written against is gone.
    changed["sources"][0]["unit_routes"][0]["covers"] = ["knowledge-demo-l01-extra"]
    write_yaml(source_map, changed)
    freshness = material_synthesis_freshness(mini_repo, "unit-demo-l01", value)
    assert freshness["status"] == "stale"
    assert "route_set_checksum" in freshness["reasons"]


def test_material_basis_refuses_an_unclassified_route_field():
    """A new source-map field must be classified before it can ride the basis.

    Silently hashing it would make some future prose field stale every dossier
    again; silently dropping it could hide a real evidential change. Neither is
    a decision this module gets to make on its own.
    """
    from learning_os.store.materials.resolution import evidential_route_projection

    route = {"id": "route-demo", "source_id": "source-demo", "locator": "a.pdf",
             "covers": ["knowledge-demo"], "scope": "current", "angle": "prose"}
    assert "angle" not in evidential_route_projection(route)
    assert evidential_route_projection(route)["covers"] == ["knowledge-demo"]

    with pytest.raises(ValueError, match="not classified for the material basis"):
        evidential_route_projection({**route, "reading_time": "20 minutes"})


def test_material_synthesis_hashes_every_file_in_a_multi_file_route(mini_repo):
    _add_routed_unit(mini_repo)
    source_map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(source_map_path.read_text(encoding="utf-8"))
    source_map["sources"][0]["unit_routes"][0]["locator"] = (
        "lecture-01.pdf, reviewed section; lecture-02.pdf"
    )
    write_yaml(source_map_path, source_map)
    second = mini_repo.parent / "materials/source-demo-book/lecture-02.pdf"
    second.write_bytes(b"synthetic worked exercises")

    before = current_unit_material_basis(mini_repo, "unit-demo-l01")
    before_checksum = before["material_checksums"]["route-demo-l01-book"]
    second.write_bytes(b"synthetic worked exercises changed")
    after = current_unit_material_basis(mini_repo, "unit-demo-l01")

    assert after["material_checksums"]["route-demo-l01-book"] != before_checksum


def test_material_synthesis_schema_forbids_scores_and_shallow_deep_claims(mini_repo):
    _add_routed_unit(mini_repo)
    value = _synthesis(mini_repo)
    value["score"] = 9
    with pytest.raises(ValueError, match="properties.*unexpected"):
        validate_unit_material_synthesis(mini_repo, "unit-demo-l01", value)

    value = _synthesis(mini_repo)
    assessment = value["route_assessments"][0]
    assessment["review_status"] = "screened"
    assessment["reason"] = "Only metadata was screened."
    with pytest.raises(ValueError, match="not be valid"):
        validate_unit_material_synthesis(mini_repo, "unit-demo-l01", value)

    value = _synthesis(mini_repo)
    value["route_assessments"][0]["evidence"][0]["checksum"] = (
        "sha256:" + "0" * 64
    )
    with pytest.raises(ValueError, match="evidence checksum"):
        validate_unit_material_synthesis(mini_repo, "unit-demo-l01", value)


def test_pairwise_synthesis_requires_two_deep_reviewed_sources(mini_repo):
    _add_routed_unit(mini_repo)
    source_map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(source_map_path.read_text(encoding="utf-8"))
    source_map["sources"][0]["unit_routes"].append({
        "id": "route-demo-l01-screened",
        "unit_id": "unit-demo-l01",
        "title": "Screened alternate",
        "format": "book",
        "angle": "A catalogued alternate that was not opened.",
        "covers": ["knowledge-demo-expectation"],
        "depth": "unassessed",
        "scope": "optional",
        "locator": "lecture-02.pdf",
    })
    write_yaml(source_map_path, source_map)
    value = _synthesis(mini_repo)
    screened_checksum = value["basis"]["material_checksums"][
        "route-demo-l01-screened"
    ]
    first_checksum = value["basis"]["material_checksums"]["route-demo-l01-book"]
    value["route_assessments"].append({
        "route_id": "route-demo-l01-screened",
        "source_id": "source-demo-book",
        "locator": "lecture-02.pdf",
        "review_status": "screened",
        "concept_ids": ["concept-expected-value"],
        "reason": "Only the canonical route metadata was screened.",
    })
    value["comparisons"] = [{
        "left_route_id": "route-demo-l01-book",
        "right_route_id": "route-demo-l01-screened",
        "relation": "overlaps",
        "narrative": "A detailed comparison would overclaim the screened source.",
        "concept_ids": ["concept-expected-value"],
        "evidence": {
            "left": [{"locator": "lecture-01.pdf p.1", "checksum": first_checksum}],
            "right": [{"locator": "lecture-02.pdf", "checksum": screened_checksum}],
        },
    }]

    with pytest.raises(ValueError, match="two deep-reviewed"):
        validate_unit_material_synthesis(mini_repo, "unit-demo-l01", value)


def test_unit_compare_materials_prepares_bounded_local_request(mini_repo):
    _add_routed_unit(mini_repo)
    request = AIActionService(mini_repo).prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-unit-demo",
    )
    assert request["target"] == {"kind": "unit", "id": "unit-demo-l01"}
    assert request["allowed_capabilities"] == ["unit.material-synthesis.publish"]
    bundle = mini_repo / "operations/ai-actions/requests/ai-request-unit-demo"
    context = (bundle / "context.md").read_text(encoding="utf-8")
    assert "route-demo-l01-book" in context
    assert "repository.read-external" not in context
    assert not any(path.suffix == ".pdf" for path in bundle.rglob("*"))
    slice_doc = bundle / "attachments/slices/route-demo-l01-book.md"
    assert slice_doc.is_file()
    header = slice_doc.read_text(encoding="utf-8")
    assert "synthetic expected-value lecture" in header
    assert "material_checksum: sha256:" in header
    assert "slice_sha256: sha256:" in header
    index = json.loads((bundle / "attachments/slices/index.json").read_text(encoding="utf-8"))
    assert [entry["route_id"] for entry in index] == ["route-demo-l01-book"]
    assert index[0]["material_checksum"] != index[0]["slice_sha256"]


def test_multi_pass_dossier_publishes_exactly_one_synthesis(
    mini_repo, repo_root, tmp_path,
):
    _add_routed_unit(mini_repo)
    write_minimal_pdf(
        mini_repo.parent / "materials/source-demo-book/lecture-01.pdf",
        [f"lecture line {n}" for n in range(1, 26)],
    )
    app = AIActionService(mini_repo)
    request = app.prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-multipass",
    )
    app.append_slices(
        request_id=request["id"], route_id="route-demo-l01-book",
        start=21, end=23, kind="example", concept_ids=["concept-expected-value"],
        reason="worked examples follow the definition section")
    source = tmp_path / "approved-multipass-delivery"
    (source / "artifacts").mkdir(parents=True)
    synthesis = _synthesis(mini_repo)
    synthesis["route_assessments"][0]["evidence"] = [{
        "locator": "lecture-01.pdf, pdf pp. 21-23",
        "checksum": synthesis["route_assessments"][0]["evidence"][0]["checksum"],
    }]
    synthesis["basis"]["ai_provenance"] = {
        "request_id": request["id"],
        "delivery_id": "ai-delivery-multipass",
        "provider": "manual-bundle",
    }
    write_yaml(source / "artifacts/material-synthesis.yaml", synthesis)
    write_yaml(source / "delivery.yaml", {
        "schema_version": 1,
        "id": "ai-delivery-multipass",
        "type": "ai-action-delivery",
        "request_id": request["id"],
        "action_id": "unit.compare-materials",
        "status": "ready",
        "producer": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {
            "user_approved": True,
            "approved_at": "2026-08-25T12:00:00+00:00",
        },
        "operations": [{
            "capability": "unit.material-synthesis.publish",
            "target_id": "unit-demo-l01",
            "artifact_ref": "artifacts/material-synthesis.yaml",
        }],
        "preconditions": request["preconditions"],
    })
    delivery = app.import_delivery(source)
    envelope = _delivery_apply_envelope(mini_repo, app, delivery["id"])
    applied = _run_delivery_apply(
        repo_root, mini_repo, tmp_path / "apply-multipass.json", envelope,
    )
    assert applied.returncode == 0, applied.stderr
    unit_dir = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01"
    assert (unit_dir / "material-synthesis.yaml").is_file()
    assert [path.name for path in unit_dir.glob("material-synthesis*.yaml")] == [
        "material-synthesis.yaml"]
    from learning_os.derive.semantics.claim_status import live_evidence_digest
    from learning_os.derive.semantics.lineage import (
        CONTRACT_VERSION,
        effective_statuses,
        load_ledger,
    )

    records = load_ledger(mini_repo)
    claim = records[f"dossier:{synthesis['id']}"]
    assert claim.claim_kind == "dossier-freshness"
    assert claim.admitted_by.request_id == envelope["request_id"]
    assert claim.admitted_by.idempotency_key == envelope["idempotency_key"]
    def status():
        hashes = {key: live_evidence_digest(mini_repo, key, {})
                  for key, _ in claim.derived_from.source_hashes}
        return effective_statuses(records, CONTRACT_VERSION, {}, hashes)[claim.claim_id].status
    assert status() == "supported"
    receipts = list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))
    receipt = yaml.safe_load(receipts[-1].read_text())
    assert "operations/transactions/lineage.yaml" in json.dumps(receipt)
    # Exact replay returns the same result without another lineage judgment.
    ledger_bytes = (mini_repo / "operations/transactions/lineage.yaml").read_bytes()
    replayed = _run_delivery_apply(repo_root, mini_repo, tmp_path / "replay-multipass.json", envelope)
    assert replayed.returncode == 0, replayed.stderr
    assert (mini_repo / "operations/transactions/lineage.yaml").read_bytes() == ledger_bytes
    # Presentation corrections must stay fresh; inspected byte changes must stale.
    source_map_path = mini_repo / "curriculum/modules/module-demo/source-map.yaml"
    source_map = yaml.safe_load(source_map_path.read_text())
    source_map["sources"][0]["unit_routes"][0]["angle"] = "Rephrased purpose."
    write_yaml(source_map_path, source_map)
    assert status() == "supported"
    material = mini_repo.parent / "materials/source-demo-book/lecture-01.pdf"
    material.write_bytes(material.read_bytes() + b"\nchanged evidence\n")
    assert status() == "stale"


def test_publish_refuses_cross_file_page_confusion(
    mini_repo, repo_root, tmp_path,
):
    _add_routed_unit(mini_repo)
    write_minimal_pdf(
        mini_repo.parent / "materials/source-demo-book/part-b.pdf",
        [f"second file line {n}" for n in range(1, 26)],
    )
    source_map_path = (
        mini_repo / "curriculum/modules/module-demo/source-map.yaml")
    source_map = yaml.safe_load(source_map_path.read_text(encoding="utf-8"))
    source_map["sources"][0]["unit_routes"][0]["locator"] = (
        "lecture-01.pdf, reviewed section; part-b.pdf")
    write_yaml(source_map_path, source_map)
    app = AIActionService(mini_repo)
    request = app.prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-crossfile",
    )
    app.append_slices(
        request_id=request["id"], route_id="route-demo-l01-book",
        start=21, end=23, kind="example", concept_ids=["concept-expected-value"],
        reason="examples continue in the second file",
        material_uri="material://source-demo-book/part-b.pdf")
    source = tmp_path / "rejected-crossfile-delivery"
    (source / "artifacts").mkdir(parents=True)
    synthesis = _synthesis(mini_repo)
    synthesis["route_assessments"][0]["locator"] = (
        "lecture-01.pdf, reviewed section; part-b.pdf")
    synthesis["route_assessments"][0]["evidence"] = [{
        "locator": "lecture-01.pdf, PDF p.22",
        "checksum": synthesis["route_assessments"][0]["evidence"][0]["checksum"],
    }]
    synthesis["basis"]["ai_provenance"] = {
        "request_id": request["id"],
        "delivery_id": "ai-delivery-crossfile",
        "provider": "manual-bundle",
    }
    write_yaml(source / "artifacts/material-synthesis.yaml", synthesis)
    write_yaml(source / "delivery.yaml", {
        "schema_version": 1,
        "id": "ai-delivery-crossfile",
        "type": "ai-action-delivery",
        "request_id": request["id"],
        "action_id": "unit.compare-materials",
        "status": "ready",
        "producer": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {
            "user_approved": True,
            "approved_at": "2026-08-25T12:00:00+00:00",
        },
        "operations": [{
            "capability": "unit.material-synthesis.publish",
            "target_id": "unit-demo-l01",
            "artifact_ref": "artifacts/material-synthesis.yaml",
        }],
        "preconditions": request["preconditions"],
    })
    with pytest.raises(
        DeliveryValidationError,
        match=r"lecture-01\.pdf pages never inspected",
    ):
        app.import_delivery(source)
    assert not (
        mini_repo
        / "curriculum/modules/module-demo/units/unit-demo-l01/material-synthesis.yaml"
    ).exists()
    assert not app.repository.delivery_dir("ai-delivery-crossfile").exists()
    assert app.repository.get_request(request["id"])["status"] == "prepared"
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


def test_publish_refuses_evidence_citing_uninspected_pages(
    mini_repo, repo_root, tmp_path,
):
    _add_routed_unit(mini_repo)
    app = AIActionService(mini_repo)
    request = app.prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-unread-pages",
    )
    source = tmp_path / "rejected-unread-delivery"
    (source / "artifacts").mkdir(parents=True)
    synthesis = _synthesis(mini_repo)
    synthesis["route_assessments"][0]["evidence"] = [{
        "locator": "lecture-01.pdf p.9",
        "checksum": synthesis["route_assessments"][0]["evidence"][0]["checksum"],
    }]
    write_yaml(source / "artifacts/material-synthesis.yaml", synthesis)
    write_yaml(source / "delivery.yaml", {
        "schema_version": 1,
        "id": "ai-delivery-unread",
        "type": "ai-action-delivery",
        "request_id": request["id"],
        "action_id": "unit.compare-materials",
        "status": "ready",
        "producer": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {
            "user_approved": True,
            "approved_at": "2026-08-25T12:00:00+00:00",
        },
        "operations": [{
            "capability": "unit.material-synthesis.publish",
            "target_id": "unit-demo-l01",
            "artifact_ref": "artifacts/material-synthesis.yaml",
        }],
        "preconditions": request["preconditions"],
    })
    with pytest.raises(
        DeliveryValidationError,
        match=r"lecture-01\.pdf pages never inspected",
    ):
        app.import_delivery(source)
    assert not (
        mini_repo
        / "curriculum/modules/module-demo/units/unit-demo-l01/material-synthesis.yaml"
    ).exists()
    assert not app.repository.delivery_dir("ai-delivery-unread").exists()
    assert app.repository.get_request(request["id"])["status"] == "prepared"
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


def test_preview_and_apply_refuse_when_valid_import_loses_provenance_after_import(
    mini_repo, repo_root, tmp_path,
):
    """Application-time provenance guard stays enforced when provenance degrades after import."""
    import datetime as dt
    import uuid

    from learning_os.store.materials.reading_cards import Read, ReadingStore

    _add_routed_unit(mini_repo)
    app = AIActionService(mini_repo)
    request = app.prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-postimport-prov",
    )
    source = tmp_path / "valid-at-import-delivery"
    (source / "artifacts").mkdir(parents=True)
    synthesis = _synthesis(mini_repo)
    synthesis["route_assessments"][0]["evidence"] = [{
        "locator": "lecture-01.pdf p.2",
        "checksum": synthesis["route_assessments"][0]["evidence"][0]["checksum"],
    }]
    synthesis["route_assessments"][0]["scope_of_absence"] = "lecture-01.pdf, PDF p. 2"
    synthesis["basis"]["ai_provenance"] = {
        "request_id": request["id"],
        "delivery_id": "ai-delivery-postimport-prov",
        "provider": "manual-bundle",
    }
    write_yaml(source / "artifacts/material-synthesis.yaml", synthesis)
    write_yaml(source / "delivery.yaml", {
        "schema_version": 1,
        "id": "ai-delivery-postimport-prov",
        "type": "ai-action-delivery",
        "request_id": request["id"],
        "action_id": "unit.compare-materials",
        "status": "ready",
        "producer": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {
            "user_approved": True,
            "approved_at": "2026-08-25T12:00:00+00:00",
        },
        "operations": [{
            "capability": "unit.material-synthesis.publish",
            "target_id": "unit-demo-l01",
            "artifact_ref": "artifacts/material-synthesis.yaml",
        }],
        "preconditions": request["preconditions"],
    })
    # Prepared bundle slices cover pages 1-2, so import succeeds cleanly.
    delivery = app.import_delivery(source)
    assert app.repository.get_request(request["id"])["status"] == "delivery-ready"

    # Drop bundle slices and leave live reading memory covering only page 1 so
    # snapshot, digests, and target revisions still match at apply time, isolating
    # the application-time provenance check on p.2.
    slices_idx = (
        mini_repo
        / "operations/ai-actions/requests"
        / request["id"]
        / "attachments/slices/index.json"
    )
    slices_idx.write_text("[]\n", encoding="utf-8")
    pdf1 = mini_repo.parent / "materials/source-demo-book/lecture-01.pdf"
    store = ReadingStore(mini_repo)
    sess = str(uuid.UUID("bbbbbbbb-2222-4222-8222-222222222222"))
    admission = store.admit(
        sess,
        [Read(
            digest=hashlib.sha256(pdf1.read_bytes()).hexdigest(),
            material="source-demo-book/lecture-01.pdf",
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
            "paraphrase": "Covers only page one.",
            "kinds": ["statement"],
            "pointers": [{"page": 1, "kind": "statement", "label": "page one"}],
            "concepts": ["concept-expected-value"],
        },
        now=dt.datetime(2026, 10, 1, 9, 1, tzinfo=dt.UTC),
    )

    with pytest.raises(
        DeliveryValidationError,
        match=r"lecture-01\.pdf pages never inspected",
    ):
        app.preview_delivery(delivery["id"])

    envelope = _delivery_apply_envelope(mini_repo, app, delivery["id"], key="apply-postimport-prov")
    refused = _run_delivery_apply(
        repo_root, mini_repo, tmp_path / "apply-postimport-prov.json", envelope,
    )
    assert refused.returncode != 0
    assert "lecture-01.pdf pages never inspected" in (refused.stdout + refused.stderr)
    assert not (
        mini_repo
        / "curriculum/modules/module-demo/units/unit-demo-l01/material-synthesis.yaml"
    ).exists()
    assert app.repository.get_request(request["id"])["status"] == "delivery-ready"
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


def _import_unit_synthesis_delivery(root: Path, tmp_path: Path):
    app = AIActionService(root)
    request = app.prepare(
        action_id="unit.compare-materials",
        target_kind="unit",
        target_id="unit-demo-l01",
        provider="manual-bundle",
        request_id="ai-request-demo",
    )
    source = tmp_path / "approved-unit-delivery"
    (source / "artifacts").mkdir(parents=True)
    synthesis = _synthesis(root)
    write_yaml(source / "artifacts/material-synthesis.yaml", synthesis)
    write_yaml(source / "delivery.yaml", {
        "schema_version": 1,
        "id": "ai-delivery-demo",
        "type": "ai-action-delivery",
        "request_id": request["id"],
        "action_id": "unit.compare-materials",
        "status": "ready",
        "producer": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {
            "user_approved": True,
            "approved_at": "2026-08-25T12:00:00+00:00",
        },
        "operations": [{
            "capability": "unit.material-synthesis.publish",
            "target_id": "unit-demo-l01",
            "artifact_ref": "artifacts/material-synthesis.yaml",
        }],
        "preconditions": request["preconditions"],
    })
    delivery = app.import_delivery(source)
    return app, delivery


def _delivery_apply_envelope(root: Path, app: AIActionService, delivery_id: str,
                             *, key: str = "apply-unit-demo-001") -> dict:
    delivery, directory = app.repository.get_delivery(delivery_id)
    artifact_hashes = {
        str(operation["artifact_ref"]): (
            "sha256:" + hashlib.sha256(
                (directory / str(operation["artifact_ref"])).read_bytes()
            ).hexdigest()
        )
        for operation in delivery["operations"]
        if operation.get("artifact_ref")
    }
    envelope = {
        "schema_version": 2,
        "request_id": "request-apply-unit-demo-001",
        "idempotency_key": key,
        "capability": "ai-action.delivery.apply",
        "channel": "operator",
        "expected_snapshot": f"sha256:{canonical_fingerprint(root)}",
        "expected_revisions": {
            artifact_id: artifact_revision(root, artifact_id)
            for artifact_id in ("unit-demo-l01", "material-synthesis-demo-l01")
        },
        "approval": {
            "kind": "approved-delivery",
            "subject_sha256": "sha256:" + "0" * 64,
        },
        "payload": {
            "delivery_id": delivery_id,
            "delivery_sha256": "sha256:" + hashlib.sha256(
                (directory / "delivery.yaml").read_bytes()
            ).hexdigest(),
            "artifact_sha256": artifact_hashes,
        },
    }
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    return envelope


def _run_delivery_apply(repo_root: Path, root: Path, request_file: Path,
                        envelope: dict):
    request_file.write_text(json.dumps(envelope), encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            str(repo_root / "tools/los.py"),
            "--root", str(root),
            "capability", "ai-action.delivery.apply",
            "--payload-file", str(request_file),
        ],
        cwd=repo_root,
        text=True,
        capture_output=True,
    )


def test_unit_delivery_apply_is_content_bound_receipt_v2_and_replay_safe(
    mini_repo, repo_root, tmp_path,
):
    _add_routed_unit(mini_repo)
    app, delivery = _import_unit_synthesis_delivery(mini_repo, tmp_path)
    envelope = _delivery_apply_envelope(mini_repo, app, delivery["id"])

    first = _run_delivery_apply(
        repo_root, mini_repo, tmp_path / "apply-first.json", envelope,
    )
    assert first.returncode == 0, first.stderr or first.stdout
    response = json.loads(first.stdout)
    assert response["ok"] is True
    assert response["transaction_id"]
    receipt = yaml.safe_load((mini_repo / response["receipt_path"]).read_text())
    assert receipt["schema_version"] == 2
    assert receipt["capability"] == "ai-action.delivery.apply"
    assert receipt["request"]["approval"]["kind"] == "approved-delivery"
    assert receipt["request"]["intent_sha256"] == intent_sha256(envelope)
    assert receipt["expected_revisions"] == envelope["expected_revisions"]
    assert receipt["metadata"]["approved_delivery"] == {
        "delivery_sha256": envelope["payload"]["delivery_sha256"],
        "artifact_sha256": envelope["payload"]["artifact_sha256"],
    }
    assert receipt["authority"]["grants"] == [
        {
            "capability": "ai-action.delivery.apply",
            "declared_writes": ["operations/ai-actions/requests/**"],
        },
        {
            "capability": "unit.material-synthesis.publish",
            "declared_writes": [
                "curriculum/modules/**/units/**/material-synthesis.yaml",
                "operations/transactions/lineage.yaml",
            ],
        },
    ]
    destination = (
        mini_repo
        / "curriculum/modules/module-demo/units/unit-demo-l01/material-synthesis.yaml"
    )
    before = destination.read_bytes()
    receipts_before = sorted(
        (mini_repo / "operations/transactions").glob("transaction-*.yaml")
    )

    replay = _run_delivery_apply(
        repo_root, mini_repo, tmp_path / "apply-replay.json", envelope,
    )
    assert replay.returncode == 0, replay.stderr or replay.stdout
    replayed = json.loads(replay.stdout)
    assert replayed["replayed"] is True
    assert replayed["transaction_id"] == response["transaction_id"]
    assert destination.read_bytes() == before
    assert sorted((mini_repo / "operations/transactions").glob("transaction-*.yaml")) \
        == receipts_before

    changed_intent = json.loads(json.dumps(envelope))
    changed_intent["payload"]["delivery_sha256"] = "sha256:" + "f" * 64
    changed_intent["approval"]["subject_sha256"] = intent_sha256(changed_intent)
    conflict = _run_delivery_apply(
        repo_root, mini_repo, tmp_path / "apply-key-conflict.json", changed_intent,
    )
    assert conflict.returncode == 2
    assert json.loads(conflict.stdout)["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert destination.read_bytes() == before
    assert sorted((mini_repo / "operations/transactions").glob("transaction-*.yaml")) \
        == receipts_before


def test_unit_delivery_apply_refuses_artifact_changed_after_approval_atomically(
    mini_repo, repo_root, tmp_path,
):
    _add_routed_unit(mini_repo)
    app, delivery = _import_unit_synthesis_delivery(mini_repo, tmp_path)
    envelope = _delivery_apply_envelope(mini_repo, app, delivery["id"])
    _loaded, directory = app.repository.get_delivery(delivery["id"])
    artifact = directory / "artifacts/material-synthesis.yaml"
    artifact.write_text(artifact.read_text(encoding="utf-8") + "# changed\n",
                        encoding="utf-8")

    refused = _run_delivery_apply(
        repo_root, mini_repo, tmp_path / "apply-tampered.json", envelope,
    )
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "UNCONFIRMED"
    assert not (
        mini_repo
        / "curriculum/modules/module-demo/units/unit-demo-l01/material-synthesis.yaml"
    ).exists()
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))
    assert not (mini_repo / "operations/transactions/lineage.yaml").exists()


def test_unit_delivery_apply_requires_exact_subject_and_cannot_run_directly(
    mini_repo, repo_root, tmp_path,
):
    _add_routed_unit(mini_repo)
    app, delivery = _import_unit_synthesis_delivery(mini_repo, tmp_path)
    envelope = _delivery_apply_envelope(mini_repo, app, delivery["id"])
    approved_payload = dict(envelope["payload"])
    envelope["payload"]["delivery_sha256"] = "sha256:" + "f" * 64

    unbound = _run_delivery_apply(
        repo_root, mini_repo, tmp_path / "apply-unbound.json", envelope,
    )
    assert unbound.returncode == 2
    assert json.loads(unbound.stdout)["error"]["code"] == "UNCONFIRMED"

    direct = subprocess.run(
        [
            sys.executable,
            str(repo_root / "tools/los.py"),
            "--root", str(mini_repo),
            "ai-action-apply-delivery", delivery["id"],
            "--delivery-sha256", approved_payload["delivery_sha256"],
            "--artifact-sha256", json.dumps(approved_payload["artifact_sha256"]),
            "--expected-snapshot", envelope["expected_snapshot"],
            *[
                token
                for artifact_id, revision in envelope["expected_revisions"].items()
                for token in ("--expected-revision", f"{artifact_id}={revision}")
            ],
        ],
        cwd=repo_root,
        text=True,
        capture_output=True,
    )
    assert direct.returncode == 2
    assert "must use GatewayEnvelopeV2" in direct.stderr
    assert not (
        mini_repo
        / "curriculum/modules/module-demo/units/unit-demo-l01/material-synthesis.yaml"
    ).exists()


def test_unit_delivery_apply_returns_typed_revision_conflict_without_partial_write(
    mini_repo, repo_root, tmp_path,
):
    _add_routed_unit(mini_repo)
    app, delivery = _import_unit_synthesis_delivery(mini_repo, tmp_path)
    envelope = _delivery_apply_envelope(mini_repo, app, delivery["id"])

    missing = json.loads(json.dumps(envelope))
    del missing["expected_revisions"]["material-synthesis-demo-l01"]
    missing["approval"]["subject_sha256"] = intent_sha256(missing)
    incomplete = _run_delivery_apply(
        repo_root, mini_repo, tmp_path / "apply-incomplete-revisions.json", missing,
    )
    assert incomplete.returncode == 2
    assert json.loads(incomplete.stdout)["error"]["code"] == "INVALID_REQUEST"

    envelope["expected_revisions"]["material-synthesis-demo-l01"] = 7
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)

    refused = _run_delivery_apply(
        repo_root, mini_repo, tmp_path / "apply-conflict.json", envelope,
    )
    assert refused.returncode == 3
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "REVISION_CONFLICT"
    assert not (
        mini_repo
        / "curriculum/modules/module-demo/units/unit-demo-l01/material-synthesis.yaml"
    ).exists()
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


def test_legacy_inspector_never_discovers_sealed_entries(mini_repo, tmp_path, monkeypatch):
    archive = tmp_path / "legacy-safe-fixture"
    safe = archive / "safe/note.md"
    sealed = archive / "sealed/private.md"
    safe.parent.mkdir(parents=True)
    sealed.parent.mkdir(parents=True)
    safe.write_text("preserved", encoding="utf-8")
    sealed.write_text("MUST-NOT-BE-READ", encoding="utf-8")
    target = mini_repo / "archive/safe-note.md"
    target.write_text("preserved", encoding="utf-8")

    original_read_bytes = Path.read_bytes
    original_scandir = os.scandir

    def guarded_read_bytes(path):
        assert path.resolve() != sealed.resolve(), "sealed Legacy content was opened"
        return original_read_bytes(path)

    def guarded_scandir(path):
        candidate = Path(path).resolve()
        assert candidate != archive.resolve(), "Legacy root was enumerated"
        return original_scandir(path)

    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)
    monkeypatch.setattr(os, "scandir", guarded_scandir)
    lock = inspect_legacy_archive(mini_repo, archive, {
        "schema_version": 1,
        "type": "legacy-archive-allowlist",
        "safe_entries": [{
            "relative_path": "safe/note.md",
            "category": "academic-note",
            "disposition": "byte-preserved",
            "canonical_targets": ["archive/safe-note.md"],
        }],
        "excluded_count": 1,
    })
    assert lock["verification"]["status"] == "verified"
    assert lock["excluded"] == {"count": 1, "status": "sealed-not-inspected"}
    assert "private.md" not in json.dumps(lock)


def test_legacy_inspector_refuses_intermediate_symlink_indirection(mini_repo, tmp_path):
    archive = tmp_path / "legacy-symlink-fixture"
    actual = archive / "actual"
    actual.mkdir(parents=True)
    (actual / "note.md").write_text("sealed-by-indirection", encoding="utf-8")
    (archive / "safe").symlink_to(actual, target_is_directory=True)

    with pytest.raises(LegacyArchiveError, match="traverses a symlink"):
        inspect_legacy_archive(mini_repo, archive, {
            "schema_version": 1,
            "type": "legacy-archive-allowlist",
            "safe_entries": [{
                "relative_path": "safe/note.md",
                "category": "academic-note",
                "disposition": "historical-only",
                "canonical_targets": [],
            }],
            "excluded_count": 0,
        })


def test_legacy_byte_preserved_requires_targets(mini_repo, tmp_path):
    # H-1: a byte-preserved entry with no canonical targets is vacuous — it
    # can never fail, so it must be refused instead of reporting verified.
    archive = tmp_path / "legacy-empty-target-fixture"
    safe = archive / "safe/note.md"
    safe.parent.mkdir(parents=True)
    safe.write_text("sealed", encoding="utf-8")

    with pytest.raises(LegacyArchiveError, match="at least one canonical target"):
        inspect_legacy_archive(mini_repo, archive, {
            "schema_version": 1,
            "type": "legacy-archive-allowlist",
            "safe_entries": [{
                "relative_path": "safe/note.md",
                "category": "academic-note",
                "disposition": "byte-preserved",
                "canonical_targets": [],
            }],
            "excluded_count": 0,
        })


def _catalog() -> dict:
    return {
        "schema_version": 1,
        "id": "master-planning-catalog",
        "type": "master-planning-catalog",
        "revision": 0,
        "updated_at": "2026-08-25T12:00:00+00:00",
        "candidate_modules": [{
            "id": "candidate-module-demo",
            "title": "Prospective Demo Module",
            "planning_state": "shortlist",
            "privacy_class": "academic-only",
            "provenance": ["reviewed academic-only derivative"],
            "fact_state": {"status": "unverified", "as_of": None, "evidence": []},
            "source_ids": ["candidate-source-demo"],
            "unresolved_references": [],
        }],
        "candidate_sources": [{
            "id": "candidate-source-demo",
            "title": "Prospective Demo Source",
            "planning_state": "shortlist",
            "privacy_class": "academic-only",
            "provenance": ["reviewed academic-only derivative"],
            "fact_state": {"status": "unverified", "as_of": None, "evidence": []},
        }],
        "comparison_ids": ["candidate-comparison-demo"],
    }


def test_masters_dashboard_is_explicit_sanitized_and_complete(mini_repo):
    catalog = validate_master_catalog(mini_repo, _catalog())
    destination = mini_repo / "curriculum/quarantine/masters-planning/catalog.yaml"
    write_yaml(destination, catalog)
    comparison = {
        "schema_version": 1,
        "id": "candidate-comparison-demo",
        "type": "candidate-source-comparison",
        "candidate_module_id": "candidate-module-demo",
        "status": "approved",
        "basis": {
            "catalog_revision": 0,
            "candidate_set_checksum": candidate_set_checksum(
                catalog, "candidate-module-demo"
            ),
            "policy": "tiered-v1",
            "request_id": "request-demo",
            "delivery_id": "delivery-demo",
        },
        "source_assessments": [{
            "candidate_source_id": "candidate-source-demo",
            "role": "selected",
            "review_status": "deep-reviewed",
            "concept_ids": [],
            "contribution": "A bounded synthetic comparison source.",
            "assumptions": "The reviewed academic-only derivative is current.",
            "notation": "No special notation is used.",
            "exercise_value": "Contains one representative exercise.",
            "best_for": "Checking the prospective module's source fit.",
            "limitations": "No official adoption decision is inferred.",
            "evidence": [{
                "locator": "sanitized catalog entry",
                "checksum": candidate_set_checksum(
                    catalog, "candidate-module-demo"
                ),
            }],
        }],
        "comparisons": [],
    }
    validate_candidate_comparison(mini_repo, comparison, catalog=catalog)
    write_yaml(
        mini_repo / "curriculum/quarantine/masters-planning/comparisons/candidate-comparison-demo.yaml",
        comparison,
    )

    with pytest.raises(MastersPlanningError, match="explicit access gesture"):
        masters_planning_dashboard(mini_repo, confirmed=False)
    dashboard = masters_planning_dashboard(mini_repo, confirmed=True)
    assert dashboard["banner"] == "Prospective—not current LearningOS"
    assert dashboard["catalog"]["candidate_modules"][0]["id"] == "candidate-module-demo"
    assert all(value is False for value in dashboard["isolation"].values())

    shallow = json.loads(json.dumps(comparison))
    shallow["source_assessments"][0] = {
        "candidate_source_id": "candidate-source-demo",
        "role": "selected",
        "review_status": "screened",
        "concept_ids": [],
        "reason": "Only the source menu was screened.",
    }
    with pytest.raises(MastersPlanningError, match="must be deep-reviewed"):
        validate_candidate_comparison(mini_repo, shallow, catalog=catalog)

    stale_set = json.loads(json.dumps(comparison))
    stale_set["basis"]["candidate_set_checksum"] = "sha256:" + "0" * 64
    with pytest.raises(MastersPlanningError, match="candidate set changed"):
        validate_candidate_comparison(mini_repo, stale_set, catalog=catalog)

    unsafe = _catalog()
    unsafe["candidate_modules"][0]["credential"] = "forbidden"
    with pytest.raises(MastersPlanningError, match="forbidden field"):
        validate_master_catalog(mini_repo, unsafe)


def test_masters_dashboard_refuses_intermediate_symlink_to_sealed_input(
    mini_repo,
    tmp_path,
):
    sealed = tmp_path / "sealed-master-input"
    sealed.mkdir()
    write_yaml(sealed / "catalog.yaml", _catalog())
    boundary = mini_repo / "curriculum/quarantine"
    boundary.mkdir(parents=True, exist_ok=True)
    (boundary / "masters-planning").symlink_to(sealed, target_is_directory=True)

    with pytest.raises(MastersPlanningError, match="symlink"):
        masters_planning_dashboard(mini_repo, confirmed=True)


def test_prospective_pairwise_comparison_requires_deep_evidence(mini_repo):
    catalog = _catalog()
    catalog["candidate_modules"][0]["source_ids"].append(
        "candidate-source-screened"
    )
    catalog["candidate_sources"].append({
        "id": "candidate-source-screened",
        "title": "Screened comparison source",
        "planning_state": "shortlist",
        "privacy_class": "academic-only",
        "provenance": ["reviewed academic-only derivative"],
        "fact_state": {"status": "unverified", "as_of": None, "evidence": []},
    })
    catalog = validate_master_catalog(mini_repo, catalog)
    checksum = candidate_set_checksum(catalog, "candidate-module-demo")
    deep = {
        "candidate_source_id": "candidate-source-demo",
        "role": "selected",
        "review_status": "deep-reviewed",
        "concept_ids": ["concept-expected-value"],
        "contribution": "A bounded synthetic comparison source.",
        "assumptions": "The academic-only derivative is current.",
        "notation": "Uses E[X].",
        "exercise_value": "Contains one representative exercise.",
        "best_for": "Checking source fit.",
        "limitations": "No adoption decision is inferred.",
        "evidence": [{"locator": "academic derivative p.1", "checksum": checksum}],
    }
    comparison = {
        "schema_version": 1,
        "id": "candidate-comparison-demo",
        "type": "candidate-source-comparison",
        "candidate_module_id": "candidate-module-demo",
        "status": "approved",
        "basis": {
            "catalog_revision": 0,
            "candidate_set_checksum": checksum,
            "policy": "tiered-v1",
            "request_id": "request-demo",
            "delivery_id": "delivery-demo",
        },
        "source_assessments": [deep, {
            "candidate_source_id": "candidate-source-screened",
            "role": "comparison",
            "review_status": "screened",
            "concept_ids": ["concept-expected-value"],
            "reason": "Only the sanitized source menu was screened.",
        }],
        "comparisons": [{
            "left_candidate_source_id": "candidate-source-demo",
            "right_candidate_source_id": "candidate-source-screened",
            "relation": "overlaps",
            "narrative": "This conclusion would overclaim a screened source.",
            "concept_ids": ["concept-expected-value"],
            "evidence": {
                "left": [{"locator": "academic derivative p.1", "checksum": checksum}],
                "right": [{"locator": "sanitized catalog", "checksum": checksum}],
            },
        }],
    }

    with pytest.raises(MastersPlanningError, match="two deep-reviewed"):
        validate_candidate_comparison(mini_repo, comparison, catalog=catalog)


def test_backup_manifest_is_allowlisted_and_verifies_new_roots(mini_repo, tmp_path):
    promotion = (
        mini_repo
        / "curriculum/quarantine/masters-planning/promotions/promotion-demo.yaml"
    )
    promotion.parent.mkdir(parents=True)
    promotion.write_text("schema_version: 1\nid: promotion-demo\n", encoding="utf-8")
    ui = tmp_path / "ui"
    (ui / "src").mkdir(parents=True)
    (ui / "src/app.ts").write_text("export {};", encoding="utf-8")
    (ui / "contracts").mkdir()
    contract = yaml.safe_load(
        (mini_repo / "system/contracts/manifest-contract.yaml").read_text(encoding="utf-8")
    )
    lock_name = f"manifest-v{contract['contract_version']}.lock.json"
    (ui / "contracts" / lock_name).write_text(json.dumps({
        "contract_version": contract["contract_version"],
        "schema_sha256": contract["schema_sha256"],
        "closure_sha256": contract["closure_sha256"],
    }), encoding="utf-8")
    (ui / "plugin").mkdir()
    (ui / "plugin/main.js").write_text("void 0;\n", encoding="utf-8")
    (ui / "plugin/styles.css").write_text("/* restored */\n", encoding="utf-8")
    (ui / "plugin/manifest.json").write_text("{}\n", encoding="utf-8")
    (ui / "plugin/build-info.json").write_text("{}\n", encoding="utf-8")
    (ui / "plugin-assets.json").write_text(json.dumps({
        "schema_version": 1,
        "type": "learningos-ui-plugin-assets",
        "shipped": ["main.js", "styles.css", "manifest.json", "build-info.json"],
        "vault_owned": ["data.json"],
    }), encoding="utf-8")
    _installer_fixture(ui)
    (ui / "node_modules/pkg").mkdir(parents=True)
    (ui / "node_modules/pkg/private.js").write_text("ignored", encoding="utf-8")
    materials = mini_repo.parent / "materials"
    (materials / "source-demo").mkdir(parents=True)
    (materials / "source-demo/a.pdf").write_bytes(b"pdf")
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    rows = {(row["root"], row["path"]) for row in manifest["entries"]}
    assert (
        "core",
        "curriculum/quarantine/masters-planning/promotions/promotion-demo.yaml",
    ) in rows
    assert ("ui", "src/app.ts") in rows
    assert ("materials", "source-demo/a.pdf") in rows
    assert not any("node_modules" in path for _root, path in rows)

    restore = tmp_path / "restore"
    restored_core = restore / "core"
    restored_ui = restore / "ui"
    restored_materials = restore / "materials"
    
    roots_map = {
        "core": (mini_repo, restored_core),
        "ui": (ui, restored_ui),
        "materials": (materials, restored_materials)
    }
    for row in manifest["entries"]:
        src_root, dest_root = roots_map[row["root"]]
        src_file = src_root / row["path"]
        dest_file = dest_root / row["path"]
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dest_file)
    assert verify_backup_manifest(
        mini_repo, manifest,
        restored_core=restored_core,
        restored_ui=restored_ui,
        restored_materials=restored_materials,
    )["ok"]
    assured = verify_restored_system(
        mini_repo, manifest,
        restored_core=restored_core,
        restored_ui=restored_ui,
        restored_materials=restored_materials,
    )
    assert assured["ok"], assured
    assert assured["manual_ui_open_required"] is True
    with pytest.raises(BackupManifestError, match="new directories"):
        verify_restored_system(
            mini_repo, manifest,
            restored_core=mini_repo,
            restored_ui=restored_ui,
            restored_materials=restored_materials,
        )
    (restored_ui / "src/app.ts").write_text("changed", encoding="utf-8")
    result = verify_backup_manifest(
        mini_repo, manifest,
        restored_core=restored_core,
        restored_ui=restored_ui,
        restored_materials=restored_materials,
    )
    assert not result["ok"]
    assert any(row["issue"] == "checksum-mismatch" for row in result["issues"])

    # Found by synthetic use: verification walked only the manifest, so it could
    # say "is everything we saved still here" and never "is anything here that
    # we did not save". A canonical note the backup never contained passed, and
    # `load_repo` then read it as real curriculum.
    (restored_ui / "src/app.ts").write_text(
        (ui / "src/app.ts").read_text(encoding="utf-8"), encoding="utf-8")
    planted = restored_core / "knowledge/notes/planted.md"
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_text("---\nid: note-planted\n---\nnever backed up\n", encoding="utf-8")
    extra = verify_backup_manifest(
        mini_repo, manifest,
        restored_core=restored_core,
        restored_ui=restored_ui,
        restored_materials=restored_materials,
    )
    assert not extra["ok"]
    assert {"root": "core", "path": "knowledge/notes/planted.md",
            "issue": "unaccounted"} in extra["issues"]
    assert planted.exists(), "an unexplained file is named, never removed"
    planted.unlink()
    assert verify_backup_manifest(
        mini_repo, manifest,
        restored_core=restored_core,
        restored_ui=restored_ui,
        restored_materials=restored_materials,
    )["ok"], "the clean restore must not trip the unaccounted check"


def test_backup_covers_plugin_state_and_reports_coverage(mini_repo, tmp_path):
    """P2b: durable plugin state is inventoried, tamper-evident and reported."""
    roots = _backup_cli_fixture(mini_repo, tmp_path)
    state_path = mini_repo / ".obsidian/plugins/learningos-ui/data.json"
    state_path.parent.mkdir(parents=True)
    draft = {"uiDrafts": {"inbox": {"title": "t", "text": "unfinished work"}},
             "learnArea": "program-bachelors"}
    state_path.write_text(json.dumps(draft), encoding="utf-8")
    manifest = build_backup_manifest(
        mini_repo, ui_root=roots["ui"], materials_root=roots["materials"])
    rows = {(row["root"], row["path"]) for row in manifest["entries"]}
    assert ("core", ".obsidian/plugins/learningos-ui/data.json") in rows
    assert manifest["plugin_state"] == {
        "path": ".obsidian/plugins/learningos-ui/data.json",
        "declared": True, "present": True}

    restore = tmp_path / "restore"
    restored = {"core": restore / "core", "ui": restore / "ui",
                "materials": restore / "materials"}
    sources = {"core": mini_repo, "ui": roots["ui"], "materials": roots["materials"]}
    for row in manifest["entries"]:
        dest = restored[row["root"]] / row["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sources[row["root"]] / row["path"], dest)
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restored["core"],
        restored_ui=restored["ui"], restored_materials=restored["materials"])
    coverage = {c["id"]: c for c in assured["checks"]}["plugin-state-coverage"]
    assert coverage["ok"] and coverage["detail"]["state"] == "present", assured
    restored_state = json.loads(
        (restored["core"] / ".obsidian/plugins/learningos-ui/data.json")
        .read_text(encoding="utf-8"))
    assert restored_state["uiDrafts"]["inbox"]["text"] == "unfinished work"

    # Tampered restored plugin state fails checksum verification.
    (restored["core"] / ".obsidian/plugins/learningos-ui/data.json") \
        .write_text(json.dumps({"uiDrafts": {}}), encoding="utf-8")
    tampered = verify_backup_manifest(
        mini_repo, manifest, restored_core=restored["core"],
        restored_ui=restored["ui"], restored_materials=restored["materials"])
    assert not tampered["ok"]
    assert any(row["issue"] == "checksum-mismatch"
               and row["path"].endswith("data.json") for row in tampered["issues"])

    # A pre-coverage manifest stays verifiable and reports absence by name.
    legacy = {key: value for key, value in manifest.items() if key != "plugin_state"}
    legacy["entries"] = [row for row in manifest["entries"]
                          if row["path"] != ".obsidian/plugins/learningos-ui/data.json"]
    legacy["aggregate_sha256"] = "sha256:" + hashlib.sha256(json.dumps(
        legacy["entries"], ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()
    shutil.copy2(sources["core"] / ".obsidian/plugins/learningos-ui/data.json",
                 restored["core"] / ".obsidian/plugins/learningos-ui/data.json")
    # The legacy manifest no longer accounts for the restored state file.
    (restored["core"] / ".obsidian/plugins/learningos-ui/data.json").unlink()
    from learning_os.app.backup_manifest import _plugin_state_coverage
    verdict = _plugin_state_coverage(legacy, restored["core"])
    assert verdict["ok"] and verdict["detail"]["state"] == "absent-pre-coverage"


@pytest.mark.parametrize(("raw", "reason"), [
    ('{"apiKey":"synthetic"}', "credential-bearing"),
    ('{"uiDrafts":{"abilityDrafts":[{"access_token":"synthetic"}]}}', "credential-bearing"),
    (json.dumps({"gatewayRecovery": {"envelope_json": json.dumps({
        "payload": {"items": [{"client-secret": "synthetic"}]},
    })}}), "credential-bearing"),
    ('{"gatewayRecovery":{"envelope_json":"{incomplete"}}', "malformed"),
    ('{"uiDrafts":', "malformed"),
    ('{"uiDrafts":{},"uiDrafts":{}}', "malformed"),
    ('["unsupported payload"]', "malformed"),
])
def test_backup_refuses_credential_bearing_plugin_state(mini_repo, tmp_path, raw, reason):
    roots = _backup_cli_fixture(mini_repo, tmp_path)
    state_path = mini_repo / ".obsidian/plugins/learningos-ui/data.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(raw, encoding="utf-8")
    with pytest.raises(BackupManifestError, match=reason):
        build_backup_manifest(
            mini_repo, ui_root=roots["ui"], materials_root=roots["materials"])


def _backup_cli_fixture(mini_repo: Path, tmp_path: Path) -> dict[str, Path]:
    """Synthetic UI + materials authorities for the backup CLI tests."""
    ui = tmp_path / "ui"
    (ui / "src").mkdir(parents=True)
    (ui / "src/app.ts").write_text("export {};", encoding="utf-8")
    (ui / "contracts").mkdir()
    contract = yaml.safe_load(
        (mini_repo / "system/contracts/manifest-contract.yaml").read_text(encoding="utf-8")
    )
    lock_name = f"manifest-v{contract['contract_version']}.lock.json"
    (ui / "contracts" / lock_name).write_text(json.dumps({
        "contract_version": contract["contract_version"],
        "schema_sha256": contract["schema_sha256"],
        "closure_sha256": contract["closure_sha256"],
    }), encoding="utf-8")
    (ui / "plugin").mkdir()
    for name in ("main.js", "styles.css", "manifest.json", "build-info.json"):
        (ui / "plugin" / name).write_text("void 0;\n", encoding="utf-8")
    (ui / "plugin-assets.json").write_text(json.dumps({
        "schema_version": 1,
        "type": "learningos-ui-plugin-assets",
        "shipped": ["main.js", "styles.css", "manifest.json", "build-info.json"],
        "vault_owned": ["data.json"],
    }), encoding="utf-8")
    _installer_fixture(ui)
    materials = tmp_path / "materials"
    (materials / "source-demo").mkdir(parents=True)
    (materials / "source-demo/a.pdf").write_bytes(b"pdf")
    return {"ui": ui, "materials": materials}


def test_backup_manifest_out_writes_file_and_prints_summary(mini_repo, tmp_path):
    roots = _backup_cli_fixture(mini_repo, tmp_path)
    target = tmp_path / "scratch" / "manifest.json"
    result = run_los(
        mini_repo, "backup-manifest",
        "--ui-root", str(roots["ui"]),
        "--materials-root", str(roots["materials"]),
        "--out", str(target),
    )
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.encode("utf-8")) < 1024, (
        f"--out summary must stay well under 1 KB, got {len(result.stdout)} bytes")
    summary = json.loads(result.stdout)
    assert summary["ok"] is True
    assert summary["roots"] == ["core", "materials", "ui"]
    assert summary["entries"] > 0
    assert summary["aggregate_sha256"].startswith("sha256:")
    assert summary["out"] == str(target.resolve())
    stored = json.loads(target.read_text(encoding="utf-8"))
    assert stored["type"] == "backup-manifest"
    assert len(stored["entries"]) == summary["entries"]
    assert stored["aggregate_sha256"] == summary["aggregate_sha256"]
    assert not list(target.parent.glob(".manifest.json.tmp")), (
        "the atomic write must not leave its temp sibling behind")


@pytest.mark.parametrize("authority", ["core", "ui", "materials"])
def test_backup_manifest_out_refuses_paths_inside_backed_up_roots(
        mini_repo, tmp_path, authority):
    roots = _backup_cli_fixture(mini_repo, tmp_path)
    roots["core"] = mini_repo
    target = roots[authority] / "manifest.json"
    result = run_los(
        mini_repo, "backup-manifest",
        "--ui-root", str(roots["ui"]),
        "--materials-root", str(roots["materials"]),
        "--out", str(target),
    )
    assert result.returncode == 2, result.stdout
    assert "refusing" in result.stderr
    assert authority in result.stderr
    assert not target.exists()


def test_backup_manifest_stdout_keeps_the_full_output(mini_repo, tmp_path):
    roots = _backup_cli_fixture(mini_repo, tmp_path)
    result = run_los(
        mini_repo, "backup-manifest",
        "--ui-root", str(roots["ui"]),
        "--materials-root", str(roots["materials"]),
        "--stdout",
    )
    assert result.returncode == 0, result.stderr
    manifest = json.loads(result.stdout)
    assert manifest["type"] == "backup-manifest"
    assert manifest["entries"]


def test_backup_manifest_bare_call_names_out_instead_of_flooding(mini_repo, tmp_path):
    roots = _backup_cli_fixture(mini_repo, tmp_path)
    result = run_los(
        mini_repo, "backup-manifest",
        "--ui-root", str(roots["ui"]),
        "--materials-root", str(roots["materials"]),
    )
    assert result.returncode == 2
    assert "--out" in result.stderr
    assert "--stdout" in result.stderr
    assert "entries" in result.stderr
    assert result.stdout == "", "a bare call must not print the manifest"


def test_backup_workflow_end_to_end_in_scratch(mini_repo, tmp_path):
    """WORKFLOWS §31 literally: manifest outside the roots, copy, verify."""
    roots = _backup_cli_fixture(mini_repo, tmp_path)
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    manifest_path = backup_dir / "manifest.json"
    taken = run_los(
        mini_repo, "backup-manifest",
        "--ui-root", str(roots["ui"]),
        "--materials-root", str(roots["materials"]),
        "--out", str(manifest_path),
    )
    assert taken.returncode == 0, taken.stderr
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    restore = tmp_path / "restore"
    restored = {
        "core": restore / "core",
        "ui": restore / "ui",
        "materials": restore / "materials",
    }
    sources = {"core": mini_repo, **roots}
    for row in manifest["entries"]:
        dest = restored[row["root"]] / row["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sources[row["root"]] / row["path"], dest)

    verified = run_los(
        mini_repo, "backup-verify",
        "--manifest", str(manifest_path),
        "--restored-core", str(restored["core"]),
        "--restored-ui", str(restored["ui"]),
        "--restored-materials", str(restored["materials"]),
    )
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert json.loads(verified.stdout)["ok"] is True


@contextlib.contextmanager
def _unreadable(directory: Path):
    """Deny enumeration of `directory`, restoring its mode even on failure.

    The denial is proven before the test leans on it: root can still read a
    mode-000 directory, and a test that silently stops testing anything is
    worse than one that says why it did not run.
    """
    original = directory.stat().st_mode
    os.chmod(directory, 0o000)
    try:
        try:
            with os.scandir(directory) as entries:
                next(entries, None)
        except PermissionError:
            pass
        else:
            pytest.skip("this user can still enumerate a mode-000 directory")
        yield
    finally:
        os.chmod(directory, original)


def _installer_fixture(ui: Path) -> None:
    """Synthetic external installer; delegation to the real one is tested separately."""
    (ui / "bases").mkdir()
    (ui / "bases/demo.base").write_text("views: []\n", encoding="utf-8")
    (ui / "install.py").write_text(
        "import argparse\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--vault', required=True)\n"
        "p.add_argument('--local-build', action='store_true', required=True)\n"
        "p.add_argument('--dry-run', action='store_true', required=True)\n"
        "p.add_argument('--skip-tests', action='store_true', required=True)\n"
        "args = p.parse_args()\n"
        "assert Path(args.vault).is_dir()\n"
        "assert not list(Path(args.vault).iterdir())\n"
        "bases = Path(__file__).parent / 'bases'\n"
        "if not bases.is_dir(): raise SystemExit('bases is missing')\n"
        "if not list(bases.glob('*.base')): raise SystemExit('nothing matches bases/*.base')\n",
        encoding="utf-8",
    )


def _ui_fixture(ui: Path, core: Path) -> None:
    """A UI checkout shaped like the real one: a declaration, and what it names."""
    (ui / "plugin").mkdir(parents=True)
    (ui / "plugin/main.js").write_text("void 0;\n", encoding="utf-8")
    (ui / "plugin/styles.css").write_text("/* restored */\n", encoding="utf-8")
    (ui / "plugin/manifest.json").write_text("{}\n", encoding="utf-8")
    (ui / "plugin/build-info.json").write_text("{}\n", encoding="utf-8")
    (ui / "plugin-assets.json").write_text(json.dumps({
        "schema_version": 1,
        "type": "learningos-ui-plugin-assets",
        "shipped": ["main.js", "styles.css", "manifest.json", "build-info.json"],
        "vault_owned": ["data.json"],
    }), encoding="utf-8")
    _installer_fixture(ui)
    (ui / "contracts").mkdir()
    contract = yaml.safe_load(
        (core / "system/contracts/manifest-contract.yaml").read_text(encoding="utf-8")
    )
    lock_name = f"manifest-v{contract['contract_version']}.lock.json"
    (ui / "contracts" / lock_name).write_text(json.dumps({
        "contract_version": contract["contract_version"],
        "schema_sha256": contract["schema_sha256"],
        "closure_sha256": contract["closure_sha256"],
    }), encoding="utf-8")


def _restore_from_inventory(manifest, roots_map) -> None:
    """Copy exactly what the inventory names — the way a real restore works."""
    for row in manifest["entries"]:
        src_root, dest_root = roots_map[row["root"]]
        dest = dest_root / row["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_root / row["path"], dest)


def _manifest_without(manifest, root: str, path: str):
    """The manifest an older contract would have produced: without `path`.

    Deleting the file from the restore instead would fail the checksum check,
    which short-circuits before the UI checks run — so it would prove nothing
    about them. An inventory that never named the file is the real defect.
    """
    rows = [
        row for row in manifest["entries"]
        if not (row["root"] == root and row["path"] == path)
    ]
    assert len(rows) < len(manifest["entries"]), f"{root}:{path} was not inventoried"
    trimmed = dict(manifest, entries=rows)
    trimmed["aggregate_sha256"] = "sha256:" + hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        .encode("utf-8")
    ).hexdigest()
    return trimmed


def _assured_for(mini_repo, tmp_path, dropped: str | None):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    if dropped is not None:
        manifest = _manifest_without(manifest, "ui", dropped)
    restore = tmp_path / "restore"
    roots = {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    }
    _restore_from_inventory(manifest, roots)
    return verify_restored_system(
        mini_repo, manifest,
        restored_core=restore / "core",
        restored_ui=restore / "ui",
        restored_materials=restore / "materials",
    )


def test_verify_restored_system_refuses_a_wrong_ui_closure(mini_repo, tmp_path):
    """Checksum-valid, version- and root-matching, wrong closure: refused."""
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    contract = yaml.safe_load(
        (mini_repo / "system/contracts/manifest-contract.yaml").read_text(encoding="utf-8")
    )
    lock_path = ui / "contracts" / f"manifest-v{contract['contract_version']}.lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["closure_sha256"] = "sha256:" + "e" * 64
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    result = verify_restored_system(
        mini_repo, manifest,
        restored_core=restore / "core",
        restored_ui=restore / "ui",
        restored_materials=restore / "materials",
    )
    assert not result["ok"], result
    check = next(row for row in result["checks"] if row["id"] == "ui-contract-lock")
    assert not check["ok"]
    assert check["detail"]["core_closure_sha256"] == contract["closure_sha256"]


def test_backup_manifest_refuses_an_unreadable_directory_inside_an_admitted_tree(
    mini_repo, tmp_path
):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = mini_repo.parent / "materials"
    restricted = materials / "restricted"
    restricted.mkdir(parents=True)
    (restricted / "only-copy.pdf").write_bytes(b"pdf")

    def inventory():
        return {
            row["path"]
            for row in build_backup_manifest(
                mini_repo, ui_root=ui, materials_root=materials
            )["entries"]
            if row["root"] == "materials"
        }

    assert "restricted/only-copy.pdf" in inventory()

    # Every authority exists, so an "unavailable authority" refusal cannot stand
    # in for the traversal failure this is actually testing.
    with _unreadable(restricted):
        with pytest.raises(BackupManifestError, match="unreadable"):
            build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)

    assert "restricted/only-copy.pdf" in inventory()


def test_backup_manifest_refuses_an_unreadable_declared_file(mini_repo, tmp_path):
    contract_path = mini_repo / "system/contracts/backup-roots.yaml"
    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    contract["roots"]["core"]["files"].append("nested/declared.txt")
    contract_path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    nested = mini_repo / "nested"
    nested.mkdir()
    (nested / "declared.txt").write_text("content", encoding="utf-8")

    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()

    def inventory():
        return {
            row["path"]
            for row in build_backup_manifest(
                mini_repo, ui_root=ui, materials_root=materials
            )["entries"]
        }

    assert "nested/declared.txt" in inventory()

    # `nested` is named by no admitted tree, so this exercises the declared-file
    # path rather than the walk.
    with _unreadable(nested):
        with pytest.raises(BackupManifestError, match="unreadable"):
            build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)


def test_backup_manifest_ignores_an_unreadable_excluded_directory(mini_repo, tmp_path):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    # `materials` declares `.`, so an excluded directory here really is inside an
    # admitted tree — which is what makes this a guard rather than a formality.
    materials = mini_repo.parent / "materials"
    (materials / "keep").mkdir(parents=True)
    (materials / "keep/kept.pdf").write_bytes(b"pdf")
    ignored = materials / "node_modules"
    ignored.mkdir()
    (ignored / "private.js").write_text("ignored", encoding="utf-8")

    with _unreadable(ignored):
        manifest = build_backup_manifest(
            mini_repo, ui_root=ui, materials_root=materials
        )

    assert {
        row["path"] for row in manifest["entries"] if row["root"] == "materials"
    } == {"keep/kept.pdf"}


def test_verify_restored_system_detects_a_missing_asset_declaration(mini_repo, tmp_path):
    assured = _assured_for(mini_repo, tmp_path, "plugin-assets.json")
    assert not assured["ok"]
    # The restore is faithful to its inventory; the inventory is the thing that
    # was wrong. If checksums could fail here the assertion below would be free.
    checksums = next(c for c in assured["checks"] if c["id"] == "checksums")
    assert checksums["ok"], checksums
    declaration = next(c for c in assured["checks"] if c["id"] == "ui-asset-declaration")
    assert not declaration["ok"]
    assert "could not be read" in declaration["detail"]["error"]


def test_verify_restored_system_detects_a_missing_shipped_asset(mini_repo, tmp_path):
    assured = _assured_for(mini_repo, tmp_path, "plugin/styles.css")
    assert not assured["ok"]
    checksums = next(c for c in assured["checks"] if c["id"] == "checksums")
    assert checksums["ok"], checksums
    declaration = next(c for c in assured["checks"] if c["id"] == "ui-asset-declaration")
    assert not declaration["ok"]
    assert declaration["detail"]["missing"] == ["styles.css"]


def test_backup_manifest_refuses_an_asset_the_checkout_cannot_ship(mini_repo, tmp_path):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    (ui / "plugin/styles.css").unlink()
    materials = tmp_path / "materials"
    materials.mkdir()
    with pytest.raises(BackupManifestError, match="plugin/styles.css"):
        build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)


def test_backup_manifest_refuses_an_empty_asset_declaration(mini_repo, tmp_path):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    # An empty `shipped` list is the shape that reads as "nothing to check" and
    # certifies a restore holding no plugin at all.
    (ui / "plugin-assets.json").write_text(json.dumps({
        "schema_version": 1,
        "type": "learningos-ui-plugin-assets",
        "shipped": [],
        "vault_owned": ["data.json"],
    }), encoding="utf-8")
    materials = tmp_path / "materials"
    materials.mkdir()
    with pytest.raises(BackupManifestError, match="no shipped assets"):
        build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)


def test_backup_manifest_refuses_a_shipped_entry_that_escapes_the_plugin_directory(
    mini_repo, tmp_path
):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    (ui / "plugin-assets.json").write_text(json.dumps({
        "schema_version": 1,
        "type": "learningos-ui-plugin-assets",
        "shipped": ["main.js", "../../etc/passwd"],
        "vault_owned": ["data.json"],
    }), encoding="utf-8")
    materials = tmp_path / "materials"
    materials.mkdir()
    with pytest.raises(BackupManifestError, match="bare filename"):
        build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)


def test_backup_manifest_refuses_an_unreadable_parent_of_an_admitted_tree(mini_repo, tmp_path):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    parent = mini_repo / "operations"
    tree = parent / "legacy"
    tree.mkdir(parents=True, exist_ok=True)
    (tree / "only-copy.txt").write_text("keep me", encoding="utf-8")
    before = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    assert any(row["path"] == "operations/legacy/only-copy.txt" for row in before["entries"])
    # The authority is still readable. Denying the authority would test an
    # already-working guard instead of the admitted-tree inspection failure.
    with _unreadable(parent):
        with pytest.raises(BackupManifestError, match="unreadable"):
            build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)


@pytest.mark.parametrize("operation", ["lstat", "resolve"])
def test_backup_manifest_refuses_file_inspection_io_errors(mini_repo, tmp_path, monkeypatch, operation):
    import errno

    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    only_copy = materials / "only-copy.pdf"
    only_copy.write_bytes(b"pdf")
    before = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    assert any(row["root"] == "materials" and row["path"] == only_copy.name
               for row in before["entries"])
    original = getattr(Path, operation)

    def fail_inspection(path, *args, **kwargs):
        if path == only_copy:
            raise OSError(errno.EIO, "injected storage failure", str(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, operation, fail_inspection)
    with pytest.raises(BackupManifestError, match="unreadable.*only-copy.pdf"):
        build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)


def test_backup_manifest_preserves_absence_and_symlink_exclusions(mini_repo, tmp_path):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.pdf").write_bytes(b"private")
    (materials / "linked-file.pdf").symlink_to(outside / "private.pdf")
    # This explicitly declared tree has a genuinely absent parent.
    contract_path = mini_repo / "system/contracts/backup-roots.yaml"
    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    contract["roots"]["core"]["trees"].append("absent-parent/absent-tree")
    contract_path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    assert not any(row["root"] == "materials" for row in manifest["entries"])
    assert not any(row["path"].startswith("absent-parent/") for row in manifest["entries"])
    # A symlinked file inside a declared tree stays a silent exclusion:
    # the walk never admits it, and _admit_file skips it without a refusal.
    # A symlinked DIRECTORY inside a declared tree refuses (C1-E-1): the
    # walk never follows it, so its contents would leave the inventory
    # without a trace — the rule _refuse_unreadable already enforces for
    # unreadable subtrees.
    (materials / "linked-tree").symlink_to(outside, target_is_directory=True)
    with pytest.raises(BackupManifestError, match="symlinked directory"):
        build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    (materials / "linked-tree").unlink()
    # Explicit declarations that traverse a symlink retain their refusal.
    # The link sits at the core root, outside every walked tree, so the
    # declaration's own traversal check is what fires.
    contract["roots"]["core"]["trees"].append("linked/knowledge")
    contract_path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    (mini_repo / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(BackupManifestError, match="traverses a symlink"):
        build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)


# Mirrors obsidian-ui/install.py: read_plugin_assets' exact MANIFEST_KEYS,
# _check_names' non-empty array/filename/uniqueness rules for BOTH lists,
# and read_plugin_assets' disjoint ownership rule. Keep this corpus aligned
# when those installer rules change; the Core gate uses synthetic fixtures.
@pytest.mark.parametrize("change,error", [
    ({"vault_owned": ["main.js"]}, "both shipped and vault-owned"),
    ({"vault_owned": None}, "vault_owned"),
    ({"vault_owned": "data.json"}, "vault_owned"),
    ({"vault_owned": []}, "vault_owned"),
    ({"vault_owned": [None]}, "vault_owned"),
    ({"vault_owned": [" "]}, "vault_owned"),
    ({"vault_owned": ["../data.json"]}, "bare filename"),
    ({"vault_owned": ["dir\\data.json"]}, "bare filename"),
    ({"vault_owned": ["."]}, "bare filename"),
    ({"vault_owned": [".."]}, "bare filename"),
    ({"vault_owned": ["data.json", "data.json"]}, "repeats"),
    ({"unexpected": []}, "exactly"),
])
def test_backup_manifest_matches_installer_asset_rules(mini_repo, tmp_path, change, error):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    declaration = ui / "plugin-assets.json"
    parsed = json.loads(declaration.read_text(encoding="utf-8"))
    parsed.update(change)
    declaration.write_text(json.dumps(parsed), encoding="utf-8")
    materials = tmp_path / "materials"
    materials.mkdir()
    with pytest.raises(BackupManifestError, match=error):
        build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)


def test_backup_manifest_requires_installer_vault_owned_key(mini_repo, tmp_path):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    declaration = ui / "plugin-assets.json"
    parsed = json.loads(declaration.read_text(encoding="utf-8"))
    del parsed["vault_owned"]  # install.py requires exactly MANIFEST_KEYS.
    declaration.write_text(json.dumps(parsed), encoding="utf-8")
    materials = tmp_path / "materials"
    materials.mkdir()
    with pytest.raises(BackupManifestError, match="exactly"):
        build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)


@pytest.mark.parametrize("vault_owned", [["main.js"], "data.json"])
def test_restore_reports_installer_asset_contract_failure(mini_repo, tmp_path, vault_owned):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    # Model an older inventory which faithfully captured a bad declaration.
    # Rebind its bytes so checksum failure cannot hide the missing validation.
    declaration = ui / "plugin-assets.json"
    parsed = json.loads(declaration.read_text(encoding="utf-8"))
    parsed["vault_owned"] = vault_owned
    declaration.write_text(json.dumps(parsed), encoding="utf-8")
    data = declaration.read_bytes()
    for row in manifest["entries"]:
        if (row["root"], row["path"]) == ("ui", "plugin-assets.json"):
            row["size"] = len(data)
            row["sha256"] = "sha256:" + hashlib.sha256(data).hexdigest()
    manifest["aggregate_sha256"] = "sha256:" + hashlib.sha256(
        json.dumps(manifest["entries"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        .encode("utf-8")
    ).hexdigest()
    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    checks = {check["id"]: check for check in assured["checks"]}
    assert checks["checksums"]["ok"]
    assert not assured["ok"]
    assert not checks["ui-asset-declaration"]["ok"]
    assert checks["ui-asset-declaration"]["detail"]["error"]


@pytest.mark.parametrize("empty_directory", [False, True], ids=["missing-bases", "empty-bases"])
def test_restore_runs_installer_bases_preflight(mini_repo, tmp_path, empty_directory):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = _manifest_without(
        build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials),
        "ui", "bases/demo.base",
    )
    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    if empty_directory:
        (restore / "ui/bases").mkdir()
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    checks = {check["id"]: check for check in assured["checks"]}
    assert checks["checksums"]["ok"]
    assert not assured["ok"]
    assert not checks["ui-install-preflight"]["ok"]
    expected = "nothing matches" if empty_directory else "bases is missing"
    assert expected in checks["ui-install-preflight"]["detail"]["stderr"]
    for name in ("ui-asset-declaration", "ui-bundle-smoke", "ui-contract-lock"):
        assert checks[name]["ok"], checks[name]


def test_restore_refuses_an_uninventoried_installer(mini_repo, tmp_path):
    assured = _assured_for(mini_repo, tmp_path, "install.py")
    checks = {check["id"]: check for check in assured["checks"]}
    assert checks["checksums"]["ok"]
    assert not assured["ok"]
    assert not checks["ui-install-preflight"]["ok"]
    assert "install.py" in checks["ui-install-preflight"]["detail"]["error"]


def test_restore_uses_the_restored_installers_new_requirements(mini_repo, tmp_path):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    # An installer can introduce a requirement unknown to Core. Prove that its
    # refusal propagates without adding that prerequisite to a second list.
    with (ui / "install.py").open("a", encoding="utf-8") as stream:
        stream.write("raise SystemExit('new installer prerequisite is missing')\n")
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    checks = {check["id"]: check for check in assured["checks"]}
    assert checks["checksums"]["ok"]
    assert not assured["ok"]
    assert "new installer prerequisite" in checks["ui-install-preflight"]["detail"]["stderr"]
    assert not (restore / "core/.obsidian").exists()
    assert not (restore / "core/bases").exists()


def test_restore_preflight_supports_legacy_installer_without_local_build_flag(mini_repo, tmp_path):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    legacy_lines = [
        line for line in (ui / "install.py").read_text(encoding="utf-8").splitlines(keepends=True)
        if "--local-build" not in line
    ]
    (ui / "install.py").write_text("".join(legacy_lines), encoding="utf-8")
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    checks = {check["id"]: check for check in assured["checks"]}
    assert checks["ui-install-preflight"]["ok"], checks["ui-install-preflight"]
    assert assured["ok"], checks


@pytest.mark.full_repo
@pytest.mark.paired
@pytest.mark.parametrize("case", ["valid", "missing-bases", "empty-bases", "indirect-base", "missing-config"])
def test_restore_preflight_with_current_paired_installer(mini_repo, tmp_path, repo_root, case):
    # This integration uses the actual paired install.py, not a copied set of
    # its rules. Core-only CI has no paired UI; the paired checkout runs it.
    installer = repo_root.parent / "obsidian-ui/install.py"
    if not installer.is_file():
        pytest.skip("paired UI installer is not available in this Core-only checkout")
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    shutil.copy2(installer, ui / "install.py")
    (ui / "vault-config").mkdir()
    (ui / "vault-config/app.json").write_text('{"userIgnoreFilters": []}', encoding="utf-8")
    (ui / "vault-config/core-plugins.json").write_text('{}', encoding="utf-8")
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    if case in {"missing-bases", "empty-bases"}:
        manifest = _manifest_without(manifest, "ui", "bases/demo.base")
    elif case == "missing-config":
        manifest = _manifest_without(manifest, "ui", "vault-config/app.json")
    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    if case == "empty-bases":
        (restore / "ui/bases").mkdir()
    elif case == "indirect-base":
        (restore / "ui/bases/indirect.base").symlink_to(restore / "ui/bases/demo.base")
    before_ui = {path.relative_to(restore / "ui"): path.read_bytes()
                 for path in (restore / "ui").rglob("*") if path.is_file()}
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    checks = {check["id"]: check for check in assured["checks"]}
    assert checks["checksums"]["ok"], checks
    assert checks["ui-install-preflight"]["ok"] == (case == "valid"), checks
    assert assured["ok"] == (case == "valid"), checks
    assert checks["ui-install-preflight"]["detail"]["vault_unchanged"]
    assert before_ui == {path.relative_to(restore / "ui"): path.read_bytes()
                         for path in (restore / "ui").rglob("*") if path.is_file()}
    assert not (restore / "core/.obsidian").exists()
    assert not (restore / "core/bases").exists()


@pytest.mark.parametrize("failure", ["timeout", "launch-error", "dry-run-wrote"])
def test_restore_preflight_fails_closed_on_execution_problems(mini_repo, tmp_path, monkeypatch, failure):
    original = subprocess.run

    def fail_installer(argv, *args, **kwargs):
        if "--dry-run" not in argv:
            return original(argv, *args, **kwargs)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 30)
        if failure == "launch-error":
            raise OSError("installer process could not start")
        vault = Path(argv[argv.index("--vault") + 1])
        (vault / "unexpected.txt").write_text("not a dry run", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fail_installer)
    # Keep every required input intact: only the injected failure can reject it.
    assured = _assured_for(mini_repo, tmp_path, None)
    checks = {check["id"]: check for check in assured["checks"]}
    assert checks["checksums"]["ok"]
    assert not checks["ui-install-preflight"]["ok"]
    assert not assured["ok"]
    if failure == "dry-run-wrote":
        assert checks["ui-install-preflight"]["detail"]["vault_unchanged"] is False
    else:
        assert checks["ui-install-preflight"]["detail"]["error"]


def test_restore_does_not_run_installer_before_checksum_verification(mini_repo, tmp_path, monkeypatch):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    (restore / "ui/install.py").write_text("raise SystemExit('changed')", encoding="utf-8")

    def unexpected_execution(*args, **kwargs):
        pytest.fail("checksum mismatch must short-circuit every subprocess")

    monkeypatch.setattr(subprocess, "run", unexpected_execution)
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    assert not assured["ok"]
    assert [check["id"] for check in assured["checks"]] == ["checksums"]


@pytest.mark.full_repo
@pytest.mark.paired
def test_core_asset_reader_stays_in_step_with_paired_installer(tmp_path, repo_root):
    import runpy

    from learning_os.app.backup_manifest import read_shipped_assets

    installer = repo_root.parent / "obsidian-ui/install.py"
    if not installer.is_file():
        pytest.skip("paired UI installer is not available in this Core-only checkout")
    namespace = runpy.run_path(str(installer))
    base = {"schema_version": 1, "type": "learningos-ui-plugin-assets",
            "shipped": ["main.js"], "vault_owned": ["data.json"]}
    cases = [base, {}, {**base, "extra": None}]
    cases.extend({key: value for key, value in base.items() if key != field} for field in base)
    for field in ("shipped", "vault_owned"):
        cases.extend({**base, field: value} for value in (
            None, {}, True, "data.json", [], [None], [""], [" "], ["."], [".."],
            ["../x"], ["dir/x"], ["dir\\x"], ["x", "x"], ["main.js"], ["data.json"],
        ))
    cases.extend({**base, "schema_version": version} for version in (True, False, 0, 2, "1", None))
    for payload in cases:
        (tmp_path / "plugin-assets.json").write_text(json.dumps(payload), encoding="utf-8")
        decisions = []
        for reader, error in ((read_shipped_assets, BackupManifestError),
                              (namespace["read_plugin_assets"], namespace["PluginAssetsError"])):
            try:
                reader(tmp_path)
            except error:
                decisions.append(False)
            else:
                decisions.append(True)
        assert decisions[0] == decisions[1], payload


# --------------------------------------------------------------------- #30
#
# The backup contract is an allowlist a person maintains, and it had drifted
# from the files the loader actually reads. These cover the omission that was
# found, and the check that makes the next one fail here rather than during a
# recovery.


def _with_thematic_group(root: Path) -> None:
    """A repository whose module references a thematic group, as the real one does."""
    (root / "curriculum").mkdir(exist_ok=True)
    (root / "curriculum/thematic-groups.yaml").write_text(yaml.safe_dump({
        "thematic_groups": [
            {"id": "thematic-group-algorithms", "title": "Algorithms",
             "summary": "Routing neighbourhood for algorithmic work."},
        ]}), encoding="utf-8")
    modules = yaml.safe_load((root / "records/modules.yaml").read_text(encoding="utf-8"))
    modules["modules"][0]["thematic_group_ids"] = ["thematic-group-algorithms"]
    (root / "records/modules.yaml").write_text(yaml.safe_dump(modules), encoding="utf-8")


def test_backup_inventory_carries_the_thematic_group_registry(mini_repo, tmp_path):
    _with_thematic_group(mini_repo)
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    assert any(row["path"] == "curriculum/thematic-groups.yaml"
               for row in manifest["entries"] if row["root"] == "core")


def test_a_restore_still_resolves_the_thematic_groups_its_modules_name(mini_repo, tmp_path):
    """The consequence, not just the omission: restore from inventory and validate.

    Thematic groups are explicit canonical metadata that nothing may infer, so a
    restore that dropped the registry leaves its modules pointing at nothing.
    """
    from learning_os.derive.validation import validate
    from learning_os.store.loader import load_repo

    _with_thematic_group(mini_repo)
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    errors = [str(issue) for issue in validate(load_repo(restore / "core"), online=False)
              if issue.severity == "E"]
    assert not [error for error in errors if "REF-THEMATIC-GROUP" in error]


def test_the_contract_covers_every_canonical_input_the_loader_reads(mini_repo):
    _with_thematic_group(mini_repo)
    assert undeclared_canonical_inputs(mini_repo) == []


def test_a_canonical_input_the_contract_omits_is_named(mini_repo):
    """The negative control. Without it the check above only proves it is quiet.

    The file stays on disk and the loader keeps reading it; only the declaration
    goes away — which is exactly the shape of the defect this issue was filed
    for.
    """
    _with_thematic_group(mini_repo)
    contract_path = mini_repo / "system/contracts/backup-roots.yaml"
    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    contract["roots"]["core"]["files"] = [
        value for value in contract["roots"]["core"]["files"]
        if value != "curriculum/thematic-groups.yaml"
    ]
    contract_path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    assert undeclared_canonical_inputs(mini_repo) == ["curriculum/thematic-groups.yaml"]


def test_backup_carries_handler_owned_goals_even_before_first_write(mini_repo, tmp_path):
    from learning_os.app.backup_manifest import undeclared_operational_writes

    goal = mini_repo / "operations/goal-ledger.yaml"
    assert not goal.exists()
    assert undeclared_operational_writes(mini_repo) == []
    contract_path = mini_repo / "system/contracts/backup-roots.yaml"
    contract = yaml.safe_load(contract_path.read_text())
    contract["roots"]["core"]["files"].remove("operations/goal-ledger.yaml")
    contract_path.write_text(yaml.safe_dump(contract))
    assert undeclared_operational_writes(mini_repo) == ["operations/goal-ledger.yaml"]
    contract["roots"]["core"]["files"].append("operations/goal-ledger.yaml")
    contract_path.write_text(yaml.safe_dump(contract))
    # Stored audit/decision bytes must survive the ordinary inventory exactly.
    goal.parent.mkdir(exist_ok=True)
    goal.write_bytes(b"schema_version: 1\nentries: {}\n")
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    row = next(row for row in manifest["entries"]
               if row["root"] == "core" and row["path"] == "operations/goal-ledger.yaml")
    assert row["sha256"] == "sha256:" + hashlib.sha256(goal.read_bytes()).hexdigest()


def test_quarantined_workspaces_stay_out_of_the_inventory(mini_repo, tmp_path):
    """Widening the allowlist to `curriculum` would fix #30 by breaking this."""
    sealed = mini_repo / "curriculum/quarantine/masters-planning/workspaces/workspace-sealed"
    sealed.mkdir(parents=True)
    (sealed / "CONTEXT.md").write_text("sealed", encoding="utf-8")
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    assert not [row for row in manifest["entries"] if "workspace-sealed" in row["path"]]


def test_populated_catalogue_leaves_normal_surfaces_byte_identical(mini_repo):
    """R9: step 6 must prove candidates never leak into ordinary use.

    With a populated catalogue present, the ordinary manifest's content, the
    loader inventory and validation are byte- and issue-identical to the
    catalogue's absence. The interface's search, workload and recommendations
    read only the atomic manifest, so identical content bytes there prove those
    surfaces too; the dashboard still opens only on an explicit gesture and
    declares every isolation flag false. Only the tree-attesting fingerprint
    in `_generated` moves, as it must — it attests every file, quarantine
    included.
    """
    from learning_os.app.admin.masters_planning import masters_planning_dashboard
    from learning_os.derive.masters_catalog import master_catalog_destination
    from learning_os.derive.projection import build_manifest
    from learning_os.derive.validation import validate
    from learning_os.store.loader import load_repo

    def snapshot():
        repo = load_repo(mini_repo)
        built = build_manifest(repo, "T1")
        manifest = json.dumps(
            {key: built[key] for key in built if key != "_generated"},
            sort_keys=True)
        inventory = {
            "sources": sorted(repo.sources),
            "modules": sorted(getattr(repo, "modules", {})),
            "notes": sorted(getattr(repo, "notes", {})),
        }
        issues = sorted(
            (issue.severity, issue.code, issue.message)
            for issue in validate(repo) if issue.severity == "E")
        return manifest, inventory, issues

    before = snapshot()
    assert before[2] == []
    catalog = _catalog()
    catalog["candidate_sources"][0]["url"] = "https://example.invalid/cs000/"
    catalog["candidate_sources"][0]["identifiers"] = {
        "lec-01": "https://example.invalid/cs000/lec01"}
    catalog["candidate_sources"][0]["child_titles"] = {"lec-01": "Lecture 1"}
    catalog["candidate_sources"][0]["possible_use"] = "Possibly the attention block."
    catalog["candidate_sources"][0]["type"] = "course"
    catalog["comparison_ids"] = []
    destination = master_catalog_destination(mini_repo)
    destination.parent.mkdir(parents=True, exist_ok=True)
    write_yaml(destination, validate_master_catalog(mini_repo, catalog))
    assert snapshot() == before
    with pytest.raises(MastersPlanningError, match="explicit access gesture"):
        masters_planning_dashboard(mini_repo, confirmed=False)
    opened = masters_planning_dashboard(mini_repo, confirmed=True)
    assert opened["catalog"]["candidate_sources"][0]["url"] == \
        "https://example.invalid/cs000/"
    assert all(value is False for value in opened["isolation"].values())


@pytest.mark.full_repo
def test_the_live_contract_covers_every_canonical_input(repo_root):
    """The check the synthetic fixtures cannot make: run it on the real tree.

    A fixture only reads the canonical inputs the fixture happens to contain, so
    the omission this issue is about was invisible to every synthetic test. This
    one names any file the live loader reads and the live contract does not
    cover — declare it, or record an exemption saying why it stays out.
    """
    assert undeclared_canonical_inputs(repo_root) == []


# --------------------------------------------------------------------- #31
#
# `materials/.flat/` is derived state no backup can carry: symlinks are never
# inventoried and `.flat` is excluded. Without it every id-shaped material://
# URI in an intact restore failed to resolve, and verification reported the
# canonical data as gone.


def _materials_with_alias(core: Path, materials: Path, *, slug: str, folder: str) -> str:
    """A materials tree shaped like the real one: subject taxonomy plus aliases.

    `folder` differs from `slug` on purpose. The live tree carries exactly one
    such link — `source-scalable-dataframe-systems-paper` points at
    `data-systems/architecture/scalable-dataframe-systems` — and it is the case
    that defeats rebuilding the layer by matching names instead of recording it.
    """
    physical = materials / "subject" / folder
    physical.mkdir(parents=True)
    (physical / "paper.pdf").write_bytes(b"pdf")
    flat = materials / ".flat"
    flat.mkdir(exist_ok=True)
    (flat / f"source-{slug}").symlink_to(Path("..") / "subject" / folder,
                                        target_is_directory=True)
    sources_file = core / "sources/sources.yaml"
    data = yaml.safe_load(sources_file.read_text(encoding="utf-8"))
    data["sources"].append({
        "id": f"source-{slug}", "title": "Aliased Paper", "type": "other",
        "material": f"material://source-{slug}/paper.pdf",
    })
    sources_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    (core / "records/materials-manifest.yaml").write_text(yaml.safe_dump({
        "schema_version": 1, "captured": "2026-09-06",
        "totals": {"files": 1, "bytes": 3},
        "files": {f"subject/{folder}/paper.pdf": {"size": 3, "sha256": "sha256:" + "0" * 64}},
    }), encoding="utf-8")
    return f"subject/{folder}/paper.pdf"


def _restored_materials_case(core, tmp_path, *, lose: str | None = None):
    ui = tmp_path / "ui"
    _ui_fixture(ui, core)
    materials = tmp_path / "materials"
    materials.mkdir()
    _materials_with_alias(core, materials, slug="aliased-paper", folder="aliased")
    manifest = build_backup_manifest(core, ui_root=ui, materials_root=materials)
    if lose is not None:
        # An inventory that never named the file, not a deletion from the
        # restore: deleting it would fail checksums and short-circuit.
        manifest = _manifest_without(manifest, "materials", lose)
    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (core, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    return manifest, restore


def test_the_alias_layer_is_never_inventoried(mini_repo, tmp_path):
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    _materials_with_alias(mini_repo, materials, slug="aliased-paper", folder="aliased")
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    assert not [row for row in manifest["entries"] if ".flat" in row["path"]]
    # It is recorded as data instead, which is what a restore rebuilds from.
    assert manifest["materials_aliases"] == {"source-aliased-paper": "subject/aliased"}


def test_a_restore_rebuilds_the_alias_layer_and_resolves_its_materials(mini_repo, tmp_path):
    manifest, restore = _restored_materials_case(mini_repo, tmp_path)
    assert not (restore / "materials/.flat").exists()
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    checks = {check["id"]: check for check in assured["checks"]}
    assert checks["materials-alias-layer"]["ok"], checks["materials-alias-layer"]["detail"]
    assert checks["materials-alias-layer"]["detail"]["rebuilt"] == 1
    link = restore / "materials/.flat/source-aliased-paper"
    assert link.is_symlink() and link.is_dir()
    assert not [error for error in checks["canonical-validation"]["detail"].get("errors", [])
                if "MATERIAL-MISSING" in error]


def test_a_material_absent_from_the_restore_still_fails_and_is_named(mini_repo, tmp_path):
    """The other half: derived state is rebuilt, real loss is still a failure."""
    manifest, restore = _restored_materials_case(
        mini_repo, tmp_path, lose="subject/aliased/paper.pdf")
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    checks = {check["id"]: check for check in assured["checks"]}
    assert not assured["ok"]
    alias = checks["materials-alias-layer"]
    assert not alias["ok"]
    assert alias["detail"]["absent_from_restore"] == ["subject/aliased"]


def test_verifying_the_same_restore_twice_gives_the_same_answer(mini_repo, tmp_path):
    """The rebuild writes into the restore, so it has to be repeatable."""
    manifest, restore = _restored_materials_case(mini_repo, tmp_path)
    roots = {"restored_core": restore / "core", "restored_ui": restore / "ui",
             "restored_materials": restore / "materials"}
    first = verify_restored_system(mini_repo, manifest, **roots)
    second = verify_restored_system(mini_repo, manifest, **roots)
    assert first["ok"] == second["ok"]
    for left, right in zip(first["checks"], second["checks"], strict=True):
        assert left["id"] == right["id"]
        assert left["ok"] == right["ok"], (left["id"], left["detail"], right["detail"])

def test_backup_provenance_is_recorded(mini_repo, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    subprocess.run(["git", "init"], cwd=mini_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=mini_repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=mini_repo, check=True)
    subprocess.run(["git", "add", "."], cwd=mini_repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=mini_repo, check=True)
    
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    
    subprocess.run(["git", "init"], cwd=ui, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=ui, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=ui, check=True)
    subprocess.run(["git", "add", "."], cwd=ui, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=ui, check=True)
    
    from learning_os.store.contracts.data_contract import load_contract
    version = load_contract(mini_repo / "system" / "contracts" / "data-contract.yaml").get("contract_version")
    
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    
    prov = manifest["provenance"]
    assert re.match(r"^[0-9a-f]{40}$", prov["core"]["commit"])
    assert isinstance(prov["core"]["dirty"], bool)
    assert not prov["core"]["dirty"]
    assert prov["data_contract_version"] == version


def test_backup_manifest_checkout_without_git_still_inventories(mini_repo, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    
    shutil.rmtree(mini_repo / ".git", ignore_errors=True)
    shutil.rmtree(ui / ".git", ignore_errors=True)
    
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    
    prov = manifest["provenance"]
    assert prov["core"] == {"commit": None, "dirty": None}


def test_backup_verify_older_data_judged_by_newer_code_is_refused(mini_repo, tmp_path):
    manifest, restore = _restored_materials_case(mini_repo, tmp_path)
    
    restored_core = restore / "core"
    contract_file = restored_core / "system" / "contracts" / "data-contract.yaml"
    content = contract_file.read_text()
    data = yaml.safe_load(content)
    old_version = data["contract_version"] - 1
    content = content.replace(f"contract_version: {data["contract_version"]}", f"contract_version: {old_version}")
    contract_file.write_text(content)
    
    new_sha = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
    new_size = len(content.encode())
    
    for row in manifest["entries"]:
        if row["path"] == "system/contracts/data-contract.yaml" and row["root"] == "core":
            row["sha256"] = new_sha
            row["size"] = new_size
            
    manifest["aggregate_sha256"] = "sha256:" + hashlib.sha256(
        json.dumps(manifest["entries"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    
    manifest["provenance"]["data_contract_version"] = old_version
    
    roots = {"restored_core": restored_core, "restored_ui": restore / "ui", "restored_materials": restore / "materials"}
    result = verify_restored_system(mini_repo, manifest, **roots)
    
    assert not result["ok"]
    check = next(c for c in result["checks"] if c["id"] == "restore-provenance")
    assert not check["ok"]
    assert str(old_version) in check["detail"]["error"]
    assert str(data["contract_version"]) in check["detail"]["error"]


def test_backup_verify_manifest_without_provenance_is_not_a_failure(mini_repo, tmp_path):
    manifest, restore = _restored_materials_case(mini_repo, tmp_path)
    del manifest["provenance"]
    
    roots = {"restored_core": restore / "core", "restored_ui": restore / "ui", "restored_materials": restore / "materials"}
    result = verify_restored_system(mini_repo, manifest, **roots)
    
    check = next(c for c in result["checks"] if c["id"] == "restore-provenance")
    assert check["ok"]
    assert "note" in check["detail"]
    assert "predates provenance capture" in check["detail"]["note"]
    # The pairing is unverifiable, but the format comparison needs only the
    # restored tree and the running code, so it must still have happened.
    assert check["detail"]["restored_version"] is not None
    assert check["detail"]["running_version"] is not None


def test_backup_verify_inventory_and_data_must_agree(mini_repo, tmp_path):
    manifest, restore = _restored_materials_case(mini_repo, tmp_path)
    manifest["provenance"]["data_contract_version"] += 99
    
    roots = {"restored_core": restore / "core", "restored_ui": restore / "ui", "restored_materials": restore / "materials"}
    result = verify_restored_system(mini_repo, manifest, **roots)
    
    assert not result["ok"]
    check = next(c for c in result["checks"] if c["id"] == "restore-provenance")
    assert not check["ok"]
    assert "manifest recorded data_contract_version" in check["detail"]["error"]
    assert str(manifest["provenance"]["data_contract_version"]) in check["detail"]["error"]


def test_backup_provenance_never_calls_a_checkout_clean_it_could_not_read(
    mini_repo, tmp_path, monkeypatch
):
    """`git status` failing is not evidence of a clean tree.

    rev-parse can succeed while status does not — a locked index, or a timeout
    on a large tree, since status is much the slower of the two. Recording
    `dirty: false` there would put a claim in the inventory that nothing
    established.
    """
    from learning_os.app import backup_manifest as module

    real_run = subprocess.run

    def status_fails(argv, **kwargs):
        if isinstance(argv, list) and "status" in argv:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="index locked")
        return real_run(argv, **kwargs)

    subprocess.run(["git", "init"], cwd=mini_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=mini_repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=mini_repo, check=True)
    subprocess.run(["git", "add", "."], cwd=mini_repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=mini_repo, check=True)

    monkeypatch.setattr(module.subprocess, "run", status_fails)
    provenance = module._git_provenance(mini_repo)

    assert provenance["commit"] is not None, "the commit was readable and must be recorded"
    assert provenance["dirty"] is None, "an unreadable status is unknown, not clean"


# ---------------------------------------------------------------------------
# Backup inventory stable-source check: an external writer the Core lock
# cannot serialize must not yield a manifest combining two source states.
# ---------------------------------------------------------------------------


def _replace_same_size(path: Path, payload: bytes) -> None:
    assert len(payload) == path.stat().st_size
    tmp = path.with_name(f".{path.name}.new")
    tmp.write_bytes(payload)
    os.replace(tmp, path)


def _moving_materials(mini_repo: Path, tmp_path: Path) -> dict[str, Path]:
    roots = _backup_cli_fixture(mini_repo, tmp_path)
    materials = roots["materials"]
    (materials / "source-demo/alpha.pdf").write_bytes(b"AAAA")
    (materials / "source-demo/beta.pdf").write_bytes(b"BBBB")
    return roots


def test_backup_refuses_beta_then_alpha_same_size_replacement(
    mini_repo, tmp_path, monkeypatch
):
    """Hashed beta, then atomically replace beta and alpha: no success."""
    import learning_os.app.backup_manifest as backup_module

    roots = _moving_materials(mini_repo, tmp_path)
    materials = roots["materials"]
    real_hash = backup_module._sha256_file
    moved: list[bool] = []

    def hash_then_move(path: Path) -> str:
        digest = real_hash(path)
        if path.name == "beta.pdf" and not moved:
            moved.append(True)
            _replace_same_size(materials / "source-demo/beta.pdf", b"CCCC")
            _replace_same_size(materials / "source-demo/alpha.pdf", b"DDDD")
        return digest

    monkeypatch.setattr(backup_module, "_sha256_file", hash_then_move)
    with pytest.raises(BackupManifestError, match="changed during inventory"):
        build_backup_manifest(
            mini_repo, ui_root=roots["ui"], materials_root=materials)
    assert moved, "the move must land inside the inventory window"


def test_backup_refuses_added_and_removed_admitted_paths(
    mini_repo, tmp_path, monkeypatch
):
    import learning_os.app.backup_manifest as backup_module

    for mode in ("added", "removed"):
        roots = _moving_materials(mini_repo, tmp_path / mode)
        materials = roots["materials"]
        real_hash = backup_module._sha256_file
        moved: list[bool] = []

        def hash_then_move(path: Path, _mode=mode, _materials=materials, _hash=real_hash, _moved=moved) -> str:
            digest = _hash(path)
            if path.name == "beta.pdf" and not _moved:
                _moved.append(True)
                if _mode == "added":
                    (_materials / "source-demo/gamma.pdf").write_bytes(b"GGGG")
                else:
                    (_materials / "source-demo/alpha.pdf").unlink()
            return digest

        monkeypatch.setattr(backup_module, "_sha256_file", hash_then_move)
        with pytest.raises(BackupManifestError, match="changed during inventory"):
            build_backup_manifest(
                mini_repo, ui_root=roots["ui"], materials_root=materials)
        monkeypatch.undo()


def test_backup_refuses_a_moved_shipped_ui_asset(mini_repo, tmp_path, monkeypatch):
    """UI shipping assets sit outside the Core lock too (Step 3.4 reproduced)."""
    import learning_os.app.backup_manifest as backup_module

    roots = _backup_cli_fixture(mini_repo, tmp_path)
    ui = roots["ui"]
    real_hash = backup_module._sha256_file
    moved: list[bool] = []

    def hash_then_move(path: Path) -> str:
        digest = real_hash(path)
        if path.name == "build-info.json" and path.parent.name == "plugin" and not moved:
            # Last shipped asset in declaration order: styles.css is already
            # hashed and stat-pinned by the time this move lands.
            moved.append(True)
            _replace_same_size(ui / "plugin/styles.css", b"/* x */\n")
        return digest

    monkeypatch.setattr(backup_module, "_sha256_file", hash_then_move)
    with pytest.raises(BackupManifestError, match="changed during inventory"):
        build_backup_manifest(
            mini_repo, ui_root=ui, materials_root=roots["materials"])
    assert moved


def test_backup_stable_inventory_hashes_each_file_once(mini_repo, tmp_path, monkeypatch):
    """The stable case pays one hash per file: verification re-stats only."""
    import learning_os.app.backup_manifest as backup_module

    roots = _backup_cli_fixture(mini_repo, tmp_path)
    real_hash = backup_module._sha256_file
    hashed: list[str] = []

    def counting(path: Path) -> str:
        hashed.append(str(path))
        return real_hash(path)

    monkeypatch.setattr(backup_module, "_sha256_file", counting)
    manifest = build_backup_manifest(
        mini_repo, ui_root=roots["ui"], materials_root=roots["materials"])
    assert len(hashed) == len(manifest["entries"])
    assert len(set(hashed)) == len(hashed)


def test_backup_refuses_a_file_replaced_between_hash_and_identity(
    mini_repo, tmp_path, monkeypatch
):
    """The swap lands after the digest is computed but before identity
    is recorded: old digest must never pair with the new identity."""
    import learning_os.app.backup_manifest as backup_module

    roots = _moving_materials(mini_repo, tmp_path)
    materials = roots["materials"]
    real_hash = backup_module._sha256_file
    moved: list[bool] = []

    def hash_then_replace_self(path: Path) -> str:
        digest = real_hash(path)
        if path.name == "beta.pdf" and not moved:
            moved.append(True)
            _replace_same_size(materials / "source-demo/beta.pdf", b"CCCC")
        return digest

    monkeypatch.setattr(backup_module, "_sha256_file", hash_then_replace_self)
    with pytest.raises(BackupManifestError, match="changed during inventory"):
        build_backup_manifest(
            mini_repo, ui_root=roots["ui"], materials_root=materials)
    assert moved


def test_backup_refuses_a_shipped_asset_replaced_between_hash_and_identity(
    mini_repo, tmp_path, monkeypatch
):
    import learning_os.app.backup_manifest as backup_module

    roots = _backup_cli_fixture(mini_repo, tmp_path)
    ui = roots["ui"]
    real_hash = backup_module._sha256_file
    moved: list[bool] = []

    def hash_then_replace_self(path: Path) -> str:
        digest = real_hash(path)
        if path.name == "styles.css" and path.parent.name == "plugin" and not moved:
            moved.append(True)
            _replace_same_size(ui / "plugin/styles.css", b"/* x */\n")
        return digest

    monkeypatch.setattr(backup_module, "_sha256_file", hash_then_replace_self)
    with pytest.raises(BackupManifestError, match="changed during inventory"):
        build_backup_manifest(
            mini_repo, ui_root=ui, materials_root=roots["materials"])
    assert moved


def test_backup_refuses_a_ui_file_replaced_while_materials_are_hashed(
    mini_repo, tmp_path, monkeypatch
):
    """Cross-root window: UI is inventoried before materials, so only
    the final all-roots recheck can catch a UI file replaced while
    materials are still being hashed."""
    import learning_os.app.backup_manifest as backup_module

    roots = _moving_materials(mini_repo, tmp_path)
    ui = roots["ui"]
    real_hash = backup_module._sha256_file
    moved: list[bool] = []

    def hash_then_move_ui(path: Path) -> str:
        digest = real_hash(path)
        if path.name == "beta.pdf" and not moved:
            moved.append(True)
            _replace_same_size(ui / "plugin/styles.css", b"/* x */\n")
        return digest

    monkeypatch.setattr(backup_module, "_sha256_file", hash_then_move_ui)
    with pytest.raises(BackupManifestError, match="changed during inventory"):
        build_backup_manifest(
            mini_repo, ui_root=ui, materials_root=roots["materials"])
    assert moved


@pytest.mark.parametrize("kind", ["file", "dir-symlink", "broken-symlink"])
def test_backup_manifest_refuses_non_directory_materials_flat(mini_repo, tmp_path, kind):
    """H-2: materials/.flat must be a real directory when present."""
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    flat = materials / ".flat"
    if kind == "file":
        flat.write_text("not a directory", encoding="utf-8")
    elif kind == "dir-symlink":
        flat.symlink_to(outside, target_is_directory=True)
    else:
        flat.symlink_to(outside / "missing", target_is_directory=True)

    with pytest.raises(BackupManifestError, match=r"\.flat|alias"):
        build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)


@pytest.mark.parametrize(("raw_bytes", "reason"), [
    (b'{"API-Key":"synthetic"}', "credential-bearing"),
    (b'{"uiDrafts":{"nested":[{"bearer_token":"synthetic"}]}}', "credential-bearing"),
    (json.dumps({"gatewayRecoveryArchive": [{"envelope_json": json.dumps({
        "payload": {"items": [{"clientSecret": "synthetic"}]},
    })}]}).encode("utf-8"), "credential-bearing"),
    (b'{"uiDrafts":{"count":NaN}}', "malformed"),
    (b'{"uiDrafts":{"count":Infinity}}', "malformed"),
    (b'{"uiDrafts":{}}{}', "malformed"),
    (b'\xff\xfe{"uiDrafts":{}}', "malformed"),
    (b'{"gatewayRecovery":{"envelope_json":"{\\"x\\":1,\\"x\\":2}"}}', "malformed"),
    (("{" + '"a":' * 1500 + "1" + "}" * 1500).encode("utf-8"), "malformed"),
])
def test_backup_refuses_adversarial_plugin_state_variants(mini_repo, tmp_path, raw_bytes, reason):
    """R07: separator/case variants, archive envelopes, NaN, invalid UTF-8, deep nesting."""
    roots = _backup_cli_fixture(mini_repo, tmp_path)
    state_path = mini_repo / ".obsidian/plugins/learningos-ui/data.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_bytes(raw_bytes)
    with pytest.raises(BackupManifestError, match=reason):
        build_backup_manifest(mini_repo, ui_root=roots["ui"], materials_root=roots["materials"])


def test_backup_allows_benign_domain_keys_and_secret_prose(mini_repo, tmp_path):
    """R07: benign domain tokens and draft prose words must not false-positive."""
    roots = _backup_cli_fixture(mini_repo, tmp_path)
    state_path = mini_repo / ".obsidian/plugins/learningos-ui/data.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "uiDrafts": {
            "inbox": {"title": "Note about apiKey in HTTP", "text": "bearer_token tutorial prose"},
            "doneWhen": {"unit-tokenization": {"criterion-1-key": True}},
        },
        "primaryKey": "ok",
    }
    state_path.write_text(json.dumps(payload), encoding="utf-8")
    manifest = build_backup_manifest(mini_repo, ui_root=roots["ui"], materials_root=roots["materials"])
    assert manifest["plugin_state"]["present"] is True
    assert ("core", ".obsidian/plugins/learningos-ui/data.json") in {
        (row["root"], row["path"]) for row in manifest["entries"]
    }


@pytest.mark.parametrize(("setup_kind", "expected_reason"), [
    ("absent", "operator-skipped"),
    ("clean", "operator-skipped"),
    ("credential", "operator-skipped-credential-bearing"),
    ("malformed", "operator-skipped-malformed"),
    ("symlink", "operator-skipped-malformed"),
])
def test_backup_manifest_skip_plugin_state_produces_verifiable_degraded_backup(
    mini_repo, tmp_path, setup_kind, expected_reason
):
    """R07: --skip-plugin-state explicitly excludes plugin state across core+materials+ui+reading-memory."""
    from learning_os.store.materials.reading_cards import store_root

    roots = _backup_cli_fixture(mini_repo, tmp_path)
    rm_root = store_root(mini_repo)
    (rm_root / "cards").mkdir(parents=True, exist_ok=True)
    (rm_root / "cards/card-1.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    state_path = mini_repo / ".obsidian/plugins/learningos-ui/data.json"
    try:
        if setup_kind == "clean":
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({"uiDrafts": {"inbox": {"title": "ok"}}}), encoding="utf-8")
        elif setup_kind == "credential":
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text('{"apiKey":"SYNTHETIC_SECRET_VALUE_999"}', encoding="utf-8")
        elif setup_kind == "malformed":
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text('{"uiDrafts":', encoding="utf-8")
        elif setup_kind == "symlink":
            state_path.parent.mkdir(parents=True, exist_ok=True)
            outside = tmp_path / "outside.json"
            outside.write_text('{"uiDrafts":{}}', encoding="utf-8")
            state_path.symlink_to(outside)

        manifest_out = tmp_path / "degraded-manifest.json"
        cli = run_los(
            mini_repo, "backup-manifest",
            "--ui-root", str(roots["ui"]),
            "--materials-root", str(roots["materials"]),
            "--skip-plugin-state",
            "--out", str(manifest_out),
        )
        assert cli.returncode == 0, cli.stderr
        assert "SYNTHETIC_SECRET_VALUE_999" not in cli.stdout
        summary = json.loads(cli.stdout)
        assert summary["ok"] is True
        assert summary["plugin_state"] == {
            "path": ".obsidian/plugins/learningos-ui/data.json",
            "declared": True,
            "present": False,
            "coverage": "excluded-by-operator",
            "reason": expected_reason,
        }

        manifest = json.loads(manifest_out.read_text(encoding="utf-8"))
        assert "SYNTHETIC_SECRET_VALUE_999" not in manifest_out.read_text(encoding="utf-8")
        assert manifest["plugin_state"] == summary["plugin_state"]
        assert set(manifest["roots"]) == {"core", "materials", "reading-memory", "ui"}
        assert ("core", ".obsidian/plugins/learningos-ui/data.json") not in {
            (row["root"], row["path"]) for row in manifest["entries"]
        }

        restore = tmp_path / "restore"
        _restore_from_inventory(manifest, {
            "core": (mini_repo, restore / "core"),
            "ui": (roots["ui"], restore / "ui"),
            "materials": (roots["materials"], restore / "materials"),
            "reading-memory": (rm_root, store_root(restore / "core")),
        })
        assured = verify_restored_system(
            mini_repo, manifest, restored_core=restore / "core",
            restored_ui=restore / "ui", restored_materials=restore / "materials",
        )
        assert assured["ok"], assured["checks"]
        cov = {c["id"]: c for c in assured["checks"]}["plugin-state-coverage"]
        assert cov["ok"] is True
        assert cov["detail"]["state"] == "excluded-by-operator"
        assert cov["detail"]["reason"] == expected_reason
        assert cov["detail"]["degraded"] is True

        # Tamper 1: planting data.json in restored tree fails both verifiers.
        sneaked = restore / "core/.obsidian/plugins/learningos-ui/data.json"
        sneaked.parent.mkdir(parents=True, exist_ok=True)
        sneaked.write_text('{"uiDrafts":{}}', encoding="utf-8")
        sneaked_checksum = verify_backup_manifest(
            mini_repo, manifest, restored_core=restore / "core",
            restored_ui=restore / "ui", restored_materials=restore / "materials",
        )
        assert not sneaked_checksum["ok"]
        assert any(
            i["issue"] == "unaccounted" and i["path"] == ".obsidian/plugins/learningos-ui/data.json"
            for i in sneaked_checksum["issues"]
        )
        sneaked_full = verify_restored_system(
            mini_repo, manifest, restored_core=restore / "core",
            restored_ui=restore / "ui", restored_materials=restore / "materials",
        )
        assert not sneaked_full["ok"]
        from learning_os.app.backup_manifest import _plugin_state_coverage
        sneaked_cov = _plugin_state_coverage(manifest, restore / "core")
        assert not sneaked_cov["ok"] and sneaked_cov["detail"]["state"] == "present-while-excluded"

        # Tamper 2: planting a symlinked data.json fails both checksums (symlink traversal) and coverage.
        sneaked.unlink()
        sneaked.symlink_to(tmp_path / "target.json")
        with pytest.raises(BackupManifestError, match="traverses a symlink"):
            verify_backup_manifest(
                mini_repo, manifest, restored_core=restore / "core",
                restored_ui=restore / "ui", restored_materials=restore / "materials",
            )
        symlink_cov = _plugin_state_coverage(manifest, restore / "core")
        assert not symlink_cov["ok"] and symlink_cov["detail"]["state"] == "present-while-excluded"

        # Tamper 2b: planting a directory at data.json still fails checksums and coverage.
        sneaked.unlink()
        sneaked.mkdir()
        dir_check = verify_backup_manifest(
            mini_repo, manifest, restored_core=restore / "core",
            restored_ui=restore / "ui", restored_materials=restore / "materials",
        )
        assert not dir_check["ok"]
        assert any(i["issue"] == "excluded-plugin-state-present" for i in dir_check["issues"])
        dir_cov = _plugin_state_coverage(manifest, restore / "core")
        assert not dir_cov["ok"] and dir_cov["detail"]["state"] == "present-while-excluded"
        sneaked.rmdir()

        # Tamper 3: claiming excluded-by-operator while keeping data.json in entries fails both.
        listed_tamper = {
            **manifest,
            "entries": [*manifest["entries"], {
                "root": "core",
                "path": ".obsidian/plugins/learningos-ui/data.json",
                "size": 2,
                "sha256": "sha256:" + hashlib.sha256(b"{}").hexdigest(),
            }],
        }
        listed_tamper["aggregate_sha256"] = "sha256:" + hashlib.sha256(json.dumps(
            listed_tamper["entries"], ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        assert any(
            i["issue"] == "excluded-plugin-state-listed"
            for i in verify_backup_manifest(
                mini_repo, listed_tamper, restored_core=restore / "core",
                restored_ui=restore / "ui", restored_materials=restore / "materials",
            )["issues"]
        )
        listed_cov = _plugin_state_coverage(listed_tamper, restore / "core")
        assert not listed_cov["ok"] and listed_cov["detail"]["state"] == "declaration-inventory-mismatch"
    finally:
        shutil.rmtree(rm_root, ignore_errors=True)


def test_skip_plugin_state_classification_uses_typed_exception_not_message_text(mini_repo, monkeypatch):
    """C01: _classify_skipped_plugin_state classifies by exception type, never prose."""
    import learning_os.app.backup_manifest as bm

    state_path = mini_repo / bm.PLUGIN_STATE_PATH
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text('{"uiDrafts":{}}', encoding="utf-8")

    # (a) Typed CredentialBearingPluginStateError with arbitrary non-matching wording.
    def _raise_typed(_raw: bytes) -> None:
        raise CredentialBearingPluginStateError("nonmatching diagnostic wording")

    monkeypatch.setattr(bm, "_validate_plugin_state_bytes", _raise_typed)
    assert bm._classify_skipped_plugin_state(mini_repo) == "operator-skipped-credential-bearing"

    # (b) Base BackupManifestError whose message happens to say "credential-bearing" stays malformed.
    def _raise_prose(_raw: bytes) -> None:
        raise BackupManifestError("contains credential-bearing text only")

    monkeypatch.setattr(bm, "_validate_plugin_state_bytes", _raise_prose)
    assert bm._classify_skipped_plugin_state(mini_repo) == "operator-skipped-malformed"


def test_backup_manifest_inventories_atlas_recovery_state_b01(mini_repo, tmp_path):
    """B01: Core backup inventory & restore verify active Atlas journals, evidence, and archives."""
    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()

    board_rel = "boards/atlas/module/module-demo.canvas"
    sidecar_rel = "boards/atlas/.state/module/module-demo.json"
    journal_rel = "boards/atlas/.state/module/module-demo.settlement.json"
    evidence_digest = "a" * 64
    evidence_rel = f"boards/atlas/.state/module/module-demo.evidence-{evidence_digest}.json"
    for rel, body in [
        (board_rel, '{"nodes":[],"edges":[]}\n'),
        (sidecar_rel, '{"schema_version":1,"template_sha256":"' + "b" * 64 + '","managed_ids":[]}\n'),
        (journal_rel, '{"schema_version":1,"phase":"prepared","settlement_id":"' + evidence_digest + '"}\n'),
        (evidence_rel, '{"schema_version":1,"kind":"atlas-settlement-evidence"}\n'),
    ]:
        p = mini_repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")

    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    core_paths = {row["path"] for row in manifest["entries"] if row["root"] == "core"}
    assert {board_rel, sidecar_rel, journal_rel, evidence_rel}.issubset(core_paths)

    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    assert assured["ok"], assured["checks"]

    # Tampering restored settlement journal or evidence fails verification immediately.
    (restore / "core" / journal_rel).write_text('{"corrupt":true}\n', encoding="utf-8")
    tampered = verify_backup_manifest(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    assert not tampered["ok"]


@pytest.mark.paired
def test_restored_active_atlas_settlement_discovered_by_ui_paired(mini_repo, tmp_path, repo_root):
    """B01+B02: Backup/restore preserves active Atlas .settlement.json + .evidence and UI discovers recovery."""
    ui_root_env = os.environ.get("LOS_PAIRED_UI_ROOT")
    ui_root = Path(ui_root_env).resolve() if ui_root_env else (repo_root.parent / "obsidian-ui").resolve()
    loader_js = ui_root / "tests/source-module-loader.js"
    if not loader_js.is_file():
        if os.environ.get("CI"):
            pytest.fail("CI requires sibling obsidian-ui checkout for B01/B02 paired test")
        pytest.skip("paired obsidian-ui checkout unavailable")

    ui = tmp_path / "ui"
    _ui_fixture(ui, mini_repo)
    materials = tmp_path / "materials"
    materials.mkdir()

    # Step 1: Drive real UI AtlasBoardVault + BoardController on `mini_repo` to publish an active
    # `'prepared'` settlement journal + immutable `.evidence-<sha256>.json` + interrupt at the
    # durable ownership boundary before any promotion bytes are published.
    setup_script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const uiRoot = process.argv[1];
const vaultRoot = process.argv[2];
const { createSourceModuleLoader } = require(path.join(uiRoot, 'tests/source-module-loader.js'));
const load = createSourceModuleLoader(uiRoot, { obsidian: { Notice: class Notice {} } });
const { AtlasBoardVault } = load('src/infrastructure/atlas-board-vault.ts');
const { BoardController, sidecarPath, settlementJournalPath } = load('src/features/atlas/board-controller.ts');
const { serializeBoard, sidecarFor, extractTemplateGeometry } = load('src/features/atlas/board-merge.ts');

function diskApp(rootDir) {
  const disk = (rel) => path.join(rootDir, rel);
  const tfile = (rel) => ({ path: rel, extension: rel.split('.').pop() });
  const hidden = (rel) => rel.split('/').some((s) => s.startsWith('.'));
  return {
    vault: {
      getAbstractFileByPath: (rel) => {
        if (hidden(rel) || !fs.existsSync(disk(rel))) return null;
        return fs.statSync(disk(rel)).isDirectory() ? { path: rel, children: [] } : tfile(rel);
      },
      read: async (f) => fs.readFileSync(disk(f.path), 'utf8'),
      create: async (rel, txt) => {
        fs.mkdirSync(path.dirname(disk(rel)), { recursive: true });
        fs.writeFileSync(disk(rel), txt, 'utf8');
        return hidden(rel) ? null : tfile(rel);
      },
      createFolder: async (rel) => fs.mkdirSync(disk(rel), { recursive: true }),
      process: async (f, fn) => {
        const next = fn(fs.readFileSync(disk(f.path), 'utf8'));
        fs.writeFileSync(disk(f.path), next, 'utf8');
        return next;
      },
      adapter: {
        getBasePath: () => rootDir,
        exists: async (rel) => fs.existsSync(disk(rel)),
        read: async (rel) => fs.readFileSync(disk(rel), 'utf8'),
        write: async (rel, txt) => {
          fs.mkdirSync(path.dirname(disk(rel)), { recursive: true });
          fs.writeFileSync(disk(rel), txt, 'utf8');
        },
        mkdir: async (rel) => fs.mkdirSync(disk(rel), { recursive: true }),
        process: async (rel, fn) => {
          const next = fn(fs.readFileSync(disk(rel), 'utf8'));
          fs.writeFileSync(disk(rel), next, 'utf8');
          return next;
        },
      },
    },
    workspace: { iterateAllLeaves: () => {}, revealLeaf: async () => {}, getLeaf: () => ({ openFile: async () => {} }) },
  };
}

(async () => {
  const t1 = { nodes: [{ id: 'los-concept-a', type: 'text', text: '**A**', x: 0, y: 0, width: 320, height: 160 }], edges: [] };
  const t2 = { nodes: [
    { id: 'los-concept-a', type: 'text', text: '**A**', x: 0, y: 0, width: 320, height: 160 },
    { id: 'los-concept-b', type: 'text', text: '**B**', x: 400, y: 0, width: 320, height: 160 },
  ], edges: [] };
  const t1Text = serializeBoard(t1);
  const t2Text = serializeBoard(t2);
  const sha = (s) => crypto.createHash('sha256').update(s).digest('hex');
  const entry = {
    kind: 'module', id: 'module-b02', sha256: sha(t2Text),
    template_path: 'generated/atlas/templates/module/module-b02.canvas',
    working_path: 'boards/atlas/module/module-b02.canvas',
  };
  fs.mkdirSync(path.dirname(path.join(vaultRoot, entry.template_path)), { recursive: true });
  fs.mkdirSync(path.dirname(path.join(vaultRoot, entry.working_path)), { recursive: true });
  fs.writeFileSync(path.join(vaultRoot, entry.template_path), t2Text, 'utf8');
  fs.writeFileSync(path.join(vaultRoot, entry.working_path), t2Text, 'utf8');
  const pendingSidecar = sidecarFor(sha(t1Text), ['los-concept-a'], extractTemplateGeometry(t1), {
    before_working_sha256: sha(t1Text),
    after_working_sha256: sha(t2Text),
    target_template_sha256: entry.sha256,
    after_managed_ids: ['los-concept-a', 'los-concept-b'],
    after_template_geometry: extractTemplateGeometry(t2),
  });
  const scPath = sidecarPath(entry);
  const journalPath = settlementJournalPath(entry);
  const pendingText = JSON.stringify(pendingSidecar) + '\\n';
  fs.mkdirSync(path.dirname(path.join(vaultRoot, scPath)), { recursive: true });
  fs.writeFileSync(path.join(vaultRoot, scPath), pendingText, 'utf8');

  // P2.1: inject the interruption at the actual durable ownership boundary
  // (AtlasBoardVault.replaceOwnershipSidecar). The prepared journal and immutable
  // evidence must already be published; no promotion bytes may reach disk.
  class InterruptingOwnershipVault extends AtlasBoardVault {
    constructor(app) {
      super(app);
      this.interrupted = false;
    }
    async replaceOwnershipSidecar(targetPath, expectedText, nextText) {
      assert.equal(targetPath, scPath, 'injection must target this board ownership sidecar');
      const journal = JSON.parse(fs.readFileSync(path.join(vaultRoot, journalPath), 'utf8'));
      assert.equal(journal.phase, 'prepared', 'prepared journal must be published before the interruption');
      assert.equal(journal.sidecar_path, scPath);
      const evidenceFile = path.join(vaultRoot, journal.evidence_path);
      assert.equal(fs.existsSync(evidenceFile), true, 'immutable evidence must exist before the interruption');
      const evidence = JSON.parse(fs.readFileSync(evidenceFile, 'utf8'));
      assert.equal(evidence.schema_version, 1);
      assert.equal(evidence.kind, 'atlas-settlement-evidence');
      assert.equal(expectedText, pendingText, 'the expected prior bytes must be the pending ownership record');
      const onDisk = fs.readFileSync(path.join(vaultRoot, targetPath), 'utf8');
      assert.equal(onDisk, pendingText);
      assert.notEqual(JSON.parse(onDisk).pending_refresh, undefined, 'pending refresh must still be unresolved');
      assert.equal(sha(onDisk), journal.expected_sidecar_sha256);
      const intended = JSON.parse(nextText);
      assert.equal(intended.pending_refresh, undefined, 'promotion must clear the pending refresh');
      assert.deepEqual(intended.managed_ids, ['los-concept-a', 'los-concept-b']);
      assert.equal(sha(nextText), journal.settled_sidecar_sha256, 'intended promotion must match the journal transition');
      this.interrupted = true;
      throw new Error('simulated interruption before ownership sidecar promotion');
    }
  }

  const vaultPort = new InterruptingOwnershipVault(diskApp(vaultRoot));
  const controller = new BoardController(vaultPort);
  let threw = false;
  try { await controller.openBoard(entry, null); } catch { threw = true; }
  assert.equal(threw, true);
  assert.equal(vaultPort.interrupted, true, 'the ownership interruption point must actually be reached');
  const journalAfter = JSON.parse(fs.readFileSync(path.join(vaultRoot, journalPath), 'utf8'));
  assert.equal(journalAfter.phase, 'prepared');
  assert.equal(fs.existsSync(path.join(vaultRoot, journalAfter.evidence_path)), true);
  assert.equal(fs.readFileSync(path.join(vaultRoot, scPath), 'utf8'), pendingText, 'pre-publication interruption must leave pending ownership untouched');
  console.log(JSON.stringify({ entry, journalPath, evidencePath: journalAfter.evidence_path, interrupted: vaultPort.interrupted }));
})().catch((e) => { console.error(e); process.exit(1); });
"""

    res = subprocess.run(
        ["node", "-e", setup_script, str(ui_root), str(mini_repo)],
        check=True, capture_output=True, text=True, timeout=60,
    )
    info = json.loads(res.stdout.strip().splitlines()[-1])
    assert info["interrupted"] is True, "the durable ownership interruption must be exercised"

    # Step 2: Inventory and restore through Core backup_manifest (B01)
    manifest = build_backup_manifest(mini_repo, ui_root=ui, materials_root=materials)
    core_paths = {row["path"] for row in manifest["entries"] if row["root"] == "core"}
    assert info["journalPath"] in core_paths
    assert info["evidencePath"] in core_paths

    restore = tmp_path / "restore"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restore / "core"),
        "ui": (ui, restore / "ui"),
        "materials": (materials, restore / "materials"),
    })
    assured = verify_restored_system(
        mini_repo, manifest, restored_core=restore / "core",
        restored_ui=restore / "ui", restored_materials=restore / "materials",
    )
    assert assured["ok"], assured["checks"]

    # Step 3: Boot fresh UI controller on RESTORED vault and verify active journal discovery & recovery (B02)
    verify_script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const uiRoot = process.argv[1];
const restoredCore = process.argv[2];
const info = JSON.parse(process.argv[3]);
const { createSourceModuleLoader } = require(path.join(uiRoot, 'tests/source-module-loader.js'));
const load = createSourceModuleLoader(uiRoot, { obsidian: { Notice: class Notice {} } });
const { AtlasBoardVault } = load('src/infrastructure/atlas-board-vault.ts');
const { BoardController, sidecarPath } = load('src/features/atlas/board-controller.ts');

const disk = (rel) => path.join(restoredCore, rel);
const tfile = (rel) => ({ path: rel, extension: rel.split('.').pop() });
const hidden = (rel) => rel.split('/').some((s) => s.startsWith('.'));
const app = {
  vault: {
    getAbstractFileByPath: (rel) => (hidden(rel) || !fs.existsSync(disk(rel)) ? null : tfile(rel)),
    read: async (f) => fs.readFileSync(disk(f.path), 'utf8'),
    create: async () => {},
    createFolder: async () => {},
    process: async () => false,
    adapter: {
      getBasePath: () => restoredCore,
      exists: async (rel) => fs.existsSync(disk(rel)),
      read: async (rel) => fs.readFileSync(disk(rel), 'utf8'),
      write: async (rel, txt) => fs.writeFileSync(disk(rel), txt, 'utf8'),
      mkdir: async (rel) => fs.mkdirSync(disk(rel), { recursive: true }),
      process: async (rel, fn) => {
        const next = fn(fs.readFileSync(disk(rel), 'utf8'));
        fs.writeFileSync(disk(rel), next, 'utf8');
        return next;
      },
    },
  },
  workspace: { iterateAllLeaves: () => {}, revealLeaf: async () => {}, getLeaf: () => ({ openFile: async () => {} }) },
};

(async () => {
  const controller = new BoardController(new AtlasBoardVault(app));
  const insp = await controller.inspectBoardRecovery(info.entry);
  assert.equal(insp.kind, 'needs-recovery');
  assert.equal(insp.action, 'complete-prepared');
  const refusedPreview = await controller.previewRefresh(info.entry);
  assert.equal(refusedPreview.ok, false);
  assert.equal(refusedPreview.reasonCode, 'active-settlement-journal');
  const opened = await controller.openBoard(info.entry, null);
  assert.equal(opened.ok, true);
  assert.equal(opened.action, 'opened');
  const jAfter = JSON.parse(fs.readFileSync(disk(info.journalPath), 'utf8'));
  assert.equal(jAfter.phase, 'verified');
  const scAfter = JSON.parse(fs.readFileSync(disk(sidecarPath(info.entry)), 'utf8'));
  assert.equal(scAfter.pending_refresh, undefined);
  assert.deepEqual(scAfter.managed_ids, ['los-concept-a', 'los-concept-b']);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    subprocess.run(
        ["node", "-e", verify_script, str(ui_root), str(restore / "core"), json.dumps(info)],
        check=True, capture_output=True, text=True, timeout=60,
    )


@pytest.mark.paired
def test_core_boards_pass_production_ui_merge_and_grammar_paired(mini_repo, repo_root):
    """C02.4: Core-generated Atlas boards pass production UI parseBoards, grammar, and self-merge."""
    from repo_builders import add_curriculum

    from learning_os.derive.projection.atlas_boards import build_atlas_boards
    from learning_os.domain.snapshot import Program, Unit
    from learning_os.store.loader import load_repo

    ui_root_env = os.environ.get("LOS_PAIRED_UI_ROOT")
    ui_root = os.path.abspath(ui_root_env) if ui_root_env else str(repo_root.parent / "obsidian-ui")
    loader_js = os.path.join(ui_root, "tests/source-module-loader.js")
    if not os.path.isfile(loader_js):
        if os.environ.get("CI"):
            pytest.fail("CI requires sibling obsidian-ui checkout for paired Atlas contract test")
        pytest.skip("paired obsidian-ui checkout unavailable")

    add_curriculum(mini_repo)
    unit_l01 = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    u1 = yaml.safe_load(unit_l01.read_text(encoding="utf-8"))
    u1["knowledge_map"] = {
        "summary": "s",
        "nodes": [
            {"id": "knowledge-p-base", "title": "Base", "summary": "Base"},
            {"id": "knowledge-p-next", "title": "Next", "summary": "Next",
             "builds_on": ["knowledge-p-base"], "concept_ids": ["concept-variance"]},
        ],
    }
    unit_l01.write_text(yaml.safe_dump(u1), encoding="utf-8")
    repo = load_repo(mini_repo)
    repo.programs["program-p"] = Program("program-p", mini_repo, {"semesters": [{"id": "semester-1"}]})
    repo.modules["module-demo"] = {"area_id": "program-p", "semester": "1"}
    repo.units["unit-demo-l01"] = Unit("unit-demo-l01", mini_repo, u1, "module-demo")

    catalog, files = build_atlas_boards(repo, {
        "module_to_concepts": {"module-demo": ["concept-expected-value", "concept-variance"]},
        "unit_to_concepts": {"unit-demo-l01": ["concept-variance"]},
    })
    payload = {"catalog": catalog, "files": {e["template_path"]: files[e["template_path"]] for e in catalog}}
    script = """
const fs = require('node:fs');
const path = require('node:path');
const uiRoot = process.argv[1];
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const { createSourceModuleLoader } = require(path.join(uiRoot, 'tests/source-module-loader.js'));
const load = createSourceModuleLoader(uiRoot);
const { parseBoard, mergeBoards } = load('src/features/atlas/board-merge.ts');
const SCOPE_KINDS = new Set(['global', 'domain', 'semester', 'module', 'lecture', 'exam']);
const SCOPE_ID = /^[a-z0-9][a-z0-9._-]*$/;
for (const entry of input.catalog) {
  if (!SCOPE_KINDS.has(entry.kind) || !SCOPE_ID.test(entry.id)) {
    throw new Error(`Invalid catalog scope: ${entry.kind}/${entry.id}`);
  }
  const suffix = `${entry.kind}/${entry.id}.canvas`;
  if (entry.template_path !== `generated/atlas/templates/${suffix}`
      || entry.working_path !== `boards/atlas/${suffix}`) {
    throw new Error(`Invalid paths on ${entry.kind}/${entry.id}`);
  }
  const text = input.files[entry.template_path];
  const board = parseBoard(text);
  if (!board) throw new Error(`parseBoard failed on ${entry.template_path}`);
  const merged = mergeBoards([], {}, board);
  if (!merged.ok) throw new Error(`mergeBoards empty failed on ${entry.template_path}: ${merged.reason}`);
  const selfMerged = mergeBoards(merged.managedIds, board, board);
  if (!selfMerged.ok) throw new Error(`self-merge failed on ${entry.template_path}: ${selfMerged.reason}`);
  if (selfMerged.layoutConflicts.length !== 0) {
    throw new Error(`unexpected layoutConflicts on ${entry.template_path}`);
  }
}
console.log(JSON.stringify({ checked: input.catalog.length }));
"""
    proc = subprocess.run(
        ["node", "-e", script, ui_root],
        input=json.dumps(payload), text=True, capture_output=True, check=False, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr + "\n" + proc.stdout
    assert json.loads(proc.stdout)["checked"] == len(catalog)


def _p7_plan_contract(root: Path) -> dict:
    from repo_builders import _audit

    return {
        "version": 2, "plan_template_version": 1,
        "coverage_audit": _audit(root), "intentional_reorders": [],
        "checks": {key: True for key in (
            "local_inventory_complete", "linked_inventory_complete",
            "materials_opened_and_content_checked",
            "current_and_prior_scope_reconciled",
            "duplicates_and_numbering_checked",
            "exclusions_and_unresolved_gaps_recorded")},
    }


def _p7_unit_addition_fixture(root: Path):
    """A module-plan revision that adds unit-demo-l02, in good and duplicate form.

    The good form re-identifies the copied knowledge map (new node ids); the
    duplicate form keeps unit-demo-l01's node ids, which is exactly the state
    the Atlas projection refuses globally.
    """
    import copy

    from repo_builders import (
        SLICED_LECTURE_TEXT,
        _compact_setup,
        reidentify_knowledge_map,
        remap_covers,
    )

    from learning_os.store.loader import load_repo

    _compact_setup(root)
    repo = load_repo(root)
    unit = copy.deepcopy(repo.units["unit-demo-l01"].data)
    unit.update(id="unit-demo-l02", title="Second lecture", order=2,
                current_study_map="study-map-demo-l02")
    study = copy.deepcopy(repo.study_maps["study-map-demo-l01"].authored_data)
    study.update(id="study-map-demo-l02", unit_id="unit-demo-l02",
                 current_stage="stage-demo-l02")
    study["plan_template_version"] = 1
    stage = study["stages"][0]
    stage.update(
        id="stage-demo-l02", number=1, exam_critical=False, concepts=[],
        working_note=("curriculum/modules/module-demo/units/unit-demo-l02/"
                      "stages/stage-demo-l02/notes.md"),
        resources=[{
            "id": "resource-second", "kind": "read", "scope_triage": "required-now",
            "material_ref": {"route_id": "route-demo-book-l02",
                             "inherit": ["label", "source_id", "locator",
                                         "angle", "angle_detail"]},
        }],
    )
    route = copy.deepcopy(next(
        row for row in repo.module_source_maps["module-demo"]["sources"][0]["unit_routes"]
        if isinstance(row, dict)))

    def revision(unit_data, route_data) -> dict:
        study_doc = copy.deepcopy(study)
        study_doc["stages"][0]["knowledge_node_id"] = route_data["covers"][0]
        return {
            "module_id": "module-demo",
            "plan_contract": _p7_plan_contract(root),
            "unit_additions": [{
                "unit": unit_data, "study_map": study_doc,
                "routes": [{"source_id": "source-demo-book", "route": route_data}],
            }],
            "claim_evidence": [{
                "claim_id": "covers:" + route_data["id"],
                "evidence": [{"kind": "quote",
                              "ref": "material://source-demo-book/lecture-01.pdf",
                              "page": 1, "text": SLICED_LECTURE_TEXT}],
            }],
        }

    good_unit = copy.deepcopy(unit)
    knowledge = reidentify_knowledge_map(good_unit, "demo-l02")
    good_route = copy.deepcopy(route)
    good_route.update(id="route-demo-book-l02", unit_id="unit-demo-l02",
                      locator="lecture-01.pdf, PDF p. 1")
    remap_covers(good_route, knowledge)
    duplicate_route = copy.deepcopy(route)
    duplicate_route.update(id="route-demo-book-l02", unit_id="unit-demo-l02",
                           locator="lecture-01.pdf, PDF p. 1")
    return revision(good_unit, good_route), revision(copy.deepcopy(unit), duplicate_route)


def _p7_projection_snapshot(root: Path) -> dict[str, str]:
    base = root / "generated"
    if not base.is_dir():
        return {}
    return {path.relative_to(base).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(base.rglob("*")) if path.is_file()}


def test_module_plan_import_check_and_apply_refuse_cross_unit_duplicate(mini_repo, tmp_path):
    """C02: a cross-unit duplicate knowledge node never authorizes a canonical write.

    The same revision passes --check once its node ids are re-identified, so the
    refusal below is caused by the duplicate alone. Neither --check nor any
    apply path may leave a canonical byte, transaction, receipt or projection
    behind, and the reviewed-SHA binding must not let the refused bytes ride a
    report produced for different content.
    """
    import copy

    from learning_os.app._plan_gate import plan_apply_gate
    from learning_os.app.check import staged_shadow
    from learning_os.derive.validation import validate
    from learning_os.domain.plan_import import assemble_compact_module_revision
    from learning_os.store.fingerprint import canonical_fingerprint
    from learning_os.store.loader import load_repo

    good, duplicate = _p7_unit_addition_fixture(mini_repo)
    good_draft = tmp_path / "good.yaml"
    write_yaml(good_draft, good)
    duplicate_draft = tmp_path / "duplicate.yaml"
    write_yaml(duplicate_draft, duplicate)

    transactions = mini_repo / "operations/transactions"
    before_fingerprint = canonical_fingerprint(mini_repo)
    before_projection = _p7_projection_snapshot(mini_repo)
    before_receipts = sorted(p.name for p in transactions.glob("transaction-*.yaml"))

    # The positive control: identical shape, re-identified ids, --check passes.
    good_check = run_los(mini_repo, "module-plan-import", "module-demo",
                         "--file", str(good_draft), "--check")
    assert good_check.returncode == 0, good_check.stderr
    assert canonical_fingerprint(mini_repo) == before_fingerprint
    good_report = json.loads(good_check.stdout)

    # The defect: the copied knowledge map reuses unit-demo-l01's node ids.
    refused = run_los(mini_repo, "module-plan-import", "module-demo",
                      "--file", str(duplicate_draft), "--check")
    assert refused.returncode == 1, refused.stderr
    assert "module plan validation preflight failed" in refused.stderr
    assert "KNOWLEDGE-NODE-DUP" in refused.stderr
    assert "knowledge-demo-outcomes" in refused.stderr
    assert "knowledge-demo-expectation" in refused.stderr
    assert "unit-demo-l01" in refused.stderr and "unit-demo-l02" in refused.stderr

    # Nothing was written, and no projection or receipt moved.
    assert canonical_fingerprint(mini_repo) == before_fingerprint
    assert _p7_projection_snapshot(mini_repo) == before_projection
    assert sorted(p.name for p in transactions.glob("transaction-*.yaml")) == before_receipts
    assert not (mini_repo / "curriculum/modules/module-demo/units/unit-demo-l02").exists()

    # Direct unreviewed apply (`--expected-snapshot` without reviewed envelope) is
    # refused at the gateway admission boundary without writing any canonical bytes.
    direct_apply = run_los(
        mini_repo, "module-plan-import", "module-demo",
        "--file", str(duplicate_draft),
        "--expected-snapshot", good_report["expected_snapshot"],
    )
    assert direct_apply.returncode == 2, direct_apply.stderr
    assert "prospective lineage needs gateway admission context" in direct_apply.stderr
    assert canonical_fingerprint(mini_repo) == before_fingerprint
    assert _p7_projection_snapshot(mini_repo) == before_projection
    assert sorted(p.name for p in transactions.glob("transaction-*.yaml")) == before_receipts
    assert not (mini_repo / "curriculum/modules/module-demo/units/unit-demo-l02").exists()

    # Prepare a second genuinely reviewed plan (`unit-demo-l03`, order=2 on the pre-apply
    # snapshot) that uses the same `demo-l02` knowledge-node namespace (zero forged report).
    competing = copy.deepcopy(good)
    competing_add = competing["unit_additions"][0]
    competing_add["unit"].update(
        id="unit-demo-l03", title="Third lecture", order=2,
        current_study_map="study-map-demo-l03",
    )
    competing_add["study_map"].update(
        id="study-map-demo-l03", unit_id="unit-demo-l03",
        current_stage="stage-demo-l03",
    )
    competing_add["study_map"]["stages"][0].update(
        id="stage-demo-l03",
        working_note="curriculum/modules/module-demo/units/unit-demo-l03/stages/stage-demo-l03/notes.md",
        resources=[{
            "id": "resource-third", "kind": "read", "scope_triage": "required-now",
            "material_ref": {
                "route_id": "route-demo-book-l03",
                "inherit": ["label", "source_id", "locator", "angle", "angle_detail"],
            },
        }],
    )
    competing_add["routes"][0]["route"].update(id="route-demo-book-l03", unit_id="unit-demo-l03")
    competing["claim_evidence"][0]["claim_id"] = "covers:route-demo-book-l03"
    competing_draft = tmp_path / "competing.yaml"
    write_yaml(competing_draft, competing)
    competing_check = run_los(
        mini_repo, "module-plan-import", "module-demo",
        "--file", str(competing_draft), "--check",
    )
    assert competing_check.returncode == 0, competing_check.stderr
    competing_report = json.loads(competing_check.stdout)
    competing_review = tmp_path / "competing-review.json"
    competing_review.write_text(competing_check.stdout, encoding="utf-8")

    # A report earned by different bytes cannot carry the refused plan into apply.
    review = tmp_path / "review.json"
    review.write_text(good_check.stdout, encoding="utf-8")
    smuggled = run_los(mini_repo, "module-plan-import", "module-demo",
                       "--file", str(duplicate_draft), "--review-report", str(review),
                       "--apply-reviewed-sha256", good_report["reviewed_file_sha256"])
    assert smuggled.returncode == 2
    assert "reviewed bytes changed" in smuggled.stderr
    assert canonical_fingerprint(mini_repo) == before_fingerprint
    assert sorted(p.name for p in transactions.glob("transaction-*.yaml")) == before_receipts
    assert not (mini_repo / "curriculum/modules/module-demo/units/unit-demo-l02").exists()

    # The gate the transaction runs under the commit lock refuses the same state
    # with the same composed preflight text (defense in depth, not a second path).
    package, problems = assemble_compact_module_revision(
        load_repo(mini_repo), "module-demo", copy.deepcopy(duplicate))
    assert package is not None and not problems, problems
    module_dir = mini_repo / "curriculum/modules/module-demo"
    writes = {
        module_dir / "module.yaml": yaml.safe_dump(package["module_patch"] | {"id": "module-demo"}),
    }
    for entry in package["units"]:
        uid = entry["unit"]["id"]
        writes[module_dir / "units" / uid / "unit.yaml"] = yaml.safe_dump(entry["unit"])
        writes[module_dir / "units" / uid / "study-map.yaml"] = yaml.safe_dump(entry["study_map"])
    validate_extra, gate_errors = plan_apply_gate(
        mini_repo, live_repo=load_repo(mini_repo), module_id="module-demo",
        syntheses=[], touched_units=["unit-demo-l02"], acknowledgments=[])
    with staged_shadow(mini_repo, writes) as shadow:
        staged_repo = load_repo(shadow)
        staged_issues = validate(staged_repo, online=False,
                                 receipt_targets_root=mini_repo)
        returned = validate_extra(staged_repo, staged_issues)
    assert any("KNOWLEDGE-NODE-DUP" in error for error in returned)
    assert gate_errors and gate_errors == returned
    assert canonical_fingerprint(mini_repo) == before_fingerprint
    assert sorted(p.name for p in transactions.glob("transaction-*.yaml")) == before_receipts

    # The legitimate apply still commits exactly once, preserves the single-validation
    # guarantee under reviewed apply, publishes the projection, and a replayed apply
    # cannot produce a second transaction.
    from learning_os.adapters.cli_entry import run as run_cli_entry
    from learning_os.adapters.cli_parser import build_parser
    from learning_os.derive.validation.core import Validator

    review.write_text(good_check.stdout, encoding="utf-8")
    validation_runs = 0
    orig_validator_run = Validator.run

    def _counting_validator_run(self):
        nonlocal validation_runs
        validation_runs += 1
        return orig_validator_run(self)

    Validator.run = _counting_validator_run
    try:
        rc = run_cli_entry(build_parser().parse_args([
            "--root", str(mini_repo),
            "module-plan-import", "module-demo",
            "--file", str(good_draft),
            "--review-report", str(review),
            "--apply-reviewed-sha256", good_report["reviewed_file_sha256"],
        ]))
    finally:
        Validator.run = orig_validator_run
    assert rc == 0
    assert validation_runs == 1, f"legitimate reviewed apply must validate once, got {validation_runs}"
    after_receipts = sorted(p.name for p in transactions.glob("transaction-*.yaml"))
    assert len(after_receipts) == len(before_receipts) + 1
    assert (mini_repo / "curriculum/modules/module-demo/units/unit-demo-l02/unit.yaml").is_file()
    generated = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "tools/generate.py"),
         "--root", str(mini_repo)], text=True, capture_output=True)
    assert generated.returncode == 0, generated.stderr
    lecture_board = mini_repo / "generated/atlas/templates/lecture/unit-demo-l02.canvas"
    assert lecture_board.is_file()
    board = json.loads(lecture_board.read_text(encoding="utf-8"))
    board_ids = {node["id"] for node in board["nodes"]}
    assert any(node_id.startswith("los-concept-knowledge-demo-l02-") for node_id in board_ids)
    assert not board_ids & {"los-concept-knowledge-demo-outcomes",
                            "los-concept-knowledge-demo-expectation"}
    replay = run_los(mini_repo, "module-plan-import", "module-demo",
                     "--file", str(good_draft), "--review-report", str(review),
                     "--apply-reviewed-sha256", good_report["reviewed_file_sha256"])
    # The same reviewed bytes are one request: the replay is recognised and
    # commits nothing, so the transaction population stays at one row.
    assert replay.returncode == 0, replay.stderr
    assert json.loads(replay.stdout).get("replayed") is True
    assert sorted(p.name for p in transactions.glob("transaction-*.yaml")) == after_receipts

    # Now that `good_draft` has applied `knowledge-demo-l02-*`, the competing genuinely-reviewed
    # plan from the older snapshot is blocked by snapshot/revision guards on apply, and re-checking
    # it with updated order=3 refuses on `KNOWLEDGE-NODE-DUP` without mutating fingerprint or receipts.
    post_apply_fingerprint = canonical_fingerprint(mini_repo)
    post_apply_projection = _p7_projection_snapshot(mini_repo)
    stale_competing_apply = run_los(
        mini_repo, "module-plan-import", "module-demo",
        "--file", str(competing_draft),
        "--review-report", str(competing_review),
        "--apply-reviewed-sha256", competing_report["reviewed_file_sha256"],
    )
    assert stale_competing_apply.returncode == 3, stale_competing_apply.stderr
    competing["unit_additions"][0]["unit"]["order"] = 3
    write_yaml(competing_draft, competing)
    rechecked_competing = run_los(
        mini_repo, "module-plan-import", "module-demo",
        "--file", str(competing_draft), "--check",
    )
    assert rechecked_competing.returncode == 1, rechecked_competing.stderr
    assert "KNOWLEDGE-NODE-DUP" in rechecked_competing.stderr
    assert "unit-demo-l02" in rechecked_competing.stderr and "unit-demo-l03" in rechecked_competing.stderr
    assert canonical_fingerprint(mini_repo) == post_apply_fingerprint
    assert _p7_projection_snapshot(mini_repo) == post_apply_projection
    assert sorted(p.name for p in transactions.glob("transaction-*.yaml")) == after_receipts
    assert not (mini_repo / "curriculum/modules/module-demo/units/unit-demo-l03").exists()


@pytest.mark.paired
def test_real_repository_atlas_boards_pass_production_ui_consumers_paired(
    real_generated, tmp_path, repo_root
):
    """P7C / C02a: exercise production ManifestStore + BoardController + AtlasBoardVault across all real boards."""
    ui_root_env = os.environ.get("LOS_PAIRED_UI_ROOT")
    ui_root = Path(ui_root_env).resolve() if ui_root_env else (repo_root.parent / "obsidian-ui").resolve()
    loader_js = ui_root / "tests/source-module-loader.js"
    if not loader_js.is_file():
        if os.environ.get("CI"):
            pytest.fail("CI requires sibling obsidian-ui checkout for P7C paired real-board test")
        pytest.skip("paired obsidian-ui checkout unavailable")

    manifest = json.loads(real_generated["manifest.json"])
    expected_snapshot = manifest["_generated"]["snapshot_id"]
    expected_boards = manifest["atlas_boards"]
    assert len(expected_boards) > 0

    payload_file = tmp_path / "real-atlas-payload.json"
    templates = {
        f"generated/atlas/templates/{row['kind']}/{row['id']}.canvas":
            real_generated[f"atlas/templates/{row['kind']}/{row['id']}.canvas"]
        for row in expected_boards
    }
    payload_file.write_text(
        json.dumps({"manifestText": real_generated["manifest.json"], "templates": templates}),
        encoding="utf-8",
    )
    posix_vault = tmp_path / "posix-vault"
    posix_vault.mkdir()

    script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const uiRoot = process.argv[1];
const payloadPath = process.argv[2];
const posixVaultRoot = process.argv[3];
const { manifestText, templates } = JSON.parse(fs.readFileSync(payloadPath, 'utf8'));

const { createSourceModuleLoader } = require(path.join(uiRoot, 'tests/source-module-loader.js'));
const load = createSourceModuleLoader(uiRoot, { obsidian: { Notice: class Notice {} } });
const { ManifestStore } = load('src/manifest-store.ts');
const { AtlasBoardVault } = load('src/infrastructure/atlas-board-vault.ts');
const { BoardController, sidecarPath } = load('src/features/atlas/board-controller.ts');
const { parseBoard, serializeBoard, parseSidecar } = load('src/features/atlas/board-merge.ts');

function memoryVaultPort(initialFiles) {
  const files = new Map(Object.entries(initialFiles));
  return {
    files,
    exists: async (p) => files.has(p),
    read: async (p) => files.get(p) ?? null,
    create: async (p, text) => {
      if (p.includes('/.state/')) throw new Error('sidecar must use replaceOwnershipSidecar');
      if (files.has(p)) throw new Error('already exists');
      files.set(p, text);
    },
    process: async (p, fn) => {
      if (p.includes('/.state/')) throw new Error('sidecar must use replaceOwnershipSidecar');
      const cur = files.get(p);
      if (cur === undefined) return false;
      const next = fn(cur);
      if (next === null) return false;
      files.set(p, next);
      return true;
    },
    createRecoveryEvidence: async (p, text) => {
      if (files.has(p)) {
        const err = new Error('exists');
        err.code = 'EEXIST';
        throw err;
      }
      files.set(p, text);
    },
    replaceRecoveryJournal: async (p, expected, next, opts) => {
      const cur = files.get(p) ?? null;
      if (expected === null ? cur !== null : cur !== expected) return false;
      if (opts?.beforeCommit && !(await opts.beforeCommit())) return false;
      files.set(p, next);
      return true;
    },
    replaceOwnershipSidecar: async (p, expected, next) => {
      const cur = files.get(p) ?? null;
      if (expected === null ? cur !== null : cur !== expected) return false;
      files.set(p, next);
      return true;
    },
    ensureRecoveryArtifactsDurable: async (items) => {
      for (const item of items) {
        if ((files.get(item.path) ?? null) !== item.expectedText) {
          throw new Error(`artifact mismatch: ${item.path}`);
        }
      }
    },
    openLeaf: async () => {},
    managedCanvasOpen: async () => false,
    isManagedCanvasOpenSync: () => false,
  };
}

function diskApp(rootDir) {
  const disk = (rel) => path.join(rootDir, rel);
  const tfile = (rel) => ({ path: rel, extension: rel.split('.').pop() });
  const hidden = (rel) => rel.split('/').some((s) => s.startsWith('.'));
  return {
    vault: {
      getAbstractFileByPath: (rel) => (hidden(rel) || !fs.existsSync(disk(rel)) ? null : tfile(rel)),
      read: async (f) => fs.readFileSync(disk(f.path), 'utf8'),
      create: async (rel, txt) => {
        fs.mkdirSync(path.dirname(disk(rel)), { recursive: true });
        fs.writeFileSync(disk(rel), txt, 'utf8');
        return hidden(rel) ? null : tfile(rel);
      },
      createFolder: async (rel) => fs.mkdirSync(disk(rel), { recursive: true }),
      process: async (f, fn) => {
        const next = fn(fs.readFileSync(disk(f.path), 'utf8'));
        fs.writeFileSync(disk(f.path), next, 'utf8');
        return next;
      },
      adapter: {
        getBasePath: () => rootDir,
        exists: async (rel) => fs.existsSync(disk(rel)),
        read: async (rel) => fs.readFileSync(disk(rel), 'utf8'),
        write: async (rel, txt) => {
          fs.mkdirSync(path.dirname(disk(rel)), { recursive: true });
          fs.writeFileSync(disk(rel), txt, 'utf8');
        },
        mkdir: async (rel) => fs.mkdirSync(disk(rel), { recursive: true }),
      },
    },
    workspace: { iterateAllLeaves: () => {}, revealLeaf: async () => {}, getLeaf: () => ({ openFile: async () => {} }) },
  };
}

(async () => {
  // 1. Production ManifestStore catalog validation on real manifest.json
  const storeHost = {
    vault: {
      adapter: {
        exists: async (p) => p === 'generated/manifest.json',
        read: async (p) => {
          if (p !== 'generated/manifest.json') throw new Error(`unexpected: ${p}`);
          return manifestText;
        },
      },
    },
  };
  const store = new ManifestStore(storeHost, () => true);
  assert.equal(await store.load(), true, store.error || 'ManifestStore.load failed');
  assert.equal(store.stale, false);
  const catalog = store.atlasBoards();
  assert.ok(catalog.length > 0, 'real repository must publish Atlas boards');

  // 2. Production BoardController template path, digest verification, open & merge across EVERY real board
  const memPort = memoryVaultPort(templates);
  const memCtrl = new BoardController(memPort);
  const kindCounts = {};
  const firstByKind = new Map();
  for (const entry of catalog) {
    kindCounts[entry.kind] = (kindCounts[entry.kind] ?? 0) + 1;
    if (!firstByKind.has(entry.kind)) firstByKind.set(entry.kind, entry);
    const tplText = templates[entry.template_path];
    assert.equal(typeof tplText, 'string', `missing template for ${entry.template_path}`);

    // Digest verification refuses tampered bytes before creating working Canvas or sidecar:
    const badOpen = await memCtrl.openBoard(entry, tplText + ' ');
    assert.equal(badOpen.ok, false);
    assert.equal(memPort.files.has(entry.working_path), false);

    // Production creation + sidecar persistence + preserve valid real Canvas object IDs:
    const created = await memCtrl.openBoard(entry, tplText);
    assert.equal(created.ok, true, `${entry.kind}/${entry.id}: ${created.reason}`);
    assert.equal(created.action, 'created');
    const origBoard = parseBoard(tplText);
    assert.notEqual(origBoard, null);
    const origIds = [...origBoard.nodes.map((n) => n.id), ...origBoard.edges.map((e) => e.id)];
    const sc = parseSidecar(memPort.files.get(sidecarPath(entry)));
    assert.notEqual(sc, null);
    assert.deepEqual([...sc.managed_ids].sort(), [...origIds].sort());

    const reopened = await memCtrl.openBoard(entry, tplText);
    assert.equal(reopened.ok, true);
    assert.equal(reopened.action, 'opened');

    // Add user authored card and run production previewRefresh + refreshBoard:
    const workingBoard = parseBoard(memPort.files.get(entry.working_path));
    workingBoard.nodes.push({
      id: 'user-p7c-note', type: 'text', text: 'authored note',
      x: 1200, y: 1200, width: 240, height: 120,
    });
    memPort.files.set(entry.working_path, serializeBoard(workingBoard));
    const preview = await memCtrl.previewRefresh(entry);
    assert.equal(preview.ok, true, `${entry.kind}/${entry.id} preview: ${preview.reason}`);
    const refreshed = await memCtrl.refreshBoard(
      entry, preview.templateText, preview.workingText, preview.ownershipText,
    );
    assert.equal(refreshed.ok, true, `${entry.kind}/${entry.id} refresh: ${refreshed.reason}`);
    assert.equal(refreshed.action, 'refreshed');
    const mergedBoard = parseBoard(memPort.files.get(entry.working_path));
    const mergedIds = new Set([...mergedBoard.nodes.map((n) => n.id), ...mergedBoard.edges.map((e) => e.id)]);
    for (const id of origIds) assert.equal(mergedIds.has(id), true, `missing preserved real ID ${id}`);
    assert.equal(mergedIds.has('user-p7c-note'), true);
  }

  // 3. Real POSIX AtlasBoardVault across one representative real board of every present scope kind
  const posixCtrl = new BoardController(new AtlasBoardVault(diskApp(posixVaultRoot)));
  for (const [, entry] of firstByKind) {
    const tplDisk = path.join(posixVaultRoot, entry.template_path);
    fs.mkdirSync(path.dirname(tplDisk), { recursive: true });
    fs.writeFileSync(tplDisk, templates[entry.template_path], 'utf8');
    const c = await posixCtrl.openBoard(entry, templates[entry.template_path]);
    assert.equal(c.ok, true);
    assert.equal(c.action, 'created');
    const wDisk = path.join(posixVaultRoot, entry.working_path);
    const wb = parseBoard(fs.readFileSync(wDisk, 'utf8'));
    wb.nodes.push({ id: 'posix-user-card', type: 'text', text: 'posix', x: 500, y: 500, width: 200, height: 100 });
    fs.writeFileSync(wDisk, serializeBoard(wb), 'utf8');
    const prev = await posixCtrl.previewRefresh(entry);
    assert.equal(prev.ok, true);
    const ref = await posixCtrl.refreshBoard(entry, prev.templateText, prev.workingText, prev.ownershipText);
    assert.equal(ref.ok, true);
    assert.equal(ref.action, 'refreshed');
  }

  console.log(JSON.stringify({
    snapshotId: store.snapshotId,
    boardCount: catalog.length,
    kindCounts,
    posixKindsChecked: [...firstByKind.keys()].sort(),
  }));
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        ["node", "-e", script, str(ui_root), str(payload_file), str(posix_vault)],
        check=False, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr + "\n" + proc.stdout
    summary = json.loads(proc.stdout.strip().splitlines()[-1])
    assert summary["snapshotId"] == expected_snapshot
    assert summary["boardCount"] == len(expected_boards)
    assert set(summary["posixKindsChecked"]) == {row["kind"] for row in expected_boards}


@pytest.mark.paired
def test_backup_restore_coherence_matrix_and_cli_quiescence_paired(
    mini_repo, tmp_path, repo_root, monkeypatch
):
    """P7D / B01a / B02 / B03: full backup/restore coherence matrix, CLI round-trip, and quiescence boundary."""
    import learning_os.app.backup_manifest as backup_module

    ui_root_env = os.environ.get("LOS_PAIRED_UI_ROOT")
    ui_root = Path(ui_root_env).resolve() if ui_root_env else (repo_root.parent / "obsidian-ui").resolve()
    loader_js = ui_root / "tests/source-module-loader.js"
    if not loader_js.is_file():
        if os.environ.get("CI"):
            pytest.fail("CI requires sibling obsidian-ui checkout for P7D backup coherence test")
        pytest.skip("paired obsidian-ui checkout unavailable")

    roots = _backup_cli_fixture(mini_repo, tmp_path)

    # 1. Stage 7 distinct real-filesystem Atlas board states + Gateway archive plugin state inside `mini_repo`:
    #    - b1_before_sidecar: interrupted before ownership sidecar publication (`complete-prepared`)
    #    - b2_after_sidecar: interrupted after ownership sidecar publication (`finalize-verified`)
    #    - b3_uncertain_terminal: terminal `'verified'` journal published before dir fsync failed (`completed-journal`)
    #    - b4_failed_rollback: Canvas diverged after sidecar promotion, rollback interrupted (`rollback-sidecar`)
    #    - b5_malformed_sidecar: torn/malformed `.state/module/m-malformed.json` forensic bytes
    #    - b6_historical_plus_pending: completed historical `'verified'` journal + older immutable `.evidence-<sha1>`
    #      preserved alongside newer `pending_refresh`
    #    - b7_semantic_disagreement: internally hash-valid `'prepared'` journal + `.evidence-<sha>` whose settled
    #      ownership claims an unauthorized extra managed ID (F7.1)
    #    Plus `.obsidian/plugins/learningos-ui/data.json` carrying a valid non-executable `gatewayRecoveryArchive` row.
    stage_script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const uiRoot = process.argv[1];
const vaultRoot = process.argv[2];
const { createSourceModuleLoader } = require(path.join(uiRoot, 'tests/source-module-loader.js'));
const load = createSourceModuleLoader(uiRoot, { obsidian: { Notice: class Notice {} } });
const { AtlasBoardVault } = load('src/infrastructure/atlas-board-vault.ts');
const { BoardController, sidecarPath, settlementJournalPath } = load('src/features/atlas/board-controller.ts');
const { parseBoard, serializeBoard, sidecarFor, extractTemplateGeometry } = load('src/features/atlas/board-merge.ts');
const { gatewaySubjectSha256 } = load('src/contracts/gateway-v2.ts');
const { evidenceSha256 } = load('src/application/gateway-recovery.ts');

const sha = (s) => crypto.createHash('sha256').update(s).digest('hex');
const canonicalJson = (v) => {
  if (v === null || typeof v !== 'object') return JSON.stringify(v);
  if (Array.isArray(v)) return `[${v.map(canonicalJson).join(',')}]`;
  const ks = Object.keys(v).sort();
  return `{${ks.map((k) => `${JSON.stringify(k)}:${canonicalJson(v[k])}`).join(',')}}`;
};

function diskApp(rootDir) {
  const disk = (rel) => path.join(rootDir, rel);
  const tfile = (rel) => ({ path: rel, extension: rel.split('.').pop() });
  const hidden = (rel) => rel.split('/').some((s) => s.startsWith('.'));
  return {
    vault: {
      getAbstractFileByPath: (rel) => (hidden(rel) || !fs.existsSync(disk(rel)) ? null : tfile(rel)),
      read: async (f) => fs.readFileSync(disk(f.path), 'utf8'),
      create: async (rel, txt) => {
        fs.mkdirSync(path.dirname(disk(rel)), { recursive: true });
        fs.writeFileSync(disk(rel), txt, 'utf8');
        return hidden(rel) ? null : tfile(rel);
      },
      createFolder: async (rel) => fs.mkdirSync(disk(rel), { recursive: true }),
      process: async (f, fn) => {
        const next = fn(fs.readFileSync(disk(f.path), 'utf8'));
        fs.writeFileSync(disk(f.path), next, 'utf8');
        return next;
      },
      adapter: {
        getBasePath: () => rootDir,
        exists: async (rel) => fs.existsSync(disk(rel)),
        read: async (rel) => fs.readFileSync(disk(rel), 'utf8'),
        write: async (rel, txt) => {
          fs.mkdirSync(path.dirname(disk(rel)), { recursive: true });
          fs.writeFileSync(disk(rel), txt, 'utf8');
        },
        mkdir: async (rel) => fs.mkdirSync(disk(rel), { recursive: true }),
      },
    },
    workspace: { iterateAllLeaves: () => {}, revealLeaf: async () => {}, getLeaf: () => ({ openFile: async () => {} }) },
  };
}

const t1 = { nodes: [{ id: 'los-concept-a', type: 'text', text: '**A**', x: 0, y: 0, width: 320, height: 160 }], edges: [] };
const t2 = { nodes: [
  { id: 'los-concept-a', type: 'text', text: '**A**', x: 0, y: 0, width: 320, height: 160 },
  { id: 'los-concept-b', type: 'text', text: '**B**', x: 400, y: 0, width: 320, height: 160 },
], edges: [] };
const t3 = { nodes: [
  ...t2.nodes,
  { id: 'los-concept-c', type: 'text', text: '**C**', x: 800, y: 0, width: 320, height: 160 },
], edges: [] };
const t1Text = serializeBoard(t1);
const t2Text = serializeBoard(t2);
const t3Text = serializeBoard(t3);

function mkEntry(id, tplText = t2Text) {
  return {
    kind: 'module', id, sha256: sha(tplText),
    template_path: `generated/atlas/templates/module/${id}.canvas`,
    working_path: `boards/atlas/module/${id}.canvas`,
  };
}

function seedPendingBoard(id) {
  const entry = mkEntry(id, t2Text);
  const disk = (rel) => path.join(vaultRoot, rel);
  fs.mkdirSync(path.dirname(disk(entry.template_path)), { recursive: true });
  fs.mkdirSync(path.dirname(disk(entry.working_path)), { recursive: true });
  fs.writeFileSync(disk(entry.template_path), t2Text, 'utf8');
  fs.writeFileSync(disk(entry.working_path), t2Text, 'utf8');
  const pending = sidecarFor(sha(t1Text), ['los-concept-a'], extractTemplateGeometry(t1), {
    before_working_sha256: sha(t1Text),
    after_working_sha256: sha(t2Text),
    target_template_sha256: entry.sha256,
    after_managed_ids: ['los-concept-a', 'los-concept-b'],
    after_template_geometry: extractTemplateGeometry(t2),
  });
  const scRel = sidecarPath(entry);
  fs.mkdirSync(path.dirname(disk(scRel)), { recursive: true });
  fs.writeFileSync(disk(scRel), JSON.stringify(pending) + '\\n', 'utf8');
  return entry;
}

(async () => {
  const disk = (rel) => path.join(vaultRoot, rel);
  const app = diskApp(vaultRoot);

  // b1: interrupt before ownership publication
  const b1 = seedPendingBoard('m-b1-pre-sidecar');
  {
    const v = new AtlasBoardVault(app);
    v.replaceOwnershipSidecar = async () => { throw new Error('crash before sidecar'); };
    await assert.rejects(() => new BoardController(v).openBoard(b1, null));
  }

  // b2: interrupt after ownership publication, before terminal journal
  const b2 = seedPendingBoard('m-b2-pre-terminal');
  {
    const v = new AtlasBoardVault(app);
    const orig = v.replaceRecoveryJournal.bind(v);
    let n = 0;
    v.replaceRecoveryJournal = async (p, e, nx, opts) => {
      n += 1;
      if (n === 2) throw new Error('crash before terminal journal');
      return orig(p, e, nx, opts);
    };
    const r = await new BoardController(v).openBoard(b2, null);
    assert.equal(r.ok, false);
    assert.equal(r.reasonCode, 'active-settlement-journal');
  }

  // b3: uncertain terminal publication (verified journal renamed, dirSync EIO)
  const b3 = seedPendingBoard('m-b3-uncertain-terminal');
  {
    const leafDir = fs.realpathSync(disk('boards/atlas/.state/module'));
    const jDisk = disk(settlementJournalPath(b3));
    const v = new AtlasBoardVault(app, {
      syncDirectory: async (d) => {
        if (d === leafDir && fs.existsSync(jDisk) && JSON.parse(fs.readFileSync(jDisk, 'utf8')).phase === 'verified') {
          throw new Error('dirSync EIO after terminal journal rename');
        }
      },
    });
    const r = await new BoardController(v).openBoard(b3, null);
    assert.equal(r.ok, false);
    assert.equal(r.reasonCode, 'recovery-durability-unavailable');
    assert.equal(JSON.parse(fs.readFileSync(jDisk, 'utf8')).phase, 'verified');
  }

  // b4: failed rollback (Canvas diverges right after sidecar promotion, rollback throws)
  const b4 = seedPendingBoard('m-b4-failed-rollback');
  {
    const v = new AtlasBoardVault(app);
    const origSc = v.replaceOwnershipSidecar.bind(v);
    let scCalls = 0;
    v.replaceOwnershipSidecar = async (p, e, nx) => {
      scCalls += 1;
      if (scCalls === 1) {
        const ok = await origSc(p, e, nx);
        const diverged = parseBoard(fs.readFileSync(disk(b4.working_path), 'utf8'));
        diverged.nodes.push({ id: 'late-user-card', type: 'text', text: 'late', x: 900, y: 900, width: 200, height: 100 });
        fs.writeFileSync(disk(b4.working_path), serializeBoard(diverged), 'utf8');
        return ok;
      }
      throw new Error('crash during ownership rollback');
    };
    await assert.rejects(() => new BoardController(v).openBoard(b4, null));
    assert.equal(JSON.parse(fs.readFileSync(disk(settlementJournalPath(b4)), 'utf8')).phase, 'prepared');
    assert.equal(JSON.parse(fs.readFileSync(disk(sidecarPath(b4)), 'utf8')).pending_refresh, undefined);
  }

  // b5: malformed / torn sidecar
  const b5 = mkEntry('m-b5-malformed-sidecar', t2Text);
  fs.writeFileSync(disk(b5.template_path), t2Text, 'utf8');
  fs.writeFileSync(disk(b5.working_path), t2Text, 'utf8');
  fs.writeFileSync(disk(sidecarPath(b5)), '{"schema_version":1,"managed_ids":[', 'utf8');

  // b6: terminal historical journal (immutable evidence #1 preserved) + newer pending refresh
  const b6 = seedPendingBoard('m-b6-hist-plus-pending');
  let b6FirstEvidence = null;
  {
    const ctrl = new BoardController(new AtlasBoardVault(app));
    assert.equal((await ctrl.openBoard(b6, null)).action, 'opened');
    const firstJournal = JSON.parse(fs.readFileSync(disk(settlementJournalPath(b6)), 'utf8'));
    assert.equal(firstJournal.phase, 'verified');
    b6FirstEvidence = firstJournal.evidence_path;
    assert.equal(fs.existsSync(disk(b6FirstEvidence)), true);

    // Stage a newer pending refresh to t3 while interrupting before Canvas write finishes (pending_refresh on disk):
    b6.sha256 = sha(t3Text);
    fs.writeFileSync(disk(b6.template_path), t3Text, 'utf8');
    const prev = await ctrl.previewRefresh(b6);
    assert.equal(prev.ok, true);
    const v2 = new AtlasBoardVault(app);
    v2.process = async () => { throw new Error('crash after staging newer pending_refresh'); };
    await assert.rejects(() => new BoardController(v2).refreshBoard(
      b6, prev.templateText, prev.workingText, prev.ownershipText,
    ));
    assert.ok(JSON.parse(fs.readFileSync(disk(sidecarPath(b6)), 'utf8')).pending_refresh);
  }

  // b7: self-consistent prepared journal + evidence with semantically unauthorized settled sidecar (F7.1)
  const b7 = seedPendingBoard('m-b7-semantic-disagreement');
  let b7Evidence = null;
  {
    const expText = fs.readFileSync(disk(sidecarPath(b7)), 'utf8');
    const forgedObj = sidecarFor(b7.sha256, ['los-concept-a', 'los-concept-b', 'los-concept-unauthorized'], extractTemplateGeometry(t2));
    const forgedText = JSON.stringify(forgedObj) + '\\n';
    const intent = {
      board_kind: b7.kind, board_id: b7.id,
      working_path: b7.working_path, sidecar_path: sidecarPath(b7),
      settlement_kind: 'promote-after',
      expected_working_sha256: sha(t2Text),
      expected_sidecar_sha256: sha(expText),
      settled_sidecar_sha256: sha(forgedText),
      expected_sidecar_text: expText,
      settled_sidecar_text: forgedText,
    };
    const sid = sha(canonicalJson(intent));
    b7Evidence = `boards/atlas/.state/${b7.kind}/${b7.id}.evidence-${sid}.json`;
    fs.writeFileSync(disk(b7Evidence), JSON.stringify({
      schema_version: 1, kind: 'atlas-settlement-evidence', ...intent, settlement_id: sid,
    }) + '\\n', 'utf8');
    fs.writeFileSync(disk(settlementJournalPath(b7)), JSON.stringify({
      schema_version: 1, kind: 'atlas-settlement-journal',
      board_kind: b7.kind, board_id: b7.id,
      working_path: b7.working_path, sidecar_path: sidecarPath(b7),
      evidence_path: b7Evidence, settlement_id: sid,
      settlement_kind: 'promote-after', phase: 'prepared',
      expected_working_sha256: sha(t2Text),
      expected_sidecar_sha256: sha(expText),
      settled_sidecar_sha256: sha(forgedText),
    }) + '\\n', 'utf8');
  }

  // Valid plugin state with archived non-executable Gateway request
  const subject = {
    schema_version: 2, capability: 'capture.create', channel: 'ui',
    expected_snapshot: 'sha256:' + '9'.repeat(64), expected_revisions: {},
    payload: { text: 'archived-p7d' },
  };
  const envelope = {
    ...subject, request_id: 'req-p7d-arch', idempotency_key: 'idem-p7d-arch',
    approval: { kind: 'direct-user-gesture', subject_sha256: await gatewaySubjectSha256(subject) },
  };
  const rec = {
    schema_version: 2, phase: 'prepared', created_at: '2026-12-10T01:00:00.000Z',
    envelope_json: JSON.stringify(envelope), confirmation: null, last_error: null, draft_owner: null,
  };
  const evDigest = await evidenceSha256(rec);
  const archiveRow = {
    schema_version: 1,
    archive_id: `archive-${evDigest.slice('sha256:'.length, 'sha256:'.length + 16)}`,
    archived_at: '2026-12-10T01:05:00.000Z',
    classification: 'stale',
    status: 'abandoned-not-replayed',
    capability: 'capture.create',
    request_id: 'req-p7d-arch',
    idempotency_key: 'idem-p7d-arch',
    created_at: '2026-12-10T01:00:00.000Z',
    reason: 'stale',
    evidence_sha256: evDigest,
    evidence: rec,
  };
  const pluginDataPath = disk('.obsidian/plugins/learningos-ui/data.json');
  fs.mkdirSync(path.dirname(pluginDataPath), { recursive: true });
  fs.writeFileSync(pluginDataPath, JSON.stringify({
    uiDesign: 'study-desk',
    uiDrafts: { inbox: { title: 'Draft', text: 'kept' }, garden: { title: '', text: '' } },
    gatewayRecovery: null,
    gatewayRecoveryArchive: [archiveRow],
  }, null, 2) + '\\n', 'utf8');

  console.log(JSON.stringify({
    boards: { b1, b2, b3, b4, b5, b6, b7 },
    b6FirstEvidence,
    b7Evidence,
    archiveRow,
  }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    staged_proc = subprocess.run(
        ["node", "-e", stage_script, str(ui_root), str(mini_repo)],
        check=True, capture_output=True, text=True, timeout=60,
    )
    staged_meta = json.loads(staged_proc.stdout.strip().splitlines()[-1])

    # 2. Enforce & verify quiescence boundary: concurrent mutation of an Atlas recovery
    #    artifact mid-inventory raises BackupManifestError ("changed during inventory").
    real_hash = backup_module._sha256_file
    mutated_once = False
    b1_journal_rel = "boards/atlas/.state/module/m-b1-pre-sidecar.settlement.json"
    b1_journal_orig = (mini_repo / b1_journal_rel).read_bytes()

    def concurrent_writer_during_hash(path: Path) -> str:
        nonlocal mutated_once
        digest = real_hash(path)
        if not mutated_once and path.name == "m-b1-pre-sidecar.settlement.json":
            mutated_once = True
            (mini_repo / b1_journal_rel).write_bytes(b1_journal_orig + b" ")
        return digest

    monkeypatch.setattr(backup_module, "_sha256_file", concurrent_writer_during_hash)
    with pytest.raises(BackupManifestError, match="changed during inventory"):
        build_backup_manifest(mini_repo, ui_root=roots["ui"], materials_root=roots["materials"])
    assert mutated_once is True
    monkeypatch.setattr(backup_module, "_sha256_file", real_hash)
    (mini_repo / b1_journal_rel).write_bytes(b1_journal_orig)

    # 3. Run actual CLI `backup-manifest --out` on quiescent tree & verify inventory completeness.
    manifest_out = tmp_path / "p7d-backup-manifest.json"
    cli_backup = run_los(
        mini_repo, "backup-manifest",
        "--ui-root", str(roots["ui"]),
        "--materials-root", str(roots["materials"]),
        "--out", str(manifest_out),
    )
    assert cli_backup.returncode == 0, cli_backup.stderr
    manifest = json.loads(manifest_out.read_text(encoding="utf-8"))
    core_paths = {row["path"] for row in manifest["entries"] if row["root"] == "core"}
    assert staged_meta["b6FirstEvidence"] in core_paths, "historical immutable evidence must be inventoried"
    assert staged_meta["b7Evidence"] in core_paths
    assert ".obsidian/plugins/learningos-ui/data.json" in core_paths
    for key in ("b1", "b2", "b3", "b4", "b6", "b7"):
        bid = staged_meta["boards"][key]["id"]
        assert f"boards/atlas/module/{bid}.canvas" in core_paths
        assert f"boards/atlas/.state/module/{bid}.json" in core_paths
        assert f"boards/atlas/.state/module/{bid}.settlement.json" in core_paths

    # 4. Restore into disjoint trees and verify byte + system integrity through actual CLI `backup-verify`.
    restored_root = tmp_path / "p7d-restored"
    _restore_from_inventory(manifest, {
        "core": (mini_repo, restored_root / "core"),
        "ui": (roots["ui"], restored_root / "ui"),
        "materials": (roots["materials"], restored_root / "materials"),
    })
    cli_verify = run_los(
        mini_repo, "backup-verify",
        "--manifest", str(manifest_out),
        "--restored-core", str(restored_root / "core"),
        "--restored-ui", str(restored_root / "ui"),
        "--restored-materials", str(restored_root / "materials"),
    )
    assert cli_verify.returncode == 0, cli_verify.stdout + cli_verify.stderr
    assert json.loads(cli_verify.stdout)["ok"] is True

    # 5. Exercise fresh restored UI controllers & plugin-state restore across every restored state
    #    (distinguishing byte integrity from coherent recovery state and successful restored recovery).
    recover_script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const uiRoot = process.argv[1];
const restoredCore = process.argv[2];
const meta = JSON.parse(process.argv[3]);
const { createSourceModuleLoader } = require(path.join(uiRoot, 'tests/source-module-loader.js'));
const load = createSourceModuleLoader(uiRoot, { obsidian: { Notice: class Notice {} } });
const { AtlasBoardVault } = load('src/infrastructure/atlas-board-vault.ts');
const { BoardController, sidecarPath, settlementJournalPath } = load('src/features/atlas/board-controller.ts');
const { SettingsGatewayRecoveryStore } = load('src/application/gateway-recovery.ts');
const { projectPluginStateForRestore } = load('src/application/plugin-state-restore.ts');

const disk = (rel) => path.join(restoredCore, rel);
const tfile = (rel) => ({ path: rel, extension: rel.split('.').pop() });
const hidden = (rel) => rel.split('/').some((s) => s.startsWith('.'));
const app = {
  vault: {
    getAbstractFileByPath: (rel) => (hidden(rel) || !fs.existsSync(disk(rel)) ? null : tfile(rel)),
    read: async (f) => fs.readFileSync(disk(f.path), 'utf8'),
    create: async () => {},
    createFolder: async () => {},
    process: async (f, fn) => {
      const next = fn(fs.readFileSync(disk(f.path), 'utf8'));
      fs.writeFileSync(disk(f.path), next, 'utf8');
      return next;
    },
    adapter: {
      getBasePath: () => restoredCore,
      exists: async (rel) => fs.existsSync(disk(rel)),
      read: async (rel) => fs.readFileSync(disk(rel), 'utf8'),
      write: async (rel, txt) => fs.writeFileSync(disk(rel), txt, 'utf8'),
      mkdir: async (rel) => fs.mkdirSync(disk(rel), { recursive: true }),
    },
  },
  workspace: { iterateAllLeaves: () => {}, revealLeaf: async () => {}, getLeaf: () => ({ openFile: async () => {} }) },
};

(async () => {
  const ctrl = new BoardController(new AtlasBoardVault(app));

  // b1: before ownership publication -> complete-prepared -> verified
  assert.equal((await ctrl.inspectBoardRecovery(meta.boards.b1)).action, 'complete-prepared');
  assert.equal((await ctrl.openBoard(meta.boards.b1, null)).action, 'opened');
  assert.equal(JSON.parse(fs.readFileSync(disk(settlementJournalPath(meta.boards.b1)), 'utf8')).phase, 'verified');
  assert.equal(JSON.parse(fs.readFileSync(disk(sidecarPath(meta.boards.b1)), 'utf8')).pending_refresh, undefined);

  // b2: after ownership publication -> finalize-verified -> verified
  assert.equal((await ctrl.inspectBoardRecovery(meta.boards.b2)).action, 'finalize-verified');
  assert.equal((await ctrl.openBoard(meta.boards.b2, null)).action, 'opened');
  assert.equal(JSON.parse(fs.readFileSync(disk(settlementJournalPath(meta.boards.b2)), 'utf8')).phase, 'verified');

  // b3: uncertain terminal publication -> completed-journal durability revalidated -> opened
  assert.equal((await ctrl.inspectBoardRecovery(meta.boards.b3)).kind, 'completed-journal');
  assert.equal((await ctrl.openBoard(meta.boards.b3, null)).action, 'opened');

  // b4: failed rollback -> rollback-sidecar -> reverted + diverged-pending-refresh
  assert.equal((await ctrl.inspectBoardRecovery(meta.boards.b4)).action, 'rollback-sidecar');
  const b4Open = await ctrl.openBoard(meta.boards.b4, null);
  assert.equal(b4Open.ok, false);
  assert.equal(b4Open.reasonCode, 'diverged-pending-refresh');
  assert.equal(b4Open.reconcilable, true);
  assert.equal(JSON.parse(fs.readFileSync(disk(settlementJournalPath(meta.boards.b4)), 'utf8')).phase, 'reverted');
  assert.ok(JSON.parse(fs.readFileSync(disk(sidecarPath(meta.boards.b4)), 'utf8')).pending_refresh);

  // b5: malformed sidecar -> fails closed preserving forensic bytes
  const tornBefore = fs.readFileSync(disk(sidecarPath(meta.boards.b5)), 'utf8');
  const b5Open = await ctrl.openBoard(meta.boards.b5, null);
  assert.equal(b5Open.ok, false);
  assert.equal(fs.readFileSync(disk(sidecarPath(meta.boards.b5)), 'utf8'), tornBefore);

  // b6: historical verified journal + preserved immutable evidence #1 + newer pending refresh settles cleanly
  const ev1Before = fs.readFileSync(disk(meta.b6FirstEvidence), 'utf8');
  assert.equal((await ctrl.inspectBoardRecovery(meta.boards.b6)).kind, 'completed-journal');
  // Complete the interrupted refresh to t3 (working board was still t2 -> rollback-before settles cleanly,
  // creating a second immutable evidence file while preserving the first immutable evidence file untouched):
  assert.equal((await ctrl.openBoard(meta.boards.b6, null)).action, 'opened');
  assert.equal(fs.readFileSync(disk(meta.b6FirstEvidence), 'utf8'), ev1Before, 'previous immutable evidence preserved');
  const b6JournalAfter = JSON.parse(fs.readFileSync(disk(settlementJournalPath(meta.boards.b6)), 'utf8'));
  assert.equal(b6JournalAfter.phase, 'verified');
  assert.notEqual(b6JournalAfter.evidence_path, meta.b6FirstEvidence);
  assert.equal(fs.existsSync(disk(b6JournalAfter.evidence_path)), true);

  // b7: sidecar/evidence semantic disagreement refuses despite byte-verified backup!
  const b7SidecarBefore = fs.readFileSync(disk(sidecarPath(meta.boards.b7)), 'utf8');
  const b7Insp = await ctrl.inspectBoardRecovery(meta.boards.b7);
  assert.equal(b7Insp.kind, 'refused');
  assert.equal(b7Insp.reasonCode, 'active-settlement-journal');
  const b7Open = await ctrl.openBoard(meta.boards.b7, null);
  assert.equal(b7Open.ok, false);
  assert.equal(b7Open.reasonCode, 'active-settlement-journal');
  assert.equal(fs.readFileSync(disk(sidecarPath(meta.boards.b7)), 'utf8'), b7SidecarBefore);

  // Missing/corrupt evidence detection on a restored prepared board:
  fs.unlinkSync(disk(meta.b7Evidence));
  const missingEvInsp = await ctrl.inspectBoardRecovery(meta.boards.b7);
  assert.equal(missingEvInsp.kind, 'refused');
  assert.equal(missingEvInsp.reasonCode, 'active-settlement-journal');

  // Restored plugin state: archived Gateway request remains non-executable, and corrupt archive is reported truthfully
  const restoredData = JSON.parse(fs.readFileSync(disk('.obsidian/plugins/learningos-ui/data.json'), 'utf8'));
  const restoreEnv = {
    executableExists: () => false,
    providerIds: new Set(['manual-bundle']),
    stageCriteria: () => null,
    verifyGateway: async () => { throw new Error('archived rows must never be queried as active'); },
    verifyAiPrepare: async () => { throw new Error('archived rows must never be queried as active'); },
  };
  const projectedClean = await projectPluginStateForRestore(restoredData, restoreEnv);
  assert.equal(projectedClean.report.gatewayAction, 'clear');
  assert.equal(projectedClean.settings.gatewayRecovery, null);
  assert.equal(projectedClean.settings.gatewayRecoveryArchive.length, 1);

  const store = new SettingsGatewayRecoveryStore(projectedClean.settings, async () => {});
  assert.equal((await store.load()).kind, 'clear');
  assert.equal(store.replayable(), null);
  assert.equal(store.archivedEntries().length, 1);

  // Corrupt archive restoration reported truthfully as blocked-evidence / malformed (never clean)
  const corruptData = {
    ...restoredData,
    gatewayRecoveryArchive: [{ ...meta.archiveRow, evidence_sha256: 'sha256:' + '0'.repeat(64) }],
  };
  const projectedCorrupt = await projectPluginStateForRestore(corruptData, restoreEnv);
  assert.equal(projectedCorrupt.report.gatewayAction, 'blocked-evidence');
  assert.equal(projectedCorrupt.settings.gatewayRecovery?.restore_blocked, 'malformed');
  assert.ok(projectedCorrupt.report.blocked.some((line) => line.includes('gatewayRecoveryArchive')));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    subprocess.run(
        ["node", "-e", recover_script, str(ui_root), str(restored_root / "core"), json.dumps(staged_meta)],
        check=True, capture_output=True, text=True, timeout=60,
    )

