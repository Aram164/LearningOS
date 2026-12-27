# search

## Purpose

Build bounded searchable views over already-loaded knowledge; full-text PDF material page search lives in `materials`.

## Owned paths

- `tools/learning_os/derive/search/*`

## Entry points

- `tools/learning_os/derive/search/index.py::build_postings`

## Depends on and used by

<!-- system-map:begin name=edges -->
Depends on: `derived-store`, `domain`, `learner-derivations`, `materials`.

Used by: `cli-adapter`, `operation-handlers`.
<!-- system-map:end -->

## Invariants

- Search must preserve declared exclusions and stable record identity. Pinning: `tests/test_search_index.py`.

`material-search` (see [materials](materials.md)) searches the text of PDF
materials only; video transcripts, notebooks and scanned pages are not
searched. `--source` and `--material` narrow that search to one registered
source or one PDF, ranking only inside the scope and reporting what the scope
could not cover. Both `material-search` and `research-context` accept `--mode`
for material passage retrieval. Non-lexical requests disclose the requested mode
and, when current, the semantic scope coverage and integrity described in
[materials](materials.md). The learner's own notes are searched over their full bodies with
`search QUERY --type note --content`.

## Pinning tests

- `tests/test_search_index.py`

## Binding ADRs

- `system/adr/ADR-018-operations-boundary-and-enforced-architecture-2026-10-03.md`
- `system/adr/ADR-020-derived-material-search-index-2026-11-08.md`
