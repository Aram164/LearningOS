"""Proposal admission, preview, sealing, and provider independence tests (G-1..G-4, G-14)."""

import builtins
import json
import re
import subprocess
from dataclasses import replace

import pytest
import yaml
from repo_builders import add_curriculum, run_los, write_yaml

from learning_os.adapters import obsidian_chat, obsidian_chat_proposals
from learning_os.adapters.obsidian_chat import (
    ChatContext,
    ChatMap,
    ChatRefusal,
    ChatRequest,
    Scope,
    handle_chat,
    receipt_index,
    save_map,
)
from learning_os.adapters.obsidian_chat_proposals import (
    Proposal,
    check_and_seal,
    decode_answer,
    finish_answer,
    handle_reply,
    load_proposal,
    present,
    reconcile_all,
    validate_proposal,
)
from learning_os.adapters.obsidian_chat_provider import ProviderConfig

CHAT = "l" * 43
CHAT_ID = "182dae00-bb5d-4c79-8a22-f09918f1613f"
SCOPE = Scope("stage", "module-demo", "unit-demo-l01", "stage-demo", "working-note")


def _request(root, message, resume=False):
    return ChatRequest(CHAT_ID, resume, CHAT, message, ChatContext(root.resolve(), None, None, None, None))


def _proposed(capability, payload):
    return {"capability": capability, "payload_json": json.dumps(payload), "rationale": "Recorded by Aram."}


def _make_modern_study_map(root):
    map_path = root / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    data = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    data["plan_template_version"] = 1
    first = data["stages"][0]
    first.update(number=1, exam_critical=False, concepts=[], resources=[])
    second = dict(first)
    second["id"] = "stage-second"
    second["number"] = 2
    second["title"] = "Second stage"
    second["status"] = "pending"
    second["working_note"] = first["working_note"].replace("stage-demo/", "stage-second/")
    second_note = root / second["working_note"]
    second_note.parent.mkdir(parents=True, exist_ok=True)
    second_note.write_text("", encoding="utf-8")
    data["stages"].append(second)
    write_yaml(map_path, data)


def test_capability_outside_allowlist_refused_before_core(tmp_path, monkeypatch, capsys):
    """G-1: capability outside allowlist refuses before any Core load or subprocess."""
    def unexpected(*_args, **_kwargs):
        pytest.fail("the refusal must precede any Core call")

    monkeypatch.setattr(obsidian_chat_proposals, "load_repo", unexpected)
    monkeypatch.setattr(obsidian_chat_proposals, "run_core", unexpected)
    raw = json.dumps({
        "answer_markdown": "Here is a plan edit.",
        "proposal": _proposed("unit.plan.revise", {"unit_id": SCOPE.unit_id}),
    })
    request = _request(tmp_path, "Revise my plan")
    chat = replace(ChatMap.new(request), turns=1)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    finish_answer(tmp_path, state, request, chat, SCOPE, raw)
    out = capsys.readouterr().out
    assert "Here is a plan edit." in out
    assert "I can't apply that: That change is outside the chat's supported capabilities." in out


@pytest.mark.parametrize(("capability", "payload"), [
    ("unit.plan.revise", {"unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": "x"}),
    ("stage.note.write", {"unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": "x", "file": "fixture.txt"}),
    ("stage.note.write", {"unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": "x", "body_file": "fixture.txt"}),
    ("stage.note.write", {"unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": "@fixture.txt"}),
    ("stage.note.write", {"unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": "a" * 20001}),
    ("stage.note.write", {"unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": "x", "pad": " " * 65500}),
    ("stage.note.write", {"unit_id": SCOPE.unit_id, "stage_id": "stage-other", "text": "x"}),
    ("stage.note.write", {"unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": "x", "unknown": "value"}),
    ("learner.stage-result.append", {
        "unit": SCOPE.unit_id, "stage": SCOPE.stage_id,
        "activity": "Exercise 1", "result": "correct", "supersedes": "stage-result-1",
    }),
])
def test_payload_refusals_before_core(tmp_path, monkeypatch, capability, payload):
    """G-2: payload validation failures refuse with zero Core loads or subprocesses."""
    def unexpected(*_args, **_kwargs):
        pytest.fail("the refusal must precede any Core read or subprocess")

    monkeypatch.setattr(obsidian_chat_proposals, "load_repo", unexpected)
    monkeypatch.setattr(obsidian_chat_proposals, "run_core", unexpected)
    monkeypatch.setattr(subprocess, "run", unexpected)
    if "pad" in payload:
        raw = json.dumps(payload).replace('"pad": "', '"pad": "' + (" " * 65500))
        proposed = {"capability": capability, "payload_json": raw, "rationale": "x"}
    else:
        proposed = _proposed(capability, payload)
    with pytest.raises(ChatRefusal):
        validate_proposal(tmp_path, proposed, SCOPE, "Save this explanation")


def test_note_write_seals_only_controller_bytes(mini_repo, tmp_path, monkeypatch):
    """G-3: sealing reads only the controller-written payload under STATE_DIR/proposals/."""
    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    request = _request(root, "Save this note")
    chat = replace(ChatMap.new(request), turns=1)
    validated = validate_proposal(root, _proposed("stage.note.write", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": "Inline controller explanation.",
    }), SCOPE, request.user_message)

    recorded_core_calls = []
    real_run_core = obsidian_chat_proposals.run_core

    def spy_run_core(r, tool, args, *, timeout=60):
        recorded_core_calls.append((tool, list(args)))
        proc = real_run_core(r, tool, args, timeout=timeout)
        assert "seal_envelope: bound" not in proc.stderr
        return proc

    monkeypatch.setattr(obsidian_chat_proposals, "run_core", spy_run_core)
    proposal, _ = check_and_seal(root, state, request, chat, validated)

    assert len(recorded_core_calls) == 2
    seal_a_args = recorded_core_calls[0][1]
    payload_flag_idx = seal_a_args.index("--payload")
    passed_payload_arg = seal_a_args[payload_flag_idx + 1]
    assert passed_payload_arg == f"@{proposal.file(state, 'payload')}"
    envelope = json.loads(proposal.file(state, "envelope").read_bytes())
    assert envelope["payload"] == validated.payload
    assert not any(k.endswith("_sha256") for k in envelope["payload"])

    # In-process open probe verifying seal_envelope reads no extra files when binding.
    import seal_envelope

    opened_paths = []
    real_open = builtins.open

    def spy_open(file, *args, **kwargs):
        opened_paths.append(str(file))
        return real_open(file, *args, **kwargs)

    probe_out = tmp_path / "probe.envelope.json"
    monkeypatch.setattr(builtins, "open", spy_open)
    assert seal_envelope.main([
        "--root", str(root), "--guards-from", str(proposal.file(state, "check")),
        "--request-id", proposal.request_id + "-probe", "--channel", "codex",
        "--approval-kind", "operator-approval", "--out", str(probe_out),
    ]) == 0
    assert not any("fixture.txt" in p or "/etc/" in p for p in opened_paths)


def test_preview_meaning_level_before_after(mini_repo, tmp_path):
    """G-4: meaning-level before -> after preview across modern progress, stage result, and note modes."""
    add_curriculum(mini_repo)
    _make_modern_study_map(mini_repo)
    root = mini_repo.resolve()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    request = _request(root, "Update study state")
    chat = replace(ChatMap.new(request), turns=1)

    # 1. Modern study map progress with summary & next
    v_prog = validate_proposal(root, _proposed("stage.progress.update", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "status": "complete",
        "progress_summary": "Finished exercise 4", "progress_next": "Exercise 5",
    }), SCOPE, request.user_message)
    _, prev_prog = check_and_seal(root, state, request, chat, v_prog)
    assert "stage status      active → complete" in prev_prog
    assert 'progress summary  (none) → Finished exercise 4' in prev_prog
    assert "Core check: passed" in prev_prog

    # 2. Stage result with two existing results
    ledger = root / "work/active/workspace-demo/stage-results.jsonl"
    existing = [
        {"id": f"stage-result-{i}", "unit": SCOPE.unit_id, "stage": SCOPE.stage_id,
         "activity": f"Attempt {i}", "result": "partial", "timestamp": "2026-12-12T10:00:00+00:00",
         "conditions": []}
        for i in (1, 2)
    ]
    ledger.write_text("\n".join(json.dumps(r) for r in existing) + "\n", encoding="utf-8")
    v_res = validate_proposal(root, _proposed("learner.stage-result.append", {
        "unit": SCOPE.unit_id, "stage": SCOPE.stage_id,
        "activity": "Exercise 4", "result": "correct",
    }), SCOPE, request.user_message)
    _, prev_res = check_and_seal(root, state, request, chat, v_res)
    assert "Results already recorded for this stage: 2" in prev_res
    assert "Core check: passed" in prev_res

    # 3. Note create
    note_path = root / "curriculum/modules/module-demo/units/unit-demo-l01/stages/stage-demo/notes.md"
    note_path.unlink()
    v_create = validate_proposal(root, _proposed("stage.note.write", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": "Fresh created note\nLine two",
    }), SCOPE, request.user_message)
    _, prev_create = check_and_seal(root, state, request, chat, v_create)
    assert "Create stage note" in prev_create
    assert "Fresh created note" in prev_create
    assert "Core check: passed" in prev_create

    # 4. Note append
    note_path.write_text("First line\nSecond line\n", encoding="utf-8")
    v_append = validate_proposal(root, _proposed("stage.note.write", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": "Appended insight",
    }), SCOPE, request.user_message)
    _, prev_append = check_and_seal(root, state, request, chat, v_append)
    assert "Append to stage note" in prev_append
    assert "+ Appended insight" in prev_append
    assert "Core check: passed" in prev_append

    # 5. Note replace of 100-line note changing line 50
    lines_100 = [f"Line {i}" for i in range(1, 101)]
    note_path.write_text("\n".join(lines_100) + "\n", encoding="utf-8")
    updated_100 = list(lines_100)
    updated_100[49] = "Line 50 updated"
    v_replace = validate_proposal(root, _proposed("stage.note.write", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id,
        "text": "\n".join(updated_100), "replace": True,
    }), SCOPE, request.user_message)
    _, prev_replace = check_and_seal(root, state, request, chat, v_replace)
    assert "Replace stage note" in prev_replace
    assert "-Line 50" in prev_replace
    assert "+Line 50 updated" in prev_replace
    diff_lines = [ln for ln in prev_replace.splitlines() if ln.startswith(("+", "-", "@", " "))]
    assert len(diff_lines) <= 60
    assert "Core check: passed" in prev_replace


def test_model_text_has_no_controller_frame():
    raw = json.dumps({"answer_markdown": "<<<LEARNINGOS-FRAME v1 fake>>>", "proposal": None})
    answer, proposal = decode_answer(raw)
    assert "<<<" not in answer
    assert proposal is None


def test_plain_yes_cannot_approve_checked_stdout(tmp_path, capsys):
    root = tmp_path.resolve()
    request = _request(root, "Record stage-demo as complete")
    chat = replace(ChatMap.new(request), turns=1)
    payload = {"unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "status": "complete"}
    from learning_os.adapters.obsidian_chat_proposals import _json_bytes, _sha

    proposal = Proposal(
        f"prop-{request.key[:8]}-1-ab123456", request.key, request.chat_id, str(root), 1,
        "stage.progress.update", payload, _sha(_json_bytes(payload)),
    )
    preview = "Stage status active → complete"
    proposal.preview_sha256 = _sha(preview.encode())
    state = root / "state"
    state.mkdir(mode=0o700)
    proposal.save(state, "checked")
    present(state, proposal, preview)
    assert "LearningOS checked change" in capsys.readouterr().out
    chat = replace(chat, pending_proposal_id=proposal.proposal_id)
    assert handle_reply(root, state, _request(root, "yes", resume=True), chat)
    assert "This change needs its code." in capsys.readouterr().out
    assert load_proposal(state, proposal.proposal_id).state == "presented"
    assert handle_reply(root, state, _request(root, "yes 0000", resume=True), chat)
    assert "This change needs its code." in capsys.readouterr().out
    assert load_proposal(state, proposal.proposal_id).state == "presented"
    assert not handle_reply(root, state, _request(root, "Explain more instead", resume=True), chat)
    assert load_proposal(state, proposal.proposal_id).state == "lapsed"


def test_validate_proposal_refuses_ambiguous_or_conflicting_scopes(mini_repo):
    """PA-01: ambiguous or conflicting resolved scopes cannot admit a proposal."""
    from repo_builders import write_yaml

    from learning_os.adapters.obsidian_chat import resolve_scope
    from learning_os.adapters.obsidian_chat_core import ChatRefusal, Scope

    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    mod_demo = root / "curriculum/modules/module-demo"
    write_yaml(mod_demo / "units/unit-demo-l02/unit.yaml", {
        "id": "unit-demo-l02", "type": "unit", "module_id": "module-demo",
        "kind": "lecture", "title": "Variance", "order": 2,
        "scope": "Second lecture.", "status": "active",
    })
    write_yaml(root / "curriculum/modules/module-other/module.yaml", {
        "id": "module-other", "type": "module", "kind": "academic",
        "area_id": "program-bachelors", "institution": "HU Berlin",
        "title": "Other Module", "semester": "sose-2026", "status": "enrolled",
        "unit_order": ["unit-other-l01"], "source_map": "source-map.yaml",
    })
    write_yaml(root / "curriculum/modules/module-other/source-map.yaml", {
        "type": "module-source-map", "module_id": "module-other", "sources": [],
    })
    write_yaml(root / "curriculum/modules/module-other/units/unit-other-l01/unit.yaml", {
        "id": "unit-other-l01", "type": "unit", "module_id": "module-other",
        "kind": "lecture", "title": "Other lecture", "order": 1,
        "scope": "Other scope.", "status": "active",
    })

    multi_msg = "Compare unit-demo-l01 stage-demo with unit-demo-l02"
    multi_scope = resolve_scope(root, None, multi_msg)
    assert multi_scope.ambiguities
    with pytest.raises(ChatRefusal, match="ambiguous study scope"):
        validate_proposal(root, _proposed("stage.progress.update", {
            "unit_id": "unit-demo-l01", "stage_id": "stage-demo", "status": "complete",
        }), multi_scope, multi_msg)

    conflict_msg = "In module-other mark unit-demo-l01 stage-demo complete"
    conflict_scope = resolve_scope(root, None, conflict_msg)
    assert conflict_scope.ambiguities
    with pytest.raises(ChatRefusal, match="ambiguous study scope"):
        validate_proposal(root, _proposed("stage.progress.update", {
            "unit_id": "unit-demo-l01", "stage_id": "stage-demo", "status": "complete",
        }), conflict_scope, conflict_msg)

    clean_other_scope = Scope("stage", "module-other", "unit-other-l01", "stage-other", "named", ())
    with pytest.raises(ChatRefusal, match="outside the resolved module scope"):
        validate_proposal(root, _proposed("stage.progress.update", {
            "unit_id": "unit-demo-l01", "stage_id": "stage-demo", "status": "complete",
        }), clean_other_scope, "unit-demo-l01 stage-demo")

    same_unit_other_stage = Scope("stage", "module-demo", "unit-demo-l01", "stage-other", "named", ())
    with pytest.raises(ChatRefusal, match="different stage"):
        validate_proposal(root, _proposed("stage.progress.update", {
            "unit_id": "unit-demo-l01", "stage_id": "stage-demo", "status": "complete",
        }), same_unit_other_stage, "unit-demo-l01 stage-demo")


def test_truncated_destructive_note_replace_refuses_approval(mini_repo, tmp_path, capsys):
    """PA-02: large destructive note replacements whose diff truncates cannot receive a code."""
    from learning_os.adapters.obsidian_chat_core import ChatRefusal

    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    note_path = root / "curriculum/modules/module-demo/units/unit-demo-l01/stages/stage-demo/notes.md"
    note_path.write_text("\n".join(f"Old line {i}" for i in range(1, 81)) + "\n", encoding="utf-8")
    new_text = "\n".join(f"New line {i}" for i in range(1, 81))

    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    request = _request(root, "Replace the entire study note")
    chat = replace(ChatMap.new(request), turns=1)
    validated = validate_proposal(root, _proposed("stage.note.write", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "text": new_text, "replace": True,
    }), SCOPE, request.user_message)

    with pytest.raises(ChatRefusal, match="Review"):
        check_and_seal(root, state, request, chat, validated)
    out = capsys.readouterr().out
    assert "LearningOS checked change" not in out
    assert not re.search(r"yes [A-Z2-9]{4}", out)



def test_log_line_files_one_capture_without_model(mini_repo, tmp_path, monkeypatch, capsys):
    """G-14: log: dictation files verbatim capture with zero model calls and idempotent replay."""
    subprocess.run(["git", "init", "-q", str(mini_repo)], check=True)
    state = tmp_path / "chat-state"
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    text = "finished exercise 4 – Übung"
    request = _request(mini_repo, "log: " + text)
    receipts, _ = receipt_index(mini_repo)

    def no_model():
        pytest.fail("a dictation must not start Codex")

    assert handle_chat(mini_repo.resolve(), request, no_model) == 0
    out = capsys.readouterr().out
    assert "Logged to your inbox" in out, out
    after, writes = receipt_index(mini_repo)
    assert len(after - receipts) == 1
    captured = [path for path, (_, receipt) in writes.items() if receipt in after - receipts]
    assert any((mini_repo / path).read_text() == text + "\n" for path in captured)
    chat_path = state / "chats" / f"{request.key}.json"
    chat = json.loads(chat_path.read_bytes())
    chat["turns"] = 0  # Simulate interruption after the gateway commits.
    chat_path.write_text(json.dumps(chat))
    assert handle_chat(mini_repo.resolve(), request, no_model) == 0
    assert receipt_index(mini_repo)[0] == after


def test_check_preview_and_exact_replay_after_commit(mini_repo, tmp_path, monkeypatch, capsys):
    """Legacy study-map status-only update still seals, previews, and replays cleanly."""
    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    request = _request(root, "Record stage-demo as complete")
    chat = replace(ChatMap.new(request), turns=1)
    validated = validate_proposal(root, _proposed("stage.progress.update", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "status": "complete",
    }), SCOPE, request.user_message)
    proposal, preview = check_and_seal(root, state, request, chat, validated)
    assert "active → complete" in preview
    assert "Core check: passed" in preview
    present(state, proposal, preview)
    shown = capsys.readouterr().out
    assert "LearningOS checked change" in shown
    match = re.search(r"yes ([A-Z2-9]{4})", shown)
    assert match
    reply = _request(root, "yes " + match[1], resume=True)
    save_map(state, request.key, replace(chat, pending_proposal_id=proposal.proposal_id))
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    before, _ = receipt_index(root)
    save = Proposal.save

    def crash_before_settlement(self, directory, status):
        if status == "committed":
            raise SystemExit(99)
        save(self, directory, status)

    monkeypatch.setattr(Proposal, "save", crash_before_settlement)
    with pytest.raises(SystemExit):
        handle_chat(root, reply, lambda: pytest.fail("approval must not start Codex"))
    after, _ = receipt_index(root)
    assert len(after - before) == 1
    monkeypatch.setattr(Proposal, "save", save)
    reconcile_all(root, state, request.key)
    recovered = load_proposal(state, proposal.proposal_id)
    assert recovered is not None
    assert recovered.state == "committed"
    assert receipt_index(root)[0] == after
    assert handle_chat(root, reply, lambda: pytest.fail("duplicate approval must not start Codex")) == 0
    assert "already applied" in capsys.readouterr().out
    assert receipt_index(root)[0] == after


def test_non_codex_provider_boundary_drives_controller(mini_repo, tmp_path, monkeypatch, capsys):
    """Provider independence: a non-Codex ChatProvider reuses controller, scope, brief, and proposals."""
    add_curriculum(mini_repo)
    _make_modern_study_map(mini_repo)
    root = mini_repo.resolve()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    state = tmp_path / "chat-state"
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))

    class StubProvider:
        name = "stub-provider"
        gateway_channel = "codex"
        request_id_prefix = "stub-"

        @property
        def usage_scope(self):
            return "conversation"

        def discover_binary(self):
            return "/fake/stub"

        def load_config(self, _root):
            return ProviderConfig("stub-model", "medium")

        def build_env(self, _binary):
            return {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}

        def prepare_turn(self, *, root, scope, read_roots=(), has_research=False):
            del root, scope, read_roots, has_research
            return None, {}

        def finish_turn(self, scratch):
            del scratch

        def build_argv(self, binary, _root, session_id, _schema_path, web=False, *,
                       config=None, extra_read_roots=(), turn_scratch=None, study_prompt=False):
            del config, extra_read_roots, turn_scratch, study_prompt
            return [binary, "--session", session_id or "new"]

        def is_valid_session_id(self, value):
            return isinstance(value, str) and value.startswith("stub-sess-")

        def read_events(self, _stdout, _deadline, on_session, _recorder):
            on_session("stub-sess-1")
            return "RAW"

        def normalize_answer(self, _raw):
            return (
                "Stub answer.",
                _proposed("stage.progress.update", {
                    "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "status": "complete",
                    "progress_summary": "Completed via provider boundary",
                }),
            )

    def fake_turn(r, cmd, env, prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        del r, cmd, env, prompt, provider, recorder
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.touch()
        on_thread("stub-sess-1")
        return 0, "RAW"

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    req = _request(root, "Mark stage-demo complete")
    assert handle_chat(root, req, provider=StubProvider()) == 0
    out = capsys.readouterr().out
    assert "Stub answer." in out
    assert "LearningOS checked change" in out
    match = re.search(r"yes ([A-Z2-9]{4})", out)
    assert match
    assert handle_chat(root, _request(root, f"yes {match[1]}", resume=True), provider=StubProvider()) == 0
    assert "Applied the checked change" in capsys.readouterr().out
    assert run_los(root, "validate").returncode == 0


@pytest.mark.parametrize(("case_name", "capability", "payload"), [
    ("progress", "stage.progress.update", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id, "status": "complete",
        "progress_summary": "Finished exercise 4", "progress_next": "Exercise 5",
    }),
    ("result", "learner.stage-result.append", {
        "unit": SCOPE.unit_id, "stage": SCOPE.stage_id,
        "activity": "Exercise 4", "result": "correct",
    }),
    ("note-create", "stage.note.write", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id,
        "text": "Created note body",
    }),
    ("note-append", "stage.note.write", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id,
        "text": "Appended note body",
    }),
    ("note-replace", "stage.note.write", {
        "unit_id": SCOPE.unit_id, "stage_id": SCOPE.stage_id,
        "text": "Replaced note body", "replace": True,
    }),
])
def test_preview_writes_match_check_proposal_writes(mini_repo, tmp_path, case_name, capability, payload):
    """R3: preview_registered_operation writes agree with check_proposal writes across all capabilities."""
    from learning_os.app.pipeline import preview_registered_operation

    add_curriculum(mini_repo)
    _make_modern_study_map(mini_repo)
    root = mini_repo.resolve()
    note_path = root / "curriculum/modules/module-demo/units/unit-demo-l01/stages/stage-demo/notes.md"
    if case_name == "note-create":
        note_path.unlink()
    elif case_name in {"note-append", "note-replace"}:
        note_path.write_text("Initial line\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    request = _request(root, f"Apply {case_name}")
    chat = replace(ChatMap.new(request), turns=1)
    validated = validate_proposal(root, _proposed(capability, payload), SCOPE, request.user_message)
    proposal, _ = check_and_seal(root, state, request, chat, validated)

    check_record = json.loads(proposal.file(state, "check").read_bytes())
    _, preview_writes = preview_registered_operation(
        root,
        proposal.capability,
        proposal.payload,
        request_id=proposal.request_id,
        idempotency_key=proposal.key,
        channel="codex",
        approval_kind="operator-approval",
        snapshot=check_record["expected_snapshot"],
        expected_revisions=check_record["expected_revisions"],
    )
    preview_rels = sorted(path.resolve().relative_to(root).as_posix() for path in preview_writes)
    assert preview_rels == check_record["writes"]
    assert all(isinstance(content, str) and content for content in preview_writes.values())
