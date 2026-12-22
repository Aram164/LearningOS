# ADR-028: Topic-First Atlas Organization with Contextual Overlays

**Date:** 2026-12-22. **Status:** accepted. **Supersedes nothing. Amends:**
[ADR-025](ADR-025-global-and-domain-atlas-boards-2026-12-06.md) Decision 1 only
(`global` initial grouping and `domain` board membership).

Decisions 2 and 3 of ADR-025 (bounded 1-hop `los-external-` neighbours and
lossless UI `mergeBoards()` identity transitions), along with `domain_hints`
schema/inspector preservation and the existing board packing algorithm, remain
unchanged.

## Context

Under ADR-025 as originally implemented, `concept.topics` took no part in Atlas
domain-board membership or Global initial grouping. Unhinted foundational
concepts with notes across multiple folders or unhinted notes fell into
`cross-domain` on `global/atlas.canvas` or missed domain boards where their
subject topics clearly placed them. At the same time, `domain_hints` carries
intentional contextual affinities and historical records that must remain valid
without canonical data migration or schema changes.

## Decision

Separate four non-interchangeable concerns in Atlas board projection:

1. **Canonical semantic classification (`concept.topics`).** `concept.topics`
   in `knowledge/concepts.yaml` remains the authored ordered list of subject
   topics (`topics[0]` is primary). Topics are never inferred from `domain_hints`,
   note folders, or module teaching evidence.
2. **Contextual domain-board membership (`_concept_domains`: `S ∪ H ∪ N ∪ M`).**
   Each active non-deprecated concept appears on every domain board in
   `S ∪ H ∪ N ∪ M` (and on `ungrouped` alone when that union is empty):
   - `S`: Atlas domains resolved explicitly from `concept.topics` through
     `sources/topics.yaml` -> `curriculum/thematic-groups.yaml` ->
     `THEMATIC_GROUP_DOMAINS` (using one shared deterministic resolver; raw
     topic IDs are never read as domain slugs, and unmapped or unknown groups
     contribute no domain).
   - `H`: optional contextual `domain_hints` (retained in
     `system/schema/concepts.schema.json` and UI inspectors with zero canonical
     migration).
   - `N`: `domain_bucket` values of notes linking the concept.
   - `M`: Atlas domains of modules teaching the concept.
3. **Global initial grouping (`_global_layout_domain`) & catalog completeness.**
   On `global/atlas.canvas`, a concept's initial group box is the single Atlas
   domain resolved from `topics[0]` through `repo.topics` ->
   `repo.thematic_groups` -> `THEMATIC_GROUP_DOMAINS`. When `topics` is absent
   or empty, or when `topics[0]` does not resolve to a single mapped Atlas
   domain, placement falls back deterministically to the existing precedence
   (`domain_hints` -> single note bucket -> single module domain ->
   `cross-domain` when multiple -> `ungrouped`) without dropping any concept.
   Every live concept keeps exactly one card on the Global board.
   `build_domain_catalog` includes resolved topic-derived domains alongside
   note buckets, shelves, and active concept hints across all catalog call sites.
4. **Human-owned working Canvas geometry & deferred packing.** Working canvases
   under `boards/atlas/` stay human-owned: `mergeBoards()` preserves customized
   cards verbatim while disclosing layout overlap conflicts when untouched
   cards reflow. `_wrapped_layer_columns` and the 2-column flowing group packer
   remain unchanged.

## Verification

Verify normative corpus checks (`tools/doc_blocks.py --check`,
`tools/system_map.py --check`, `tests/test_normative_corpus.py`), board
projection and merge regressions (`tests/test_atlas_boards.py`, UI
`tests/test-atlas-boards.js`), updated topic-revision noninterference witness
assertions (`tests/test_concept_topics_revise.py`), and untouched stored format
compatibility (`tests/test_format_fixtures.py`).
