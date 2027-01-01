# search

## Purpose

Build bounded searchable views over already-loaded knowledge; full-text PDF material page search lives in `materials`.

## Owned paths

- `tools/learning_os/derive/search/*`

## Entry points

- `tools/learning_os/derive/search/index.py::build_postings`

## Depends on and used by

<!-- system-map:begin name=edges -->
Depends on: `derived-store`, `domain`, `learner-derivations`, `loading`, `materials`, `transactions`.

Used by: `cli-adapter`, `learner-derivations`, `operation-handlers`.
<!-- system-map:end -->

## Invariants

- Memory and page search share live digest and alias resolution. One unlocked, validated card snapshot supplies ranking, claim links and page attachments. No private prose is cached by the batch. Pinning: `tests/test_memory_explore.py`.
- Score each complete approved dossier once in the library. A unit or source scope can return it only when the owner, sources and every evidence digest fit. No excerpt or optional candidate from a partial dossier is eligible. A common textbook needs an independent concept link, and claims need matching verified anchors or an explicit current note pin. Pinning: `tests/test_retrieval_lifecycle.py`.
- `--hypotheses` adds one to four questions. Validate the entire list first. Each 1-based item carries its own result or error. Shared pages annotate item numbers without removing hits. A batch owns one observation, corpus and vector preparation. Query scores never mutate another response. Require identical ordered IDs with absolute score tolerance 0.0001 for float32 padding and reduction differences. Pinning: `tests/test_memory_explore.py`.

- Search must preserve declared exclusions and stable record identity. Content search stages rebuilt segments and postings until the final snapshot check, then publishes blobs before a single index replacement. Shared-lock queries skip global orphan collection. Cache failure falls back to exhaustive verification of the admitted note bytes. Pinning: `tests/test_search_index.py`.
- Four-layer material identity (`store/materials/registry.py::resolve_material_identity`) separates document bytes, registered source ownership, typed folder collections, and authoritative work/edition equivalence (`exact-file`, manifest replacement chain, or matching `doi`/`arxiv`/`pmcid`); folder collections and matching titles fail closed. Pinning: `tests/test_work_identity.py`.
- Explicit `--explore memory` (`material-memory-explore-v1`) is study-session-only, strictly prose-free, and refuses an unreadable store or search index instead of reporting no cards. It ranks and projects one card snapshot, gates every card before the limit applies, treats scope as a filter that never changes scores, and needs absolute semantic or strong exact-term evidence; default T1 floors are unchanged. Pinning: `tests/test_memory_explore.py`.
- Lazy `--associate` (`derive/search/associative.py`) runs only after the seed confidence floor (`floor + 1.2`) over the shared single-pass `RankOutcome.pool` using destination-degree `inv_log1p` hub damping, post-mask normalization, bounded dangling-node PPR, and fresh `references.sqlite3` with graceful fallback. PageRank only proposes: a lead must also match the query and have a specific link to the seed within three hops, which `connected_via` names; sharing a source folder is not a link. Pinning: `tests/test_associative_graph.py`.
- Opt-in `--alternatives` (`derive/search/complementary.py`) selects at most two prose-free margin-suppressed candidates backed by machine-checkable structured linkage (never score-only extras, folder membership or course-wide crosswalk notes, and never rescuing abstention), quoting concept relations in their stored direction, shared across full, compact, and text views. Pinning: `tests/test_complementary_leads.py`.

`material-search` (see [materials](materials.md)) searches the text of PDF
materials only; video transcripts, notebooks and scanned pages are not
searched. `--source` and `--material` narrow that search to one registered
source or one PDF, ranking passages only inside the scope and reporting what the
scope could not cover; independent record leads are scored against the whole
indexed library first, so a scope filters them without changing scores. Both `material-search` and `research-context` go by words and by
meaning; `--mode` is for tests and comparisons. Non-lexical requests disclose the requested mode
and, when current, the semantic scope coverage and integrity described in
[materials](materials.md). The learner's own notes are searched over their full bodies with
`search QUERY --type note --content`: every word has to stand in the note, and the readable
reply puts the best fitting note first and names its best section.

## Pinning tests

- `tests/test_search_index.py`

## Binding ADRs

- `system/adr/ADR-018-operations-boundary-and-enforced-architecture-2026-10-03.md`
- `system/adr/ADR-020-derived-material-search-index-2026-11-08.md`
