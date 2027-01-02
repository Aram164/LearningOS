"""Tests for readable replies switch (--text, LOS_REPLY, LOS_OPEN_LECTURE, pure text renderer)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
from repo_builders import LOS, add_curriculum, rich_fixture, run_los

from learning_os.adapters.cli_entry import _choose_reply_form
from learning_os.app import pipeline as pipeline_module
from learning_os.app.handlers import load_all
from learning_os.app.proposal import Result
from learning_os.app.registry import REGISTRY
from learning_os.app.render import RenderPurityError
from learning_os.app.study_replies import format_command, text_reply_payload
from learning_os.store.fingerprint import canonical_fingerprint

load_all()


def _run_env(repo, *argv: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-B", str(LOS), "--root", str(repo), *argv],
        capture_output=True,
        text=True,
        cwd=repo,
        env=env,
    )


def test_five_commands_keep_default_and_json_identical(mini_repo):
    route_id, _ = rich_fixture(mini_repo)
    commands = [
        ("inspect", "unit-demo-l01"),
        ("practice-context", "note-demo"),
        ("material-search", "variance"),
        ("material-span", "unit-demo-l01", route_id),
        ("resume",),
    ]
    for cmd in commands:
        plain = run_los(mini_repo, *cmd)
        as_json = run_los(mini_repo, *cmd, "--json")
        assert plain.returncode == 0, (cmd, plain.stderr)
        assert as_json.returncode == 0, (cmd, as_json.stderr)
        if cmd[0] == "resume":
            assert "unit-demo-l01" in plain.stdout or "stage-demo" in plain.stdout
            resume_payload = json.loads(as_json.stdout)
            assert resume_payload["via"] == "resume pointer"
            assert "unit-demo-l01" in as_json.stdout
        else:
            assert plain.stdout == as_json.stdout, cmd
            assert json.loads(plain.stdout) == json.loads(as_json.stdout), cmd


def _as_agent(repo, *argv: str) -> subprocess.CompletedProcess[str]:
    """What an agent gets: no reply form set for the process, no option."""
    env = {key: value for key, value in os.environ.items() if key != "LOS_REPLY"}
    return subprocess.run([sys.executable, "-B", str(LOS), "--root", str(repo), *argv],
                          capture_output=True, text=True, cwd=repo, env=env)


def _is_record(text: str) -> bool:
    try:
        return isinstance(json.loads(text), (dict, list))
    except json.JSONDecodeError:
        return False


def test_a_study_read_answers_as_text_and_json_gives_the_record(mini_repo):
    route_id, _ = rich_fixture(mini_repo)
    for cmd in (
        ("inspect", "unit-demo-l01"), ("material-span", "unit-demo-l01", route_id), ("resume",),
        ("material-search", "variance"), ("study-kept",),
        ("search", "expected"), ("note-read", "note-demo"),
    ):
        plain, record = _as_agent(mini_repo, *cmd), _as_agent(mini_repo, *cmd, "--json")
        assert plain.returncode == 0, (cmd, plain.stderr)
        assert plain.stdout.strip() and not _is_record(plain.stdout), cmd
        assert _is_record(record.stdout), (cmd, record.stderr)
        assert record.stdout == run_los(mini_repo, *cmd, "--json").stdout, cmd


def test_an_option_only_the_record_has_gives_the_record(mini_repo):
    rich_fixture(mini_repo)
    for cmd in (("search", "expected", "--page"), ("search", "expected", "--projection", "agent"),
                ("note-read", "note-demo", "--projection", "agent"), ("material-search", "variance", "--compact")):
        assert _is_record(_as_agent(mini_repo, *cmd).stdout), cmd
    assert not _is_record(_as_agent(mini_repo, "material-search", "variance", "--projection", "full").stdout)


def test_a_note_reads_as_it_stands_by_headings_and_by_part(mini_repo):
    path = mini_repo / "knowledge/notes/mathematics/note-demo.md"
    head = path.read_text(encoding="utf-8").partition("Body prose.")[0]
    body = "# One\n\nA $\\frac{1}{2}$ stands here.\n\n## Two\n\n" + "word " * 1800 + "\n\n## Three\n\nlast words\n"
    path.write_text(head + body, encoding="utf-8")
    whole = _as_agent(mini_repo, "note-read", "note-demo").stdout
    assert whole.startswith("Demo note · note-demo\n\n# One\n\nA $\\frac{1}{2}$ stands here.")
    assert "type: note" not in whole
    assert "Cut here. Still to read: 1 Two; 2 Three." in whole and "`note-read note-demo --section 1,2`" in whole
    assert _as_agent(mini_repo, "note-read", "note-demo", "--toc").stdout.splitlines()[1:] == [
        "0 One", "  1 Two", "  2 Three", "Read a part: `note-read note-demo --section N` (also 3,4)"]
    part = _as_agent(mini_repo, "note-read", "note-demo", "--section", "Three").stdout
    assert "last words" in part and "word word" not in part


def test_record_search_names_each_match_once_and_says_what_is_missing(mini_repo):
    rich_fixture(mini_repo)
    found = _as_agent(mini_repo, "search", "expected value").stdout
    assert "Expected value · concept-expected-value" in found
    assert "knowledge/concepts.yaml" not in found
    none = _as_agent(mini_repo, "search", "expected zzqq")
    assert none.stdout.startswith('None of his records holds all of "expected zzqq"') and "zzqq=0" in none.stdout
    notes = _as_agent(mini_repo, "search", "prose", "--type", "note", "--content").stdout
    assert "Demo note · note-demo\n  " in notes and "`note-read NOTE-ID" in notes


def test_notes_that_hold_the_words_come_in_the_order_of_their_fit(mini_repo):
    """The note about a thing stands before notes that only mention it, and its section opens by name."""
    path = mini_repo / "knowledge/notes/mathematics/note-demo.md"
    head = path.read_text(encoding="utf-8").partition("Body prose.")[0]
    filler = "other words about something else entirely " * 20
    path.write_text(head + f"# Demo note\n\n{filler}kernel trick\n\n{filler}\n", encoding="utf-8")
    path.with_name("note-zz-kernel.md").write_text(
        head.replace("note-demo", "note-zz-kernel").replace("Demo note", "Kernel note")
        + f"# Kernel note\n\n{filler}\n\n## The trick\n\nThe kernel trick: a kernel replaces the product. {'Long part. ' * 60}\n",
        encoding="utf-8")
    lines = _as_agent(mini_repo, "search", "kernel trick", "--type", "note", "--content").stdout.splitlines()
    assert lines[1] == "Kernel note · note-zz-kernel"
    assert lines[2].startswith("  The trick: The kernel trick: a kernel replaces the product. Long part.")
    assert lines[3] == "Demo note · note-demo"
    opened = _as_agent(mini_repo, "note-read", "note-zz-kernel", "--section", "The trick").stdout
    assert "a kernel replaces the product" in opened and "other words" not in opened
    # Machine and readable forms keep the same fit order; machine form omits passage.
    record = json.loads(run_los(
        mini_repo, "search", "kernel trick", "--type", "note", "--content", "--json").stdout)
    assert [row["id"] for row in record["items"]] == ["note-zz-kernel", "note-demo"]
    assert "passage" not in record["items"][0]


def test_default_and_json_outputs_match_immutable_step0_baseline(mini_repo, tmp_path):
    """F6: default and JSON output of the five read commands stay as at Core 36c0c52c, byte for byte apart from the state checksum."""
    from pathlib import Path

    rich_fixture(mini_repo)
    baseline = json.loads(
        (Path(__file__).parent / "fixtures/step1_baseline/step0_default_outputs.json").read_text(
            encoding="utf-8"
        )
    )
    assert baseline["after"] == "Core 36c0c52c (step 0 landing base)"
    observations = tmp_path / "now.json"
    observations.write_text('{"now": "2026-12-24T12:00:00+01:00"}\n', encoding="utf-8")
    env_extra = {"LOS_OBSERVATIONS": str(observations)}
    # The checksum names the state of the world, contract files included, so it
    # changes with every contract step; everything around it must not.
    recorded_state = set(re.findall(
        r'"snapshot_id":"(sha256:[0-9a-f]{64})"',
        "".join(entry["default"]["stdout"] for entry in baseline["commands"])))
    assert len(recorded_state) == 1
    current_state = f"sha256:{canonical_fingerprint(mini_repo)}"
    for entry in baseline["commands"]:
        argv = entry["argv"]
        for mode, extra in (("default", []), ("json", ["--json"])):
            expected = entry[mode]
            got = _run_env(mini_repo, *argv, *extra, env_extra=env_extra)
            recorded_stdout = expected["stdout"].replace(next(iter(recorded_state)), current_state)
            # Step 6.1 closed stage.note.write; resume's Next line now names unit.note.append.
            recorded_stdout = recorded_stdout.replace(
                "--capability stage.note.write --payload {unit_id, stage_id, text}",
                "--capability unit.note.append --payload {unit_id, stage_id: [...], text}",
            ).replace(
                "los capability stage.note.write --payload-file",
                "los capability unit.note.append --payload-file",
            )
            got_stdout = got.stdout
            if argv[0] == "material-search":
                # ADR-034: words and meaning together are the default, and the record says so.
                got_stdout = got_stdout.replace('"semantic":{"requested_mode":"hybrid"},', "")
            if argv[0] in ("material-search", "material-span"):
                # I-7 added one completeness block to these two; nothing else may move.
                block = json.loads(got_stdout)["completeness"]
                added = f',"completeness":{json.dumps(block, ensure_ascii=False, separators=(",", ":"))}'
                assert got_stdout.count(added) == 1
                got_stdout = got_stdout.replace(added, "")
            assert (got.returncode, got_stdout, got.stderr) == (
                expected["returncode"], recorded_stdout, expected["stderr"],
            ), (argv, mode)


def test_los_reply_env_ignored_when_json_given(mini_repo, monkeypatch):
    add_curriculum(mini_repo)
    entry = REGISTRY["inspect"]
    monkeypatch.setitem(
        REGISTRY,
        "inspect",
        replace(entry, text=lambda view: f"TEXT {view['id']}"),
    )
    without_env = run_los(mini_repo, "inspect", "unit-demo-l01", "--json")
    with_env = _run_env(
        mini_repo,
        "inspect",
        "unit-demo-l01",
        "--json",
        env_extra={"LOS_REPLY": "text", "LOS_OPEN_LECTURE": "unit-demo-l01"},
    )
    assert with_env.returncode == 0, with_env.stderr
    assert with_env.stdout == without_env.stdout
    assert json.loads(with_env.stdout)["id"] == "unit-demo-l01"


def test_los_reply_env_leaves_status_unchanged(mini_repo):
    add_curriculum(mini_repo)
    baseline = run_los(mini_repo, "status")
    with_env = _run_env(mini_repo, "status", env_extra={"LOS_REPLY": "text"})
    assert with_env.returncode == baseline.returncode
    assert with_env.stdout == baseline.stdout
    assert with_env.stderr == baseline.stderr


def test_los_reply_env_preserves_unit_note_text_argument(mini_repo, monkeypatch):
    import los

    add_curriculum(mini_repo)
    monkeypatch.setenv("LOS_REPLY", "text")
    parsed = los.build_parser().parse_args(["unit-note", "unit-demo-l01", "--text", "words"])
    _choose_reply_form(parsed)
    assert parsed.text == "words"
    assert not hasattr(parsed, "reply")

    baseline = run_los(mini_repo, "unit-note", "unit-demo-l01", "--text", "words")
    proc = _run_env(
        mini_repo,
        "unit-note",
        "unit-demo-l01",
        "--text",
        "words",
        env_extra={"LOS_REPLY": "text"},
    )
    assert proc.returncode == baseline.returncode
    assert proc.stdout == baseline.stdout
    assert proc.stderr == baseline.stderr


def test_text_renderer_switch_flags_env_and_purity(mini_repo, monkeypatch):
    add_curriculum(mini_repo)
    captured: dict[str, object] = {}
    orig_entry = REGISTRY["inspect"]

    def fake_handler(ctx, req):
        captured["req"] = dict(req)
        return Result(
            {"id": req["id"], "snapshot_id": "sha256:abc"},
            text_view={
                "reply": req.get("reply"),
                "lecture": req.get("lecture"),
                "snapshot_id": "sha256:abc",
            },
        )

    def fake_text(view: dict[str, object]) -> str:
        return f"lec={view.get('lecture')} cmd={format_command('inspect "X"', view)}"

    monkeypatch.setitem(
        REGISTRY,
        "inspect",
        replace(orig_entry, handler=fake_handler, text=fake_text),
    )

    from contextlib import redirect_stdout

    # 1. Explicit --text prints commands ending with ` --text`.
    from io import StringIO

    import los

    buf = StringIO()
    with redirect_stdout(buf):
        rc = los.main(["--root", str(mini_repo), "inspect", "unit-demo-l01", "--text"])
    assert rc == 0
    assert buf.getvalue() == 'lec=None cmd=inspect "X" --text\n'
    assert captured["req"]["reply"] == "text"

    # 2. LOS_REPLY=text + LOS_OPEN_LECTURE sets reply='chat' and fills empty lecture.
    monkeypatch.setenv("LOS_REPLY", "text")
    monkeypatch.setenv("LOS_OPEN_LECTURE", "unit-demo-l01")
    buf = StringIO()
    with redirect_stdout(buf):
        rc = los.main(["--root", str(mini_repo), "inspect", "concept-demo"])
    assert rc == 0
    assert buf.getvalue() == 'lec=unit-demo-l01 cmd=inspect "X"\n'
    assert captured["req"]["reply"] == "chat"
    assert captured["req"]["lecture"] == "unit-demo-l01"

    # 3. Explicit --text and --lecture win over env values.
    buf = StringIO()
    with redirect_stdout(buf):
        rc = los.main(
            [
                "--root",
                str(mini_repo),
                "inspect",
                "concept-demo",
                "--text",
                "--lecture",
                "unit-explicit",
            ]
        )
    assert rc == 0
    assert buf.getvalue() == 'lec=unit-explicit cmd=inspect "X" --text\n'
    assert captured["req"]["reply"] == "text"
    assert captured["req"]["lecture"] == "unit-explicit"

    # 4. --json still wins over LOS_REPLY=text and --text.
    buf = StringIO()
    with redirect_stdout(buf):
        rc = los.main(
            [
                "--root",
                str(mini_repo),
                "inspect",
                "unit-demo-l01",
                "--text",
                "--json",
            ]
        )
    assert rc == 0
    assert json.loads(buf.getvalue()) == {"id": "unit-demo-l01", "snapshot_id": "sha256:abc"}

    # 5. Outcome.payload becomes text-reply envelope when text renderer runs.
    ns = SimpleNamespace(
        root=str(mini_repo),
        json=False,
        reply="text",
        lecture=None,
        id="unit-demo-l01",
        more_ids=None,
    )
    outcome = pipeline_module.run_cli(mini_repo, "inspect", ns)
    assert outcome.exit_code == 0
    assert outcome.payload == text_reply_payload("sha256:abc")

    # 6. Purity check catches mutation inside text renderer.
    monkeypatch.setenv("LOS_ARCH_RENDER_CHECK", "1")
    monkeypatch.setitem(
        REGISTRY,
        "inspect",
        replace(
            orig_entry,
            handler=fake_handler,
            text=lambda view: view.update({"mutated": True}) or "bad",  # type: ignore[func-returns-value]
        ),
    )
    with pytest.raises(RenderPurityError):
        pipeline_module.run_cli(mini_repo, "inspect", ns)


def test_same_reply_material_titles_keep_every_hit_and_source_boundary():
    from learning_os.app.study_replies import material_search_text

    title = "A comprehensive introduction to the theory of data systems"
    rows = [
        {"rank": i, "book": book, "sha256": sha, "page": i, "snippet": f"proof {i}",
         "handle": f"{sha[:12]}:{i}", "section_title": f"Chapter {i}"}
        for i, (book, sha) in enumerate([
            (title, "a" * 64), (title, "a" * 63 + "b"), (title, "a" * 64),
            (title + " II", "a" * 64), (title, ""), (title, ""),
            ("Short", "b" * 64), ("Short", "b" * 64),
        ], 1)
    ]
    rows[2].update(machine_read=True, others=[4, 9])
    view = {"query": "systems", "rows": rows, "digest16": "f" * 16,
            "completeness": {"continuation": {"next_offset": 8}}}
    rendered = material_search_text(view)
    plain = material_search_text({**view, "rows": [{**r, "sha256": ""} for r in rows]})
    assert len(rendered) < len(plain)
    assert rendered.replace("same title as rank 1", title) == plain
    assert "3 same title as rank 1 · pdf p. 3 · Chapter 3 · read by machine" in rendered
    assert " · also p. 4, 9" in rendered and "--offset 8 --expected-observations" in rendered
    assert rows[2]["book"] == title
    assert material_search_text({"hypotheses": [view, view]}).count("same title as rank 1") == 2


def test_same_reply_topic_commands_keep_each_target_and_budget():
    from learning_os.app.study_replies import render_lookup, render_topic

    topics = [{"id": f"concept-{i}", "label": f"Topic {i}"} for i in range(3)]
    result, shown = render_lookup({"topics": topics})
    assert shown == [topic["id"] for topic in topics]
    assert result.count("material-span ROUTE-ID") == result.count("material-search") == 1
    for topic in topics:
        assert f'practice-context "{topic["label"]}"' in result
        assert render_topic(topic).split("\nNext:")[0] in result
    assert render_lookup({"topics": topics[:1]})[0] == render_topic(topics[0])
