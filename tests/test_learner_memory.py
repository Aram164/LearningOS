"""Private learner memory: one reducer, one reader, ``remember``, and noting in the chat."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from learning_os.adapters import obsidian_chat_provider
from learning_os.adapters.obsidian_chat_around import TURN_AROUND, AroundTurn
from learning_os.adapters.obsidian_chat_core import ChatContext, ChatMap, ChatRequest, Scope
from learning_os.adapters.obsidian_chat_memory import (
    _PAUSE_RE,
    _RESUME_RE,
    _SAY,
    apply_pre_capture_controls,
    commit_noted_candidates,
    settle_noted,
)
from learning_os.adapters.obsidian_chat_proposals import finish_answer
from learning_os.adapters.obsidian_chat_provider_claude import claude_settings
from learning_os.adapters.obsidian_chat_provider_gemini import endpoint_profile
from learning_os.app.learner_memory import STARTUP_MAX_CHARS, read_learner_memory
from learning_os.app.question_lines import last_time_block, question_lines
from learning_os.domain.learner_state import (
    LearnerStateError,
    reduce_diary_batches,
    validate_diary_event,
)
from learning_os.store import chat_questions, observations
from learning_os.store.diary import DiaryStore
from learning_os.store.study_fence import StudyFenceRefused, protected_reads, read_study_file

REPO_ROOT = Path(__file__).resolve().parents[1]
L01, L02, OTHER = "unit-demo-l01", "unit-demo-l02", "unit-other-l01"
SCOPE = Scope("stage", "module-demo", L01, "stage-demo", "note")


@pytest.fixture
def library(mini_repo: Path) -> Path:
    """The small library with three lectures in two courses."""
    for course, unit in (("module-demo", L01), ("module-demo", L02), ("module-other", OTHER)):
        (mini_repo / "curriculum/modules" / course / "units" / unit).mkdir(parents=True, exist_ok=True)
    return mini_repo


def _los(root: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "tools/los.py"), "--root", str(root), *args],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "tools"), **(env or {})},
    )


def _note(root: Path, *args: str, code: int = 0, env: dict[str, str] | None = None) -> dict:
    done = _los(root, "remember", *args, "--json", env=env)
    assert done.returncode == code, done.stderr or done.stdout
    return json.loads(done.stdout if code == 0 else done.stderr)


# --- the reducer -----------------------------------------------------------------------------


def _event(event_id: str, kind: str, *, unit: str = L01, course: str = "module-demo", **fields: object) -> dict:
    return {
        "id": event_id, "kind": kind, "basis": "seen", "activity": kind in ("went", "step", "stuck"),
        "at": "2027-01-02", "subject": {"course": course, "unit": unit}, **fields,
    }


def _state(*events: dict, **scope: object) -> dict:
    return reduce_diary_batches([{"seq": seq, "events": [event]} for seq, event in enumerate(events, 1)], **scope)


def test_the_last_standing_correction_shows_and_can_be_taken_back() -> None:
    wrong = _event("e1", "went", attempt="a1", label="3a", how="alone", outcome="correct")
    first = _event("e2", "went", corrects_attempt="a1", text="the sign was wrong", activity=False)
    second = _event("e3", "went", corrects_attempt="a1", text="the bound was wrong", activity=False)

    def shown(*events: dict) -> dict:
        (tries,) = _state(*events)["attempts"].values()
        assert len(tries) == 1  # a correction is no second try
        return tries[0]

    assert shown(wrong, first, second)["correction"]["text"] == "the bound was wrong"
    undo_second = _event("e4", "undo", target_id="e3")
    assert shown(wrong, first, second, undo_second)["correction"]["text"] == "the sign was wrong"
    assert "correction" not in shown(wrong, first, second, undo_second, _event("e5", "undo", target_id="e2"))


def test_the_place_where_he_stopped_follows_his_work_not_the_clock_of_notes() -> None:
    late_note = _event("e3", "went", label="1b", at="2026-12-20", how="alone")
    exam = _event("e4", "record", field="exam_date", value="2027-02-10")
    wish = _event("e5", "next", unit=L02, text="start lecture 2")
    state = _state(
        _event("e1", "went", label="2a", at="2027-01-01", how="helped"),
        _event("e2", "stuck", unit=L02, topic="threshold", text="why the threshold moves"),
        late_note, exam, wish,
    )
    assert (state["stop"]["kind"], state["stop"]["unit"]) == ("stuck", L02)
    # Inside one lecture it is that lecture's last work, not nothing because the last one lies elsewhere.
    inside = _state(
        _event("e1", "went", label="2a", how="helped"), _event("e2", "went", unit=L02, label="9"),
        stop_scope=lambda _course, unit: unit == L01,
    )
    assert inside["stop"]["label"] == "2a"
    # Taken back, it is no longer where he was.
    assert _state(late_note, _event("e6", "undo", target_id="e3"))["stop"] is None


def test_a_difficulty_ends_when_he_solves_that_very_task_alone() -> None:
    hard = _event("e1", "stuck", topic="3b", text="cannot find the bound")
    solved = {"label": "3b", "how": "alone", "outcome": "correct"}
    assert not _state(hard, _event("e2", "went", **solved))["stuck"]
    for near_miss in (
        {**solved, "how": "helped"}, {**solved, "outcome": "partial"}, {**solved, "label": "3a"},
        {**solved, "basis": "said"}, {**solved, "unit": L02}, {**solved, "source_error": True},
    ):
        assert _state(hard, _event("e2", "went", **near_miss))["stuck"], near_miss
    reopened = _state(hard, _event("e2", "went", **solved), _event("e3", "undo", target_id="e2"))
    assert len(reopened["stuck"]) == 1
    assert _state(_event("e0", "went", **solved), hard)["stuck"]  # hard again after an old success


def test_wishes_without_a_topic_stand_side_by_side_and_nothing_is_complete_by_guess() -> None:
    wishes = _state(_event("e1", "wants", text="short answers"), _event("e2", "wants", text="German"))["wants"]
    assert {row["text"] for row in wishes.values()} == {"short answers", "German"}
    step = {**_event("e1", "step", status="complete"), "subject": {"stage": "stage-demo"}}
    validate_diary_event(step)
    with pytest.raises(LearnerStateError, match="complete only when"):
        validate_diary_event({**step, "basis": "inferred"})


# --- los remember ----------------------------------------------------------------------------


def test_remember_keeps_tries_apart_and_repeats_are_harmless(library: Path) -> None:
    assert _note(library, "--show", "--course", "module-demo")["memory"]["status"] == "absent"
    helped = ("--kind", "went", "--unit", L01, "--source", "sheet-1", "--label", "3a", "--attempt", "a1",
              "--basis", "seen", "--how", "helped", "--outcome", "correct", "--idempotency-key", "op-1")
    assert _note(library, *helped)["replayed"] is False
    assert _note(library, *helped)["replayed"] is True
    changed = tuple("alone" if word == "helped" else word for word in helped)
    assert "intent digest differs" in _note(library, *changed, code=3)["error"]["message"]
    _note(library, "--batch-json", json.dumps([
        {"kind": "went", "unit": L01, "source": "sheet-2", "label": "3a", "attempt": "a2",
         "basis": "checked", "how": "alone", "outcome": "correct", "verified_by": "lecture 1"},
        {"kind": "went", "unit": L01, "source": "sheet-2", "label": "3b", "attempt": "a3",
         "basis": "checked", "how": "alone", "outcome": "correct", "source_error": True},
        {"kind": "went", "unit": L01, "label": "4", "attempt": "a4", "outcome": "correct"},
    ]))
    tries = {row["attempt"]: row for row in _note(library, "--show", "--unit", L01)["memory"]["recent_attempts"]}
    assert {name: row["mastered_independently"] for name, row in tries.items()} == {
        "a1": False, "a2": True, "a3": False, "a4": False,
    }
    assert tries["a1"]["exercise_key"] != tries["a2"]["exercise_key"]  # the same "3a" on another sheet
    assert tries["a4"]["how"] == "unknown"  # nobody said whether he had help


def test_remember_refuses_what_could_never_be_found_again(library: Path) -> None:
    for args, reason in (
        (("--kind", "next", "--text", "x"), "say where"),
        (("--kind", "next", "--unit", "unit-demo-l99", "--text", "x"), "no lecture has the ID"),
        (("--kind", "next", "--unit", "../units", "--text", "x"), "no lecture has the ID"),
        (("--kind", "next", "--course", "module-nowhere", "--text", "x"), "no course has the ID"),
        (("--kind", "next", "--course", "module-other", "--unit", L01, "--text", "x"), "belongs to module-demo"),
        (("--kind", "went", "--unit", L01, "--on", "2999-01-01"), "lies in the future"),
        (("--kind", "step", "--unit", L01, "--stage", "stage-demo"), "step.status"),
        (("--withdraw", "ev-none"), "nothing saved has the id"),
        (("--batch-json", "{not json"), "not valid JSON"),
        (("--batch-json", '[{"kind": "next", "mood": "good"}]'), "unknown field(s) mood"),
        (("--pause", "--show"), "one action per call"),
    ):
        assert reason in _note(library, *args, code=2)["error"]["message"], args
    assert not DiaryStore(library).log_path.exists()
    # A wish for every course needs no place, and is heard in each of them.
    _note(library, "--kind", "wants", "--text", "answers in German")
    for scope in (("--course", "module-other"), ("--unit", L01), ()):
        assert _note(library, "--show", *scope)["memory"]["preferences"][0]["text"] == "answers in German"


def test_a_study_session_stays_in_its_course_and_outside_administration(library: Path) -> None:
    _note(library, "--kind", "record", "--course", "module-demo", "--field", "exam_date", "--value", "2027-03-15")
    other = _note(library, "--kind", "next", "--unit", OTHER, "--text", "other course")["event_ids"][0]
    pinned = {"LOS_STUDY_SCOPE_COURSE": "module-demo"}
    for args in (("--show", "--course", "module-other"), ("--withdraw", other),
                 ("--kind", "next", "--unit", OTHER, "--text", "x")):
        assert "not module-other" in _note(library, *args, code=2, env=pinned)["error"]["message"], args
    for env in (pinned, {"LOS_BROKER_PROFILE": "study"}):
        for args in (("--show", "--course", "module-demo", "--include-admin"),
                     ("--kind", "record", "--course", "module-demo", "--field", "grade", "--value", "1.0")):
            assert "administrative records are closed" in _note(library, *args, code=2, env=env)["error"]["message"]
        assert "only he gives up damaged or missing notes" in _note(
            library, "--recover", "--accept", code=2, env=env | {"LOS_BROKER_PROFILE": "study"},
        )["error"]["message"]
    assert _note(library, "--show", "--course", "module-demo", env=pinned)["memory"]["records"] == {}
    opened = _note(library, "--show", "--course", "module-demo", "--include-admin",
                   env=pinned | {"LOS_STUDY_ALLOW_ADMIN": "1"})
    assert "record:module-demo:exam_date" in opened["memory"]["records"]


def test_a_pause_holds_for_agents_on_every_surface_until_he_lifts_it(library: Path) -> None:
    plan = _note(library, "--kind", "next", "--unit", L01, "--text", "do 3b")["event_ids"][0]
    _note(library, "--pause")
    note = ("--kind", "stuck", "--unit", L01, "--text", "the bound")
    assert "paused" in _note(library, *note, code=3)["error"]["message"]
    assert _note(library, *note, "--asked")["status"] == "committed"  # his own word still counts
    assert _note(library, "--withdraw", plan)["withdrawn"] == "do 3b"
    chat = apply_pre_capture_controls(library, message="What is a bound?", scope=SCOPE, turn_key="t")
    assert chat.paused and chat.block_capture and chat.question is None
    _note(library, "--resume")
    _note(library, *note[:-1], "another bound")
    memory = _note(library, "--show", "--unit", L01)["memory"]
    assert not memory["open_next"] and len(memory["open_difficulties"]) == 2


# --- what he sees when he comes back ---------------------------------------------------------


def test_resume_says_the_same_in_both_forms_and_never_revives_a_withdrawn_plan(library: Path) -> None:
    from scenario_fixtures import rich_world

    rich_world(library)
    _note(library, "--kind", "step", "--unit", L01, "--stage", "stage-demo", "--status", "active",
          "--text", "halfway through the expectation")
    _note(library, "--kind", "next", "--unit", L01, "--text", "first the easy exercise")
    plan = _note(library, "--kind", "next", "--unit", L01, "--text", "finish the threshold exercise")["event_ids"][0]
    view = json.loads(_los(library, "resume", "--json").stdout)
    assert view["via"] == "private learner memory"
    assert [row["text"] for row in view["learner_memory"]["open_next"]] == ["finish the threshold exercise"]
    text = _los(library, "resume", "--text").stdout
    assert text.count("finish the threshold exercise") == 1 and text.count("halfway through") == 1

    _note(library, "--withdraw", plan)
    assert json.loads(_los(library, "resume", "--json").stdout)["learner_memory"]["open_next"] == []
    text = _los(library, "resume", "--text").stdout
    assert "threshold" not in text and "easy exercise" not in text  # the older plan stays replaced
    later = read_learner_memory(library, course_id="module-demo", today=dt.date(2027, 7, 5))
    assert later["open_next"] == []

    log = DiaryStore(library).log_path
    raw = bytearray(log.read_bytes())
    raw[raw.index(b"threshold")] ^= 0x01
    log.write_bytes(bytes(raw))
    assert json.loads(_los(library, "resume", "--json").stdout)["learner_memory"]["status"] == "unavailable"
    assert "Learner memory: unavailable" in _los(library, "resume", "--text").stdout


def test_a_closed_diary_is_neither_damaged_nor_empty(library: Path) -> None:
    """A chat's sandbox may not read it: no repair is suggested, and nothing is called unrecorded."""
    _note(library, "--kind", "next", "--unit", L01, "--text", "do 3b")
    diary = DiaryStore(library).diary_dir
    diary.chmod(0)
    try:
        assert _note(library, "--show")["memory"]["status"] == "closed"
        said = _los(library, "resume", "--text").stdout
    finally:
        diary.chmod(0o700)
    assert "Where you were: not known here.\nLearner memory: closed to this session." in said
    assert "--recover" not in said and "nothing recorded" not in said


def test_a_lecture_known_without_its_step_is_not_called_saved_by_him(library: Path) -> None:
    from scenario_fixtures import rich_world

    rich_world(library)
    _note(library, "--kind", "went", "--unit", L01, "--label", "3a", "--how", "helped")
    assert json.loads(_los(library, "resume", "--json").stdout)["via"].endswith("(lecture known, step suggested)")
    text = _los(library, "resume", "--text").stdout
    assert "saved by you" not in text and "Last worked on 3a" in text and "with help" in text


def test_the_opening_lines_are_short_whole_and_newest_first(library: Path) -> None:
    store = DiaryStore(library)
    for number in range(40):
        store.commit_batch({
            "v": 1, "op_id": f"op-{number}", "intent_sha256": "0" * 64, "source": "test",
            "events": [_event(f"e{number}", "went", label=f"{number}a", how="helped", outcome="partial",
                              text="a sentence about what was hard here " * 3)],
        })
    memory = read_learner_memory(library, unit_id=L01)
    assert (len(memory["recent_attempts"]), memory["older_attempts"]) == (12, 28)
    lines = memory["brief_lines"]
    assert lines[0].startswith("- Last worked on 39a") and "partial, with help, seen" in lines[0]
    assert lines[1].startswith("- Tried 38a")
    assert sum(map(len, lines)) <= STARTUP_MAX_CHARS and all("…" not in line[:40] for line in lines)
    assert read_learner_memory(library, unit_id=L02)["status"] == "absent"
    assert read_learner_memory(library, course_id="module-other")["brief_lines"] == []


def test_questions_about_a_lecture_outlast_ten_newer_ones_elsewhere(library: Path, tmp_path: Path) -> None:
    from scenario_fixtures import rich_world

    rich_world(library)
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    day = observations.today()
    ask = lambda text, topic, minute: chat_questions.append_question(  # noqa: E731
        state, key="k", message=text, topic=topic, at=f"{day.isoformat()}T10:{minute:02d}:00Z",
    )
    ask("Why does linearity hold?", "concept-expected-value", 0)
    for minute in range(1, 15):
        ask(f"Something else {minute}?", None, minute)
    lines = question_lines(library, state_dir=state, unit_id=L01, use_git_diff=False)
    assert any("linearity" in line for line in lines), lines
    _note(library, "--kind", "stuck", "--unit", L01, "--text", "linearity of the sum")
    block = last_time_block(library, state_dir=state, unit_id=L01, use_git_diff=False)
    assert "still hard: linearity of the sum" in block and "Why does linearity hold?" in block
    assert len(block.encode()) <= 1000


# --- his orders in the chat ------------------------------------------------------------------


@pytest.mark.parametrize("message", [
    "stop saving", "Stop saving this.", "please stop noting things", "Stop noting anything.", "pause memory",
    "Pause the diary for now.", "don't save that", "Don’t save this, just help me think.",
    "Do not record this conversation.", "don't note anything from here on", "Ok, don't save this one.",
    "Could you not save this?", "Can you stop taking notes?", "I don't want you to save this.",
    "Don't remember this.", "turn off memory", "stop saving this and explain the chain rule",
    "Explain the bound. Don't write this down.", "merk dir das nicht", "Bitte speichere das nicht.",
    "speicher nichts mehr", "Notiere nichts davon.", "schreib das nicht auf", "Schreib bitte nicht mit.",
    "hör auf zu speichern", "Hör bitte auf mitzuschreiben.", "Das bitte nicht speichern.", "nichts speichern",
    "Kannst du bitte aufhören zu speichern?", "Ich will nicht, dass du das speicherst.", "Gedächtnis aus",
])
def test_an_order_to_keep_nothing_is_understood(message: str) -> None:
    assert _PAUSE_RE.search(message)


@pytest.mark.parametrize("message", [
    "I don't remember what a martingale is.", "I don't remember that.", "Don't log this, take the root.",
    "Why do we stop tracking the gradient here?", "Stop tracking the bias term and look at the weights.",
    "Stop recording and compute the loss.", "Do not save the intermediate matrix in the algorithm.",
    "When does early stopping save computation?", "Merke: das gilt nicht für nichtkonvexe Funktionen.",
    "Speichert der Algorithmus das nicht?", "Das Lemma gilt nicht, notiere bitte warum.",
    "Don't note the size yet, compute it first.", "Schreib nicht mit Formeln, sondern mit Worten.",
    "Speicher das nicht in einer Liste, sondern in einem Array.", "Schreib das nicht so lang.",
    "Why does the cache not store this block?", "Explain why we must not save it in memory twice.",
])
def test_study_that_sounds_like_an_order_changes_nothing(message: str) -> None:
    assert not _PAUSE_RE.search(message) and not _RESUME_RE.search(message)


@pytest.mark.parametrize("message", [
    "resume saving", "Resume saving.", "You can save again.", "you can note things again", "start noting again",
    "Start taking notes again please", "turn memory back on", "wieder speichern", "Du kannst wieder speichern.",
    "du darfst dir das wieder merken", "speichere wieder", "Gedächtnis wieder an",
])
def test_an_order_to_note_again_is_understood(message: str) -> None:
    assert _RESUME_RE.search(message) and not _PAUSE_RE.search(message)


def test_the_words_the_notice_offers_work() -> None:
    assert "“resume saving”" in _SAY["en"]["paused"] and "„wieder speichern“" in _SAY["de"]["paused"]


def _noted(root: Path, *items: dict, message: str = "Explain it.", turn: str = "t1", **more: object):
    answer = json.dumps({"answer_markdown": "An answer.", "proposal": None, "around": None, "noted": list(items)})
    control = apply_pre_capture_controls(root, message=message, scope=SCOPE, turn_key=turn)
    return control, commit_noted_candidates(
        root, raw_answer=answer, scope=SCOPE, turn_key=turn, control=control, **more,  # type: ignore[arg-type]
    )


def test_only_the_item_he_names_is_taken_back(library: Path) -> None:
    _noted(
        library, {"kind": "next", "basis": "said", "text": "Finish the threshold exercise tomorrow"},
        {"kind": "stuck", "basis": "said", "label": "3b", "text": "the bound in 3b"},
        {"kind": "wants", "basis": "said", "text": "answers in German"},
    )

    def order(message: str):
        return apply_pre_capture_controls(library, message=message, scope=SCOPE, turn_key=message)

    for study in (
        "Forget the bias term for a moment.", "Don't forget the threshold exercise.", "forget exercise",
        "Vergiss nicht die threshold exercise.", "Lass uns 3b rechnen.", "Drop the constant in 3b.",
        "I forget how the threshold exercise starts.", "Never mind.",
    ):
        assert order(study).control_action is None, study
    plan = order("Forget the threshold exercise, explain variance instead.")
    assert plan.notice == "Taken back: “Finish the threshold exercise tomorrow”."
    assert plan.question == "explain variance instead" and not plan.only_order
    hard = order("Vergiss 3b.")
    assert hard.only_order and hard.question is None and "Zurückgenommen" in hard.notice
    memory = read_learner_memory(library, unit_id=L01)
    assert not memory["open_next"] and not memory["open_difficulties"]
    assert [row["text"] for row in memory["preferences"]] == ["answers in German"]
    # "Forget that" right after something was noted means that thing.
    _noted(library, {"kind": "next", "basis": "said", "text": "redo the proof"}, turn="t2")
    both = order("Forget that, and stop saving.")
    assert both.control_action == "withdraw+pause" and both.paused and both.only_order
    assert not read_learner_memory(library, unit_id=L01)["open_next"]
    assert order("stop saving").notice.startswith("Noting is already paused")


def test_the_chat_keeps_what_holds_and_leaves_the_rest(library: Path) -> None:
    control, kept = _noted(
        library,
        {"kind": "went", "basis": "inferred", "label": "4a", "how": "alone", "outcome": "correct", "text": "done"},
        {"kind": "record", "basis": "said", "text": "exam on Monday"},
        {"kind": "went", "basis": "seen", "label": "5", "source": "sheet-2", "how": "helped",
         "outcome": "source-error", "lecture": L02, "text": "the sheet has a wrong sign"},
        {"kind": "next", "basis": "said", "text": "a fourth note is one too many"},
    )
    assert kept.status == "committed" and "4a" in kept.notice and "wrong sign" in kept.notice
    guess = read_learner_memory(library, unit_id=L01)["recent_attempts"]
    assert [(row["how"], row["stage"], row["mastered_independently"]) for row in guess] == [
        ("unknown", "stage-demo", False),
    ]
    (error,) = read_learner_memory(library, unit_id=L02)["recent_attempts"]
    assert error["source_error"] and error["how"] == "helped" and not error["stage"]
    assert not read_learner_memory(library)["open_next"]

    again = {"kind": "stuck", "basis": "said", "text": "the bound"}
    assert _noted(library, again, turn="t2")[1].status == "committed"
    assert _noted(library, again, turn="t3")[1].status == "none"  # said again one message later
    retry = {"kind": "went", "basis": "seen", "label": "4a", "how": "helped", "outcome": "correct"}
    assert [_noted(library, retry, turn=turn)[1].status for turn in ("t4", "t5")] == ["committed", "committed"]
    # A lecture he named in his message wins over the open note.
    _noted(library, {"kind": "next", "basis": "said", "text": "sheet 1"}, turn="t6", lecture=OTHER)
    assert read_learner_memory(library, course_id="module-other")["open_next"][0]["text"] == "sheet 1"


def test_a_pause_in_the_chat_keeps_neither_notes_nor_the_question(
    library: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    item = {"kind": "next", "basis": "said", "text": "do 3b"}
    raw = json.dumps({"answer_markdown": "Think about the sum.", "proposal": None, "around": None, "noted": [item]})

    def turn(message: str, answer: str = raw) -> str:
        request = ChatRequest("chat", False, "n" * 43, message, ChatContext(library, None, None, None, None))
        control = apply_pre_capture_controls(library, message=message, scope=SCOPE, turn_key=message)
        token = TURN_AROUND.set(AroundTurn(open_unit=L01, control=control))
        try:
            finish_answer(library, state, request, ChatMap.new(request), SCOPE, answer)
        finally:
            TURN_AROUND.reset(token)
        return capsys.readouterr().out

    shown = turn("Don't save that, just help me think.")
    assert "Think about the sum." in shown and "Noted" not in shown
    turn("What is covariance?")
    assert chat_questions.read_questions(state) == [] and not read_learner_memory(library)["open_next"]
    shown = turn("You can save again. What is variance?")
    assert "Noted: next do 3b." in shown
    assert [row["text"] for row in chat_questions.read_questions(state)] == ["What is variance"]


def test_a_misshapen_note_never_costs_the_answer() -> None:
    good = {"kind": "next", "text": "do 3b", "label": None, "source": None, "lecture": None,
            "stage": None, "how": None, "outcome": None, "basis": "said"}
    answer = {"answer_markdown": "An answer.", "proposal": None, "around": None}
    for noted, kept in (
        ([good, {**good, "kind": "grade"}, "text"], [good]), ([{"kind": "next"}], None), ("x", None), (None, None),
    ):
        assert settle_noted({**answer, "noted": noted}) == {**answer, "noted": kept}
    assert settle_noted(answer) == {**answer, "noted": None}


def test_a_damaged_diary_never_costs_the_answer(library: Path) -> None:
    _noted(library, {"kind": "next", "basis": "said", "text": "do 3b"})
    log = DiaryStore(library).log_path
    log.write_bytes(log.read_bytes().replace(b"do 3b", b"do 4b"))
    control, kept = _noted(library, {"kind": "next", "basis": "said", "text": "x"}, turn="t2")
    assert control.uncertain and control.question is None and "cannot be used" in control.notice
    assert kept.status == "blocked"


def test_seatbelt_denies_diary_and_sealed_requests_across_all_surfaces(tmp_path: Path) -> None:
    """M2-R07 / REQ-PRIV-04: raw diary and .git/learningos/sealed-requests are denied in every sandbox."""
    core = tmp_path / "LearningOS" / "repository"
    core.mkdir(parents=True)
    (core / ".codex").mkdir()
    (core / ".codex" / "config.toml").write_text(
        'model = "fixture-codex"\nmodel_reasoning_effort = "high"\n', encoding="utf-8",
    )
    (core.parent / "materials").mkdir()
    sealed_dir = core / ".git" / "learningos" / "sealed-requests"
    sealed_dir.mkdir(parents=True)
    sealed_file = sealed_dir / "req-secret.json"
    sealed_file.write_text('{"secret": "SEALED-CANARY"}', encoding="utf-8")

    diary_dir = core.parent / "reading-memory" / "diary"
    diary_dir.mkdir(parents=True)
    diary_file = diary_dir / "log.jsonl"
    diary_file.write_text("DIARY-CANARY\n", encoding="utf-8")

    # 1. study_fence protected_reads & read_study_file refuse BOTH diary and sealed-requests
    closed = {Path(os.path.realpath(p)) for p in protected_reads(core)}
    assert Path(os.path.realpath(sealed_dir)) in closed
    assert Path(os.path.realpath(core.parent / "reading-memory")) in closed
    for secret in (diary_file, sealed_file):
        with pytest.raises(StudyFenceRefused):
            read_study_file(str(secret), core_root=core, scratch_dir=None, cwd=core, label="secret")

    # 2. Codex policy denies sealed-requests and never grants diary
    argv = obsidian_chat_provider.codex_argv(
        "/fake/codex", core, None, tmp_path / "schema.json", False,
        config=obsidian_chat_provider.ProviderConfig("fixture-codex", "high"),
        extra_read_roots=(core.parent / "reading-memory" / "study",),
    )
    cfg = tomllib.loads("\n".join(argv[i + 1] for i, a in enumerate(argv) if a == "-c"))
    fs_map = cfg["permissions"]["phase-a"]["filesystem"]
    assert fs_map[str(sealed_dir.resolve())] == "none"
    assert str(diary_dir.resolve()) not in fs_map

    # 3. Claude must not grant an ancestor of sealed requests.
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    c_set = claude_settings(core, (core.parent / "reading-memory" / "study",), scratch)
    c_fs = c_set["sandbox"]["filesystem"]  # type: ignore[index]
    assert str(diary_dir.resolve()) not in c_fs["allowRead"]
    assert not any(sealed_file.is_relative_to(Path(p)) for p in c_fs["allowRead"])

    # 4. Gemini Seatbelt profile denies BOTH sealed-requests and diary (live macOS sandbox-exec!)
    g_prof = endpoint_profile(core, (core.parent / "reading-memory" / "study",), scratch)
    assert f'(deny file-read* (subpath {json.dumps(str(sealed_dir.resolve()))}))' in g_prof
    assert str(diary_dir.resolve()) not in g_prof
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        prof_path = tmp_path / "gemini-m2.sb"
        prof_path.write_text(g_prof, encoding="utf-8")
        for secret, canary in ((sealed_file, "SEALED-CANARY"), (diary_file, "DIARY-CANARY")):
            proc = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(prof_path), "/bin/cat", str(secret.resolve())],
                capture_output=True, text=True, timeout=10,
            )
            assert proc.returncode != 0 and canary not in proc.stdout

    # 5. study_launch Seatbelt profile denies BOTH sealed-requests and diary (live macOS sandbox-exec!)
    import study_launch
    sl_prof = study_launch.build_seatbelt_profile(core, home_dir=tmp_path / "home")
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        sl_path = tmp_path / "study-launch-m2.sb"
        sl_path.write_text(sl_prof, encoding="utf-8")
        for secret, canary in ((sealed_file, "SEALED-CANARY"), (diary_file, "DIARY-CANARY")):
            proc = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(sl_path), "/bin/cat", str(secret.resolve())],
                capture_output=True, text=True, timeout=10,
            )
            assert proc.returncode != 0 and canary not in proc.stdout


def test_correction_removes_independent_success_and_fences_course(library: Path) -> None:
    _note(library, "--kind", "went", "--unit", L01, "--attempt", "t1", "--label", "A",
          "--basis", "seen", "--how", "alone", "--outcome", "correct")
    correction = {"kind": "went", "unit": L01, "corrects_attempt": "t1", "text": "wrong sign"}
    _note(library, "--batch-json", json.dumps([correction]))
    tries = read_learner_memory(library)["recent_attempts"]
    assert len(tries) == 1 and not tries[0]["mastered_independently"]
    _note(library, "--batch-json", json.dumps([dict(correction, unit=OTHER)]), code=2)
    _, kept = _noted(library, {"kind": "went", "lecture": OTHER, "text": "wrong course"})
    assert not kept.committed_ids


def test_difficulties_with_matching_numbers_stay_separate_by_source() -> None:
    a = _event("e1", "stuck", topic="3a")
    b = _event("e2", "stuck", topic="3a")
    a["subject"]["source"], b["subject"]["source"] = "sheet-one", "sheet-two"
    assert len(_state(a, b)["stuck"]) == 2
    solved = _event("e3", "went", label="3a", subject=b["subject"], how="alone", outcome="correct")
    assert [r["event_id"] for r in _state(a, b, solved)["stuck"].values()] == ["e1"]
