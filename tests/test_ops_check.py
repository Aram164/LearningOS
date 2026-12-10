"""Seal tests for the S13 candidate (Task 5).

The --check-out/--guards-from flags, the unregistered --check-out refusal,
every --guards-from validation plus its record-driven sealing, and the
real registered record journey (check-out, seal from the record, apply)
with its two validations, through a test-only registered operation.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest
from gateway_helpers import approved_v2_envelope

from learning_os.app.proposal import Result
from learning_os.app.registry import REGISTRY
from learning_os.store.fingerprint import canonical_fingerprint

SEAL = Path(__file__).resolve().parent.parent / "tools" / "seal_envelope.py"
# Default text-in/JSON-out probe for seal-path tests. Phase3 registered
# garden.seed.create; the unregistered rejection control explicitly selects
# cli.capability — the transport entrypoint, which never registers — and
# verifies that premise below.
CAPABILITY = "garden.seed.create"


def _seal(root: Path, out: Path, *, payload: dict, key: str,
          extra: list[str] | None = None, capability: str = CAPABILITY):
    command = [sys.executable, str(SEAL), "--root", str(root),
               "--capability", capability, "--payload", json.dumps(payload),
               "--key", key, "--out", str(out)]
    command.extend(extra or [])
    return subprocess.run(command, capture_output=True, text=True, timeout=120)


def _record(path: Path, *, capability=CAPABILITY, payload, snapshot,
            revisions, schema=1, ok=True):
    record = {"schema": schema, "capability": capability, "ok": ok,
              "payload": payload, "expected_snapshot": snapshot,
              "expected_revisions": revisions}
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return path


def _live_snapshot(mini_repo: Path) -> str:
    return f"sha256:{canonical_fingerprint(mini_repo)}"


def test_no_leaked_test_registrations():
    # S13 registered zero operations; S15 registers converted ones, so the
    # handlers package exists by design. What must never leak is the
    # test-only operation outside its fixture.
    assert "test-only.pipe" not in REGISTRY


def test_check_out_unregistered_refuses_before_output(mini_repo: Path, tmp_path: Path):
    assert "cli.capability" not in REGISTRY
    out = tmp_path / "check.json"
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "check-out probe"}, key="check-out-001",
                   capability="cli.capability", extra=["--guards", "auto", "--check-out", str(out)])
    assert sealed.returncode == 2
    assert sealed.stderr == "seal_envelope: --check-out requires a registered operation\n"
    assert sealed.stdout == ""
    assert not out.exists()


def test_check_out_requires_guards_auto(mini_repo: Path, tmp_path: Path):
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "check-out probe"}, key="check-out-002",
                   extra=["--check-out", str(tmp_path / "check.json")])
    assert sealed.returncode == 2
    assert sealed.stderr == "seal_envelope: --check-out requires --guards auto\n"


def test_guards_from_with_revision_refuses(mini_repo: Path, tmp_path: Path):
    record = _record(tmp_path / "record.json", payload={"text": "x"},
                     snapshot="sha256:0", revisions={})
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-001",
                   extra=["--guards-from", str(record), "--revision", "a=1"])
    assert sealed.returncode == 2
    assert sealed.stderr == ("seal_envelope: --guards-from cannot be combined "
                             "with explicit --revision guards\n")


def test_guards_from_with_snapshot_refuses(mini_repo: Path, tmp_path: Path):
    record = _record(tmp_path / "record.json", payload={"text": "x"},
                     snapshot="sha256:0", revisions={})
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-002",
                   extra=["--guards-from", str(record), "--snapshot", "sha256:1"])
    assert sealed.returncode == 2
    assert sealed.stderr == ("seal_envelope: --guards-from cannot be combined "
                             "with explicit --snapshot\n")


def test_check_out_with_guards_from_refuses(mini_repo: Path, tmp_path: Path):
    record = _record(tmp_path / "record.json", payload={"text": "x"},
                     snapshot="sha256:0", revisions={})
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-003",
                   extra=["--guards-from", str(record),
                          "--check-out", str(tmp_path / "check.json")])
    assert sealed.returncode == 2
    assert sealed.stderr == "seal_envelope: --check-out cannot be combined with --guards-from\n"


def test_guards_from_with_explicit_guards_refuses(mini_repo: Path, tmp_path: Path):
    record = _record(tmp_path / "record.json", payload={"text": "x"},
                     snapshot="sha256:0", revisions={})
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-004",
                   extra=["--guards", "auto", "--guards-from", str(record)])
    assert sealed.returncode == 2
    assert "not allowed with" in sealed.stderr


def test_guards_from_schema_mismatch_refuses(mini_repo: Path, tmp_path: Path):
    record = _record(tmp_path / "record.json", payload={"text": "x"},
                     snapshot="sha256:0", revisions={}, schema=2)
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-005",
                   extra=["--guards-from", str(record)])
    assert sealed.returncode == 2
    assert sealed.stderr == "seal_envelope: --guards-from record schema must be 1\n"


def test_guards_from_non_dict_record_refuses(mini_repo: Path, tmp_path: Path):
    record = tmp_path / "record.json"
    record.write_text("[1, 2]\n", encoding="utf-8")
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-006",
                   extra=["--guards-from", str(record)])
    assert sealed.returncode == 2
    assert sealed.stderr == "seal_envelope: --guards-from record schema must be 1\n"


def test_guards_from_failed_check_refuses(mini_repo: Path, tmp_path: Path):
    record = _record(tmp_path / "record.json", payload={"text": "x"},
                     snapshot="sha256:0", revisions={}, ok=False)
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-007",
                   extra=["--guards-from", str(record)])
    assert sealed.returncode == 2
    assert sealed.stderr == "seal_envelope: --guards-from record reports a failed check\n"


def test_guards_from_capability_mismatch_refuses(mini_repo: Path, tmp_path: Path):
    record = _record(tmp_path / "record.json", capability="capture.create",
                     payload={"text": "x"}, snapshot="sha256:0", revisions={})
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-008",
                   extra=["--guards-from", str(record)])
    assert sealed.returncode == 2
    assert sealed.stderr == ("seal_envelope: --capability 'garden.seed.create' "
                             "differs from the reviewed record's capability "
                             "'capture.create'\n")


def test_guards_from_payload_mismatch_refuses(mini_repo: Path, tmp_path: Path):
    record = _record(tmp_path / "record.json", payload={"text": "other"},
                     snapshot="sha256:0", revisions={})
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-009",
                   extra=["--guards-from", str(record)])
    assert sealed.returncode == 2
    assert sealed.stderr == ("seal_envelope: --payload differs from the reviewed "
                             "record's payload\n")


def test_guards_from_missing_file_refuses(mini_repo: Path, tmp_path: Path):
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-010",
                   extra=["--guards-from", str(tmp_path / "absent-record.json")])
    assert sealed.returncode == 2
    assert sealed.stderr.startswith("seal_envelope: ")
    assert "absent-record.json" in sealed.stderr


def test_guards_from_malformed_json_refuses(mini_repo: Path, tmp_path: Path):
    record = tmp_path / "record.json"
    record.write_text("{bad json\n", encoding="utf-8")
    sealed = _seal(mini_repo, tmp_path / "sealed.json",
                   payload={"text": "x"}, key="guards-from-011",
                   extra=["--guards-from", str(record)])
    assert sealed.returncode == 2
    assert sealed.stderr.startswith("seal_envelope: ")


def test_guards_from_seals_with_record_guards(mini_repo: Path, tmp_path: Path):
    snapshot = _live_snapshot(mini_repo)
    revisions = {"test/artifact": 9}
    # Key order differs from the sealing payload and the sealing payload
    # carries a "check" entry: both must be canonicalized away.
    record = _record(tmp_path / "record.json",
                     payload={"a": 1, "b": 2},
                     snapshot=snapshot, revisions=revisions)
    out = tmp_path / "sealed.json"
    sealed = _seal(mini_repo, out,
                   payload={"check": {"ignored": True}, "b": 2, "a": 1},
                   key="guards-from-012",
                   extra=["--guards-from", str(record)])
    assert sealed.returncode == 0, sealed.stderr
    assert sealed.stderr == ""
    envelope = json.loads(out.read_text(encoding="utf-8"))
    assert envelope["capability"] == CAPABILITY
    assert envelope["idempotency_key"] == "guards-from-012"
    assert envelope["expected_snapshot"] == snapshot
    assert envelope["expected_revisions"] == revisions
    assert envelope["payload"] == {"check": {"ignored": True}, "b": 2, "a": 1}
    assert envelope["approval"]["kind"] == "operator-approval"
    assert len(envelope["approval"]["subject_sha256"]) == 71


def test_guards_from_ignores_live_state(mini_repo: Path, tmp_path: Path):
    from repo_builders import add_curriculum

    snapshot_before = _live_snapshot(mini_repo)
    record = _record(tmp_path / "record.json", payload={"text": "stable"},
                     snapshot=snapshot_before, revisions={"test/artifact": 4})
    first = tmp_path / "first.json"
    sealed = _seal(mini_repo, first, payload={"text": "stable"},
                   key="guards-from-013", extra=["--guards-from", str(record)])
    assert sealed.returncode == 0, sealed.stderr
    assert json.loads(first.read_text(encoding="utf-8"))["expected_snapshot"] == snapshot_before

    add_curriculum(mini_repo)
    snapshot_after = _live_snapshot(mini_repo)
    assert snapshot_after != snapshot_before
    second = tmp_path / "second.json"
    sealed = _seal(mini_repo, second, payload={"text": "stable"},
                   key="guards-from-014", extra=["--guards-from", str(record)])
    assert sealed.returncode == 0, sealed.stderr
    body = json.loads(second.read_text(encoding="utf-8"))
    assert body["expected_snapshot"] == snapshot_before
    assert body["expected_revisions"] == {"test/artifact": 4}

    control = tmp_path / "control.json"
    sealed = _seal(mini_repo, control, payload={"text": "live guard read"},
                   key="guards-from-015", extra=["--guards", "auto"])
    assert sealed.returncode == 0, sealed.stderr
    assert json.loads(control.read_text(encoding="utf-8"))["expected_snapshot"] == snapshot_after


# ---------------------------------------------------------------------------
# The registered record journey (Task 5): check-out, seal, apply.
# ---------------------------------------------------------------------------

TEST_OP = "test-only.pipe"
TEST_CLI_COMMAND = "test-only-pipe"


@pytest.fixture
def check_pipe(mini_repo, monkeypatch):
    """Register the test-only operation with full gateway wiring.

    Catalog row, payload schema and request schema land in the fixture
    repo; the real CLI parser gains the test subcommand for this test
    only; the registry is restored afterwards.
    """
    import yaml

    import los
    from learning_os.app.registry import REGISTRY, register

    catalog = mini_repo / "system/contracts/capabilities.yaml"
    data = yaml.safe_load(catalog.read_text(encoding="utf-8"))
    data["commands"][TEST_OP] = {
        "handler": "learning_os.adapters.cli.invoke:test-only.pipe",
        "cli_command": TEST_CLI_COMMAND,
        "writes": ["work/inbox/**"],
        "invariants": [],
    }
    catalog.write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    payload_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"test-only/{TEST_OP}",
        "type": "object",
        "properties": {
            "alpha": {"type": "string"},
            "beta": {"type": "integer"},
            "check": {"type": "boolean"},
        },
        "additionalProperties": False,
    }
    path = mini_repo / "system/schema/capabilities"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{TEST_OP}.schema.json").write_text(
        json.dumps(payload_schema, indent=2) + "\n", encoding="utf-8")
    request_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"test-only/{TEST_OP}",
        "type": "object",
        "properties": {
            "alpha": {"type": "string", "default": "A"},
            "beta": {"type": "integer", "default": 3},
            "expected_snapshot": {"type": "string"},
            "expected_revision": {"type": "array"},
        },
    }
    path = mini_repo / "system/schema/requests"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{TEST_OP}.schema.json").write_text(
        json.dumps(request_schema, indent=2) + "\n", encoding="utf-8")

    real_factory = los.build_parser

    def factory():
        parser = real_factory()
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                sub = action.add_parser(TEST_CLI_COMMAND)
                sub.add_argument("--alpha", default="A")
                sub.add_argument("--beta", type=int, default=3)
                sub.set_defaults(func=lambda args: 0)
                break
        return parser

    monkeypatch.setattr(los, "build_parser", factory)

    def make(handler=None, *, kind="command", render_check=None):
        def default_handler(ctx, req):
            return Result({"echo": req.get("alpha")})

        register(TEST_OP, kind=kind, render_check=render_check)(
            handler or default_handler)

    yield make
    REGISTRY.pop(TEST_OP, None)


def _seal_in_process(root: Path, out: Path, *, capability: str,
                     payload: dict, key: str,
                     extra: list[str] | None = None) -> int:
    import seal_envelope

    argv = ["--root", str(root), "--capability", capability,
           "--payload", json.dumps(payload), "--key", key,
           "--out", str(out)]
    argv.extend(extra or [])
    return seal_envelope.main(argv)


def _journey_proposal(mini_repo: Path):
    from learning_os.app.proposal import TransactionProposal

    target = mini_repo / "work/inbox/journey.md"
    return TransactionProposal(
        capability=TEST_OP,
        writes={target: "pipe\n"},
        artifact_ids=("test-only:journey",),
        expected_revisions={"test-only:journey": 0},
    )


def test_registered_check_out_writes_the_record(
        check_pipe, mini_repo: Path, tmp_path: Path, capsys):
    """--check-out on a registered operation writes a passing record."""

    def handler(ctx, req):
        assert ctx.invocation == "check"
        assert ctx.operation == TEST_OP
        return Result({"echo": "x"},
                      proposal=_journey_proposal(mini_repo))

    check_pipe(handler)
    record_path = tmp_path / "record.json"
    out = tmp_path / "sealed.json"
    code = _seal_in_process(
        mini_repo, out, capability=TEST_OP, payload={"alpha": "s"},
        key="journey-001",
        extra=["--guards", "auto", "--check-out", str(record_path)])
    assert code == 0, capsys.readouterr().err
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["schema"] == 1
    assert record["capability"] == TEST_OP
    assert record["ok"] is True
    assert record["errors"] == []
    assert record["payload"] == {"alpha": "s"}
    assert record["expected_revisions"] == {"test-only:journey": 0}
    assert record["writes"] == ["work/inbox/journey.md"]
    envelope = json.loads(out.read_text(encoding="utf-8"))
    assert envelope["expected_snapshot"] == record["expected_snapshot"]
    assert envelope["expected_revisions"] == record["expected_revisions"]
    assert not (mini_repo / "work/inbox/journey.md").exists()


def test_registered_journey_applies_with_exactly_two_validations(
        check_pipe, mini_repo: Path, tmp_path: Path, monkeypatch, capsys):
    """check-out, seal from the record, apply: one validate per check/apply."""

    from learning_os.adapters.capability import cmd_capability
    from learning_os.app import check as check_module
    from learning_os.app import commit as commit_module
    from learning_os.derive import validation as rules_module
    from learning_os.derive.validation import core as rules_core

    def handler(ctx, req):
        return Result({"echo": "x"},
                      proposal=_journey_proposal(mini_repo))

    check_pipe(handler)
    calls: list = []
    real_validate = rules_core.validate

    def counted(repo, online=False, **kwargs):
        calls.append(repo)
        return real_validate(repo, online=online, **kwargs)

    monkeypatch.setattr(rules_core, "validate", counted)
    monkeypatch.setattr(rules_module, "validate", counted)
    monkeypatch.setattr(check_module, "validate", counted)
    monkeypatch.setattr(commit_module, "validate", counted)
    record_path = tmp_path / "record.json"
    checked = tmp_path / "checked.json"
    code = _seal_in_process(
        mini_repo, checked, capability=TEST_OP, payload={},
        key="journey-002",
        extra=["--guards", "auto", "--check-out", str(record_path)])
    assert code == 0, capsys.readouterr().err
    assert len(calls) == 1, "exactly one validate per check"

    applied = tmp_path / "applied.json"
    code = _seal_in_process(
        mini_repo, applied, capability=TEST_OP, payload={},
        key="journey-002",
        extra=["--guards-from", str(record_path)])
    assert code == 0, capsys.readouterr().err
    assert len(calls) == 1, "sealing from a record validates nothing"

    args = argparse.Namespace(
        root=str(mini_repo), name=TEST_OP,
        payload_file=str(applied), replay_only=False)
    assert cmd_capability(args) == 0, capsys.readouterr().err
    assert len(calls) == 2, "exactly one validate per apply"
    body = json.loads(capsys.readouterr().out)
    assert body["ok"] is True
    assert body["transaction_id"] is not None
    assert (mini_repo / "work/inbox/journey.md").read_text(
        encoding="utf-8") == "pipe\n"


def test_registered_seal_runs_without_commit_interception(
        check_pipe, mini_repo: Path, tmp_path: Path, capsys):
    """The registered guards-auto path runs without legacy interception."""

    def handler(ctx, req):
        return Result({"echo": "x"},
                      proposal=_journey_proposal(mini_repo))

    check_pipe(handler)

    out = tmp_path / "sealed.json"
    code = _seal_in_process(
        mini_repo, out, capability=TEST_OP, payload={},
        key="journey-004", extra=["--guards", "auto"])
    assert code == 0, capsys.readouterr().err


def test_registered_check_out_without_proposal_refuses(
        check_pipe, mini_repo: Path, tmp_path: Path, capsys):
    """--check-out needs a registered operation returning a proposal."""

    check_pipe()
    record_path = tmp_path / "record.json"
    out = tmp_path / "sealed.json"
    code = _seal_in_process(
        mini_repo, out, capability=TEST_OP, payload={},
        key="journey-005",
        extra=["--guards", "auto", "--check-out", str(record_path)])
    assert code == 2
    assert capsys.readouterr().err == (
        "seal_envelope: --check-out requires a registered operation "
        "returning a proposal\n")
    assert not record_path.exists()
    assert not out.exists()


def test_registered_guards_auto_without_proposal_refuses(
        check_pipe, mini_repo: Path, tmp_path: Path, capsys):
    """A proposal-less registered handler cannot derive guards."""

    check_pipe()
    out = tmp_path / "sealed.json"
    code = _seal_in_process(
        mini_repo, out, capability=TEST_OP, payload={},
        key="journey-006", extra=["--guards", "auto"])
    assert code == 2
    assert capsys.readouterr().err == (
        "seal_envelope: guard derivation stopped before any transaction "
        "(test-only.pipe returned no proposal); seal this payload with "
        "explicit --revision guards instead\n")
    assert not out.exists()


def test_registered_failed_check_writes_the_record_then_refuses(
        check_pipe, mini_repo: Path, tmp_path: Path, capsys):
    """A failed check still produces its record for the reviewer."""

    from learning_os.app.proposal import TransactionProposal

    def handler(ctx, req):
        proposal = _journey_proposal(mini_repo)
        proposal = TransactionProposal(
            capability=proposal.capability, writes=proposal.writes,
            artifact_ids=proposal.artifact_ids,
            expected_revisions=dict(proposal.expected_revisions),
            validate_extra=lambda repo, issues: ["broken on purpose"])
        return Result({"echo": "x"}, proposal=proposal)

    check_pipe(handler)
    record_path = tmp_path / "record.json"
    out = tmp_path / "sealed.json"
    code = _seal_in_process(
        mini_repo, out, capability=TEST_OP, payload={},
        key="journey-007",
        extra=["--guards", "auto", "--check-out", str(record_path)])
    assert code == 2
    assert capsys.readouterr().err == (
        "seal_envelope: broken on purpose; fix the payload and seal again\n")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["ok"] is False
    assert record["errors"] == ["broken on purpose"]
    assert record["payload"] == {}
    assert not out.exists()


def test_registered_check_mode_renders_without_committing(
        check_pipe, mini_repo: Path, tmp_path: Path, capsys):
    """payload check:true checks the proposal and renders, never commits."""

    from learning_os.adapters.capability import cmd_capability

    rendered_calls: list = []

    def handler(ctx, req):
        assert ctx.invocation == "check"
        return Result({"echo": "prepared", "changes": {"title": "Ä"}},
                      proposal=_journey_proposal(mini_repo))

    def render_check(record, prepared):
        rendered_calls.append(record)
        assert prepared == {"echo": "prepared", "changes": {"title": "Ä"}}
        return {"checked": record["ok"], "writes": record["writes"]}

    check_pipe(handler, render_check=render_check)
    envelope = approved_v2_envelope(
        mini_repo, capability=TEST_OP, payload={"check": True},
        artifact_ids=[], idempotency_key="journey-008")
    payload_file = tmp_path / "envelope.json"
    payload_file.write_text(json.dumps(envelope), encoding="utf-8")
    args = argparse.Namespace(
        root=str(mini_repo), name=TEST_OP, payload_file=str(payload_file),
        replay_only=False)
    assert cmd_capability(args) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["ok"] is True
    assert body["result"] == {"checked": True, "writes": ["work/inbox/journey.md"]}
    assert len(rendered_calls) == 1
    assert rendered_calls[0]["schema"] == 1
    assert not (mini_repo / "work/inbox/journey.md").exists()
    assert not list(
        (mini_repo / "operations/transactions").glob("transaction-*.yaml"))


# ---------------------------------------------------------------------------
# File-guard enumeration (SPEC (cr)): the check record carries the
# transaction's exact artifact set through transaction_artifacts, not just
# its declared ids. inbox.resolve declares none, so before this repair its
# sealed envelope carried an empty revision map and the first submission
# refused with the exact-coverage INVALID_REQUEST.
# ---------------------------------------------------------------------------

def _file_guard_ctx(mini_repo: Path):
    from learning_os.app.context import OpContext

    return OpContext(root=mini_repo, operation=TEST_OP, channel="operator",
                     invocation="check", gateway=None)


def test_check_proposal_guards_touched_files_when_no_ids_are_declared(
        mini_repo: Path):
    """Empty artifact_ids: writes+deletes become file: guards, live values."""
    import datetime

    from learning_os.app.check import check_proposal
    from learning_os.app.proposal import TransactionProposal
    from learning_os.store.revisions import dump_revisions, revision_ledger_path

    year = str(datetime.date.today().year)
    drop = mini_repo / "work/inbox/guard-drop.md"
    drop.write_text("# Drop\n", encoding="utf-8")
    archived = f"archive/inbox/{year}/guard-drop.md"
    ledger = revision_ledger_path(mini_repo)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        dump_revisions({f"file:{archived}": 4}), encoding="utf-8")
    fingerprint_before = canonical_fingerprint(mini_repo)
    tree_before = {path for path in mini_repo.rglob("*")}
    proposal = TransactionProposal(
        capability=TEST_OP,
        writes={mini_repo / archived: "# Drop\n"},
        artifact_ids=(),
        deletes=(drop,),
    )
    record = check_proposal(_file_guard_ctx(mini_repo), proposal)
    assert record["ok"] is True, record["errors"]
    assert record["expected_revisions"] == {
        "file:work/inbox/guard-drop.md": 0,
        f"file:{archived}": 4,
    }
    assert record["writes"] == [archived]
    assert record["deletes"] == ["work/inbox/guard-drop.md"]
    assert canonical_fingerprint(mini_repo) == fingerprint_before
    assert {path for path in mini_repo.rglob("*")} == tree_before
    assert not list(
        (mini_repo / "operations/transactions").glob("transaction-*.yaml"))


def test_check_proposal_declared_ids_win_over_touched_paths(
        mini_repo: Path):
    """Declared artifact_ids keep precedence: no file: guards are added."""
    from learning_os.app.check import check_proposal
    from learning_os.app.proposal import TransactionProposal

    proposal = TransactionProposal(
        capability=TEST_OP,
        writes={mini_repo / "work/inbox/journey.md": "pipe\n"},
        artifact_ids=("test-only:journey",),
        deletes=(),
    )
    record = check_proposal(_file_guard_ctx(mini_repo), proposal)
    assert record["expected_revisions"] == {"test-only:journey": 0}
    assert record["writes"] == ["work/inbox/journey.md"]
    assert record["deletes"] == []


# --------------------------------------------------------------------------
# The real-tree layers: the preflight must predict the apply (LearningOS #3)
# --------------------------------------------------------------------------

def _tree_contract_applies(root: Path) -> None:
    """Give the synthetic repository the tree contract's applicability anchors.

    The contract applies only where all three are present, so a synthetic
    repository is silent by design. The anchors are what the shadow copy
    lacks — which is exactly why the shadow cannot answer for the tree.
    """
    (root / "system/adr").mkdir(parents=True, exist_ok=True)
    (root / "tools/learning_os").mkdir(parents=True, exist_ok=True)
    (root / "system/ARCHITECTURE.md").write_text(
        "# Architecture\n\n<!-- tree:begin -->\n<!-- tree:end -->\n",
        encoding="utf-8")


def test_the_real_tree_layer_reports_a_missing_declared_directory(
        mini_repo: Path):
    """The tree contract is read from the real root, not from the shadow.

    The shadow copy carries no ``.git`` — so the contract cannot prove a
    rebuildable directory is ignored — and no ``tools/`` — so the
    contract's applicability anchors are absent and the whole contract is
    silent there. The live transaction validates the real tree and refuses
    on ``TREE-MISSING``; the preflight has to see the same thing.
    """
    from learning_os.app.check import real_tree_errors

    _tree_contract_applies(mini_repo)
    errors = real_tree_errors(mini_repo)
    assert any("TREE-MISSING" in line and "'bases'" in line
               for line in errors), errors
    # A declared directory that exists is not reported.
    (mini_repo / "bases").mkdir(parents=True, exist_ok=True)
    assert not any("'bases'" in line for line in real_tree_errors(mini_repo))


def test_the_preflight_refuses_a_tree_the_apply_would_refuse(mini_repo: Path):
    """A preflight that says ok for a doomed write promises what the apply
    does not keep: the apply validates the real tree, and refuses it
    (LearningOS #3)."""
    from learning_os.app.check import check_proposal
    from learning_os.app.proposal import TransactionProposal

    _tree_contract_applies(mini_repo)
    proposal = TransactionProposal(
        capability=TEST_OP,
        writes={mini_repo / "work/inbox/tree.md": "pipe\n"},
        artifact_ids=("test-only:tree",),
        deletes=(),
    )
    record = check_proposal(_file_guard_ctx(mini_repo), proposal)
    assert record["ok"] is False
    assert any("TREE-MISSING" in line and "'bases'" in line
               for line in record["errors"]), record["errors"]


def test_a_complete_tree_passes_the_real_tree_layer(mini_repo: Path):
    """The layer is silent on a tree the contract describes."""
    from learning_os.app.check import real_tree_errors
    from learning_os.store.contracts import tree_contract

    _tree_contract_applies(mini_repo)
    contract = tree_contract.load(mini_repo)
    for entry in contract.directories:
        for node in _declared_paths(entry):
            (mini_repo / node).mkdir(parents=True, exist_ok=True)
    for row in contract.tracked_hidden:
        target = mini_repo / str(row["path"])
        if target.exists():
            continue
        if target.suffix:
            target.write_text("tracked\n", encoding="utf-8")
        else:
            target.mkdir(parents=True, exist_ok=True)
    tree_contract.write_block(mini_repo, contract)
    assert real_tree_errors(mini_repo) == []


def _declared_paths(entry) -> list[str]:
    """Every declared path of one tree-contract entry, depth first."""
    paths: list[str] = []
    if entry.path:
        paths.append(entry.path)
    for child in entry.children:
        paths.extend(_declared_paths(child))
    return paths



# ---------------------------------------------------------------------------
# LG-01b — the check record carries the failure category, and the seal
# refusal separates an environment failure from a payload failure.
# ---------------------------------------------------------------------------

_ANCHORS = ("LearningOS/obsidian-ui", "LearningOS/workbench", "LearningOS/archive")


def _perimeter_applies(root: Path) -> Path:
    """Give the synthetic wrapper the shape its declaration describes.

    The real perimeter declaration is written for semestercontext/ and stays
    silent over a fixture. This disposable one declares exactly the fixture's
    wrapper and umbrella, so a stray at either level is a real finding.
    """
    import yaml

    wrapper = root.parent.parent
    for anchor in (*_ANCHORS, "LearningOS/materials"):
        (wrapper / anchor).mkdir(parents=True, exist_ok=True)
    (root / "system/contracts/perimeter.yaml").write_text(
        yaml.safe_dump({
            "perimeter_version": 1,
            "roots": {"wrapper": ".", "umbrella": "LearningOS"},
            "applies_when_present": list(_ANCHORS),
            "material_suffixes": [".pdf", ".epub"],
            "ephemera": [".DS_Store", ".git"],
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
                {"path": "LearningOS/materials", "kind": "directory",
                 "owner": "materials", "file_policy": "managed"},
            ],
            "pending_disposition": [],
        }, sort_keys=False),
        encoding="utf-8")
    return wrapper


def _classification_proposal(mini_repo: Path, extra=None):
    from learning_os.app.proposal import TransactionProposal

    return TransactionProposal(
        capability=TEST_OP,
        writes={mini_repo / "work/inbox/classification.md": "pipe\n"},
        artifact_ids=("test-only:classification",),
        validate_extra=extra,
    )


def test_a_content_failure_is_classified_as_content(mini_repo: Path):
    from learning_os.app.check import check_proposal

    record = check_proposal(
        _file_guard_ctx(mini_repo),
        _classification_proposal(mini_repo,
                                 lambda repo, issues: ["broken on purpose"]))
    assert record["ok"] is False
    assert record["failure_class"] == "content"
    assert record["payload_errors"] == ["broken on purpose"]
    assert record["environment_errors"] == []
    assert record["environment_findings"] == []
    assert record["errors"] == ["broken on purpose"]


def test_a_perimeter_failure_is_classified_as_environment(mini_repo: Path):
    from learning_os.app.check import check_proposal

    wrapper = _perimeter_applies(mini_repo)
    (wrapper / "LearningOS" / "undeclared-probe").mkdir()
    record = check_proposal(_file_guard_ctx(mini_repo),
                            _classification_proposal(mini_repo))
    assert record["ok"] is False
    assert record["failure_class"] == "environment"
    assert record["payload_errors"] == []
    assert record["errors"] == record["environment_errors"]
    assert any("PERIMETER-UNDECLARED" in line
               and "LearningOS/undeclared-probe" in line
               for line in record["environment_errors"]), record["errors"]
    finding = next(row for row in record["environment_findings"]
                   if row["code"] == "PERIMETER-UNDECLARED")
    assert finding["layer"] == "perimeter"
    assert finding["path"] == "LearningOS/undeclared-probe"
    assert finding["message"]


def test_the_tree_layer_is_collected_as_environment_findings(mini_repo: Path):
    from learning_os.app.check import real_environment_findings

    _tree_contract_applies(mini_repo)
    findings = real_environment_findings(mini_repo)
    assert any(finding.layer == "tree"
               and finding.code == "TREE-MISSING"
               and "'bases'" in finding.message
               for finding in findings), [str(finding) for finding in findings]


def test_a_tree_finding_is_classified_as_environment(mini_repo: Path,
                                                     monkeypatch):
    """The classifier follows the finding's layer, not a perimeter-only list."""
    from learning_os.app import check as check_module

    finding = check_module.EnvironmentFinding(
        "tree", "TREE-MISSING", "system/contracts/tree-contract.yaml",
        "declared but not on disk: 'bases'")
    monkeypatch.setattr(check_module, "real_environment_findings",
                        lambda root: [finding])
    record = check_module.check_proposal(
        _file_guard_ctx(mini_repo), _classification_proposal(mini_repo))
    assert record["ok"] is False
    assert record["failure_class"] == "environment"
    assert record["payload_errors"] == []
    assert record["environment_errors"] == [str(finding)]
    assert record["environment_findings"] == [finding.as_dict()]


def test_mixed_failures_report_both_categories(mini_repo: Path):
    from learning_os.app.check import check_proposal

    _tree_contract_applies(mini_repo)
    record = check_proposal(
        _file_guard_ctx(mini_repo),
        _classification_proposal(mini_repo,
                                 lambda repo, issues: ["broken on purpose"]))
    assert record["ok"] is False
    assert record["failure_class"] == "mixed"
    assert record["payload_errors"] == ["broken on purpose"]
    assert record["environment_errors"]
    assert record["errors"] == [*record["payload_errors"],
                                *record["environment_errors"]]


def test_multiple_environment_paths_are_all_reported(mini_repo: Path):
    from learning_os.app.check import check_proposal

    wrapper = _perimeter_applies(mini_repo)
    for name in ("stray-one", "stray-two"):
        (wrapper / "LearningOS" / name).mkdir()
    record = check_proposal(_file_guard_ctx(mini_repo),
                            _classification_proposal(mini_repo))
    assert record["failure_class"] == "environment"
    paths = {row["path"] for row in record["environment_findings"]
             if row["code"] == "PERIMETER-UNDECLARED"}
    assert paths == {"LearningOS/stray-one", "LearningOS/stray-two"}


def test_a_warning_perimeter_issue_is_not_converted_into_an_error(mini_repo: Path):
    """A declared stray is a warning; it must not fail the check."""
    import yaml

    from learning_os.app.check import check_proposal

    wrapper = _perimeter_applies(mini_repo)
    (wrapper / "LearningOS" / "loose.pdf").write_bytes(b"%PDF-1.4 loose\n")
    contract_path = mini_repo / "system/contracts/perimeter.yaml"
    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    contract["pending_disposition"] = [
        {"path": "LearningOS/loose.pdf",
         "disposition": "awaiting the operator's decision"},
    ]
    contract_path.write_text(yaml.safe_dump(contract, sort_keys=False),
                             encoding="utf-8")
    record = check_proposal(_file_guard_ctx(mini_repo),
                            _classification_proposal(mini_repo))
    assert record["ok"] is True
    assert record["failure_class"] == "ok"
    assert record["environment_errors"] == []


def test_the_check_recovers_after_the_environment_is_corrected(mini_repo: Path):
    from learning_os.app.check import check_proposal

    wrapper = _perimeter_applies(mini_repo)
    probe = wrapper / "LearningOS" / "undeclared-probe"
    probe.mkdir()
    failed = check_proposal(_file_guard_ctx(mini_repo),
                            _classification_proposal(mini_repo))
    assert failed["failure_class"] == "environment"
    probe.rmdir()
    passed = check_proposal(_file_guard_ctx(mini_repo),
                            _classification_proposal(mini_repo))
    assert passed["ok"] is True
    assert passed["failure_class"] == "ok"
    assert passed["environment_errors"] == []


@pytest.mark.parametrize("code, expected", [
    ("PERIMETER-UNDECLARED", "pending_disposition"),
    ("PERIMETER-SHADOW", "managed copy"),
    ("PERIMETER-UNMANAGED-MATERIAL", "LearningOS/materials"),
    ("PERIMETER-STALE-PENDING", "remove that stale entry"),
    ("PERIMETER-MISSING", "restore the declared wrapper shape"),
    ("TREE-MISSING", "tree-contract.yaml"),
])
def test_environment_guidance_matches_the_finding_category(code: str,
                                                           expected: str):
    from learning_os.app.check import environment_guidance

    record = {"environment_findings": [{
        "layer": "tree" if code.startswith("TREE-") else "perimeter",
        "code": code, "path": "LearningOS/x", "message": "m"}]}
    text = environment_guidance(record)
    assert expected in text
    if code.startswith("TREE-"):
        assert "pending_disposition" not in text
    if code == "PERIMETER-UNDECLARED":
        assert "remove the duplicate" not in text


def test_a_failed_environment_check_writes_no_review_evidence(
        check_pipe, mini_repo: Path, tmp_path: Path, capsys):
    wrapper = _perimeter_applies(mini_repo)
    (wrapper / "LearningOS" / "undeclared-probe").mkdir()

    def handler(ctx, req):
        return Result({"echo": "x"},
                      proposal=_journey_proposal(mini_repo))

    check_pipe(handler)
    record_path = tmp_path / "record.json"
    out = tmp_path / "sealed.json"
    code = _seal_in_process(
        mini_repo, out, capability=TEST_OP, payload={"alpha": "s"},
        key="journey-env-001",
        extra=["--guards", "auto", "--check-out", str(record_path)])
    assert code == 2
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["ok"] is False
    assert record["failure_class"] == "environment"
    assert "review" not in record
    assert not out.exists()
    message = capsys.readouterr().err
    assert "environment failure, not a payload failure" in message
    assert "changing the payload cannot fix it" in message
    assert "LearningOS/undeclared-probe" in message


def test_an_environment_change_between_sealing_and_submission_is_refused(
        mini_repo: Path, tmp_path: Path):
    """The commit's own core.validation refuses; no write and no receipt.

    The envelope was sealed against a clean wrapper. Adding a stray above the
    repository does not move the canonical snapshot, so the snapshot guard is
    not what refuses: the transaction validates the real tree after the write
    lands and refuses there, rolling everything back.
    """
    import tempfile

    from repo_builders import run_los

    wrapper = _perimeter_applies(mini_repo)
    payload = {"text": "environment witness line\n"}
    with tempfile.TemporaryDirectory(prefix="los-env-witness-") as scratch:
        sealed = Path(scratch) / "sealed.json"
        sealing = _seal(mini_repo, sealed, payload=payload,
                        key="env-witness-001", capability="capture.create",
                        extra=["--guards", "auto"])
        assert sealing.returncode == 0, sealing.stderr
        envelope = json.loads(sealed.read_text(encoding="utf-8"))
        before = {path for path in (mini_repo / "work/inbox").rglob("*")}
        receipts_before = {path.name for path in
                           (mini_repo / "operations/transactions").glob("transaction-*.yaml")}

        (wrapper / "LearningOS" / "undeclared-probe").mkdir()
        # The environment change does not move the canonical snapshot the
        # envelope pinned, so no earlier admission guard can be the refuser.
        assert envelope["expected_snapshot"] == _live_snapshot(mini_repo)

        submitted = run_los(mini_repo, "capability", "capture.create",
                            "--payload-file", str(sealed))
    assert submitted.returncode != 0, submitted.stdout + submitted.stderr
    body = json.loads(submitted.stdout)
    assert body["error"]["code"] == "VALIDATION_FAILED", body
    assert "PERIMETER-UNDECLARED" in body["error"]["message"]
    assert "LearningOS/undeclared-probe" in body["error"]["message"]
    assert "STALE_SNAPSHOT" not in submitted.stdout
    after = {path for path in (mini_repo / "work/inbox").rglob("*")}
    assert after == before, sorted(str(path) for path in after - before)
    assert {path.name for path in
            (mini_repo / "operations/transactions").glob("transaction-*.yaml")} \
        == receipts_before
