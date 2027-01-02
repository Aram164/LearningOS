"""The note form renders, checks, leads lists and warns only on a begun head."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from gateway_helpers import approved_v2_cli, file_sha256

from learning_os.derive.projection.projection.records_knowledge import project_notes
from learning_os.derive.validation import validate
from learning_os.domain import note_form, note_math
from learning_os.store.loader import load_repo
from learning_os.store.materials.record_sections import extract_note_pieces

ROOT = Path(__file__).resolve().parents[1]

EXAMPLE = """\
# Why two paths add

- **Shows:** why the gradient at a node is the sum over all paths that lead from it to the loss.
- **Needs:** the chain rule for one variable.
- **Leaves out:** the proof for several variables.
- **Made by:** the agent, 24 Dec 2026, from the pages named at the end.

A small change of the node changes the loss along every path at once. Each path passes the change on, multiplied by its local derivatives. The effects are small, so they simply add.

In the graph on p. 475 the node x4 reaches the result over x5 and over x7. One summand per arrow, nothing else.

## Sources

- **Pages:** Murphy, Probabilistic Machine Learning, pml1.pdf, [pdf p. 475](obsidian://learningos-material?sha256=89749245bc8065d7575f990815c621a091de3facca1585168fc0369542742dcf&page=475)
- **Also used:** SaD lecture 15, pdf pp. 110–111; Labs/Schreyer, pdf pp. 459–460
- **Checked:** the pages exist and have text, 24 Dec 2026, file version 89749245bc80, words "we can compute this using the dag in"
"""

TWELVE_WITHOUT_TOP_TITLE = (
    "note-aml-l08-exercise-bank",
    "note-aml-l08-feedforward-networks",
    "note-aml-l08-mock-exam",
    "note-aml-l09-backpropagation",
    "note-aml-l09-exercise-bank",
    "note-aml-l09-mock-exam",
    "note-aml-l10-cnn",
    "note-aml-l10-exercise-bank",
    "note-aml-l10-mock-exam",
    "note-aml-l11-exercise-bank",
    "note-aml-l11-mock-exam",
    "note-aml-l11-transformers",
)


def test_example_renders_byte_for_byte_like_the_prototype():
    rendered = note_form.render(
        {
            "title": "Why two paths add",
            "shows": "why the gradient at a node is the sum over all paths that lead from it to the loss.",
            "needs": "the chain rule for one variable.",
            "leaves_out": "the proof for several variables.",
            "by": "the agent",
            "date": "2026-12-24",
        },
        (
            "A small change of the node changes the loss along every path at once. Each path passes "
            "the change on, multiplied by its local derivatives. The effects are small, so they simply add.\n\n"
            "In the graph on p. 475 the node x4 reaches the result over x5 and over x7. "
            "One summand per arrow, nothing else."
        ),
        {
            "source": "Murphy, Probabilistic Machine Learning",
            "file": "pml1.pdf",
            "pages": [475],
            "sha": "89749245bc8065d7575f990815c621a091de3facca1585168fc0369542742dcf",
            "also": ["SaD lecture 15, pdf pp. 110–111", "Labs/Schreyer, pdf pp. 459–460"],
            "words": "we can compute this using the dag in",
        },
    )
    assert rendered == EXAMPLE
    assert note_form.check(rendered) == []
    assert note_form.lead(rendered) == (
        "why the gradient at a node is the sum over all paths that lead from it to the loss."
    )
    assert note_form.check(rendered.replace("- **Needs:** the chain rule for one variable.\n", ""))
    assert note_form.day("2026-12-24") == "24 Dec 2026"


def test_head_warning_only_when_a_head_is_begun(mini_repo):
    note = mini_repo / "knowledge/notes/mathematics/note-demo.md"
    assert not [issue for issue in validate(load_repo(mini_repo)) if issue.code == "NOTE-HEAD"]

    original = note.read_text(encoding="utf-8")
    front, _ = original.split("\n---\n\n", 1)
    incomplete = (
        "# Demo note\n\n"
        "- **Shows:** what expectation is.\n"
        "- **Leaves out:** nothing important.\n"
        "- **Made by:** the agent, 24 Dec 2026, from the pages named at the end.\n\n"
        "Body prose.\n"
    )
    note.write_text(front + "\n---\n\n" + incomplete, encoding="utf-8")
    issues = [issue for issue in validate(load_repo(mini_repo)) if issue.code == "NOTE-HEAD"]
    assert len(issues) == 1
    assert "Needs" in issues[0].message


def test_note_create_with_head_renders_the_form(mini_repo):
    path = "knowledge/notes/mathematics/note-head-create.md"
    body_file = mini_repo / "body-head.md"
    body_file.write_text("A small change passes along every path.\n", encoding="utf-8")
    record = {
        "id": "note-head-create",
        "title": "Why paths add",
        "path": path,
        "head": {
            "shows": "why the gradient is a sum over paths.",
            "needs": "the chain rule.",
            "leaves_out": "the full proof.",
            "pages": ["0123456789ab:4"],
            "also_used": [],
        },
    }
    result = approved_v2_cli(
        mini_repo, "note-create",
        "--note", json.dumps(record),
        "--body-file", str(body_file),
        "--body-file-sha256", file_sha256(body_file),
        artifact_ids=["note-head-create"], idempotency_key="note-head-create",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    text = (mini_repo / path).read_text(encoding="utf-8")
    assert "- **Shows:** why the gradient is a sum over paths." in text
    assert "- **Needs:** the chain rule." in text
    assert "- **Leaves out:** the full proof." in text
    assert "## Sources" in text
    assert "A small change passes along every path." in text
    # An unknown handle stays plain display text and never claims verification.
    assert "- **Checked:** not checked by the program" in text
    assert "obsidian://learningos-material" not in text
    assert "0123456789ab:4" in text
    assert "material_analysis" not in text


def test_head_links_use_the_ui_resolver_shape_and_refuse_unknown_or_ambiguous_handles(
    mini_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from learning_os.app.handlers import notes as notes_handler

    sha = "89749245bc8065d7575f990815c621a091de3facca1585168fc0369542742dcf"
    calls: list[str] = []

    def resolve(root: Path, prefix: str):
        calls.append(prefix)
        if prefix == "89749245bc80":
            return sha, "source-murphy/pml1.pdf", 20
        return None

    monkeypatch.setattr(
        "learning_os.store.materials.search_index.resolve_doc_prefix", resolve,
    )
    rendered = notes_handler._render_head_body(
        {"title": "Why paths add", "created": "2026-12-24"},
        {
            "shows": "why paths add.", "needs": "the chain rule.",
            "leaves_out": "the proof.", "pages": ["89749245bc80:4-5", "ffffffffffff:1"],
            "also_used": ["89749245bc80:21"],
        },
        "Body.",
        mini_repo,
    )
    assert (
        "[pdf pp. 4–5](obsidian://learningos-material"
        f"?sha256={sha}&page=4)"
    ) in rendered
    # Out-of-range page and unknown prefix stay plain, never misleading links.
    assert "[pdf p. 21]" not in rendered
    assert "89749245bc80:21" in rendered
    assert "ffffffffffff:1" in rendered
    assert "- **Checked:** not checked by the program" in rendered
    assert calls == ["89749245bc80", "ffffffffffff", "89749245bc80"]


def test_note_create_head_refuses_a_claimed_check_field(mini_repo):
    path = "knowledge/notes/mathematics/note-head-checked.md"
    body_file = mini_repo / "body-head-checked.md"
    body_file.write_text("Body.\n", encoding="utf-8")
    record = {
        "id": "note-head-checked",
        "title": "Why paths add",
        "path": path,
        "head": {
            "shows": "why paths add.", "needs": "the chain rule.",
            "leaves_out": "the proof.", "pages": ["0123456789ab:4"],
            "also_used": [], "checked": "pages exist and have text",
        },
    }
    result = approved_v2_cli(
        mini_repo, "note-create", "--note", json.dumps(record),
        "--body-file", str(body_file),
        "--body-file-sha256", file_sha256(body_file),
        artifact_ids=["note-head-checked"], idempotency_key="note-head-checked",
    )
    assert result.returncode != 0
    assert "checked" in result.stdout + result.stderr
    assert "Additional properties are not allowed" in result.stdout + result.stderr
    assert not (mini_repo / path).exists()


@pytest.mark.full_repo
def test_twelve_agent_notes_without_a_top_title_have_a_short_text(real_repo):
    projected = {row["id"]: row for row in project_notes(real_repo)}
    for note_id in TWELVE_WITHOUT_TOP_TITLE:
        assert projected[note_id]["summary"].strip(), note_id


def test_note_math_checks_delimiters_and_plain_formulas_without_false_positives():
    body = "\n".join([
        "# Variance and CDF",
        "",
        "Inline math $P(X \\le x) = F(x)$ and display:",
        "$$\\sigma^2 = \\mathbb{E}[(X - \\mu)^2]$$",
        "",
        "Code `x_i ≤ y_i` and fenced blocks stay untouched:",
        "```python",
        "assert x <= y  # α + β",
        "```",
        "Links [pdf p. 4](obsidian://learningos-material?sha256=abcdef0123456789&page=4) and prose step -> next -> done stay untouched.",
        "",
        r"Wrong delimiter \(x^2 + y^2\) here.",
        r"Wrong block \[a + b = c\] here.",
        "Plain Unicode formula P(X ≤ x) = F(x) here.",
        "Single symbol σ² stays allowed, while σ² ≥ 0 is caught.",
        "Root expression √(x² + y²) is caught too.",
    ])
    issues = note_math.check_note_math(body)
    assert [(i.line_no, i.kind) for i in issues] == [
        (12, "delimiter"),
        (13, "delimiter"),
        (14, "plain"),
        (15, "plain"),
        (16, "plain"),
    ]
    assert issues[0].corrected == "Wrong delimiter $x^2 + y^2$ here."
    assert issues[1].corrected == "Wrong block $$a + b = c$$ here."
    assert issues[2].corrected == r"Plain Unicode formula $P(X \le x) = F(x)$ here."
    assert issues[3].corrected == r"Single symbol σ² stays allowed, while $\sigma ^{2} \ge 0$ is caught."
    assert issues[4].corrected == r"Root expression $\sqrt{x^{2} + y^{2}}$ is caught too."
    refusal = note_math.format_math_refusal(issues)
    assert "line 12:" in refusal
    assert "$x^2 + y^2$" in refusal
    assert "and 2 more line(s)" in refusal


def test_note_math_convert_proves_roundtrip_and_leaves_unprovable_alone():
    source = (
        "CDF: P(X ≤ x) = F(x), root √(x² + y²), and backtick `Var(X) = E[X²] - E[X]²`.\n"
        "Code `foo_bar()` and `a/b.py` stay code.\n"
    )
    res = note_math.convert_note_math(source)
    assert res.converted == 3
    assert res.left_alone == 0
    assert r"$P(X \le x) = F(x)$" in res.text
    assert r"$\sqrt{x^{2} + y^{2}}$" in res.text
    assert r"$\operatorname{Var}(X) = E[X^{2}] - E[X]^{2}$" in res.text
    assert "`foo_bar()`" in res.text
    assert "`a/b.py`" in res.text
    # Round-trip proof refuses unconvertible symbols rather than silently altering them.
    assert note_math.convert_formula("x ⊕ y") is None


def test_join_broken_sentences_and_link_page_mentions():
    wrapped = (
        "# Title\n\n"
        "- **Shows:** why this line stays separate even if it is longer than fifty-five characters\n"
        "Next paragraph starts here and is definitely longer than fifty-five characters\n"
        "and continues on the next line.\n\n"
        "$$\n"
        "a + b = c\n"
        "$$\n\n"
        "See 89749245bc80:4-5 and 89749245bc80:99 and `89749245bc80:4`.\n"
    )
    joined, n_joined = note_math.join_broken_sentences(wrapped)
    assert n_joined == 1
    assert "fifty-five characters and continues on the next line." in joined
    assert "- **Shows:** why this line stays separate" in joined
    assert "$$\na + b = c\n$$" in joined

    sha = "89749245bc8065d7575f990815c621a091de3facca1585168fc0369542742dcf"
    linked, n_linked = note_math.link_page_mentions(
        joined,
        resolve_handle=lambda prefix, last: (sha, 20) if prefix == "89749245bc80" else None,
    )
    assert n_linked == 1
    assert f"[pdf pp. 4–5](obsidian://learningos-material?sha256={sha}&page=4)" in linked
    assert "89749245bc80:99" in linked
    assert "`89749245bc80:4`" in linked


def test_note_create_and_revise_enforce_latex_math_but_preserve_user_notes(mini_repo):
    # 1. note-create refuses plain Unicode math and \( \) with exact corrected line.
    bad_body = mini_repo / "bad-math.md"
    bad_body.write_text("The bound is P(X ≤ x) = F(x).\n", encoding="utf-8")
    path = "knowledge/notes/mathematics/note-math-check.md"
    record = {"id": "note-math-check", "title": "Math check", "path": path}
    refused = approved_v2_cli(
        mini_repo, "note-create",
        "--note", json.dumps(record),
        "--body-file", str(bad_body),
        "--body-file-sha256", file_sha256(bad_body),
        artifact_ids=["note-math-check"], idempotency_key="note-math-refused",
    )
    assert refused.returncode != 0
    msg = json.loads(refused.stdout)["error"]["message"]
    assert "$P(X \\le x) = F(x)$" in msg
    assert not (mini_repo / path).exists()

    # 2. note-create accepts properly formatted $...$ LaTeX.
    good_body = mini_repo / "good-math.md"
    good_body.write_text("The bound is $P(X \\le x) = F(x)$.\n", encoding="utf-8")
    created = approved_v2_cli(
        mini_repo, "note-create",
        "--note", json.dumps(record),
        "--body-file", str(good_body),
        "--body-file-sha256", file_sha256(good_body),
        artifact_ids=["note-math-check"], idempotency_key="note-math-ok",
    )
    assert created.returncode == 0, created.stdout + created.stderr

    # 3. note-revise refuses agent/operator body change with \( \).
    note_file = mini_repo / path
    current_text = note_file.read_text(encoding="utf-8")
    bad_rev = mini_repo / "bad-rev.md"
    bad_rev.write_text(current_text.replace("$P(X \\le x) = F(x)$", r"\(P(X \le x)\)"), encoding="utf-8")
    rev_refused = approved_v2_cli(
        mini_repo, "note-revise", "note-math-check",
        "--file", str(bad_rev),
        "--file-sha256", file_sha256(bad_rev),
        "--approve",
        artifact_ids=["note-math-check"], idempotency_key="note-math-rev-bad",
    )
    assert rev_refused.returncode != 0
    assert "$P(X \\le x)$" in json.loads(rev_refused.stdout)["error"]["message"]

    # 4. note-revise preserves user-authored notes untouched.
    user_rev = mini_repo / "user-rev.md"
    user_rev.write_text(
        current_text.replace("authorship: operator-drafted", "authorship: user").replace(
            "$P(X \\le x) = F(x)$", "P(X ≤ x) = F(x)"
        ),
        encoding="utf-8",
    )
    rev_user = approved_v2_cli(
        mini_repo, "note-revise", "note-math-check",
        "--file", str(user_rev),
        "--file-sha256", file_sha256(user_rev),
        "--approve",
        artifact_ids=["note-math-check"], idempotency_key="note-math-rev-user",
    )
    assert rev_user.returncode == 0, rev_user.stdout + rev_user.stderr


def test_record_sections_skips_table_of_contents_heading():
    body = (
        "## Table of Contents\n"
        "- Section one\n\n"
        "## Real Section\n"
        "Meaningful content about variance.\n"
    )
    pieces = extract_note_pieces(body)
    assert [heading for heading, _text in pieces] == ["Real Section"]
