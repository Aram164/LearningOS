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
4. **One query, one score, one order for found pages.** One full-text query asks
   for the phrase, the concept's other registered names, all words together and any
   word. A page scores its share of the best BM25 the question could get, so a
   score means the same for every question, phrasing and language. By default 30%
   of it is the page's place among the 50 pages closest in meaning. With `--also`
   a page counts with the phrasing that fits it best. Without the model or a
   current meaning index the words decide alone, and the reply says why.
5. **One order rule** (`record_sections.arrange`): every document has its best
   three places in front before one gets a fourth, printed lists come after the
   pages they point to unless the question asks for one, a page that repeats
   another one comes last. Nothing is left out, so a continued answer is complete.
   With `--lecture` at most three of his own slides stand in front, and only
   slides that hold every word of the question, in any form.
6. **The reply states facts about the question, never a verdict**: words that
   stand on no page, and what the best page holds and lacks when that is less
   than 60% of the question.

## Why this ranking

Before, a phrase, all words and any word were three queries with three scales,
each language had its own list, meaning was opt-in, and the readable and the
machine form had their own rules for lists. Measured on 1,160 index terms of 27
books and 57 questions with known pages, half of the set, tuned on this half only
(right page among the first five, before → now): terms 56.1 → 61.0%, one language
with whole sentences 8.8 → 19.3%, two languages with keywords 50.9 → 63.2%.
Printed lists among the first five fell from 16.1 to 0.3% of the terms, and 11
real requests for a list all still get one.

Tried and left out, because they brought nothing: reciprocal rank fusion, a
second weight for each part of the query, word forms in the ranking, a bonus for
his own courses, a fixed cosine scale for the meaning model. The share of the
meaning is flat between 30 and 50%; 30% keeps exact terms safest.

## Verification

`tests/test_material_search.py`, `tests/test_retrieval_foundation.py`,
`tests/test_semantic_index.py`, `tests/test_retrieval_completeness.py`.

`tests/test_text_replies.py`, `tests/test_cli.py`, `tests/test_procedures.py`,
`tests/test_note_sections.py`, `tools/generate_capability_schemas.py --check`
and `tools/doc_blocks.py --check`.
