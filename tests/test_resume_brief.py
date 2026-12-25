"""Focused tests for H7: "Where was I, what is new since" (domain/resume_brief.py)."""

from __future__ import annotations

import copy
import datetime as _dt
import re
from pathlib import Path

from learning_os.domain.resume_brief import (
    TopicChange,
    build_resume_brief,
    changes_from_state_diff,
    format_relative_age,
    resolve_question_topic,
)
from learning_os.domain.snapshot import Note, Repo, Unit
from learning_os.domain.state_diff import state_from_repo

_ISO_DATE_RE = re.compile(r"\b20\d{2}-\d{2}-\d{2}\b")
_CAL_DATE_RE = re.compile(
    r"\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b",
    re.IGNORECASE,
)
_FORBIDDEN_JUDGMENT_RE = re.compile(
    r"\b(?:not understood|wrong|misconception|struggling|unsure|mastery|mastered|weak|stuck on)\b",
    re.IGNORECASE,
)
_FORBIDDEN_STATS_RE = re.compile(
    r"(?:\b\d+\s+(?:times|questions|interactions)\b|%|\bstreak\b|\bscore\b)",
    re.IGNORECASE,
)


def _assert_product_rules(text: str, *, max_bytes: int = 1000) -> None:
    assert len(text.encode("utf-8")) <= max_bytes, f"exceeds {max_bytes}B: {len(text.encode('utf-8'))}"
    assert not _ISO_DATE_RE.search(text), f"ISO date leaked: {text!r}"
    assert not _CAL_DATE_RE.search(text), f"calendar date leaked: {text!r}"
    assert not _FORBIDDEN_JUDGMENT_RE.search(text), f"judgmental word leaked: {text!r}"
    assert not _FORBIDDEN_STATS_RE.search(text), f"user statistic leaked: {text!r}"


def _sample_repo(root: Path) -> Repo:
    repo = Repo(root=root)
    repo.concepts = {
        "concept-backpropagation": {
            "id": "concept-backpropagation",
            "label": "Backpropagation",
            "aliases": ["Rückwärtspropagation", "reverse-mode differentiation"],
            "description": "Reverse-mode chain rule on computation graphs.",
        },
        "concept-chain-rule": {
            "id": "concept-chain-rule",
            "label": "Chain Rule",
            "aliases": ["Kettenregel"],
            "description": "Derivative of composite functions.",
        },
        "concept-bayes-theorem": {
            "id": "concept-bayes-theorem",
            "label": "Bayes' Theorem",
            "aliases": ["Satz von Bayes"],
            "description": "Posterior from prior and likelihood.",
        },
    }
    repo.units = {
        "unit-aml-l09": Unit(
            id="unit-aml-l09",
            module_id="module-hu-aml",
            path=root / "curriculum/modules/module-hu-aml/units/unit-aml-l09/unit.yaml",
            data={
                "id": "unit-aml-l09",
                "title": "AML L09 — Neural Networks",
                "knowledge_map": {
                    "nodes": [
                        {
                            "id": "knowledge-aml-l09-backprop",
                            "title": "Backpropagation through computation graphs",
                            "concept_ids": ["concept-backpropagation"],
                        },
                        {
                            "id": "knowledge-aml-l09-vanishing",
                            "title": "Vanishing gradients",
                            "concept_ids": [],
                        },
                    ]
                },
            },
        ),
        "unit-sad-l03": Unit(
            id="unit-sad-l03",
            module_id="module-hu-sad",
            path=root / "curriculum/modules/module-hu-sad/units/unit-sad-l03/unit.yaml",
            data={
                "id": "unit-sad-l03",
                "title": "SAD L03 — Conditional Probability",
                "knowledge_map": {
                    "nodes": [
                        {
                            "id": "knowledge-sad-l03-bayes",
                            "title": "Bayes theorem and conditioning",
                            "concept_ids": ["concept-bayes-theorem"],
                        }
                    ]
                },
            },
        ),
    }
    return repo


def test_relative_age_and_clock_skew() -> None:
    today = _dt.date(2026, 12, 25)
    assert format_relative_age(_dt.date(2026, 12, 25), today) == "today"
    assert format_relative_age(_dt.date(2026, 12, 26), today) == "today"  # future clock skew
    assert format_relative_age(_dt.date(2026, 12, 24), today) == "yesterday"
    assert format_relative_age(_dt.date(2026, 12, 21), today) == "4 days ago"
    assert format_relative_age(_dt.date(2026, 11, 20), today) == "5 weeks ago"


def test_four_day_return_with_repeated_paraphrases_no_stats_no_judgment(tmp_path: Path) -> None:
    repo = _sample_repo(tmp_path)
    today = _dt.date(2026, 12, 25)
    questions = [
        {
            "at": "2026-12-21T10:00:00+00:00",
            "topic": "concept-backpropagation",
            "page": "pdf p. 14",
            "text": "Why do we traverse the graph backwards during backpropagation?",
            "found": ["concept-backpropagation"],
        },
        {
            "at": "2026-12-17T09:00:00+00:00",
            "topic": None,  # untagged German alias paraphrase!
            "text": "Wie spart Rückwärtspropagation Rechenaufwand im Vergleich zu vorwärts?",
            "found": [],
        },
        {
            "at": "2026-12-12T15:00:00+00:00",
            "topic": None,  # untagged English alias paraphrase!
            "text": "How does reverse-mode differentiation reuse upstream gradients?",
            "found": [],
        },
    ]
    res = build_resume_brief(repo, questions=questions, marks={}, today=today)
    _assert_product_rules(res.text)
    assert "4 days ago" in res.text
    assert "Backpropagation" in res.text
    assert "pdf p. 14" in res.text
    assert len(res.earlier_wordings) == 2
    assert "Came up earlier:" in res.text
    assert "Rückwärtspropagation" in res.text


def test_understood_in_between_suppresses_pre_mark_repeats_and_points_next(tmp_path: Path) -> None:
    repo = _sample_repo(tmp_path)
    today = _dt.date(2026, 12, 25)
    questions = [
        {
            "at": "2026-12-21T10:00:00+00:00",
            "topic": "concept-backpropagation",
            "page": "pdf p. 14",
            "text": "Why does the upstream gradient multiply the local Jacobian?",
            "found": ["concept-backpropagation"],
        },
        {
            "at": "2026-12-15T10:00:00+00:00",
            "topic": "concept-backpropagation",
            "text": "How does backpropagation propagate error?",
            "found": ["concept-backpropagation"],
        },
    ]
    marks = {
        "concept-backpropagation": {
            "target": "concept-backpropagation",
            "understood_on": "2026-12-23",
            "points_shown": [],
        }
    }
    res = build_resume_brief(repo, questions=questions, marks=marks, today=today)
    _assert_product_rules(res.text)
    assert res.mode == "understood_since"
    assert "Marked understood 2 days ago." in res.text
    assert "Vanishing gradients" in res.text
    assert "Came up earlier" not in res.text


def test_asked_again_after_understood_mark_surfaces_fresh_question(tmp_path: Path) -> None:
    repo = _sample_repo(tmp_path)
    today = _dt.date(2026, 12, 25)
    questions = [
        {
            "at": "2026-12-24T11:00:00+00:00",
            "topic": "concept-backpropagation",
            "text": "Wait, how does batching affect the gradient shape?",
            "found": ["concept-backpropagation"],
        },
        {
            "at": "2026-12-10T11:00:00+00:00",
            "topic": "concept-backpropagation",
            "text": "Old question before understood mark.",
            "found": ["concept-backpropagation"],
        },
    ]
    marks = {
        "concept-backpropagation": {
            "target": "concept-backpropagation",
            "understood_on": "2026-12-15",
            "points_shown": [],
        }
    }
    res = build_resume_brief(repo, questions=questions, marks=marks, today=today)
    _assert_product_rules(res.text)
    assert res.mode == "active"
    assert "yesterday" in res.text
    assert "batching" in res.text
    assert "Old question" not in res.text


def test_detour_recovery_and_h1_diff_filters_unrelated_noise(tmp_path: Path) -> None:
    before_repo = _sample_repo(tmp_path)
    before_state = state_from_repo(before_repo)

    after_repo = copy.deepcopy(before_repo)
    # Relevant explanation + connection on Backpropagation
    after_repo.notes["note-aml-backprop-worked"] = Note(
        id="note-aml-backprop-worked",
        path=tmp_path / "knowledge/notes/machine-learning/note-aml-backprop-worked.md",
        meta={
            "id": "note-aml-backprop-worked",
            "type": "note",
            "title": "Worked Backprop Graph",
            "created": "2026-12-23",
            "role": "synthesis",
            "concepts": ["concept-backpropagation"],
        },
        body="Worked example.\n",
    )
    after_repo.relations.append({
        "from": "concept-backpropagation",
        "type": "requires",
        "to": "concept-chain-rule",
        "context": "Each backward node applies the chain rule.",
        "source": "source-mml",
    })
    # Unrelated decoy explanation on Bayes' Theorem (SAD) — MUST NOT appear!
    after_repo.notes["note-sad-decoy"] = Note(
        id="note-sad-decoy",
        path=tmp_path / "knowledge/notes/math/note-sad-decoy.md",
        meta={
            "id": "note-sad-decoy",
            "type": "note",
            "title": "UNRELATED_DECOY_BAYES_NOTE",
            "created": "2026-12-23",
            "role": "synthesis",
            "concepts": ["concept-bayes-theorem"],
        },
        body="Unrelated.\n",
    )
    after_state = state_from_repo(after_repo)
    changes = changes_from_state_diff(
        before_state, after_state, after_repo, at="2026-12-23T12:00:00+00:00",
    )

    # User studied AML 4 days ago, then detoured to SAD yesterday, now reopens AML
    questions = [
        {
            "at": "2026-12-24T12:00:00+00:00",
            "topic": "concept-bayes-theorem",
            "text": "How does Bayes update priors?",
            "found": ["concept-bayes-theorem"],
        },
        {
            "at": "2026-12-21T10:00:00+00:00",
            "topic": "concept-backpropagation",
            "page": "pdf p. 14",
            "text": "Where does the chain rule enter the backward pass?",
            "found": ["concept-backpropagation"],
            "ended": "trying",
        },
    ]
    res = build_resume_brief(
        after_repo,
        questions=questions,
        marks={},
        changes_since=changes,
        today=_dt.date(2026, 12, 25),
        focus_unit="unit-aml-l09",
    )
    _assert_product_rules(res.text)
    assert "4 days ago" in res.text
    assert "You were trying it yourself." in res.text
    assert "Worked Backprop Graph" in res.text
    assert "Chain Rule" in res.text
    assert "UNRELATED_DECOY_BAYES_NOTE" not in res.text


def test_180_day_expiry_and_no_page_never_wrong_and_hard_byte_cap(tmp_path: Path) -> None:
    repo = _sample_repo(tmp_path)
    today = _dt.date(2026, 12, 25)
    # Expired question (>180 days) ignored -> empty text (no filler line)
    expired = [{"at": "2026-06-01T10:00:00+00:00", "topic": "concept-backpropagation", "text": "Ancient question"}]
    res_empty = build_resume_brief(repo, questions=expired, marks={}, today=today)
    assert res_empty.mode == "empty"
    assert res_empty.text == ""
    assert res_empty.byte_length == 0
    _assert_product_rules(res_empty.text)

    # no-page + huge multi-byte UTF-8 questions + many changes stays <= 1000 bytes
    long_q = "Warum gilt für die Rückwärtspropagation über mehrschichtige Netze " * 6
    many_changes = [
        TopicChange(
            kind="explanation",
            summary=f'new explanation "Längere Erklärung Nr. {i} für Rückwärtspropagation" (note-bp-{i})',
            targets=("concept-backpropagation",),
            unit_ids=("unit-aml-l09",),
            at="2026-12-24T10:00:00+00:00",
            ref_id=f"note-bp-{i}",
        )
        for i in range(15)
    ]
    questions = [
        {
            "at": "2026-12-23T10:00:00+00:00",
            "topic": "concept-backpropagation",
            "text": long_q,
            "ended": "no-page",
        },
        {
            "at": "2026-12-20T10:00:00+00:00",
            "topic": "concept-backpropagation",
            "text": long_q + " zweite Variante",
        },
        {
            "at": "2026-12-18T10:00:00+00:00",
            "topic": "concept-backpropagation",
            "text": long_q + " dritte Variante",
        },
    ]
    res_cap = build_resume_brief(
        repo,
        questions=questions,
        marks={},
        changes_since=many_changes,
        today=today,
        max_bytes=1000,
    )
    _assert_product_rules(res_cap.text, max_bytes=1000)
    assert res_cap.byte_length <= 1000
    assert resolve_question_topic(questions[0], repo)[0] == "concept-backpropagation"


def test_no_sibling_concept_bleed_and_primary_next_point(tmp_path: Path) -> None:
    repo = _sample_repo(tmp_path)
    # Share one lecture point between two distinct concepts, and repeat concept-backpropagation later
    repo.units["unit-aml-l09"].data["knowledge_map"]["nodes"] = [
        {
            "id": "n-intro",
            "title": "Forward pass and activation",
            "concept_ids": ["concept-backpropagation", "concept-chain-rule"],
        },
        {
            "id": "n-grad",
            "title": "Gradient descent update",
            "concept_ids": ["concept-gradient-descent"],
        },
        {
            "id": "n-recap",
            "title": "Backprop recap",
            "concept_ids": ["concept-backpropagation"],
        },
    ]
    today = _dt.date(2026, 12, 25)
    # Question on Chain Rule must NOT pull Backpropagation's earlier question or Backpropagation's note
    qs = [
        {
            "at": "2026-12-23T12:00:00+00:00",
            "topic": "concept-chain-rule",
            "text": "How does Chain Rule split nested derivatives?",
            "found": ["concept-chain-rule"],
        },
        {
            "at": "2026-12-20T10:00:00+00:00",
            "topic": "concept-backpropagation",
            "text": "SIBLING_BACKPROP_SHOULD_NOT_BLEED",
            "found": ["concept-backpropagation"],
        },
    ]
    res = build_resume_brief(
        repo,
        questions=qs,
        marks={},
        changes_since=[
            TopicChange(
                kind="explanation",
                summary='new explanation "SIBLING_NOTE_BACKPROP" (note-bp)',
                targets=("concept-backpropagation",),
                unit_ids=("unit-aml-l09",),
                at="2026-12-24T10:00:00+00:00",
                ref_id="note-bp",
            ),
        ],
        today=today,
        focus_unit="unit-aml-l09",
    )
    _assert_product_rules(res.text)
    assert "SIBLING_BACKPROP_SHOULD_NOT_BLEED" not in res.text
    assert "SIBLING_NOTE_BACKPROP" not in res.text

    # Understood on concept-backpropagation advances from primary node 0 to node 1 (not wrapping from node 2)
    res_next = build_resume_brief(
        repo,
        questions=[qs[1]],
        marks={"concept-backpropagation": {"target": "concept-backpropagation", "understood_on": "2026-12-22"}},
        today=today,
        focus_unit="unit-aml-l09",
    )
    _assert_product_rules(res_next.text)
    assert res_next.mode == "understood_since"
    assert res_next.next_step_title == "Gradient descent update"


def test_header_only_note_edit_is_ignored_and_change_priority_order(tmp_path: Path) -> None:
    before_repo = _sample_repo(tmp_path)
    before_repo.notes["note-header-only"] = Note(
        id="note-header-only",
        path=tmp_path / "knowledge/notes/machine-learning/note-header-only.md",
        meta={
            "id": "note-header-only",
            "type": "note",
            "title": "Header Only Note",
            "created": "2026-12-01",
            "role": "synthesis",
            "concepts": ["concept-backpropagation"],
        },
        body="# Header Only Note\n\nCore explanation body.\n",
    )
    before_repo.notes["note-substantive-edit"] = Note(
        id="note-substantive-edit",
        path=tmp_path / "knowledge/notes/machine-learning/note-substantive-edit.md",
        meta={
            "id": "note-substantive-edit",
            "type": "note",
            "title": "Substantive Edit Note",
            "created": "2026-12-01",
            "role": "synthesis",
            "concepts": ["concept-backpropagation"],
        },
        body="# Substantive Edit Note\n\nOriginal paragraph.\n",
    )
    before_state = state_from_repo(before_repo)

    after_repo = copy.deepcopy(before_repo)
    # 1. Header + ## Sources footer added ONLY -> must NOT appear as updated explanation
    after_repo.notes["note-header-only"].body = (
        "# Header Only Note\n\n"
        "- **Shows:** How gradients flow.\n"
        "- **Needs:** chain rule.\n"
        "- **Leaves out:** second-order methods.\n"
        "- **Made by:** the agent, 24 Dec 2026, from the pages named at the end.\n\n"
        "Core explanation body.\n\n"
        "## Sources\n\n"
        "- **Pages:** slides, pdf p. 4\n"
        "- **Also used:** nothing else\n"
        "- **Checked:** the pages exist\n"
    )
    # 2. Real substantive body edit -> appears LAST in change order
    after_repo.notes["note-substantive-edit"].body = (
        "# Substantive Edit Note\n\nOriginal paragraph.\n\nAdded worked counterexample.\n"
    )
    # 3. New explanation -> appears FIRST
    after_repo.notes["note-brand-new"] = Note(
        id="note-brand-new",
        path=tmp_path / "knowledge/notes/machine-learning/note-brand-new.md",
        meta={
            "id": "note-brand-new",
            "type": "note",
            "title": "Brand New Explanation",
            "created": "2026-12-23",
            "role": "synthesis",
            "concepts": ["concept-backpropagation"],
        },
        body="# Brand New Explanation\n\nFresh content.\n",
    )
    # 4. New connection -> appears SECOND
    after_repo.relations.append({
        "from": "concept-backpropagation",
        "type": "requires",
        "to": "concept-chain-rule",
        "context": "Uses chain rule.",
        "source": "source-mml",
    })
    # 5. Renamed topic -> appears before updated explanation
    after_repo.concepts["concept-backpropagation"]["label"] = "Backpropagation (Reverse Mode)"

    after_state = state_from_repo(after_repo)
    changes = changes_from_state_diff(
        before_state, after_state, after_repo, at="2026-12-23T12:00:00+00:00",
    )
    ref_ids = [c.ref_id for c in changes]
    assert "note-header-only" not in ref_ids
    assert "note-substantive-edit" in ref_ids

    res = build_resume_brief(
        after_repo,
        questions=[{
            "at": "2026-12-21T10:00:00+00:00",
            "topic": "concept-backpropagation",
            "text": "How does backprop work?",
            "found": ["concept-backpropagation"],
        }],
        marks={},
        changes_since=changes,
        today=_dt.date(2026, 12, 25),
    )
    kinds = [c.kind for c in res.changes_included]
    assert kinds.index("explanation") < kinds.index("connection_added")
    assert kinds.index("connection_added") < kinds.index("topic_renamed")
    assert kinds.index("topic_renamed") < kinds.index("explanation_updated")
    assert "Header Only Note" not in res.text
