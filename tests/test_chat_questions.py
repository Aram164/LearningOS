"""Step 4.4: the question log, 180 days, 'Last time' and the topic signals."""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from repo_builders import rich_fixture, run_los
from test_study_save import _receipt

from learning_os.adapters import obsidian_chat
from learning_os.adapters.obsidian_chat import ChatContext, ChatRequest, handle_chat
from learning_os.app.question_lines import question_lines
from learning_os.store import chat_questions

DAY = dt.date(2026, 12, 25)


def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    return state


def _clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, day: str = "2026-12-25") -> None:
    path = tmp_path / f"obs-{uuid4().hex}.json"
    path.write_text(json.dumps({"now": f"{day}T09:00:00+01:00"}), encoding="utf-8")
    monkeypatch.setenv("LOS_OBSERVATIONS", str(path))


def _line(at: str, text: str, **fields: object) -> dict[str, object]:
    record: dict[str, object] = {
        "at": at, "chat_key": "chat-a", "event": "question",
        "topic": "concept-expected-value", "text": text,
        "found": ["concept-expected-value"],
    }
    record.update(fields)
    return record


def test_question_lines_older_than_180_days_drop_at_write_and_are_ignored_at_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clock(tmp_path, monkeypatch)
    state = _state(tmp_path, monkeypatch)
    old = _line(f"{(DAY - dt.timedelta(days=181)).isoformat()}T09:00:00+01:00", "Old question")
    recent = _line(f"{(DAY - dt.timedelta(days=179)).isoformat()}T09:00:00+01:00", "Recent question")
    boundary = _line(f"{(DAY - dt.timedelta(days=180)).isoformat()}T09:00:00+01:00", "Boundary question")
    other = {
        "at": f"{(DAY - dt.timedelta(days=400)).isoformat()}T09:00:00+01:00",
        "chat_key": "chat-a", "event": "lookup-failed", "detail": "boom",
    }
    log = state / "log.jsonl"
    raw_lines = [
        json.dumps(old, sort_keys=True), json.dumps(other, sort_keys=True),
        json.dumps(recent, sort_keys=True), json.dumps(boundary, sort_keys=True),
    ]
    log.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
    os.chmod(log, 0o600)

    visible = chat_questions.read_questions(state, today=DAY)
    texts = [row["text"] for row in visible]
    assert "Old question" not in texts
    assert "Recent question" in texts and "Boundary question" in texts
    assert len(visible) == 2

    chat_questions.append_question(
        state, key="chat-b", message="A new question?",
        topic="concept-variance", found=["concept-expected-value"],
        at="2026-12-25T10:00:00+01:00",
    )
    after_lines = log.read_text(encoding="utf-8").splitlines()
    kept_raw = log.read_text(encoding="utf-8")
    assert "Old question" not in kept_raw
    assert "Recent question" in kept_raw and "Boundary question" in kept_raw
    # Non-question lines of 400 days stay byte for byte as they were.
    assert json.dumps(other, sort_keys=True) in after_lines
    assert any(json.loads(line).get("text") == "A new question?" for line in after_lines)
    assert stat.S_IMODE(os.lstat(log).st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(state / "locks").st_mode) == 0o700
    records = chat_questions.read_questions(state, today=DAY, limit=1)
    assert len(records) == 1 and records[0]["text"] == "A new question?"
    assert len(chat_questions.read_questions(state, today=DAY, chat_key="chat-a")) == 2


def test_two_chats_writing_questions_at_the_same_time_lose_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clock(tmp_path, monkeypatch)
    state = _state(tmp_path, monkeypatch)

    def write(index: int) -> None:
        chat_questions.append_question(
            state, key=f"chat-{index % 2}", message=f"Question {index}?",
            topic="concept-expected-value", found=["concept-expected-value"],
            at="2026-12-25T10:00:00+01:00",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(24)))
    records = chat_questions.read_questions(state, today=DAY, limit=100)
    assert {str(row["text"]) for row in records} == {
        f"Question {index}?" for index in range(24)
    }
    assert len(records) == 24


def _chat_world(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    rich_fixture(mini_repo)
    root = mini_repo.resolve()
    (root / ".codex").mkdir(exist_ok=True)
    (root / ".codex/config.toml").write_text(
        'model = "fixture-codex"\nmodel_reasoning_effort = "high"\n', encoding="utf-8",
    )
    for command in (
        ["git", "init", "-q", str(root)],
        ["git", "-C", str(root), "config", "user.email", "test@example.invalid"],
        ["git", "-C", str(root), "config", "user.name", "Test"],
        ["git", "-C", str(root), "add", "."],
        ["git", "-C", str(root), "commit", "-q", "-m", "baseline"],
    ):
        subprocess.run(command, check=True)
    state = _state(tmp_path, monkeypatch)
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    return root, state


def _request(root: Path, message: str, *, chat_id: str, resume: bool = False) -> ChatRequest:
    return ChatRequest(
        chat_id, resume, "m" * 43, message,
        ChatContext(root, None, None, None, None),
    )


def _fake_codex(monkeypatch: pytest.MonkeyPatch, *, status: int = 0) -> list[str]:
    prompts: list[str] = []

    def fake(
        _root, _cmd, _env, prompt, stderr_path, on_thread, *, provider=None, recorder=None,
    ):
        del provider, recorder
        prompts.append(prompt)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("", encoding="utf-8")
        on_thread("83fecf57-abe3-4662-aba2-78cf843114f1")
        if status:
            return status, ""
        return 0, json.dumps({
            "answer_markdown": "Answer.",
            "proposal": None,
            "around": None,
        })

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake)
    return prompts


def test_a_broken_turn_still_leaves_its_question_line(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, state = _chat_world(mini_repo, tmp_path, monkeypatch)
    _fake_codex(monkeypatch, status=2)
    message = "Erklär mir Expected value bitte."
    assert handle_chat(root, _request(root, message, chat_id=str(uuid4())), lambda: "/fake/codex") == 2
    events = [
        json.loads(line) for line in (state / "log.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    questions = [event for event in events if event["event"] == "question"]
    assert len(questions) == 1
    assert questions[0]["text"] == message
    assert questions[0]["topic"] == "concept-expected-value"
    assert questions[0]["found"] == ["concept-expected-value"]
    assert "ended" not in questions[0]


def test_resume_shows_where_you_were_and_names_a_later_explanation(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clock(tmp_path, monkeypatch)
    rich_fixture(mini_repo)
    state = _state(tmp_path, monkeypatch)

    # Nothing recorded gives empty lines, never filler text.
    assert question_lines(mini_repo, state_dir=state, today=DAY) == []

    entries = [
        _line("2026-12-20T09:00:00+01:00", "Oldest question", page="pdf p. 1"),
        _line(
            "2026-12-21T10:00:00+01:00", "Und nochmal?",
            topic="concept-expected-value", found=[], ended="no-page",
        ),
        _line(
            "2026-12-22T10:00:00+01:00", "Warum ist das so?",
            ended="trying",
        ),
        _line(
            "2026-12-23T10:00:00+01:00", "Wo steht das?",
            page="pdf p. 3", found=["concept-expected-value"], ended="trying",
        ),
    ]
    for entry in entries:
        chat_questions.append_question(
            state, key=str(entry["chat_key"]), message=str(entry["text"]),
            topic=str(entry["topic"]) if entry.get("topic") else None,
            found=entry.get("found") or (),
            page=str(entry["page"]) if entry.get("page") else None,
            ended=str(entry["ended"]) if entry.get("ended") else None,
            at=str(entry["at"]),
        )

    receipt = _receipt(
        run={"id": "run-20261221-abcdef01", "items": [{
            "id": "note-demo", "sha256": "5" * 64,
        }]},
        created_ids=["note-demo"], updated_ids=[],
        ingress="study-chat", delegation_sha256="sha256:" + "4" * 64,
    )
    # Receipt committed BEFORE the newest question (2026-12-23) is not "new since then".
    receipt["committed_at"] = "2026-12-21T09:30:00+01:00"
    receipt_path = mini_repo / "operations/transactions/transaction-20261221-093000-001.yaml"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")

    first = run_los(mini_repo, "resume", "--text")
    assert first.returncode == 0, first.stderr
    lines = first.stdout.splitlines()
    questions = [line for line in lines if line.startswith("  ")]
    assert len(questions) >= 2
    assert "Where you were (2 days ago):" in questions[0]
    assert "Wo steht das?" in questions[0]
    assert "pdf p. 3" in questions[0]
    assert "You were trying it yourself." in questions[0]
    assert "23 Dec 2026" not in first.stdout
    assert "Came up earlier:" in questions[1]
    assert "Warum ist das so?" in questions[1]
    assert "Oldest question" not in first.stdout
    assert "New since then:" not in first.stdout
    rendered = question_lines(mini_repo, state_dir=state, today=DAY)
    assert len("\n".join(rendered).encode("utf-8")) <= 1000
    for line in rendered:
        for banned in ("answered", "open", "solved", "not understood"):
            assert banned not in line.lower()

    # Receipt committed AFTER the newest question appears under "New since then:".
    receipt["committed_at"] = "2026-12-24T11:00:00+01:00"
    receipt_path.write_text(yaml.safe_dump(receipt, sort_keys=False), encoding="utf-8")
    second = run_los(mini_repo, "resume", "--text")
    assert second.returncode == 0, second.stderr
    assert "New since then:" in second.stdout
    assert 'new explanation "Demo note" (note-demo)' in second.stdout


def test_first_message_carries_where_you_were_once_but_later_messages_do_not(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, state = _chat_world(mini_repo, tmp_path, monkeypatch)
    _clock(tmp_path, monkeypatch)
    chat_questions.append_question(
        state, key="chat-old", message="Warum addieren sich zwei Wege?",
        topic="concept-expected-value", found=["concept-expected-value"],
        page="pdf p. 19", at="2026-12-21T10:00:00+01:00",
    )
    prompts = _fake_codex(monkeypatch)
    chat_id = str(uuid4())
    assert handle_chat(
        root, _request(root, "Erklär mir Expected value.", chat_id=chat_id),
        lambda: "/fake/codex",
    ) == 0
    assert "Where you were (4 days ago):" in prompts[0]
    assert "Warum addieren sich zwei Wege?" in prompts[0]
    assert "pdf p. 19" in prompts[0]
    assert "21 Dec 2026" not in prompts[0]

    assert handle_chat(
        root, _request(root, "Und noch ein Beispiel?", chat_id=chat_id, resume=True),
        lambda: "/fake/codex",
    ) == 0
    assert "Where you were (" not in prompts[1]

    other_chat = str(uuid4())
    assert handle_chat(
        root, _request(root, "Erklär mir Expected value.", chat_id=other_chat),
        lambda: "/fake/codex",
    ) == 0
    assert "Where you were (today):" in prompts[2]


def test_question_report_prints_topics_and_numbers_never_his_words(tmp_path: Path) -> None:
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    secret = "MADE UP SECRET SENTENCE NEVER PRINTED"
    records = [
        _line("2026-12-20T09:00:00+01:00", secret, topic="concept-alpha", found=[]),
        _line("2026-12-21T09:00:00+01:00", secret, topic="concept-alpha",
              found=["concept-alpha"], page="pdf p. 2"),
        _line("2026-12-22T09:00:00+01:00", secret, topic="concept-beta",
              found=["concept-alpha"]),
    ]
    log = state / "log.jsonl"
    log.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in records),
        encoding="utf-8",
    )
    report = chat_questions.question_log_report(state_dir=state, today=DAY)
    assert secret not in report
    assert "concept-alpha: 1 without a page, 1 whose topic was not recognised in the question" in report
    assert "concept-beta: 1 without a page, 1 whose topic was not recognised in the question" in report
    signals = chat_questions.question_signals(records)
    assert ("concept-alpha", 1, 1) in signals and ("concept-beta", 1, 1) in signals


def test_material_question_retains_physical_page_identity() -> None:
    from learning_os.store.chat_questions import first_page_mention

    for sha in ("a" * 64, "b" * 64):
        link = f"obsidian://learningos-material?page=45&amp;sha256={sha}"
        assert first_page_mention(link) == f"pdf p. 45 ({sha}:45)"
    assert first_page_mention("pdf p. 45") == "pdf p. 45"


def test_technical_limit_does_not_evict_a_current_question(tmp_path, monkeypatch):
    _clock(tmp_path, monkeypatch)
    state = _state(tmp_path, monkeypatch)
    monkeypatch.setattr(chat_questions, "TECHNICAL_BYTES", 256)
    chat_questions.append_question(state, key="q", message="What changed?", topic="demo", found=[])
    for i in range(20):
        chat_questions.append_event(state, {"event": "technical", "id": i})
    lines = (state / "log.jsonl").read_bytes().splitlines(keepends=True)
    assert b"What changed?" in lines[0]
    assert sum(map(len, lines[1:])) <= 256
    assert json.loads(lines[-1])["id"] == 19
