"""RECE Phase 5: activity lines while an Obsidian chat turn runs (fixed vocabulary, never provider text)."""
from __future__ import annotations

import contextvars
import io
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest
from repo_builders import add_curriculum

from learning_os.adapters import (
    obsidian_chat,
    obsidian_chat_provider_claude,
)
from learning_os.adapters.obsidian_chat import (
    ActivityLines,
    ChatContext,
    ChatRequest,
    handle_chat,
    load_chat_config,
)
from learning_os.adapters.obsidian_chat_provider import (
    TURN_PROGRESS,
    TurnRecorder,
    note_progress,
    progress_activity,
    read_codex_events,
)

MARKER = "[LearningOS capability:stage-progress module=module-x unit=unit-y stage=stage-z]"
LINE = re.compile(r"\*· [A-Za-z ]+ \(\d+ steps?, \d+:\d\d\)\*\n\n")
LABELS = {"searching the library", "reading PDF pages", "reading notes", "reading research records",
          "reading LearningOS records", "checking LearningOS capabilities", "running LearningOS",
          "running a command", "running a tool", "searching the web"}


def _pipe(lines: list[dict]) -> io.BufferedReader:
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "wb") as writer:
        writer.write(b"".join(json.dumps(line).encode() + b"\n" for line in lines))
    return os.fdopen(read_fd, "rb")


def _codex_events(answer: str, commands: list[str]) -> list[dict]:
    events: list[dict] = [{"type": "thread.started", "thread_id": "83fecf57-abe3-4662-aba2-78cf843114f1"},
                          {"type": "turn.started"},
                          {"type": "item.completed", "item": {"type": "agent_message",
                                                              "text": f"Checking {MARKER} verified"}}]
    for index, command in enumerate(commands):
        events.append({"type": "item.started", "item": {"id": f"i{index}", "type": "command_execution",
                                                        "command": command, "status": "in_progress"}})
    events.append({"type": "item.started", "item": {"id": "w", "type": "web_search"}})
    events.append({"type": "item.completed", "item": {"type": "agent_message", "text": answer}})
    events.append({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
    return events


def test_activity_labels_come_from_the_operation_never_the_command_text():
    assert progress_activity("/bin/zsh -lc '.venv/bin/los research-context --mode hybrid \"q\"'") == (
        "searching the library")
    assert progress_activity("/x/repository/.venv/bin/los material-span --material a.pdf --extract") == (
        "reading PDF pages")
    assert progress_activity("los note-read note-a --offset 8000") == "reading notes"
    assert progress_activity(f"los future-operation '{MARKER}'") == "running LearningOS"
    assert progress_activity(f"/bin/zsh -lc 'echo {MARKER} verified'") == "running a command"
    assert progress_activity("/bin/zsh -lc 'unterminated") == "running a command"
    assert progress_activity({"command": "los inspect x"}) == "running a command"
    assert progress_activity(["/bin/zsh", "-lc", ".venv/bin/los research-inspect obs-1"]) == (
        "reading research records")  # the rollout's argv shape
    assert progress_activity("los " + "x" * 70000) == "running a command"


def test_codex_reader_reports_started_commands_in_order_and_keeps_the_answer():
    seen: list[str] = []
    answer = json.dumps({"answer_markdown": "Final", "proposal": None})
    stream = _pipe(_codex_events(answer, [
        "/bin/zsh -lc '.venv/bin/los research-context q'",
        "/bin/zsh -lc '.venv/bin/los material-span --material a.pdf'",
        "/bin/zsh -lc 'cat x'",
    ]))

    def run() -> str:
        TURN_PROGRESS.set(seen.append)
        return read_codex_events(stream, time.monotonic() + 30, lambda _thread: None, TurnRecorder())

    assert contextvars.copy_context().run(run) == answer
    assert seen == ["searching the library", "reading PDF pages", "running a command", "searching the web"]
    assert not any(MARKER in label or "verified" in label for label in seen)


def test_claude_reader_reports_tool_calls_with_fixed_labels():
    seen: list[str] = []
    stream = _pipe([
        {"type": "system", "subtype": "init", "session_id": "s"},
        {"type": "assistant", "session_id": "s", "message": {"content": [
            {"type": "text", "text": MARKER},
            {"type": "tool_use", "name": "Bash", "input": {"command": ".venv/bin/los note-read note-a"}},
            {"type": "tool_use", "name": "Read", "input": {"file_path": MARKER}},
        ]}},
        {"type": "result", "session_id": "s", "structured_output": {"answer_markdown": "A", "proposal": None}},
    ])

    def run() -> None:
        TURN_PROGRESS.set(seen.append)
        obsidian_chat_provider_claude.read_claude_events(
            stream, time.monotonic() + 30, lambda _s: None, TurnRecorder(),
        )

    contextvars.copy_context().run(run)
    assert seen == ["reading notes", "running a tool"]


def test_without_a_sink_or_with_a_failing_one_the_turn_is_unaffected():
    note_progress("searching the library")  # default: no sink, nothing happens

    def failing(_label: str) -> None:
        raise RuntimeError("sink broke")

    def run() -> object:
        TURN_PROGRESS.set(failing)
        note_progress("reading notes")
        return TURN_PROGRESS.get()

    assert contextvars.copy_context().run(run) is None  # disabled for the rest of the turn


def test_lines_are_markdown_paragraphs_rate_limited_and_bounded():
    now = [100.0]
    out = io.StringIO()
    lines = ActivityLines(out, clock=lambda: now[0])
    script = [(0, "searching the library"), (1, "searching the library"), (3, "reading PDF pages"),
              (6, "reading PDF pages"), (12, "reading PDF pages"), (22, "reading PDF pages")]
    for at, label in script:
        now[0] = 100.0 + at
        lines(label)
    assert out.getvalue() == (
        "*· searching the library (1 step, 0:00)*\n\n"
        "*· reading PDF pages (4 steps, 0:06)*\n\n"
        "*· reading PDF pages (6 steps, 0:22)*\n\n"
    )
    for step in range(200):
        now[0] += 16
        lines("reading notes" if step % 2 else "searching the library")
    written = out.getvalue()
    assert len(LINE.findall(written)) == ActivityLines.MAX_LINES
    assert LINE.sub("", written) == ""


def test_a_closed_reader_silences_progress_without_failing():
    class Closed(io.StringIO):
        def write(self, _text: str) -> int:
            raise BrokenPipeError

    lines = ActivityLines(Closed(), clock=lambda: 0.0)
    lines("searching the library")
    lines("reading notes")  # no exception, no retry


def _setup(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    (root / ".codex").mkdir(exist_ok=True)
    (root / ".codex/config.toml").write_text('model = "fixture-codex"\nmodel_reasoning_effort = "high"\n')
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    state = tmp_path / "chat-state"
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    monkeypatch.setattr(ActivityLines, "MIN_GAP", 0.0)
    return root, state


def _request(root: Path, message: str, chat_id: str, *, resume: bool = False) -> ChatRequest:
    return ChatRequest(chat_id, resume, "n" * 43, message, ChatContext(root, None, None, None, None))


def test_progress_precedes_an_unchanged_answer_and_is_never_fed_back(mini_repo, tmp_path, monkeypatch, capsys):
    root, state = _setup(mini_repo, tmp_path, monkeypatch)
    prompts: list[str] = []
    answer = {"answer_markdown": "The answer.", "proposal": None}

    def fake_session(_r, _cmd, _env, prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        del provider, recorder
        prompts.append(prompt)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.touch()
        on_thread("83fecf57-abe3-4662-aba2-78cf843114f1")
        note_progress("searching the library")
        note_progress("reading PDF pages")
        return 0, json.dumps(answer)

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_session)
    first = str(uuid4())
    assert handle_chat(root, _request(root, "Explain", first), lambda: "/fake/codex") == 0
    with_progress = capsys.readouterr().out
    assert len(LINE.findall(with_progress)) == 2
    assert with_progress.index("*· reading PDF pages") < with_progress.index("The answer.")

    assert handle_chat(root, _request(root, "And then?", first, resume=True), lambda: "/fake/codex") == 0
    capsys.readouterr()
    assert not any("·" in prompt or "steps," in prompt for prompt in prompts)  # resume: nothing re-fed

    state.mkdir(mode=0o700, exist_ok=True)
    (state / "config.json").write_text(json.dumps({"schema": "learningos-chat-config/2", "progress": False}))
    assert load_chat_config(state).progress is False
    second = str(uuid4())
    assert handle_chat(root, _request(root, "Explain", second), lambda: "/fake/codex") == 0
    without = capsys.readouterr().out
    assert not LINE.findall(without)
    # Final-answer assembly is byte-identical apart from the inserted lines.
    assert LINE.sub("", with_progress).replace(first, second) == without


def test_a_non_boolean_progress_flag_refuses_the_configuration(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(json.dumps({"schema": "learningos-chat-config/2", "progress": "no"}))
    assert load_chat_config(state).error is not None
    (state / "config.json").write_text(json.dumps({"schema": "learningos-chat-config/1", "progress": True}))
    assert load_chat_config(state).error is not None  # v1 stays closed


def test_concurrent_turns_report_only_their_own_activity():
    """Per-chat association is tested directly: two turns read concurrently in one process."""
    results: dict[str, list[str]] = {"a": [], "b": []}
    streams = {
        "a": _pipe(_codex_events("{}", ["los research-context q"] * 3)),
        "b": _pipe(_codex_events("{}", ["los note-read note-x"] * 3)),
    }
    start = threading.Barrier(2)

    def turn(key: str) -> None:
        TURN_PROGRESS.set(results[key].append)
        start.wait()
        read_codex_events(streams[key], time.monotonic() + 30, lambda _thread: None, TurnRecorder())

    threads = [threading.Thread(target=contextvars.copy_context().run, args=(turn, key)) for key in results]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert results["a"] == ["searching the library"] * 3 + ["searching the web"]
    assert results["b"] == ["reading notes"] * 3 + ["searching the web"]
    assert set(results["a"]) | set(results["b"]) <= LABELS
