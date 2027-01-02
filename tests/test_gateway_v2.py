from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from gateway_helpers import approved_v2_envelope, file_sha256, request_artifact_id
from jsonschema import Draft202012Validator

from learning_os.app.gateway import prepare_review_envelope
from learning_os.app.gateway import read_content_bound_file as _read_content_bound_file
from learning_os.app.pipeline import (
    _classify_failure,
    _commit_from_response,
    _resolved_dispatch_error,
)
from learning_os.domain.failures import ProjectionInputChanged, StaleSnapshot
from learning_os.store.contracts.gateway import (
    GatewayRequestContext,
    gateway_request_context,
    intent_sha256,
)
from learning_os.store.fingerprint import canonical_fingerprint
from learning_os.store.session_ledger import (
    load_session_ledger as _load_session_ledger,
)
from learning_os.store.session_ledger import (
    session_ledger as _session_ledger,
)
from learning_os.store.transactions import (
    ProjectionFailure,
    TransactionFailure,
    TransactionIdempotencyConflict,
    TransactionRollbackIncomplete,
    TransactionService,
)


@pytest.fixture(autouse=True)
def _named_test_session(monkeypatch):
    """One named session for the whole module.

    The envelopes here seal `channel: ui` while the in-process ledger reads
    resolve outside any gateway request; without a named session the two
    sides would land in different per-session ledgers. The variable is
    inherited by every `los` subprocess these tests spawn, so writers and
    readers agree exactly as one agent session's shell would.
    """
    monkeypatch.setenv("LOS_SESSION_ID", "test-gateway-v2")


def _envelope(root: Path, *, text: str = "bounded capture",
              key: str = "capture-v2-001") -> dict:
    envelope = {
        "schema_version": 2,
        "request_id": "request-capture-v2-001",
        "idempotency_key": key,
        "capability": "capture.create",
        "channel": "ui",
        "expected_snapshot": f"sha256:{canonical_fingerprint(root)}",
        "expected_revisions": {request_artifact_id("capture.create", key): 0},
        "approval": {
            "kind": "direct-user-gesture",
            "subject_sha256": "sha256:" + "0" * 64,
        },
        "payload": {"text": text},
    }
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    return envelope


def _run(
    repo_root: Path,
    root: Path,
    request_file: Path,
    envelope: dict,
    *,
    stdin: str | None = None,
    replay_only: bool = False,
):
    request_file.write_text(json.dumps(envelope), encoding="utf-8")
    # 2B: a `ui` envelope enters through the app's own ingress, exactly as
    # src/gateway-client.ts sends it; generic `capability` refuses it.
    subcommand = "ui-capability" if envelope.get("channel") == "ui" else "capability"
    command = [
            sys.executable,
            str(repo_root / "tools/los.py"),
            "--root",
            str(root),
            subcommand,
            envelope["capability"],
            "--payload-file",
            str(request_file),
        ]
    if replay_only:
        command.append("--replay-only")
    return subprocess.run(
        command,
        cwd=repo_root,
        text=True,
        capture_output=True,
        input=stdin,
    )


def test_transaction_service_writes_and_replays_receipt_v2(mini_repo: Path):
    target = mini_repo / "work/inbox/direct-v2.md"
    context = GatewayRequestContext(
        request_id="request-direct-v2",
        idempotency_key="direct-v2-001",
        capability="capture.create",
        channel="codex",
        intent_sha256="sha256:" + "1" * 64,
        approval_kind="operator-approval",
        approval_subject_sha256="sha256:" + "1" * 64,
    )
    service = TransactionService(mini_repo)
    first = service.commit(
        capability="capture.create",
        writes={target: "direct\n"},
        artifact_ids=["capture:direct-v2"],
        expected_revisions={"capture:direct-v2": 0},
        gateway_request=context,
    )
    receipt = yaml.safe_load(first.receipt_path.read_text(encoding="utf-8"))
    assert receipt["schema_version"] == 2
    assert receipt["request"]["idempotency_key"] == context.idempotency_key
    assert receipt["authority"]["grants"] == [{
        "capability": "capture.create",
        "declared_writes": ["work/inbox/**"],
    }]

    replay = service.commit(
        capability="capture.create",
        writes={target: "would not be applied\n"},
        artifact_ids=["capture:direct-v2"],
        expected_revisions={"capture:direct-v2": 0},
        gateway_request=context,
    )
    assert replay.replayed is True
    assert replay.transaction_id == first.transaction_id
    assert target.read_text(encoding="utf-8") == "direct\n"

    conflicting = GatewayRequestContext(
        request_id=context.request_id,
        idempotency_key=context.idempotency_key,
        capability=context.capability,
        channel=context.channel,
        intent_sha256="sha256:" + "2" * 64,
        approval_kind=context.approval_kind,
        approval_subject_sha256="sha256:" + "2" * 64,
    )
    with pytest.raises(TransactionIdempotencyConflict):
        service.commit(
            capability="capture.create",
            writes={target: "conflict\n"},
            artifact_ids=["capture:direct-v2"],
            expected_revisions={"capture:direct-v2": 0},
            gateway_request=conflicting,
        )


def test_transaction_service_refuses_incomplete_v2_revision_authority(mini_repo: Path):
    target = mini_repo / "work/inbox/missing-revision.md"
    context = GatewayRequestContext(
        request_id="request-missing-revision",
        idempotency_key="missing-revision-001",
        capability="capture.create",
        channel="codex",
        intent_sha256="sha256:" + "3" * 64,
        approval_kind="operator-approval",
        approval_subject_sha256="sha256:" + "3" * 64,
    )
    with pytest.raises(Exception, match="cover exactly every transaction artifact"):
        TransactionService(mini_repo).commit(
            capability="capture.create",
            writes={target: "refuse\n"},
            artifact_ids=["capture:missing-revision"],
            expected_revisions={},
            gateway_request=context,
        )
    assert not target.exists()


def test_gateway_v2_receipt_and_exact_retry_are_idempotent(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    envelope = _envelope(mini_repo)
    first = _run(repo_root, mini_repo, tmp_path / "request.json", envelope)
    assert first.returncode == 0, first.stderr or first.stdout
    first_response = json.loads(first.stdout)
    assert first_response["schema_version"] == 2
    assert first_response["ok"] is True
    assert first_response["replayed"] is False
    assert first_response["snapshot_after"]

    receipt_path = mini_repo / first_response["receipt_path"]
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    assert receipt["schema_version"] == 2
    assert receipt["authority"]["enforced"] is True
    assert receipt["request"]["intent_sha256"] == intent_sha256(envelope)
    schema = json.loads(
        (mini_repo / "system/schema/transaction-receipt.schema.json").read_text(
            encoding="utf-8"
        )
    )
    Draft202012Validator(schema).validate(receipt)

    receipts_before = sorted(
        (mini_repo / "operations/transactions").glob("transaction-*.yaml")
    )
    captures_before = sorted((mini_repo / "work/inbox").glob("*.md"))
    second = _run(repo_root, mini_repo, tmp_path / "retry.json", envelope)
    assert second.returncode == 0, second.stderr or second.stdout
    second_response = json.loads(second.stdout)
    assert second_response["replayed"] is True
    assert second_response["transaction_id"] == first_response["transaction_id"]
    assert second_response["receipt_path"] == first_response["receipt_path"]
    assert sorted((mini_repo / "operations/transactions").glob("transaction-*.yaml")) \
        == receipts_before
    assert sorted((mini_repo / "work/inbox").glob("*.md")) == captures_before


def test_gateway_v2_replay_only_verifies_a_receipt_without_creating_one(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    envelope = _envelope(mini_repo, key="capture-replay-only-001")
    absent = _run(
        repo_root, mini_repo, tmp_path / "absent.json", envelope,
        replay_only=True,
    )
    assert absent.returncode == 2
    absent_response = json.loads(absent.stdout)
    assert absent_response["ok"] is False
    assert absent_response["error"]["code"] == "UNCONFIRMED"
    assert not list((mini_repo / "work/inbox").glob("*.md"))
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))

    committed = _run(repo_root, mini_repo, tmp_path / "commit.json", envelope)
    assert committed.returncode == 0, committed.stderr or committed.stdout
    committed_response = json.loads(committed.stdout)
    receipts_before = sorted(
        (mini_repo / "operations/transactions").glob("transaction-*.yaml")
    )
    captures_before = sorted((mini_repo / "work/inbox").glob("*.md"))

    verified = _run(
        repo_root, mini_repo, tmp_path / "verify.json", envelope,
        replay_only=True,
    )
    assert verified.returncode == 0, verified.stderr or verified.stdout
    verified_response = json.loads(verified.stdout)
    assert verified_response["replayed"] is True
    assert verified_response["transaction_id"] == committed_response["transaction_id"]
    assert sorted((mini_repo / "operations/transactions").glob("transaction-*.yaml")) \
        == receipts_before
    assert sorted((mini_repo / "work/inbox").glob("*.md")) == captures_before


def test_gateway_v2_replay_rebuilds_proven_ownership_and_refuses_unproven_ledgers(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    """M2 REQ-SAFE-02: clean lost-ledger replay proves shared ledgers from HEAD; tampered ledgers refuse.

    When a process dies between the durable commit and the ephemeral
    session-ledger write, exact replay recovers cleanly ONLY if every authored
    path matches Receipt V2's ``sha256_after`` AND both shared ledgers
    (``revisions.yaml``/``idempotency.yaml``) are canonically serialized and
    provably derived from Git HEAD strictly via valid committed receipts. Any
    out-of-band edit to the shared ledgers still fails closed with no
    fabricated replacement ledger.
    """
    _git_init(mini_repo)
    envelope = _envelope(mini_repo, key="capture-replay-ownership-001")
    committed = _run(repo_root, mini_repo, tmp_path / "commit-owned.json", envelope)
    assert committed.returncode == 0, committed.stderr or committed.stdout
    captured = json.loads(committed.stdout)["result"]["captured"]

    # 1. Clean lost session ledger recovers cleanly via receipt-chain proof
    _session_ledger(mini_repo).unlink(missing_ok=True)
    replayed = _run(
        repo_root, mini_repo, tmp_path / "replay-owned.json", envelope,
        replay_only=True,
    )
    assert replayed.returncode == 0, replayed.stdout or replayed.stderr
    replay_doc = json.loads(replayed.stdout)
    assert replay_doc["ok"] is True and replay_doc["replayed"] is True
    assert _session_ledger(mini_repo).is_file()
    assert (mini_repo / captured).is_file()

    # 2. Tampered shared ledger + lost session ledger MUST still fail closed
    _session_ledger(mini_repo).unlink(missing_ok=True)
    rev_path = mini_repo / "operations" / "transactions" / "revisions.yaml"
    rev_path.write_text(rev_path.read_text(encoding="utf-8") + "# hand edit\n", encoding="utf-8")
    refused = _run(
        repo_root, mini_repo, tmp_path / "replay-tampered.json", envelope,
        replay_only=True,
    )
    assert refused.returncode == 2, refused.stdout or refused.stderr
    error = json.loads(refused.stdout)["error"]
    assert error["code"] == "INTERNAL_FAILURE"
    assert error["retryable"] is False
    assert "cannot prove the bytes" in error["message"]
    assert not _session_ledger(mini_repo).is_file(), (
        "a refused repair must not fabricate a replacement ownership ledger"
    )

    ended = subprocess.run(
        [sys.executable, str(repo_root / "tools/los.py"), "--root", str(mini_repo),
         "session-end"],
        cwd=repo_root, text=True, capture_output=True,
    )
    assert ended.returncode == 0, ended.stderr or ended.stdout
    review = json.loads(ended.stdout)
    assert captured not in review["touched"]
    assert any(row[3:] == captured for row in review["unrelated_changes"]), review


def _git_init(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.email", "learningos-tests@example.invalid"],
        cwd=root, check=True,
    )
    subprocess.run(["git", "config", "user.name", "LearningOS Tests"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture baseline"], cwd=root, check=True)


def test_replay_never_launders_an_out_of_band_edit_into_session_ownership(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """The exact end-to-end scenario the 2026-08-29 audit reproduced.

    Commit bytes A through the gateway, edit the same file out of band to
    bytes B, then replay the identical approved envelope. The replay must
    never adopt B as though the gateway transaction itself wrote it: the
    ownership ledger must still claim A, and a later ``session-end
    --commit-message`` must refuse rather than stage and commit B as owned.
    """
    _git_init(mini_repo)
    key = "capture-laundering-001"
    envelope, response, _receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    captured_path = mini_repo / response["result"]["captured"]
    before_ledger = json.loads(_session_ledger(mini_repo).read_text(encoding="utf-8"))

    captured_path.write_bytes(b"out-of-band substituted content\n")

    refused = _run(
        repo_root, mini_repo, tmp_path / "launder-replay.json", envelope,
        replay_only=True,
    )
    assert refused.returncode == 2, (refused.returncode, refused.stdout, refused.stderr)
    error = json.loads(refused.stdout)["error"]
    assert error["code"] == "INTERNAL_FAILURE"
    assert error["retryable"] is False

    after_ledger = json.loads(_session_ledger(mini_repo).read_text(encoding="utf-8"))
    assert after_ledger == before_ledger, "the ownership ledger must be left completely untouched"

    ended = subprocess.run(
        [sys.executable, str(repo_root / "tools/los.py"), "--root", str(mini_repo),
         "session-end", "--commit-message", "should never land"],
        cwd=repo_root, text=True, capture_output=True,
    )
    assert ended.returncode == 2, ended.stdout + ended.stderr
    assert response["result"]["captured"] in ended.stderr
    assert "refusing to stage" in ended.stderr
    log = subprocess.run(
        ["git", "log", "--oneline"], cwd=mini_repo, text=True, capture_output=True,
    ).stdout
    assert "should never land" not in log


def test_replay_after_out_of_band_mutation_creates_no_replacement_ledger(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """A missing session ledger is not license to trust a fresh filesystem read.

    With no prior ownership row to compare against, the only honest source of
    truth is Receipt V2's own recorded ``sha256_after``. When the live file
    disagrees with it, repair must refuse outright rather than silently adopt
    the current (possibly tampered) bytes and manufacture a brand-new ledger
    around them.
    """
    _git_init(mini_repo)
    key = "capture-missing-ledger-mutation-001"
    envelope, response, _receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    captured_path = mini_repo / response["result"]["captured"]
    captured_path.write_bytes(b"substituted after the ledger was lost\n")
    _session_ledger(mini_repo).unlink()

    refused = _run(
        repo_root, mini_repo, tmp_path / "missing-ledger-replay.json", envelope,
        replay_only=True,
    )
    assert refused.returncode == 2, (refused.returncode, refused.stdout, refused.stderr)
    error = json.loads(refused.stdout)["error"]
    assert error["code"] == "INTERNAL_FAILURE"
    assert error["retryable"] is False
    assert not _session_ledger(mini_repo).is_file(), (
        "a failed repair must not fabricate a replacement ownership ledger"
    )


def test_replay_refuses_a_mutated_revision_ledger(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """A rolled-back revision ledger is provable mutation, so replay refuses.

    A receipt proves only its own row inside these shared, multi-entry
    ledgers — but revisions only ever increase, so an artifact standing below
    the value this transaction recorded is exactly the contradiction a single
    receipt *can* detect. Nothing compared the live ``revisions.yaml`` against
    the receipt before this, so a hand-edited one replayed cleanly.
    """
    _git_init(mini_repo)
    key = "capture-mutated-revisions-001"
    envelope, _response, _receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    revisions_path = mini_repo / "operations" / "transactions" / "revisions.yaml"
    ledger = yaml.safe_load(revisions_path.read_text(encoding="utf-8"))
    artifact = request_artifact_id("capture.create", key)
    assert ledger["revisions"][artifact] == 1
    ledger["revisions"][artifact] = 0
    revisions_path.write_text(yaml.safe_dump(ledger, sort_keys=False), encoding="utf-8")
    _session_ledger(mini_repo).unlink()

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "revision ledger contradicts" in response["error"]["message"]
    assert not _session_ledger(mini_repo).is_file(), (
        "a refused replay must not fabricate an ownership ledger"
    )


def test_replay_refuses_a_shared_ledger_changed_since_its_recorded_transaction(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """An earlier proof is only good while it still describes the file.

    Here the session ledger survives, so a prior proven row for
    ``revisions.yaml`` does exist — but the file was changed afterwards in a
    way that preserves every fact the receipt records (an appended comment),
    so no semantic check can see it. The recorded ownership hash still can,
    and the replay must refuse rather than quietly re-observe the new bytes.
    """
    _git_init(mini_repo)
    key = "capture-shared-ledger-001"
    envelope, _response, _receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    before_ledger = json.loads(_session_ledger(mini_repo).read_text(encoding="utf-8"))
    revisions_path = mini_repo / "operations" / "transactions" / "revisions.yaml"
    revisions_path.write_text(
        revisions_path.read_text(encoding="utf-8") + "# appended out of band\n",
        encoding="utf-8",
    )

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "operations/transactions/revisions.yaml changed" in response["error"]["message"]
    assert json.loads(_session_ledger(mini_repo).read_text(encoding="utf-8")) == before_ledger, (
        "a refused repair must leave the ownership ledger exactly as it was"
    )


def test_gateway_v2_refuses_idempotency_key_reuse_for_changed_intent(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    first_envelope = _envelope(mini_repo, text="first")
    first = _run(repo_root, mini_repo, tmp_path / "first.json", first_envelope)
    assert first.returncode == 0, first.stderr or first.stdout

    changed = _envelope(mini_repo, text="different payload")
    changed["expected_snapshot"] = first_envelope["expected_snapshot"]
    changed["approval"]["subject_sha256"] = intent_sha256(changed)
    refused = _run(repo_root, mini_repo, tmp_path / "changed.json", changed)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["ok"] is False
    assert response["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_gateway_v2_binds_approval_to_exact_intent(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    envelope = _envelope(mini_repo)
    envelope["payload"]["text"] = "changed after approval"
    refused = _run(repo_root, mini_repo, tmp_path / "unapproved.json", envelope)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "UNCONFIRMED"
    assert not list((mini_repo / "work/inbox").glob("*.md"))


def test_gateway_v2_file_payload_requires_an_approved_content_digest(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    source = tmp_path / "unbound-input.txt"
    source.write_text("reviewed bytes", encoding="utf-8")
    key = "capture-missing-file-sha-001"
    envelope = _approved_v2(
        mini_repo,
        capability="capture.create",
        payload={"file": str(source)},
        revisions={request_artifact_id("capture.create", key): 0},
        key=key,
    )
    refused = _run(repo_root, mini_repo, tmp_path / "missing-file-sha.json", envelope)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "INVALID_REQUEST"
    assert "file_sha256" in response["error"]["message"]
    assert not list((mini_repo / "work/inbox").iterdir())


def test_gateway_v2_never_uses_unapproved_stdin_as_write_content(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    key = "capture-unapproved-stdin-001"
    envelope = _approved_v2(
        mini_repo,
        capability="capture.create",
        payload={},
        revisions={request_artifact_id("capture.create", key): 0},
        key=key,
    )
    refused = _run(
        repo_root,
        mini_repo,
        tmp_path / "unapproved-stdin.json",
        envelope,
        stdin="bytes outside the approved payload",
    )
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "INVALID_REQUEST"
    assert not list((mini_repo / "work/inbox").iterdir())


def test_gateway_v2_refuses_file_mutated_after_approval_before_read(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    source = tmp_path / "mutable-input.txt"
    source.write_text("bytes the learner reviewed", encoding="utf-8")
    key = "capture-mutated-file-001"
    envelope = _approved_v2(
        mini_repo,
        capability="capture.create",
        payload={"file": str(source), "file_sha256": file_sha256(source)},
        revisions={request_artifact_id("capture.create", key): 0},
        key=key,
    )
    source.write_text("different bytes after approval", encoding="utf-8")

    refused = _run(repo_root, mini_repo, tmp_path / "mutated-file.json", envelope)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "INVALID_REQUEST"
    assert "changed before use" in response["error"]["message"]
    assert "create a new approval" in response["error"]["message"]
    assert not list((mini_repo / "work/inbox").iterdir())
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


def test_gateway_v2_exact_replay_does_not_reopen_external_file(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    source = tmp_path / "replay-input.txt"
    source.write_bytes(b"approved replay bytes")
    key = "capture-file-replay-001"
    envelope = _approved_v2(
        mini_repo,
        capability="capture.create",
        payload={"file": str(source), "file_sha256": file_sha256(source)},
        revisions={request_artifact_id("capture.create", key): 0},
        key=key,
    )

    first = _run(repo_root, mini_repo, tmp_path / "file-first.json", envelope)
    assert first.returncode == 0, first.stderr or first.stdout
    first_response = json.loads(first.stdout)
    captured = mini_repo / first_response["result"]["captured"]
    assert captured.read_bytes() == b"approved replay bytes"

    source.write_bytes(b"different bytes after the completed transaction")
    replay = _run(repo_root, mini_repo, tmp_path / "file-replay.json", envelope)
    assert replay.returncode == 0, replay.stderr or replay.stdout
    replay_response = json.loads(replay.stdout)
    assert replay_response["replayed"] is True
    assert replay_response["transaction_id"] == first_response["transaction_id"]
    assert captured.read_bytes() == b"approved replay bytes"


def test_verified_file_bytes_cannot_observe_a_later_source_mutation(
    tmp_path: Path,
):
    source = tmp_path / "approved.txt"
    source.write_bytes(b"approved bytes")
    approved_hash = file_sha256(source)
    _path, approved_bytes = _read_content_bound_file(
        str(source), approved_hash, label="test input"
    )
    source.write_bytes(b"mutated after verification")
    assert approved_bytes == b"approved bytes"


def test_gateway_v2_returns_typed_stale_snapshot_refusal(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    envelope = _envelope(mini_repo)
    envelope["expected_snapshot"] = "sha256:" + "f" * 64
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    refused = _run(repo_root, mini_repo, tmp_path / "stale.json", envelope)
    assert refused.returncode == 3
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "STALE_SNAPSHOT"
    assert response["error"]["retryable"] is True
    assert not list((mini_repo / "work/inbox").glob("*.md"))


def test_gateway_v2_classifies_in_lock_snapshot_race_as_stale_snapshot():
    message = "approved delivery snapshot changed before commit"
    error = _classify_failure(2, message, failure=StaleSnapshot(message))
    assert error["code"] == "STALE_SNAPSHOT"
    assert error["retryable"] is True
    # The type decides, never the prose or the exit code: the same words
    # untyped — even beside exit 3 — are just an invalid request.
    untyped = _classify_failure(3, message)
    assert untyped["code"] == "INVALID_REQUEST"
    assert untyped["retryable"] is False


@pytest.mark.parametrize(
    "message",
    [
        "transaction failed canonical validation; rollback incomplete for: work/inbox/a.md",
        "projection publication failed; rollback incomplete for: generated/manifest.json",
        "disk full; rollback incomplete for: work/inbox/a.md",
    ],
)
def test_gateway_v2_never_classifies_an_incomplete_rollback_as_no_commit(
    message: str,
):
    error = _classify_failure(
        2, message, failure=TransactionRollbackIncomplete(message))
    assert error["code"] == "INTERNAL_FAILURE"
    assert error["retryable"] is True
    # Without the type the same prose is just prose.
    untyped = _classify_failure(2, message)
    assert untyped["code"] == "INVALID_REQUEST"


def test_gateway_v2_rollback_incomplete_dispatch_stays_unknown():
    exc = TransactionRollbackIncomplete("x; rollback incomplete for: work/inbox/a.md")
    error = _resolved_dispatch_error(exc)
    assert error["code"] == "INTERNAL_FAILURE"
    assert error["retryable"] is True
    assert error["details"] == {"rollback_complete": False}
    assert _commit_from_response({"ok": False, "error": error}) == "unknown"


def test_gateway_v2_projection_failure_carries_typed_provenance(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    """End to end: a projection failure reaches the gateway typed.

    Read-only generated/ now breaks only exposure, which happens after
    the receipt is durable: the write committed and the code stays
    INTERNAL_FAILURE with the committed provenance, rather than the
    prose fallback, which never sets details.
    """
    generated = mini_repo / "generated"
    generated.mkdir(exist_ok=True)
    os.chmod(generated, 0o555)
    try:
        envelope = _envelope(mini_repo)
        refused = _run(repo_root, mini_repo, tmp_path / "projection.json", envelope)
    finally:
        os.chmod(generated, 0o755)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is True
    assert response["error"]["details"] == {
        "stage": "core.commit",
        "committed": True,
    }


def test_gateway_v2_post_commit_hook_failure_is_never_a_definitive_refusal(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    """Critical: a committed write must not return INVALID_REQUEST.

    The receipt is durable before the session-ownership ledger write, so a
    ledger failure still committed. The gateway must answer INTERNAL_FAILURE
    with the receipt facts — and an exact retry must then replay the
    committed receipt instead of the UI discarding its recovery evidence.
    """
    ledger = _session_ledger(mini_repo.resolve())
    assert not ledger.exists()
    ledger.mkdir()
    try:
        envelope = _envelope(mini_repo)
        failed = _run(repo_root, mini_repo, tmp_path / "post-commit.json", envelope)
    finally:
        ledger.rmdir()
    assert failed.returncode == 2
    response = json.loads(failed.stdout)
    assert response["ok"] is False
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is True
    assert response["error"]["details"] == {
        "stage": "core.commit",
        "committed": True,
    }
    assert response["transaction_id"]
    assert response["receipt_path"]
    assert response["snapshot_after"]
    assert list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))

    # The exact retry finds the committed receipt. Both shared ledgers follow
    # from it, so ownership is rebuilt and nothing is written a second time.
    # An edited ledger still refuses: test_gateway_v2_replay_rebuilds_proven_ownership…
    replayed = _run(repo_root, mini_repo, tmp_path / "post-commit-retry.json", envelope)
    assert replayed.returncode == 0, replayed.stdout
    retry = json.loads(replayed.stdout)
    assert retry["ok"] is True and retry["replayed"] is True
    assert retry["transaction_id"] == response["transaction_id"]
    assert len(list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))) == 1

    # A later write changes nothing about that.
    second = _envelope(mini_repo, key="capture-v2-002", text="second write")
    second["request_id"] = "request-capture-v2-002"
    second["approval"]["subject_sha256"] = intent_sha256(second)
    settled = _run(repo_root, mini_repo, tmp_path / "post-commit-second.json", second)
    assert settled.returncode == 0

    replayed = _run(repo_root, mini_repo, tmp_path / "post-commit-retry2.json", envelope)
    assert replayed.returncode == 0
    retry = json.loads(replayed.stdout)
    assert retry["ok"] is True
    assert retry["replayed"] is True
    assert retry["transaction_id"] == response["transaction_id"]


@pytest.mark.parametrize(
    ("rollback_complete", "code"),
    [(True, "PROJECTION_FAILED"), (False, "INTERNAL_FAILURE")],
)
def test_projection_error_maps_rollback_outcome_not_prose(
    rollback_complete: bool, code: str
):
    """Errno text stays errno text; the flag decides the code."""
    error = _resolved_dispatch_error(ProjectionFailure(
        "[Errno 13] Permission denied: 'generated/manifest.json'",
        rollback_complete=rollback_complete))
    assert error["code"] == code
    assert error["retryable"] is True
    assert error["details"] == {
        "stage": "core.projection",
        "rollback_complete": rollback_complete,
    }


@pytest.mark.parametrize("complete, pre_existing, code", [
    (True, False, "PROJECTION_FAILED"),
    (False, False, "INTERNAL_FAILURE"),
    (True, True, "VALIDATION_FAILED"),
])
def test_projection_input_details_preserve_the_rollback_classification(
    complete: bool, pre_existing: bool, code: str,
):
    change = ProjectionInputChanged(
        "no classifier words", changed_paths=("sources/registry/demo.yaml",),
        changed_paths_total=5)
    error = _resolved_dispatch_error(ProjectionFailure(
        "ordinary-looking failure", rollback_complete=complete,
        pre_existing_defect=pre_existing, input_change=change))
    assert error["code"] == code
    assert error["retryable"] is (not pre_existing)
    assert error["details"]["rollback_complete"] is complete
    assert error["details"]["reason"] == "CANONICAL_INPUTS_CHANGED"
    assert error["details"]["changed_paths"] == ["sources/registry/demo.yaml"]
    assert error["details"]["changed_paths_total"] == 5
    assert error["details"].get("pre_existing_defect", False) is pre_existing


def test_projection_error_maps_pre_existing_defect_to_validation_failed():
    """A pre-state that cannot publish is a validation refusal (JF-11)."""
    error = _resolved_dispatch_error(ProjectionFailure(
        "the published manifest no longer matches (drifted shape); rolled back "
        "completely but the restored pre-state cannot be re-published "
        "(TransactionFailure); the defect pre-exists this write",
        rollback_complete=True, pre_existing_defect=True))
    assert error["code"] == "VALIDATION_FAILED"
    assert error["retryable"] is False
    assert error["details"] == {
        "stage": "core.projection",
        "rollback_complete": True,
        "pre_existing_defect": True,
    }


def test_gateway_v2_classifies_unpublishable_prestate_as_validation_failed():
    """The pre-existing-defect case is recognized by typed flag (JF-11).

    Even a hostile message naming earlier classifier tokens (snapshot,
    projection, approval) must not divert the refusal: the flag decides,
    never the prose.
    """
    failure = TransactionFailure(
        "transaction failed canonical validation: E PARSE: some note has invalid "
        "YAML frontmatter; rolled back completely but the restored pre-state "
        "cannot be re-published (TransactionFailure); the defect pre-exists "
        "this write; snapshot projection approval",
        pre_existing_defect=True,
    )
    error = _classify_failure(2, str(failure), failure=failure)
    assert error["code"] == "VALIDATION_FAILED"
    assert error["retryable"] is False
    assert error["message"] == str(failure)
    # ... and without the flag the same prose is just prose.
    untyped = _classify_failure(2, str(failure))
    assert untyped["code"] == "INVALID_REQUEST", untyped


def test_gateway_v2_returns_typed_unknown_capability(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    envelope = _envelope(mini_repo)
    envelope["capability"] = "unknown.write"
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    refused = _run(repo_root, mini_repo, tmp_path / "unknown.json", envelope)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["ok"] is False
    assert response["error"]["code"] == "UNKNOWN_CAPABILITY"


def test_gateway_v2_rejects_duplicate_payload_approval(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    envelope = _envelope(mini_repo)
    envelope["payload"]["approve"] = True
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    refused = _run(repo_root, mini_repo, tmp_path / "duplicate-approval.json", envelope)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "INVALID_REQUEST"
    assert "belongs only in the envelope" in response["error"]["message"]


def _legacy_lock() -> dict:
    return {
        "schema_version": 1,
        "id": "legacy-archive-lock",
        "type": "legacy-archive-lock",
        "created_at": "2026-08-25T12:00:00+00:00",
        "entries": [],
        "excluded": {"count": 1, "status": "sealed-not-inspected"},
        "verification": {
            "verified_at": "2026-08-25T12:00:00+00:00",
            "status": "verified",
            "issues": [],
        },
    }


def _approved_v2(root: Path, *, capability: str, payload: dict,
                 revisions: dict[str, int], key: str) -> dict:
    envelope = {
        "schema_version": 2,
        "request_id": f"request-{key}",
        "idempotency_key": key,
        "capability": capability,
        "channel": "codex",
        "expected_snapshot": f"sha256:{canonical_fingerprint(root)}",
        "expected_revisions": revisions,
        "approval": {
            "kind": "operator-approval",
            "subject_sha256": "sha256:" + "0" * 64,
        },
        "payload": payload,
    }
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    return envelope


def test_vnext_v2_approval_binds_inline_record_and_needs_no_payload_boolean(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    envelope = _approved_v2(
        mini_repo,
        capability="legacy.archive.lock.publish",
        payload={"record": _legacy_lock()},
        revisions={"legacy-archive-lock": 0},
        key="legacy-inline-001",
    )
    applied = _run(repo_root, mini_repo, tmp_path / "legacy-inline.json", envelope)
    assert applied.returncode == 0, applied.stderr or applied.stdout
    response = json.loads(applied.stdout)
    assert response["ok"] is True
    assert response["transaction_id"]
    receipt = yaml.safe_load((mini_repo / response["receipt_path"]).read_text())
    assert receipt["schema_version"] == 2
    assert receipt["request"]["intent_sha256"] == intent_sha256(envelope)


def test_vnext_v2_refuses_file_path_as_approval_subject(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    draft = tmp_path / "mutable-lock.yaml"
    draft.write_text(yaml.safe_dump(_legacy_lock()), encoding="utf-8")
    envelope = _approved_v2(
        mini_repo,
        capability="legacy.archive.lock.publish",
        payload={"file": str(draft)},
        revisions={"legacy-archive-lock": 0},
        key="legacy-file-001",
    )
    refused = _run(repo_root, mini_repo, tmp_path / "legacy-file.json", envelope)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "INVALID_REQUEST"
    assert "requires an inline record" in response["error"]["message"]
    assert not (mini_repo / "operations/legacy/archive-lock.yaml").exists()


def test_vnext_direct_cli_cannot_create_a_receipt_v1(
    mini_repo: Path, repo_root: Path
):
    result = subprocess.run(
        [
            sys.executable,
            str(repo_root / "tools/los.py"),
            "--root", str(mini_repo),
            "legacy-archive-lock-publish",
            "--record", json.dumps(_legacy_lock()),
            "--approve",
            "--expected-snapshot", f"sha256:{canonical_fingerprint(mini_repo)}",
            "--expected-revision", "legacy-archive-lock=0",
        ],
        cwd=repo_root,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 2
    assert "must use GatewayEnvelopeV2" in result.stderr
    assert not (mini_repo / "operations/legacy/archive-lock.yaml").exists()
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


def test_ordinary_direct_cli_cannot_create_a_receipt_v1(
    mini_repo: Path, repo_root: Path
):
    result = subprocess.run(
        [
            sys.executable,
            str(repo_root / "tools/los.py"),
            "--root", str(mini_repo),
            "capture",
            "--json",
            "--title", "direct-write-refusal",
            "--text", "must pass through the gateway",
        ],
        cwd=repo_root,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 2
    assert "must use GatewayEnvelopeV2" in result.stderr
    assert not list((mini_repo / "work/inbox").glob("*.md"))
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


# --------------------------------------------------------------------------
# The request-scoped guard, end to end.
#
# `capture.create` and `garden.seed.create` name their own target file, so they
# guard the request rather than a path. That makes the guard string itself the
# contract between Core and every interface — and until 2026-08-29 the literal
# was written out in five places, the UI derived it after hashing the approval,
# and every capture and Garden seed the UI sent was refused. These tests derive
# the id from the one production helper, so a test can no longer agree with a
# copy of the bug.
# --------------------------------------------------------------------------


def test_request_scoped_guard_is_derived_from_one_production_helper():
    assert request_artifact_id("capture.create", "key-001") \
        == "capture-request:key-001"
    assert request_artifact_id("garden.seed.create", "key-001") \
        == "garden-request:key-001"
    with pytest.raises(ValueError, match="request-scoped"):
        request_artifact_id("unit.note.append", "key-001")
    with pytest.raises(ValueError, match="idempotency key"):
        request_artifact_id("capture.create", "   ")


def test_gateway_v2_guarded_capture_succeeds_and_returns_its_path(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    envelope = _envelope(mini_repo, text="guarded", key="capture-guarded-001")
    applied = _run(repo_root, mini_repo, tmp_path / "guarded.json", envelope)
    assert applied.returncode == 0, applied.stderr or applied.stdout
    response = json.loads(applied.stdout)
    assert response["ok"] is True
    assert response["replayed"] is False
    captured = response["result"]["captured"]
    assert captured.startswith("work/inbox/")
    assert (mini_repo / captured).read_text(encoding="utf-8").strip() == "guarded"
    assert response["result"]["artifact_revisions"] == {
        request_artifact_id("capture.create", "capture-guarded-001"): 1
    }


def test_gateway_v2_refuses_capture_with_an_empty_revision_guard(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    """An unguarded V2 write is a refusal, never a permissive default."""
    envelope = _envelope(mini_repo, key="capture-empty-guard-001")
    envelope["expected_revisions"] = {}
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    refused = _run(repo_root, mini_repo, tmp_path / "empty-guard.json", envelope)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["ok"] is False
    assert "cover exactly every transaction artifact" in response["error"]["message"]
    assert not list((mini_repo / "work/inbox").glob("*.md"))
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


def test_gateway_v2_refuses_capture_with_a_stale_revision_guard(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    envelope = _envelope(mini_repo, key="capture-stale-guard-001")
    envelope["expected_revisions"] = {
        request_artifact_id("capture.create", "capture-stale-guard-001"): 7
    }
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    refused = _run(repo_root, mini_repo, tmp_path / "stale-guard.json", envelope)
    assert refused.returncode == 3
    response = json.loads(refused.stdout)
    assert response["ok"] is False
    assert response["error"]["code"] == "REVISION_CONFLICT"
    assert response["error"]["retryable"] is True
    assert not list((mini_repo / "work/inbox").glob("*.md"))


def test_gateway_v2_refuses_a_guard_naming_someone_elses_request(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    """The guard has to be this request's, not merely well-formed."""
    envelope = _envelope(mini_repo, key="capture-foreign-guard-001")
    envelope["expected_revisions"] = {
        request_artifact_id("capture.create", "some-other-request"): 0
    }
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    refused = _run(repo_root, mini_repo, tmp_path / "foreign-guard.json", envelope)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["ok"] is False
    assert "cover exactly every transaction artifact" in response["error"]["message"]
    expected = request_artifact_id("capture.create", "capture-foreign-guard-001")
    assert f"artifacts=['{expected}']" in response["error"]["message"]
    assert not list((mini_repo / "work/inbox").glob("*.md"))


def test_gateway_v2_replay_returns_the_identical_capture_path(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    """A retry must answer the question the first call answered.

    Returning only bookkeeping forces the caller to guess where its capture
    went, or to send the write again to find out — which is precisely what
    idempotency exists to prevent.
    """
    envelope = _envelope(mini_repo, text="replayed body", key="capture-replay-path-001")
    first = _run(repo_root, mini_repo, tmp_path / "replay-first.json", envelope)
    assert first.returncode == 0, first.stderr or first.stdout
    first_response = json.loads(first.stdout)

    receipts_before = sorted(
        (mini_repo / "operations/transactions").glob("transaction-*.yaml")
    )
    captures_before = sorted((mini_repo / "work/inbox").glob("*.md"))
    assert len(captures_before) == 1

    second = _run(repo_root, mini_repo, tmp_path / "replay-second.json", envelope)
    assert second.returncode == 0, second.stderr or second.stdout
    second_response = json.loads(second.stdout)
    assert second_response["replayed"] is True
    assert second_response["result"]["replayed"] is True
    assert second_response["result"]["captured"] == first_response["result"]["captured"]
    assert second_response["transaction_id"] == first_response["transaction_id"]
    assert second_response["receipt_path"] == first_response["receipt_path"]
    assert second_response["snapshot_after"] == first_response["snapshot_after"]
    assert second_response["result"]["artifact_revisions"] \
        == first_response["result"]["artifact_revisions"]

    assert sorted((mini_repo / "work/inbox").glob("*.md")) == captures_before
    assert sorted(
        (mini_repo / "operations/transactions").glob("transaction-*.yaml")
    ) == receipts_before
    assert (mini_repo / second_response["result"]["captured"]).read_text(
        encoding="utf-8"
    ).strip() == "replayed body"


def test_gateway_v2_replay_of_a_tampered_receipt_fails_closed(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    """A receipt that cannot prove what was written is not evidence.

    The safe answer is a typed refusal. Rerunning the handler would duplicate a
    write that already committed, and inventing a path would be a lie about
    canonical state.
    """
    envelope = _envelope(mini_repo, text="tamper", key="capture-tampered-001")
    first = _run(repo_root, mini_repo, tmp_path / "tamper-first.json", envelope)
    assert first.returncode == 0, first.stderr or first.stdout
    first_response = json.loads(first.stdout)
    receipt_path = mini_repo / first_response["receipt_path"]

    captures_before = sorted((mini_repo / "work/inbox").glob("*.md"))
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    # A second write row: the receipt no longer describes one unambiguous file.
    receipt["writes"] = [
        *receipt["writes"],
        {
            "path": "work/inbox/not-this-one.md",
            "sha256_before": None,
            "sha256_after": "0" * 64,
            "created": True,
        },
    ]
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    refused = _run(repo_root, mini_repo, tmp_path / "tamper-replay.json", envelope)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["ok"] is False
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "exactly one write" in response["error"]["message"]
    assert sorted((mini_repo / "work/inbox").glob("*.md")) == captures_before


def test_gateway_v2_replay_refuses_a_receipt_written_out_of_scope(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    envelope = _envelope(mini_repo, text="scope", key="capture-out-of-scope-001")
    first = _run(repo_root, mini_repo, tmp_path / "scope-first.json", envelope)
    assert first.returncode == 0, first.stderr or first.stdout
    receipt_path = mini_repo / json.loads(first.stdout)["receipt_path"]

    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["writes"][0]["path"] = "knowledge/notes/elsewhere.md"
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    refused = _run(repo_root, mini_repo, tmp_path / "scope-replay.json", envelope)
    assert refused.returncode == 2
    response = json.loads(refused.stdout)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False, (
        "contradictory replay evidence is never retryable"
    )
    assert "declared scope" in response["error"]["message"]


def test_gateway_v2_replay_returns_the_identical_file_capture_path(
    mini_repo: Path, repo_root: Path, tmp_path: Path
):
    """The file-capture replay answers from the receipt, not from the source."""
    source = tmp_path / "file-replay-path.txt"
    source.write_bytes(b"approved file bytes")
    key = "capture-file-replay-path-001"
    envelope = _approved_v2(
        mini_repo,
        capability="capture.create",
        payload={"file": str(source), "file_sha256": file_sha256(source)},
        revisions={request_artifact_id("capture.create", key): 0},
        key=key,
    )
    first = _run(repo_root, mini_repo, tmp_path / "file-path-first.json", envelope)
    assert first.returncode == 0, first.stderr or first.stdout
    first_response = json.loads(first.stdout)

    # Deleting the source proves the replay never reopens it: a reread would
    # fail, and a reread of different bytes would silently answer about a file
    # nobody approved.
    source.unlink()
    replay = _run(repo_root, mini_repo, tmp_path / "file-path-replay.json", envelope)
    assert replay.returncode == 0, replay.stderr or replay.stdout
    replay_response = json.loads(replay.stdout)
    assert replay_response["replayed"] is True
    assert replay_response["result"]["captured"] \
        == first_response["result"]["captured"]
    assert (mini_repo / replay_response["result"]["captured"]).read_bytes() \
        == b"approved file bytes"


# ============================================================================
# Phase 2 — replay-evidence cross-binding (release-hardening 2026-08-29)
#
# One immutable, schema-validated evidence object is built from the
# idempotency ledger row and its named Receipt V2 before session ownership is
# touched. Every field named in the plan is cross-bound; a mismatch is always
# a non-retryable INTERNAL_FAILURE and never invokes the capability handler.
# ============================================================================

def _idempotency_ledger_path(root: Path) -> Path:
    return root / "operations" / "transactions" / "idempotency.yaml"


def _load_idempotency(root: Path) -> dict:
    return yaml.safe_load(_idempotency_ledger_path(root).read_text(encoding="utf-8"))


def _save_idempotency(root: Path, data: dict) -> None:
    _idempotency_ledger_path(root).write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
    )


def _committed(repo_root: Path, mini_repo: Path, tmp_path: Path,
              key: str) -> tuple[dict, dict, Path]:
    """Commit one ordinary capture; return (envelope, response, receipt_path).

    The caller must reuse the returned envelope object for any later replay
    call — rebuilding a fresh envelope from the current repository state would
    recompute ``expected_snapshot`` against post-commit state and change the
    intent hash, which is not what an exact retry ever does.
    """
    envelope = _envelope(mini_repo, text=key, key=key)
    result = _run(repo_root, mini_repo, tmp_path / f"{key}-commit.json", envelope)
    assert result.returncode == 0, result.stderr or result.stdout
    response = json.loads(result.stdout)
    return envelope, response, mini_repo / response["receipt_path"]


def _replay_refusal(repo_root: Path, mini_repo: Path, tmp_path: Path,
                    envelope: dict, key: str) -> dict:
    result = _run(
        repo_root, mini_repo, tmp_path / f"{key}-replay.json", envelope,
        replay_only=True,
    )
    assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
    response = json.loads(result.stdout)
    assert response["ok"] is False
    return response


def test_replay_missing_receipt_fails_closed(mini_repo: Path, repo_root: Path, tmp_path: Path):
    key = "capture-missing-receipt-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    captures_before = sorted((mini_repo / "work/inbox").glob("*.md"))
    receipt_path.unlink()

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "missing or non-canonical receipt" in response["error"]["message"]
    assert sorted((mini_repo / "work/inbox").glob("*.md")) == captures_before


def test_replay_receipt_path_outside_transaction_directory_fails_closed(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    key = "capture-escaping-receipt-001"
    envelope, _, _ = _committed(repo_root, mini_repo, tmp_path, key)
    ledger = _load_idempotency(mini_repo)
    ledger["entries"][key]["receipt_path"] = "../outside-the-repository.yaml"
    _save_idempotency(mini_repo, ledger)

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "unsafe receipt" in response["error"]["message"]


def test_replay_malformed_receipt_fails_closed(mini_repo: Path, repo_root: Path, tmp_path: Path):
    key = "capture-malformed-receipt-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    # A receipt that parses as YAML but is not a mapping at all.
    receipt_path.write_text("- just\n- a\n- list\n", encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "not a mapping" in response["error"]["message"]


def test_replay_duplicate_yaml_key_in_receipt_fails_closed(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """The unique-key loader must catch what ``yaml.safe_load`` silently allows."""
    key = "capture-duplicate-key-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    text = receipt_path.read_text(encoding="utf-8")
    # Any top-level scalar key repeated is a duplicate under the unique-key
    # loader, regardless of what the second value is.
    tampered = text + "\nstatus: committed\n"
    receipt_path.write_text(tampered, encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "unreadable" in response["error"]["message"]


def test_replay_transaction_id_mismatch_fails_closed(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    key = "capture-txid-mismatch-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["id"] = "transaction-99999999-999999-999"
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "id does not match" in response["error"]["message"]


def test_replay_receipt_capability_mismatch_fails_closed(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    key = "capture-capability-mismatch-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["capability"] = "garden.seed.create"
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "different capability" in response["error"]["message"]


def test_replay_non_committed_status_fails_closed(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """The receipt schema pins ``status`` to ``committed`` (a receipt is only
    ever written once a transaction commits), so an altered status is caught
    by schema validation before reaching the explicit status check — both
    layers refuse it, and either is an acceptable failure mode here.
    """
    key = "capture-not-committed-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["status"] = "rolled-back"
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "status" in response["error"]["message"] or "schema validation" in response["error"]["message"]


def test_replay_request_id_mismatch_fails_closed(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """Same idempotency key and intent, a genuinely different request id.

    ``intent_sha256`` deliberately excludes request identities, so this cannot
    be caught by the idempotency-conflict check alone — it needs its own
    cross-binding.
    """
    key = "capture-request-id-mismatch-001"
    envelope, _, _ = _committed(repo_root, mini_repo, tmp_path, key)

    resent = dict(envelope)
    resent["request_id"] = "request-a-completely-different-retry"
    result = _run(repo_root, mini_repo, tmp_path / "reqid-replay.json", resent, replay_only=True)
    assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
    response = json.loads(result.stdout)
    assert response["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert response["error"]["retryable"] is False
    assert "request id" in response["error"]["message"]
    assert envelope["request_id"] in response["error"]["message"]
    assert "saved envelope unchanged" in response["error"]["message"]


def test_replay_channel_mismatch_fails_closed(mini_repo: Path, repo_root: Path, tmp_path: Path):
    """Channel is part of the intent hash, so this can only be a tampered ledger."""
    key = "capture-channel-mismatch-001"
    envelope, _, _ = _committed(repo_root, mini_repo, tmp_path, key)
    ledger = _load_idempotency(mini_repo)
    ledger["entries"][key]["channel"] = "codex"
    _save_idempotency(mini_repo, ledger)

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "channel" in response["error"]["message"]


def test_replay_snapshot_mismatch_fails_closed(mini_repo: Path, repo_root: Path, tmp_path: Path):
    key = "capture-snapshot-mismatch-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["snapshot_after"] = "sha256:" + "f" * 64
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "snapshot does not match" in response["error"]["message"]


def test_replay_artifact_revision_mismatch_fails_closed(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    key = "capture-revision-mismatch-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    artifact = next(iter(receipt["artifact_revisions"]))
    receipt["artifact_revisions"][artifact]["after"] += 1
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "artifact revision does not match" in response["error"]["message"]


def test_replay_approval_subject_mismatch_fails_closed(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    key = "capture-approval-mismatch-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["request"]["approval"]["subject_sha256"] = "sha256:" + "a" * 64
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "approval subject" in response["error"]["message"]


def test_replay_unsafe_write_path_fails_closed(mini_repo: Path, repo_root: Path, tmp_path: Path):
    key = "capture-unsafe-path-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["writes"][0]["path"] = "../escaped.md"
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False


def test_replay_refuses_an_extra_capability_grant_injected_into_an_ordinary_receipt(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """A catalogue-real grant is not evidence it was ever actually issued.

    An ordinary gateway receipt (anything other than
    ``ai-action.delivery.apply``) may carry exactly the one grant its own
    top-level capability produced. Injecting a second, catalogue-valid grant
    (with correctly copied ``declared_writes``, so only the grant *set* is
    wrong) must still be refused — accepting it would let a tampered receipt
    launder a write into a completely unrelated capability's scope.
    """
    key = "capture-extra-grant-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["authority"]["grants"].append({
        "capability": "note.revise",
        "declared_writes": ["knowledge/notes/**"],
    })
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "exactly the top-level" in response["error"]["message"]


def test_replay_refuses_a_receipt_missing_its_top_level_grant(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """Swapping out the one legitimate grant for another real one is still a lie."""
    key = "capture-swapped-grant-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["authority"]["grants"] = [{
        "capability": "note.revise",
        "declared_writes": ["knowledge/notes/**"],
    }]
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "exactly the top-level" in response["error"]["message"]


def test_replay_refuses_a_service_owned_write_path_on_an_ordinary_receipt(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """The AI-action service-owned scope is not a blanket replay exemption.

    Only a receipt actually carrying an ``ai-action.delivery.apply`` grant may
    write under ``operations/ai-actions/requests/**``. A ``capture.create``
    receipt claiming a write there — with no such grant — must be refused
    exactly like any other out-of-scope write.
    """
    key = "capture-service-scope-001"
    envelope, _, receipt_path = _committed(repo_root, mini_repo, tmp_path, key)
    receipt = yaml.safe_load(receipt_path.read_text(encoding="utf-8"))
    receipt["writes"][0]["path"] = "operations/ai-actions/requests/forged/request.yaml"
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    response = _replay_refusal(repo_root, mini_repo, tmp_path, envelope, key)
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    assert response["error"]["retryable"] is False
    assert "declared scope" in response["error"]["message"]


def test_replay_only_with_no_ledger_row_never_invokes_the_handler(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    envelope = _envelope(mini_repo, text="never-committed", key="capture-never-committed-001")
    result = _run(
        repo_root, mini_repo, tmp_path / "no-row.json", envelope, replay_only=True,
    )
    assert result.returncode == 2
    response = json.loads(result.stdout)
    assert response["error"]["code"] == "UNCONFIRMED"
    assert not list((mini_repo / "work/inbox").glob("*.md"))
    assert not list((mini_repo / "operations/transactions").glob("transaction-*.yaml"))


def test_two_concurrent_replays_of_distinct_transactions_retain_both_rows(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """Concurrent exact replays for distinct writes must not lose either row.

    Before the operator lock wrapped replay lookup through session-ledger
    repair, this read-modify-write on the session ledger could race across
    processes and silently drop one gesture's ownership row.

    The ledger is deliberately left in place: replay now refuses outright
    rather than rebuilding a lost one, so deleting it here would test the
    refusal path instead of the concurrent merge this exists to guard.
    """
    from concurrent.futures import ThreadPoolExecutor

    keys = [f"capture-concurrent-{i:03d}" for i in range(4)]
    envelopes: dict[str, dict] = {}
    captured_paths = []
    for key in keys:
        envelope, response, _ = _committed(repo_root, mini_repo, tmp_path, key)
        envelopes[key] = envelope
        captured_paths.append(response["result"]["captured"])

    def replay(key: str):
        return _run(
            repo_root, mini_repo, tmp_path / f"{key}-concurrent-replay.json",
            envelopes[key], replay_only=True,
        )

    with ThreadPoolExecutor(max_workers=len(keys)) as pool:
        results = list(pool.map(replay, keys))

    for result in results:
        assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
        assert json.loads(result.stdout)["replayed"] is True

    ended = subprocess.run(
        [sys.executable, str(repo_root / "tools/los.py"), "--root", str(mini_repo), "session-end"],
        cwd=repo_root, text=True, capture_output=True,
    )
    assert ended.returncode == 0, ended.stderr or ended.stdout
    review = json.loads(ended.stdout)
    for path in captured_paths:
        assert path in review["touched"], (
            f"{path} is missing from session ownership — a concurrent replay lost this row"
        )
    assert len(set(captured_paths)) == len(captured_paths)


def test_two_concurrent_replays_of_the_same_transaction_do_not_duplicate_rows(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    key = "capture-same-transaction-concurrent-001"
    envelope, response, _ = _committed(repo_root, mini_repo, tmp_path, key)
    captured = response["result"]["captured"]

    from concurrent.futures import ThreadPoolExecutor

    def replay(i: int):
        return _run(
            repo_root, mini_repo, tmp_path / f"same-txn-replay-{i}.json",
            envelope, replay_only=True,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(replay, range(4)))

    for result in results:
        assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)

    ledger = json.loads(_session_ledger(mini_repo).read_text(encoding="utf-8"))
    assert list(ledger["paths"]).count(captured) == 1, (
        "concurrent replays of the same transaction must not duplicate the ownership row"
    )


def test_seal_envelope_helper_produces_submittable_capture(repo_root, mini_repo,
                                                           tmp_path):
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps({"text": "sealed by helper"}),
                            encoding="utf-8")
    out = tmp_path / "sealed.json"
    before = {path for path in mini_repo.rglob("*")}
    sealed = subprocess.run(
        [sys.executable, str(repo_root / "tools/seal_envelope.py"),
         "--root", str(mini_repo), "--capability", "capture.create",
         "--payload", "@" + str(payload_file), "--key", "seal-helper-001",
         "--revision", "capture-request:seal-helper-001=0",
         "--out", str(out)],
        capture_output=True, text=True)
    assert sealed.returncode == 0, sealed.stderr
    assert {path for path in mini_repo.rglob("*")} == before
    envelope = json.loads(out.read_text(encoding="utf-8"))
    assert envelope["capability"] == "capture.create"
    assert envelope["channel"] == "operator"
    assert envelope["idempotency_key"] == "seal-helper-001"
    assert envelope["approval"]["kind"] == "operator-approval"
    applied = _run(repo_root, mini_repo, tmp_path / "apply.json", envelope)
    assert applied.returncode == 0, applied.stdout
    assert json.loads(applied.stdout)["ok"] is True


def test_seal_envelope_cannot_mint_the_apps_own_provenance(repo_root, mini_repo,
                                                           tmp_path):
    """The `ui` channel is the app's own expression of "a human pressed a
    button", and admission admits a direct-user-gesture only from it. The
    app builds its envelopes in process, so a shell that could seal one
    could claim the app's provenance."""
    refused = subprocess.run(
        [sys.executable, str(repo_root / "tools/seal_envelope.py"),
         "--root", str(mini_repo), "--capability", "capture.create",
         "--payload", '{"text": "x"}', "--key", "seal-ui-001",
         "--channel", "ui", "--out", str(tmp_path / "sealed-ui.json")],
        capture_output=True, text=True)
    assert refused.returncode == 2
    assert "the LearningOS app" in refused.stderr
    assert not (tmp_path / "sealed-ui.json").exists()


def test_seal_envelope_still_seals_on_the_operator_channel(repo_root, mini_repo,
                                                           tmp_path):
    """The operator path is how Aram revises plans from the CLI. It must
    keep working; the defect was that scope was unbound, not that the
    path exists."""
    out = tmp_path / "sealed-operator.json"
    sealed = subprocess.run(
        [sys.executable, str(repo_root / "tools/seal_envelope.py"),
         "--root", str(mini_repo), "--capability", "capture.create",
         "--payload", '{"text": "x"}', "--key", "seal-operator-001",
         "--channel", "operator", "--out", str(out)],
        capture_output=True, text=True)
    assert sealed.returncode == 0, sealed.stderr
    envelope = json.loads(out.read_text(encoding="utf-8"))
    assert envelope["channel"] == "operator"


def test_seal_envelope_helper_refuses_out_inside_repo(repo_root, mini_repo,
                                                      tmp_path):
    refused = subprocess.run(
        [sys.executable, str(repo_root / "tools/seal_envelope.py"),
         "--root", str(mini_repo), "--capability", "capture.create",
         "--payload", '{"text": "x"}', "--key", "seal-helper-002",
         "--revision", "capture-request:seal-helper-002=0",
         "--out", str(mini_repo / "sealed.json")],
        capture_output=True, text=True)
    assert refused.returncode == 2
    assert "refusing to write" in refused.stderr
    assert not (mini_repo / "sealed.json").exists()


def test_seal_envelope_helper_mints_a_fresh_bounded_request_id(repo_root, mini_repo,
                                                              tmp_path):
    # §25c step 4: an exact retry keeps its key but needs a new request id,
    # or `los operations` merges the attempts into one explanation. A
    # longest legal key must still leave a legal request id.
    key = "k" * 128
    sealed = [subprocess.run(
        [sys.executable, str(repo_root / "tools/seal_envelope.py"),
         "--root", str(mini_repo), "--capability", "capture.create",
         "--payload", '{"text": "sealed twice"}', "--key", key,
         "--revision", f"{request_artifact_id('capture.create', key)}=0"],
        capture_output=True, text=True) for _ in range(2)]
    assert all(run.returncode == 0 for run in sealed), [r.stderr for r in sealed]
    envelopes = [json.loads(run.stdout) for run in sealed]
    first, second = (envelope["request_id"] for envelope in envelopes)
    assert first != second
    assert envelopes[0]["approval"] == envelopes[1]["approval"]
    applied = _run(repo_root, mini_repo, tmp_path / "apply.json", envelopes[1])
    assert applied.returncode == 0, applied.stdout
    assert json.loads(applied.stdout)["request_id"] == second


def test_replay_succeeds_when_later_write_in_same_session_updated_file(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """Defect A (replay): an exact replay of an already-committed envelope
    succeeds when a later gateway write in the same open session changed or
    moved a path the original receipt wrote. The session ledger proves the
    live bytes and the session ledger row for that file still equals the
    later write's post-state.
    """
    body1 = tmp_path / "body-a1-1.md"
    body1.write_text("Hello note initial\n", encoding="utf-8")
    note_rel = "knowledge/notes/mathematics/note-replay-a1.md"
    e1 = approved_v2_envelope(
        mini_repo,
        capability="note.create",
        payload={
            "note": {"id": "note-replay-a1", "title": "Replay Note A1", "path": note_rel},
            "body_file": str(body1),
            "body_file_sha256": file_sha256(body1),
        },
        artifact_ids=["note-replay-a1"],
        idempotency_key="note-a1-create",
    )
    res1 = _run(repo_root, mini_repo, tmp_path / "a1-req1.json", e1)
    assert res1.returncode == 0, res1.stderr or res1.stdout
    resp1 = json.loads(res1.stdout)
    assert resp1["ok"] is True
    assert resp1["replayed"] is False

    body2 = tmp_path / "body-a1-2.md"
    body2.write_text(
        "---\n"
        "id: note-replay-a1\n"
        "type: note\n"
        "title: Replay Note A1 Revised\n"
        "created: 2026-10-17\n"
        "role: synthesis\n"
        "---\n\n"
        "Hello note revised\n",
        encoding="utf-8",
    )
    e2 = approved_v2_envelope(
        mini_repo,
        capability="note.revise",
        payload={
            "note_id": "note-replay-a1",
            "file": str(body2),
            "file_sha256": file_sha256(body2),
        },
        artifact_ids=["note-replay-a1"],
        idempotency_key="note-a1-revise",
    )
    res2 = _run(repo_root, mini_repo, tmp_path / "a1-req2.json", e2)
    assert res2.returncode == 0, res2.stderr or res2.stdout
    assert json.loads(res2.stdout)["ok"] is True

    ledger_after_e2 = _load_session_ledger(mini_repo)
    row_e2 = ledger_after_e2["paths"][note_rel]

    replay = _run(repo_root, mini_repo, tmp_path / "a1-replay.json", e1, replay_only=True)
    assert replay.returncode == 0, replay.stderr or replay.stdout
    resp_replay = json.loads(replay.stdout)
    assert resp_replay["ok"] is True
    assert resp_replay["replayed"] is True
    assert resp_replay["transaction_id"] == resp1["transaction_id"]

    ledger_after_replay = _load_session_ledger(mini_repo)
    assert ledger_after_replay["paths"][note_rel] == row_e2


def test_replay_succeeds_after_session_end_commit_message_with_later_write(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """Defect A (replay): exact replay succeeds after session-end --commit-message
    already committed the receipt to Git HEAD, even if later transactions
    changed its paths.
    """
    _git_init(mini_repo)
    body1 = tmp_path / "body-a2-1.md"
    body1.write_text("Hello note initial A2\n", encoding="utf-8")
    note_rel = "knowledge/notes/mathematics/note-replay-a2.md"
    e1 = approved_v2_envelope(
        mini_repo,
        capability="note.create",
        payload={
            "note": {"id": "note-replay-a2", "title": "Replay Note A2", "path": note_rel},
            "body_file": str(body1),
            "body_file_sha256": file_sha256(body1),
        },
        artifact_ids=["note-replay-a2"],
        idempotency_key="note-a2-create",
    )
    res1 = _run(repo_root, mini_repo, tmp_path / "a2-req1.json", e1)
    assert res1.returncode == 0, res1.stderr or res1.stdout
    resp1 = json.loads(res1.stdout)
    assert resp1["ok"] is True

    body2 = tmp_path / "body-a2-2.md"
    body2.write_text(
        "---\n"
        "id: note-replay-a2\n"
        "type: note\n"
        "title: Replay Note A2 Revised\n"
        "created: 2026-10-17\n"
        "role: synthesis\n"
        "---\n\n"
        "Hello note revised A2\n",
        encoding="utf-8",
    )
    e2 = approved_v2_envelope(
        mini_repo,
        capability="note.revise",
        payload={
            "note_id": "note-replay-a2",
            "file": str(body2),
            "file_sha256": file_sha256(body2),
        },
        artifact_ids=["note-replay-a2"],
        idempotency_key="note-a2-revise",
    )
    res2 = _run(repo_root, mini_repo, tmp_path / "a2-req2.json", e2)
    assert res2.returncode == 0, res2.stderr or res2.stdout

    ended = subprocess.run(
        [sys.executable, str(repo_root / "tools/los.py"), "--root", str(mini_repo),
         "session-end", "--commit-message", "session committed after E2"],
        cwd=repo_root, text=True, capture_output=True,
    )
    assert ended.returncode == 0, ended.stderr or ended.stdout

    replay = _run(repo_root, mini_repo, tmp_path / "a2-replay.json", e1, replay_only=True)
    assert replay.returncode == 0, replay.stderr or replay.stdout
    resp_replay = json.loads(replay.stdout)
    assert resp_replay["ok"] is True
    assert resp_replay["replayed"] is True
    assert resp_replay["transaction_id"] == resp1["transaction_id"]


def test_replay_succeeds_after_session_end_close_released_receipt(
    mini_repo: Path, repo_root: Path, tmp_path: Path,
):
    """Defect A (replay): exact replay succeeds after session-end --close
    released the session. The released record names E1's receipt path and no
    session ledger file is recreated.
    """
    e1, resp1, _ = _committed(repo_root, mini_repo, tmp_path, "capture-a3-close-001")
    receipt_path = resp1["receipt_path"]

    ended = subprocess.run(
        [sys.executable, str(repo_root / "tools/los.py"), "--root", str(mini_repo),
         "session-end", "--close"],
        cwd=repo_root, text=True, capture_output=True,
    )
    assert ended.returncode == 0, ended.stderr or ended.stdout

    from learning_os.store.session_ledger import released_receipts_path as _released_receipts_path
    rel_path = _released_receipts_path(mini_repo)
    assert rel_path.is_file()
    released_data = json.loads(rel_path.read_text(encoding="utf-8"))
    assert receipt_path in released_data["receipts"]

    replay = _run(repo_root, mini_repo, tmp_path / "a3-replay.json", e1, replay_only=True)
    assert replay.returncode == 0, replay.stderr or replay.stdout
    resp_replay = json.loads(replay.stdout)
    assert resp_replay["ok"] is True
    assert resp_replay["replayed"] is True
    assert resp_replay["transaction_id"] == resp1["transaction_id"]
    assert not _session_ledger(mini_repo).is_file()


def test_prepare_review_envelope_seals_active_gateway_channel_or_operator():
    """Defect B (envelope channel): prepare_review_envelope seals the active
    gateway request's channel, else 'operator' (DEFAULT_SESSION_CHANNEL),
    instead of the hardcoded 'codex'.
    """
    outside = prepare_review_envelope(
        "note.revise", {"test": True}, "sha256:" + "0" * 64, {},
    )
    assert outside["channel"] == "operator"

    context = GatewayRequestContext(
        request_id="request-b1-ui-context",
        idempotency_key="key-b1-ui-context",
        capability="plan.template",
        channel="ui",
        intent_sha256="sha256:" + "1" * 64,
        approval_kind="direct-user-gesture",
        approval_subject_sha256="sha256:" + "1" * 64,
    )
    with gateway_request_context(context):
        inside = prepare_review_envelope(
            "note.revise", {"test": True}, "sha256:" + "0" * 64, {},
        )
        assert inside["channel"] == "ui"


def test_overnight_review_envelope_retains_named_session(monkeypatch):
    monkeypatch.setenv("LOS_SESSION_ID", "overnight-session")
    envelope = prepare_review_envelope("unit.plan.revise", {}, "sha256:" + "0" * 64, {})
    assert envelope["session_id"] == "overnight-session"
    assert envelope["approval"]["subject_sha256"] == intent_sha256(envelope)
