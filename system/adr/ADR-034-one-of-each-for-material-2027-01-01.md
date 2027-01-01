# ADR-034 · One of each for finding, reading and keeping material

**Date** 2027-01-01. **Status** accepted. **Amends** ADR-029 decisions 2 and 3.

## Context

Search, page reading and notes each grew second versions of the same thing: a
machine reply and a readable one that an agent had to know about, several
rankings, several page texts, several refresh commands. An agent that took the
default paid fifteen times the tokens and was refused on names, a second
language and pictures.

## Decision

1. **The readable reply is the answer.** An operation with a `text` renderer
   answers as text. `--json`, an option that only the machine form has
   (`--compact`, `--projection agent`, `--navigation`, `--layout`, `--page`) or
   `LOS_REPLY=json` for a whole process gives the record. The machine contracts
   themselves do not change, and a program says which form it reads.
2. **Notes and record search have the same reply.** `note-read` and `search`
   render his note and his records as text, from the same payload the machine
   form carries.
3. **Names, a second language and page pictures work without an option**,
   because they belong to the readable reply.

## Verification

`tests/test_text_replies.py`, `tests/test_cli.py`, `tests/test_procedures.py`,
`tests/test_note_sections.py`, `tools/generate_capability_schemas.py --check`
and `tools/doc_blocks.py --check`.
