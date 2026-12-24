# ADR-032: Only `requires` means "must know first"

**Date:** 2026-12-24. **Status:** accepted. **Supersedes nothing. Amends:**
ADR-016 decision 4 (and the strict-layer wording of decision 2). Decisions
1, 3, 5–10 of ADR-016 remain in force.

## Context

ADR-016 treated `requires` and `builds-on` as one strict prerequisite layer
and made any cycle among them a validation error (`REL-PREREQ-CYCLE`). Step 2
re-read all 130 concept connections: `builds-on` was used loosely for old rows
and includes links where neither topic needs the other first, while the
corrected data uses `requires` only for a hard prerequisite. `derives` was
described in the vocabulary as "from is derived from to", the opposite of the
data and the app ("from yields to"). Keeping `builds-on` in the strict layer
would make "first needed" list things Aram does not need first and would refuse
a harmless `builds-on` cycle as an order error.

## Decision

1. **`PREREQUISITE_RELATIONS = ("requires",)`.** Only `requires` defines study
   order and "must know first". `builds-on` remains a valid authored relation
   kind for old rows and renders as a semantic relation; it is not a strict
   prerequisite and may cycle.
2. **`RELATION_SEMANTICS["derives"]` reads "from yields to".** The app's
   phrase is `yields`, matching the data direction. `check-gateway-parity.mjs`
   compares both relation kinds and the must-know list with Core's
   `domain/vocabulary.py`.
3. **Cycle validation covers `requires` only.** `REL-PREREQ-CYCLE` rejects any
   cycle among active `requires` edges; a `builds-on` cycle is not a
   prerequisite error. Other semantic kinds were already free to cycle.
4. **Lecture-map sequencing keeps its own list.** Unit knowledge maps carry
   `builds_on` lines typed `builds-on` in the board projection; they keep a
   separate layout list so their lines, labels and depth columns survive.
5. **The four answer lines use German first names** once Step 2's topic names
   are in place (REPLIES 9.2 without `--labels`).

## Consequences

- The Atlas strict layer, concept canvas arrows, dependency report and
  Mermaid concept map show only `requires` as strict prerequisites.
- `builds-on` rows remain readable, render with the semantic layer and raise
  no cycle error; lecture knowledge-map `builds_on` lines still lay out as
  lecture-map sequencing.
- ADR-016 decision 4's "among `requires` / `builds-on`" becomes "among
  `requires`"; the rest of ADR-016 stands.

## Verification

`tests/test_atlas_boards.py::test_prerequisite_types_literal_and_directional_retracted_oracle`,
`tests/test_contract_differential.py`, `tests/test_validation.py` cycle
witnesses, `tests/test_concept_graph.py`, `tests/test_cli.py`, and the app's
`tests/test-atlas-graph.js`, `tests/test-atlas-boards.js`,
`tests/test-manifest-store-indexes.js`, `tests/dashboard/navigation-review-atlas.js`,
plus `npm run check:code` (including the vocabulary parity comparison).
