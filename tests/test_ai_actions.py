"""First provider-independent AI-action vertical slice: garden.shelve."""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from repo_builders import copy_real_contracts

from learning_os.app.ai_actions import AIActionService
from learning_os.app.ai_actions.service import PendingDelivery, ReplayedDelivery
from learning_os.app.commit import commit_proposal
from learning_os.app.context import OpContext
from learning_os.app.handlers.ai import _ai_refusal
from learning_os.domain.ai_errors import (
    ActionPolicyError,
    DeliveryIdempotencyConflict,
    DeliveryValidationError,
    RequestNotFound,
    StaleDeliveryError,
)
from learning_os.domain.codes import IDEMPOTENCY_CONFLICT
from learning_os.domain.failures import TransactionIdempotencyConflict
from learning_os.store.contracts import validate_contract
from learning_os.store.contracts.gateway import (
    GatewayRequestContext,
    gateway_request_context,
    intent_sha256,
)
from learning_os.store.fingerprint import canonical_fingerprint
from learning_os.store.transactions import TransactionFailure, TransactionService, artifact_revision

ROOT = Path(__file__).resolve().parent.parent
FIXED = datetime(2026, 8, 4, 1, 0, tzinfo=UTC)


def write_yaml(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(value, sort_keys=False, allow_unicode=True), encoding="utf-8")


@pytest.fixture()
def ai_repo(mini_repo: Path) -> Path:
    copy_real_contracts(ROOT, mini_repo)
    for rel in (
        "operations/ai-actions/requests",
        "operations/ai-actions/deliveries",
        "operations/ai-actions/garden-state",
        "knowledge/garden",
    ):
        (mini_repo / rel).mkdir(parents=True, exist_ok=True)
    (mini_repo / "knowledge/garden/handwritten-import-registration.md").write_text(
        "# Import registration\n\nThe decorator stores the function during import. #python #optimizer\n",
        encoding="utf-8",
    )
    write_yaml(mini_repo / "operations/ai-actions/relationships.yaml", {
        "schema_version": 1,
        "relationships": [],
    })
    return mini_repo


def service(root: Path) -> AIActionService:
    return AIActionService(root, clock=lambda: FIXED)


def target_id(root: Path) -> str:
    [target] = service(root).list_garden_targets()
    return target["id"]


def make_delivery(root: Path, tmp_path: Path, *, capability: str | None = None):
    app = service(root)
    tid = target_id(root)
    request = app.prepare(
        action_id="garden.shelve",
        target_kind="garden-note",
        target_id=tid,
        provider="manual-bundle",
        request_id="ai-request-test-001",
    )
    source = tmp_path / "approved-delivery"
    (source / "artifacts").mkdir(parents=True)
    (source / "artifacts/transcription.md").write_text(
        "The decorator factory receives the family first; its returned decorator later receives the function.\n",
        encoding="utf-8",
    )
    operations = [
        {
            "capability": capability or "garden.add-transcription",
            "target_id": tid,
            "artifact_ref": "artifacts/transcription.md",
        },
        {
            "capability": "garden.update",
            "target_id": tid,
            "patch": {"title": "Import-Time Registration", "state": "developing"},
        },
        {
            "capability": "relationship.create",
            "payload": {
                "id": "relationship-garden-module-demo",
                "from": {"kind": "garden-note", "id": tid},
                "relation": "supports",
                "to": {"kind": "module", "id": "module-demo"},
            },
        },
    ]
    write_yaml(source / "delivery.yaml", {
        "schema_version": 1,
        "id": "ai-delivery-test-001",
        "type": "ai-action-delivery",
        "request_id": request["id"],
        "action_id": "garden.shelve",
        "status": "ready",
        "producer": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {"user_approved": True, "approved_at": "2026-08-04T01:00:00+00:00"},
        "operations": operations,
        "preconditions": request["preconditions"],
    })
    return app, request, source


def apply_approved_delivery(
    app: AIActionService,
    delivery_id: str,
    *,
    idempotency_key: str | None = None,
    expected_snapshot: str | None = None,
    expected_revisions: dict[str, int] | None = None,
):
    """Exercise the same content-bound authority the public V2 gateway supplies."""
    delivery, directory = app.repository.get_delivery(delivery_id)
    request = app.repository.get_request(str(delivery["request_id"]))
    target_id = str(request["target"]["id"])
    artifact_ids = {target_id}
    artifact_hashes: dict[str, str] = {}
    for operation in delivery["operations"]:
        ref = operation.get("artifact_ref")
        if ref:
            path = directory / str(ref)
            artifact_hashes[str(ref)] = "sha256:" + hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
        if operation["capability"] == "garden.add-transcription":
            artifact_ids.add(f"transcription-{target_id}")
        elif operation["capability"] == "relationship.create":
            artifact_ids.add(str(operation["payload"]["id"]))
        elif operation["capability"] == "unit.material-synthesis.publish":
            record = yaml.safe_load((directory / str(ref)).read_text(encoding="utf-8"))
            artifact_ids.add(str(record["id"]))
    delivery_hash = "sha256:" + hashlib.sha256(
        (directory / "delivery.yaml").read_bytes()
    ).hexdigest()
    expected_revisions = expected_revisions or {
        artifact_id: artifact_revision(app.root, artifact_id)
        for artifact_id in sorted(artifact_ids)
    }
    envelope = {
        "schema_version": 2,
        "request_id": f"apply-{delivery_id}",
        "idempotency_key": idempotency_key or f"apply-{delivery_id}",
        "capability": "ai-action.delivery.apply",
        "channel": "operator",
        "expected_snapshot": expected_snapshot or f"sha256:{canonical_fingerprint(app.root)}",
        "expected_revisions": expected_revisions,
        "approval": {
            "kind": "approved-delivery",
            "subject_sha256": "sha256:" + "0" * 64,
        },
        "payload": {
            "delivery_id": delivery_id,
            "delivery_sha256": delivery_hash,
            "artifact_sha256": artifact_hashes,
        },
    }
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    context = GatewayRequestContext(
        request_id=envelope["request_id"],
        idempotency_key=envelope["idempotency_key"],
        capability=envelope["capability"],
        channel=envelope["channel"],
        intent_sha256=envelope["approval"]["subject_sha256"],
        approval_kind="approved-delivery",
        approval_subject_sha256=envelope["approval"]["subject_sha256"],
    )
    with gateway_request_context(context):
        # The service's own steps around the pipeline's commit step (SPEC
        # §12 R5, (be)): service-level failures stay AIActionErrors here.
        pending = app.apply_delivery_proposal(
            delivery_id,
            delivery_sha256=delivery_hash,
            artifact_sha256=artifact_hashes,
            expected_snapshot=envelope["expected_snapshot"],
            expected_revisions=expected_revisions,
        )
        if isinstance(pending, ReplayedDelivery):
            return pending.result
        assert isinstance(pending, PendingDelivery)
        ctx = OpContext(root=app.root, operation="ai-action.delivery.apply",
                        channel="operator", invocation="command",
                        gateway=context)
        outcome = commit_proposal(ctx, pending.proposal)
        assert outcome.code == 0, outcome.issues
        return app.apply_delivery_receipt(outcome.confirmation, pending.touched_base)


def test_registry_and_manifest_projection_are_additive(ai_repo: Path):
    app = service(ai_repo)
    assert [row["id"] for row in app.list_actions()] == [
        "garden.shelve", "unit.compare-materials",
    ]
    projection = app.manifest_projection()
    assert projection["ai_actions"]["contract_version"] == 1
    adapters = projection["ai_actions"]["provider_adapters"]
    # The projection is additive: consumers key on id + available, and the
    # adapter identity travels alongside the provider name.
    assert adapters[0]["id"] == "manual-bundle"
    assert adapters[0]["available"] is True
    assert adapters[0]["adapter"] == "manual-bundle"
    assert {row["id"]: row["available"] for row in adapters} == {
        "manual-bundle": True, "claude": False, "chatgpt": False,
    }
    assert projection["garden_entries"][0]["type"] == "garden-note"


def test_prepare_writes_exact_bounded_bundle_without_external_repository_access(
    ai_repo: Path,
):
    app = service(ai_repo)
    tid = target_id(ai_repo)
    request = app.prepare(
        action_id="garden.shelve", target_kind="garden-note", target_id=tid,
        request_id="ai-request-bounded",
    )
    bundle = app.repository.request_dir(request["id"])
    assert (bundle / "request.yaml").is_file()
    assert (bundle / "context.md").is_file()
    assert (bundle / "attachments/handwritten-import-registration.md").is_file()
    assert (bundle / "allowed-capabilities.json").is_file()
    allowed = (bundle / "allowed-capabilities.json").read_text(encoding="utf-8")
    assert "repository.read-external" not in allowed
    assert request["confidentiality"] == {
        "classification": "private",
        "external_repository_access": False,
    }
    assert request["preconditions"]["snapshot_id"].startswith("sha256:")


def test_forbidden_capability_is_rejected_and_import_cleaned(ai_repo: Path, tmp_path: Path):
    app, _request, source = make_delivery(ai_repo, tmp_path, capability="artifact.delete")
    with pytest.raises(DeliveryValidationError):
        app.import_delivery(source)
    assert not app.repository.delivery_dir("ai-delivery-test-001").exists()


def test_malformed_delivery_yaml_is_a_named_refusal(ai_repo: Path, tmp_path: Path):
    """Invalid provider YAML is refused naming the file, not a parser traceback
    citing "<unicode string>" (synthetic authoring campaign D3)."""
    app, _request, source = make_delivery(ai_repo, tmp_path)
    (source / "delivery.yaml").write_text(
        "id: ai-delivery-test-001\nproducer: {provider: manual, adapter: manual\n"
        "preconditions:\n  snapshot_id: x\n", encoding="utf-8")
    with pytest.raises(DeliveryValidationError, match="delivery.yaml is not valid YAML"):
        app.import_delivery(source)
    assert not app.repository.delivery_dir("ai-delivery-test-001").exists()


def test_stale_delivery_is_rejected(ai_repo: Path, tmp_path: Path):
    app, _request, source = make_delivery(ai_repo, tmp_path)
    note = ai_repo / "knowledge/garden/handwritten-import-registration.md"
    note.write_text(note.read_text(encoding="utf-8") + "\nChanged after preparation.\n", encoding="utf-8")
    with pytest.raises(StaleDeliveryError):
        app.import_delivery(source)
    assert not app.repository.delivery_dir("ai-delivery-test-001").exists()


def test_full_round_trip_preserves_original_and_commits_receipt(ai_repo: Path, tmp_path: Path):
    original = ai_repo / "knowledge/garden/handwritten-import-registration.md"
    before = hashlib.sha256(original.read_bytes()).hexdigest()
    app, request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    assert app.request_status(request["id"])["status"] == "delivery-ready"
    receipt = apply_approved_delivery(app, delivery["id"])
    assert hashlib.sha256(original.read_bytes()).hexdigest() == before
    assert receipt["status"] == "committed"
    assert receipt["schema_version"] == 2
    assert receipt["capability"] == "ai-action.delivery.apply"
    assert receipt["request"]["approval"]["kind"] == "approved-delivery"
    assert {row["capability"] for row in receipt["authority"]["grants"]} == {
        "ai-action.delivery.apply", "garden.add-transcription", "garden.update",
        "relationship.create",
    }
    assert receipt["snapshot_before"] != receipt["snapshot_after"]
    assert receipt["metadata"]["deleted_ids"] == []
    assert receipt["receipt_path"].startswith("operations/transactions/")
    assert (ai_repo / receipt["receipt_path"]).is_file()
    validate_contract(
        ai_repo,
        "transaction-receipt.schema.json",
        yaml.safe_load((ai_repo / receipt["receipt_path"]).read_text(encoding="utf-8")),
        label="AI transaction receipt",
    )
    assert artifact_revision(ai_repo, target_id(ai_repo)) == 1
    assert (ai_repo / f"knowledge/garden/transcriptions/{target_id(ai_repo)}.md").is_file()
    state = yaml.safe_load(app.repository.state_path(target_id(ai_repo)).read_text())
    assert state["title"] == "Import-Time Registration"
    assert state["state"] == "developing"
    relations = yaml.safe_load((ai_repo / "operations/ai-actions/relationships.yaml").read_text())
    assert relations["relationships"][0]["to"]["id"] == "module-demo"
    request_state = app.request_status(request["id"])
    assert request_state["status"] == "completed"
    assert request_state["receipt_id"] == receipt["id"]
    manifest = json.loads((ai_repo / "generated/manifest.json").read_text(encoding="utf-8"))
    assert manifest["ai_actions"]["requests"][0]["status"] == "completed"
    assert manifest["garden_entries"][0]["transcription_path"].startswith(
        "knowledge/garden/transcriptions/"
    )


def test_replay_refuses_a_delegated_grant_its_bound_delivery_never_used(
    ai_repo: Path, tmp_path: Path
):
    """A tampered receipt cannot buy a domain grant its own delivery never proves.

    ``ai-action.delivery.apply`` may legitimately delegate to several domain
    capabilities, but only the ones its hash-verified delivery actually named
    as operations. Appending a real, catalogue-valid grant for a capability
    this delivery never used (here ``unit.material-synthesis.publish``, which
    the ``garden.shelve`` delivery in ``make_delivery`` never names) must be
    refused on replay, never accepted because the grant happens to be real.
    """
    app, request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    tid = target_id(ai_repo)
    snapshot = f"sha256:{canonical_fingerprint(ai_repo)}"
    revisions = {
        artifact_id: artifact_revision(ai_repo, artifact_id)
        for artifact_id in (
            tid, f"transcription-{tid}", "relationship-garden-module-demo",
        )
    }
    receipt = apply_approved_delivery(
        app, delivery["id"], expected_snapshot=snapshot, expected_revisions=revisions,
    )
    receipt_path = ai_repo / receipt["receipt_path"]
    on_disk = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    on_disk["authority"]["grants"].append({
        "capability": "unit.material-synthesis.publish",
        "declared_writes": list(app.capability_definitions()["unit.material-synthesis.publish"].writes),
    })
    receipt_path.write_text(yaml.safe_dump(on_disk, sort_keys=False), encoding="utf-8")

    # An exact retry must reuse the identical intent — the same explicit
    # expected_snapshot and expected_revisions the first call bound its
    # approval to — so this call reaches replay-evidence validation rather
    # than a stale-intent refusal.
    with pytest.raises(DeliveryValidationError, match="does not prove"):
        apply_approved_delivery(
            app, delivery["id"], expected_snapshot=snapshot, expected_revisions=revisions,
        )


def test_an_untampered_ai_action_replay_still_returns_its_original_receipt(
    ai_repo: Path, tmp_path: Path
):
    """Proving delegation must not break the legitimate exact retry.

    Delegated grants are now re-derived by re-reading the bound delivery, so
    this pins the other side of that change: an untouched receipt still
    replays, returns the same transaction, and re-runs nothing.
    """
    app, _request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    tid = target_id(ai_repo)
    snapshot = f"sha256:{canonical_fingerprint(ai_repo)}"
    revisions = {
        artifact_id: artifact_revision(ai_repo, artifact_id)
        for artifact_id in (
            tid, f"transcription-{tid}", "relationship-garden-module-demo",
        )
    }
    first = apply_approved_delivery(
        app, delivery["id"], expected_snapshot=snapshot, expected_revisions=revisions,
    )
    replayed = apply_approved_delivery(
        app, delivery["id"], expected_snapshot=snapshot, expected_revisions=revisions,
    )
    assert replayed["id"] == first["id"]
    assert replayed["receipt_path"] == first["receipt_path"]
    assert artifact_revision(ai_repo, tid) == 1, "an exact replay must not re-apply the write"


def test_replay_refuses_a_receipt_repointed_at_another_real_delivery(
    ai_repo: Path, tmp_path: Path
):
    """Naming a real delivery is not the same as naming *this* one.

    ``metadata.delivery_id`` is part of the evidence under review, so a
    tampered receipt could point at a different, genuinely-present delivery
    whose operations carry the capability it wants proven — every hash would
    check out. The delivery's request must therefore match the request record
    this transaction actually wrote.
    """
    app, _request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    tid = target_id(ai_repo)
    snapshot = f"sha256:{canonical_fingerprint(ai_repo)}"
    revisions = {
        artifact_id: artifact_revision(ai_repo, artifact_id)
        for artifact_id in (
            tid, f"transcription-{tid}", "relationship-garden-module-demo",
        )
    }
    receipt = apply_approved_delivery(
        app, delivery["id"], expected_snapshot=snapshot, expected_revisions=revisions,
    )

    # A second, genuinely-present delivery belonging to a different request.
    other_dir = app.repository.delivery_dir("ai-delivery-other-001")
    shutil.copytree(app.repository.delivery_dir(delivery["id"]), other_dir)
    other = yaml.safe_load((other_dir / "delivery.yaml").read_text(encoding="utf-8"))
    other["id"] = "ai-delivery-other-001"
    other["request_id"] = "ai-request-other-001"
    write_yaml(other_dir / "delivery.yaml", other)

    receipt_path = ai_repo / receipt["receipt_path"]
    on_disk = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    on_disk["metadata"]["delivery_id"] = "ai-delivery-other-001"
    on_disk["metadata"]["approved_delivery"]["delivery_sha256"] = "sha256:" + hashlib.sha256(
        (other_dir / "delivery.yaml").read_bytes()
    ).hexdigest()
    receipt_path.write_text(yaml.safe_dump(on_disk, sort_keys=False), encoding="utf-8")

    with pytest.raises(DeliveryValidationError, match="different request"):
        apply_approved_delivery(
            app, delivery["id"], expected_snapshot=snapshot, expected_revisions=revisions,
        )


def test_replay_refuses_a_receipt_naming_an_unsafe_delivery_id(
    ai_repo: Path, tmp_path: Path
):
    """An id the schema allows but the repository refuses must fail closed.

    The receipt schema's `safeArtifactId` accepts a two-character id, while
    the exchange-identifier rule requires three. Resolving it therefore raises
    an AI-action error from inside replay-evidence validation, which must
    surface as an ordinary typed refusal rather than escaping the gateway as
    an unhandled traceback.
    """
    app, _request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    tid = target_id(ai_repo)
    snapshot = f"sha256:{canonical_fingerprint(ai_repo)}"
    revisions = {
        artifact_id: artifact_revision(ai_repo, artifact_id)
        for artifact_id in (
            tid, f"transcription-{tid}", "relationship-garden-module-demo",
        )
    }
    receipt = apply_approved_delivery(
        app, delivery["id"], expected_snapshot=snapshot, expected_revisions=revisions,
    )
    receipt_path = ai_repo / receipt["receipt_path"]
    on_disk = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    on_disk["metadata"]["delivery_id"] = "ab"
    receipt_path.write_text(yaml.safe_dump(on_disk, sort_keys=False), encoding="utf-8")

    with pytest.raises(DeliveryValidationError, match="cannot re-verify the delivery"):
        apply_approved_delivery(
            app, delivery["id"], expected_snapshot=snapshot, expected_revisions=revisions,
        )


def test_import_rolls_back_delivery_if_request_transition_fails(
    ai_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    app, request, source = make_delivery(ai_repo, tmp_path)
    request_path = app.repository.request_path(request["id"])
    before = request_path.read_bytes()

    def fail_update(_request):
        raise OSError("synthetic request update failure")

    monkeypatch.setattr(app.repository, "update_request", fail_update)
    with pytest.raises(OSError, match="synthetic request update failure"):
        app.import_delivery(source)

    assert request_path.read_bytes() == before
    assert not app.repository.delivery_dir("ai-delivery-test-001").exists()


# --------------------------------------------------------------- regressions
# Each test below pins one defect found in the 2026-08-04 audit of this slice.

def test_garden_identity_does_not_depend_on_sibling_files(ai_repo: Path):
    """Adding an unrelated note must never rename an already-shelved one.

    Identity keys garden-state, transcriptions, receipts and relationship
    endpoints; a positional id silently orphans all of them.
    """
    app = service(ai_repo)
    before = target_id(ai_repo)
    nested = ai_repo / "knowledge/garden/topic"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "handwritten-import-registration.md").write_text(
        "# Unrelated\n\nDifferent note that happens to share a stem.\n", encoding="utf-8")
    ids = {row["path"]: row["id"] for row in app.list_garden_targets()}
    assert ids["knowledge/garden/handwritten-import-registration.md"] == before
    assert len(set(ids.values())) == 2


def test_unrelated_repository_edit_does_not_invalidate_a_delivery(ai_repo: Path, tmp_path: Path):
    """Staleness is scoped to the target, not to the whole repository."""
    app, _request, source = make_delivery(ai_repo, tmp_path)
    note = ai_repo / "knowledge/notes/mathematics/note-demo.md"
    note.write_text(note.read_text(encoding="utf-8") + "\nAn unrelated sentence.\n",
                    encoding="utf-8")
    delivery = app.import_delivery(source)
    receipt = apply_approved_delivery(app, delivery["id"])
    assert receipt["status"] == "committed"


def test_core_refuses_a_provider_with_no_available_adapter(ai_repo: Path):
    """The adapter boundary is enforced by the core, not only by the UI."""
    app = service(ai_repo)
    with pytest.raises(ActionPolicyError, match="no available adapter"):
        app.prepare(action_id="garden.shelve", target_kind="garden-note",
                    target_id=target_id(ai_repo), provider="claude",
                    request_id="ai-request-no-adapter")


def test_prepare_defaults_absent_provider_to_manual_bundle(ai_repo: Path):
    """The schema default survives entry paths that pass no provider."""
    app = service(ai_repo)
    request = app.prepare(
        action_id="garden.shelve", target_kind="garden-note",
        target_id=target_id(ai_repo), provider=None,
        request_id="ai-request-default-provider")
    assert request["provider"] == {
        "preferred": "manual-bundle", "adapter": "manual-bundle"}
    with pytest.raises(ActionPolicyError, match="not supported"):
        app.prepare(
            action_id="garden.shelve", target_kind="garden-note",
            target_id=target_id(ai_repo), provider="",
            request_id="ai-request-empty-provider")


def test_commit_idempotency_conflict_stays_typed(ai_repo: Path):
    """A commit-time idempotency conflict keeps its typed gateway refusal."""
    translated = AIActionService._translate_commit_failure(
        TransactionIdempotencyConflict("repeat commit under a new envelope"))
    assert isinstance(translated, DeliveryIdempotencyConflict)
    assert _ai_refusal(translated) == (IDEMPOTENCY_CONFLICT, False)


def test_registry_drives_implementation_status(ai_repo: Path):
    """A registered but unbuilt action refuses from contract data, not a literal."""
    write_yaml(ai_repo / "system/contracts/ai-actions/resource.place.yaml", {
        "schema_version": 1, "id": "resource.place", "title": "Place with AI",
        "target_kinds": ["garden-note"], "interaction_mode": "discussion",
        "context_selection": "exact", "status": "planned",
        "supported_providers": ["manual-bundle"],
        "allowed_capabilities": ["relationship.create"], "forbidden_capabilities": [],
    })
    app = service(ai_repo)
    assert "resource.place" in [row["id"] for row in app.list_actions()]
    with pytest.raises(ActionPolicyError, match="declared planned"):
        app.prepare(action_id="resource.place", target_kind="garden-note",
                    target_id=target_id(ai_repo), request_id="ai-request-planned")


def test_reshelving_will_not_silently_replace_a_transcription(ai_repo: Path, tmp_path: Path):
    """A second reading of the same seed must supersede explicitly and be receipted."""
    app, _request, source = make_delivery(ai_repo, tmp_path)
    apply_approved_delivery(app, app.import_delivery(source)["id"])
    tid = target_id(ai_repo)
    transcription = ai_repo / f"knowledge/garden/transcriptions/{tid}.md"
    first = transcription.read_text(encoding="utf-8")

    second = tmp_path / "second-delivery"
    (second / "artifacts").mkdir(parents=True)
    (second / "artifacts/transcription.md").write_text("A revised reading.\n", encoding="utf-8")
    request2 = app.prepare(action_id="garden.shelve", target_kind="garden-note",
                           target_id=tid, provider="manual-bundle",
                           request_id="ai-request-test-002")
    body = {
        "schema_version": 1, "id": "ai-delivery-test-002", "type": "ai-action-delivery",
        "request_id": request2["id"], "action_id": "garden.shelve", "status": "ready",
        "producer": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {"user_approved": True, "approved_at": "2026-08-04T01:00:00+00:00"},
        "operations": [{"capability": "garden.add-transcription", "target_id": tid,
                        "artifact_ref": "artifacts/transcription.md"}],
        "preconditions": request2["preconditions"],
    }
    write_yaml(second / "delivery.yaml", body)
    with pytest.raises(DeliveryValidationError, match="already exists"):
        apply_approved_delivery(app, app.import_delivery(second)["id"])
    assert transcription.read_text(encoding="utf-8") == first

    third = tmp_path / "third-delivery"
    shutil.copytree(second, third)
    body["id"] = "ai-delivery-test-003"
    body["operations"][0]["supersedes"] = f"transcription-{tid}"
    write_yaml(third / "delivery.yaml", body)
    receipt = apply_approved_delivery(app, app.import_delivery(third)["id"])
    assert receipt["metadata"]["superseded_ids"] == [f"transcription-{tid}"]
    assert "A revised reading." in transcription.read_text(encoding="utf-8")


@pytest.mark.parametrize("planted", ["fifo", "link"])
def test_delivery_with_fifo_or_symlink_is_refused_before_staging(ai_repo: Path, tmp_path: Path, planted: str):
    """Non-regular bundle entries are refused by the admission layer itself.

    A rejected delivery leaves no published record, no request-state change
    and no abandoned quarantine directory.
    """
    import os

    app, request, source = make_delivery(ai_repo, tmp_path, capability="artifact.delete")
    before = (ai_repo / "operations/ai-actions/requests/ai-request-test-001/request.yaml").read_bytes()
    if planted == "fifo":
        os.mkfifo(source / "artifacts/stalled.fifo")
    else:
        (source / "artifacts/shortcut.md").symlink_to(source / "artifacts/transcription.md")
    with pytest.raises(DeliveryValidationError, match="regular file|symbolic links"):
        app.import_delivery(source)
    assert not app.repository.delivery_dir("ai-delivery-test-001").exists()
    assert list(app.repository.deliveries.glob("*")) == []
    assert not any(app.repository.quarantine.glob("*"))
    assert (ai_repo / "operations/ai-actions/requests/ai-request-test-001/request.yaml").read_bytes() == before


def test_rejected_delivery_never_lands_in_the_deliveries_directory(ai_repo: Path, tmp_path: Path):
    """Untrusted provider output is quarantined until it validates."""
    app, _request, source = make_delivery(ai_repo, tmp_path, capability="artifact.delete")
    with pytest.raises(DeliveryValidationError):
        app.import_delivery(source)
    assert not app.repository.delivery_dir("ai-delivery-test-001").exists()
    assert list(app.repository.deliveries.glob("*")) == []
    assert not any(app.repository.quarantine.glob("*"))


def test_a_delivery_without_relations_leaves_the_registry_byte_identical(
        ai_repo: Path, tmp_path: Path):
    """An untouched authored file must not be re-serialised by an unrelated apply."""
    registry = ai_repo / "operations/ai-actions/relationships.yaml"
    registry.write_text(
        "schema_version: 1\n"
        "# hand-written comment that a YAML round-trip would destroy\n"
        "relationships:\n"
        "  - id: relationship-authored-by-hand\n"
        "    from: {kind: note, id: note-demo}\n"
        "    relation: supports\n"
        "    to: {kind: module, id: module-demo}\n",
        encoding="utf-8")
    before = registry.read_bytes()

    app = service(ai_repo)
    tid = target_id(ai_repo)
    request = app.prepare(action_id="garden.shelve", target_kind="garden-note",
                          target_id=tid, provider="manual-bundle",
                          request_id="ai-request-no-relations")
    source = tmp_path / "no-relation-delivery"
    (source / "artifacts").mkdir(parents=True)
    (source / "artifacts/t.md").write_text("Transcribed.\n", encoding="utf-8")
    write_yaml(source / "delivery.yaml", {
        "schema_version": 1, "id": "ai-delivery-no-relations",
        "type": "ai-action-delivery", "request_id": request["id"],
        "action_id": "garden.shelve", "status": "ready",
        "producer": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {"user_approved": True, "approved_at": "2026-08-04T01:00:00+00:00"},
        "operations": [{"capability": "garden.add-transcription", "target_id": tid,
                        "artifact_ref": "artifacts/t.md"}],
        "preconditions": request["preconditions"],
    })
    receipt = apply_approved_delivery(app, app.import_delivery(source)["id"])
    assert receipt["status"] == "committed"
    assert registry.read_bytes() == before


def test_capability_write_scope_is_enforced_from_the_contract(ai_repo: Path, tmp_path: Path):
    """Hard rule 12's post-action scope check refuses an out-of-scope write."""
    contract = ai_repo / "system/contracts/capabilities.yaml"
    value = yaml.safe_load(contract.read_text(encoding="utf-8"))
    value["domain_capabilities"]["garden.add-transcription"]["writes"] = ["knowledge/elsewhere/"]
    write_yaml(contract, value)
    app, _request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    with pytest.raises(DeliveryValidationError, match="may not write"):
        apply_approved_delivery(app, delivery["id"])
    assert not (ai_repo / f"knowledge/garden/transcriptions/{target_id(ai_repo)}.md").exists()


def test_garden_state_bookkeeping_is_not_exempt_from_its_declared_scope(
        ai_repo: Path, tmp_path: Path):
    """garden.update's only destination must be checked, not blanket-exempted."""
    contract = ai_repo / "system/contracts/capabilities.yaml"
    value = yaml.safe_load(contract.read_text(encoding="utf-8"))
    value["domain_capabilities"]["garden.update"]["writes"] = [
        "operations/ai-actions/somewhere-else/"
    ]
    write_yaml(contract, value)
    app, _request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    with pytest.raises(DeliveryValidationError, match="garden.update may not write"):
        apply_approved_delivery(app, delivery["id"])
    assert not any(app.repository.garden_state.glob("*.yaml"))


def test_approved_delivery_request_status_uses_the_outer_capability_scope(
        ai_repo: Path, tmp_path: Path):
    contract = ai_repo / "system/contracts/capabilities.yaml"
    value = yaml.safe_load(contract.read_text(encoding="utf-8"))
    value["commands"]["ai-action.delivery.apply"]["writes"] = [
        "operations/ai-actions/somewhere-else/**"
    ]
    write_yaml(contract, value)
    app, _request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    with pytest.raises(DeliveryValidationError, match="ai-action.delivery.apply may not write"):
        apply_approved_delivery(app, delivery["id"])
    assert not (
        ai_repo / f"knowledge/garden/transcriptions/{target_id(ai_repo)}.md"
    ).exists()


def test_approved_delivery_stages_only_hash_verified_artifact_bytes(
        ai_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, _request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    _record, directory = app.repository.get_delivery(delivery["id"])
    artifact = directory / "artifacts/transcription.md"
    approved_bytes = artifact.read_bytes()
    captured: dict[Path, str | bytes] = {}

    original_target_check = app._assert_target_unchanged
    target_checks = 0

    def mutate_after_verified_read(request, *, repo=None):
        nonlocal target_checks
        target = original_target_check(request, repo=repo)
        target_checks += 1
        if target_checks == 1:
            artifact.write_bytes(b"unapproved race content\n")
        return target

    original_scope_check = app._assert_in_scope

    def restore_before_final_hash(capability, path, scopes=None):
        artifact.write_bytes(approved_bytes)
        return original_scope_check(capability, path, scopes)

    def stop_before_write(_service, **kwargs):
        captured.update(kwargs["writes"])
        raise TransactionFailure("synthetic stop before write")

    monkeypatch.setattr(app, "_assert_target_unchanged", mutate_after_verified_read)
    monkeypatch.setattr(app, "_assert_in_scope", restore_before_final_hash)
    monkeypatch.setattr(TransactionService, "commit", stop_before_write)

    with pytest.raises(DeliveryValidationError, match="synthetic stop before write"):
        apply_approved_delivery(app, delivery["id"])
    transcription = next(
        content for path, content in captured.items()
        if "transcriptions" in path.parts
    )
    assert "The decorator factory receives the family first" in str(transcription)
    assert "unapproved race content" not in str(transcription)


def test_garden_update_fields_are_enforced_from_the_catalogue(
        ai_repo: Path, tmp_path: Path):
    app, _request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    contract = ai_repo / "system/contracts/capabilities.yaml"
    value = yaml.safe_load(contract.read_text(encoding="utf-8"))
    value["domain_capabilities"]["garden.update"]["allowed_fields"] = ["title"]
    write_yaml(contract, value)
    with pytest.raises(DeliveryValidationError, match="forbidden fields.*state"):
        apply_approved_delivery(app, delivery["id"])

def test_ai_bundle_locks_current_manifest_contract(ai_repo: Path):
    from learning_os.store.contracts.manifest_contract import declared_version

    app = service(ai_repo)
    request = app.prepare(
        action_id="garden.shelve",
        target_kind="garden-note",
        target_id=target_id(ai_repo),
        provider="manual-bundle",
        request_id="ai-request-contract-lock",
    )

    lock = json.loads(
        (
            app.repository.request_dir(request["id"])
            / "contract-lock.json"
        ).read_text(encoding="utf-8")
    )

    assert (
        lock["manifest_contract_version"]
        == declared_version(ai_repo)
    )


def test_prepare_refuses_a_request_id_the_manifest_cannot_publish(ai_repo: Path):
    """A caller id outside the ai-request pattern is refused pre-persist (JF-08)."""
    from learning_os.store.ai_actions.support import REQUEST_ID_PATTERN

    app = service(ai_repo)
    requests_dir = ai_repo / "operations/ai-actions/requests"
    before = sorted(p.name for p in requests_dir.iterdir())
    with pytest.raises(DeliveryValidationError, match="does not match"):
        app.prepare(action_id="garden.shelve", target_kind="garden-note",
                    target_id=target_id(ai_repo), provider="manual-bundle",
                    request_id="my-request-1")
    assert sorted(p.name for p in requests_dir.iterdir()) == before
    # The enforced pattern is the manifest schema's, read from the declaration
    # so a contract bump cannot silently desync the two copies.
    contract = yaml.safe_load(
        (ai_repo / "system/contracts/manifest-contract.yaml").read_text(encoding="utf-8"))
    schema = json.loads((ai_repo / contract["schema_path"]).read_text(encoding="utf-8"))
    assert schema["$defs"]["aiRequest"]["properties"]["id"]["pattern"] == REQUEST_ID_PATTERN


def _defective_delivery(root: Path, tmp_path: Path, name: str, body: dict):
    """Prepare a request and stage a hand-authored (defective) delivery dir."""
    app = service(root)
    tid = target_id(root)
    request = app.prepare(
        action_id="garden.shelve", target_kind="garden-note", target_id=tid,
        provider="manual-bundle", request_id=f"ai-request-{name}")
    source = tmp_path / name
    (source / "artifacts").mkdir(parents=True)
    (source / "artifacts/transcription.md").write_text("reading\n", encoding="utf-8")
    write_yaml(source / "delivery.yaml", {"request_id": request["id"], **body})
    return app, request, source


def test_import_reports_every_shape_problem_in_one_round(ai_repo: Path, tmp_path: Path):
    """A hand-authored delivery learns all its defects at once (JF-07)."""
    app, _request, source = _defective_delivery(
        ai_repo, tmp_path, "jf07a", {"id": "ai-delivery-jf07a"})
    with pytest.raises(DeliveryValidationError) as caught:
        app.import_delivery(source)
    message = str(caught.value)
    for marker in ("ai-action-delivery", "action_id", "producer.adapter",
                   "preconditions", "user_approved", "operation"):
        assert marker in message, message


def test_adapter_mismatch_names_both_sides_of_the_asymmetry(ai_repo: Path, tmp_path: Path):
    """The delivery says producer, the request says provider (JF-07)."""
    app, request, source = _defective_delivery(ai_repo, tmp_path, "jf07b", {
        "id": "ai-delivery-jf07b", "schema_version": 1,
        "type": "ai-action-delivery", "action_id": "garden.shelve",
        # Request-style key on purpose: the delivery-side field is `producer`.
        "provider": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {"user_approved": True},
        "operations": [{"capability": "garden.add-transcription",
                        "target_id": target_id(ai_repo),
                        "artifact_ref": "artifacts/transcription.md"}],
    })
    body = yaml.safe_load((source / "delivery.yaml").read_text())
    body["preconditions"] = request["preconditions"]
    write_yaml(source / "delivery.yaml", body)
    with pytest.raises(DeliveryValidationError, match="producer\\.adapter"):
        app.import_delivery(source)
    with pytest.raises(DeliveryValidationError) as caught:
        app.import_delivery(source)
    assert "provider.adapter" in str(caught.value)


def test_missing_delivery_identities_name_their_fields(ai_repo: Path, tmp_path: Path):
    app = service(ai_repo)
    tid = target_id(ai_repo)
    request = app.prepare(
        action_id="garden.shelve", target_kind="garden-note", target_id=tid,
        provider="manual-bundle", request_id="ai-request-jf07c")
    no_id = tmp_path / "jf07c-no-id"
    no_id.mkdir()
    write_yaml(no_id / "delivery.yaml",
               {"request_id": request["id"], "type": "ai-action-delivery"})
    with pytest.raises(DeliveryValidationError, match="non-empty id"):
        app.import_delivery(no_id)
    no_request = tmp_path / "jf07c-no-request"
    no_request.mkdir()
    write_yaml(no_request / "delivery.yaml",
               {"id": "ai-delivery-jf07c", "type": "ai-action-delivery"})
    with pytest.raises(DeliveryValidationError, match="request_id"):
        app.import_delivery(no_request)


def test_validator_names_a_persisted_bundle_with_a_bad_request_id(ai_repo: Path):
    """A hand-made bundle id outside the pattern is an error naming it (JF-08)."""
    from learning_os.derive.validation import validate
    from learning_os.store.loader import load_repo

    bundle = ai_repo / "operations/ai-actions/requests/my-request-1/request.yaml"
    write_yaml(bundle, {"id": "my-request-1", "type": "ai-action-request"})
    errors = [i for i in validate(load_repo(ai_repo)) if i.code == "AI-REQUEST-ID"]
    assert len(errors) == 1
    assert "my-request-1" in errors[0].message
    assert "request.yaml" in errors[0].path
    write_yaml(bundle, {"id": "ai-request-ok-1", "type": "ai-action-request"})
    codes = [i.code for i in validate(load_repo(ai_repo))]
    assert "AI-REQUEST-ID" not in codes


def test_overnight_transcription_without_artifact_is_rejected_at_import(ai_repo, tmp_path):
    app, _, source = make_delivery(ai_repo, tmp_path)
    path = source / "delivery.yaml"
    delivery = yaml.safe_load(path.read_text())
    delivery["operations"][0].pop("artifact_ref")
    write_yaml(path, delivery)
    with pytest.raises(DeliveryValidationError, match="requires artifact_ref"):
        app.import_delivery(source)


def test_overnight_typed_commit_failures_are_not_validation_errors():
    from learning_os.domain.failures import (
        PostCommitFailure,
        ProjectionFailure,
        TransactionPublicationUncertain,
        TransactionRollbackIncomplete,
    )
    for failure in (PostCommitFailure, ProjectionFailure, TransactionPublicationUncertain, TransactionRollbackIncomplete):
        # Allocate without the constructor: only exception identity is relevant here.
        exc = failure.__new__(failure)
        assert AIActionService._translate_commit_failure(exc) is None


def test_overnight_prepare_loads_the_repo_once(ai_repo, monkeypatch):
    from learning_os.app.ai_actions import service as module
    tid = target_id(ai_repo)
    original = module.load_repo
    calls = []
    def counted(root):
        calls.append(root)
        return original(root)
    monkeypatch.setattr(module, "load_repo", counted)
    service(ai_repo).prepare(action_id="garden.shelve", target_kind="garden-note", target_id=tid)
    assert len(calls) == 1


def test_overnight_delivery_records_shared_ledgers_in_session(ai_repo, tmp_path, monkeypatch):
    from learning_os.store.session_ledger import load_session_ledger
    monkeypatch.setenv("LOS_SESSION_ID", "overnight-ai-ledger")
    app, _, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    apply_approved_delivery(app, delivery["id"])
    ledger = load_session_ledger(ai_repo)
    assert "operations/transactions/revisions.yaml" in ledger["paths"]
    assert "operations/transactions/idempotency.yaml" in ledger["paths"]


def test_approved_delivery_exposes_manifest_only_after_receipt(
    ai_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Approval-path parity: the AI delivery publisher shares the
    receipt-before-manifest rule with the ordinary gateway."""
    from learning_os.app.projection import publish_with_paths

    app, _request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    publish_with_paths(ai_repo)
    previous = (ai_repo / "generated/manifest.json").read_bytes()
    seen: dict[str, bytes] = {}
    real_write = TransactionService._write_receipt

    def recording_write(self, run, metadata):
        seen["manifest"] = (ai_repo / "generated/manifest.json").read_bytes()
        return real_write(self, run, metadata)

    monkeypatch.setattr(TransactionService, "_write_receipt", recording_write)
    result = apply_approved_delivery(app, delivery["id"])
    assert result is not None
    assert seen["manifest"] == previous, (
        "approved delivery exposed its manifest before the receipt")
    assert (ai_repo / "generated/manifest.json").read_bytes() != previous


def test_approved_delivery_failed_exposure_stays_committed_and_replays_once(
    ai_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Exposure failure after a durable receipt: committed, pending, replay-safe."""
    from learning_os.app import projection as projection_module
    from learning_os.app.projection import publish_with_paths
    from learning_os.app.projection_readiness import settlement_ready
    from learning_os.domain.failures import PostCommitFailure

    app, _request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    publish_with_paths(ai_repo)
    previous = (ai_repo / "generated/manifest.json").read_bytes()
    tid = target_id(ai_repo)
    snapshot = f"sha256:{canonical_fingerprint(ai_repo)}"
    revisions = {
        artifact_id: artifact_revision(ai_repo, artifact_id)
        for artifact_id in (
            tid, f"transcription-{tid}", "relationship-garden-module-demo",
        )
    }

    def failing_write(repo, outputs):
        raise OSError("injected exposure failure")

    monkeypatch.setattr(projection_module, "write_outputs", failing_write)
    with pytest.raises(PostCommitFailure) as caught:
        apply_approved_delivery(
            app, delivery["id"], expected_snapshot=snapshot,
            expected_revisions=revisions)
    monkeypatch.undo()
    assert (ai_repo / "generated/manifest.json").read_bytes() == previous, (
        "failed exposure must leave the previous manifest visible")
    receipts = list(
        (ai_repo / "operations/transactions").glob("transaction-*.yaml"))
    assert len(receipts) == 1
    settled = settlement_ready(
        ai_repo,
        f"operations/transactions/{receipts[0].name}",
        caught.value.snapshot_after,
    )
    assert settled["write_completed"] is True and settled["settled"] is False
    assert artifact_revision(ai_repo, tid) == 1

    replayed = apply_approved_delivery(
        app, delivery["id"], expected_snapshot=snapshot,
        expected_revisions=revisions)
    assert replayed["id"] == caught.value.transaction_id
    assert len(list(
        (ai_repo / "operations/transactions").glob("transaction-*.yaml"))) == 1
    assert artifact_revision(ai_repo, tid) == 1, (
        "exact replay must not bump revisions or write again")


def test_preview_delivery_writes_zero_bytes_and_matches_apply_contract(
    ai_repo: Path, tmp_path: Path,
):
    from repo_builders import run_los

    from learning_os.domain.ai_errors import DeliveryBindingError

    app, request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)

    def _snapshot_files(root: Path) -> dict[Path, bytes]:
        return {
            p.relative_to(root): p.read_bytes()
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    before_tree = _snapshot_files(ai_repo)
    before_receipts = sorted(
        (ai_repo / "operations/transactions").glob("transaction-*.yaml")
    )
    proc = run_los(
        ai_repo, "ai-action-apply-preview", delivery["id"], "--json",
    )
    assert proc.returncode == 0, proc.stderr
    assert _snapshot_files(ai_repo) == before_tree
    assert sorted(
        (ai_repo / "operations/transactions").glob("transaction-*.yaml")
    ) == before_receipts

    preview = json.loads(proc.stdout)
    assert preview["ok"] is True
    assert preview["delivery_id"] == delivery["id"]
    assert preview["request_id"] == request["id"]
    assert preview["delivery_sha256"].startswith("sha256:")
    assert preview["artifact_sha256"] == {
        "artifacts/transcription.md": (
            "sha256:"
            + hashlib.sha256(
                (source / "artifacts/transcription.md").read_bytes()
            ).hexdigest()
        ),
    }
    assert preview["expected_snapshot"] == f"sha256:{canonical_fingerprint(ai_repo)}"
    assert preview["expected_revisions"] == {
        target_id(ai_repo): artifact_revision(ai_repo, target_id(ai_repo)),
        f"transcription-{target_id(ai_repo)}": artifact_revision(
            ai_repo, f"transcription-{target_id(ai_repo)}"
        ),
        "relationship-garden-module-demo": artifact_revision(
            ai_repo, "relationship-garden-module-demo"
        ),
    }

    # Tampered artifact bytes before apply reflect in updated digest without writing.
    _, directory = app.repository.get_delivery(delivery["id"])
    artifact = directory / "artifacts/transcription.md"
    orig_bytes = artifact.read_bytes()
    artifact.write_text("tampered\n", encoding="utf-8")
    tampered = app.preview_delivery(delivery["id"])
    assert tampered["artifact_sha256"]["artifacts/transcription.md"] != (
        preview["artifact_sha256"]["artifacts/transcription.md"]
    )
    artifact.write_bytes(orig_bytes)

    applied = apply_approved_delivery(
        app,
        delivery["id"],
        expected_snapshot=preview["expected_snapshot"],
        expected_revisions=preview["expected_revisions"],
    )
    assert applied["replayed"] is False

    delivery_yaml = directory / "delivery.yaml"
    delivery_yaml.write_text("id: wrong-id\noperations: []\n", encoding="utf-8")
    with pytest.raises(DeliveryBindingError):
        app.preview_delivery(delivery["id"])

    refused_cli = run_los(
        ai_repo, "ai-action-apply-preview", delivery["id"], "--json",
    )
    assert refused_cli.returncode == 2, (refused_cli.returncode, refused_cli.stdout, refused_cli.stderr)
    err_json = json.loads(refused_cli.stderr)
    assert err_json["error"]["code"] == "UNCONFIRMED"
    assert err_json["error"]["retryable"] is False
    assert "does not match its imported directory" in err_json["error"]["message"]

    missing = run_los(ai_repo, "ai-action-apply-preview", "ai-delivery-nope", "--json")
    assert missing.returncode != 0


def test_action_contracts_allowed_capabilities_subset_of_catalog():
    """Settled Decision 2: every AI action's allowed_capabilities must exist in capabilities.yaml."""
    from learning_os.store.ai_actions.registry import ActionRegistry
    from learning_os.store.contracts.capability_catalog import load_capability_catalog

    catalog = load_capability_catalog(ROOT)
    known = set()
    for section in ("domain_capabilities", "queries", "commands", "internal_commands"):
        rows = catalog.get(section)
        if isinstance(rows, dict):
            known.update(rows)
    actions = ActionRegistry(ROOT / "system/contracts/ai-actions").list()
    assert actions
    for action in actions:
        assert not hasattr(action, "approval_required")
        missing = set(action.allowed_capabilities) - known
        assert not missing, f"{action.id} allows unknown capabilities: {sorted(missing)}"


def test_action_contract_refuses_disabling_approval_required():
    """#37: approval_required=False fails closed instead of silently claiming bypass."""
    from learning_os.store.ai_actions.registry import ActionDefinition

    with pytest.raises(ActionPolicyError, match="cannot disable approval_required"):
        ActionDefinition.from_mapping({
            "id": "garden.unapproved",
            "title": "Bad",
            "approval_required": False,
        })


def test_import_delivery_refuses_non_prepared_request_state(ai_repo: Path, tmp_path: Path):
    """#32: import_delivery refuses overwriting a request no longer in 'prepared' state."""
    app, request, source = make_delivery(ai_repo, tmp_path)
    first_delivery = app.import_delivery(source)
    assert app.request_status(request["id"])["status"] == "delivery-ready"

    second = tmp_path / "second-delivery-overwrite"
    shutil.copytree(source, second)
    body = yaml.safe_load((second / "delivery.yaml").read_text(encoding="utf-8"))
    body["id"] = "ai-delivery-overwrite-002"
    write_yaml(second / "delivery.yaml", body)

    with pytest.raises(DeliveryValidationError, match="delivery-ready"):
        app.import_delivery(second)
    assert app.request_status(request["id"])["delivery_id"] == first_delivery["id"]
    assert not app.repository.delivery_dir("ai-delivery-overwrite-002").exists()

    apply_approved_delivery(app, first_delivery["id"])
    assert app.request_status(request["id"])["status"] == "completed"
    with pytest.raises(DeliveryValidationError, match="completed"):
        app.import_delivery(second)


def test_import_and_validate_enforce_apply_operation_preconditions(ai_repo: Path, tmp_path: Path):
    """#37: validate/import refuse the same forbidden fields and malformed relations as apply."""
    contract = ai_repo / "system/contracts/capabilities.yaml"
    value = yaml.safe_load(contract.read_text(encoding="utf-8"))
    value["domain_capabilities"]["garden.update"]["allowed_fields"] = ["title"]
    write_yaml(contract, value)
    app, _request, source = make_delivery(ai_repo, tmp_path)
    with pytest.raises(DeliveryValidationError, match="forbidden fields.*state"):
        app.import_delivery(source)
    assert not app.repository.delivery_dir("ai-delivery-test-001").exists()

    # Reset catalogue so import checks malformed relationship endpoints too.
    copy_real_contracts(ROOT, ai_repo)
    bad_rel = tmp_path / "bad-rel"
    shutil.copytree(source, bad_rel)
    rel_body = yaml.safe_load((bad_rel / "delivery.yaml").read_text(encoding="utf-8"))
    rel_body["id"] = "ai-delivery-bad-rel"
    rel_body["operations"][2]["payload"].pop("id")
    write_yaml(bad_rel / "delivery.yaml", rel_body)
    with pytest.raises(DeliveryValidationError, match="requires a stable id"):
        app.import_delivery(bad_rel)



# ------------------------------------------------------- 2C: AI lifecycle
# CL-03 prepare identity, CL-02 interrupted import, CL-04 completed apply.


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()}


def _prepare_seed(app: AIActionService, root: Path, request_id: str, **overrides):
    arguments = {
        "action_id": "garden.shelve",
        "target_kind": "garden-note",
        "target_id": target_id(root),
        "provider": "manual-bundle",
        "expected_snapshot": f"sha256:{canonical_fingerprint(root)}",
        "request_id": request_id,
    }
    arguments.update(overrides)
    return app.prepare(**arguments)


def test_prepare_retried_with_its_committed_id_returns_it_and_writes_nothing(ai_repo: Path):
    """CL-03: a lost prepare response is retried with the id the UI recorded."""
    app = service(ai_repo)
    first = _prepare_seed(app, ai_repo, "ai-request-retry-001")
    before = _tree_bytes(ai_repo / "operations/ai-actions")

    again = _prepare_seed(app, ai_repo, "ai-request-retry-001")

    assert again == first
    assert _tree_bytes(ai_repo / "operations/ai-actions") == before
    assert [row["id"] for row in app.repository.request_projections()] == [
        "ai-request-retry-001"]


@pytest.mark.parametrize("override, field", [
    ({"provider": "manual-bundle", "expected_snapshot": "sha256:" + "1" * 64},
     "expected_snapshot"),
    ({"target_kind": "garden-note", "target_id": "garden-note-elsewhere"}, "target"),
])
def test_prepare_refuses_a_committed_id_bound_to_another_intent(
    ai_repo: Path, override: dict, field: str
):
    """CL-03: one request id never names two different prepare intents."""
    app = service(ai_repo)
    _prepare_seed(app, ai_repo, "ai-request-retry-002")
    before = _tree_bytes(ai_repo / "operations/ai-actions")

    with pytest.raises(DeliveryValidationError, match=f"already exists.*{field}"):
        _prepare_seed(app, ai_repo, "ai-request-retry-002", **override)

    assert _tree_bytes(ai_repo / "operations/ai-actions") == before


def test_bound_artifact_primitive_accepts_files_and_refuses_the_rest(tmp_path: Path):
    """The checked read primitive admits regular files and refuses the rest.

    Ordinary files (with and without a matching digest) behave; symlinks,
    intermediate directory symlinks, FIFOs and missing files refuse with
    typed errors instead of blocking or reading through the link.
    """
    import os

    from learning_os.domain.ai_errors import DeliveryBindingError
    from learning_os.store.ai_actions.binding import read_bound_bytes

    bundle = tmp_path / "bundle"
    (bundle / "sub").mkdir(parents=True)
    (bundle / "sub" / "note.md").write_bytes(b"readable bytes")
    digest = "sha256:" + hashlib.sha256(b"readable bytes").hexdigest()
    assert read_bound_bytes(bundle, "sub/note.md", expected_sha256=digest) == b"readable bytes"
    with pytest.raises(DeliveryBindingError, match="does not match its checksum"):
        read_bound_bytes(bundle, "sub/note.md", expected_sha256="sha256:" + "0" * 64)
    with pytest.raises(DeliveryBindingError, match="not a regular file"):
        read_bound_bytes(bundle, "sub")
    with pytest.raises(DeliveryBindingError, match="cannot be opened safely"):
        read_bound_bytes(bundle, "absent.md")
    (bundle / "link.md").symlink_to(bundle / "sub" / "note.md")
    with pytest.raises(DeliveryBindingError, match="symbolic link"):
        read_bound_bytes(bundle, "link.md")
    (bundle / "real-dir").mkdir()
    (bundle / "real-dir" / "inner.md").write_bytes(b"inner")
    (bundle / "alias-dir").symlink_to(bundle / "real-dir", target_is_directory=True)
    with pytest.raises(DeliveryBindingError, match="symbolic link"):
        read_bound_bytes(bundle, "alias-dir/inner.md")
    os.mkfifo(bundle / "stalled.fifo")
    with pytest.raises(DeliveryBindingError, match="not a regular file"):
        read_bound_bytes(bundle, "stalled.fifo")
    with pytest.raises(DeliveryValidationError, match="unsafe bundle path"):
        read_bound_bytes(bundle, "../outside.md")
    with pytest.raises(DeliveryValidationError, match="unsafe bundle path"):
        read_bound_bytes(bundle, "/absolute.md")


def test_fifo_contract_lock_refuses_without_blocking(ai_repo: Path):
    """A FIFO in place of contract-lock.json refuses promptly, never hanging.

    The read runs in a worker thread with a deadline: on the old
    check-then-read path the open blocks for a reader until the deadline,
    which unblocks it and fails the test.
    """
    import concurrent.futures as futures
    import os

    app = service(ai_repo)
    request = _prepare_seed(app, ai_repo, "ai-request-fifo-lock")
    directory = app.repository.request_dir(request["id"])
    lock = directory / "contract-lock.json"
    saved = lock.read_bytes()
    lock.unlink()
    os.mkfifo(lock)
    try:
        with futures.ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(app._verify_request_bundle, request)
            try:
                pending.result(timeout=15)
            except futures.TimeoutError:
                with open(lock, "wb") as unblocker:
                    unblocker.write(b"x")
                try:
                    pending.result(timeout=15)
                except DeliveryValidationError:
                    pass
                pytest.fail("bundle verification blocked on a FIFO contract lock")
            else:
                pytest.fail("a FIFO contract lock must refuse verification")
    except DeliveryValidationError as exc:
        assert "cannot verify its contract lock" in str(exc)
    finally:
        lock.unlink(missing_ok=True)
        lock.write_bytes(saved)


def test_prepare_refuses_to_confirm_a_committed_id_whose_bundle_changed(ai_repo: Path):
    """CL-03: a damaged bundle is not reported as a completed prepare."""
    app = service(ai_repo)
    request = _prepare_seed(app, ai_repo, "ai-request-retry-003")
    original = request["context"]["originals"][0]["bundle_path"]
    attachment = app.repository.request_dir(request["id"]) / original
    attachment.write_text("tampered\n", encoding="utf-8")

    with pytest.raises(DeliveryValidationError, match="does not match its checksum"):
        _prepare_seed(app, ai_repo, "ai-request-retry-003")


def test_prepare_status_distinguishes_an_absent_id_from_an_incomplete_bundle(ai_repo: Path):
    app = service(ai_repo)
    request_id = "ai-request-status-proof"
    with pytest.raises(RequestNotFound):
        app.request_status(request_id, include_prepare_proof=True)

    request = _prepare_seed(app, ai_repo, request_id)
    assert app.request_status(request_id, include_prepare_proof=True)[
        "verified_prepare_snapshot"
    ] == request["preconditions"]["snapshot_id"]

    app.repository.request_path(request_id).unlink()
    with pytest.raises(DeliveryValidationError, match="missing or unreadable"):
        app.request_status(request_id, include_prepare_proof=True)
    with pytest.raises(DeliveryValidationError, match="missing or unreadable"):
        _prepare_seed(app, ai_repo, request_id)
    assert app.repository.request_dir(request_id).is_dir()


def test_legacy_prepare_status_remains_readable_without_retrospective_proof(ai_repo: Path):
    app = service(ai_repo)
    request_id = "ai-request-legacy-prepare"
    request = _prepare_seed(app, ai_repo, request_id)
    del request["prepared_bundle_lock_sha256"]
    app.repository.update_request(request)

    status = app.request_status(request_id, include_prepare_proof=True)
    assert status["status"] == "prepared"
    assert "verified_prepare_snapshot" not in status
    with pytest.raises(DeliveryValidationError, match="cannot verify its contract lock"):
        _prepare_seed(app, ai_repo, request_id)


def _crash_after_delivery_publish(app: AIActionService, request_id: str, source: Path):
    """Leave the exact state a crash between publish and request update leaves."""
    request_path = app.repository.request_path(request_id)
    prepared = request_path.read_bytes()
    delivery = app.import_delivery(source)
    request_path.write_bytes(prepared)
    assert app.request_status(request_id)["status"] == "prepared"
    assert app.repository.delivery_dir(delivery["id"]).is_dir()
    return delivery


def test_interrupted_import_resumes_from_the_identical_published_delivery(
    ai_repo: Path, tmp_path: Path
):
    """CL-02: the retry advances the request instead of dead-ending."""
    app, request, source = make_delivery(ai_repo, tmp_path)
    delivery = _crash_after_delivery_publish(app, request["id"], source)
    published = _tree_bytes(app.repository.delivery_dir(delivery["id"]))

    resumed = app.import_delivery(source)

    assert resumed == delivery
    status = app.request_status(request["id"])
    assert (status["status"], status["delivery_id"]) == ("delivery-ready", delivery["id"])
    assert _tree_bytes(app.repository.delivery_dir(delivery["id"])) == published
    assert not any((ai_repo / "operations/ai-actions/incoming").iterdir())
    # The resumed delivery applies exactly like an uninterrupted one.
    receipt = apply_approved_delivery(app, delivery["id"])
    assert receipt["id"]
    assert app.request_status(request["id"])["status"] == "completed"


def test_interrupted_import_refuses_a_retry_with_different_bytes(
    ai_repo: Path, tmp_path: Path
):
    """CL-02: differing bytes are a conflict, never an overwrite."""
    app, request, source = make_delivery(ai_repo, tmp_path)
    delivery = _crash_after_delivery_publish(app, request["id"], source)
    published = _tree_bytes(app.repository.delivery_dir(delivery["id"]))
    request_before = app.repository.request_path(request["id"]).read_bytes()
    (source / "artifacts/transcription.md").write_text("A different body.\n", encoding="utf-8")

    with pytest.raises(DeliveryValidationError, match="differs from the imported one"):
        app.import_delivery(source)

    assert app.repository.request_path(request["id"]).read_bytes() == request_before
    assert _tree_bytes(app.repository.delivery_dir(delivery["id"])) == published
    assert not any((ai_repo / "operations/ai-actions/incoming").iterdir())


def test_identical_reimport_is_idempotent_until_the_request_completes(
    ai_repo: Path, tmp_path: Path
):
    app, request, source = make_delivery(ai_repo, tmp_path)
    delivery = app.import_delivery(source)
    request_before = app.repository.request_path(request["id"]).read_bytes()

    assert app.import_delivery(source) == delivery
    assert app.repository.request_path(request["id"]).read_bytes() == request_before

    apply_approved_delivery(app, delivery["id"])
    completed = app.repository.request_path(request["id"]).read_bytes()
    with pytest.raises(DeliveryValidationError, match="'completed'"):
        app.import_delivery(source)
    assert app.repository.request_path(request["id"]).read_bytes() == completed


def test_a_fresh_envelope_for_a_completed_delivery_has_no_canonical_effect(
    ai_repo: Path, tmp_path: Path
):
    """CL-04: only the exact original envelope is answered after completion.

    The delivery only patches the Garden note, so no already-existing output
    and no stale guard could refuse a second application on its own: the
    completion check is the only thing between a fresh, validly guarded
    envelope and a second canonical write.
    """
    app = service(ai_repo)
    tid = target_id(ai_repo)
    request = _prepare_seed(app, ai_repo, "ai-request-reapply-001")
    source = tmp_path / "patch-only-delivery"
    source.mkdir()
    write_yaml(source / "delivery.yaml", {
        "schema_version": 1,
        "id": "ai-delivery-reapply-001",
        "type": "ai-action-delivery",
        "request_id": request["id"],
        "action_id": "garden.shelve",
        "status": "ready",
        "producer": {"provider": "manual", "adapter": "manual-bundle"},
        "approval": {"user_approved": True, "approved_at": "2026-08-04T01:00:00+00:00"},
        "operations": [{
            "capability": "garden.update",
            "target_id": tid,
            "patch": {"title": "Import-Time Registration", "state": "developing"},
        }],
        "preconditions": request["preconditions"],
    })
    delivery = app.import_delivery(source)
    snapshot = f"sha256:{canonical_fingerprint(ai_repo)}"
    revisions = {tid: artifact_revision(ai_repo, tid)}
    first = apply_approved_delivery(
        app, delivery["id"], expected_snapshot=snapshot, expected_revisions=revisions)
    receipts = ai_repo / "operations/transactions"
    receipts_after_first = sorted(path.name for path in receipts.rglob("*") if path.is_file())
    canonical_after_first = _tree_bytes(ai_repo / "knowledge")

    replay = apply_approved_delivery(
        app, delivery["id"], expected_snapshot=snapshot, expected_revisions=revisions)
    assert replay["id"] == first["id"]

    with pytest.raises(DeliveryValidationError, match="already been applied"):
        apply_approved_delivery(app, delivery["id"], idempotency_key="apply-fresh-envelope")

    assert sorted(path.name for path in receipts.rglob("*") if path.is_file()) \
        == receipts_after_first
    assert _tree_bytes(ai_repo / "knowledge") == canonical_after_first
    assert app.request_status(request["id"])["receipt_id"] == first["id"]
