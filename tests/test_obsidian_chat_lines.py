"""Tests for Package 1.9: four lines under an answer, no-page notice, settle_around, and /lines."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from conftest import REPO_ROOT
from repo_builders import add_curriculum, rich_fixture

from learning_os.adapters import obsidian_chat, obsidian_chat_proposals
from learning_os.adapters.obsidian_chat import (
    ChatContext,
    ChatRequest,
    handle_chat,
    load_chat_config,
)
from learning_os.adapters.obsidian_chat_around import read_around, settle_around
from learning_os.adapters.obsidian_chat_core import Scope, load_map
from learning_os.adapters.obsidian_chat_provider_claude import _structured_answer
from learning_os.adapters.obsidian_chat_provider_gemini import _validate_structured_output
from learning_os.store.materials.presentation import material_open_url

PROTOTYPE_REPLIES = (
    REPO_ROOT.parents[3]
    / "outputs/2026-12-23-learningos-final-plan/prototype/replies.py"
)


def _init_git(root: Path) -> Path:
    resolved = root.resolve()
    (resolved / ".codex").mkdir(exist_ok=True)
    (resolved / ".codex/config.toml").write_text(
        'model = "fixture-codex"\nmodel_reasoning_effort = "high"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", str(resolved)], check=True)
    subprocess.run(["git", "-C", str(resolved), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(resolved), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(resolved), "add", "."], check=True)
    subprocess.run(["git", "-C", str(resolved), "commit", "-q", "-m", "baseline"], check=True)
    return resolved


def _state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, object] | None = None) -> Path:
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700, exist_ok=True)
    if config is not None:
        (state / "config.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    return state


def _req(
    root: Path,
    message: str,
    *,
    chat_id: str | None = None,
    resume: bool = False,
    open_view: dict[str, object] | None = None,
) -> ChatRequest:
    cid = chat_id or str(uuid4())
    return ChatRequest(
        chat_id=cid,
        resume=resume,
        nonce="m" * 43,
        user_message=message,
        context=ChatContext(root, None, None, None, None, open_view=open_view),
    )


def _mock_codex_sequence(monkeypatch: pytest.MonkeyPatch, payloads: list[dict[str, object]]) -> list[str]:
    seen_prompts: list[str] = []
    queue = list(payloads)
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")

    def fake_turn(_r, _cmd, _env, prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        del provider, recorder
        seen_prompts.append(prompt)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("", encoding="utf-8")
        on_thread("83fecf57-abe3-4662-aba2-78cf843114f1")
        return 0, json.dumps(queue.pop(0), ensure_ascii=False)

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)
    return seen_prompts


def test_settle_around_prevents_claude_and_gemini_schema_discard(tmp_path: Path) -> None:
    """Missing or malformed `around` resets to null before schema validation so answers stay valid."""
    base = {"answer_markdown": "Here is the answer.", "proposal": None}
    for bad in (
        {"answer_markdown": "Ok", "proposal": None},
        {**base, "around": "not-an-object"},
        {**base, "around": {"about": "concept-expected-value", "worth": None, "skip": "bogus-skip"}},
        {**base, "around": {"about": "concept-expected-value", "worth": None, "skip": None, "extra": 1}},
    ):
        claude_event = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "structured_output": bad,
        }
        claude_json = _structured_answer(claude_event)
        assert claude_json
        assert json.loads(claude_json)["around"] is None
        gemini_json = _validate_structured_output(bad)
        assert gemini_json
        assert json.loads(gemini_json)["around"] is None

    # Valid around survives untouched.
    valid = {
        **base,
        "around": {"about": "concept-expected-value", "worth": None, "skip": "only-this"},
    }
    settled, reason = settle_around(valid)
    assert reason is None and settled == valid
    note, read_reason = read_around(json.dumps(valid))
    assert read_reason is None and note is not None and note.skip == "only-this"

    # Non-around schema violations still fail closed in both providers.
    bad_extra = {**base, "around": None, "unexpected": 1}
    assert _validate_structured_output(bad_extra) == ""
    assert _structured_answer({"type": "result", "subtype": "success", "is_error": False, "structured_output": bad_extra}) == ""


def test_four_lines_behavior_once_skip_worth_fallback_and_order(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify once-per-topic, skip modes, wrong around fallback, unknown worth, proposal ordering, and Danke!"""
    rich_fixture(mini_repo)
    # Give unit-demo-l01 a second concept so lookup recognizes it reliably and mark module academic.
    root = _init_git(mini_repo)
    state = _state_dir(tmp_path, monkeypatch, {"schema": "learningos-chat-config/2", "provider": "codex"})
    open_view = {"type": "learningos-unit", "unit": "unit-demo-l01", "stage": None, "concept": None}
    chat_id = str(uuid4())

    _mock_codex_sequence(monkeypatch, [
        # Turn 1: valid around on Expected value, no page link, plus a proposal -> answer -> 4 lines -> no-page -> proposal!
        {
            "answer_markdown": "Expected value is the weighted mean.",
            "proposal": {
                "capability": "unit.note.append",
                "payload_json": json.dumps({"unit_id": "unit-demo-l01", "text": "Summary note."}),
                "rationale": "Save requested summary.",
            },
            "around": {"about": "Expected value", "worth": "route-missing-id", "skip": None},
        },
        # Turn 2: same topic again without page link -> NO repeated 4 lines, but no-page still prints.
        {
            "answer_markdown": "Notice linearity also holds.",
            "proposal": None,
            "around": {"about": "Expected value", "worth": None, "skip": None},
        },
        # Turn 3: skip=only-this -> neither 4 lines nor no-page.
        {
            "answer_markdown": "One formula only.",
            "proposal": None,
            "around": {"about": "Expected value", "worth": None, "skip": "only-this"},
        },
        # Turn 4: wrong around word on Variance-like lookup -> answer still prints, lines from lookup topic!
        {
            "answer_markdown": f"See [Slide, p. 1]({material_open_url('sha256:' + 'a' * 64, 1)}).",
            "proposal": None,
            "around": {"about": "Expected value", "worth": None, "skip": "invalid-skip"},
        },
        # Turn 5: "Danke!" with no-topic and nothing recognized -> nothing extra printed.
        {
            "answer_markdown": "Gern geschehen!",
            "proposal": None,
            "around": {"about": None, "worth": None, "skip": "no-topic"},
        },
    ])

    # Turn 1
    assert handle_chat(root, _req(root, "Erklär mir den Expected value bitte.", chat_id=chat_id, open_view=open_view), lambda: "/fake/codex") == 0
    out1 = capsys.readouterr().out
    assert "Expected value is the weighted mean." in out1
    assert "**Expected value**" in out1
    assert "- **Hängt zusammen:**" in out1
    assert "- **Lohnt sich:**" in out1 and "noch nichts eingetragen" not in out1.split("**Lohnt sich:**")[1].splitlines()[0]
    assert "In dieser Antwort steht keine Seite aus deinem Material." in out1
    assert "LearningOS checked change" in out1
    assert out1.index("Expected value is the weighted mean.") < out1.index("**Expected value**")
    assert out1.index("**Expected value**") < out1.index("In dieser Antwort steht keine Seite")
    assert out1.index("In dieser Antwort steht keine Seite") < out1.index("LearningOS checked change")

    # Turn 2: repeated same topic -> no 4 lines, but academic topic without page link still warns once.
    assert handle_chat(root, _req(root, "Und noch ein Detail zu Expected value?", chat_id=chat_id, resume=True, open_view=open_view), lambda: "/fake/codex") == 0
    out2 = capsys.readouterr().out
    assert "Notice linearity also holds." in out2
    assert "**Expected value**" not in out2
    assert "In dieser Antwort steht keine Seite aus deinem Material." in out2

    # Turn 3: skip=only-this -> suppress both 4 lines and no-page (and keep topic shown clean).
    assert handle_chat(root, _req(root, "Just give the definition.", chat_id=chat_id, resume=True, open_view=open_view), lambda: "/fake/codex") == 0
    out3 = capsys.readouterr().out
    assert "One formula only." in out3
    assert "Connects" not in out3 and "No page from your material" not in out3

    # Turn 4: invalid around word in fresh chat -> answer prints, lines come from topic LearningOS found, logged.
    chat2_id = str(uuid4())
    assert handle_chat(root, _req(root, "Explain Expected value", chat_id=chat2_id, open_view=open_view), lambda: "/fake/codex") == 0
    out4 = capsys.readouterr().out
    assert "See [Slide, p. 1](obsidian://learningos-material?" in out4
    assert "**Expected value**" in out4
    assert "- **Connects:**" in out4
    assert "No page from your material" not in out4  # page link present!
    assert "around-settled" in (state / "log.jsonl").read_text(encoding="utf-8")

    # Turn 5: "Danke!" -> nothing printed beyond answer text.
    chat3_id = str(uuid4())
    assert handle_chat(root, _req(root, "Danke!", chat_id=chat3_id, open_view=open_view), lambda: "/fake/codex") == 0
    out5 = capsys.readouterr().out
    assert out5.strip().endswith("Gern geschehen!")
    assert "Hängt zusammen" not in out5 and "Seite" not in out5


def test_lines_config_asked_off_invalid_and_slash_lines(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """ChatConfig.lines controls auto printing, rejects invalid values, and /lines works in any valid setting."""
    rich_fixture(mini_repo)
    root = _init_git(mini_repo)
    state = _state_dir(tmp_path, monkeypatch, {"schema": "learningos-chat-config/2", "provider": "codex", "lines": "invalid"})
    bad = load_chat_config(state)
    assert bad.error is not None
    assert handle_chat(root, _req(root, "Explain Expected value"), lambda: "/fake/codex") == 0
    assert "configuration could not be read" in capsys.readouterr().out

    open_view = {"type": "learningos-unit", "unit": "unit-demo-l01", "stage": None, "concept": None}
    for setting in ("asked", "off"):
        (state / "config.json").write_text(
            json.dumps({"schema": "learningos-chat-config/2", "provider": "codex", "lines": setting}),
            encoding="utf-8",
        )
        chat_id = str(uuid4())
        _mock_codex_sequence(monkeypatch, [
            {
                "answer_markdown": f"Answer under {setting}.",
                "proposal": None,
                "around": {"about": "Expected value", "worth": None, "skip": None},
            }
        ])
        assert handle_chat(root, _req(root, "Was ist Expected value?", chat_id=chat_id, open_view=open_view), lambda: "/fake/codex") == 0
        out = capsys.readouterr().out
        assert f"Answer under {setting}." in out
        assert "**Expected value**" not in out  # not printed automatically under asked/off

        # /lines prints the 4 lines for the last topic in chat without starting any agent!
        monkeypatch.setattr(obsidian_chat, "run_session_turn", lambda *a, **kw: pytest.fail("/lines must start no agent"))
        assert handle_chat(root, _req(root, "/lines", chat_id=chat_id, resume=True, open_view=open_view)) == 0
        slash_out = capsys.readouterr().out
        assert "**Expected value**" in slash_out
        assert "- **Hängt zusammen:**" in slash_out


def test_around_error_prints_nothing_and_logs_one_line(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Any error computing the four lines prints nothing extra and logs around-failed."""
    add_curriculum(mini_repo)
    root = _init_git(mini_repo)
    state = _state_dir(tmp_path, monkeypatch, {"schema": "learningos-chat-config/2", "provider": "codex"})
    req = _req(root, "Explain something")
    map_obj = obsidian_chat.ChatMap.new(req)
    monkeypatch.setattr(obsidian_chat_proposals, "render_answer_around", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    obsidian_chat_proposals.finish_answer(
        root, state, req, map_obj, Scope(),
        json.dumps({"answer_markdown": "Clean answer.", "proposal": None, "around": None}),
    )
    out = capsys.readouterr().out
    assert out.strip() == "Clean answer."
    assert "around-failed" in (state / "log.jsonl").read_text(encoding="utf-8")


@pytest.mark.full_repo
def test_four_lines_match_prototype_on_real_repo_de_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Checked-in real-repo parity: four lines match `replies.py . lines Backpropagation --open unit-aml-l09 --lang de --labels`."""
    if not PROTOTYPE_REPLIES.is_file():
        pytest.skip(f"prototype replies missing: {PROTOTYPE_REPLIES}")
    proto = subprocess.run(
        [sys.executable, "-B", str(PROTOTYPE_REPLIES), str(REPO_ROOT),
         "lines", "Backpropagation", "--open", "unit-aml-l09", "--lang", "de", "--labels"],
        capture_output=True, text=True, check=True,
    )
    expected_lines = proto.stdout.rsplit("\n\n-- ", 1)[0].strip()

    state = _state_dir(tmp_path, monkeypatch, {"schema": "learningos-chat-config/2", "provider": "codex"})
    open_view = {"type": "learningos-unit", "unit": "unit-aml-l09", "stage": None, "concept": None}
    chat_id = str(uuid4())
    _mock_codex_sequence(monkeypatch, [
        {
            "answer_markdown": "Backprop wendet die Kettenregel an.",
            "proposal": None,
            "around": {"about": "Backpropagation", "worth": None, "skip": None},
        },
        {
            "answer_markdown": "Noch ein Hinweis zur Kettenregel.",
            "proposal": None,
            "around": {"about": "Backpropagation", "worth": None, "skip": None},
        },
    ])

    req1 = _req(REPO_ROOT, "Erklär mir Backpropagation in AML 9.", chat_id=chat_id, open_view=open_view)
    assert handle_chat(REPO_ROOT, req1, lambda: "/fake/codex") == 0
    out1 = capsys.readouterr().out
    assert expected_lines in out1
    assert "In dieser Antwort steht keine Seite aus deinem Material." in out1
    saved = load_map(state, req1)
    assert saved is not None and saved.shown is not None
    assert "concept-backpropagation" in saved.shown.get("lines", [])
    assert saved.shown.get("last") == ["concept-backpropagation", "de"]

    # Second answer on Backpropagation omits repeated 4 lines.
    req2 = _req(REPO_ROOT, "Und was noch?", chat_id=chat_id, resume=True, open_view=open_view)
    assert handle_chat(REPO_ROOT, req2, lambda: "/fake/codex") == 0
    out2 = capsys.readouterr().out
    assert "**Backpropagation**" not in out2
    assert "In dieser Antwort steht keine Seite aus deinem Material." in out2
