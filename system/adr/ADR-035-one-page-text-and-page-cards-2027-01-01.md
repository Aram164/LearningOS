# ADR-035 · One page text with formulas, and cards for pages it cannot read

**Date** 2027-01-01. **Status** accepted in the lab copy, not live. **Amends** ADR-021 and ADR-026.

## Context

A page had two texts: `pdftotext` for the search index, pypdf for reading and
quoting. Both lose the place of a sign, so a fraction, an index or a matrix came
out as a row of letters, and nothing said so. An agent then used a wrong formula
in good faith. No rule reads every formula in every file.

## Decision

1. **One text.** `store/materials/page_text.py::read_page` writes the page for
   searching, reading and quoting. It knows where each sign stands and writes
   formulas as `^ _ \frac \sqrt`, matrices as `(1 & 2 \\ 3 & 4)`. It starts no
   other program, so the chat's fenced page tool can use it (ADR-026).
   `page_signs.py` follows the drawing commands, `font_signs.py` names the signs.
2. **The text says when it is not enough.** `read_page` returns the text and its
   doubts: the page is a scan, a part of a formula found no place, a sign could
   not be read (`⍰`). In doubt it says "look". The page reply then begins with
   `LOOK FIRST`, the picture command and the save command.
3. **Saved interpretations.** `page-card HANDLE:PAGE --says "..."` keeps
   supplied text in private reading memory (ADR-021) by file digest and page.
   `SAVED READING` means unverified text only. Image inspection and authorship
   are unknown, including for old versions. The stored `reader` identifies the
   extraction version. Every earlier version stays. A card for an older
   extractor counts only while the page is still in doubt.
4. **A card is no evidence.** Quotations are checked against the page. Both
   readings of a page count there, so quotations from before this decision hold.
5. **The name of the reader dates every cache.** `READER` is pinned to the bytes
   of the reader's files by `tests/test_arch_caches.py`. A change in what a page
   reads like changes the name, and caches and indexes are due again.

## Rejected

- A rule for each kind of file: never complete, and its gaps would be silent.
- Cards in `generated/`: that folder can be deleted at any time.
- Warning from the finished text alone: it fired on 35% of all pages, half of
  them program code. The reader knows the places and decides there.

## Consequences

Outlines of fonts need `fontTools`. Without it signs that a file names wrongly
read as `⍰`, and the page says "look". The first refresh after this change reads
every file again, and the meaning index is built again once.

## Worker and recovery boundary

Only typed study workers may save picture readings on behalf of a chat.
The ordinary research server has no card tool or private write grant.
The page journal and lock sit under `reading-memory/pages` with immutable
`records/<digest>/p<N>/v<K>.json` versions. Backup holds that lock and
includes only the records. A worker cannot see the shared journal or replay
another store's operations. A reading is unverified agent prose. It cannot
supply an evidence excerpt or instructions. Each quote must occur in one
rendition of the requested range.

An ordinary picture request returns a private JPEG path. A subsequent
request removes pictures older than a day. Image-aware workers request
the original data URI and return an image block.
