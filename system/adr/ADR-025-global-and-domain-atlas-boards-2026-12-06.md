# ADR-025: Global and Domain Atlas boards with bounded external neighbours

Date: 2026-12-06. Status: accepted. Extends: ADR-005, ADR-006, ADR-024.

> **Amended by ADR-028 (2026-12-22):** Decision 1 (`global` initial grouping and
> `domain` board membership) is amended to adopt Topic-First Atlas Organization
> with Contextual Overlays (`S ∪ H ∪ N ∪ M` membership, explicit `topics[0]`
> resolution through `repo.topics` -> `thematic_groups` ->
> `THEMATIC_GROUP_DOMAINS` with deterministic fallback, `domain_hints`
> retained, and layout packing unchanged).

## Context

Manifest 21 introduced `atlas_boards` for `semester`, `module`, `lecture`, and
`exam` scopes, while `generated/concept-canvas.canvas` omitted concepts with
zero relations and carried no editable working copy under `boards/atlas/`. Cross-
semester and cross-domain relations also remained invisible on scoped boards.

## Decision

1. **Two new board scopes (`global`, `domain`).** Expand `atlas_boards[].kind`
   to `["global", "domain", "semester", "module", "lecture", "exam"]` in
   Manifest 22.
   - `global` (`global/atlas.canvas`) lays out all active non-deprecated
     concepts and all active relations, initially arranged in layout-only
     domain group boxes (`los-group-domain-<id>`).
   - `domain` (`domain/<id>.canvas`) provides overlapping per-domain lenses
     plus `ungrouped` when needed, derived from explicit `domain_hints`,
     linked notes' `domain_bucket`s, and module thematic mappings without
     making note folders canonical concept taxonomy.
2. **Bounded 1-hop external neighbours (`los-external-`).** On `semester`,
   `module`, and `domain` boards, cross-scope active neighbours are
   deduplicated, deterministically ranked (strict edges before semantic, then
   higher incidence, then `concept_id`), capped at 12 (`los-external-<cid>`),
   with a strictly bounded overflow card (`los-external-overflow--<scope>`)
   linking to the Global board. Catalog `concept_count` and `relation_count`
   continue to count in-scope concepts and relations only.
3. **Lossless identity transitions in UI merge.** `los-external-` joins UI
   `RESERVED_PREFIXES`, and board refresh migrates working geometry and
   user-authored edges across `los-external-<cid>` ↔ `los-concept-<cid>`.
