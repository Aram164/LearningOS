"""Tests for U4: R0 discovery, academic/workspace record proposals, and C-02 derived previews."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from repo_builders import add_curriculum, run_los, write_yaml

from learning_os.adapters import obsidian_chat, obsidian_chat_proposals
from learning_os.adapters.obsidian_chat import ChatRequest, handle_chat, render_brief
from learning_os.adapters.obsidian_chat_core import ChatContext, Scope
from learning_os.adapters.obsidian_chat_proposals import (
    load_proposal,
    reconcile_all,
    validate_proposal,
)


def _setup_world(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    add_curriculum(mini_repo)
    world = mini_repo.resolve()
    write_yaml(
        world / "curriculum/programs/program-bachelors.yaml",
        {
            "id": "program-bachelors",
            "type": "program",
            "title": "Bachelor’s",
            "kind": "academic",
            "status": "active",
            "default": True,
            "semester_bound": True,
            "semesters": [
                {"id": "semester-sose-2026", "title": "SoSe 2026", "order": 1, "status": "current"},
            ],
        },
    )
    ws_dir = world / "work/active/workspace-demo"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "CONTEXT.md").write_text(
        "---\n"
        "id: workspace-demo\n"
        "type: workspace\n"
        "title: Thesis demo workspace\n"
        "created: 2026-07-16\n"
        "status: active\n"
        "module_ids: [module-demo]\n"
        "unit_ids: [unit-demo-l01]\n"
        "---\n\n"
        "## Objective\n\nComplete milestone.\n\n"
        "## Current Scope\n\nSynthetic check.\n\n"
        "## Open Questions\n\nNone.\n\n"
        "## Next Action\n\nInitial thesis step.\n",
        encoding="utf-8",
    )
    cfg = world / ".codex" / "config.toml"
    cfg.parent.mkdir(mode=0o755, exist_ok=True)
    src = Path(__file__).resolve().parents[1] / ".codex" / "config.toml"
    cfg.write_bytes(src.read_bytes())
    subprocess.run(["git", "init", "-q", str(world)], check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=world, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=world, check=True)
    subprocess.run(["git", "add", "."], cwd=world, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "baseline"], cwd=world, check=True)
    state_dir = tmp_path / "chat-state"
    state_dir.mkdir(mode=0o700)
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state_dir))
    # Derived deadlines are evaluated against today; pin it so previews are deterministic.
    clock = tmp_path / "observations.json"
    clock.write_text('{"now": "2026-09-20T12:00:00+00:00"}\n', encoding="utf-8")
    monkeypatch.setenv("LOS_OBSERVATIONS", str(clock))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    return world, state_dir


def _request(
    root: Path,
    message: str,
    *,
    resume: bool = False,
    chat_id: str = "chat-u4-acad",
    active_file: str | None = None,
) -> ChatRequest:
    return ChatRequest(
        chat_id=chat_id,
        resume=resume,
        nonce="0" * 16,
        user_message=message,
        context=ChatContext(
            vault_path=root,
            active_file_path=active_file,
            active_file_text=None,
            selection=None,
            cursor=None,
        ),
    )


def _mock_turn(
    monkeypatch: pytest.MonkeyPatch,
    capability: str,
    payload: dict[str, object],
    *,
    thread_id: str = "11111111-1111-4111-8111-111111111111",
) -> None:
    response_json = json.dumps({
        "answer_markdown": f"Prepared `{capability}` after checking the current record.",
        "proposal": {
            "capability": capability,
            "payload_json": json.dumps(payload),
            "rationale": "Operator requested verified record update.",
        },
    })

    def _fake_turn(root, cmd, env, prompt, stderr_path, cb, *, provider=None, recorder=None):  # type: ignore[no-untyped-def]
        del root, cmd, env, prompt, provider, recorder
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("", encoding="utf-8")
        cb(thread_id)
        return 0, response_json

    monkeypatch.setattr(obsidian_chat, "run_session_turn", _fake_turn)


def _extract_yes_code(output: str) -> str:
    match = re.search(r"Reply `yes ([A-HJ-NP-Z2-9]{4})` to apply", output)
    if match is None:
        raise AssertionError(f"yes CODE not found in:\n{output}")
    return match.group(1)


def _inspect_json(root: Path, obj_id: str) -> dict[str, object]:
    proc = run_los(root, "inspect", obj_id)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_brief_r0_routing_and_budget(tmp_path: Path) -> None:
    """Unified start text routes plan edits to Review and fits within 5,200 bytes."""
    rendered = render_brief(
        tmp_path / ("very-long-vault-segment/" * 4) / "LearningOS" / "repository",
        {
            "scope": "Scope from note (unit-demo-l01) with long context " + ("x" * 200),
            "web": "Web search is OFF: say so if a question needs it.",
            "preflight": "",
        },
    )
    assert len(rendered.encode("utf-8")) <= obsidian_chat.BRIEF_MAX_BYTES
    assert "Plan changes go to Review in the app." in rendered
    assert "obsidian_chat_proposals/NAME.schema.json" in rendered
    assert "Scope from note" not in rendered  # scope/preflight stay with the message, never cut the start text


def test_brief_renders_maximal_scope_under_long_install_path() -> None:
    """The unified Codex start text stays under 5,200 bytes even with a 240-byte los path."""
    root = Path("/" + "d" * 203) / "LearningOS" / "repository"
    assert len(str(root / ".venv/bin/los").encode()) == 240
    scope = Scope(
        kind="stage", source="note",
        module_id="module-" + "m" * 93, unit_id="unit-" + "u" * 95,
        stage_id="stage-" + "s" * 94, workspace_id="workspace-" + "w" * 90,
        ambiguities=("Mehrdeutigkeit ü " * 40,),
    )
    active = "curriculum/" + "Übungsblätter-" * 40 + ".md"
    for web in (False, True):
        inputs = obsidian_chat._brief_inputs(scope, active, web, "P" * 400)
        rendered = render_brief(root, inputs)
        assert len(rendered.encode("utf-8")) <= obsidian_chat.BRIEF_MAX_BYTES
        assert rendered.count(str(root / ".venv/bin/los")) == 1
        for cmd in (
            "practice-context", "material-search", "inspect", "resume", "search",
            "note-read", "material-span", "research-context", "research-inspect", "capabilities",
        ):
            assert cmd in rendered
        assert "--mode" not in rendered  # words and meaning together are the default
        assert "`capabilities --compact`" in rendered
        assert "he types /status" in rendered
        assert "Plan changes go to Review in the app." in rendered
    live = Path("/Users/someone/Desktop/semestercontext/LearningOS/repository")
    ordinary = Scope(kind="unit", source="note", module_id="module-demo", unit_id="unit-demo-l01")
    inputs = obsidian_chat._brief_inputs(
        ordinary, "curriculum/modules/module-demo/units/unit-demo-l01/a.md", False, "PREFLIGHT" * 26,
    )
    assert "PREFLIGHT" in inputs["preflight"]
    assert len(render_brief(live, inputs).encode("utf-8")) <= obsidian_chat.BRIEF_MAX_BYTES


def test_scope_line_starts_from_the_scoped_record_not_bootstrap() -> None:
    """RECE Phase 1: Dec 14 bootstrapped (13.5 KB) although the default workspace was known."""
    workspace = Scope(kind="workspace", source="default", workspace_id="workspace-thesis-x")
    line = obsidian_chat._brief_inputs(workspace, None, False, "")["scope"]
    assert line.startswith("No note is open. Start with `los inspect workspace-thesis-x`.")
    assert "bootstrap" not in line
    stage = Scope(kind="stage", source="note", module_id="module-a", unit_id="unit-a", stage_id="stage-a")
    assert "`los inspect stage-a`" in obsidian_chat._brief_inputs(stage, None, False, "")["scope"]
    unscoped = obsidian_chat._brief_inputs(Scope(), None, False, "")["scope"]
    assert "Start with `los bootstrap --brief`" in unscoped


def test_answer_schema_and_inline_schemas_cover_the_allowlist() -> None:
    """Every allowed proposal kind can be emitted, has field descriptions, and validates its examples."""
    from learning_os.store.contracts.json_schema import load_standalone_validator

    adapters = Path(obsidian_chat_proposals.__file__).parent
    answer = json.loads((adapters / "obsidian_chat_answer.schema.json").read_text(encoding="utf-8"))
    enum = answer["properties"]["proposal"]["anyOf"][1]["properties"]["capability"]["enum"]
    assert sorted(enum) == sorted(obsidian_chat_proposals.ALLOWLIST)
    assert "unit.note.append" in enum and "stage.note.write" not in enum
    for cap in obsidian_chat_proposals.ALLOWLIST:
        assert (adapters / "obsidian_chat_proposals" / f"{cap}.schema.json").is_file(), cap

    def _check_prop_descriptions(node: object, path: str) -> None:
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                for key, sub in props.items():
                    assert isinstance(sub, dict) and isinstance(sub.get("description"), str) and sub["description"].strip(), (
                        f"{path}.{key} missing non-empty description"
                    )
                    _check_prop_descriptions(sub, f"{path}.{key}")
            for key, sub in node.items():
                if key not in ("properties", "allOf"):
                    _check_prop_descriptions(sub, f"{path}/{key}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _check_prop_descriptions(item, f"{path}[{idx}]")

    for schema_path in sorted((adapters / "obsidian_chat_proposals").glob("*.schema.json")):
        raw = schema_path.read_text(encoding="utf-8")
        schema_data = json.loads(raw)
        # Both CLI readers and Gemini send these files directly to the model.
        if schema_path.name.removesuffix(".schema.json") in obsidian_chat_proposals.ALLOWLIST:
            assert raw == json.dumps(schema_data, ensure_ascii=False, separators=(",", ":")) + "\n"
        _check_prop_descriptions(schema_data, schema_path.name)
        examples = schema_data.get("examples")
        assert isinstance(examples, list) and len(examples) >= 1, schema_path.name
        validator = load_standalone_validator(schema_path)
        for ex in examples:
            validator.validate(ex)


@pytest.mark.parametrize(
    ("case_id", "capability", "prompt", "payload", "expected_snippets", "inspect_id", "verify_after"),
    [
        (
            "attempt",
            "module.attempt.record",
            "In module-demo record termin 2 passed with 1.7 on 2026-10-09.",
            {"module_id": "module-demo", "termin": 2, "date": "2026-10-09", "result": "passed", "grade": 1.7, "notes": "Verified grade"},
            ("Record module attempt (termin 2)", "result=registered → date=2026-10-09, result=passed, grade=1.7", "administrative_status", "registered → passed", "2026-10-09 termin 2 → (none)", "Program credit totals:"),
            "module-demo",
            lambda d: any(a.get("termin") == 2 and a.get("result") == "passed" and a.get("grade") == 1.7 for a in d["attempts"]),
        ),
        (
            "status",
            "module.status.update",
            "Mark module-demo status completed.",
            {"module_id": "module-demo", "status": "completed"},
            ("Update module status", "enrolled → completed", "is_settled              False → True", "is_actionable           True → False", "listed (open modules)   True → False", "Program credit totals:"),
            "module-demo",
            lambda d: d["status"] == "completed" and d["is_settled"] is True,
        ),
        (
            "sitting",
            "module.sitting.update",
            "Update module-demo termin 2 withdrawal deadline to 2026-10-02.",
            {"module_id": "module-demo", "termin": 2, "withdrawal_deadline": "2026-10-02"},
            ("Update module sitting withdrawal deadline (termin 2)", "(none) → 2026-10-02", "upcoming withdrawals", "(none) → termin 2 2026-10-02 (registered)", "Program credit totals:"),
            "module-demo",
            lambda d: any(s.get("termin") == 2 and s.get("withdrawal_deadline") == "2026-10-02" for s in d["examination"]["sittings"]),
        ),
        (
            "semester",
            "program.semester.update",
            "Update program-bachelors current semester to WiSe 2026/27 (semester-wise-2026).",
            {"program_id": "program-bachelors", "semester": {"id": "semester-wise-2026", "title": "WiSe 2026/27", "order": 2}},
            ("Update program current semester", "semester-sose-2026 (SoSe 2026) → semester-wise-2026 (WiSe 2026/27)", "Semester row added:     True", "listed open modules", "modules matching term", "Program credit totals:"),
            "program-bachelors",
            lambda d: any(s.get("id") == "semester-wise-2026" and s.get("status") == "current" for s in d["semesters"]),
        ),
        (
            "workspace",
            "workspace.next-action.update",
            "Update workspace-demo next action to run final benchmark.",
            {"workspace_id": "workspace-demo", "next_action": "Run final medical MLE benchmark."},
            ("Update workspace next action", "Initial thesis step.", "Run final medical MLE benchmark.", "workspace_is_open       True → True", "Program credit totals:"),
            "workspace-demo",
            lambda d: "Run final medical MLE benchmark." in d["next_action"],
        ),
    ],
)
def test_academic_capabilities_lifecycle_and_c02_consequences(
    mini_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case_id: str,
    capability: str,
    prompt: str,
    payload: dict[str, object],
    expected_snippets: tuple[str, ...],
    inspect_id: str,
    verify_after,  # type: ignore[no-untyped-def]
) -> None:
    """Covers preview consequences, plain yes refusal, yes CODE apply, idempotent noop, and no cancel."""
    world, state_dir = _setup_world(mini_repo, tmp_path, monkeypatch)
    before_inspect = _inspect_json(world, inspect_id)
    assert not verify_after(before_inspect)

    # 1. Cancel flow (`no`): no repo writes, staging artifacts cleaned.
    _mock_turn(monkeypatch, capability, payload)
    req_cancel = _request(world, prompt, chat_id=f"chat-cancel-{case_id}")
    assert handle_chat(world, req_cancel, lambda: "/fake/codex") == 0
    out_cancel = capsys.readouterr().out
    for snippet in expected_snippets:
        assert snippet in out_cancel
    assert _inspect_json(world, inspect_id) == before_inspect

    assert handle_chat(world, _request(world, "no", resume=True, chat_id=f"chat-cancel-{case_id}"), lambda: "/fake/codex") == 0
    assert "Dropped the checked change." in capsys.readouterr().out
    pid_c = obsidian_chat.load_map(state_dir, req_cancel).pending_proposal_id
    assert pid_c is not None and load_proposal(state_dir, pid_c).state == "rejected"
    assert not (state_dir / "proposals" / f"{pid_c}.package.yaml").exists()
    assert _inspect_json(world, inspect_id) == before_inspect

    # 2. Apply flow: plain `yes` refused -> `yes CODE` applies once -> duplicate `yes CODE` is a noop!
    req_apply = _request(world, prompt, chat_id=f"chat-apply-{case_id}")
    assert handle_chat(world, req_apply, lambda: "/fake/codex") == 0
    out_prev = capsys.readouterr().out
    code = _extract_yes_code(out_prev)

    assert handle_chat(world, _request(world, "yes", resume=True, chat_id=f"chat-apply-{case_id}"), lambda: "/fake/codex") == 0
    assert "This change needs its code." in capsys.readouterr().out
    assert _inspect_json(world, inspect_id) == before_inspect

    assert handle_chat(world, _request(world, f"yes {code}", resume=True, chat_id=f"chat-apply-{case_id}"), lambda: "/fake/codex") == 0
    out_done = capsys.readouterr().out
    assert "Applied the checked change (receipt " in out_done
    after_inspect = _inspect_json(world, inspect_id)
    assert verify_after(after_inspect)

    # Duplicate confirmation must replay no extra transaction.
    tx_count_before = len(list((world / "operations/transactions").glob("transaction-*.yaml")))
    assert handle_chat(world, _request(world, f"yes {code}", resume=True, chat_id=f"chat-apply-{case_id}"), lambda: "/fake/codex") == 0
    assert "already applied" in capsys.readouterr().out
    tx_count_after = len(list((world / "operations/transactions").glob("transaction-*.yaml")))
    assert tx_count_after == tx_count_before


def test_academic_validation_refusals_stale_and_recovery(
    mini_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unnamed targets, grade-without-passed rule, stale snapshot, crash replay, and package integrity."""
    world, state_dir = _setup_world(mini_repo, tmp_path, monkeypatch)

    # 1. Unnamed target refusals + conflicting scope.
    empty_scope = Scope()
    with pytest.raises(obsidian_chat_proposals.ChatRefusal, match="Name the module"):
        validate_proposal(
            world,
            {"capability": "module.status.update", "payload_json": json.dumps({"module_id": "module-demo", "status": "active"})},
            empty_scope,
            "Mark it active.",
        )
    with pytest.raises(obsidian_chat_proposals.ChatRefusal, match="Name the program"):
        validate_proposal(
            world,
            {"capability": "program.semester.update", "payload_json": json.dumps({"program_id": "program-bachelors", "semester": {"id": "semester-wise-2026", "title": "WiSe 2026/27", "order": 2}})},
            empty_scope,
            "Turn the current semester.",
        )
    with pytest.raises(obsidian_chat_proposals.ChatRefusal, match="Name the workspace"):
        validate_proposal(
            world,
            {"capability": "workspace.next-action.update", "payload_json": json.dumps({"workspace_id": "workspace-demo", "next_action": "Do next"})},
            empty_scope,
            "Update the next action.",
        )

    # 2. grade-without-passed schema rule refuses invalid grade pairs, admits failed+5.0 and passed+grade.
    mod_scope = Scope("module", "module-demo", source="message")
    for bad_res, bad_grade in (("registered", 1.3), ("withdrawn", 2.0), ("sat", 3.0), ("failed", 4.0)):
        with pytest.raises(obsidian_chat_proposals.ChatRefusal, match="invalid"):
            validate_proposal(
                world,
                {"capability": "module.attempt.record", "payload_json": json.dumps({"module_id": "module-demo", "termin": 2, "date": "2026-10-09", "result": bad_res, "grade": bad_grade})},
                mod_scope,
                "Record module-demo attempt.",
            )
    ok_fail = validate_proposal(
        world,
        {"capability": "module.attempt.record", "payload_json": json.dumps({"module_id": "module-demo", "termin": 2, "date": "2026-10-09", "result": "failed", "grade": 5.0})},
        mod_scope,
        "Record module-demo failed 5.0.",
    )
    assert ok_fail.capability == "module.attempt.record"

    # 3. Stale snapshot / concurrent revision refuses safely without overwriting upstream mutation.
    _mock_turn(monkeypatch, "module.status.update", {"module_id": "module-demo", "status": "paused"})
    req_stale = _request(world, "Pause module-demo.", chat_id="chat-acad-stale")
    assert handle_chat(world, req_stale, lambda: "/fake/codex") == 0
    code_stale = _extract_yes_code(capsys.readouterr().out)
    # Upstream change on module-demo.
    mod_file = world / "curriculum/modules/module-demo/module.yaml"
    mod_text = mod_file.read_text(encoding="utf-8")
    mod_file.write_text(mod_text + "\n# concurrent upstream note\n", encoding="utf-8")
    assert handle_chat(world, _request(world, f"yes {code_stale}", resume=True, chat_id="chat-acad-stale"), lambda: "/fake/codex") == 0
    capsys.readouterr()
    pid_stale = obsidian_chat.load_map(state_dir, req_stale).pending_proposal_id
    assert pid_stale is not None and load_proposal(state_dir, pid_stale).state == "stale"
    assert yaml.safe_load(mod_file.read_text(encoding="utf-8"))["status"] == "enrolled"
    mod_file.write_text(mod_text, encoding="utf-8")

    # 4. Tampered/0644 package artifact for program.semester.update refuses cleanly before Core writes!
    _mock_turn(monkeypatch, "program.semester.update", {"program_id": "program-bachelors", "semester": {"id": "semester-wise-2026", "title": "WiSe 2026/27", "order": 2}})
    req_pkg = _request(world, "Update program-bachelors semester.", chat_id="chat-pkg-bad")
    assert handle_chat(world, req_pkg, lambda: "/fake/codex") == 0
    code_pkg = _extract_yes_code(capsys.readouterr().out)
    pid_pkg = obsidian_chat.load_map(state_dir, req_pkg).pending_proposal_id
    assert pid_pkg is not None
    os.chmod(state_dir / "proposals" / f"{pid_pkg}.package.yaml", 0o644)
    assert handle_chat(world, _request(world, f"yes {code_pkg}", resume=True, chat_id="chat-pkg-bad"), lambda: "/fake/codex") == 0
    assert "kept package artifact changed" in capsys.readouterr().out
    assert load_proposal(state_dir, pid_pkg).state == "failed"

    # 5. Crash between approved -> apply recovers + post-commit crash recovery succeeds even after package.yaml removed!
    _mock_turn(monkeypatch, "program.semester.update", {"program_id": "program-bachelors", "semester": {"id": "semester-wise-2026", "title": "WiSe 2026/27", "order": 2}})
    req_rec = _request(world, "Update program-bachelors semester recovery.", chat_id="chat-acad-rec")
    assert handle_chat(world, req_rec, lambda: "/fake/codex") == 0
    capsys.readouterr()
    pid_rec = obsidian_chat.load_map(state_dir, req_rec).pending_proposal_id
    assert pid_rec is not None
    prop_rec = load_proposal(state_dir, pid_rec)
    assert prop_rec is not None
    prop_rec.save(state_dir, "approved")
    committed = reconcile_all(world, state_dir, req_rec.key)
    assert any(p.proposal_id == pid_rec and p.state == "committed" and p.receipt is not None for p in committed)
    assert not (state_dir / "proposals" / f"{pid_rec}.package.yaml").exists()

    # Replay after crash in `submitting` when package.yaml/envelope already removed!
    settled = load_proposal(state_dir, pid_rec)
    assert settled is not None and settled.receipt is not None
    orig_tx = settled.receipt["transaction_id"]
    crashed = replace(settled, receipt=None)
    crashed.save(state_dir, "submitting")
    replayed = reconcile_all(world, state_dir, req_rec.key)
    assert any(
        p.proposal_id == pid_rec and p.state == "committed" and p.receipt is not None
        and p.receipt["transaction_id"] == orig_tx and p.receipt["replayed"] is True
        for p in replayed
    )
