"""U5: the zero-model /status command and provider-reported usage (C-04)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from repo_builders import add_curriculum

from learning_os.adapters import obsidian_chat
from learning_os.adapters.obsidian_chat import ChatRequest, handle_chat
from learning_os.adapters.obsidian_chat_core import ChatContext, controller_message
from learning_os.adapters.obsidian_chat_provider import (
    TURN_USAGE,
    read_codex_events,
    reported_usage,
)

THREAD = "22222222-2222-4222-8222-222222222222"


def _world(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    add_curriculum(mini_repo)
    world = mini_repo.resolve()
    cfg = world / ".codex" / "config.toml"
    cfg.parent.mkdir(mode=0o755, exist_ok=True)
    cfg.write_bytes((Path(__file__).resolve().parents[1] / ".codex" / "config.toml").read_bytes())
    for command in (["git", "init", "-q"], ["git", "config", "user.email", "test@example.invalid"],
                    ["git", "config", "user.name", "Test"], ["git", "add", "."],
                    ["git", "commit", "-q", "-m", "baseline"]):
        subprocess.run(command, cwd=world, check=True)
    state_dir = tmp_path / "chat-state"
    state_dir.mkdir(mode=0o700)
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    return world, state_dir


def _request(root: Path, message: str, *, chat_id: str = "chat-u5-status", resume: bool = False) -> ChatRequest:
    return ChatRequest(chat_id, resume, "0" * 16, message, ChatContext(root, None, None, None, None))


def _fake_codex(tmp_path: Path) -> tuple[Path, Path]:
    """A stand-in Codex that answers and reports cumulative usage, logging every launch."""
    binary = tmp_path / "codex-usage-fixture"
    log = tmp_path / "launches.log"
    binary.write_text(f"""#!{sys.executable}
import json, sys
argv = sys.argv[1:]
if argv == ["--version"]:
    print("codex-cli 0.177.4")
    sys.exit(0)
sys.stdin.read()
with open({str(log)!r}, "a") as out:
    out.write("launch\\n")
launches = sum(1 for _ in open({str(log)!r}))
print(json.dumps({{"type": "thread.started", "thread_id": {THREAD!r}}}), flush=True)
item = {{"type": "agent_message", "text": json.dumps({{"answer_markdown": "Answer", "proposal": None}})}}
print(json.dumps({{"type": "item.completed", "item": item}}), flush=True)
usage = {{"input_tokens": 80 + 120 * (launches - 1), "cached_input_tokens": 64 * launches,
          "output_tokens": 7 * launches, "reasoning_output_tokens": True}}
print(json.dumps({{"type": "turn.completed", "usage": usage}}), flush=True)
""")
    binary.chmod(0o700)
    return binary, log


def _launches(log: Path) -> int:
    return len(log.read_text().splitlines()) if log.exists() else 0


def test_status_is_a_controller_command() -> None:
    assert controller_message("/status")
    assert controller_message("/STATUS.")
    assert not controller_message("/status please")


def test_reported_usage_keeps_bounded_integer_counters() -> None:
    assert reported_usage({"input_tokens": 5, "cached_input_tokens": 0, "flag": True,
                           "neg": -1, "text": "7", "float": 1.5}) == {"cached_input_tokens": 0, "input_tokens": 5}
    assert reported_usage({"flag": True}) is None
    assert reported_usage([1, 2]) is None
    assert reported_usage({f"k{i}": i for i in range(17)}) is None


def test_codex_reader_records_turn_completed_usage() -> None:
    read_fd, write_fd = os.pipe()
    events = [
        {"type": "thread.started", "thread_id": THREAD},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
        {"type": "turn.completed", "usage": {"input_tokens": 449712, "cached_input_tokens": 406656,
                                              "output_tokens": 2541, "reasoning_output_tokens": 320}},
    ]
    os.write(write_fd, "".join(json.dumps(event) + "\n" for event in events).encode())
    os.close(write_fd)
    seen: list[object] = []
    token = TURN_USAGE.set(None)
    try:
        with os.fdopen(read_fd, "rb", buffering=0) as stream:
            import time
            answer = read_codex_events(stream, time.monotonic() + 5, seen.append)
        assert answer == "done" and seen == [THREAD]
        assert TURN_USAGE.get() == {"cached_input_tokens": 406656, "input_tokens": 449712,
                                    "output_tokens": 2541, "reasoning_output_tokens": 320}
    finally:
        TURN_USAGE.reset(token)


def test_status_runs_no_model_reports_usage_and_forgets_it_on_reset(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    world, state_dir = _world(mini_repo, tmp_path, monkeypatch)
    binary, log = _fake_codex(tmp_path)

    def find() -> str:
        return str(binary)

    assert handle_chat(world, _request(world, "/status"), find) == 0
    fresh = capsys.readouterr().out
    assert _launches(log) == 0
    assert "no model ran" in fresh
    assert "- Provider: codex; no conversation yet" in fresh
    assert "- Pending proposal: none" in fresh
    assert "- Provider usage: none reported yet" in fresh
    assert "- Semantic index: " in fresh and "- Private research memory: " in fresh

    assert handle_chat(world, _request(world, "Explain this"), find) == 0
    assert handle_chat(world, _request(world, "And this?", resume=True), find) == 0
    capsys.readouterr()
    assert _launches(log) == 2
    head = subprocess.run(["git", "status", "--porcelain"], cwd=world, capture_output=True, text=True).stdout

    assert handle_chat(world, _request(world, "/status", resume=True), find) == 0
    out = capsys.readouterr().out
    assert _launches(log) == 2, "/status must not launch the model"
    assert f"- Provider: codex; conversation {THREAD[:8]}, 2 turn(s)" in out
    assert ("cumulative for this conversation: cached_input_tokens 128, input_tokens 200, "
            "output_tokens 14; the last turn added 120 input tokens over all its calls") in out
    assert "not the context size of a single call" in out
    assert "reasoning_output_tokens" not in out  # a boolean is not a counter
    assert str(world) not in out and str(state_dir) not in out and str(tmp_path) not in out
    assert subprocess.run(["git", "status", "--porcelain"], cwd=world, capture_output=True,
                          text=True).stdout == head
    assert not list((state_dir / "research-view").rglob("VIEW.json"))

    assert handle_chat(world, _request(world, "/reset", resume=True), find) == 0
    assert handle_chat(world, _request(world, "/status", resume=True), find) == 0
    after = capsys.readouterr().out
    assert "no conversation yet" in after and "none reported yet" in after
    assert not (state_dir / "usage" / f"{_request(world, '').key}.json").exists()
    assert _launches(log) == 2


def test_status_shows_only_this_chats_pending_proposal(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    world, _state_dir = _world(mini_repo, tmp_path, monkeypatch)
    response = json.dumps({
        "answer_markdown": "Prepared the status change.",
        "proposal": {"capability": "module.status.update", "rationale": "Aram asked.",
                     "payload_json": json.dumps({"module_id": "module-demo", "status": "paused"})},
    })

    def fake_turn(root, cmd, env, prompt, stderr_path, on_thread, *, provider=None):  # type: ignore[no-untyped-def]
        del root, cmd, env, prompt, provider
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("", encoding="utf-8")
        on_thread(THREAD)
        return 0, response

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)
    owner = _request(world, "Pause module-demo.", chat_id="chat-owner")
    assert handle_chat(world, owner, lambda: "/fake/codex") == 0
    assert "Reply `yes " in capsys.readouterr().out

    assert handle_chat(world, _request(world, "/status", chat_id="chat-owner", resume=True), lambda: "/fake/codex") == 0
    mine = capsys.readouterr().out
    assert "- Pending proposal: module.status.update, presented (reply with its code" in mine
    assert handle_chat(world, _request(world, "/status", chat_id="chat-other"), lambda: "/fake/codex") == 0
    assert "- Pending proposal: none" in capsys.readouterr().out


@pytest.mark.parametrize(("index", "model", "runtime", "expected"), [
    ("current", True, True, "current: `--mode hybrid` is available"),
    ("missing", True, True, "missing: `--mode hybrid` falls back to lexical (index missing)"),
    ("current", False, True, "current: `--mode hybrid` falls back to lexical (model missing)"),
    ("stale", False, False,
     "stale: `--mode hybrid` falls back to lexical (index stale, model missing, runtime not installed)"),
])
def test_semantic_status_discloses_the_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, index: str, model: bool, runtime: bool, expected: str,
) -> None:
    folder = tmp_path / "model"
    folder.mkdir()
    if model:
        for name in ("model.onnx", "tokenizer.json"):
            (folder / name).write_bytes(b"x")
    monkeypatch.setattr(obsidian_chat, "open_semantic_index", lambda root: (index, None))
    monkeypatch.setattr(obsidian_chat, "model_dir", lambda: folder)
    monkeypatch.setattr(obsidian_chat.importlib.util, "find_spec",
                        lambda name: object() if runtime else None)
    assert obsidian_chat._semantic_status(tmp_path) == expected


def _read_raw(raw: bytes, reader=None) -> tuple[str, list[object], str | None]:
    """Run a provider reader over raw stream bytes; return answer, sessions, outcome."""
    import time

    from learning_os.adapters.obsidian_chat_provider import TURN_OUTCOME

    reader = reader or read_codex_events
    read_fd, write_fd = os.pipe()
    os.write(write_fd, raw)
    os.close(write_fd)
    seen: list[object] = []
    usage_token, outcome_token = TURN_USAGE.set(None), TURN_OUTCOME.set(None)
    try:
        with os.fdopen(read_fd, "rb", buffering=0) as stream:
            answer = reader(stream, time.monotonic() + 5, seen.append)
        return answer, seen, TURN_OUTCOME.get()
    finally:
        TURN_OUTCOME.reset(outcome_token)
        TURN_USAGE.reset(usage_token)


def _lines(*events: object) -> bytes:
    return "".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in events).encode()


_STARTED = {"type": "thread.started", "thread_id": THREAD}
_ANSWER = {"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}}


def test_codex_turn_is_complete_only_with_turn_completed() -> None:
    """#115: exit 0 is not completion; the reader names what was missing."""
    answer, _seen, outcome = _read_raw(_lines(_STARTED, _ANSWER, {"type": "turn.completed"}))
    assert (answer, outcome) == ("partial", "completed")
    _answer, _seen, outcome = _read_raw(_lines(_STARTED, _ANSWER))
    assert outcome == "Codex ended its output before turn.completed"
    for failure in ({"type": "turn.failed", "error": {"message": "x"}}, {"type": "error", "message": "x"}):
        _answer, _seen, outcome = _read_raw(_lines(_STARTED, _ANSWER, failure, {"type": "turn.completed"}))
        assert outcome == f"Codex reported {failure['type']}"


def test_codex_reader_delivers_a_final_line_without_newline() -> None:
    """#115: stdout closing right after the last event still delivers it."""
    raw = _lines(_STARTED, _ANSWER) + json.dumps({"type": "turn.completed"}).encode()
    _answer, _seen, outcome = _read_raw(raw)
    assert outcome == "completed"


def test_codex_reader_refuses_duplicate_keys() -> None:
    """#123: a duplicated key makes an event unreadable, never "last key wins"."""
    other = "11111111-1111-4111-8111-111111111111"
    spoofed = f'{{"type": "thread.started", "thread_id": "{THREAD}", "thread_id": "{other}"}}'
    double_terminal = '{"type": "turn.failed", "type": "turn.completed"}'
    answer, seen, outcome = _read_raw(_lines(spoofed, _ANSWER, double_terminal))
    assert seen == [] and answer == "partial"
    assert outcome == "Codex ended its output before turn.completed"


def test_claude_turn_is_complete_only_with_a_result_event() -> None:
    from learning_os.adapters.obsidian_chat_provider_claude import read_claude_events

    init = {"type": "system", "subtype": "init", "session_id": THREAD}
    result = {"type": "result", "subtype": "success", "is_error": False, "session_id": THREAD,
              "structured_output": {"answer_markdown": "ok", "proposal": None}}
    answer, _seen, outcome = _read_raw(_lines(init) + json.dumps(result).encode(), read_claude_events)
    assert outcome == "completed" and json.loads(answer)["answer_markdown"] == "ok"
    _answer, _seen, outcome = _read_raw(_lines(init), read_claude_events)
    assert outcome == "Claude Code ended its output before its result event"
    duplicated = (f'{{"type": "result", "subtype": "success", "is_error": false, "session_id": "{THREAD}", '
                  '"structured_output": {"answer_markdown": "a", "answer_markdown": "b"}}')
    answer, _seen, outcome = _read_raw(_lines(init, duplicated), read_claude_events)
    assert answer == "" and outcome == "Claude Code ended its output before its result event"


@pytest.mark.parametrize(("outcome", "answer", "advances", "message", "presented", "no_answer"), [
    ("completed", '{"answer_markdown": "Answer", "proposal": null}', True, "Explain", False, False),
    ("completed", "", False, "Explain", False, True),
    ("completed", '{"answer_markdown": "", "proposal": null}', False, "Explain", False, True),
    ("completed", '{"answer_markdown": "   ", "proposal": null}', False, "Explain", False, False),
    ("completed", json.dumps({
        "answer_markdown": "",
        "proposal": {
            "capability": "stage.progress.update",
            "payload_json": json.dumps({
                "unit_id": "unit-demo-l01", "stage_id": "stage-demo", "status": "complete",
            }),
            "rationale": "Completed by the learner.",
        },
    }), True, "Mark unit-demo-l01 stage-demo complete", True, False),
    ("Codex ended its output before turn.completed", "partial", False, "Explain", False, False),
])
def test_brief_advances_only_on_a_completed_turn_with_an_answer(
    mini_repo, tmp_path, monkeypatch, capsys, outcome, answer, advances, message, presented, no_answer,
) -> None:
    """#115/#R01: an incomplete turn shows no answer and keeps the brief state; a
    completed turn advances it only when its decoded answer has text or a proposal
    (an empty structured answer reports "(no answer text)" and keeps the brief;
    a proposal-only turn advances because the preview and pending id were saved)."""
    from learning_os.adapters.obsidian_chat_core import load_map
    from learning_os.adapters.obsidian_chat_provider import TURN_OUTCOME

    root, state = _world(mini_repo, tmp_path, monkeypatch)

    def fake_turn(_root, _cmd, _env, _prompt, _stderr, on_thread, *, provider=None):
        on_thread(THREAD)
        TURN_OUTCOME.set(outcome)
        return 0, answer

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)
    request = _request(root, message)
    status = handle_chat(root, request, lambda: "/fake/codex")
    out = capsys.readouterr().out
    saved = load_map(state, request)
    assert saved is not None
    assert (saved.last_brief_inputs is not None) is advances
    if outcome != "completed":
        assert status == 2 and "did not complete" in out and "partial" not in out
    else:
        assert status == 0
    if no_answer:
        assert "(no answer text)" in out
    assert ("LearningOS checked change" in out) is presented
    assert (saved.pending_proposal_id is not None) is presented


def test_unfinished_provider_recovers_only_current_usage(mini_repo, tmp_path, monkeypatch, capsys):
    from datetime import UTC, datetime

    from learning_os.adapters.obsidian_chat_provider import CodexProvider

    root, state = _world(mini_repo, tmp_path, monkeypatch)
    binary, log = _fake_codex(tmp_path)
    # Force EOF before turn.completed. The rollout has both older and current counts.
    script = binary.read_text().split('print(json.dumps({"type": "turn.completed"')[0]
    day = tmp_path / ".codex/sessions" / datetime.now().strftime("%Y/%m/%d")
    day.mkdir(parents=True)
    path = day / f"rollout-test-{THREAD}.jsonl"
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": THREAD}}) + "\n")
    binary.write_text(
        script
        + f"""
from datetime import datetime, timezone
with open({str(path)!r}, "a") as out:
    for count in (45, 70):
        print(json.dumps({{"type": "event_msg", "timestamp": datetime.now(timezone.utc).isoformat(),
                          "payload": {{"type": "token_count", "info": {{"total_token_usage":
                            {{"input_tokens": count, "secret": 99}}}}}}}}), file=out)
    out.write('{{"type":')
"""
    )
    build = CodexProvider.build_env
    monkeypatch.setattr(
        CodexProvider, "build_env", lambda self, b: dict(build(self, b), HOME=str(tmp_path))
    )
    req = _request(root, "Explain")
    assert handle_chat(root, req, lambda: str(binary)) == 2
    assert "did not complete" in capsys.readouterr().out
    data = json.loads((state / "usage" / f"{req.key}.json").read_bytes())
    assert data["incomplete"] is True and data["reported"] == {"input_tokens": 70}
    assert handle_chat(root, _request(root, "/status", resume=True)) == 0
    report = capsys.readouterr().out
    assert "incomplete turn" in report and "input_tokens 70" in report and _launches(log) == 1
    assert (
        obsidian_chat._rollout_usage(str(tmp_path), THREAD, datetime.now(UTC).timestamp()) is None
    )
    path.write_bytes(path.read_bytes().replace(THREAD.encode(), b"wrong-thread"))
    assert obsidian_chat._rollout_usage(str(tmp_path), THREAD, 0) is None


def _write_rollout(home: Path, started: float, events: list[dict[str, object]]) -> None:
    """THREAD is a UUIDv4, so its rollout is filed under the turn's start day."""
    day = home / ".codex/sessions" / datetime.fromtimestamp(started).strftime("%Y/%m/%d")
    day.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "session_meta", "payload": {"id": THREAD}}, *events]
    (day / f"rollout-test-{THREAD}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def _at(started: float, seconds: float) -> str:
    return datetime.fromtimestamp(started + seconds, UTC).isoformat()


def _turn_started(started: float, seconds: float) -> dict[str, object]:
    return {"type": "event_msg", "timestamp": _at(started, seconds), "payload": {"type": "task_started"}}


def _counter(started: float, seconds: float, total: int) -> dict[str, object]:
    """``event_msg.token_count``: written once the response's tool call has finished."""
    return {
        "type": "event_msg",
        "timestamp": _at(started, seconds),
        "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": total}}},
    }


def _record(started: float, seconds: float, total: int, thread: str = THREAD) -> dict[str, object]:
    """``token_usage_record``: written as the response ends, before its tool call runs."""
    return {
        "type": "token_usage_record",
        "timestamp": _at(started, seconds),
        "payload": {
            "thread_id": thread,
            "usage": {"input_tokens": 1},
            "thread_token_usage": {"input_tokens": total, "total_tokens": total + 1},
        },
    }


# The 2026-12-18 step-7 rollout: the record for 271,949 landed 8.62 s before its counter.
@pytest.mark.parametrize("late_counter", [False, True])
def test_rollout_usage_reads_the_record_before_its_late_counter(tmp_path, late_counter):
    started = datetime.now(UTC).timestamp() - 60
    events = [
        _turn_started(started, 1),
        _record(started, 2, 229_362),
        _counter(started, 3, 229_362),
        _record(started, 4, 271_949),
    ]
    if late_counter:
        events.append(_counter(started, 12.62, 271_949))
    _write_rollout(tmp_path, started, events)
    usage = obsidian_chat._rollout_usage(str(tmp_path), THREAD, started)
    assert usage == {"input_tokens": 271_949}


def test_rollout_usage_reads_a_first_response_with_no_counter_yet(tmp_path):
    started = datetime.now(UTC).timestamp() - 60
    _write_rollout(tmp_path, started, [_turn_started(started, 1), _record(started, 2, 13_737)])
    assert obsidian_chat._rollout_usage(str(tmp_path), THREAD, started) == {"input_tokens": 13_737}


def test_rollout_usage_ignores_a_prior_turn_and_another_thread(tmp_path):
    started = datetime.now(UTC).timestamp() - 60
    earlier = [_record(started, -30, 500), _counter(started, -29, 500)]
    # A prior turn's accounting is not this turn's, with or without this turn's start marker.
    _write_rollout(tmp_path, started, earlier)
    assert obsidian_chat._rollout_usage(str(tmp_path), THREAD, started) is None
    _write_rollout(tmp_path, started, [*earlier, _turn_started(started, 1)])
    assert obsidian_chat._rollout_usage(str(tmp_path), THREAD, started) is None
    # Another thread's record is skipped, never mistaken for this conversation's.
    other = "33333333-3333-4333-8333-333333333333"
    current = [_turn_started(started, 1), _record(started, 2, 900), _record(started, 3, 999, other)]
    _write_rollout(tmp_path, started, [*earlier, *current])
    assert obsidian_chat._rollout_usage(str(tmp_path), THREAD, started) == {"input_tokens": 900}


@pytest.mark.parametrize("exit_kind", ["error", "timeout", "before-thread"])
def test_failed_turn_records_known_or_unavailable_usage(
    mini_repo, tmp_path, monkeypatch, capsys, exit_kind
):
    root, state = _world(mini_repo, tmp_path, monkeypatch)

    def fake_turn(_root, _cmd, _env, _prompt, _stderr, on_thread, *, provider=None):
        if exit_kind == "before-thread":
            raise OSError("provider unavailable")
        on_thread(THREAD)
        TURN_USAGE.set({"input_tokens": 55})
        if exit_kind == "timeout":
            raise subprocess.TimeoutExpired("stub", 1)
        return 1, ""

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)
    req = _request(root, "Explain")
    assert handle_chat(root, req, lambda: "/fake/codex") != 0
    data = json.loads((state / "usage" / f"{req.key}.json").read_bytes())
    assert data["incomplete"] is True
    assert handle_chat(root, _request(root, "/status", resume=True)) == 0
    report = capsys.readouterr().out
    assert "incomplete turn" in report
    assert ("unavailable" if exit_kind == "before-thread" else "input_tokens 55") in report


def test_interrupted_managed_turn_records_its_usage_and_cleans_up(
    mini_repo, tmp_path, monkeypatch
):
    """Both branches together: a managed-PDF turn killed during a tool call keeps the usage of
    its last response and still removes its scratch folder and releases its research view."""
    from learning_os.adapters.obsidian_chat_provider import CodexProvider

    root, state = _world(mini_repo, tmp_path, monkeypatch)
    (state / "config.json").write_text(
        json.dumps({"schema": "learningos-chat-config/2", "managed_pdf": True})
    )
    build = CodexProvider.build_env
    monkeypatch.setattr(
        CodexProvider, "build_env", lambda self, b: dict(build(self, b), HOME=str(tmp_path))
    )
    scratch: list[Path] = []

    class RecordedScratch(tempfile.TemporaryDirectory):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            scratch.append(Path(self.name))

    released: list[Path] = []
    release = obsidian_chat.cleanup_research_view_leaf

    def recording_release(leaf, owner_fd):
        released.append(leaf)
        release(leaf, owner_fd)

    def interrupted_turn(_root, _cmd, _env, _prompt, _stderr, on_thread, *, provider=None):
        on_thread(THREAD)
        now = datetime.now(UTC).timestamp()
        _write_rollout(tmp_path, now, [
            _turn_started(now, 0.1),
            _record(now, 0.2, 229_362),
            _counter(now, 0.3, 229_362),
            _record(now, 0.4, 271_949),  # its counter never comes: the tool call is killed
        ])
        raise subprocess.TimeoutExpired("codex", 1)

    monkeypatch.setattr(obsidian_chat.tempfile, "TemporaryDirectory", RecordedScratch)
    monkeypatch.setattr(obsidian_chat, "cleanup_research_view_leaf", recording_release)
    monkeypatch.setattr(obsidian_chat, "run_session_turn", interrupted_turn)
    request = _request(root, "Explain")
    assert handle_chat(root, request, lambda: "/fake/codex") != 0
    data = json.loads((state / "usage" / f"{request.key}.json").read_bytes())
    assert data["incomplete"] is True and data["reported"] == {"input_tokens": 271_949}
    assert len(scratch) == 1 and scratch[0].name.startswith("los-mre-")
    assert not scratch[0].exists()
    assert len(released) == 1 and not released[0].exists()
