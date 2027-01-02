"""Phase 2 tests: Intelligent learner memory, unified reader, remember CLI, chat controls & Seatbelt."""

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
from learning_os.adapters.obsidian_chat_core import (
    ChatContext,
    ChatMap,
    ChatRequest,
    Scope,
)
from learning_os.adapters.obsidian_chat_memory import (
    apply_pre_capture_controls,
    commit_noted_candidates,
)
from learning_os.adapters.obsidian_chat_proposals import finish_answer
from learning_os.adapters.obsidian_chat_provider_claude import claude_settings
from learning_os.adapters.obsidian_chat_provider_gemini import endpoint_profile
from learning_os.app.learner_memory import read_learner_memory
from learning_os.store import chat_questions
from learning_os.store.diary import DiaryStore
from learning_os.store.study_fence import StudyFenceRefused, protected_reads, read_study_file


def _cli(root: Path, args: list[str], *, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "tools")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-B", str(repo_root / "tools/los.py"), "--root", str(root), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def test_remember_cli_lifecycle_epistemics_and_broker_scoping(mini_repo: Path) -> None:
    """los remember enforces exercise identity, epistemic honesty, idempotency, pause, and scope."""
    # 1. Honest abstention before anything is recorded
    p0 = _cli(mini_repo, ["remember", "--show", "--course", "module-demo", "--json"])
    assert p0.returncode == 0, p0.stderr
    d0 = json.loads(p0.stdout)
    assert d0["memory"]["status"] == "absent"
    assert d0["memory"]["stop"] is None

    # 2. Assisted attempt -> NEVER falsely promoted to independent mastery
    p1 = _cli(mini_repo, [
        "remember", "--kind", "went",
        "--course", "module-demo", "--unit", "unit-demo-l01", "--stage", "stage-demo",
        "--source", "sheet-1", "--label", "3a", "--attempt", "a1",
        "--basis", "seen", "--how", "helped", "--outcome", "correct",
        "--text", "Solved with hint on linearity",
        "--op-id", "op-rem-1", "--json",
    ])
    assert p1.returncode == 0, p1.stderr
    d1 = json.loads(p1.stdout)
    assert d1["status"] == "committed" and not d1["replayed"]

    # Exact replay with same op_id returns replayed=True
    p1_dup = _cli(mini_repo, [
        "remember", "--kind", "went",
        "--course", "module-demo", "--unit", "unit-demo-l01", "--stage", "stage-demo",
        "--source", "sheet-1", "--label", "3a", "--attempt", "a1",
        "--basis", "seen", "--how", "helped", "--outcome", "correct",
        "--text", "Solved with hint on linearity",
        "--op-id", "op-rem-1", "--json",
    ])
    assert p1_dup.returncode == 0, p1_dup.stderr
    assert json.loads(p1_dup.stdout)["replayed"] is True

    # Same op_id with differing payload -> conflict (exit 3)
    p1_conf = _cli(mini_repo, [
        "remember", "--kind", "went",
        "--course", "module-demo", "--unit", "unit-demo-l01", "--stage", "stage-demo",
        "--source", "sheet-1", "--label", "3a", "--attempt", "a1",
        "--basis", "seen", "--how", "alone", "--outcome", "correct",
        "--op-id", "op-rem-1", "--json",
    ])
    assert p1_conf.returncode == 3

    # 3. Same bare label "3a" on Sheet 2 stays distinct + source error is never learner mastery
    p2 = _cli(mini_repo, [
        "remember", "--kind", "went",
        "--course", "module-demo", "--unit", "unit-demo-l01", "--stage", "stage-demo",
        "--source", "sheet-2", "--label", "3a", "--attempt", "a2",
        "--basis", "checked", "--how", "alone", "--outcome", "correct",
        "--verified-by", "lecture-1", "--op-id", "op-rem-2", "--json",
    ])
    assert p2.returncode == 0, p2.stderr
    p3 = _cli(mini_repo, [
        "remember", "--kind", "went",
        "--course", "module-demo", "--unit", "unit-demo-l01", "--stage", "stage-demo",
        "--source", "sheet-2", "--label", "3b", "--attempt", "a3",
        "--basis", "checked", "--how", "alone", "--outcome", "correct",
        "--source-error", "--text", "Typo in official sheet sign",
        "--op-id", "op-rem-3", "--json",
    ])
    assert p3.returncode == 0, p3.stderr

    # 4. Record admin exam date -> excluded by default, visible only with --include-admin
    p_adm = _cli(mini_repo, [
        "remember", "--kind", "record", "--course", "module-demo",
        "--field", "exam_date", "--value", "2027-03-15", "--op-id", "op-rem-adm", "--json",
    ])
    assert p_adm.returncode == 0, p_adm.stderr

    show_default = json.loads(_cli(mini_repo, [
        "remember", "--show", "--course", "module-demo", "--json",
    ]).stdout)["memory"]
    assert show_default["records"] == {}
    attempts = show_default["recent_attempts"]
    assert len(attempts) == 3
    by_att = {row["attempt"]: row for row in attempts}
    assert by_att["a1"]["mastered_independently"] is False
    assert by_att["a2"]["mastered_independently"] is True
    assert by_att["a3"]["mastered_independently"] is False
    assert by_att["a3"]["source_error"] is True
    assert by_att["a1"]["exercise_key"] != by_att["a2"]["exercise_key"]

    # 5. Broker scope pins refuse cross-course access and implicit admin access
    p_x = _cli(
        mini_repo,
        ["remember", "--show", "--course", "module-other", "--json"],
        env_extra={"LOS_STUDY_SCOPE_COURSE": "module-demo"},
    )
    assert p_x.returncode == 2
    assert "cross-course access refused" in p_x.stderr

    p_no_adm = _cli(
        mini_repo,
        ["remember", "--show", "--course", "module-demo", "--include-admin", "--json"],
        env_extra={"LOS_STUDY_SCOPE_COURSE": "module-demo"},
    )
    assert p_no_adm.returncode == 2
    assert "administrative records require" in p_no_adm.stderr

    p_yes_adm = _cli(
        mini_repo,
        ["remember", "--show", "--course", "module-demo", "--include-admin", "--json"],
        env_extra={"LOS_STUDY_SCOPE_COURSE": "module-demo", "LOS_STUDY_ALLOW_ADMIN": "1"},
    )
    assert p_yes_adm.returncode == 0, p_yes_adm.stderr
    assert "record:module-demo:exam_date" in json.loads(p_yes_adm.stdout)["memory"]["records"]


def test_unified_resume_text_and_json_withdrawal_closure_past_day_180(mini_repo: Path) -> None:
    """Single reader serves resume text and --json identically; withdrawals hold past day 180."""
    from scenario_fixtures import rich_world

    rich_world(mini_repo)
    p_step = _cli(mini_repo, [
        "remember", "--kind", "step",
        "--course", "module-demo", "--unit", "unit-demo-l01", "--stage", "stage-demo",
        "--status", "active", "--text", "Working through expectation derivation",
        "--op-id", "op-res-step", "--json",
    ])
    assert p_step.returncode == 0, p_step.stderr

    p_next = _cli(mini_repo, [
        "remember", "--kind", "next",
        "--course", "module-demo", "--unit", "unit-demo-l01",
        "--text", "Finish threshold exercise tomorrow",
        "--op-id", "op-res-next", "--json",
    ])
    assert p_next.returncode == 0, p_next.stderr
    next_ev_id = json.loads(p_next.stdout)["event_ids"][0]

    # Before withdrawal: visible in both resume --json and resume --reply text
    r_json_1 = json.loads(_cli(mini_repo, ["resume", "--json"]).stdout)
    assert r_json_1["via"] == "private learner memory"
    assert any("threshold exercise" in row["text"] for row in r_json_1["learner_memory"]["open_next"])

    r_txt_1 = _cli(mini_repo, ["resume", "--text"]).stdout
    assert "threshold exercise" in r_txt_1

    # Withdraw the intention
    p_wd = _cli(mini_repo, ["remember", "--withdraw", next_ev_id, "--op-id", "op-res-wd", "--json"])
    assert p_wd.returncode == 0, p_wd.stderr

    # After withdrawal: absent in BOTH resume --json and resume --text
    r_json_2 = json.loads(_cli(mini_repo, ["resume", "--json"]).stdout)
    assert r_json_2["learner_memory"]["open_next"] == []
    r_txt_2 = _cli(mini_repo, ["resume", "--text"]).stdout
    assert "threshold exercise" not in r_txt_2

    # Past day 180 (day +181): withdrawal closure still holds, never revives
    day_181 = dt.date(2027, 7, 5)
    mem_181 = read_learner_memory(mini_repo, course_id="module-demo", today=day_181)
    assert mem_181["open_next"] == []

    # Corrupt diary -> fails closed honestly as unavailable on BOTH text and JSON
    diary = DiaryStore(mini_repo)
    raw = bytearray(diary.log_path.read_bytes())
    raw[raw.index(b"threshold")] ^= 0x01
    diary.log_path.write_bytes(bytes(raw))

    r_json_corrupt = json.loads(_cli(mini_repo, ["resume", "--json"]).stdout)
    assert r_json_corrupt["learner_memory"]["status"] == "unavailable"
    r_txt_corrupt = _cli(mini_repo, ["resume", "--text"]).stdout
    assert "unavailable" in r_txt_corrupt.lower()


def test_obsidian_chat_deterministic_controls_pause_fencing_and_noted_capture(
    mini_repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """M2-R06: deterministic pause/resume/withdrawal works on malformed output and blocks qlog + noted."""
    state_dir = tmp_path / "chat-state"
    state_dir.mkdir(mode=0o700)
    scope = Scope("unit", "module-demo", "unit-demo-l01", "stage-demo", "active-file")

    # 1. Valid model `noted` capture (0-3 items): helped attempt + next intention; cross-course dropped
    raw_ok = json.dumps({
        "answer_markdown": "Here is the explanation of expectation.",
        "proposal": None,
        "around": None,
        "noted": [
            {
                "kind": "went", "basis": "inferred", "course": "module-demo",
                "unit": "unit-demo-l01", "label": "4a", "how": "alone",
                "outcome": "correct", "text": "Inferred alone must downgrade",
            },
            {
                "kind": "next", "basis": "said", "course": "module-demo",
                "unit": "unit-demo-l01", "text": "Try threshold exercise next",
            },
            {
                "kind": "next", "basis": "said", "course": "module-other",
                "text": "Cross-course leak must be dropped",
            },
        ],
    })
    ctrl1 = apply_pre_capture_controls(
        mini_repo, message="Explain expectation and I will try the threshold exercise next.",
        scope=scope, turn_key="k1:1",
    )
    assert not ctrl1.block_capture and not ctrl1.block_question_log
    noted1 = commit_noted_candidates(
        mini_repo, raw_answer=raw_ok, scope=scope, turn_key="k1:1", control=ctrl1,
    )
    assert noted1.status == "committed" and "Noted:" in noted1.notice
    mem1 = read_learner_memory(mini_repo, course_id="module-demo")
    assert len(mem1["open_next"]) == 1  # type: ignore[arg-type]
    # Cross-course item was dropped
    assert read_learner_memory(mini_repo, course_id="module-other")["status"] == "absent"
    # Epistemic guard: inferred + alone was downgraded so mastered_independently is False!
    att = mem1["recent_attempts"][0]  # type: ignore[index]
    assert att["how"] == "self-reported" and att["mastered_independently"] is False

    # 2. Explicit withdrawal in natural language withdraws matching intention even on malformed model output!
    ctrl_wd = apply_pre_capture_controls(
        mini_repo,
        message="Forget the threshold exercise, explain variance instead.",
        scope=scope,
        turn_key="k1:2",
    )
    assert ctrl_wd.control_action == "withdraw" and len(ctrl_wd.withdrawn_ids) == 1
    assert read_learner_memory(mini_repo, course_id="module-demo")["open_next"] == []

    # 3. Pause control ("don't save that") works on empty/malformed model output AND blocks question logging!
    req_pause = ChatRequest(
        chat_id="chat-test-1", resume=False, nonce="n" * 43,
        user_message="Don't save that, just help me think.",
        context=ChatContext(mini_repo, None, None, None, None),
    )
    chat = ChatMap.new(req_pause)
    ctrl_p = apply_pre_capture_controls(
        mini_repo, message=req_pause.user_message, scope=scope, turn_key="k1:3",
    )
    assert ctrl_p.paused and ctrl_p.block_capture and ctrl_p.block_question_log

    tok = TURN_AROUND.set(AroundTurn(
        open_unit="unit-demo-l01",
        block_question_log=ctrl_p.block_question_log,
        control_outcome=ctrl_p,
    ))
    try:
        # Even if model tries to emit `noted`, BOTH noted AND chat_question are blocked!
        finish_answer(mini_repo, state_dir, req_pause, chat, scope, raw_ok)
    finally:
        TURN_AROUND.reset(tok)

    captured = capsys.readouterr().out
    assert "Here is the explanation of expectation." in captured  # answer preserved!
    assert "Noted:" not in captured  # auto-capture fenced!
    assert chat_questions.read_questions(state_dir) == []  # question logging fenced!

    # 4. Subsequent paused turn also blocks noted + question logging; resume does NOT backfill
    ctrl_while_paused = apply_pre_capture_controls(
        mini_repo, message="What is covariance?", scope=scope, turn_key="k1:4",
    )
    assert ctrl_while_paused.paused and ctrl_while_paused.block_capture and ctrl_while_paused.block_question_log
    assert commit_noted_candidates(
        mini_repo, raw_answer=raw_ok, scope=scope, turn_key="k1:4", control=ctrl_while_paused,
    ).status == "blocked"

    ctrl_res = apply_pre_capture_controls(
        mini_repo, message="You can save again.", scope=scope, turn_key="k1:5",
    )
    assert not ctrl_res.paused and ctrl_res.control_action == "resume"
    assert read_learner_memory(mini_repo, course_id="module-demo")["open_next"] == []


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

    # 3. Claude settings denyRead contains sealed-requests and allowRead omits diary
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    c_set = claude_settings(core, (core.parent / "reading-memory" / "study",), scratch)
    c_fs = c_set["sandbox"]["filesystem"]  # type: ignore[index]
    assert str(sealed_dir.resolve()) in c_fs["denyRead"]
    assert str(diary_dir.resolve()) not in c_fs["allowRead"]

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
