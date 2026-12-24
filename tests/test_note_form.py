"""The note form renders, checks, leads lists and warns only on a begun head."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from gateway_helpers import approved_v2_cli, file_sha256

from learning_os.derive.projection.projection.records_knowledge import project_notes
from learning_os.derive.validation import validate
from learning_os.domain import note_form
from learning_os.store.loader import load_repo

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
