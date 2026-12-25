"""Step 4.2: "Understood", set only by Aram's click in the app."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from gateway_helpers import run_v2_capability
from repo_builders import rich_fixture, run_los

from learning_os.app.admission import UI_REVIEWED_ALLOWLIST, ingress_refusal
from learning_os.app.context import OpContext
from learning_os.app.handlers.study import point_mark_date, understood_set
from learning_os.domain.failures import WriteRefused
from learning_os.store.contracts.gateway import (
    INGRESS_CLI,
    INGRESS_KEEPER,
    INGRESS_STUDY_CHAT,
    GatewayRequestContext,
    gateway_request_context,
    intent_sha256,
)
from learning_os.store.fingerprint import canonical_fingerprint

TOPIC = "concept-expected-value"
POINT = "knowledge-demo-expectation"


def _envelope(root: Path, payload: dict, key: str, *, channel: str, kind: str) -> dict:
    envelope = {
        "schema_version": 2,
        "request_id": f"request-{key}",
        "idempotency_key": key,
        "capability": "understood.set",
        "channel": channel,
        "expected_snapshot": f"sha256:{canonical_fingerprint(root)}",
        "expected_revisions": {},
        "approval": {"kind": kind, "subject_sha256": "sha256:" + "0" * 64},
        "payload": payload,
    }
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    return envelope


def _ui_set(root: Path, payload: dict, key: str):
    envelope = _envelope(root, payload, key, channel="ui", kind="direct-user-gesture")
    return run_v2_capability(root, envelope, ingress_command="ui-capability")


def _observations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, day: str) -> None:
    path = tmp_path / "obs.json"
    path.write_text(json.dumps({"now": f"{day}T09:00:00+01:00"}), encoding="utf-8")
    monkeypatch.setenv("LOS_OBSERVATIONS", str(path))


def _core_digests(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or ".git" in path.parts or ".venv" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith("operations/diagnostics/"):
            continue
        out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def test_app_sets_topic_and_point_marks_and_undo_removes(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = mini_repo
    rich_fixture(root)
    _observations(tmp_path, monkeypatch, "2026-12-24")
    before = _core_digests(root)

    response = _ui_set(root, {"target": TOPIC, "understood": True}, "understood-topic")
    assert response.returncode == 0, response.stderr
    result = json.loads(response.stdout)
    assert result["ok"] is True
    assert result["transaction_id"] is None and result["receipt_path"] is None
    assert result["result"]["understood_on"] == "2026-12-24"
    assert POINT in result["result"]["points_shown"]

    marks_path = root.parent / "reading-memory/study/marks/understood.json"
    stored = json.loads(marks_path.read_text(encoding="utf-8"))
    assert stored["marks"] == [{
        "target": TOPIC,
        "understood_on": "2026-12-24",
        "points_shown": [POINT],
    }]

    # A point added later is open: the stored snapshot of points_shown is fixed.
    assert point_mark_date(
        __import__("learning_os.store.loader", fromlist=["load_repo"]).load_repo(root),
        {"concept-expected-value": stored["marks"][0]},
        "knowledge-later-added",
    ) is None

    # The mark lives outside Core: no Core file, receipt, log or generated file changed.
    assert _core_digests(root) == before
    assert not list((root / "operations/transactions").glob("transaction-*.yaml"))

    # The app's read learns the mark: inspect shows the date to the agent and to the app.
    text = run_los(root, "inspect", TOPIC, "--text")
    assert text.returncode == 0, text.stderr
    assert "Aram marked this understood on 24 December 2026." in text.stdout
    payload = json.loads(run_los(root, "inspect", TOPIC, "--json").stdout)
    assert payload["understood_on"] == "2026-12-24"
    unit_payload = json.loads(run_los(root, "inspect", "unit-demo-l01", "--json").stdout)
    assert unit_payload["knowledge_point_marks"] == {POINT: "2026-12-24"}

    # Marking all points does not mark the whole.
    undo = _ui_set(root, {"target": TOPIC, "understood": False}, "understood-topic-undo")
    assert undo.returncode == 0, undo.stderr
    assert json.loads(undo.stdout)["result"]["understood"] is False
    point = _ui_set(root, {"target": POINT, "understood": True}, "understood-point")
    assert point.returncode == 0, point.stderr
    point_result = json.loads(point.stdout)["result"]
    assert point_result["points_shown"] == [POINT]
    topic_json = json.loads(run_los(root, "inspect", TOPIC, "--json").stdout)
    assert "understood_on" not in topic_json
    point_json = json.loads(run_los(root, "inspect", POINT, "--json").stdout)
    assert point_json["type"] == "lecture-point"
    assert point_json["understood_on"] == "2026-12-24"
    assert "Aram marked this understood on 24 December 2026." not in run_los(
        root, "inspect", TOPIC, "--text").stdout

    removed = _ui_set(root, {"target": POINT, "understood": False}, "understood-point-undo")
    assert removed.returncode == 0, removed.stderr
    assert json.loads(marks_path.read_text(encoding="utf-8"))["marks"] == []


def test_only_the_app_door_reaches_the_handler(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = mini_repo
    _observations(tmp_path, monkeypatch, "2026-12-24")

    # Terminal capability request with operator approval is refused by the handler itself.
    envelope = _envelope(root, {"target": TOPIC, "understood": True},
                         "understood-cli", channel="operator", kind="operator-approval")
    refused = run_v2_capability(root, envelope)
    assert refused.returncode == 2, refused.stdout + refused.stderr
    assert "Only your click in the LearningOS app" in refused.stdout

    # The study door and the Keeper door refuse before and inside the handler.
    assert ingress_refusal(INGRESS_STUDY_CHAT, "codex", "understood.set", "operator-approval")
    assert ingress_refusal(INGRESS_KEEPER, "system-task", "understood.set", "operator-approval")

    ctx = OpContext(root=root, operation="understood.set", channel="operator",
                    invocation="command", gateway=None)
    for ingress in (INGRESS_CLI, INGRESS_STUDY_CHAT, INGRESS_KEEPER):
        gateway = GatewayRequestContext(
            request_id="r", idempotency_key="k", capability="understood.set",
            channel="operator", intent_sha256="sha256:" + "0" * 64,
            approval_kind="operator-approval",
            approval_subject_sha256="sha256:" + "0" * 64,
            expected_snapshot=None, ingress=ingress,
        )
        with gateway_request_context(gateway):
            with pytest.raises(WriteRefused, match="Only your click"):
                understood_set(ctx, {"target": TOPIC, "understood": True})
    # No request context at all (direct CLI) refuses in the handler too.
    with pytest.raises(WriteRefused, match="Only your click"):
        understood_set(ctx, {"target": TOPIC, "understood": True})
    direct = run_los(root, "understood-set", "--target", TOPIC, "--understood")
    assert direct.returncode == 2
    assert "Only your click" in direct.stderr

    assert "understood.set" in UI_REVIEWED_ALLOWLIST
    assert not (root.parent / "reading-memory/study/marks/understood.json").exists()


def test_unknown_target_refused(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _observations(tmp_path, monkeypatch, "2026-12-24")
    refused = _ui_set(mini_repo, {"target": "concept-does-not-exist", "understood": True}, "unknown")
    assert refused.returncode == 2
    assert 'No topic or lecture point has the ID "concept-does-not-exist".' in json.loads(refused.stdout)["error"]["message"]
