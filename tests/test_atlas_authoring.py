"""Actual V2 transactions against synthetic records, never the learner's graph."""
import json
from pathlib import Path

import jsonschema
import pytest
import yaml
from gateway_helpers import approved_v2_call, approved_v2_envelope, file_sha256, run_v2_capability
from repo_builders import run_los

from learning_os.store.contracts.gateway import intent_sha256

EXECUTION_ROOT = Path(__file__).resolve().parents[1]
OLD = {"from": "concept-variance", "type": "builds-on", "to": "concept-expected-value"}
REGISTRY = "registry-concept-relations"


def change(root, operations, key):
    return approved_v2_call(root, capability="concept.relations.change",
                            payload={"change": {"operations": operations}},
                            artifact_ids=[REGISTRY], idempotency_key=key)


def test_manual_edit_remove_add_and_replay(mini_repo):
    new = {**OLD, "context": "My own reasoning", "source": "note-demo"}
    result = change(mini_repo, [{"action": "replace", "old": OLD, "new": new}], "edit")
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["snapshot_after"]
    result = change(mini_repo, [{"action": "remove", "old": new}], "remove")
    assert result.returncode == 0, result.stdout + result.stderr
    result = change(mini_repo, [{"action": "add", "new": OLD}], "add")
    assert result.returncode == 0, result.stdout + result.stderr
    data = yaml.safe_load((mini_repo / "knowledge/concept-relations.yaml").read_text())
    assert data["relations"] == [OLD]


def test_invalid_batch_rolls_back_and_exact_old_is_required(mini_repo):
    path = mini_repo / "knowledge/concept-relations.yaml"
    before = path.read_bytes()
    for index, row in enumerate((OLD, {**OLD, "to": "concept-missing"},
                                 {**OLD, "source": "note-missing"})):
        result = change(mini_repo, [{"action": "add", "new": row}], f"invalid-{index}")
        assert result.returncode != 0, result.stdout
        assert path.read_bytes() == before
    result = change(mini_repo, [{"action": "remove", "old": {**OLD, "context": "not the original"}}], "wrong-old")
    assert result.returncode != 0
    assert path.read_bytes() == before


def test_requires_beside_builds_on_is_not_a_prerequisite_cycle(mini_repo):
    """ADR-032: builds-on is semantic; only two requires edges can close a strict cycle."""
    reverse = {"from": OLD["to"], "type": "requires", "to": OLD["from"]}
    result = change(mini_repo, [{"action": "add", "new": reverse}], "reverse-requires")
    assert result.returncode == 0, result.stdout + result.stderr
    data = yaml.safe_load((mini_repo / "knowledge/concept-relations.yaml").read_text())
    assert data["relations"] == [OLD, reverse]


def test_question_survives_relation_removal_and_can_reopen(mini_repo):
    note_id = "note-atlas-my-question"
    question = {"id": note_id, "title": "Why?", "text": "Why does this follow?\nMy wording.",
                "target": OLD}
    result = approved_v2_call(mini_repo, capability="atlas.question.save", payload={"question": question},
                              artifact_ids=[note_id], idempotency_key="question")
    assert result.returncode == 0, result.stdout + result.stderr
    result = change(mini_repo, [{"action": "remove", "old": OLD}], "question-edge-remove")
    assert result.returncode == 0, result.stdout + result.stderr
    for state in ("resolved", "open"):
        result = approved_v2_call(mini_repo, capability="atlas.question.save",
                                  payload={"question": {"id": note_id, "state": state, "answer_notes": ["note-demo"]}},
                                  artifact_ids=[note_id], idempotency_key=f"question-{state}")
        assert result.returncode == 0, result.stdout + result.stderr
    result = run_los(mini_repo, "atlas-context", OLD["from"])
    data = json.loads(result.stdout)
    assert data["relations"] == []
    assert data["questions"][0]["target"] == OLD
    assert data["questions"][0]["state"] == "open"
    assert "Why does this follow?\nMy wording." in (mini_repo / f"knowledge/notes/questions/{note_id}.md").read_text()


def test_no_direct_cli_bypass(mini_repo):
    result = run_los(mini_repo, "concept-relations-change", "--change",
                     json.dumps({"operations": [{"action": "remove", "old": OLD}]}))
    assert result.returncode != 0
    assert yaml.safe_load((mini_repo / "knowledge/concept-relations.yaml").read_text())["relations"] == [OLD]


def test_atlas_question_payload_schema_types_its_fields(repo_root: Path):
    schema = json.loads((repo_root / "system/schema/capabilities/atlas.question.save.schema.json").read_text())
    question = schema["properties"]["question"]
    assert set(question["properties"]) == {"id", "title", "text", "target", "state", "answer_notes"}
    assert question["required"] == ["id"]
    assert question["additionalProperties"] is False
    validator = jsonschema.Draft202012Validator(schema)
    validator.validate({"question": {"id": "note-atlas-x"}})
    with pytest.raises(jsonschema.ValidationError):
        validator.validate({"question": {"id": "note-atlas-x", "bogus": 1}})
    with pytest.raises(jsonschema.ValidationError):
        validator.validate({"question": {"title": "no id"}})


def test_pinned_row_only_unpins_and_decorated_remove_refused(mini_repo):
    pinned = {**OLD, "pinned": True}
    result = change(mini_repo, [{"action": "replace", "old": OLD, "new": pinned}], "pin")
    assert result.returncode == 0, result.stdout + result.stderr
    # Any other edit to a pinned row is refused.
    result = change(mini_repo, [{"action": "replace", "old": pinned,
                                 "new": {**pinned, "context": "sneaky"}}], "pinned-edit")
    assert result.returncode != 0
    # Hard deletion of a decorated row is refused.
    result = change(mini_repo, [{"action": "remove", "old": pinned}], "pinned-remove")
    assert result.returncode != 0
    # The exact unpin toggle is the one allowed change.
    result = change(mini_repo, [{"action": "replace", "old": pinned,
                                 "new": {**pinned, "pinned": False}}], "unpin")
    assert result.returncode == 0, result.stdout + result.stderr
    data = yaml.safe_load((mini_repo / "knowledge/concept-relations.yaml").read_text())
    assert data["relations"] == [{**OLD, "pinned": False}]
    # Decoration is decided by value, as the app decides it: an unpinned row
    # is removable, so the Remove the app offers after unpinning is admitted.
    result = change(mini_repo, [{"action": "remove", "old": {**OLD, "pinned": False}}], "unpinned-remove")
    assert result.returncode == 0, result.stdout + result.stderr


def test_retract_requires_reason_and_keeps_history(mini_repo):
    result = change(mini_repo, [{"action": "replace", "old": OLD,
                                 "new": {**OLD, "status": "retracted"}}], "retract-noreason")
    assert result.returncode != 0
    retracted = {**OLD, "status": "retracted", "status_reason": "superseded by review"}
    result = change(mini_repo, [{"action": "replace", "old": OLD, "new": retracted}], "retract")
    assert result.returncode == 0, result.stdout + result.stderr
    data = yaml.safe_load((mini_repo / "knowledge/concept-relations.yaml").read_text())
    assert data["relations"] == [retracted]


def test_veto_without_reason_writes_default_reason(mini_repo):
    result = change(mini_repo, [{"action": "replace", "old": OLD,
                                 "new": {**OLD, "status": "vetoed"}}], "veto-noreason")
    assert result.returncode == 0, result.stdout + result.stderr
    data = yaml.safe_load((mini_repo / "knowledge/concept-relations.yaml").read_text())
    assert data["relations"] == [{**OLD, "status": "vetoed",
                                  "status_reason": "rejected by Aram"}]


def test_evidence_state_precedence():
    from learning_os.domain.relations import enriched_relation, evidence_state
    assert evidence_state({}) == "missing"
    assert evidence_state({"evidence": [{"source_id": "source-x"}]}) == "verified"
    assert evidence_state({"evidence": [{"source_id": "source-x"}]}, ["stale"]) == "stale"
    assert evidence_state({"evidence_disputed": True,
                           "evidence": [{"source_id": "source-x"}]}, ["stale"]) == "disputed"
    old = {"from": "concept-a", "type": "requires", "to": "concept-b"}
    assert enriched_relation(old)["status"] == "active"
    assert "status" not in old  # stored rows are not rewritten by projection


def test_atlas_question_save_refuses_a_non_object_target(mini_repo):
    result = run_los(mini_repo, "atlas-question-save", "--question",
                     json.dumps({"id": "note-atlas-new", "title": "T",
                                 "text": "Why?", "target": "concept-expected-value"}))
    assert result.returncode == 2, result.stdout + result.stderr
    assert "question target must be an object" in result.stderr


# ---- origin and the Atlas keeper (ADR-024 amendment, 2026-11-23) -------------

ADDED = {"from": "concept-expected-value", "type": "motivates", "to": "concept-variance"}
DELEGATION = "system/contracts/delegations/atlas-keeper.yaml"


def change_as(root, channel, operations, key):
    """One envelope from `channel`: `ui` is Aram's click, `system-task` the keeper."""
    envelope = approved_v2_envelope(
        root, capability="concept.relations.change",
        payload={"change": {"operations": operations}},
        artifact_ids=[REGISTRY], idempotency_key=key)
    envelope["channel"] = channel
    if channel == "ui":
        envelope["approval"]["kind"] = "direct-user-gesture"
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    if channel == "system-task":
        from types import SimpleNamespace

        from learning_os.adapters.study_broker import StudyBroker

        broker = StudyBroker(
            root, "00000000-0000-4000-8000-000000000029",
            profile="keeper", execution_root=EXECUTION_ROOT,
        )
        result = broker.handle_request({
            "tool": "los",
            "argv": ["capability", envelope["capability"], "--payload-file", "-"],
            "stdin_text": json.dumps(envelope),
            "cwd": str(root),
        })
        return SimpleNamespace(
            returncode=result.exit_code, stdout=result.stdout, stderr=result.stderr)
    return run_v2_capability(root, envelope)


def _delegate(root, **overrides):
    """A delegation that stays valid whenever the suite runs."""
    fields = {"schema_version": 1, "delegate": "atlas-keeper", "granted_by": "aram",
              "granted": "2026-01-01", "expires": "2099-12-31", "status": "active",
              "capability": "concept.relations.change", "channel": "system-task",
              "max_operations": 50, **overrides}
    lines = [f"{key}: {value}" for key, value in fields.items()]
    (root / DELEGATION).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _cited(root, row=ADDED):
    from test_practice_verification import _binding
    return {**row, "evidence": [_binding(root)]}


def _relations(root):
    return yaml.safe_load((root / "knowledge/concept-relations.yaml").read_text())["relations"]


def test_the_shipped_delegation_has_the_declared_shape(repo_root: Path):
    data = yaml.safe_load((repo_root / DELEGATION).read_text())
    assert data["status"] in {"active", "suspended"}
    assert data["channel"] == "system-task"
    assert data["capability"] == "concept.relations.change"
    assert 1 <= data["max_operations"] <= 50
    assert data["granted"] <= data["expires"]


def test_app_additions_are_recorded_as_arams(mini_repo):
    result = change_as(mini_repo, "ui", [{"action": "add", "new": ADDED}], "ui-add")
    assert result.returncode == 0, result.stdout + result.stderr
    assert {**ADDED, "origin": "aram"} in _relations(mini_repo)
    claimed = change_as(mini_repo, "ui", [{"action": "add", "new": {
        "from": "concept-variance", "type": "motivates", "to": "concept-expected-value",
        "origin": "pilot"}}], "ui-claims-pilot")
    assert claimed.returncode != 0 and "is recorded as origin aram" in claimed.stdout + claimed.stderr


def test_keeper_writes_only_under_an_active_delegation(mini_repo):
    cited = _cited(mini_repo)
    (mini_repo / DELEGATION).unlink()
    for state, key in ((None, "missing"), ({"status": "suspended"}, "suspended"),
                       ({"expires": "2020-01-01", "granted": "2019-01-01"}, "expired")):
        if state is not None:
            _delegate(mini_repo, **state)
        result = change_as(mini_repo, "system-task", [{"action": "add", "new": cited}], f"keeper-{key}")
        assert result.returncode != 0, key
        assert "has no active delegation" in result.stdout + result.stderr, key
    assert cited not in _relations(mini_repo)


def test_keeper_refuses_non_integer_delegation_versions(mini_repo):
    """A bool or float comparing equal to 1 is not schema version 1."""
    cited = _cited(mini_repo)
    for version, key in ((True, "bool"), (1.0, "float")):
        _delegate(mini_repo, schema_version=version)
        result = change_as(
            mini_repo, "system-task", [{"action": "add", "new": cited}],
            f"keeper-bad-version-{key}")
        assert result.returncode != 0, key
        assert "has no active delegation" in result.stdout + result.stderr, key
    assert cited not in _relations(mini_repo)


def test_keeper_adds_cited_relations_as_pilot_with_a_receipt(mini_repo):
    _delegate(mini_repo)
    cited = _cited(mini_repo)
    uncited = change_as(mini_repo, "system-task", [{"action": "add", "new": ADDED}], "keeper-uncited")
    assert uncited.returncode != 0 and "must cite at least one verified quote" in uncited.stdout + uncited.stderr
    result = change_as(mini_repo, "system-task", [{"action": "add", "new": cited}], "keeper-add")
    assert result.returncode == 0, result.stdout + result.stderr
    assert {**cited, "origin": "pilot"} in _relations(mini_repo)
    receipt = yaml.safe_load((mini_repo / json.loads(result.stdout)["receipt_path"]).read_text())
    assert receipt["request"]["channel"] == "system-task"
    assert receipt["metadata"]["ingress"] == "keeper-broker"
    assert receipt["metadata"]["delegation_sha256"] == file_sha256(mini_repo / DELEGATION)
    assert receipt["request"]["approval"]["kind"] == "operator-approval"


def test_keeper_broker_seals_and_submits_only_relations(mini_repo, tmp_path):
    from learning_os.adapters.study_broker import StudyBroker

    _delegate(mini_repo, max_operations=1)
    assert not (mini_repo / "tools/learning_os").exists()
    broker = StudyBroker(
        mini_repo, "00000000-0000-4000-8000-000000000030",
        profile="keeper", scratch_dir=tmp_path, execution_root=EXECUTION_ROOT,
    )
    env = broker._child_env()
    assert env["LOS_EXPECTED_CORE_ROOT"] == str(EXECUTION_ROOT)
    assert env["LOS_STUDY_FENCE_CORE"] == str(mini_repo.resolve())
    cited = _cited(mini_repo)
    payload = json.dumps({"change": {"operations": [{"action": "add", "new": cited}]}})
    command = ["--capability", "concept.relations.change", "--payload", payload, "--key", "keeper-reviewed"]

    def seal(argv, **kwargs):
        return broker.handle_request({
            "tool": "seal_envelope", "argv": argv, "cwd": str(mini_repo), **kwargs,
        })

    registry = mini_repo / "knowledge/concept-relations.yaml"
    receipts = mini_repo / "operations/transactions"
    original = registry.read_bytes()
    before = {path.name for path in receipts.glob("transaction-*.yaml")}
    wrong_root = seal([*command, "--root", str(EXECUTION_ROOT)])
    assert wrong_root.exit_code == 2 and "--root must match" in wrong_root.stderr
    assert seal([*command, "--channel", "operator"]).exit_code == 2
    assert seal(["--capability", "capture.create", "--payload", "{}", "--key", "ordinary"]).exit_code == 2
    above_cap = change_as(
        mini_repo, "system-task",
        [{"action": "add", "new": cited}, {"action": "replace", "old": OLD, "new": _cited(mini_repo, OLD)}],
        "keeper-over-budget",
    )
    assert above_cap.returncode == 2
    assert "at most 1" in above_cap.stdout + above_cap.stderr
    assert registry.read_bytes() == original
    assert {path.name for path in receipts.glob("transaction-*.yaml")} == before

    check_path = tmp_path / "keeper-review.json"
    preview = seal([*command, "--guards", "auto", "--check-out", str(check_path)])
    assert preview.exit_code == 0, preview.stderr
    assert json.loads(preview.stdout)["channel"] == "system-task"
    assert preview.check_out_text
    assert registry.read_bytes() == original
    assert {path.name for path in receipts.glob("transaction-*.yaml")} == before

    applied = seal(
        ["--guards-from", str(check_path), "--submit"],
        guards_from_text=preview.check_out_text,
    )
    assert applied.exit_code == 0, applied.stdout + applied.stderr
    receipt = yaml.safe_load((mini_repo / json.loads(applied.stdout)["receipt_path"]).read_text())
    assert receipt["metadata"]["ingress"] == "keeper-broker"
    assert receipt["metadata"]["delegation_sha256"] == file_sha256(mini_repo / DELEGATION)
    assert {**cited, "origin": "pilot"} in _relations(mini_repo)
    assert len({path.name for path in receipts.glob("transaction-*.yaml")} - before) == 1


def test_keeper_broker_rejects_wrong_execution_root(mini_repo, tmp_path):
    from learning_os.adapters.study_broker import StudyBroker

    wrong = tmp_path / "other-checkout"
    session = "00000000-0000-4000-8000-000000000030"
    python = EXECUTION_ROOT / ".venv/bin/python"
    with pytest.raises(ValueError, match="requires the keeper profile"):
        StudyBroker(mini_repo, session, profile="study", execution_root=wrong)
    with pytest.raises(RuntimeError, match="package directory missing"):
        StudyBroker(mini_repo, session, profile="keeper", execution_root=wrong, python_executable=python)

    # A package-shaped directory still cannot stand in for the interpreter's actual package.
    package = wrong / "tools/learning_os"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("raise AssertionError('must never import')\n")
    with pytest.raises(RuntimeError, match="execution identity mismatch"):
        StudyBroker(mini_repo, session, profile="keeper", execution_root=wrong, python_executable=python)


def test_keeper_leaves_arams_decisions_alone(mini_repo):
    _delegate(mini_repo)
    pinned = {**OLD, "pinned": True}
    assert change(mini_repo, [{"action": "replace", "old": OLD, "new": pinned}], "pin").returncode == 0
    mine = {**ADDED, "origin": "aram"}
    assert change_as(mini_repo, "ui", [{"action": "add", "new": ADDED}], "mine").returncode == 0
    cited_mine = {**mine, "evidence": _cited(mini_repo)["evidence"]}
    attempts = {
        "unpin": ([{"action": "replace", "old": pinned, "new": {**pinned, "pinned": False}}],
                  "Aram authored or pinned are his"),
        "remove": ([{"action": "remove", "old": pinned}], "never deletes one"),
        "edit-arams": ([{"action": "replace", "old": mine, "new": cited_mine}],
                       "Aram authored or pinned are his"),
        "claim-aram": ([{"action": "add", "new": {**_cited(mini_repo, {
            "from": "concept-variance", "type": "motivates", "to": "concept-expected-value"}),
            "origin": "aram"}}], "never changes a relation's origin"),
    }
    for key, (operations, reason) in attempts.items():
        result = change_as(mini_repo, "system-task", operations, f"keeper-{key}")
        assert result.returncode != 0, key
        assert reason in result.stdout + result.stderr, (key, result.stdout + result.stderr)
    assert pinned in _relations(mini_repo) and mine in _relations(mini_repo)


def test_keeper_may_ground_and_retract_unpinned_pilot_rows(mini_repo):
    _delegate(mini_repo)
    grounded = _cited(mini_repo, OLD)
    result = change_as(mini_repo, "system-task",
                       [{"action": "replace", "old": OLD, "new": grounded}], "keeper-ground")
    assert result.returncode == 0, result.stdout + result.stderr
    vetoed = {**grounded, "status": "vetoed", "status_reason": "not in the lecture"}
    refused = change_as(mini_repo, "system-task",
                        [{"action": "replace", "old": grounded, "new": vetoed}], "keeper-veto")
    assert refused.returncode != 0 and "are Aram's decisions" in refused.stdout + refused.stderr
    retracted = {**grounded, "status": "retracted", "status_reason": "superseded by a direct source"}
    result = change_as(mini_repo, "system-task",
                       [{"action": "replace", "old": grounded, "new": retracted}], "keeper-retract")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _relations(mini_repo) == [retracted]


def test_keeper_rejects_datetime_delegation_fields(mini_repo):
    for field in ("expires", "granted"):
        _delegate(mini_repo, **{field: "2099-12-31T00:00:00+00:00"})
        result = change_as(
            mini_repo, "system-task", [{"action": "add", "new": _cited(mini_repo)}],
            f"keeper-dt-{field}")
        assert result.returncode != 0
        assert "does not have the declared shape" in result.stdout + result.stderr


def test_keeper_cannot_revive_or_retract_vetoed_rows(mini_repo):
    _delegate(mini_repo)
    vetoed = {**OLD, "status": "vetoed", "status_reason": "contradicted by exam"}
    assert change_as(
        mini_repo, "ui", [{"action": "replace", "old": OLD, "new": vetoed}],
        "aram-veto").returncode == 0
    revive = change_as(
        mini_repo, "system-task",
        [{"action": "replace", "old": vetoed, "new": _cited(mini_repo, OLD)}],
        "keeper-revive-vetoed")
    assert revive.returncode != 0
    assert "vetoed relations are Aram's decision" in revive.stdout + revive.stderr
    retract = change_as(
        mini_repo, "system-task",
        [{"action": "replace", "old": vetoed,
          "new": {**_cited(mini_repo, OLD), "status": "retracted", "status_reason": "retry"}}],
        "keeper-retract-vetoed")
    assert retract.returncode != 0
    assert "vetoed relations are Aram's decision" in retract.stdout + retract.stderr
    assert _relations(mini_repo) == [vetoed]


def test_add_refuses_duplicate_identity_across_statuses(mini_repo):
    dup_active = change(mini_repo, [{"action": "add", "new": OLD}], "dup-active")
    assert dup_active.returncode != 0
    assert "already exists with status active" in dup_active.stdout + dup_active.stderr

    retracted = {**OLD, "status": "retracted", "status_reason": "superseded"}
    assert change(mini_repo, [{"action": "replace", "old": OLD, "new": retracted}],
                  "to-retracted").returncode == 0
    dup_retracted = change(mini_repo, [{"action": "add", "new": OLD}], "dup-retracted")
    assert dup_retracted.returncode != 0
    assert "already exists with status retracted" in dup_retracted.stdout + dup_retracted.stderr

    vetoed = {**OLD, "status": "vetoed", "status_reason": "contradicted by exam"}
    assert change(mini_repo, [{"action": "replace", "old": retracted, "new": vetoed}],
                  "to-vetoed").returncode == 0
    dup_vetoed = change(mini_repo, [{"action": "add", "new": OLD}], "dup-vetoed")
    assert dup_vetoed.returncode != 0
    out = dup_vetoed.stdout + dup_vetoed.stderr
    assert "already exists with status vetoed" in out and "fresh evidence" in out
