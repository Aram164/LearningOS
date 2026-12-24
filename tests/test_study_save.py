"""Step 3 study saving: permission, receipt and manifest-``earlier`` contract."""

from __future__ import annotations

from pathlib import Path

import yaml

from learning_os.domain.material_inventory import (
    earlier_problems,
    manifest_entry_problems,
)
from learning_os.store.contracts.json_schema import transaction_receipt_errors


def _receipt(**metadata: object) -> dict:
    return {
        "schema_version": 2,
        "id": "transaction-20261224-100000-001",
        "type": "transaction-receipt",
        "status": "committed",
        "capability": "study.save",
        "committed_at": "2026-12-24T10:00:00+01:00",
        "snapshot_before": "sha256:" + "1" * 64,
        "snapshot_after": "sha256:" + "2" * 64,
        "expected_revisions": {},
        "artifact_revisions": {"note-demo": {"before": 0, "after": 1}},
        "writes": [],
        "metadata": {
            "data_roots_sha256": "sha256:" + "3" * 64,
            "fingerprint_definition": 2,
            **metadata,
        },
        "authority": {
            "capability_contract_version": 2,
            "enforced": True,
            "grants": [],
        },
        "request": {
            "channel": "codex",
            "request_id": "request-study-1",
            "idempotency_key": "idem-study-1",
            "intent_sha256": "sha256:" + "6" * 64,
            "approval": {
                "kind": "operator-approval",
                "subject_sha256": "sha256:" + "7" * 64,
            },
        },
    }


def test_all_historical_receipts_still_validate(repo_root: Path) -> None:
    receipts = sorted((repo_root / "operations" / "transactions").glob("transaction-*.yaml"))
    assert len(receipts) == 530
    for path in receipts:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        present, errors = transaction_receipt_errors(repo_root, data)
        assert present
        assert errors == [], (path.name, [str(error) for error in errors])


def test_study_chat_receipt_requires_delegation_digest(repo_root: Path) -> None:
    run = {
        "id": "run-20261224-1a2b3c4d",
        "items": [{"id": "note-demo", "sha256": "5" * 64}],
    }
    base = dict(
        ingress="study-chat",
        run=run,
        created_ids=["note-demo"],
        updated_ids=[],
    )
    present, errors = transaction_receipt_errors(
        repo_root, _receipt(**base, delegation_sha256="sha256:" + "4" * 64)
    )
    assert present and errors == []

    without_digest = _receipt(**base)
    present, errors = transaction_receipt_errors(repo_root, without_digest)
    assert present and errors

    unknown_capability = _receipt(
        **base, delegation_sha256="sha256:" + "4" * 64
    )
    unknown_capability["capability"] = "note.create"
    present, errors = transaction_receipt_errors(repo_root, unknown_capability)
    assert present and errors

    wrong_channel = _receipt(**base, delegation_sha256="sha256:" + "4" * 64)
    wrong_channel["request"]["channel"] = "operator"
    present, errors = transaction_receipt_errors(repo_root, wrong_channel)
    assert present and errors


def test_study_agent_delegation_has_the_declared_shape(repo_root: Path) -> None:
    path = repo_root / "system/contracts/delegations/study-agent.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(data) == {
        "schema_version", "delegate", "granted_by", "granted", "expires",
        "status", "capability", "channel", "max_operations",
    }
    assert data["schema_version"] == 1
    assert data["delegate"] == "study-agent"
    assert data["granted_by"] == "aram"
    assert str(data["granted"]) == "2026-12-23"
    assert str(data["expires"]) == "2027-12-22"
    assert data["status"] == "suspended"
    assert data["capability"] == "study.save"
    assert data["channel"] == "codex"
    assert data["max_operations"] == 8


def test_manifest_entries_with_and_without_earlier_validate() -> None:
    without = {"size": 12, "sha256": "a" * 64}
    assert manifest_entry_problems(without) == []
    with_earlier = {
        "size": 12,
        "sha256": "a" * 64,
        "earlier": [
            {
                "sha256": "b" * 64,
                "date": "2026-12-24",
                "pages": {"40": 43, "12": None},
            }
        ],
    }
    assert manifest_entry_problems(with_earlier) == []
    assert manifest_entry_problems(with_earlier, allow_earlier=False) != []


def test_manifest_earlier_refuses_page_zero() -> None:
    entry = lambda pages: {  # noqa: E731
        "size": 12,
        "sha256": "a" * 64,
        "earlier": [
            {"sha256": "b" * 64, "date": "2026-12-24", "pages": pages}
        ],
    }
    assert earlier_problems(entry({"0": 4})["earlier"])
    assert earlier_problems(entry({"4": 0})["earlier"])
    assert earlier_problems(entry({"4": True})["earlier"])
    assert not earlier_problems(entry({"4": None})["earlier"])
