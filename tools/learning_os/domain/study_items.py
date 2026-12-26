"""One owner for the study item contract (STEP-3; independent review #15).

The provider form, the Core payload/allowlists and the handler input limits all
read this module.  ``note_form.LIMIT`` remains the owner of the note head
limits; this module only maps them onto study item fields.
"""

from __future__ import annotations

from learning_os.domain import note_form

ITEM_TYPES = ("explanation", "connection", "guess", "exercise")
MAX_ITEMS = 8

EXPLANATION_KINDS = frozenset({
    "derivation", "implementation", "intuition", "course-aligned",
    "orientation", "advanced-reference",
})
LOOSE_RELATION_KINDS = frozenset({
    "generalizes", "derives", "contrasts-with", "motivates",
    "applies-in", "builds-on",
})
EXERCISE_ORIGINS = frozenset({"aram", "agent", "official", "other"})

ITEM_FIELDS: dict[str, frozenset[str]] = {
    "explanation": frozenset({
        "type", "about", "also", "kind", "title", "shows", "needs",
        "leaves_out", "text", "other_language", "compared", "pages", "also_used",
    }),
    "connection": frozenset({
        "type", "from", "kind", "to", "reason", "page", "quote",
    }),
    "guess": frozenset({"type", "from", "kind", "to", "reason"}),
    "exercise": frozenset({
        "type", "about", "task", "solution", "solution_by", "origin",
        "place", "number",
    }),
}

#: Why two places do not say the same. Both stay, with the reason; no program settles it.
DISAGREEMENTS = ("other condition", "other convention", "mistake in a source", "outdated")
#: What an explanation is to something he already has. "same" is no verdict: it saves nothing.
VERDICTS = ("adds", *DISAGREEMENTS, "unrelated")

PROGRAM_WRITTEN_FIELDS = frozenset({
    "id", "created", "reviewed", "role", "state", "authorship",
    "transcription", "semantic_review", "concepts", "sources", "attachments",
    "contexts", "evidence", "supersedes", "atlas_question",
    "material_analysis", "claims", "claim_refs", "path", "file", "file_name",
    "links", "headings", "made_by", "sources_section", "source",
    "file_sha256", "recorded_source_digest", "inspected_range",
    "frozen_input_sha256", "frozen_input_bytes", "anchors", "run",
    "study_action",
})

LIMITS: dict[str, int] = {
    "title": 60,
    "shows": note_form.LIMIT["Shows"],
    "needs": note_form.LIMIT["Needs"],
    "leaves_out": note_form.LIMIT["Leaves out"],
    "text": 1500,
    "other_language": 400,
    "why": 160,
    "reason": 120,
}

#: The public form description the provider reads.  Kept beside the field
#: table so a new field has to be reflected in the provider-facing text too.
SAVE_FORM_DESCRIPTION = (
    'Look first: search "WHAT IT SHOWS, in German and in English" --type note '
    "--content; its closest shows the five passages he has that come nearest. "
    "If one says the same, save nothing and name it. Save beside it only what "
    "it lacks. compared says how yours stands to them, one row for each that "
    "speaks of the same thing and always at least one: {with: note ID or "
    "FILE:PAGE, says: adds, other condition, other convention, mistake in a "
    "source, outdated or unrelated, why: one sentence, a must when they "
    "disagree}. Both stay, the reason is shown to him. other_language: the "
    "claim once more in German or English, one or two sentences, only to find "
    "what he has. "
    "1 to 8 items: explanation {type, about, also, kind, title, "
    "shows, needs, leaves_out, text, other_language, compared, pages, "
    "also_used}; connection {type, "
    "from, kind, to, reason, page, quote}; guess {type, from, kind, to, "
    "reason} only on his explicit note/save word; exercise {type, about, "
    "task, solution, solution_by, origin, place, number}; origin aram or "
    "solution_by aram also only on his explicit note/save word. Own words; "
    "pages of one file and one continuous range; explanation kind one of "
    "derivation, implementation, intuition, course-aligned, orientation, "
    "advanced-reference; connection kind one of generalizes, derives, "
    "contrasts-with, motivates, applies-in, builds-on (loose only, never "
    "requires); max lengths (chars): title 60, shows 200, needs 120, "
    "leaves_out 160, text 1500, other_language 400, why 160, reason 120, "
    "quote 240 (at least 3 verbatim words from the page). Do not "
    "write fields the program writes (id, created, links, run, ...). One "
    "wrong item keeps nothing."
)
