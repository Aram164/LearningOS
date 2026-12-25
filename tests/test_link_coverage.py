from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import link_coverage


def test_partner_pairs_exclude_connected_rejected_and_withdrawn_with_sparse_books() -> None:
    pages = {
        "alpha": {("sha-a", 1)},
        "beta": {("sha-a", 1)},
        "gamma": {("sha-g", 2)},
        "delta": {("sha-g", 2)},
        "epsilon": {("sha-e", 3)},
        "zeta": {("sha-e", 3)},
        "eta": {("sha-eta", 4)},
        "theta": {("sha-eta", 4)},
    }
    excluded = {
        frozenset(("alpha", "beta")),      # connected active
        frozenset(("gamma", "delta")),     # rejected / vetoed
        frozenset(("epsilon", "zeta")),    # withdrawn / retracted
    }
    kept, suppressed, alone = link_coverage.partner_pairs(pages, excluded)
    kept_pairs = {frozenset((a, b)) for a, b, _books, _score in kept}
    assert suppressed == 3
    assert kept_pairs == {frozenset(("eta", "theta"))}
    assert [books for _a, _b, books, _score in kept] == [1]  # sparse single-book suggestion kept
    assert kept_pairs.isdisjoint(excluded)
    assert alone == {"eta", "theta"}


def test_partner_pairs_never_name_connected_rejected_or_withdrawn_pairs() -> None:
    pages = {
        "alpha": {("sha-1", 1)},
        "beta": {("sha-1", 1)},
        "gamma": {("sha-2", 2)},
        "delta": {("sha-2", 2)},
        "epsilon": {("sha-3", 3)},
        "zeta": {("sha-3", 3)},
        "eta": {("sha-4", 4)},
        "theta": {("sha-4", 4)},
    }
    repo = SimpleNamespace(
        relations=[
            {"from": "concept-alpha", "type": "requires", "to": "concept-beta", "status": "active"},
            {"from": "concept-gamma", "type": "applies-in", "to": "concept-delta", "status": "vetoed"},
            {"from": "concept-epsilon", "type": "motivates", "to": "concept-zeta", "status": "retracted"},
        ],
        concepts={},
        units={},
        modules={},
    )
    original_names = link_coverage._partner_names
    original_pages = link_coverage._pages_of
    original_index = link_coverage._material_index
    try:
        link_coverage._partner_names = lambda _repo: {topic: [topic] for topic in pages}
        link_coverage._material_index = lambda _root: Path("unused.sqlite3")
        link_coverage._pages_of = lambda _path, _names: pages
        report = link_coverage.partners_report(repo, Path("."), None)
    finally:
        link_coverage._partner_names = original_names
        link_coverage._pages_of = original_pages
        link_coverage._material_index = original_index
    assert "connected, rejected or withdrawn" in report
    assert "3 partner suggestion(s) left out" in report
    for a, b in (("alpha", "beta"), ("gamma", "delta"), ("epsilon", "zeta")):
        assert f"{a} ~ {b}" not in report
    assert "eta ~ theta" in report


def test_link_coverage_prints_course_coverage_and_sample_sheet(repo_root: Path, mini_repo: Path) -> None:
    from repo_builders import rich_fixture

    rich_fixture(mini_repo)
    tool = repo_root / "tools" / "link_coverage.py"
    coverage = subprocess.run(
        [sys.executable, "-B", str(tool), "--root", str(repo_root), "M2"],
        cwd=repo_root, capture_output=True, text=True, timeout=120,
    )
    assert coverage.returncode == 0, coverage.stderr
    line = coverage.stdout.strip()
    assert line.startswith("M2: ")
    assert "lecture points looked at" in line and "places:" in line
    assert " not reached " in line
    sample = subprocess.run(
        [sys.executable, "-B", str(tool), "--root", str(mini_repo), "module-demo", "--sample", "7"],
        cwd=repo_root, capture_output=True, text=True, timeout=120,
    )
    assert sample.returncode == 0, sample.stderr
    assert sample.stdout.startswith("# Second reading · module-demo · seed 7\n")
    assert "## A · Must know first" in sample.stdout
    assert "## B · Links of lecture points" in sample.stdout
    assert "## C · Meanings" in sample.stdout
    assert "## D · Other connections of this course" in sample.stdout


def test_questions_print_topics_and_numbers_and_never_his_words(
    repo_root: Path, tmp_path: Path,
) -> None:
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    secret = "MADE UP SENTENCE THAT IS NEVER PRINTED"
    now = datetime.now(UTC).isoformat()
    (state / "log.jsonl").write_text(
        json.dumps({
            "event": "question", "at": now, "chat_key": "a", "text": secret,
            "topic": "concept-alpha", "found": [],
        }) + "\n",
        encoding="utf-8",
    )
    tool = repo_root / "tools" / "link_coverage.py"
    env = {**os.environ, "LEARNINGOS_CHAT_STATE_DIR": str(state)}
    before = (state / "log.jsonl").read_bytes()
    shown = subprocess.run(
        [sys.executable, "-B", str(tool), "--root", str(repo_root), "--questions"],
        cwd=repo_root, capture_output=True, text=True, timeout=60, env=env,
    )
    assert shown.returncode == 0, shown.stderr
    assert shown.stdout.splitlines() == [
        "Question log: 1 question(s) in the last 180 days.",
        "concept-alpha: 1 without a page, 1 whose topic was not recognised in the question",
    ]
    assert secret not in shown.stdout + shown.stderr
    assert (state / "log.jsonl").read_bytes() == before
    mixed = subprocess.run(
        [sys.executable, "-B", str(tool), "--root", str(repo_root), "M2", "--questions"],
        cwd=repo_root, capture_output=True, text=True, timeout=60, env=env,
    )
    assert mixed.returncode == 2
    assert "--questions stands alone" in mixed.stderr


def test_partner_pairs_join_pages_words_and_lectures() -> None:
    """Pages count most; words and neighbouring lectures find partners no book page shows."""
    pages = {
        "gradient": {("book", 1), ("book", 2)}, "slope": {("book", 1), ("book", 2)},
        "entropy": {("book", 9)}, "surprise": set(), "heap": set(), "queue": set(),
        "island": set(),
    }
    texts = {
        "gradient": "direction of steepest ascent", "entropy": "average information of an outcome",
        "surprise": "information one outcome carries", "island": "nothing shared here",
    }
    lectures = [{1: {"heap"}, 2: {"queue"}, 9: {"gradient"}}]
    kept, _left_out, alone = link_coverage.partner_pairs(
        pages, set(), texts=texts, lectures=lectures,
    )
    assert [(a, b, books) for a, b, books, _score in kept] == [
        ("gradient", "slope", 1), ("entropy", "surprise", 0), ("heap", "queue", 0),
    ]
    assert alone == set(pages)
    course, _left_out, _alone = link_coverage.partner_pairs(
        pages, set(), texts=texts, lectures=lectures, course_topics={"queue"},
    )
    assert [(a, b) for a, b, _books, _score in course] == [("heap", "queue")]
