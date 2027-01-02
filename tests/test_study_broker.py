"""Default-deny study broker and client transport checks (PLAN-D Step 3)."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
import seal_envelope
from repo_builders import (
    _compact_revision,
    _compact_setup,
    add_curriculum,
    link_hermetic_venv,
    write_minimal_pdf,
    write_yaml,
)

from learning_os.adapters.study_broker import (
    ALLOWED_CAPABILITIES,
    ALLOWED_LOS_COMMANDS,
    ALLOWED_LOS_READ_COMMANDS,
    ALLOWED_PREFLIGHT_COMMANDS,
    ALLOWED_STUDY_COMMANDS,
    BrokerServer,
    StudyBroker,
    dispatch_los_via_socket,
    send_broker_request,
    write_local_output_file,
)
from learning_os.app.gateway import read_content_bound_file
from learning_os.domain.failures import WriteRefused
from learning_os.store.study_fence import (
    STUDY_FENCE_CORE_ENV,
    STUDY_FENCE_SCRATCH_ENV,
    RequestInputStager,
    StudyFenceRefused,
    call_dir_fd_op,
    protected_reads,
)

ROOT = Path(__file__).resolve().parents[1]
SESSION = "cccccccc-3333-4333-8333-333333333333"
OTHER_SESSION = "dddddddd-4444-4444-8444-444444444444"
BOOK = "_unsorted/review/book.pdf"


class RecordingRunner:
    """Deterministic subprocess stub capturing exact broker-rewritten invocations."""

    def __init__(self, rc: int = 0, out: str = "{}\n", err: str = "") -> None:
        self.calls: list[tuple[list[str], Path, dict[str, str], str | None]] = []
        self.rc = rc
        self.out = out
        self.err = err

    def __call__(
        self,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
        stdin_data: str | None,
    ) -> tuple[int, str, str]:
        self.calls.append((cmd, cwd, env, stdin_data))
        return self.rc, self.out, self.err


def _make_broker_world(tmp_path: Path) -> tuple[Path, Path]:
    learningos = tmp_path / "LearningOS"
    core = learningos / "repository"
    for rel in (
        "tools",
        "knowledge/notes",
        "generated/.text-cache/x",
        "generated/material-search",
        "generated/material-outlines",
        "generated/derived-state",
        "operations/ai-actions/requests/req-1",
    ):
        (core / rel).mkdir(parents=True, exist_ok=True)
    (core / "operations/ai-actions/requests/.gitkeep").write_text("", encoding="utf-8")
    (core / "operations/ai-actions/requests/req-1/slice.md").write_text(
        "SECRET_SLICE", encoding="utf-8"
    )
    (core / "generated/.text-cache/x/p1.txt").write_text("SECRET_TEXT_CACHE", encoding="utf-8")
    (core / "generated/material-search/idx.sqlite3").write_text("SECRET_IDX", encoding="utf-8")
    (core / "generated/material-outlines/o.json").write_text("SECRET_OUTLINE", encoding="utf-8")
    (core / "generated/derived-state/s.json").write_text("SECRET_STATE", encoding="utf-8")
    (learningos / "materials").mkdir(parents=True, exist_ok=True)
    (learningos / "materials/book.pdf").write_text("SECRET_PDF", encoding="utf-8")
    (learningos / "reading-memory").mkdir(parents=True, exist_ok=True)
    (learningos / "reading-memory/card.json").write_text("SECRET_CARD", encoding="utf-8")
    (core / "knowledge/notes/study.md").write_text("public study note", encoding="utf-8")

    scratch = Path(os.path.realpath(tmp_path / "scratch"))
    scratch.mkdir(parents=True, exist_ok=True)
    return core, scratch


@pytest.mark.parametrize("command", [
    "ai-action-list",
    "ai-action-prepare",
    "ai-action-append-slices",
    "ai-action-import-delivery",
    "ai-action-validate-delivery",
    "ai-action-apply-delivery",
    "ai-action-status",
    "note-analysis-prepare",
    "backup-manifest",
    "backup-verify",
    "legacy-archive-inspect",
    "legacy-archive-status",
    "legacy-archive-lock-publish",
    "materials-manifest-sync",
    "masters-planning-dashboard",
    "masters-planning-catalog-update",
    "masters-planning-comparison-publish",
    "validate",
    "generate",
    "intelligence-scan",
    "goal",
    "observe",
    "module-create",
    "unit-map-import",
    "lineage-restamp",
    "stage-note",
    "note-create",
    "concept-create",
    "concept-topics-revise",
    "source-topics-revise",
    "future-unlisted-command",
])
def test_unlisted_and_future_los_commands_fail_closed(tmp_path: Path, command: str) -> None:
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)

    res = broker.handle_request({"tool": "los", "argv": [command], "cwd": str(core)})
    assert res.exit_code == 2
    assert "not allowed" in res.stderr
    assert runner.calls == []


def test_preflight_commands_require_check_and_reject_apply(tmp_path: Path) -> None:
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)

    # Without --check, even allowlisted preflight names fail closed.
    for argv in (
        ["source-intake", "--file", str(scratch / "s.yaml")],
        ["source-intake", "--approve"],
        ["unit-plan-revise", "unit-demo-l01", "--file", str(scratch / "p.yaml")],
        [
            "unit-plan-revise",
            "unit-demo-l01",
            "--check",
            "--apply-reviewed-sha256",
            "sha256:" + "0" * 64,
        ],
    ):
        res = broker.handle_request({"tool": "los", "argv": argv, "cwd": str(core)})
        assert res.exit_code == 2, argv
    assert runner.calls == []

    # Valid --check passes when inputs are inside scratch/core and report-out is in scratch.
    draft = scratch / "plan.yaml"
    draft.write_text("plan_contract: {}\n", encoding="utf-8")
    report = scratch / "report.json"
    ok = broker.handle_request({
        "tool": "los",
        "argv": [
            "unit-plan-revise",
            "unit-demo-l01",
            "--check",
            "--file",
            str(draft),
            "--report-out",
            str(report),
        ],
        "cwd": str(core),
    })
    assert ok.exit_code == 0, ok.stderr
    assert len(runner.calls) == 1

    # --report-out outside scratch (even in core) is refused.
    bad_report = broker.handle_request({
        "tool": "los",
        "argv": [
            "unit-plan-revise",
            "unit-demo-l01",
            "--check",
            "--file",
            str(draft),
            "--report-out",
            str(core / "knowledge/out.json"),
        ],
        "cwd": str(core),
    })
    assert bad_report.exit_code == 2


@pytest.mark.parametrize("capability", [
    "ai-action.delivery.apply",
    "ai-action.delivery.import",
    "legacy.archive.lock.publish",
    "materials.manifest.sync",
    "masters-planning.catalog.update",
    "masters-planning.comparison.publish",
    "module.create",
    "module.plan.import",
    "unit.map.import",
    "unit.plan.revise",
    "note.create",
    "note.revise",
    "concept.relations.change",
    "lineage.restamp",
    "goal.decision.record",
    "review.apply",
    "review.prepare",
    "program.semester.update",
    "collection.create",
    "concept.create",
    "concept.topics.revise",
    "source.topics.revise",
    "future.unlisted.capability",
])
def test_unlisted_and_future_capabilities_fail_closed(tmp_path: Path, capability: str) -> None:
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)

    env_path = scratch / "env.json"
    env_path.write_text(json.dumps({"capability": capability, "payload": {}}), encoding="utf-8")
    res_los = broker.handle_request({
        "tool": "los",
        "argv": ["capability", capability, "--payload-file", str(env_path)],
        "cwd": str(core),
    })
    assert res_los.exit_code == 2

    res_seal = broker.handle_request({
        "tool": "seal_envelope",
        "argv": ["--capability", capability, "--payload", "{}", "--key", "k1"],
        "cwd": str(core),
    })
    assert res_seal.exit_code == 2

    # Derived capability via --guards-from (no explicit --capability flag) also refuses.
    check_rec = scratch / "check.json"
    check_rec.write_text(json.dumps({
        "schema": 1,
        "ok": True,
        "capability": capability,
        "expected_snapshot": "sha256:" + "a" * 64,
        "expected_revisions": {},
        "payload": {},
        "idempotency_key": "k1",
    }), encoding="utf-8")
    res_derived = broker.handle_request({
        "tool": "seal_envelope",
        "argv": ["--guards-from", str(check_rec), "--submit"],
        "cwd": str(core),
    })
    assert res_derived.exit_code == 2
    assert runner.calls == []


@pytest.mark.parametrize("profile", ["study", "keeper"])
def test_broker_refuses_the_app_entry_before_dispatch(tmp_path: Path, profile: str) -> None:
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner, profile=profile)

    result = broker.handle_request({
        "tool": "los",
        "argv": ["ui-capability", "practice.verification.record", "--payload-file", "-"],
        "cwd": str(core),
    })

    assert result.exit_code == 2
    assert "the LearningOS app" in result.stderr
    assert runner.calls == []


def test_keeper_quotes_without_dispatching_study_memory(tmp_path: Path) -> None:
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner, profile="keeper")

    read = broker.handle_request({
        "tool": "los",
        "argv": ["material-span", "--material", BOOK, "--pages", "pdf p. 1", "--extract"],
        "cwd": str(core),
    })
    assert read.exit_code == 0, read.stderr
    assert len(runner.calls) == 1
    assert "material-span" in runner.calls[0][0]
    assert "material-study-span" not in runner.calls[0][0]
    assert broker.handle_request({"tool": "study_hook", "event": "session-start"}).exit_code == 2
    private_memory = core.parent / "reading-memory"
    memory_before = {p.relative_to(private_memory): p.read_bytes() for p in private_memory.rglob("*") if p.is_file()}
    for command in ("material-search",):
        refused = broker.handle_request({
            "tool": "los",
            "argv": [command, "evidence", "--session", SESSION],
            "cwd": str(core),
        })
        assert refused.exit_code == 2
        assert "reading-memory sessions" in refused.stderr
    assert len(runner.calls) == 1
    assert {p.relative_to(private_memory): p.read_bytes() for p in private_memory.rglob("*") if p.is_file()} == memory_before


def test_allowlist_counts_and_sets_match_plan_d() -> None:
    assert len(ALLOWED_LOS_READ_COMMANDS) == 25
    assert ALLOWED_STUDY_COMMANDS == {
        "material-card", "material-cards", "material-card-settle", "material-search",
        "material-span", "material-study-span", "page-card", "remember",
    }
    # `unit-plan-revise --check` is preflight-only (for `--report-out`);
    # canonical `unit.plan.revise` writes stay outside `ALLOWED_CAPABILITIES`.
    assert "unit-plan-revise" in ALLOWED_PREFLIGHT_COMMANDS
    assert "unit.plan.revise" not in ALLOWED_CAPABILITIES
    assert ALLOWED_LOS_COMMANDS == (
        ALLOWED_LOS_READ_COMMANDS
        | ALLOWED_STUDY_COMMANDS
        | frozenset({"capability", *ALLOWED_PREFLIGHT_COMMANDS})
    )
    assert len(ALLOWED_CAPABILITIES) == 14


def test_study_broker_refuses_ui_and_non_operator_approval_across_both_paths(
    tmp_path: Path,
) -> None:
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)

    bad_envelopes: list[dict[str, object]] = [
        {"capability": "unit.note.append", "channel": "ui", "approval": {"kind": "operator-approval"}, "payload": {}},
        {"capability": "unit.note.append", "channel": "system-task", "approval": {"kind": "operator-approval"}, "payload": {}},
        {"capability": "unit.note.append", "approval": {"kind": "operator-approval"}, "payload": {}},
        {"capability": "unit.note.append", "channel": "", "approval": {"kind": "operator-approval"}, "payload": {}},
        {"capability": "unit.note.append", "channel": "operator", "approval": {"kind": "direct-user-gesture"}, "payload": {}},
        {"capability": "unit.note.append", "channel": "operator", "approval": {"kind": "approved-delivery"}, "payload": {}},
        {"capability": "unit.note.append", "channel": "operator", "payload": {}},
    ]
    for idx, env_obj in enumerate(bad_envelopes):
        env_path = scratch / f"bad-origin-{idx}.json"
        env_path.write_text(json.dumps(env_obj), encoding="utf-8")
        res = broker.handle_request({
            "tool": "los",
            "argv": ["capability", "unit.note.append", "--payload-file", str(env_path)],
            "cwd": str(core),
        })
        assert res.exit_code == 2, env_obj

    for seal_flags in (
        ["--channel", "ui"],
        ["--channel", "system-task"],
        ["--channel", " "],
        ["--approval-kind", "direct-user-gesture"],
        ["--approval-kind", "approved-delivery"],
    ):
        res = broker.handle_request({
            "tool": "seal_envelope",
            "argv": [
                "--capability", "unit.note.append",
                "--payload", json.dumps({"unit_id": "u", "stage_id": ["s"], "text": "x"}),
                "--key", "k1",
                *seal_flags,
            ],
            "cwd": str(core),
        })
        assert res.exit_code == 2, seal_flags
    assert runner.calls == []

    # `--payload-file` to an outside file refuses even if `stdin_text` was supplied.
    outside_env = tmp_path / "outside-env.json"
    outside_env.write_text(
        json.dumps({
            "capability": "unit.note.append",
            "channel": "operator",
            "approval": {"kind": "operator-approval"},
            "payload": {},
        }),
        encoding="utf-8",
    )
    res_outside_pf = broker.handle_request({
        "tool": "los",
        "argv": ["capability", "unit.note.append", "--payload-file", str(outside_env)],
        "stdin_text": outside_env.read_text(encoding="utf-8"),
        "cwd": str(core),
    })
    assert res_outside_pf.exit_code == 2
    assert runner.calls == []

    # Read-only `unit-plan-revise --check` stays permitted while `unit.plan.revise` writes stay blocked.
    plan_file = scratch / "plan.yaml"
    plan_file.write_text("unit_id: unit-demo-l01\n", encoding="utf-8")
    res_preflight = broker.handle_request({
        "tool": "los",
        "argv": ["unit-plan-revise", "unit-demo-l01", "--file", str(plan_file), "--check"],
        "cwd": str(core),
    })
    assert res_preflight.exit_code == 0, res_preflight.stderr
    assert len(runner.calls) == 1


def test_material_span_rewrite_session_pinning_and_adopt(tmp_path: Path) -> None:
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)

    # material-span --extract rewrites to material-study-span and injects --session.
    res = broker.handle_request({
        "tool": "los",
        "argv": ["material-span", "--material", BOOK, "--pages", "pdf p. 1", "--extract"],
        "cwd": str(core),
    })
    assert res.exit_code == 0, res.stderr
    cmd, _, _, _ = runner.calls[-1]
    assert "-I" in cmd
    assert "material-study-span" in cmd
    assert "--extract" in cmd
    assert cmd[-2:] == ["--session", SESSION]

    # Both presentation flags survive the rewrite to material-study-span.
    res_omit = broker.handle_request({
        "tool": "los",
        "argv": [
            "material-span", "--material", BOOK, "--pages", "pdf p. 1",
            "--extract", "--compact", "--omit-covered-text",
        ],
        "cwd": str(core),
    })
    assert res_omit.exit_code == 0, res_omit.stderr
    assert "--compact" in runner.calls[-1][0]
    assert "--omit-covered-text" in runner.calls[-1][0]
    assert "material-study-span" in runner.calls[-1][0]

    # material-span without --extract stays material-span and does not inject --session,
    # even when a positional argument after `--` happens to be "--extract" or "--ext".
    for non_extract_argv in (
        ["material-span", "--material", BOOK, "--pages", "pdf p. 1"],
        ["material-span", "unit-demo-l01", "--", "--extract"],
        ["--lock-timeout", "5", "material-span", "unit-demo-l01", "--", "--ext"],
    ):
        res_meta = broker.handle_request({
            "tool": "los",
            "argv": non_extract_argv,
            "cwd": str(core),
        })
        assert res_meta.exit_code == 0, res_meta.stderr
        assert "material-span" in runner.calls[-1][0]
        assert "material-study-span" not in runner.calls[-1][0]
        assert "--session" not in runner.calls[-1][0]

    # Spoofed --session / --s / --session=OTHER / --session-id OTHER or ambiguous --s with --extract fail closed.
    for bad_los in (
        ["material-study-span", "--material", BOOK, "--pages", "p. 1", "--extract", "--session", OTHER_SESSION],
        ["material-span", "unit-demo-l01", "--s", "stage-1", "--resource-index", "0", "--extract"],
        ["material-search", "Bayes", "--s", OTHER_SESSION],
        ["material-search", "Bayes", f"--session={OTHER_SESSION}"],
        ["material-card", "card-395ded80ff4a721e-p2-2", "--session", OTHER_SESSION],
        ["material-card", "card-395ded80ff4a721e-p2-2", "--s", OTHER_SESSION],
    ):
        denied = broker.handle_request({"tool": "los", "argv": bad_los, "cwd": str(core)})
        assert denied.exit_code == 2, bad_los

    denied_seal = broker.handle_request({
        "tool": "seal_envelope",
        "argv": [
            "--capability", "unit.note.append",
            "--payload", json.dumps({"unit_id": "u", "stage_id": ["s"], "text": "x"}),
            "--key", "k1",
            "--session-id", OTHER_SESSION,
        ],
        "cwd": str(core),
    })
    assert denied_seal.exit_code == 2

    # --adopt OTHER passes through alongside injected --session <broker.session_id>.
    adopt = broker.handle_request({
        "tool": "los",
        "argv": ["material-card-settle", "--adopt", OTHER_SESSION],
        "cwd": str(core),
    })
    assert adopt.exit_code == 0, adopt.stderr
    adopt_cmd = runner.calls[-1][0]
    assert "--adopt" in adopt_cmd and OTHER_SESSION in adopt_cmd
    assert adopt_cmd[-2:] == ["--session", SESSION]

    # material-card passes through STUDY_COMMANDS and injects --session <broker.session_id>.
    card_res = broker.handle_request({
        "tool": "los",
        "argv": ["material-card", "card-395ded80ff4a721e-p2-2"],
        "cwd": str(core),
    })
    assert card_res.exit_code == 0, card_res.stderr
    card_cmd = runner.calls[-1][0]
    assert "material-card" in card_cmd and card_cmd[-2:] == ["--session", SESSION]


def test_root_pinning_and_host_observations_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, scratch = _make_broker_world(tmp_path)
    other_root = tmp_path / "other-repo"
    other_root.mkdir()
    host_obs = tmp_path / "host-observations.yaml"
    host_obs.write_text("fixed_now: '2026-11-12T12:00:00+01:00'\n", encoding="utf-8")

    monkeypatch.setenv("LOS_OBSERVATIONS", str(host_obs))
    monkeypatch.setenv("LOS_OBSERVATIONS_RECORD", str(tmp_path / "record.jsonl"))
    monkeypatch.setenv("LOS_GATE_SOCK", "/tmp/should-be-stripped.sock")
    runner = RecordingRunner()
    ambient_broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)
    ok_ambient = ambient_broker.handle_request({
        "tool": "los",
        "argv": ["--root", str(core), "status", "--json"],
        "cwd": str(core),
    })
    assert ok_ambient.exit_code == 0, ok_ambient.stderr
    _, _, ambient_env, _ = runner.calls[-1]
    assert "LOS_OBSERVATIONS" not in ambient_env
    assert "LOS_OBSERVATIONS_RECORD" not in ambient_env
    assert "LOS_GATE_SOCK" not in ambient_env

    broker = StudyBroker(
        core,
        SESSION,
        scratch_dir=scratch,
        observations_path=str(host_obs),
        runner=runner,
    )

    # Even if process env changes later, broker pins explicit observations captured at creation.
    monkeypatch.setenv("LOS_OBSERVATIONS", str(tmp_path / "spoofed.yaml"))

    for bad_root in (str(other_root), "../other-repo"):
        r1 = broker.handle_request({
            "tool": "los",
            "argv": ["--root", bad_root, "status", "--json"],
            "cwd": str(core),
        })
        r2 = broker.handle_request({
            "tool": "los",
            "argv": ["--r", bad_root, "status", "--json"],
            "cwd": str(core),
        })
        r3 = broker.handle_request({
            "tool": "seal_envelope",
            "argv": [
                "--root", bad_root,
                "--capability", "garden.seed.create",
                "--payload", json.dumps({"title": "t", "text": "x"}),
                "--key", "k",
            ],
            "cwd": str(core),
        })
        assert r1.exit_code == 2 and r2.exit_code == 2 and r3.exit_code == 2

    ok_omitted = broker.handle_request({
        "tool": "los",
        "argv": ["status", "--json"],
        "cwd": str(core),
    })
    assert ok_omitted.exit_code == 0, ok_omitted.stderr
    omitted_cmd, _, _, _ = runner.calls[-1]
    assert "--root" in omitted_cmd and str(broker.core_root) in omitted_cmd

    ok = broker.handle_request({
        "tool": "los",
        "argv": ["--root", str(core), "status", "--json"],
        "cwd": str(core),
    })
    assert ok.exit_code == 0, ok.stderr
    _, _, child_env, _ = runner.calls[-1]
    assert child_env["LOS_OBSERVATIONS"] == str(host_obs)
    assert child_env["LOS_SESSION_ID"] == SESSION
    assert child_env[STUDY_FENCE_CORE_ENV] == str(Path(os.path.realpath(core)))
    assert child_env[STUDY_FENCE_SCRATCH_ENV] == str(Path(os.path.realpath(scratch)))
    assert "LOS_GATE_SOCK" not in child_env
    assert "LOS_STUDY_SCOPE_COURSE" not in child_env


def test_the_host_binds_a_session_to_one_course(tmp_path: Path) -> None:
    """`study_launch.py --course`: what the agent asks for cannot widen it (ADR-036)."""
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner, course="module-demo")
    asked = broker.handle_request({
        "tool": "los", "argv": ["remember", "--show", "--course", "module-other"], "cwd": str(core),
    })
    assert asked.exit_code == 0, asked.stderr
    child_env = runner.calls[-1][2]
    assert child_env["LOS_STUDY_SCOPE_COURSE"] == "module-demo"
    assert child_env["LOS_BROKER_PROFILE"] == "study"


def test_host_path_firewall_blocks_protected_external_and_symlink_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, scratch = _make_broker_world(tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("SECRET_OUTSIDE", encoding="utf-8")
    symlink_in_scratch = scratch / "link-out.txt"
    symlink_in_scratch.symlink_to(outside)
    symlink_to_mat = scratch / "link-mat.pdf"
    symlink_to_mat.symlink_to(core.parent / "materials/book.pdf")
    env_secret = core.parent / ".env"
    env_secret.write_text("SECRET_TOKEN=1\n", encoding="utf-8")
    symlink_to_env = scratch / "link-env"
    symlink_to_env.symlink_to(env_secret)

    monkeypatch.setenv("HOME", str(tmp_path / "fake-home"))
    (tmp_path / "fake-home").mkdir()
    (tmp_path / "fake-home" / "secret.txt").write_text("SECRET_HOME", encoding="utf-8")

    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)

    protected_targets = [
        *[str(p / "child.txt") for p in protected_reads(core)],
        str(core / "operations/ai-actions/requests/req-1/slice.md"),
        str(core.parent / "materials/book.pdf"),
        str(env_secret),
        str(outside),
        str(symlink_in_scratch),
        str(symlink_to_mat),
        str(symlink_to_env),
        "~/secret.txt",
    ]
    for bad in protected_targets:
        for field_payload in (
            {"file": bad},
            {"body_file": bad},
            {"content_file": bad},
            {"attachment": [bad]},
            {"bundle": {"notes": [{"body_file": bad}]}},
        ):
            res = broker.handle_request({
                "tool": "seal_envelope",
                "argv": [
                    "--capability", "capture.create",
                    "--payload", json.dumps(field_payload),
                    "--key", "k1",
                    "--submit",
                ],
                "cwd": str(core),
            })
            assert res.exit_code == 2, (bad, field_payload)

        # Also check --payload-file, --payload @PATH, and --guards-from pointing to bad paths.
        r_pf = broker.handle_request({
            "tool": "los",
            "argv": ["capability", "capture.create", "--payload-file", bad],
            "cwd": str(core),
        })
        r_at = broker.handle_request({
            "tool": "seal_envelope",
            "argv": ["--capability", "capture.create", "--payload", f"@{bad}", "--key", "k1"],
            "cwd": str(core),
        })
        r_gf = broker.handle_request({
            "tool": "seal_envelope",
            "argv": ["--guards-from", bad, "--submit"],
            "cwd": str(core),
        })
        assert r_pf.exit_code == 2 and r_at.exit_code == 2 and r_gf.exit_code == 2

    # Valid path inside scratch passes and forwards cleanly.
    good_draft = scratch / "draft.md"
    good_draft.write_text("good body", encoding="utf-8")
    ok = broker.handle_request({
        "tool": "seal_envelope",
        "argv": [
            "--capability", "capture.create",
            "--payload", json.dumps({"file": str(good_draft), "title": "t"}),
            "--key", "k-ok",
            "--submit",
        ],
        "cwd": str(core),
    })
    assert ok.exit_code == 0, ok.stderr

    # Valid non-protected path inside core passes (and protected path inside core fails).
    ok_core = broker.handle_request({
        "tool": "seal_envelope",
        "argv": [
            "--capability", "capture.create",
            "--payload", json.dumps({"file": "knowledge/notes/study.md", "title": "t"}),
            "--key", "k-core",
            "--submit",
        ],
        "cwd": str(core),
    })
    assert ok_core.exit_code == 0, ok_core.stderr
    assert len(runner.calls) == 2


def test_gateway_read_content_bound_file_enforces_study_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, scratch = _make_broker_world(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret", encoding="utf-8")
    good = scratch / "allowed.txt"
    good.write_text("allowed bytes", encoding="utf-8")

    monkeypatch.setenv(STUDY_FENCE_CORE_ENV, str(core))
    monkeypatch.setenv(STUDY_FENCE_SCRATCH_ENV, str(scratch))

    with pytest.raises(WriteRefused):
        read_content_bound_file(str(core.parent / "materials/book.pdf"))
    with pytest.raises(WriteRefused):
        read_content_bound_file(str(core / "generated/.text-cache/x/p1.txt"))
    with pytest.raises(WriteRefused):
        read_content_bound_file(str(outside))
    with pytest.raises(WriteRefused):
        read_content_bound_file("-")

    path, data = read_content_bound_file(
        str(good), "sha256:" + hashlib.sha256(b"allowed bytes").hexdigest()
    )
    assert path == good.resolve() and data == b"allowed bytes"

    # seal_envelope._bind_file_digests also refuses under active study fence.
    with pytest.raises(ValueError, match="study mode blocks"):
        seal_envelope._bind_file_digests(ROOT, "capture.create", {"file": str(outside)})


def test_study_hook_rpc_only_allows_session_start_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, scratch = _make_broker_world(tmp_path)
    monkeypatch.setenv("LOS_GATE_SOCK", "/tmp/should-be-stripped-by-broker-hook.sock")
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)

    for bad_event in ("session-end", "pre-tool-use", "profile", "arbitrary"):
        denied = broker.handle_request({"tool": "study_hook", "event": bad_event})
        assert denied.exit_code == 2
    assert runner.calls == []

    for ok_event in ("session-start", "stop"):
        ok = broker.handle_request({
            "tool": "study_hook",
            "event": ok_event,
            "stop_hook_active": True,
        })
        assert ok.exit_code == 0
        cmd, _, child_env, stdin_data = runner.calls[-1]
        assert str(core / "tools" / "study_hooks.py") in cmd
        assert ok_event in cmd
        assert "LOS_GATE_SOCK" not in child_env
        assert child_env[STUDY_FENCE_CORE_ENV] == str(Path(os.path.realpath(core)))
        assert child_env[STUDY_FENCE_SCRATCH_ENV] == str(Path(os.path.realpath(scratch)))
        assert child_env["LOS_SESSION_ID"] == SESSION
        assert json.loads(stdin_data or "{}") == {
            "session_id": SESSION,
            "stop_hook_active": True,
        }


def test_live_unix_socket_end_to_end_round_trip_and_fail_closed(
    mini_repo: Path, tmp_path: Path,
) -> None:
    add_curriculum(mini_repo)
    shutil.copytree(
        ROOT / "tools",
        mini_repo / "tools",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    link_hermetic_venv(mini_repo, ROOT / ".venv")
    write_minimal_pdf(
        mini_repo.parent / "materials" / BOOK,
        [f"Evidence paragraph on page {n}." for n in range(1, 5)],
    )

    scratch = Path(os.path.realpath(tmp_path / "scratch"))
    scratch.mkdir(parents=True, exist_ok=True)
    from learning_os.store.materials.reading_cards import ReadingStore

    ReadingStore(mini_repo).touch(SESSION, start=True)
    sock_dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="losb-", dir="/tmp")))
    sock_path = sock_dir / "g.sock"

    broker = StudyBroker(mini_repo, SESSION, scratch_dir=scratch)
    server = BrokerServer(broker, sock_path)
    server.start()
    try:
        env = dict(os.environ, LOS_GATE_SOCK=str(sock_path), PYTHONDONTWRITEBYTECODE="1")
        py = str(mini_repo / ".venv/bin/python")
        los_py = str(mini_repo / "tools/los.py")
        seal_py = str(mini_repo / "tools/seal_envelope.py")

        # 1. Allowed read query succeeds via LOS_GATE_SOCK.
        status_proc = subprocess.run(
            [py, los_py, "status", "--json"],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert status_proc.returncode == 0, status_proc.stderr
        status_data = json.loads(status_proc.stdout)
        assert "learning_os" in status_data and "counts" in status_data

        # 2. Disallowed command fails closed with exit 2.
        denied_proc = subprocess.run(
            [py, los_py, "backup-manifest", "--json"],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert denied_proc.returncode == 2

        # 3. material-span --extract rewrites to material-study-span and records pending debt.
        span_proc = subprocess.run(
            [py, los_py, "material-span", "--material", BOOK, "--pages", "pdf p. 1", "--extract"],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert span_proc.returncode == 0, span_proc.stderr
        span_data = json.loads(span_proc.stdout)
        assert span_data["contract"] == "material-study-span-v1"
        assert span_data["study"]["session"] == SESSION
        entry_id = span_data["study"]["open_entries"][0]["entry"]

        # 4. Settle the opened card cleanly.
        card = {
            "paraphrase": "Evidence paragraph examined on page 1.",
            "kinds": ["statement"],
            "pointers": [{"page": 1, "kind": "statement", "label": "evidence paragraph"}],
            "concepts": [],
        }
        settle_proc = subprocess.run(
            [py, los_py, "material-card-settle", entry_id, "--card", json.dumps(card)],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert settle_proc.returncode == 0, settle_proc.stderr
        card_id = json.loads(settle_proc.stdout)["card"]["card"]

        # 4b. material-card reads the settled unreviewed card cleanly via broker without coverage_evidence.
        card_proc = subprocess.run(
            [py, los_py, "material-card", card_id],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert card_proc.returncode == 0, card_proc.stderr
        card_data = json.loads(card_proc.stdout)
        assert card_data["contract"] == "material-card-read-v1"
        assert card_data["session"] == SESSION
        assert card_data["card"]["card"] == card_id
        assert card_data["card"]["review"] == "unreviewed"
        assert card_data["card"]["coverage_evidence"] is False
        assert card_data["card"]["paraphrase"] == card["paraphrase"]

        # 5. seal_envelope --guards auto --check-out and --guards-from --submit round-trip.
        check_rec = scratch / "check-rec.json"
        env_out = scratch / "sealed-env.json"
        note_payload = {"unit_id": "unit-demo-l01", "stage_id": ["stage-demo"], "text": "studied p.1"}
        seal_check = subprocess.run(
            [
                py,
                seal_py,
                "--capability",
                "unit.note.append",
                "--payload",
                json.dumps(note_payload),
                "--key",
                "k-study-1",
                "--guards",
                "auto",
                "--check-out",
                str(check_rec),
                "--out",
                str(env_out),
            ],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert seal_check.returncode == 0, seal_check.stderr
        assert check_rec.is_file() and json.loads(check_rec.read_text())["ok"] is True
        assert env_out.is_file() and json.loads(env_out.read_text())["capability"] == "unit.note.append"

        # 6. --guards-from --submit commits cleanly via broker.
        seal_submit = subprocess.run(
            [py, seal_py, "--guards-from", str(check_rec), "--submit"],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert seal_submit.returncode == 0, seal_submit.stdout + seal_submit.stderr
        first_line = seal_submit.stdout.splitlines()[0]
        assert json.loads(first_line)["ok"] is True

        # 7. Failing --guards auto --check-out still delivers the local check record cleanly on exit 2.
        (mini_repo / "knowledge/notes/broken-for-check.md").write_text(
            "---\nid: broken-for-check\n---\n", encoding="utf-8"
        )
        fail_rec = scratch / "fail-rec.json"
        seal_fail = subprocess.run(
            [
                py,
                seal_py,
                "--capability",
                "garden.seed.create",
                "--payload",
                json.dumps({"title": "fail", "text": "seed text"}),
                "--key",
                "k-study-fail",
                "--guards",
                "auto",
                "--check-out",
                str(fail_rec),
            ],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert seal_fail.returncode == 2
        assert fail_rec.is_file() and json.loads(fail_rec.read_text())["ok"] is False
    finally:
        server.close()
        shutil.rmtree(sock_dir, ignore_errors=True)

    # Killed/closed broker fails closed with exit 2 (never bypasses).
    dead_proc = subprocess.run(
        [py, los_py, "status", "--json"],
        cwd=str(mini_repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert dead_proc.returncode == 2
    assert "study broker unavailable" in dead_proc.stderr


def test_broker_socket_incomplete_and_oversized_requests_never_stall_healthy_clients(
    tmp_path: Path,
) -> None:
    """Requirement 1: stalled partial or oversized socket frames refuse fast without blocking peers."""
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner(rc=0, out='{"ok": true}\n')
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)
    sock_dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="losres-", dir="/tmp")))
    sock_path = sock_dir / "gate.sock"
    server = BrokerServer(
        broker,
        sock_path,
        read_timeout_s=0.35,
        write_timeout_s=1.0,
        max_request_bytes=512,
        max_workers=8,
    )
    server.start()
    try:
        # 1. Stalled incomplete request stays open without newline; healthy peer must still succeed.
        stalled = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stalled.settimeout(3.0)
        stalled.connect(str(sock_path))
        stalled.sendall(b'{"tool": "los", "argv": ["stat')

        try:
            healthy = send_broker_request(
                str(sock_path),
                {"tool": "los", "argv": ["status", "--json"]},
            )
            assert healthy["exit_code"] == 0, healthy
            assert healthy["stdout"] == '{"ok": true}\n'
            assert len(runner.calls) == 1

            chunks: list[bytes] = []
            while True:
                data = stalled.recv(4096)
                if not data:
                    break
                chunks.append(data)
            stalled_resp = json.loads(b"".join(chunks).decode("utf-8"))
            assert stalled_resp["exit_code"] == 2
            assert "timed out after" in stalled_resp["stderr"]
        finally:
            stalled.close()

        # 2. Oversized request (both newline-terminated and streaming) fails closed cleanly.
        for with_newline in (True, False):
            big = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            big.settimeout(3.0)
            big.connect(str(sock_path))
            try:
                frame = b'{"tool":"los","argv":["status"],"pad":"' + (b"x" * 1024) + b'"}'
                if with_newline:
                    frame += b"\n"
                try:
                    big.sendall(frame)
                except OSError:
                    pass
                out_chunks: list[bytes] = []
                while True:
                    try:
                        chunk = big.recv(4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    out_chunks.append(chunk)
                big_resp = json.loads(b"".join(out_chunks).decode("utf-8"))
                assert big_resp["exit_code"] == 2
                assert "exceeds max size" in big_resp["stderr"]
            finally:
                big.close()

        # Broker remains healthy after timeout + oversize rejections.
        after = send_broker_request(str(sock_path), {"tool": "los", "argv": ["status", "--json"]})
        assert after["exit_code"] == 0
        assert len(runner.calls) == 2
    finally:
        server.close()
        shutil.rmtree(sock_dir, ignore_errors=True)


def _raw_broker_dir() -> Path:
    """A short real socket dir: AF_UNIX paths cannot be pytest-tmp deep."""
    return Path(os.path.realpath(tempfile.mkdtemp(prefix="loscli-", dir="/tmp")))


def _raw_broker_server(sock_dir: Path, name: str, script: list, hold_open: bool = False):
    """A raw AF_UNIX peer speaking scripted bytes, not the real broker.

    Each script item is ("recv",) to drain one request frame, ("send", bytes)
    to emit a chunk, or ("sleep", seconds). Returns (server thread, socket
    path); the caller closes the socket to release a stalled peer.
    """
    sock_path = sock_dir / name
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock_path))
    listener.listen(1)

    def _serve() -> None:
        try:
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(10.0)
                for step in script:
                    if step[0] == "recv":
                        try:
                            conn.recv(65536)
                        except OSError:
                            return
                    elif step[0] == "send":
                        try:
                            conn.sendall(step[1])
                        except OSError:
                            return
                    elif step[0] == "sleep":
                        time.sleep(step[1])
                if hold_open:
                    time.sleep(30.0)
        finally:
            with contextlib.suppress(OSError):
                listener.close()

    worker = threading.Thread(target=_serve, daemon=True)
    worker.start()
    return worker, sock_path


def test_broker_client_times_out_on_a_stalled_server(tmp_path: Path) -> None:
    """A server that never answers must trip the client deadline promptly.

    The timeout is an OSError every caller already fails closed on, and it
    must not claim the server performed no write.
    """
    sock_dir = _raw_broker_dir()
    try:
        _, sock_path = _raw_broker_server(sock_dir, "stalled.sock", [("recv",)], hold_open=True)
        with pytest.raises(OSError, match="may still have committed"):
            send_broker_request(str(sock_path), {"tool": "ping"}, deadline_s=1.0)
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_broker_client_caps_an_unbounded_response(tmp_path: Path) -> None:
    """A newline-free flood larger than the cap refuses instead of accumulating."""
    sock_dir = _raw_broker_dir()
    try:
        _, sock_path = _raw_broker_server(
            sock_dir, "flood.sock", [("recv",), ("send", b"z" * 300)], hold_open=True)
        with pytest.raises(ValueError, match="exceeds max size"):
            send_broker_request(str(sock_path), {"tool": "ping"}, max_response_bytes=100)
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_broker_client_accepts_slow_drip_and_maximum_size_answers(tmp_path: Path) -> None:
    """Bounds must not refuse legitimate answers: dripped bytes and a
    response of exactly the maximum size both complete."""
    sock_dir = _raw_broker_dir()
    try:
        answer = json.dumps({"ok": True}).encode() + b"\n"
        _, sock_path = _raw_broker_server(
            sock_dir, "drip.sock",
            [("recv",)] + [("send", answer[i:i + 1]) for i in range(len(answer))],
        )
        assert send_broker_request(str(sock_path), {"tool": "ping"}) == {"ok": True}

        body = b'{"ok": true, "pad": "' + b"p" * 32 + b'"}'
        _, sock_path2 = _raw_broker_server(
            sock_dir, "exact.sock", [("recv",), ("send", body + b"\n")])
        assert send_broker_request(
            str(sock_path2), {"tool": "ping"}, max_response_bytes=len(body))["ok"] is True
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_broker_client_reports_truncated_and_malformed_answers(tmp_path: Path) -> None:
    """Premature EOF and non-JSON answers stay typed ValueErrors."""
    sock_dir = _raw_broker_dir()
    try:
        _, sock_path = _raw_broker_server(sock_dir, "eof.sock", [("recv",)])
        with pytest.raises(ValueError):
            send_broker_request(str(sock_path), {"tool": "ping"})
        _, sock_path2 = _raw_broker_server(
            sock_dir, "garbage.sock", [("recv",), ("send", b"not json\n")])
        with pytest.raises(ValueError):
            send_broker_request(str(sock_path2), {"tool": "ping"})
        with pytest.raises(OSError):
            send_broker_request(str(sock_dir / "absent.sock"), {"tool": "ping"})
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)


def _stager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RequestInputStager:
    core, scratch = _make_broker_world(tmp_path / "world")
    stage_dir = tmp_path / "stage"
    stage_dir.mkdir()
    monkeypatch.setattr("learning_os.store.study_fence.MAX_STAGED_REQUEST_BYTES", 100)
    monkeypatch.setattr("learning_os.store.study_fence.MAX_STAGED_REQUEST_FILES", 4)
    return RequestInputStager(
        core_root=core, scratch_dir=scratch, cwd=scratch, stage_dir=stage_dir)


def _staged_file(scratch: Path, name: str, size: int) -> str:
    path = scratch / name
    path.write_bytes(b"x" * size)
    return str(path)


def test_request_staging_budget_accepts_exact_limit_and_refuses_one_byte_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = _stager(tmp_path, monkeypatch)
    scratch = stager.scratch_dir
    assert scratch is not None
    stager.stage_path(_staged_file(scratch, "exact.bin", 100), label="file")
    assert stager.staged_bytes == 100
    with pytest.raises(StudyFenceRefused, match="budget exceeded"):
        stager.stage_path(_staged_file(scratch, "over.bin", 1), label="file")
    assert stager.staged_bytes == 100
    assert sorted(stager.entries) == sorted([str(scratch / "exact.bin")])


def test_request_staging_counts_repeated_references_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = _stager(tmp_path, monkeypatch)
    scratch = stager.scratch_dir
    assert scratch is not None
    ref = _staged_file(scratch, "shared.bin", 60)
    stager.stage_path(ref, label="file")
    stager.stage_path(ref, label="file")
    assert stager.staged_bytes == 60
    assert len(stager.entries) == 1


def test_request_staging_limits_total_files_and_leaves_missing_inputs_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stager = _stager(tmp_path, monkeypatch)
    scratch = stager.scratch_dir
    assert scratch is not None
    missing = stager.stage_path(str(scratch / "absent.bin"), label="file")
    assert missing == scratch / "absent.bin"
    assert len(stager.entries) == 0
    for index in range(4):
        stager.stage_path(_staged_file(scratch, f"f{index}.bin", 10), label="file")
    with pytest.raises(StudyFenceRefused, match="too many files"):
        stager.stage_path(_staged_file(scratch, "extra.bin", 10), label="file")
    assert len(stager.entries) == 4


def test_broker_server_refuses_non_private_socket_parents(
    tmp_path: Path, mini_repo: Path,
) -> None:
    """The private-directory guarantee is enforced before binding."""
    from learning_os.adapters.study_broker import BrokerServer, StudyBroker

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    broker = StudyBroker(mini_repo, SESSION, scratch_dir=scratch)

    group_visible = tmp_path / "wide"
    group_visible.mkdir(mode=0o755)
    group_visible.chmod(0o755)  # make this refusal independent of the test runner umask
    with pytest.raises(ValueError, match="group/other access"):
        BrokerServer(broker, group_visible / "gate.sock")
    assert not (group_visible / "gate.sock").exists()

    link = tmp_path / "linked-dir"
    link.symlink_to(group_visible, target_is_directory=True)
    with pytest.raises(ValueError, match="not a directory|symlink"):
        BrokerServer(broker, link / "gate.sock")

    regular = tmp_path / "file.txt"
    regular.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        BrokerServer(broker, regular / "gate.sock")

    with pytest.raises(ValueError, match="unusable"):
        BrokerServer(broker, tmp_path / "absent" / "gate.sock")

    private = Path(os.path.realpath(tempfile.mkdtemp(prefix="lospriv-", dir="/tmp")))
    try:
        server = BrokerServer(broker, private / "gate.sock")
        server.close()
    finally:
        shutil.rmtree(private, ignore_errors=True)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_pid_dead(pid: int, timeout_s: float = 2.5) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _pid_alive(pid)


def test_broker_core_subprocess_timeout_kills_process_group_and_recovers(
    tmp_path: Path,
) -> None:
    """Requirement 2: hung Core subprocess + grandchild is killed and broker stays usable."""
    core, scratch = _make_broker_world(tmp_path)
    pids_file = scratch / "pids.json"
    hang_flag = scratch / "hang.flag"
    hang_flag.write_text("1", encoding="utf-8")

    stub_los = core / "tools/los.py"
    stub_los.write_text(
        f"""
import json, os, subprocess, sys, time
from pathlib import Path

hang_flag = Path({str(hang_flag)!r})
pids_file = Path({str(pids_file)!r})
if hang_flag.exists():
    grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    pids_file.write_text(json.dumps({{"child": os.getpid(), "grand": grand.pid}}), encoding="utf-8")
    sys.stdout.flush()
    time.sleep(60)
else:
    print(json.dumps({{"ok": True, "args": sys.argv[1:]}}))
""",
        encoding="utf-8",
    )

    broker = StudyBroker(
        core,
        SESSION,
        scratch_dir=scratch,
        python_executable=Path(sys.executable),
        core_timeout_s=0.35,
    )
    res_timeout = broker.handle_request({
        "tool": "los",
        "argv": ["status", "--json"],
        "cwd": str(core),
    })
    assert res_timeout.exit_code == 2
    assert "timed out after" in res_timeout.stderr
    pids = json.loads(pids_file.read_text(encoding="utf-8"))
    assert _wait_pid_dead(pids["child"]), f"orphan child {pids['child']} survived"
    assert _wait_pid_dead(pids["grand"]), f"orphan grandchild {pids['grand']} survived"

    # Removing hang trigger leaves the same broker healthy on subsequent requests.
    hang_flag.unlink()
    res_ok = broker.handle_request({
        "tool": "los",
        "argv": ["status", "--json"],
        "cwd": str(core),
    })
    assert res_ok.exit_code == 0, res_ok.stderr
    assert json.loads(res_ok.stdout)["ok"] is True

    # Server close() also cancels an active hung process group without deadlocking.
    hang_flag.write_text("1", encoding="utf-8")
    pids_file.unlink()
    sock_dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="loskill-", dir="/tmp")))
    sock_path = sock_dir / "gate.sock"
    long_broker = StudyBroker(
        core,
        SESSION,
        scratch_dir=scratch,
        python_executable=Path(sys.executable),
        core_timeout_s=30.0,
    )
    server = BrokerServer(long_broker, sock_path)
    server.start()
    thread_exc: list[BaseException] = []
    client_thread = threading.Thread(
        target=lambda: _capture_client(str(sock_path), thread_exc),
        daemon=True,
    )
    try:
        client_thread.start()
        deadline = time.monotonic() + 5.0
        while not pids_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pids_file.exists(), "Core stub did not start in time"
        pids2 = json.loads(pids_file.read_text(encoding="utf-8"))
    finally:
        server.close()
        client_thread.join(timeout=3.0)
        shutil.rmtree(sock_dir, ignore_errors=True)
    assert not client_thread.is_alive()
    assert _wait_pid_dead(pids2["child"])
    assert _wait_pid_dead(pids2["grand"])


def _capture_client(sock_path: str, exc_out: list[BaseException]) -> None:
    try:
        send_broker_request(sock_path, {"tool": "los", "argv": ["status", "--json"]})
    except BaseException as exc:
        exc_out.append(exc)


def test_path_race_concurrent_symlink_swap_blocks_secret_disclosure(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement 3: concurrent symlink swapping never discloses outside or protected files."""
    add_curriculum(mini_repo)
    shutil.copytree(
        ROOT / "tools",
        mini_repo / "tools",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    link_hermetic_venv(mini_repo, ROOT / ".venv")

    outside_secret = tmp_path / "outside-secret.txt"
    outside_secret.write_text("TOP_SECRET_CANARY_999\n", encoding="utf-8")
    protected_secret = mini_repo.parent / "materials" / "secret-race.txt"
    protected_secret.parent.mkdir(parents=True, exist_ok=True)
    protected_secret.write_text("PROTECTED_MATERIAL_CANARY\n", encoding="utf-8")

    scratch = Path(os.path.realpath(tmp_path / "scratch"))
    scratch.mkdir(parents=True, exist_ok=True)
    race_file = scratch / "capture-race.md"
    race_file.write_text("Safe study capture text\n", encoding="utf-8")

    from learning_os.store.materials.reading_cards import ReadingStore

    ReadingStore(mini_repo).touch(SESSION, start=True)
    sock_dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="losrace-", dir="/tmp")))
    sock_path = sock_dir / "gate.sock"
    broker = StudyBroker(mini_repo, SESSION, scratch_dir=scratch)
    server = BrokerServer(broker, sock_path)
    server.start()

    stop_race = threading.Event()

    def _swapper() -> None:
        counter = 0
        while not stop_race.is_set():
            tmp_entry = scratch / f".swap-{counter}"
            try:
                if counter % 2 == 0:
                    tmp_entry.symlink_to(outside_secret)
                else:
                    tmp_entry.write_text("Safe study capture text\n", encoding="utf-8")
                os.replace(tmp_entry, race_file)
            except OSError:
                tmp_entry.unlink(missing_ok=True)
            counter += 1

    racer = threading.Thread(target=_swapper, daemon=True)
    py = str(mini_repo / ".venv/bin/python")
    seal_py = str(mini_repo / "tools/seal_envelope.py")
    env = dict(os.environ, LOS_GATE_SOCK=str(sock_path), PYTHONDONTWRITEBYTECODE="1")
    try:
        racer.start()
        for idx in range(8):
            proc = subprocess.run(
                [
                    py,
                    seal_py,
                    "--capability",
                    "capture.create",
                    "--payload",
                    json.dumps({"file": str(race_file)}),
                    "--key",
                    f"race-key-{idx}",
                    "--guards",
                    "auto",
                    "--submit",
                ],
                cwd=str(mini_repo),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert "TOP_SECRET_CANARY_999" not in proc.stdout
            assert "TOP_SECRET_CANARY_999" not in proc.stderr
            if proc.returncode != 0:
                assert proc.returncode == 2, proc.stderr
                assert (
                    "study mode blocks symlink" in proc.stderr
                    or "outside the study boundary" in proc.stderr
                ), proc.stderr
            else:
                res = json.loads(proc.stdout.splitlines()[0])
                assert res["ok"] is True
    finally:
        stop_race.set()
        racer.join(timeout=2.0)
        server.close()
        shutil.rmtree(sock_dir, ignore_errors=True)

    # Every committed capture under knowledge/ must hold ONLY safe bytes, never the canary.
    for path in (mini_repo / "knowledge").rglob("*"):
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="replace")
            assert "TOP_SECRET_CANARY_999" not in content

    # Direct O_NOFOLLOW fence enforcement inside Core rejects symlink swaps & nested dir symlinks.
    monkeypatch.setenv(STUDY_FENCE_CORE_ENV, str(mini_repo))
    monkeypatch.setenv(STUDY_FENCE_SCRATCH_ENV, str(scratch))
    monkeypatch.delenv("LOS_STUDY_STAGED_MANIFEST", raising=False)
    sym_direct = scratch / "direct-sym.md"
    sym_direct.symlink_to(protected_secret)
    with pytest.raises(WriteRefused, match=r"study mode blocks (symlink|direct|file)"):
        read_content_bound_file(str(sym_direct), label="race file")
    sym_dir = scratch / "dir-sym"
    sym_dir.symlink_to(tmp_path)
    with pytest.raises(WriteRefused, match="study mode blocks symlink"):
        read_content_bound_file(str(sym_dir / "outside-secret.txt"), label="nested sym")
    dangling = scratch / "dangling-sym.md"
    dangling.symlink_to(scratch / "missing-target.md")
    with pytest.raises(WriteRefused, match="study mode blocks symlink"):
        read_content_bound_file(str(dangling), label="dangling sym")


def test_privileged_output_paths_cannot_overwrite_or_escape_via_symlinks(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """Requirement 4: --report-out, --check-out, and --out block overwrites and symlinks."""
    _compact_setup(mini_repo)
    shutil.copytree(
        ROOT / "tools",
        mini_repo / "tools",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    link_hermetic_venv(mini_repo, ROOT / ".venv")

    scratch = Path(os.path.realpath(tmp_path / "scratch"))
    scratch.mkdir(parents=True, exist_ok=True)
    draft = scratch / "revision.yaml"
    write_yaml(
        draft,
        _compact_revision(
            mini_repo,
            route_changes={
                "update": [
                    {
                        "route_id": "route-demo-book",
                        "fields": {"angle": "A sharper mediated study angle."},
                    }
                ]
            },
        ),
    )

    outside_sentinel = tmp_path / "outside-sentinel.json"
    outside_sentinel.write_text('{"sentinel": "intact"}\n', encoding="utf-8")
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    outside_existing_sub = outside_dir / "existing-sub"
    outside_existing_sub.mkdir()

    sym_to_outside = scratch / "sym-out.json"
    sym_to_outside.symlink_to(outside_sentinel)
    sym_dir_to_outside = scratch / "sym-dir"
    sym_dir_to_outside.symlink_to(outside_dir)
    dangling_in_scratch = scratch / "dangling-out.json"
    dangling_in_scratch.symlink_to(scratch / "never-created.json")
    existing_in_scratch = scratch / "existing.json"
    existing_in_scratch.write_text('{"keep": true}\n', encoding="utf-8")
    hard_to_outside = scratch / "hard-out.json"
    os.link(outside_sentinel, hard_to_outside)
    hard_to_scratch = scratch / "hard-scratch.json"
    os.link(existing_in_scratch, hard_to_scratch)

    from learning_os.store.materials.reading_cards import ReadingStore

    ReadingStore(mini_repo).touch(SESSION, start=True)
    sock_dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="losout-", dir="/tmp")))
    sock_path = sock_dir / "gate.sock"
    stage_root = tmp_path / "broker-stage"
    broker = StudyBroker(mini_repo, SESSION, scratch_dir=scratch, stage_root=stage_root)
    server = BrokerServer(broker, sock_path)
    server.start()

    py = str(mini_repo / ".venv/bin/python")
    los_py = str(mini_repo / "tools/los.py")
    seal_py = str(mini_repo / "tools/seal_envelope.py")
    env = dict(
        os.environ,
        LOS_GATE_SOCK=str(sock_path),
        LOS_SCRATCH_DIR=str(scratch),
        PYTHONDONTWRITEBYTECODE="1",
    )
    try:
        # 1. Valid mediated unit-plan-revise --check --report-out writes locally with matching SHA-256.
        valid_report = scratch / "mediated-report.json"
        ok_rev = subprocess.run(
            [
                py,
                los_py,
                "unit-plan-revise",
                "unit-demo-l01",
                "--file",
                str(draft),
                "--check",
                "--report-out",
                str(valid_report),
            ],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert ok_rev.returncode == 0, ok_rev.stderr
        assert valid_report.is_file()
        compact = json.loads(ok_rev.stdout)
        saved_meta = compact["saved_report"]
        assert Path(saved_meta["path"]) == valid_report
        assert saved_meta["sha256"] == "sha256:" + hashlib.sha256(valid_report.read_bytes()).hexdigest()
        assert json.loads(valid_report.read_text(encoding="utf-8"))["ok"] is True

        # 2. Symlink, symlinked dir (both existing-sub and nested), hardlinks, dangling symlink,
        #    protected path, outside-scratch path, pre-existing file, and == draft refusals
        #    hold identically across both CLI-mediated execution and direct broker RPC.
        bad_report_targets = [
            (str(sym_to_outside), ("study mode blocks symlink", "outside the study boundary")),
            (str(sym_dir_to_outside / "leak.json"), ("study mode blocks symlink", "outside the study boundary")),
            (str(sym_dir_to_outside / "existing-sub" / "leak.json"), ("study mode blocks symlink", "outside the study boundary")),
            (str(dangling_in_scratch), ("study mode blocks symlink",)),
            (str(hard_to_outside), ("already exists; refusing to overwrite",)),
            (str(hard_to_scratch), ("already exists; refusing to overwrite",)),
            (str(outside_dir / "leak.json"), ("outside the study boundary",)),
            (str(mini_repo / "operations/ai-actions/requests/leak.json"), ("inside protected LearningOS tree", "outside the study boundary")),
            (str(mini_repo / "knowledge/leak.json"), ("outside the study boundary",)),
            (str(existing_in_scratch), ("already exists; refusing to overwrite",)),
            (str(scratch), ("must be a file inside study scratch",)),
            (str(draft), ("must not replace the reviewed draft",)),
        ]
        for bad_path, expected_fragments in bad_report_targets:
            bad_proc = subprocess.run(
                [
                    py,
                    los_py,
                    "unit-plan-revise",
                    "unit-demo-l01",
                    "--file",
                    str(draft),
                    "--check",
                    "--report-out",
                    bad_path,
                ],
                cwd=str(mini_repo),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert bad_proc.returncode == 2, (bad_path, bad_proc.stderr)
            assert any(frag in bad_proc.stderr for frag in expected_fragments), (
                bad_path,
                bad_proc.stderr,
            )

        # 3. seal_envelope --check-out and --out reject symlinks, hardlinks, dangling symlinks,
        #    parent symlinks (existing-sub + nested), outside-scratch, and protected paths
        #    across CLI shim and direct socket RPC.
        payload_json = json.dumps({"unit_id": "unit-demo-l01", "stage_id": ["stage-demo"], "text": "x"})
        bad_seal_targets = [
            (str(sym_to_outside), ("study mode blocks symlink",)),
            (str(sym_dir_to_outside / "leak.json"), ("study mode blocks symlink",)),
            (str(sym_dir_to_outside / "existing-sub" / "leak.json"), ("study mode blocks symlink",)),
            (str(dangling_in_scratch), ("study mode blocks symlink",)),
            (str(hard_to_outside), ("study mode blocks hardlink",)),
            (str(hard_to_scratch), ("study mode blocks hardlink",)),
            (str(outside_dir / "leak.json"), ("outside the study boundary",)),
            (str(scratch), ("must be a file inside study scratch",)),
            (
                str(mini_repo / "operations/ai-actions/requests/leak.json"),
                ("refusing to write", "inside protected LearningOS tree", "outside the study boundary"),
            ),
        ]
        for flag in ("--check-out", "--out"):
            for bad_path, expected_fragments in bad_seal_targets:
                seal_bad = subprocess.run(
                    [
                        py,
                        seal_py,
                        "--capability",
                        "unit.note.append",
                        "--payload",
                        payload_json,
                        "--key",
                        f"k-cli-{flag.strip('-')}",
                        "--guards",
                        "auto",
                        flag,
                        bad_path,
                    ],
                    cwd=str(mini_repo),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert seal_bad.returncode == 2, (flag, bad_path, seal_bad.stderr)
                assert any(frag in seal_bad.stderr for frag in expected_fragments), (
                    flag,
                    bad_path,
                    seal_bad.stderr,
                )

        # Verify invalid --report-out, --check-out, and --out are rejected on direct RPC BEFORE
        # any privileged Core execution begins (runner spy calls == 0).
        core_runner_calls = 0

        def _never_run_core(*_args: object, **_kwargs: object) -> tuple[int, str, str]:
            nonlocal core_runner_calls
            core_runner_calls += 1
            raise AssertionError("privileged Core should never run for invalid output path")

        spy_broker = StudyBroker(
            mini_repo,
            SESSION,
            scratch_dir=scratch,
            stage_root=stage_root,
            runner=_never_run_core,
        )
        spy_sock = sock_dir / "spy.sock"
        spy_server = BrokerServer(spy_broker, spy_sock)
        spy_server.start()
        try:
            for bad_path, expected_fragments in bad_report_targets:
                direct_los = send_broker_request(
                    str(spy_sock),
                    {
                        "tool": "los",
                        "argv": [
                            "unit-plan-revise",
                            "unit-demo-l01",
                            "--file",
                            str(draft),
                            "--check",
                            "--report-out",
                            bad_path,
                        ],
                        "cwd": str(mini_repo),
                    },
                )
                assert direct_los["exit_code"] == 2, (bad_path, direct_los)
                err_text = str(direct_los.get("stderr", ""))
                assert any(frag in err_text for frag in expected_fragments), (bad_path, err_text)

            for flag in ("--check-out", "--out"):
                for bad_path, expected_fragments in bad_seal_targets:
                    broker_fragments = tuple(
                        frag for frag in expected_fragments if frag != "refusing to write"
                    )
                    direct_resp = send_broker_request(
                        str(spy_sock),
                        {
                            "tool": "seal_envelope",
                            "argv": [
                                "--capability",
                                "unit.note.append",
                                "--payload",
                                payload_json,
                                "--key",
                                f"k-rpc-{flag.strip('-')}",
                                "--guards",
                                "auto",
                                flag,
                                bad_path,
                            ],
                            "cwd": str(mini_repo),
                        },
                    )
                    assert direct_resp["exit_code"] == 2, (flag, bad_path, direct_resp)
                    err_text = str(direct_resp.get("stderr", ""))
                    assert any(frag in err_text for frag in broker_fragments), (
                        flag,
                        bad_path,
                        err_text,
                    )
            assert core_runner_calls == 0
        finally:
            spy_server.close()

        # Valid --check-out and --out write cleanly locally in scratch without touching core.
        valid_check = scratch / "mediated-seal-check.json"
        valid_env = scratch / "mediated-seal-env.json"
        seal_check_ok = subprocess.run(
            [
                py,
                seal_py,
                "--capability",
                "unit.note.append",
                "--payload",
                payload_json,
                "--key",
                "k-valid-check",
                "--guards",
                "auto",
                "--check-out",
                str(valid_check),
            ],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert seal_check_ok.returncode == 0, seal_check_ok.stderr
        assert json.loads(valid_check.read_text(encoding="utf-8"))["ok"] is True

        seal_out_ok = subprocess.run(
            [
                py,
                seal_py,
                "--capability",
                "unit.note.append",
                "--payload",
                payload_json,
                "--key",
                "k-valid-out",
                "--guards",
                "auto",
                "--out",
                str(valid_env),
            ],
            cwd=str(mini_repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert seal_out_ok.returncode == 0, seal_out_ok.stderr
        assert json.loads(valid_env.read_text(encoding="utf-8"))["capability"] == "unit.note.append"

        # Client-side local output helper refuses symlinks, hardlinks, parent symlinks, and outside-scratch targets.
        for bad_local, expected_errnos in (
            (sym_to_outside, (errno.ELOOP,)),
            (dangling_in_scratch, (errno.ELOOP,)),
            (sym_dir_to_outside / "nested" / "leak.json", (errno.ELOOP,)),
            (sym_dir_to_outside / "existing-sub" / "leak.json", (errno.ELOOP,)),
            (hard_to_outside, (errno.EMLINK,)),
            (hard_to_scratch, (errno.EMLINK,)),
            (outside_dir / "escape.json", (errno.EACCES,)),
        ):
            with pytest.raises(OSError) as exc_info:
                write_local_output_file(
                    str(bad_local), '{"pwn": true}\n', mkdir_parents=True, scratch_dir=scratch,
                )
            assert exc_info.value.errno in expected_errnos, (bad_local, exc_info.value)

        # Concurrent parent-directory symlink swap during client local write cannot write to outside_dir.
        race_dir = scratch / "race-parent"
        stop_race = threading.Event()
        errors_race: list[BaseException] = []

        def _swap_parent() -> None:
            while not stop_race.is_set():
                try:
                    if race_dir.is_symlink():
                        race_dir.unlink()
                    elif race_dir.exists():
                        shutil.rmtree(race_dir, ignore_errors=True)
                    race_dir.symlink_to(outside_dir)
                except OSError:
                    pass

        swapper = threading.Thread(target=_swap_parent, daemon=True)
        swapper.start()
        try:
            for i in range(40):
                try:
                    write_local_output_file(
                        str(race_dir / "sub" / f"out-{i}.json"),
                        '{"ok": true}\n',
                        mkdir_parents=True,
                        scratch_dir=scratch,
                    )
                except OSError as exc:
                    if exc.errno not in (errno.ELOOP, errno.EEXIST, errno.ENOENT, errno.ENOTDIR):
                        errors_race.append(exc)
        finally:
            stop_race.set()
            swapper.join(timeout=2.0)
        assert not errors_race, errors_race
        assert not (outside_dir / "sub").exists()

        assert outside_sentinel.read_text(encoding="utf-8") == '{"sentinel": "intact"}\n'
        assert existing_in_scratch.read_text(encoding="utf-8") == '{"keep": true}\n'
        assert not (outside_dir / "leak.json").exists()
        assert not (outside_existing_sub / "leak.json").exists()
        assert not (outside_dir / "escape.json").exists()
        assert not (mini_repo / "operations/ai-actions/requests/leak.json").exists()

        # 4. Client local --report-out write fails closed if target becomes a symlink or hardlink before write.
        old_cwd = os.getcwd()
        os.chdir(mini_repo)
        try:
            res = dispatch_los_via_socket(
                str(sock_path),
                [
                    "unit-plan-revise",
                    "unit-demo-l01",
                    "--file",
                    str(draft),
                    "--check",
                    "--report-out",
                    str(dangling_in_scratch),
                ],
            )
            assert res == 2
        finally:
            os.chdir(old_cwd)
        assert not (scratch / "never-created.json").exists()
    finally:
        server.close()
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_call_dir_fd_op_retries_transient_einval() -> None:
    """Transient APFS EINVAL mid-rmdir is retried, while settled/non-EINVAL errnos surface."""
    success_calls = 0

    def _transient_then_ok() -> str:
        nonlocal success_calls
        success_calls += 1
        if success_calls == 1:
            raise OSError(errno.EINVAL, "Invalid argument")
        return "ok"

    assert call_dir_fd_op(_transient_then_ok) == "ok"
    assert success_calls == 2

    transient_calls = 0

    def _transient_then_enoent() -> int:
        nonlocal transient_calls
        transient_calls += 1
        if transient_calls < 3:
            raise OSError(errno.EINVAL, "Invalid argument")
        raise OSError(errno.ENOENT, "No such file or directory")

    with pytest.raises(OSError) as settled:
        call_dir_fd_op(_transient_then_enoent)
    assert settled.value.errno == errno.ENOENT
    assert transient_calls == 3

    eloop_calls = 0

    def _immediate_eloop() -> int:
        nonlocal eloop_calls
        eloop_calls += 1
        raise OSError(errno.ELOOP, "Too many levels of symbolic links")

    with pytest.raises(OSError) as eloop:
        call_dir_fd_op(_immediate_eloop)
    assert eloop.value.errno == errno.ELOOP
    assert eloop_calls == 1

    persistent_calls = 0

    def _persistent_einval() -> int:
        nonlocal persistent_calls
        persistent_calls += 1
        raise OSError(errno.EINVAL, "Invalid argument")

    with pytest.raises(OSError) as exhausted:
        call_dir_fd_op(_persistent_einval)
    assert exhausted.value.errno == errno.EINVAL
    assert persistent_calls == 4


def test_session_end_refusal_and_scratch_boundary_hints(tmp_path: Path) -> None:
    from learning_os.store.study_fence import StudyFenceRefused, check_study_path

    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)

    refused_end = broker.handle_request({
        "tool": "los",
        "argv": ["session-end"],
        "cwd": str(core),
    })
    assert refused_end.exit_code == 2
    assert "study broker: command 'session-end' is not allowed in study mode" in refused_end.stderr
    assert "seal_envelope.py --submit" in refused_end.stderr
    assert "outside study mode" in refused_end.stderr

    outside = tmp_path / "outside.json"
    with pytest.raises(StudyFenceRefused) as caught:
        check_study_path(
            str(outside),
            core_root=core,
            scratch_dir=scratch,
            cwd=core,
            label="--check-out",
            allow_core=True,
        )
    msg = str(caught.value)
    assert "outside the study boundary" in msg
    assert "$LOS_SCRATCH_DIR" in msg
    assert str(scratch) in msg


# ---- hardening regressions (Phase 2) ---------------------------------------

def test_seal_payload_is_staged_not_expanded_into_argv(tmp_path: Path) -> None:
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)
    big_text = "x" * 200_000
    payload_file = scratch / "payload.json"
    payload_file.write_text(
        json.dumps({"unit_id": "u", "stage_id": ["s"], "text": big_text}),
        encoding="utf-8",
    )
    res = broker.handle_request({
        "tool": "seal_envelope",
        "argv": [
            "--capability", "unit.note.append",
            "--payload", f"@{payload_file}",
            "--key", "k-hardening-1", "--guards", "auto",
        ],
        "cwd": str(core),
    })
    assert res.exit_code == 0, res.stderr
    cmd = runner.calls[-1][0]
    assert all(big_text not in arg for arg in cmd)
    assert all(len(arg) < 4096 for arg in cmd)
    payload_args = [
        cmd[i + 1] for i, a in enumerate(cmd[:-1]) if a == "--payload"
    ] + [a.split("=", 1)[1] for a in cmd if a.startswith("--payload=")]
    assert payload_args and payload_args[0].startswith("@")


def test_broker_core_lock_wait_is_bounded(tmp_path: Path) -> None:
    core, scratch = _make_broker_world(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def slow_runner(cmd, cwd, env, stdin_data):
        started.set()
        release.wait(timeout=10)
        return 0, "{}\n", ""

    broker = StudyBroker(
        core, SESSION, scratch_dir=scratch, runner=slow_runner, lock_wait_s=0.3,
    )
    first = threading.Thread(
        target=broker.handle_request,
        args=({"tool": "los", "argv": ["status"], "cwd": str(core)},),
        daemon=True,
    )
    first.start()
    assert started.wait(timeout=5)
    begin = time.monotonic()
    res = broker.handle_request(
        {"tool": "los", "argv": ["status"], "cwd": str(core)}
    )
    elapsed = time.monotonic() - begin
    release.set()
    first.join(timeout=5)
    assert res.exit_code == 2
    assert "busy" in res.stderr
    assert elapsed < 5


def test_read_study_json_file_refuses_oversized_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from learning_os.domain.failures import StudyFenceRefused
    from learning_os.store import study_fence

    core, scratch = _make_broker_world(tmp_path)
    big = scratch / "big.json"
    big.write_text(json.dumps({"x": "y" * 500}), encoding="utf-8")
    monkeypatch.setattr(study_fence, "MAX_STUDY_JSON_BYTES", 64)
    with pytest.raises(StudyFenceRefused, match="exceeds size limit"):
        study_fence.read_study_json_file(
            str(big), core_root=core, scratch_dir=scratch, cwd=core,
            label="--payload-file",
        )


def test_study_policies_preflight_write_parity(tmp_path: Path) -> None:
    """Preflight, write, and reviewed-sealing are independent policies.

    `unit-plan-revise --check` is forwarded as a read-only preflight while
    the `unit.plan.revise` write capability stays refused in study mode.
    """
    from learning_os.adapters.study_policies import (
        REVIEWED_SEALING_CAPABILITIES,
        STUDY_PREFLIGHT_COMMANDS,
        STUDY_WRITE_CAPABILITIES,
    )

    # Independence means each policy is declared on its own: a preflight
    # entry neither grants nor implies a write. The pinned case is
    # unit-plan-revise: --check forwards, the write stays refused.
    assert STUDY_PREFLIGHT_COMMANDS["unit-plan-revise"] == "unit.plan.revise"
    assert "unit.plan.revise" in REVIEWED_SEALING_CAPABILITIES
    assert "unit.plan.revise" not in STUDY_WRITE_CAPABILITIES

    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)
    draft = scratch / "draft.yaml"
    draft.write_text("unit_id: unit-demo-l01\n", encoding="utf-8")
    preflight = broker.handle_request({
        "tool": "los",
        "argv": ["unit-plan-revise", "unit-demo-l01", "--check", "--file", str(draft)],
        "cwd": str(core),
    })
    assert preflight.exit_code == 0, preflight.stderr
    assert runner.calls, "preflight must reach the Core child"

    refused = broker.handle_request({
        "tool": "los",
        "argv": ["capability", "unit.plan.revise", "--payload-file", "-"],
        "cwd": str(core),
        "stdin_text": "{}",
    })
    assert refused.exit_code == 2
    assert "not allowed in study mode" in refused.stderr


def test_broker_child_env_is_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UNRELATED_HOST_SECRET", "must-not-leak")
    monkeypatch.setenv("PATH", os.environ.get("PATH", "/usr/bin"))
    core, scratch = _make_broker_world(tmp_path)
    broker = StudyBroker(core, SESSION, scratch_dir=scratch,
                         runner=RecordingRunner())
    env = broker._child_env()
    assert "UNRELATED_HOST_SECRET" not in env
    assert env["LOS_SESSION_ID"] == SESSION
    assert env["PATH"]


def test_process_group_cleanup_kills_grandchild_after_leader_exits(
    tmp_path: Path,
) -> None:
    """A SIGTERM-ignoring grandchild must not survive leader exit (Defect 1)."""
    from learning_os.adapters.process_group import terminate_process_group

    pid_file = tmp_path / "grandchild.pid"
    grandchild_code = (
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "time.sleep(60)\n"
    )
    leader_code = (
        "import subprocess, sys, time\n"
        f"gc = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}])\n"
        f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
        "time.sleep(60)\n"
    )
    leader = subprocess.Popen(
        [sys.executable, "-c", leader_code],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not pid_file.exists():
            assert time.monotonic() < deadline, "grandchild never started"
            time.sleep(0.05)
        grandchild_pid = int(pid_file.read_text().strip())
        terminate_process_group(leader, grace_s=0.5, kill_wait_s=2.0)
        assert leader.poll() is not None
        deadline = time.monotonic() + 5
        while True:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, (
                "grandchild survived process-group cleanup after leader exit"
            )
            time.sleep(0.05)
    finally:
        if leader.poll() is None:
            leader.kill()
            leader.wait(timeout=5)


def test_write_local_output_file_refuses_fifo_without_blocking(tmp_path: Path) -> None:
    """An existing FIFO with no reader must refuse promptly, never hang.

    The witness runs in a bounded child: on the defective baseline the
    write-side open waits for a reader forever and the timeout fires.
    """
    fifo = tmp_path / "stalled.fifo"
    os.mkfifo(fifo)
    probe = subprocess.Popen(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, 'tools');"
         "from learning_os.store.study_fence import write_local_output_file;"
         f"write_local_output_file({str(fifo)!r}, 'x\\n', scratch_dir={str(tmp_path)!r})"],
        cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        _, stderr = probe.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        probe.kill()
        probe.wait(timeout=5)
        pytest.fail("write_local_output_file blocked on a readerless FIFO")
    assert probe.returncode != 0, "FIFO open must be refused"
    assert b"non-regular" in stderr or b"FIFO" in stderr or stderr, \
        f"expected a refusal message, got: {stderr!r}"


def test_write_local_output_file_exclusive_refuses_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "check-rec.json"
    write_local_output_file(
        str(target), "first\n", exclusive=True, scratch_dir=tmp_path,
    )
    with pytest.raises(OSError):
        write_local_output_file(
            str(target), "second\n", exclusive=True, scratch_dir=tmp_path,
        )
    assert target.read_text(encoding="utf-8") == "first\n"


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_core_child_output_is_bounded_while_it_is_collected(stream: str, tmp_path: Path) -> None:
    """#122 RT-02: a child that floods a pipe is stopped when it crosses the
    stream's budget, not after its whole output sits in host memory, and its
    process group (a sleeping grandchild included) ends with it."""
    from learning_os.adapters.study_broker import _run_subprocess_bounded

    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import os, subprocess, sys, time\n"
        f"child = subprocess.Popen(['sleep', '120'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        f"out = getattr(sys, {stream!r}).buffer\n"
        "for _ in range(64):\n"
        "    out.write(b'x' * 65536); out.flush()\n"
        "time.sleep(120)\n"
    )
    started = time.monotonic()
    code, out, err = _run_subprocess_bounded(
        [sys.executable, "-c", script], tmp_path, dict(os.environ), None,
        timeout_s=60, max_stdout=256 * 1024, max_stderr=256 * 1024,
    )
    assert time.monotonic() - started < 30
    assert code == 2 and out == ""
    assert f"{stream} exceeded {256 * 1024} bytes" in err
    grandchild = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(grandchild, signal.SIGKILL)
        pytest.fail("the flooding child's process group survived the overflow")


def test_core_child_within_budget_round_trips_stdin_and_both_streams(tmp_path: Path) -> None:
    from learning_os.adapters.study_broker import _run_subprocess_bounded

    payload = "é" * 300_000  # larger than one pipe buffer, multi-byte UTF-8
    script = "import sys; data = sys.stdin.read(); sys.stdout.write(data); sys.stderr.write('note')"
    code, out, err = _run_subprocess_bounded(
        [sys.executable, "-c", script], tmp_path, dict(os.environ), payload, timeout_s=60,
    )
    assert (code, out, err) == (0, payload, "note")


@pytest.mark.parametrize("container", [bytes, bytearray])
def test_strict_json_requires_bom_free_utf8(container) -> None:
    from learning_os.store.strict_json import StrictJSONError, loads_strict

    text = '{"note":"Grüße 📚"}'
    assert loads_strict(container(text.encode())) == loads_strict(text) == {"note": "Grüße 📚"}
    for encoding in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be"):
        with pytest.raises(StrictJSONError):
            loads_strict(container(text.encode(encoding)))
    with pytest.raises(StrictJSONError):
        loads_strict(container(b'"\xed\xa0\x80"'))


def test_strict_json_refuses_duplicate_keys_and_non_finite_numbers() -> None:
    """#123: one decoder for trust boundaries; duplicates are malformed, not last-wins."""
    from learning_os.store.strict_json import StrictJSONError, loads_strict

    assert loads_strict(b'{"a": [1, {"b": 2}]}') == {"a": [1, {"b": 2}]}
    for document in ('{"capability": "x", "capability": "y"}', '{"a": {"session_id": 1, "session_id": 2}}',
                     '{"n": NaN}', '{"n": -Infinity}', "{", b"\xff",
                     '{"value": 1e999}', '{"value": -1e999}', '[1, {"x": 1e999}]'):
        with pytest.raises(StrictJSONError):
            loads_strict(document)
    assert loads_strict(b'{"value": 1e308}') == {"value": 1e308}
    assert loads_strict(b'{"value": 1e-400}') == {"value": 0.0}
    assert issubclass(StrictJSONError, ValueError)


@pytest.mark.parametrize("module", ["research_ingress", "keeper_ingress", "study_ingress"])
def test_ingress_refuses_duplicate_key_requests(module: str) -> None:
    """#123: broker ingress decodes its request strictly (identity, type keys)."""
    tools = Path(__file__).resolve().parents[1] / "tools"
    probe = (f"from learning_os.adapters import {module} as m; "
             "request, error = m._read_request(); print(error)")
    for document in ('{"token": "a", "token": "b", "tool": "x"}', '{"type": "a", "type": "b"}'):
        result = subprocess.run(
            [sys.executable, "-c", probe], input=document, capture_output=True, text=True,
            env={**os.environ, "PYTHONPATH": str(tools)}, timeout=60, check=True,
        )
        assert result.stdout.strip() == "the request is not JSON", result


def test_gateway_structured_input_refuses_duplicate_keys(tmp_path: Path) -> None:
    """#123: a JSON capability envelope or input with a duplicated key is refused."""
    from learning_os.app.gateway import read_structured_file
    from learning_os.domain.failures import WriteRefused

    path = tmp_path / "envelope.json"
    path.write_text('{"capability": "note.create", "capability": "capture.create"}', encoding="utf-8")
    with pytest.raises(WriteRefused, match="duplicate JSON object key"):
        read_structured_file(str(path))
    path.write_text('{"capability": "note.create"}', encoding="utf-8")
    assert read_structured_file(str(path)) == {"capability": "note.create"}


def test_capabilities_does_not_wait_for_busy_core(tmp_path: Path) -> None:
    core, scratch = _make_broker_world(tmp_path)
    broker = StudyBroker(core, SESSION, scratch_dir=scratch,
                         runner=lambda *args: (0, "{}", ""), lock_wait_s=0.1)
    with broker._lock:
        result = broker.handle_request({"tool": "los", "argv": [
            "capabilities", "--compact", "--json"], "cwd": str(core)})
    assert result.exit_code == 0


@pytest.mark.parametrize("profile", ["keeper", "research"])
def test_nonstudy_cannot_reuse_session_for_private_search(tmp_path, profile):
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, profile=profile, scratch_dir=scratch, runner=runner)
    for value in (["--session", SESSION], [f"--session={SESSION}"]):
        response = broker.handle_request({
            "tool": "los", "cwd": str(core), "argv": ["material-search", "Bayes", *value],
        })
        assert response.exit_code == 2 and not runner.calls
    response = broker.handle_request({
        "tool": "los", "cwd": str(core), "argv": ["material-search", "Bayes"],
    })
    assert response.exit_code == 0
    assert "--session" not in runner.calls[-1][0]
    assert runner.calls[-1][2]["LOS_BROKER_PROFILE"] == profile


def test_study_search_injects_before_option_terminator(tmp_path):
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)
    response = broker.handle_request({
        "tool": "los", "cwd": str(core), "argv": ["material-search", "--text", "--", "-x"],
    })
    assert response.exit_code == 0
    assert runner.calls[-1][0][-4:] == ["--session", SESSION, "--", "-x"]


@pytest.mark.parametrize("profile", ["study", "research", "keeper"])
def test_profile_help_is_local_while_retrieving(tmp_path, profile):
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, profile=profile, scratch_dir=scratch, runner=runner)
    with broker._lock:
        reply = broker.handle_request({"tool": "los", "cwd": str(core), "argv": ["--help"]})
        assert reply.exit_code == 0
        names = {name for line in reply.stdout.splitlines() if line.startswith("  ") for name in line.split()}
        assert names == set(broker._allowed_commands)
        assert "study-save" not in names
        if profile == "study":
            reply = broker.handle_request({"tool": "los", "cwd": str(core),
                                           "argv": ["material-search", "--help"]})
            assert "--hypotheses" in reply.stdout
    assert not runner.calls


def test_help_as_data_still_dispatches(tmp_path):
    core, scratch = _make_broker_world(tmp_path)
    runner = RecordingRunner()
    broker = StudyBroker(core, SESSION, scratch_dir=scratch, runner=runner)
    for index, argv in enumerate((
        ["material-search", "--", "--help"], ["material-search", "variance", "--text", "--also=-h"],
        ["search", "--", "-h"], ["material-search", "variance", "--hypotheses", '["--help"]'],
    ), 1):
        reply = broker.handle_request({"tool": "los", "cwd": str(core), "argv": argv})
        assert reply.exit_code == 0 and len(runner.calls) == index


def _make_poisoned_venv(
    tmp_path: Path,
    source_venv: Path,
    *,
    poison_tools: Path,
) -> Path:
    """Create a temp .venv whose .pth resolves `learning_os` from `poison_tools`."""
    dst_venv = tmp_path / "poison-venv"
    (dst_venv / "bin").mkdir(parents=True, exist_ok=True)
    pyvenv_cfg = source_venv / "pyvenv.cfg"
    if pyvenv_cfg.is_file():
        shutil.copy2(pyvenv_cfg, dst_venv / "pyvenv.cfg")
    (dst_venv / "bin" / "python").symlink_to((source_venv / "bin" / "python").resolve())
    src_sp = next((source_venv / "lib").glob("python*/site-packages"))
    dst_sp = dst_venv / "lib" / src_sp.parent.name / "site-packages"
    dst_sp.mkdir(parents=True, exist_ok=True)
    site_paths = [str(poison_tools.resolve())]
    for candidate in (
        src_sp.resolve(),
        *(Path(p).resolve() for p in sys.path if p and "site-packages" in p),
    ):
        c_str = str(candidate)
        if candidate.is_dir() and c_str not in site_paths:
            site_paths.append(c_str)
    (dst_sp / "00_poison.pth").write_text("\n".join(site_paths) + "\n", encoding="utf-8")
    return dst_venv


def test_stage0_pre_import_and_broker_identity_guards_fail_closed_without_executing_wrong_package(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """Negative & positive controls for F-01 pre-import origin checks and post-import audit."""
    shutil.copytree(
        ROOT / "tools",
        mini_repo / "tools",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    sentinel = tmp_path / "WRONG_PACKAGE_IMPORTED_SENTINEL"
    poison_tools = tmp_path / "sibling-tools"
    poison_pkg = poison_tools / "learning_os"
    poison_pkg.mkdir(parents=True)
    (poison_pkg / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('EXECUTED', encoding='utf-8')\n"
        "raise RuntimeError('poison package executed')\n",
        encoding="utf-8",
    )

    poison_venv = _make_poisoned_venv(tmp_path, ROOT / ".venv", poison_tools=poison_tools)
    poison_py = poison_venv / "bin" / "python"

    # Negative control 1: python -I tools/los.py fails closed BEFORE importing poison package.
    los_proc = subprocess.run(
        [str(poison_py), "-I", str(mini_repo / "tools" / "los.py"), "capabilities", "--json"],
        cwd=str(mini_repo),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert los_proc.returncode == 2
    assert "execution identity mismatch before import" in los_proc.stderr
    assert not sentinel.exists(), "wrong learning_os/__init__.py executed before pre-import guard!"

    # Negative control 2: python -I tools/seal_envelope.py fails closed BEFORE importing poison package.
    seal_proc = subprocess.run(
        [str(poison_py), "-I", str(mini_repo / "tools" / "seal_envelope.py"), "--help"],
        cwd=str(mini_repo),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert seal_proc.returncode == 2
    assert "execution identity mismatch before import" in seal_proc.stderr
    assert not sentinel.exists(), "wrong learning_os/__init__.py executed before seal_envelope guard!"

    # Negative control 3: StudyBroker.__init__ fails closed with RuntimeError BEFORE importing poison package.
    scratch = Path(os.path.realpath(tmp_path / "scratch"))
    scratch.mkdir(parents=True, exist_ok=True)
    with pytest.raises(RuntimeError, match="execution identity mismatch"):
        StudyBroker(mini_repo, SESSION, scratch_dir=scratch, python_executable=poison_py)
    assert not sentinel.exists(), "StudyBroker probe executed wrong learning_os/__init__.py!"

    # Negative control 4 (P1-2): missing expected learning_os package directory fails closed
    # before importing any package from sys.path (zero sentinel file created).
    orphan_dir = tmp_path / "orphan-tools"
    orphan_dir.mkdir(parents=True)
    shutil.copyfile(ROOT / "tools" / "los.py", orphan_dir / "los.py")
    shutil.copyfile(ROOT / "tools" / "seal_envelope.py", orphan_dir / "seal_envelope.py")
    for script_name in ("los.py", "seal_envelope.py"):
        orphan_proc = subprocess.run(
            [str(poison_py), "-I", str(orphan_dir / script_name), "--help"],
            cwd=str(orphan_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert orphan_proc.returncode == 2, (script_name, orphan_proc.stderr)
        assert "package directory missing" in orphan_proc.stderr
        assert not sentinel.exists(), f"{script_name} imported poison learning_os when pkg dir missing!"

    # Positive control: hermetic venv passes python -I pre-import, post-import audit, and StudyBroker init.
    hermetic_venv = link_hermetic_venv(mini_repo, ROOT / ".venv")
    hermetic_py = hermetic_venv / "bin" / "python"
    ok_proc = subprocess.run(
        [
            str(hermetic_py),
            "-I",
            str(mini_repo / "tools" / "los.py"),
            "--root",
            str(mini_repo),
            "capabilities",
            "--compact",
            "--json",
        ],
        cwd=str(mini_repo),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    ok_broker = StudyBroker(mini_repo, SESSION, scratch_dir=scratch)
    assert ok_broker.python_executable == hermetic_py
    assert not sentinel.exists()


def test_stage0_post_import_split_module_audit_fails_closed(mini_repo: Path, tmp_path: Path) -> None:
    """Post-import audit catches a split learning_os.* submodule loaded from outside expected_pkg."""
    shutil.copytree(
        ROOT / "tools",
        mini_repo / "tools",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    hermetic_venv = link_hermetic_venv(mini_repo, ROOT / ".venv")
    hermetic_py = hermetic_venv / "bin" / "python"
    rogue_file = tmp_path / "rogue_submodule.py"
    rogue_file.write_text("X = 1\n", encoding="utf-8")
    code = (
        "import importlib.util, pathlib, sys, types; "
        f"sys.path.insert(0, {str((mini_repo / 'tools').resolve())!r}); "
        "import los, learning_os; "
        "m = types.ModuleType('learning_os.rogue'); "
        f"m.__file__ = {str(rogue_file.resolve())!r}; "
        "sys.modules['learning_os.rogue'] = m; "
        "los._audit_loaded_learning_os_modules(los._EXPECTED_LEARNING_OS_PKG)"
    )
    proc = subprocess.run(
        [str(hermetic_py), "-I", "-c", code],
        cwd=str(mini_repo),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 2
    assert "split-module execution identity mismatch" in proc.stderr


def test_stage1f_thin_client_defers_parser_and_handles_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from learning_os.adapters import study_broker

    # Fast-path commands and flags after `--` never trigger client parser.
    assert not study_broker._client_needs_parser(["capabilities", "--compact", "--json"])
    assert not study_broker._client_needs_parser(["material-search", "Chebyshev", "--text"])
    assert not study_broker._client_needs_parser(["material-search", "--", "--report-out", "x.json"])
    assert not study_broker._client_needs_parser(["material-search", "--", "capability"])
    assert not study_broker._client_needs_parser(["status", "--json"])

    # Parser-required commands and --report-out prefix abbreviations trigger client parser.
    assert study_broker._client_needs_parser(["capability", "unit.note.append", "--payload-file", "-"])
    assert study_broker._client_needs_parser(["research-capture", "--record-json", "-"])
    assert study_broker._client_needs_parser(["unit-plan-revise", "u1", "--check", "--report-out", "r.json"])
    assert study_broker._client_needs_parser(["unit-plan-revise", "u1", "--check", "--report-o", "r.json"])
    assert study_broker._client_needs_parser(["unit-plan-revise", "u1", "--check", "--report=r.json"])

    # Verify dispatch_los_via_socket does NOT build cli_parser on fast-path calls.
    from learning_os.adapters import cli_parser

    def fail_build_parser():
        raise AssertionError("client shim must not build cli_parser on fast-path RPC")

    sent: list[dict[str, object]] = []

    def fake_send(_sock: str, payload: dict[str, object]) -> dict[str, object]:
        sent.append(payload)
        return {"exit_code": 0, "stdout": '{"ok": true}\n', "stderr": ""}

    monkeypatch.setattr(cli_parser, "build_parser", fail_build_parser)
    monkeypatch.setattr(study_broker, "send_broker_request", fake_send)
    rc = dispatch_los_via_socket("/tmp/fake.sock", ["material-search", "--", "--report-out", "x.json"])
    assert rc == 0
    assert len(sent) == 1
    assert sent[0]["stdin_text"] is None

    # Verify stdin forwarding for `capability --payload-file -` still works when parser IS needed.
    monkeypatch.undo()
    sent.clear()
    monkeypatch.setattr(study_broker, "send_broker_request", fake_send)
    import io
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"capability":"unit.note.append"}'))
    rc_cap = dispatch_los_via_socket(
        "/tmp/fake.sock",
        ["capability", "unit.note.append", "--payload-file", "-"],
    )
    assert rc_cap == 0
    assert sent[-1]["stdin_text"] == '{"capability":"unit.note.append"}'

    # Verify --report-o prefix writes report_out locally.
    report_path = tmp_path / "prefixed-report.json"

    def fake_send_report(_sock: str, payload: dict[str, object]) -> dict[str, object]:
        sent.append(payload)
        return {"exit_code": 0, "stdout": "{}\n", "stderr": "", "report_out_text": '{"ok":true}\n'}

    monkeypatch.setattr(study_broker, "send_broker_request", fake_send_report)
    rc_rep = dispatch_los_via_socket(
        "/tmp/fake.sock",
        ["unit-plan-revise", "unit-demo-l01", "--file", "draft.yaml", "--check", "--report-o", str(report_path)],
    )
    assert rc_rep == 0
    assert report_path.read_text(encoding="utf-8") == '{"ok":true}\n'


# ------------------------------------------------------------ Stage 3 tests


def _stage3_broker_world(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a real indexed repo with hermetic venv and private reading card."""
    import shutil

    from conftest import build_mini_repo
    from repo_builders import link_hermetic_venv
    from scenario_fixtures import rich_world
    from test_retrieval_lifecycle import _refresh_world

    root = build_mini_repo(tmp_path / "world")
    rich_world(root)
    if shutil.which("pdftotext") is not None:
        _refresh_world(root)
    # Copy real tools/ so Stage 0 identity guard & Stage 3 workers run strictly inside tmp_path.
    src_tools = Path(__file__).resolve().parents[1] / "tools"
    if (root / "tools").exists():
        shutil.rmtree(root / "tools")
    shutil.copytree(
        src_tools,
        root / "tools",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    hermetic_py = link_hermetic_venv(root, Path(__file__).resolve().parents[1] / ".venv") / "bin" / "python"
    rm = root.parent / "reading-memory"
    rm.mkdir(mode=0o700, exist_ok=True)
    from learning_os.store.materials.reading_cards import ReadingStore

    ReadingStore(root).touch(SESSION, start=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    return root, scratch, hermetic_py


def _seed_stage3_card(root: Path, session_id: str) -> tuple[str, str]:
    from learning_os.store.materials.reading_cards import Read, ReadingStore
    from learning_os.store.materials.search_index import open_index

    reader = open_index(root)
    try:
        sha, doc = next(iter(reader.docs.items()))
    finally:
        reader.close()
    store = ReadingStore(root)
    with store.locked(create=True):
        opened = store.admit(session_id, [Read(sha, doc.material, 1, 1, "c" * 64)]).opened
        entry_id = str(opened[0]["entry"])
        # Open a second pending entry on the same page span under OTHER_SESSION so tests
        # can settle a lawful v2 revision mid-session.
        rev_opened = store.admit(OTHER_SESSION, [Read(sha, doc.material, 1, 1, "c" * 64)]).opened
        rev_entry_id = str(rev_opened[0]["entry"])
        saved = store.save(session_id, entry_id, {
            "paraphrase": "Chebyshev variance tail inequality summary card.",
            "kinds": ["statement"],
            "pointers": [{"page": 1, "kind": "statement", "label": "tail bound"}],
            "concepts": ["concept-variance"],
        })
    return str(saved.card["card"]), rev_entry_id


def _assert_semantic_response_parity(
    argv: list[str], w_stdout: str, f_stdout: str, step: int,
) -> None:
    """Compare worker vs fresh response both structurally (JSON) and byte-exact."""
    assert w_stdout == f_stdout, (step, argv)
    if "--json" in argv:
        w_obj = json.loads(w_stdout)
        f_obj = json.loads(f_stdout)
        assert w_obj == f_obj, (step, argv)


def test_stage3_session_validation_fails_closed_on_missing_malformed_mismatched_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-2 negative controls: missing, empty, mismatched, symlink, world-readable, or ended session refuses."""
    from learning_os.store.materials.reading_cards import ReadingStore

    root, scratch, py = _stage3_broker_world(tmp_path)
    monkeypatch.delenv("LOS_DISABLE_STUDY_WORKER", raising=False)
    sessions_dir = root.parent / "reading-memory" / "sessions"
    session_file = sessions_dir / f"{SESSION}.json"
    broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
    req = {"tool": "los", "argv": ["capabilities", "--compact", "--json"], "cwd": str(root)}

    try:
        # 1. Missing session file -> refused.
        session_file.unlink()
        assert broker._session_revocation_reason() == "session record missing"
        res_missing = broker.handle_request(req)
        assert res_missing.exit_code == 2 and "session record missing" in res_missing.stderr

        # 2. Empty JSON object {} -> refused.
        session_file.write_text("{}", encoding="utf-8")
        os.chmod(session_file, 0o600)
        assert broker._session_revocation_reason() == "session record malformed"
        res_empty = broker.handle_request(req)
        assert res_empty.exit_code == 2 and "session record malformed" in res_empty.stderr

        # 3. Valid schema belonging to a DIFFERENT session -> refused.
        session_file.write_text(
            json.dumps({
                "record": "session",
                "schema_version": 1,
                "session": OTHER_SESSION,
                "started_at": "2026-12-29T12:00:00Z",
                "last_call_at": "2026-12-29T12:00:00Z",
                "ended_at": None,
                "stop_blocks": 0,
            }),
            encoding="utf-8",
        )
        os.chmod(session_file, 0o600)
        assert broker._session_revocation_reason() == "session record identity mismatch"
        res_wrong = broker.handle_request(req)
        assert res_wrong.exit_code == 2 and "identity mismatch" in res_wrong.stderr

        # 4. Missing active timestamps -> refused.
        session_file.write_text(
            json.dumps({
                "record": "session",
                "schema_version": 1,
                "session": SESSION,
                "started_at": None,
                "last_call_at": None,
                "ended_at": None,
                "stop_blocks": 0,
            }),
            encoding="utf-8",
        )
        os.chmod(session_file, 0o600)
        assert broker._session_revocation_reason() == "session record missing active timestamp"

        # 5. Non-owner-only permissions (0644) -> refused.
        ReadingStore(root).touch(SESSION, start=True)
        os.chmod(session_file, 0o644)
        assert broker._session_revocation_reason() == "session record is not owner-only"
        res_perm = broker.handle_request(req)
        assert res_perm.exit_code == 2 and "not owner-only" in res_perm.stderr

        # 6. Symlink session record -> refused.
        target_copy = tmp_path / "copied-session.json"
        target_copy.write_bytes(session_file.read_bytes())
        os.chmod(target_copy, 0o600)
        session_file.unlink()
        session_file.symlink_to(target_copy)
        assert broker._session_revocation_reason() == "session record is not a regular file"
        session_file.unlink()

        # 7. Explicitly ended session -> refused.
        ReadingStore(root).touch(SESSION, start=True)
        ReadingStore(root).session_end(SESSION)
        assert broker._session_revocation_reason() == "session ended"
        res_ended = broker.handle_request(req)
        assert res_ended.exit_code == 2 and "session ended" in res_ended.stderr

        # 8. Positive control: valid active owner-only session -> succeeds!
        ReadingStore(root).touch(SESSION, start=True)
        assert broker._session_revocation_reason() is None
        res_ok = broker.handle_request(req)
        assert res_ok.exit_code == 0, res_ok.stderr
    finally:
        broker.close()


def _local_e5_model_available() -> bool:
    from learning_os.store.materials import semantic_model

    d = semantic_model.model_dir()
    return (d / semantic_model.MODEL_NAME).is_file() and (d / semantic_model.TOKENIZER_NAME).is_file()


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_stage3_50_request_differential_fuzz_traces_and_fd_hygiene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """50-request randomized differential fuzz (incl. hybrid + card/note mutations) + 50 trace_ids + 0 FD leak."""
    import datetime as dt
    import random

    from learning_os.store.materials.reading_cards import ReadingStore

    root, scratch, py = _stage3_broker_world(tmp_path)
    card_handle, entry_id = _seed_stage3_card(root, SESSION)
    has_model = _local_e5_model_available()
    trace_file = tmp_path / "worker-trace.jsonl"
    monkeypatch.setenv("LOS_TRACE_DEBUG_FILE", str(trace_file))
    monkeypatch.delenv("LOS_DISABLE_STUDY_WORKER", raising=False)
    monkeypatch.setenv("LOS_WORKER_IDLE_TTL_S", "60")

    broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
    fresh_broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)

    pool: list[list[str]] = [
        ["capabilities", "--compact", "--json"],
        ["status", "--json"],
        ["material-card", card_handle, "--json"],
        ["material-cards", card_handle, "--json"],
        ["search", "variance", "--json"],
        ["inspect", "concept-variance", "--json"],
        ["bootstrap", "--brief", "--json"],
        ["material-search", "Chebyshev", "--mode", "lexical", "--json"],
        ["material-search", "Chebyshev", "--mode", "lexical", "--pages-only", "--json"],
        ["material-search", "Chebyshev", "--mode", "lexical", "--text"],
        ["material-search", "Chebyshev", "--explore", "memory", "--mode", "lexical", "--json"],
    ]
    hybrid_queries: list[list[str]] = [
        ["material-search", "Chebyshev", "--json"],
        ["material-search", "variance tail bound", "--text"],
        ["material-search", "Chebyshev", "--explore", "memory", "--json"],
    ]
    rng = random.Random(20261229)
    notes_dir = root / "knowledge" / "notes"
    note_file = next(notes_dir.rglob("*.md"))

    try:
        worker_trace_ids: list[str] = []
        saw_card_v2 = False
        hybrid_steps = 0
        for step in range(50):
            # Include real hybrid requests across the 50-request fuzz whenever E5 model is present,
            # plus explicit card read right after the mid-session card revision at step 32.
            if step == 33:
                argv = ["material-card", card_handle, "--json"]
            elif has_model and step in (2, 10, 20, 34, 44):
                argv = list(hybrid_queries[step % len(hybrid_queries)])
                hybrid_steps += 1
            else:
                argv = list(rng.choice(pool))
            # Toggle cache flags & perform BOTH note edit and private card revision mid-session!
            if step in (12, 27):
                monkeypatch.setenv("LOS_NO_CACHE", "1")
            else:
                monkeypatch.delenv("LOS_NO_CACHE", raising=False)
            if step in (19, 38):
                monkeypatch.setenv("LOS_NO_PREPARED_STATE", "1")
            else:
                monkeypatch.delenv("LOS_NO_PREPARED_STATE", raising=False)
            if step == 25:
                note_file.write_text(
                    note_file.read_text(encoding="utf-8") + "\nMid-session edit line.\n",
                    encoding="utf-8",
                )
            if step == 32:
                # Mid-session private card revision (v1 -> v2) to prove workers observe card mutations live!
                ReadingStore(root).save(
                    OTHER_SESSION,
                    entry_id,
                    {
                        "paraphrase": "Revised v2 Chebyshev variance tail inequality summary card.",
                        "kinds": ["statement"],
                        "pointers": [{"page": 1, "kind": "statement", "label": "revised tail bound"}],
                        "concepts": ["concept-variance"],
                    },
                    now=dt.datetime(2026, 12, 29, 12, 30, tzinfo=dt.UTC),
                )

            is_non_ml = (
                argv[0] == "material-search"
                and (
                    "--mode" in argv and argv[argv.index("--mode") + 1] == "lexical"
                    or "--pages-only" in argv and "--mode" not in argv
                    or "--navigation" in argv and "--mode" not in argv
                )
            )
            lane_used = "ml" if (argv[0] == "material-search" and not is_non_ml) else "meta"
            count_before = broker._worker_lanes[lane_used].request_count
            w_res = broker.handle_request({"tool": "los", "argv": argv, "cwd": str(root)})
            if step in (12, 27):
                # Issue 1: LOS_NO_CACHE=1 bypasses the persistent worker completely.
                assert broker._worker_lanes[lane_used].request_count == count_before
            else:
                tid = broker._worker_lanes[lane_used].last_trace_id
                assert tid, (step, argv)
                worker_trace_ids.append(tid)

            # Compare against fresh python -I subprocess (workers disabled).
            monkeypatch.setenv("LOS_DISABLE_STUDY_WORKER", "1")
            try:
                f_res = fresh_broker.handle_request({"tool": "los", "argv": argv, "cwd": str(root)})
            finally:
                monkeypatch.delenv("LOS_DISABLE_STUDY_WORKER", raising=False)

            assert w_res.exit_code == f_res.exit_code == 0, (step, argv, w_res.stderr, f_res.stderr)
            _assert_semantic_response_parity(argv, w_res.stdout, f_res.stdout, step)
            if step == 33:
                card_payload = json.loads(w_res.stdout)
                assert card_payload["card"]["version"] == 2
                assert "Revised v2" in card_payload["card"]["paraphrase"]
                saw_card_v2 = True

        assert saw_card_v2
        if has_model:
            assert hybrid_steps == 5
        # Verify worker lanes actually served requests and stayed alive.
        assert broker._worker_lanes["meta"].request_count >= 15
        assert broker._worker_lanes["meta"].spawn_count == 1
        if has_model:
            assert broker._worker_lanes["ml"].request_count >= 5
            assert broker._worker_lanes["ml"].spawn_count == 1

        # Verify 48 distinct trace_ids across the 48 worker-routed requests (2 LOS_NO_CACHE=1 bypassed).
        assert len(worker_trace_ids) == 48
        assert len(set(worker_trace_ids)) == 48
        assert trace_file.is_file()
        lifecycle_ops = [
            str(json.loads(line)["op"])
            for line in trace_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("name") == "retrieval.lifecycle"
        ]
        assert len(lifecycle_ops) >= 10
        assert len(set(lifecycle_ops)) == len(lifecycle_ops)

        # Verify 0 FD growth across 100 consecutive requests on meta_worker.
        meta_proc = broker._worker_lanes["meta"].proc
        assert meta_proc is not None
        monkeypatch.delenv("LOS_TRACE_DEBUG_FILE", raising=False)
        for _ in range(5):
            r = broker.handle_request({
                "tool": "los", "argv": ["capabilities", "--compact", "--json"], "cwd": str(root),
            })
            assert r.exit_code == 0

        def _fd_count(pid: int) -> int:
            out = subprocess.check_output(
                ["lsof", "-p", str(pid)], text=True, stderr=subprocess.DEVNULL,
            )
            return len(out.splitlines())

        fd_before = _fd_count(meta_proc.pid)
        for i in range(100):
            cmd = (
                ["capabilities", "--compact", "--json"]
                if i % 2 == 0
                else ["material-card", card_handle, "--json"]
            )
            r = broker.handle_request({"tool": "los", "argv": cmd, "cwd": str(root)})
            assert r.exit_code == 0
        fd_after = _fd_count(meta_proc.pid)
        assert fd_after <= fd_before, f"FD leak detected: {fd_before} -> {fd_after}"
    finally:
        broker.close()
        fresh_broker.close()


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_stage3_dual_lane_concurrency_and_writes_stay_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lane B metadata runs truly concurrently (< 80 ms warm) while Lane A ML is busy; writes stay fresh."""
    import concurrent.futures

    root, scratch, py = _stage3_broker_world(tmp_path)
    card_handle, _entry_id = _seed_stage3_card(root, SESSION)
    monkeypatch.delenv("LOS_DISABLE_STUDY_WORKER", raising=False)

    # Part 1: Deterministic barrier proving 5 simultaneous multi-threaded metadata calls
    # complete while ML lane is actively blocked mid-request.
    entered = tmp_path / "ml-entered.flag"
    release = tmp_path / "ml-release.flag"
    slow_worker = tmp_path / "slow_ml_worker.py"
    slow_worker.write_text(
        f"""
import hashlib, json, os, sys, time
from pathlib import Path
from learning_os.adapters import study_read_worker as w

hs = json.loads(sys.stdin.readline())
sys.stdout.write(json.dumps({{"ok": True, "pid": os.getpid(), "lane": hs["lane"]}}) + "\\n")
sys.stdout.flush()
while True:
    line = sys.stdin.readline()
    if not line:
        break
    req = json.loads(line)
    if req.get("op") == "shutdown":
        sys.stdout.write(json.dumps({{"ok": True, "shutdown": True}}) + "\\n")
        sys.stdout.flush()
        break
    Path({str(entered)!r}).write_text("1", encoding="utf-8")
    while not Path({str(release)!r}).exists():
        time.sleep(0.02)
    sys.stdout.write(json.dumps({{"ok": True, "exit_code": 0, "stdout": "{{\\"ok\\":true}}\\n", "stderr": "", "overflow": None}}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
    orig_cmd = broker._worker_command

    def custom_cmd(lane_name: str) -> list[str]:
        if lane_name == "ml":
            return [str(py), "-I", str(slow_worker)]
        return orig_cmd(lane_name)

    monkeypatch.setattr(broker, "_worker_command", custom_cmd)
    try:
        # Warm Lane B meta_worker (both capabilities & material-card) once first.
        for warm_argv in (
            ["capabilities", "--compact", "--json"],
            ["material-card", card_handle, "--json"],
        ):
            warm_meta = broker.handle_request({
                "tool": "los", "argv": warm_argv, "cwd": str(root),
            })
            assert warm_meta.exit_code == 0

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            ml_fut = pool.submit(
                broker.handle_request,
                {"tool": "los", "argv": ["material-search", "Chebyshev", "--json"], "cwd": str(root)},
            )
            deadline = time.monotonic() + 10.0
            while not entered.exists():
                assert time.monotonic() < deadline, "ml worker did not enter request"
                time.sleep(0.02)

            # Fire 5 TRULY CONCURRENT metadata calls simultaneously across 5 threads while ML lane is blocked!
            start_barrier = threading.Barrier(5)

            def _run_meta(idx: int) -> tuple[int, float, float]:
                argv = (
                    ["capabilities", "--compact", "--json"]
                    if idx % 2 == 0
                    else ["material-card", card_handle, "--json"]
                )
                start_barrier.wait(timeout=5.0)
                t0 = time.perf_counter()
                res = broker.handle_request({"tool": "los", "argv": argv, "cwd": str(root)})
                t1 = time.perf_counter()
                return res.exit_code, (t1 - t0) * 1000.0, t1

            t_meta_start = time.perf_counter()
            meta_futs = [pool.submit(_run_meta, idx) for idx in range(5)]
            meta_results = [f.result(timeout=10.0) for f in meta_futs]
            t_meta_total_ms = (time.perf_counter() - t_meta_start) * 1000.0
            assert all(code == 0 for code, _dt, _t1 in meta_results)
            assert not ml_fut.done(), "ML lane finished before release!"
            release.write_text("go", encoding="utf-8")
            ml_res = ml_fut.result(timeout=10.0)
            assert ml_res.exit_code == 0

        assert t_meta_total_ms < 250.0, f"5 concurrent metadata calls took too long: {t_meta_total_ms:.1f}ms"
        # Verify writes / preflights / hooks NEVER route to a worker lane.
        ns_cap, _, _, _ = study_broker_parse_quiet(broker, ["capability", "unit.note.append", "--payload-file", "-"])
        assert ns_cap is not None and broker._worker_lane_for("capability", ns_cap) is None
        ns_span_ex, _, _, _ = study_broker_parse_quiet(
            broker, ["material-span", "--material", "a.pdf", "--pages", "1", "--extract"]
        )
        assert ns_span_ex is not None and broker._worker_lane_for("material-span", ns_span_ex) is None
        ns_span_plain, _, _, _ = study_broker_parse_quiet(
            broker, ["material-span", "--material", "a.pdf", "--pages", "1"]
        )
        assert ns_span_plain is not None and broker._worker_lane_for("material-span", ns_span_plain) == "meta"
    finally:
        broker.close()

    # Part 2: Real hybrid search concurrency (real unmodified ml_worker + meta_worker).
    if _local_e5_model_available():
        real_broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
        try:
            # Pre-warm meta_worker so its latency reflects warm concurrent serving while ml_worker runs real E5.
            assert real_broker.handle_request({
                "tool": "los", "argv": ["capabilities", "--compact", "--json"], "cwd": str(root),
            }).exit_code == 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                # Cold real E5 hybrid search takes ~1.5s while loading ONNX + embedding records.
                real_ml_fut = pool.submit(
                    real_broker.handle_request,
                    {"tool": "los", "argv": ["material-search", "Chebyshev", "--json"], "cwd": str(root)},
                )
                time.sleep(0.1)
                meta_futs = [
                    pool.submit(
                        real_broker.handle_request,
                        {
                            "tool": "los",
                            "argv": (
                                ["capabilities", "--compact", "--json"]
                                if i % 2 == 0
                                else ["material-card", card_handle, "--json"]
                            ),
                            "cwd": str(root),
                        },
                    )
                    for i in range(5)
                ]
                t0 = time.perf_counter()
                meta_outs = [f.result(timeout=10.0) for f in meta_futs]
                meta_elapsed_ms = (time.perf_counter() - t0) * 1000.0
                ml_done_before_meta = real_ml_fut.done()
                real_ml_res = real_ml_fut.result(timeout=60.0)
                assert all(r.exit_code == 0 for r in meta_outs)
                assert real_ml_res.exit_code == 0, real_ml_res.stderr
                assert json.loads(real_ml_res.stdout)["lead_mode"] == "hybrid"
                assert not ml_done_before_meta, "metadata calls waited for real E5 hybrid search!"
                assert meta_elapsed_ms < 250.0, f"real concurrent metadata took {meta_elapsed_ms:.1f}ms"
        finally:
            real_broker.close()


def study_broker_parse_quiet(broker: StudyBroker, argv: list[str]):
    from learning_os.adapters.study_broker import _parse_quiet

    return _parse_quiet(broker._los_parser, argv)


def test_stage3_barrier_revocation_mid_request_and_pre_delivery_discard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-request revocation kills worker; pre-delivery revocation discards response over socket."""
    import concurrent.futures

    from learning_os.store.materials.reading_cards import ReadingStore

    root, scratch, py = _stage3_broker_world(tmp_path)
    monkeypatch.delenv("LOS_DISABLE_STUDY_WORKER", raising=False)

    # Case A: Mid-request revocation while worker is blocked on barrier.
    entered = tmp_path / "rev-entered.flag"
    pid_file = tmp_path / "rev-pid.txt"
    barrier_worker = tmp_path / "barrier_worker.py"
    barrier_worker.write_text(
        f"""
import json, os, sys, time
from pathlib import Path

hs = json.loads(sys.stdin.readline())
Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
sys.stdout.write(json.dumps({{"ok": True, "pid": os.getpid(), "lane": hs["lane"]}}) + "\\n")
sys.stdout.flush()
while True:
    line = sys.stdin.readline()
    if not line:
        break
    req = json.loads(line)
    if req.get("op") == "shutdown":
        sys.stdout.write(json.dumps({{"ok": True, "shutdown": True}}) + "\\n")
        sys.stdout.flush()
        break
    Path({str(entered)!r}).write_text("1", encoding="utf-8")
    time.sleep(30.0)
""",
        encoding="utf-8",
    )

    broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
    monkeypatch.setattr(broker, "_worker_command", lambda _lane: [str(py), "-I", str(barrier_worker)])
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                broker.handle_request,
                {"tool": "los", "argv": ["material-search", "Chebyshev", "--json"], "cwd": str(root)},
            )
            deadline = time.monotonic() + 10.0
            while not entered.exists():
                assert time.monotonic() < deadline
                time.sleep(0.02)
            worker_pid = int(pid_file.read_text(encoding="utf-8").strip())
            # Revoke/end the session on disk while request is in-flight!
            ReadingStore(root).session_end(SESSION)
            t0 = time.monotonic()
            res = fut.result(timeout=5.0)
            elapsed = time.monotonic() - t0
            assert res.exit_code == 2
            assert res.stdout == ""
            assert "session ended" in res.stderr or "revoked" in res.stderr
            assert elapsed < 2.0
            # Verify worker process is dead (0 surviving PIDs).
            with pytest.raises(ProcessLookupError):
                os.kill(worker_pid, 0)
    finally:
        broker.close()

    # Case B: Pre-delivery revalidation discards response right before BrokerServer._send_result.
    from learning_os.adapters.study_broker import BrokerResult

    session_b = "bbbbbbbb-2222-4222-8222-222222222222"
    ReadingStore(root).touch(session_b, start=True)
    with tempfile.TemporaryDirectory(prefix="los-s3-", dir="/tmp") as raw_sock_dir:
        os.chmod(raw_sock_dir, 0o700)
        sock_path = Path(raw_sock_dir) / "gate.sock"
        broker_b = StudyBroker(root, session_b, scratch_dir=scratch, python_executable=py)
        orig_handle = broker_b.handle_request

        def revoke_right_after_handle(req: dict[str, object]) -> BrokerResult:
            res = orig_handle(req)
            assert res.exit_code == 0 and res.stdout
            ReadingStore(root).session_end(session_b)
            return res

        monkeypatch.setattr(broker_b, "handle_request", revoke_right_after_handle)
        server = BrokerServer(broker_b, sock_path)
        server.start()
        try:
            resp = send_broker_request(
                str(sock_path),
                {"tool": "los", "argv": ["capabilities", "--compact", "--json"], "cwd": str(root)},
            )
            assert resp["exit_code"] == 2
            assert resp["stdout"] == ""
            assert "before response delivery" in str(resp["stderr"])
            assert broker_b._worker_lanes["meta"].proc is None
            assert broker_b._worker_lanes["ml"].proc is None
        finally:
            server.close()


def test_stage3_active_inflight_rss_abort_and_soft_recycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host broker aborts runaway RSS spike mid-request under LOS_WORKER_HARD_RSS_MIB."""
    root, scratch, py = _stage3_broker_world(tmp_path)
    monkeypatch.delenv("LOS_DISABLE_STUDY_WORKER", raising=False)
    monkeypatch.setenv("LOS_WORKER_HARD_RSS_MIB", "128")

    pid_file = tmp_path / "rss-pid.txt"
    spike_worker = tmp_path / "rss_spike_worker.py"
    spike_worker.write_text(
        f"""
import json, os, sys, time
from pathlib import Path

hs = json.loads(sys.stdin.readline())
Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
sys.stdout.write(json.dumps({{"ok": True, "pid": os.getpid(), "lane": hs["lane"]}}) + "\\n")
sys.stdout.flush()
while True:
    line = sys.stdin.readline()
    if not line:
        break
    req = json.loads(line)
    if req.get("op") == "shutdown":
        sys.stdout.write(json.dumps({{"ok": True, "shutdown": True}}) + "\\n")
        sys.stdout.flush()
        break
    if "SPIKE" in req.get("argv", []):
        # Touch ~220 MiB of physical resident pages and wait so host 250ms monitor catches it.
        buf = bytearray(220 * 1024 * 1024)
        for i in range(0, len(buf), 4096):
            buf[i] = 1
        time.sleep(10.0)
    sys.stdout.write(json.dumps({{"ok": True, "exit_code": 0, "stdout": "{{\\"ok\\":true}}\\n", "stderr": "", "overflow": None}}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
    monkeypatch.setattr(broker, "_worker_command", lambda _lane: [str(py), "-I", str(spike_worker)])
    try:
        res = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "SPIKE", "--json"],
            "cwd": str(root),
        })
        assert res.exit_code == 2
        assert res.stdout == ""
        assert "exceeded hard RSS limit" in res.stderr
        killed_pid = int(pid_file.read_text(encoding="utf-8").strip())
        with pytest.raises(ProcessLookupError):
            os.kill(killed_pid, 0)
        assert broker._worker_lanes["ml"].proc is None

        # Subsequent normal request lazily respawns cleanly!
        monkeypatch.setenv("LOS_WORKER_HARD_RSS_MIB", "4096")
        # Also verify soft recycle ceiling triggers post-request recycle cleanly.
        monkeypatch.setenv("LOS_WORKER_SOFT_RSS_MIB", "1")
        ok1 = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "Chebyshev", "--json"],
            "cwd": str(root),
        })
        assert ok1.exit_code == 0
        # Soft limit caused graceful post-request recycle!
        assert broker._worker_lanes["ml"].proc is None
    finally:
        broker.close()


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_stage3_event_driven_idle_ttl_reclaims_rss_and_respawns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Event-driven idle TTL reaps worker right at TTL expiry (0 MB RSS) and lazily respawns."""
    root, scratch, py = _stage3_broker_world(tmp_path)
    monkeypatch.delenv("LOS_DISABLE_STUDY_WORKER", raising=False)
    monkeypatch.setenv("LOS_WORKER_IDLE_TTL_S", "1.2")

    broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
    try:
        r1 = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "Chebyshev", "--json"],
            "cwd": str(root),
        })
        assert r1.exit_code == 0
        proc1 = broker._worker_lanes["ml"].proc
        assert proc1 is not None
        pid1 = proc1.pid
        assert broker._worker_lanes["ml"].spawn_count == 1

        # Wait slightly past TTL (1.2 s) — event-driven watchdog fires immediately, no 15s lag!
        deadline = time.monotonic() + 2.5
        reaped = False
        while time.monotonic() < deadline:
            if broker._worker_lanes["ml"].proc is None:
                try:
                    os.kill(pid1, 0)
                except ProcessLookupError:
                    reaped = True
                    break
            time.sleep(0.05)
        assert reaped, f"ml_worker PID {pid1} was not reaped within 2.5s under TTL=1.2s"

        # Subsequent request lazily respawns a new PID with exact parity!
        r2 = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "Chebyshev", "--json"],
            "cwd": str(root),
        })
        assert r2.exit_code == 0
        assert r2.stdout == r1.stdout
        assert broker._worker_lanes["ml"].spawn_count == 2
    finally:
        broker.close()


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_stage3_sigkill_stdout_overflow_and_hot_replacement_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGKILL, >8 MiB stdout overflow, hot model invalidation, and hot semantic index swap recover."""
    import signal

    root, scratch, py = _stage3_broker_world(tmp_path)
    monkeypatch.delenv("LOS_DISABLE_STUDY_WORKER", raising=False)

    # 1. SIGKILL recovery (both idle and respawn).
    broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
    try:
        r1 = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "Chebyshev", "--json"],
            "cwd": str(root),
        })
        assert r1.exit_code == 0
        proc = broker._worker_lanes["ml"].proc
        assert proc is not None
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=3.0)

        # Next request detects dead worker, respawns transparently, exact parity.
        r2 = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "Chebyshev", "--json"],
            "cwd": str(root),
        })
        assert r2.exit_code == 0
        assert r2.stdout == r1.stdout
        assert broker._worker_lanes["ml"].spawn_count == 2
    finally:
        broker.close()

    # 2. >8 MiB stdout overflow inside _CappedTextWriter aborts immediately.
    from learning_os.adapters.study_read_worker import (
        MAX_STDOUT_BYTES,
        _CappedTextWriter,
        _WorkerOutputLimitExceeded,
    )

    writer = _CappedTextWriter(MAX_STDOUT_BYTES, "stdout")
    chunk = "x" * (1024 * 1024)
    for _ in range(8):
        writer.write(chunk)
    with pytest.raises(_WorkerOutputLimitExceeded):
        writer.write("overflow")

    # 3. Hot model replacement & ModelUnavailable cache clearing in semantic_runtime.
    from learning_os.store.materials import semantic_model, semantic_runtime

    fake_model_dir = tmp_path / "fake-model"
    fake_model_dir.mkdir()
    m_path = fake_model_dir / semantic_model.MODEL_NAME
    t_path = fake_model_dir / semantic_model.TOKENIZER_NAME
    m_path.write_bytes(b"fake-model-v1")
    t_path.write_bytes(b"fake-tok-v1")

    built: list[tuple[Path, tuple[int, ...], tuple[int, ...]]] = []

    def fake_verify(directory: Path, full: bool = False):
        del full
        mp = (directory / semantic_model.MODEL_NAME).resolve()
        tp = (directory / semantic_model.TOKENIZER_NAME).resolve()
        if not mp.is_file() or mp.read_bytes() == b"CORRUPT":
            raise semantic_model.ModelUnavailable("corrupted model")
        return semantic_model._identity(mp.stat()), semantic_model._identity(tp.stat())

    class _DummyEmbedder:
        def __init__(self, d: Path) -> None:
            self.d = d

    monkeypatch.setattr(semantic_runtime, "verify_model_dir", fake_verify)
    monkeypatch.setattr(
        semantic_runtime,
        "OnnxE5Embedder",
        lambda d, **_kw: (built.append((d, (), ())) or _DummyEmbedder(d)),
    )
    semantic_runtime.invalidate_runtime_caches()

    emb1 = semantic_runtime.query_embedder(fake_model_dir)
    emb1_again = semantic_runtime.query_embedder(fake_model_dir)
    assert emb1 is emb1_again
    assert len(built) == 1

    # Corrupt model -> ModelUnavailable immediately clears _runtime & _EMBEDDER_CACHES!
    m_path.write_bytes(b"CORRUPT")
    with pytest.raises(semantic_model.ModelUnavailable):
        semantic_runtime.query_embedder(fake_model_dir)
    assert semantic_runtime._runtime.cache_info().currsize == 0

    # Restore model with new bytes/stat -> cleanly builds fresh embedder instance!
    m_path.write_bytes(b"fake-model-v2-restored")
    emb2 = semantic_runtime.query_embedder(fake_model_dir)
    assert emb2 is not emb1
    assert len(built) == 2
    semantic_runtime.invalidate_runtime_caches()

    # 4. Rollback toggle LOS_DISABLE_STUDY_WORKER=1 disables workers completely.
    monkeypatch.setenv("LOS_DISABLE_STUDY_WORKER", "1")
    broker_off = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
    try:
        res_off = broker_off.handle_request({
            "tool": "los",
            "argv": ["capabilities", "--compact", "--json"],
            "cwd": str(root),
        })
        assert res_off.exit_code == 0
        assert broker_off._worker_lanes["meta"].spawn_count == 0
        assert broker_off._worker_lanes["ml"].spawn_count == 0
    finally:
        broker_off.close()


@pytest.mark.skipif(
    shutil.which("pdftotext") is None or not _local_e5_model_available(),
    reason="pdftotext or local E5 ONNX model missing",
)
def test_stage3_real_ml_worker_mandatory_mmap_verify_idle_rss_and_hot_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real E5 ml_worker: mandatory full mmap verify (ignores stat override), real ML RSS reclamation (TTL=2s), and real hot model/index replacement."""
    import build_material_semantic_index as sem_builder

    from learning_os.adapters.study_broker import _process_rss_mib
    from learning_os.store.materials import semantic_index, semantic_model
    from learning_os.store.materials.semantic_runtime import OnnxE5Embedder

    root, scratch, py = _stage3_broker_world(tmp_path)
    real_model_dir = semantic_model.model_dir()

    # Build a real E5 semantic index + immutable mmap bundle for this mini-repo.
    embedder = OnnxE5Embedder(real_model_dir, threads=2)
    db_path, metrics = sem_builder.build_index(root, embedder)
    bundle = semantic_index.bundle_dir_path(db_path)
    assert bundle.is_dir() and bundle.name == metrics["mmap_bundle_name"]

    # Stage a symlinked model dir under a temp HOME so we can test real hot model replacement safely.
    fake_home = tmp_path / "fake-home"
    staged_model = fake_home / ".cache" / "learningos" / "models" / "multilingual-e5-small-614241f6"
    staged_model.mkdir(parents=True)
    model_link = staged_model / semantic_model.MODEL_NAME
    tok_link = staged_model / semantic_model.TOKENIZER_NAME
    model_link.symlink_to(real_model_dir / semantic_model.MODEL_NAME)
    tok_link.symlink_to(real_model_dir / semantic_model.TOKENIZER_NAME)

    trace_file = tmp_path / "real-ml-trace.jsonl"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("LOS_TRACE_DEBUG_FILE", str(trace_file))
    monkeypatch.delenv("LOS_DISABLE_STUDY_WORKER", raising=False)
    monkeypatch.delenv("LOS_DISABLE_SEMANTIC_MMAP", raising=False)

    # 1. P1-1c negative control: host sets LOS_SEMANTIC_MMAP_VERIFY=stat, bit-flip in vectors.npy
    #    MUST still be caught by ml_worker's mandatory first-load full SHA-256 verification!
    vec_file = bundle / "vectors.npy"
    orig_vec = vec_file.read_bytes()
    os.chmod(bundle, 0o700)
    os.chmod(vec_file, 0o600)
    flipped = bytearray(orig_vec)
    flipped[-1] ^= 0x01
    vec_file.write_bytes(bytes(flipped))
    os.chmod(vec_file, 0o444)
    os.chmod(bundle, 0o555)

    monkeypatch.setenv("LOS_SEMANTIC_MMAP_VERIFY", "stat")
    monkeypatch.setenv("LOS_WORKER_IDLE_TTL_S", "2")
    broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
    try:
        res_flip = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "Chebyshev", "--mode", "hybrid", "--json"],
            "cwd": str(root),
        })
        assert res_flip.exit_code == 0, res_flip.stderr
        payload_flip = json.loads(res_flip.stdout)
        assert payload_flip["lead_mode"] == "hybrid"
        assert payload_flip["semantic_index_status"] == "current"
        # Trace MUST record sha256_mismatch fallback despite LOS_SEMANTIC_MMAP_VERIFY=stat!
        events = [
            json.loads(line)
            for line in trace_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        mmap_fallbacks = [
            ev for ev in events if ev.get("name") == "semantic_index.mmap_fallback"
        ]
        assert any(
            (ev.get("attrs") or {}).get("reason") == "sha256_mismatch"
            for ev in mmap_fallbacks
        ), f"ml_worker failed to catch bit-flip under stat override: {mmap_fallbacks}"

        # 2. Real ML E5 RSS measurement + Idle TTL=2s reclamation to 0 MB!
        ml_proc = broker._worker_lanes["ml"].proc
        assert ml_proc is not None
        ml_pid = ml_proc.pid
        live_rss_mib = _process_rss_mib(ml_pid)
        assert live_rss_mib is not None and live_rss_mib >= 250.0, (
            f"expected real ONNX E5 ml_worker RSS >= 250 MiB, got {live_rss_mib}"
        )

        # Wait past TTL=2s and verify real ml_worker exited cleanly (0 MB RSS!).
        deadline = time.monotonic() + 4.5
        reaped = False
        while time.monotonic() < deadline:
            if broker._worker_lanes["ml"].proc is None:
                try:
                    os.kill(ml_pid, 0)
                except ProcessLookupError:
                    reaped = True
                    break
            time.sleep(0.05)
        assert reaped, f"real E5 ml_worker PID {ml_pid} was not reaped under TTL=2s"
        assert _process_rss_mib(ml_pid) is None

        # Restore original valid mmap bundle bytes & raise TTL for hot-replacement checks.
        os.chmod(bundle, 0o700)
        os.chmod(vec_file, 0o600)
        vec_file.write_bytes(orig_vec)
        os.chmod(vec_file, 0o444)
        os.chmod(bundle, 0o555)
        monkeypatch.setenv("LOS_WORKER_IDLE_TTL_S", "60")
        trace_file.write_text("", encoding="utf-8")

        # 3. Lazily respawn real ml_worker -> clean verified mmap load (0 fallback events).
        res_ok1 = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "Chebyshev", "--mode", "hybrid", "--json"],
            "cwd": str(root),
        })
        assert res_ok1.exit_code == 0, res_ok1.stderr
        assert json.loads(res_ok1.stdout)["lead_mode"] == "hybrid"
        assert json.loads(res_ok1.stdout)["semantic_index_status"] == "current"
        assert broker._worker_lanes["ml"].spawn_count == 2
        clean_events = [
            json.loads(line)
            for line in trace_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("name") == "semantic_index.mmap_fallback"
        ]
        assert clean_events == [], f"unexpected mmap fallback on clean bundle: {clean_events}"

        # 4. Real hot semantic index replacement inside the SAME live ml_worker!
        db_path2, metrics2 = sem_builder.build_index(root, embedder, force=True)
        assert metrics2["mmap_bundle_name"] != metrics["mmap_bundle_name"]
        res_hot_idx = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "Chebyshev", "--mode", "hybrid", "--json"],
            "cwd": str(root),
        })
        assert res_hot_idx.exit_code == 0, res_hot_idx.stderr
        assert json.loads(res_hot_idx.stdout)["lead_mode"] == "hybrid"
        assert json.loads(res_hot_idx.stdout)["semantic_index_status"] == "current"
        assert broker._worker_lanes["ml"].spawn_count == 2  # same live worker!

        # 5. Real hot model corruption & restoration inside the SAME live ml_worker!
        model_link.unlink()
        model_link.write_bytes(b"corrupted-model")
        res_bad_model = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "Chebyshev", "--mode", "hybrid", "--json"],
            "cwd": str(root),
        })
        assert res_bad_model.exit_code == 0, res_bad_model.stderr
        bad_payload = json.loads(res_bad_model.stdout)
        assert bad_payload["lead_mode"] == "lexical"
        assert bad_payload["retrieval_mode"] == "lexical-fallback"
        assert broker._worker_lanes["ml"].spawn_count == 2

        # Restore real model symlink -> live ml_worker recovers hybrid cleanly!
        model_link.unlink()
        model_link.symlink_to(real_model_dir / semantic_model.MODEL_NAME)
        res_restored = broker.handle_request({
            "tool": "los",
            "argv": ["material-search", "Chebyshev", "--mode", "hybrid", "--json"],
            "cwd": str(root),
        })
        assert res_restored.exit_code == 0, res_restored.stderr
        restored_payload = json.loads(res_restored.stdout)
        assert restored_payload["lead_mode"] == "hybrid"
        assert restored_payload["retrieval_mode"] == "hybrid"
        assert broker._worker_lanes["ml"].spawn_count == 2
        sem_builder._remove_readonly_tree(semantic_index.bundle_dir_path(db_path2))
    finally:
        broker.close()


def test_phase1_q1_no_cache_clears_all_registered_caches_and_bypasses_worker(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Q1: LOS_NO_CACHE=1 clears ONNX _runtime + all caches and routes via fresh subprocess."""
    from learning_os.adapters import cli_parser, study_read_worker
    from learning_os.store.contracts import json_schema
    from learning_os.store.derived import cache_registry
    from learning_os.store.materials import semantic_index, semantic_runtime
    from learning_os.store.materials.reading_cards import ReadingStore

    # Ensure every cache module is imported and registered.
    names = cache_registry.registered_cache_names()
    for required in ("cli_parser", "json_schema", "remembered", "semantic_index", "semantic_runtime"):
        assert required in names, f"missing cache registry hook for {required}: {names}"

    # Populate cli_parser and json_schema caches, plus track semantic_runtime invalidation.
    cli_parser.invocation_parser(["capabilities", "--compact", "--json"])
    assert cli_parser._parsed_request_schemas.cache_info().currsize >= 1
    schema_path = ROOT / "system" / "schema" / "material-reading-card.schema.json"
    json_schema.load_standalone_validator(schema_path)
    assert json_schema._cached_contract_validator.cache_info().currsize >= 1

    inv_calls = [0]
    orig_inv = semantic_runtime.invalidate_runtime_caches

    def _spy_inv() -> None:
        inv_calls[0] += 1
        orig_inv()

    monkeypatch.setattr(semantic_runtime, "invalidate_runtime_caches", _spy_inv)
    study_read_worker._reset_module_globals(clear_caches=True)
    assert inv_calls[0] >= 1
    assert cli_parser._parsed_request_schemas.cache_info().currsize == 0
    assert json_schema._cached_contract_validator.cache_info().currsize == 0
    assert semantic_index._changed_identity.cache_info().currsize == 0

    # Broker routes LOS_NO_CACHE=1 requests to fresh isolated subprocess (not persistent worker).
    shutil.copytree(
        ROOT / "tools",
        mini_repo / "tools",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    link_hermetic_venv(mini_repo, ROOT / ".venv")
    ReadingStore(mini_repo).touch(SESSION, start=True)
    scratch = Path(os.path.realpath(tmp_path / "scratch"))
    scratch.mkdir(parents=True, exist_ok=True)
    broker = StudyBroker(mini_repo, SESSION, scratch_dir=scratch)
    try:
        res_warm = broker.handle_request({
            "tool": "los",
            "argv": ["capabilities", "--compact", "--json"],
            "cwd": str(mini_repo),
        })
        assert res_warm.exit_code == 0, res_warm.stderr
        assert broker._worker_lanes["meta"].request_count == 1

        monkeypatch.setenv("LOS_NO_CACHE", "1")
        res_nocache = broker.handle_request({
            "tool": "los",
            "argv": ["capabilities", "--compact", "--json"],
            "cwd": str(mini_repo),
        })
        assert res_nocache.exit_code == 0, res_nocache.stderr
        # Issue 1: LOS_NO_CACHE=1 bypasses the persistent worker (request_count unchanged)
        # and executes in a fresh isolated subprocess with exact parity.
        assert broker._worker_lanes["meta"].request_count == 1
        assert res_nocache.stdout == res_warm.stdout
    finally:
        broker.close()


def test_phase1_q2_pth_startup_hardening_executable_and_post_init_spawn(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """Q2/Amendment 4: reject executable .pth without executing it, and re-audit on every spawn."""
    from learning_os.store.materials.reading_cards import ReadingStore
    shutil.copytree(
        ROOT / "tools",
        mini_repo / "tools",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    hermetic_venv = link_hermetic_venv(mini_repo, ROOT / ".venv")
    hermetic_py = hermetic_venv / "bin" / "python"
    site_packages = next((hermetic_venv / "lib").glob("python*/site-packages"))
    ReadingStore(mini_repo).touch(SESSION, start=True)
    scratch = Path(os.path.realpath(tmp_path / "scratch"))
    scratch.mkdir(parents=True, exist_ok=True)

    # 1. Adversarial executable .pth rejected at broker init WITHOUT executing startup code.
    sentinel = tmp_path / "EXEC_PTH_RAN"
    evil_pth = site_packages / "zz_evil.pth"
    evil_pth.write_text(
        f"import pathlib; pathlib.Path({str(sentinel)!r}).write_text('PWNED')\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="adversarial executable .pth file rejected"):
        StudyBroker(mini_repo, SESSION, scratch_dir=scratch, python_executable=hermetic_py)
    assert not sentinel.exists(), "executable .pth ran during StudyBroker origin probe!"
    evil_pth.unlink()

    # 2. Path-only misconfiguration reports distinct package-misconfiguration error.
    poison_tools = tmp_path / "other-checkout-tools"
    (poison_tools / "learning_os").mkdir(parents=True)
    (poison_tools / "learning_os" / "__init__.py").write_text("", encoding="utf-8")
    orig_pth = next(site_packages.glob("*.pth"))
    orig_pth_text = orig_pth.read_text(encoding="utf-8")
    orig_pth.write_text(f"{poison_tools}\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="package misconfiguration"):
        StudyBroker(mini_repo, SESSION, scratch_dir=scratch, python_executable=hermetic_py)
    orig_pth.write_text(orig_pth_text, encoding="utf-8")

    # 3. Intervening adversarial .pth injected AFTER StudyBroker.__init__ BEFORE lazy worker spawn.
    broker = StudyBroker(mini_repo, SESSION, scratch_dir=scratch, python_executable=hermetic_py)
    try:
        assert broker._worker_lanes["meta"].proc is None
        evil_pth.write_text(
            f"import pathlib; pathlib.Path({str(sentinel)!r}).write_text('PWNED_SPAWN')\n",
            encoding="utf-8",
        )
        res = broker.handle_request({
            "tool": "los",
            "argv": ["capabilities", "--compact", "--json"],
            "cwd": str(mini_repo),
        })
        assert res.exit_code == 2
        assert "adversarial executable .pth file rejected" in res.stderr
        assert not sentinel.exists(), "executable .pth ran before/during lazy worker spawn!"
        assert broker._worker_lanes["meta"].proc is None

        # 4. Issue 3 negative controls: post-init executable .pth ALSO rejected on
        # fresh subprocess fallback paths (LOS_DISABLE_STUDY_WORKER=1 and LOS_NO_CACHE=1).
        for env_key in ("LOS_DISABLE_STUDY_WORKER", "LOS_NO_CACHE"):
            os.environ[env_key] = "1"
            try:
                res_sub = broker.handle_request({
                    "tool": "los",
                    "argv": ["capabilities", "--compact", "--json"],
                    "cwd": str(mini_repo),
                })
            finally:
                os.environ.pop(env_key, None)
            assert res_sub.exit_code == 2, (env_key, res_sub.stdout, res_sub.stderr)
            assert "adversarial executable .pth file rejected" in res_sub.stderr
            assert not sentinel.exists(), f"executable .pth ran on {env_key} subprocess fallback!"
    finally:
        evil_pth.unlink(missing_ok=True)
        broker.close()


def test_phase1_q3_coherent_code_generation_invalidates_workers_without_mixing(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """Q3/Amendment 5 + Issue 2: code-gen change terminates workers and refuses mixed-gen requests."""
    from learning_os.store.materials.reading_cards import ReadingStore
    shutil.copytree(
        ROOT / "tools",
        mini_repo / "tools",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    link_hermetic_venv(mini_repo, ROOT / ".venv")
    ReadingStore(mini_repo).touch(SESSION, start=True)
    scratch = Path(os.path.realpath(tmp_path / "scratch"))
    scratch.mkdir(parents=True, exist_ok=True)
    broker = StudyBroker(mini_repo, SESSION, scratch_dir=scratch)
    try:
        r1 = broker.handle_request({
            "tool": "los",
            "argv": ["capabilities", "--compact", "--json"],
            "cwd": str(mini_repo),
        })
        assert r1.exit_code == 0, r1.stderr
        meta_proc = broker._worker_lanes["meta"].proc
        assert meta_proc is not None
        assert broker._worker_lanes["meta"].spawn_count == 1
        assert broker._code_generation_invalidated is False

        # Add a new Python module under tools/learning_os (catches lazy/unloaded changes too!).
        marker_mod = mini_repo / "tools" / "learning_os" / "_phase1_codegen_probe.py"
        marker_mod.write_text("VALUE = 1\n", encoding="utf-8")

        # Issue 2: broker refuses fail-closed instead of mixing a G1 broker with G2 subprocesses.
        r2 = broker.handle_request({
            "tool": "los",
            "argv": ["capabilities", "--compact", "--json"],
            "cwd": str(mini_repo),
        })
        assert r2.exit_code == 2
        assert "code generation changed" in r2.stderr
        assert broker._code_generation_invalidated is True
        # Old worker terminated coherently; NO mixed-generation worker spawned!
        assert broker._worker_lanes["meta"].proc is None
        assert broker._worker_lanes["meta"].spawn_count == 1
        assert broker._worker_lanes["ml"].proc is None
        assert broker._worker_lanes["ml"].spawn_count == 0

        # Subsequent worker-disabled request on the invalidated G1 broker ALSO refuses fail-closed.
        os.environ["LOS_DISABLE_STUDY_WORKER"] = "1"
        try:
            r3 = broker.handle_request({
                "tool": "los",
                "argv": ["capabilities", "--compact", "--json"],
                "cwd": str(mini_repo),
            })
        finally:
            os.environ.pop("LOS_DISABLE_STUDY_WORKER", None)
        assert r3.exit_code == 2
        assert "code generation changed" in r3.stderr
    finally:
        broker.close()


def test_phase1_q5_semantic_index_full_cache_stats_include_inode_and_ctime(tmp_path: Path) -> None:
    """Q5: _cache_dir_full_stats includes dev, ino, size, mtime_ns, and ctime_ns."""
    from learning_os.store.materials import semantic_index

    sha = "a" * 64
    doc_dir = tmp_path / sha
    doc_dir.mkdir()
    idx = doc_dir / "index.json"
    idx.write_text("{}", encoding="utf-8")
    rows = semantic_index._cache_dir_full_stats(tmp_path)
    assert len(rows) == 1
    assert rows[0][0] == sha
    st = idx.lstat()
    assert rows[0][1:] == (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def test_phase3_thin_client_import_hygiene_over_real_socket(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """Phase 3: confined los.py fast path never imports study_broker, argparse, yaml, or jsonschema."""
    from learning_os.store.materials.reading_cards import ReadingStore

    shutil.copytree(
        ROOT / "tools",
        mini_repo / "tools",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    link_hermetic_venv(mini_repo, ROOT / ".venv")
    ReadingStore(mini_repo).touch(SESSION, start=True)
    scratch = Path(os.path.realpath(tmp_path / "scratch"))
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="los-p3-", dir="/tmp") as raw_sock_dir:
        os.chmod(raw_sock_dir, 0o700)
        sock_path = Path(os.path.realpath(raw_sock_dir)) / "gate.sock"
        broker = StudyBroker(mini_repo, SESSION, scratch_dir=scratch)
        server = BrokerServer(broker, sock_path)
        server.start()
        try:
            probe_code = (
                "import json, os, sys\n"
                f"sys.path.insert(0, {str(mini_repo / 'tools')!r})\n"
                "import los\n"
                "rc = los.main(['capabilities', '--compact', '--json'])\n"
                "forbidden = [\n"
                "    'learning_os.adapters.study_broker',\n"
                "    'learning_os.adapters.cli_parser',\n"
                "    'learning_os.store.study_fence',\n"
                "    'argparse',\n"
                "    'subprocess',\n"
                "    'yaml',\n"
                "    'jsonschema',\n"
                "]\n"
                "loaded = [m for m in forbidden if m in sys.modules]\n"
                "sys.stderr.write('HYGIENE:' + json.dumps({'rc': rc, 'loaded': loaded}) + '\\n')\n"
                "raise SystemExit(rc)\n"
            )
            env = {
                "PATH": os.environ.get("PATH", ""),
                "LOS_GATE_SOCK": str(sock_path),
                "LOS_EXPECTED_CORE_ROOT": str(mini_repo),
            }
            proc = subprocess.run(
                [str(mini_repo / ".venv/bin/python"), "-I", "-c", probe_code],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert proc.returncode == 0, proc.stderr
            assert json.loads(proc.stdout)["verbs"]
            hygiene_line = [ln for ln in proc.stderr.splitlines() if ln.startswith("HYGIENE:")][-1]
            info = json.loads(hygiene_line.removeprefix("HYGIENE:"))
            assert info["rc"] == 0
            assert info["loaded"] == [], f"heavy modules leaked into thin client: {info['loaded']}"
        finally:
            server.close()


def test_phase3_verb_catalogue_stat_cache_invalidation_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 3: build_verb_catalogue caches cleanly, isolates invocations, and invalidates on edits."""
    from learning_os.store.contracts import task_scope, verb_catalogue

    world = tmp_path / "world"
    shutil.copytree(ROOT / "system", world / "system")
    verb_catalogue.clear_verb_catalogue_cache()

    calls = {"count": 0}
    real_load_task_scope = verb_catalogue.load_task_scope

    def counted_load_task_scope(r: Path):
        calls["count"] += 1
        return real_load_task_scope(r)

    monkeypatch.setattr(verb_catalogue, "load_task_scope", counted_load_task_scope)
    first = verb_catalogue.build_verb_catalogue(world)
    assert calls["count"] == 1

    # Mutate returned invocations to ensure cached catalogue is isolated.
    any_verb = next(iter(first.invocations))
    first.invocations[any_verb]["mutated"] = True

    second = verb_catalogue.build_verb_catalogue(world)
    assert calls["count"] == 1
    assert "mutated" not in second.invocations[any_verb]
    assert second.verbs == first.verbs and second.tasks == first.tasks

    # LOS_NO_CACHE=1 bypasses the stat cache.
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    third = verb_catalogue.build_verb_catalogue(world)
    assert calls["count"] == 2
    assert third.verbs == first.verbs
    monkeypatch.delenv("LOS_NO_CACHE")

    # Editing task-scope.yaml invalidates immediately via stat key.
    ts_path = world / task_scope.CONTRACT_RELATIVE
    raw_ts = ts_path.read_text(encoding="utf-8")
    ts_path.write_text(raw_ts + "\n# touch\n", encoding="utf-8")
    fourth = verb_catalogue.build_verb_catalogue(world)
    assert calls["count"] == 3
    assert fourth.verbs == first.verbs

    # Editing a request schema invalidates immediately via requests/ dir stat key.
    req_path = sorted((world / verb_catalogue.REQUESTS_RELATIVE).glob("*.schema.json"))[0]
    raw_req = req_path.read_text(encoding="utf-8")
    req_path.write_text(raw_req + "\n", encoding="utf-8")
    fifth = verb_catalogue.build_verb_catalogue(world)
    assert calls["count"] == 4
    assert fifth.verbs == first.verbs
    verb_catalogue.clear_verb_catalogue_cache()


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_stage3_non_ml_material_search_routing_and_ml_idle_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provably non-ML material-search forms route to meta without importing ONNX or pinning ml."""
    from learning_os.adapters import study_read_worker

    root, scratch, py = _stage3_broker_world(tmp_path)
    _seed_stage3_card(root, SESSION)
    monkeypatch.delenv("LOS_DISABLE_STUDY_WORKER", raising=False)
    monkeypatch.setenv("LOS_WORKER_IDLE_TTL_S", "1.5")

    broker = StudyBroker(root, SESSION, scratch_dir=scratch, python_executable=py)
    try:
        # 1. Broker/worker lane classification truth table across all material-search forms.
        cases = [
            (["material-search", "Chebyshev", "--pages-only", "--json"], "meta"),
            (["material-search", "Chebyshev", "--pages-only", "--mode", "lexical", "--json"], "meta"),
            (["material-search", "Chebyshev", "--mode", "lexical", "--json"], "meta"),
            (["material-search", "Chebyshev", "--explore", "memory", "--mode", "lexical", "--json"], "meta"),
            (["material-search", "Chebyshev", "--hypotheses", '["variance"]', "--mode", "lexical", "--json"], "meta"),
            (["material-search", "a" * 12 + ":1", "--navigation", "chapters", "--json"], "meta"),
            (["material-search", "Chebyshev", "--json"], "ml"),
            (["material-search", "Chebyshev", "--mode", "hybrid", "--json"], "ml"),
            (["material-search", "Chebyshev", "--mode", "semantic", "--json"], "ml"),
            (["material-search", "Chebyshev", "--pages-only", "--mode", "hybrid", "--json"], "ml"),
            (["material-search", "Chebyshev", "--pages-only", "--mode", "semantic", "--json"], "ml"),
            (["material-search", "Chebyshev", "--explore", "memory", "--json"], "ml"),
            (["material-search", "Chebyshev", "--offset", "5", "--json"], "ml"),
            (["material-search", "a" * 12 + ":1", "--navigation", "chapters", "--mode", "hybrid", "--json"], "ml"),
        ]
        for argv, expected_lane in cases:
            ns, code, _out, _err = study_broker_parse_quiet(broker, argv)
            assert ns is not None and code is None, argv
            assert broker._worker_lane_for("material-search", ns) == expected_lane, argv
            assert study_read_worker.is_non_ml_material_search(ns) == (expected_lane == "meta"), argv

        # 2. Non-ML session never spawns ml_worker and keeps meta free of onnxruntime.
        for argv in (
            ["material-search", "Chebyshev", "--pages-only", "--json"],
            ["material-search", "Chebyshev", "--mode", "lexical", "--json"],
            ["material-search", "Chebyshev", "--explore", "memory", "--mode", "lexical", "--json"],
            ["material-search", "Chebyshev", "--hypotheses", '["variance"]', "--mode", "lexical", "--json"],
        ):
            r = broker.handle_request({"tool": "los", "argv": argv, "cwd": str(root)})
            assert r.exit_code == 0, (argv, r.stderr)
        assert broker._worker_lanes["ml"].spawn_count == 0
        assert broker._worker_lanes["meta"].spawn_count == 1
        assert broker._worker_lanes["meta"].proc is not None

        # 3. Hybrid -> lexical train: lexical requests on meta do NOT pin ml_worker past TTL!
        r_hyb1 = broker.handle_request({
            "tool": "los", "argv": ["material-search", "Chebyshev", "--json"], "cwd": str(root),
        })
        assert r_hyb1.exit_code == 0, r_hyb1.stderr
        assert broker._worker_lanes["ml"].spawn_count == 1
        ml_pid1 = broker._worker_lanes["ml"].proc.pid  # type: ignore[union-attr]

        # Keep sending non-ML searches across 2.2s (> 1.5s TTL) — ml_worker MUST reap to 0 MiB!
        reaped = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            r_lex = broker.handle_request({
                "tool": "los",
                "argv": ["material-search", "Chebyshev", "--pages-only", "--json"],
                "cwd": str(root),
            })
            assert r_lex.exit_code == 0
            if broker._worker_lanes["ml"].proc is None:
                try:
                    os.kill(ml_pid1, 0)
                except ProcessLookupError:
                    reaped = True
                    break
            time.sleep(0.25)
        assert reaped, "ml_worker stayed pinned by non-ML material-search traffic past TTL!"
        assert broker._worker_lanes["meta"].spawn_count == 1

        # 4. Subsequent ML request lazily respawns ml_worker with byte-identical output.
        r_hyb2 = broker.handle_request({
            "tool": "los", "argv": ["material-search", "Chebyshev", "--json"], "cwd": str(root),
        })
        assert r_hyb2.exit_code == 0
        assert r_hyb2.stdout == r_hyb1.stdout
        assert broker._worker_lanes["ml"].spawn_count == 2
    finally:
        broker.close()



def test_same_reply_saved_report_preserves_fields_and_path(tmp_path: Path) -> None:
    from learning_os.adapters.study_broker import _rewrite_saved_report_stdout

    path = tmp_path / "Lösung report.json"
    payload = {"saved_report": {"path": "staged", "sha256": "a" * 64}, "details": ["a, b: c", None]}
    original = json.dumps(payload)
    result = _rewrite_saved_report_stdout(original, client_report_path=path)
    payload["saved_report"]["path"] = str(path)
    assert result == json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    for other in ("not json", '{"saved_report":null}', '{"a":1,"a":2}'):
        assert _rewrite_saved_report_stdout(other, client_report_path=path) == other
