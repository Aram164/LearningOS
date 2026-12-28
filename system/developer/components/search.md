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

Used by: `cli-adapter`, `learner-derivations`, `operation-handlers`.
<!-- system-map:end -->

## Invariants

- Search must preserve declared exclusions and stable record identity. Pinning: `tests/test_search_index.py`.
- Four-layer material identity (`store/materials/registry.py::resolve_material_identity`) separates document bytes, registered source ownership, typed folder collections, and authoritative work/edition equivalence (`exact-file`, manifest replacement chain, or matching `doi`/`arxiv`/`pmcid`); folder collections and matching titles fail closed. Pinning: `tests/test_work_identity.py`.
- Explicit `--explore memory` (`material-memory-explore-v1`) is study-session-only, strictly prose-free, and refuses an unreadable store or search index instead of reporting no cards. It ranks and projects one card snapshot, gates every card before the limit applies, treats scope as a filter that never changes scores, and needs absolute semantic or strong exact-term evidence; default T1 floors are unchanged. Pinning: `tests/test_memory_explore.py`.
- Lazy `--associate` (`derive/search/associative.py`) runs only after the seed confidence floor (`floor + 1.2`) over the shared single-pass `RankOutcome.pool` using destination-degree `inv_log1p` hub damping, post-mask normalization, bounded dangling-node PPR, and fresh `references.sqlite3` with graceful fallback. PageRank only proposes: a lead must also match the query and have a specific link to the seed within three hops, which `connected_via` names; sharing a source folder is not a link. Pinning: `tests/test_associative_graph.py`.
- Opt-in `--alternatives` (`derive/search/complementary.py`) selects at most two prose-free margin-suppressed candidates backed by machine-checkable structured linkage (never score-only extras, folder membership or course-wide crosswalk notes, and never rescuing abstention), quoting concept relations in their stored direction, shared across full, compact, and text views. Pinning: `tests/test_complementary_leads.py`.

`material-search` (see [materials](materials.md)) searches the text of PDF
materials only; video transcripts, notebooks and scanned pages are not
searched. `--source` and `--material` narrow that search to one registered
source or one PDF, ranking passages only inside the scope and reporting what the
scope could not cover; independent record leads are scored against the whole
indexed library first, so a scope filters them without changing scores. Both `material-search` and `research-context` accept `--mode`
for material passage retrieval. Non-lexical requests disclose the requested mode
and, when current, the semantic scope coverage and integrity described in
[materials](materials.md). The learner's own notes are searched over their full bodies with
`search QUERY --type note --content`.

## Pinning tests

- `tests/test_search_index.py`

## Binding ADRs

- `system/adr/ADR-018-operations-boundary-and-enforced-architecture-2026-10-03.md`
- `system/adr/ADR-020-derived-material-search-index-2026-11-08.md`
