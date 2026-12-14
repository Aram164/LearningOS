"""Core never emits a definitive no-commit code at the commit boundary.

The UI's ``DEFINITIVE_NO_COMMIT_CODES`` list is proof that an interrupted
retry may discard its recovery record. Core owns the emitting paths, so this
test parses the sibling UI's list and pins every ambiguous commit-boundary
outcome — uncertain publication, a post-commit hook failure, an incomplete
rollback, recovery conflicts, and projection failures without a proven
complete rollback — to ``INTERNAL_FAILURE``. Standalone Core skips when the
sibling UI checkout is absent; a present checkout whose contract is missing
or unparseable is a failure, never a skip.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from gateway_helpers import approved_v2_envelope, request_artifact_id
from test_transaction_faults import _inflight_dirs, _receipt_parent_eio

import learning_os.app.pipeline as pipeline_module
import learning_os.store.transactions as transaction_module
from learning_os.app.pipeline import _resolved_dispatch_error
from learning_os.domain.failures import (
    PostCommitFailure,
    ProjectionFailure,
    TransactionPublicationUncertain,
    TransactionRecoveryConflict,
    TransactionRollbackIncomplete,
    TransactionValidationFailure,
)
from learning_os.store.contracts.capability_catalog import command_definitions
from learning_os.store.diagnostics import tracer as diag_tracer
from learning_os.store.diagnostics.store import bind_store
from learning_os.store.session_ledger import session_ledger
from learning_os.store.transactions import TransactionService

pytestmark = pytest.mark.paired

UI_ROOT = Path(__file__).resolve().parents[2] / "obsidian-ui"
UI_CONTRACT = Path("src") / "contracts" / "gateway-v2.ts"


def _definitive_codes() -> list[str]:
    """Parse the sibling UI's definitive no-commit list.

    Skips only when the sibling checkout is absent. A present UI whose
    contract is missing or cannot be parsed fails the test: the list drives
    every assertion here, so a silent parse failure must never make the
    invariant vacuous.
    """
    if not UI_ROOT.is_dir():
        pytest.skip("definitive-code invariant needs the sibling obsidian-ui checkout")
    contract = UI_ROOT / UI_CONTRACT
    if not contract.is_file():
        pytest.fail(f"UI gateway contract is missing: {contract}")
    match = re.search(
        r"export const DEFINITIVE_NO_COMMIT_CODES\s*:\s*readonly string\[\]\s*=\s*\[(.*?)\]",
        contract.read_text(encoding="utf-8"),
        re.S,
    )
    if match is None:
        pytest.fail(f"cannot parse DEFINITIVE_NO_COMMIT_CODES from {contract}")
    codes = re.findall(r"'([A-Z_]+)'", match.group(1))
    assert codes, "DEFINITIVE_NO_COMMIT_CODES parsed empty"
    assert {"PROJECTION_FAILED", "VALIDATION_FAILED"} <= set(codes)
    assert "INTERNAL_FAILURE" not in codes
    assert "IDEMPOTENCY_CONFLICT" not in codes
    return codes


def _assert_never_definitive(response: dict, codes: list[str]) -> None:
    assert response["error"]["code"] == "INTERNAL_FAILURE"
    for code in codes:
        assert response["error"]["code"] != code


def _run_gateway(root: Path, envelope: dict) -> pipeline_module.Outcome:
    bind_store(root)
    attempt = diag_tracer.begin_attempt({"capability": envelope["capability"]})
    return pipeline_module.run_gateway(
        root,
        envelope,
        requested=envelope["capability"],
        definitions=command_definitions(root),
        attempt=attempt,
        replay_only=False,
    )


def _capture_envelope(root: Path, key: str, text: str) -> dict:
    return approved_v2_envelope(
        root,
        capability="capture.create",
        payload={"text": text},
        artifact_ids=[request_artifact_id("capture.create", key)],
        idempotency_key=key,
    )


def test_publication_uncertainty_never_emits_a_definitive_code(
    mini_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codes = _definitive_codes()
    envelope = _capture_envelope(mini_repo, "definitive-uncertain", "uncertain capture")
    fake_fsync, fired = _receipt_parent_eio(mini_repo)
    monkeypatch.setattr(transaction_module.os, "fsync", fake_fsync)

    outcome = _run_gateway(mini_repo, envelope)

    assert fired, "the fault must land on the receipt-parent synchronization"
    assert outcome.commit == "unknown"
    assert outcome.error is not None
    assert outcome.error["code"] == "INTERNAL_FAILURE"
    assert outcome.error["details"]["stage"] == "core.receipt"
    response = json.loads(outcome.stdout)
    assert response["ok"] is False
    _assert_never_definitive(response, codes)

    receipts = list(
        (mini_repo / "operations" / "transactions").glob("transaction-*.yaml")
    )
    assert len(receipts) == 1
    assert len(_inflight_dirs(mini_repo)) == 1, (
        "uncertainty preserves the recovery journal"
    )
    inbox = [p for p in (mini_repo / "work" / "inbox").iterdir() if p.is_file()]
    assert len(inbox) == 1, "the forward capture must not roll back"
    assert "uncertain capture" in inbox[0].read_text(encoding="utf-8")


def test_post_commit_failure_never_emits_a_definitive_code(
    mini_repo: Path, tmp_path: Path
) -> None:
    codes = _definitive_codes()
    ledger = session_ledger(mini_repo.resolve())
    assert not ledger.exists()
    ledger.mkdir()
    try:
        envelope = _capture_envelope(
            mini_repo, "definitive-post-commit", "post-commit capture"
        )
        outcome = _run_gateway(mini_repo, envelope)
    finally:
        ledger.rmdir()

    assert outcome.commit == "committed"
    assert outcome.error is not None
    assert outcome.error["code"] == "INTERNAL_FAILURE"
    assert outcome.error["details"] == {"stage": "core.commit", "committed": True}
    response = json.loads(outcome.stdout)
    assert response["ok"] is False
    _assert_never_definitive(response, codes)
    assert list(
        (mini_repo / "operations" / "transactions").glob("transaction-*.yaml")
    ), "the durable receipt survives the post-commit fault"

    # Positive control: the same capture without the ledger fault succeeds.
    from conftest import build_mini_repo

    clean = build_mini_repo(tmp_path / "control")
    control = _run_gateway(
        clean, _capture_envelope(clean, "definitive-control", "control capture")
    )
    assert json.loads(control.stdout)["ok"] is True


def test_incomplete_rollback_never_emits_a_definitive_code(
    mini_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codes = _definitive_codes()
    real_validate = TransactionService._validate
    foreign = b"foreign\n"

    def hostile_validate(self, run, validate_state, fingerprint):
        real_validate(self, run, validate_state, fingerprint)
        inbox = (mini_repo / "work" / "inbox").resolve()
        targets = [
            path for path in run.normalized_writes
            if path.resolve().is_relative_to(inbox)
        ]
        assert len(targets) == 1
        targets[0].write_bytes(foreign)
        raise TransactionValidationFailure("injected validation failure")

    monkeypatch.setattr(TransactionService, "_validate", hostile_validate)
    envelope = _capture_envelope(
        mini_repo, "definitive-rollback", "rollback-incomplete capture"
    )

    outcome = _run_gateway(mini_repo, envelope)

    assert outcome.commit == "unknown"
    assert outcome.error is not None
    assert outcome.error["code"] == "INTERNAL_FAILURE"
    assert outcome.error["details"] == {"rollback_complete": False}
    response = json.loads(outcome.stdout)
    assert response["ok"] is False
    _assert_never_definitive(response, codes)

    targets = [p for p in (mini_repo / "work" / "inbox").iterdir() if p.is_file()]
    assert len(targets) == 1
    assert targets[0].read_bytes() == foreign
    assert len(_inflight_dirs(mini_repo)) == 1, "an ambiguous rollback preserves its journal"
    assert not list(
        (mini_repo / "operations" / "transactions").glob("transaction-*.yaml")
    )


@pytest.mark.parametrize(
    ("rollback_complete", "pre_existing_defect", "expected"),
    [
        (True, False, "PROJECTION_FAILED"),
        (False, False, "INTERNAL_FAILURE"),
        (True, True, "VALIDATION_FAILED"),
    ],
)
def test_projection_failure_is_definitive_only_when_rollback_is_complete(
    rollback_complete: bool, pre_existing_defect: bool, expected: str
) -> None:
    codes = _definitive_codes()
    error = _resolved_dispatch_error(
        ProjectionFailure(
            "projection failed",
            rollback_complete=rollback_complete,
            pre_existing_defect=pre_existing_defect,
        )
    )
    assert error["code"] == expected
    assert (error["code"] in codes) == rollback_complete
    assert error["details"]["rollback_complete"] is rollback_complete


def test_every_commit_boundary_failure_maps_to_internal_failure() -> None:
    codes = _definitive_codes()
    failures = [
        PostCommitFailure(
            "x", transaction_id="t", receipt_path="r", snapshot_after="s"
        ),
        TransactionPublicationUncertain("x", transaction_id="t", receipt_path="r"),
        TransactionRollbackIncomplete("x"),
        TransactionRecoveryConflict("x", transaction_id="t"),
    ]
    for exc in failures:
        error = _resolved_dispatch_error(exc)
        assert error["code"] == "INTERNAL_FAILURE", type(exc).__name__
        assert error["code"] not in codes, type(exc).__name__
