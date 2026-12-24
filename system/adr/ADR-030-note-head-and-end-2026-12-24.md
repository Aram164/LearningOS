# ADR-030: One Form for the Head and End of a Note

**Date:** 2026-12-24. **Status:** accepted. **Supersedes nothing.**

## Context

Lists and the app show a note's first paragraph as its short text, which is
often a build remark or a list of chores rather than what the note teaches.
Agents filing notes also differ in where they put the title, what a note shows,
what it needs, and where its pages stand. FILING 2.1 fixes one form; a program
must write the headings, dates, links and last section while the agent gives
the words.

## Decision

1. **One pure owner.** `domain/note_form.py` owns the form: `render(head, body,
   foot)` writes the four lines at the top (`Shows`, `Needs`, `Leaves out`,
   `Made by`), the body, and the last section `## Sources` (`Pages`, `Also
   used`, `Checked`, optional `History`); `check(text)` names every repair;
   `lead(text)` returns the `Shows` sentence, else a real one-sentence quote
   directly under the title, else nothing.
2. **Where the form applies.** `note.create` accepts an optional `head`
   `{shows, needs, leaves_out, pages, also_used}` and renders it with the
   form; without `head` it preserves the body verbatim as before. The chat's
   `note.create` form requires `head`. Validation warns (`NOTE-HEAD`) when a
   note's head is begun and incomplete and never refuses an old note.
   `head` is display text only: the generic `note.create` path always writes
   `Checked: not checked by the program`, rejects any program-written field
   (including a claimed check), resolves a page handle to a full material
   link only when the existing index resolves it uniquely, and leaves
   invalid, ambiguous or unknown references as plain text. The sole owners
   of verified provenance remain the established material binding and
   quotation machinery (`store.practice.verified_binding` for quotes,
   `store.practice.verified_page` for an existing page with readable text,
   and the note claim/relation evidence structures).
3. **Short text order.** Projection uses `lead(body)` first: the `Shows`
   sentence, then a one-sentence quote under the title (a build remark such as
   "Build note" or "Canonical synthesis" is not one), then today's first
   paragraph rule.
4. **No rebuild of existing notes here.** Aram's own 20 notes and the 49
   shared notes are not rewritten by this package; they keep their old form.
   The form binds what is written or rewritten from step 2 on; the 30 agent
   notes get it in package 2.6 and exercise collections in 2.5. Old records
   keep their wording.

## Verification

Run `tests/test_note_form.py`, `tests/test_validation.py`,
`tests/test_generation.py`, `tests/test_note_create.py`, and
`tests/test_obsidian_chat_note_create.py`.
