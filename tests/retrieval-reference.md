# Retrieval reference conformance

The governing files are in the workspace at
`outputs/2026-12-27-everyday-efficiency-execution/retrieval-design-20261228/`.
Read Domain, Algebra, Invariants, Dependency Model, and Refinement in that
order. The files below apply those laws to finite synthetic inputs.

- `retrieval_reference.py` derives library, scope, approved obligations,
  population, ordering and answer fields from explicit relations. It imports
  only the standard library.
- `test_retrieval_reference.py` checks the rules against fixed expectations and
  short transitions. The mandatory trace checks every prefix with prepared
  state, a newly opened empty cache, and cache-off. Separate subprocesses
  exercise fresh process state and different hash seeds.
- `test_retrieval_candidate_defects.py` drives the unchanged Core. The
  adapter passes facts to the oracle and compares Core's results. It deals
  with semantic corrections. An ordinary run expects the named divergences
  to fail. The strict markers accept only the two diagnosed defect shapes.
  Run this file with `--runxfail` for failing-before evidence and remove each
  marker when its Phase 1 fix passes.

## Law coverage

| Governing clause | Checks |
| --- | --- |
| Domain D1, Algebra L1–L2 | `test_d1_current_path_precedence_and_page_projection` covers read precedence, source/material path intersection, empty scope, deleted alias, and replacement at the old path. It checks full digest, bibliography, handle and route shape. The D1 candidate probe checks a warm rename through index build and the lexical search handler. |
| Domain D2, Algebra L3 | `test_d2_membership_scope_availability_and_freshness_have_different_effects` checks typed single and aggregate tokens, ordered occurrences, comparison-only evidence, absence bounds, analysis references, non-deep basis and all-basis freshness. Scope-only loss filters results after scoring. Library loss excludes the dossier from the population. The two D2 probes hold freshness fixed at the ranker boundary and compare full, scope-only and reduced-library cases. |
| Algebra L1, L3–L4 | `test_bounded_material_visibility_and_auth_pairs` covers 32 combinations of path, alias, index membership and grant. The public-population and channel tests compare common raw scores and statistics, isolate private influence, preserve an independent semantic hit, pin ties and gate all eligible memory cards before limiting. |
| Algebra L2, L5–L6 | Branch tests compare lookup and discovery pages, trace selected work, refuse incompatible lookup requests before work, and distinguish intentionally omitted, inapplicable, unavailable, degraded and completed branches. Optional work uses accepted leads in the fixture. The continuation test binds intent, query, physical scope and generation and rechecks authorization. |
| Invariants I1–I2 | Minimum-proof tests vary instance, boundary, digest, path, authorization, epoch and inventory. Indexed matches cannot satisfy digest or pinned-byte consumers. Dropped buffers can still establish a digest. Evidence binding remains a separate predicate from file identity. |
| Invariants I3–I3b | Pairing rejects a different page/DF instance even under the same text and file identities. Tests retain the captured card revision, discard all batch items on shared proof failure, and distinguish an unguarded first retry from immediate refusal. The optional-channel schedule exercises initial absence, replacement, removal, and query-local failure. Renewal uses the union of consumed prerequisites minus still-protected facts plus delivery checks. |
| Invariant I4, Dependency Model maintenance law | The prepared test double derives complete membership lanes and reuses a lane only for validated input identity. Transition checks compare with fresh derivation after changes to records, concepts, material, index membership and authority. They also check corruption, eviction, stale/foreign publishers and interrupted publication. This exercises the maintenance law independently of the Phase 5 decision. |
| Algebra L7, Refinement comparison rules | Batch permutations include duplicate valid queries and local refusal. Full-digest-and-page intersections avoid readable prefix collisions. Tests compare complete modeled answers and ordered compact handles. Cache-off, warm and reopened cases compare at every mandatory trace prefix. Separate fresh processes compare the answer's canonical fixture digest. |

D1 and D2 change semantics according to the domain law. Lookup extends the
contract. Observation reuse, preparation and batching are tested for equivalence
under the same inputs and observation schedule.

## Fixture assumptions and limits

- Locations are normalized and verified inputs within two explicit roots. The
  model treats path traversal, file-instance stamps, positive or negative
  membership observations and byte proof acquisition as inputs. It does not
  read real files, acquire OS locks, parse PDFs or emulate evidence extraction.
  Evidence locators and reference verdicts are bounded facts in this fixture.
- A single-file token compares by digest and an aggregate by ordered path/digest
  pairs. This represents equality of verified route identities, with no wire
  checksum serialization. The approved artifact supplies occurrences and the
  full basis. Unknown routes, unresolvable local bindings and approvals without
  concrete indexed PDF evidence fail closed. Remote material, legacy approval
  review and claimant-specific truth verification require their owning gates.
- The rename trace moves the card's material and supplies its new resolved
  single-file route under an existing source declaration. That route has no
  dossier citation in the trace, and its basis token stays equal. The
  replacement and comparison cases check loss of a cited physical occurrence
  separately. A verified alias for the same digest alone cannot rewrite one.
- Record revisions, text and exact concept labels are explicit. The tests
  assume disjoint public record IDs and store-bound unique active card handles.
  Notes and cards exercise concept and filename dependencies and supersession.
  Promoted-summary parsing and collision handling are integration concerns.
- Page postings and lexical scores are fixtures. The model executes scope
  selection, median/MAD normalization, independent channel lists, ordering
  and gates over them. It does not implement BM25F, ONNX, page extraction,
  grouping, float32 tolerances, production guard encoding, text merge or the
  complete wire contract. The score and population observations on the model
  answer are test diagnostics, never public wire fields. Lead linkage,
  settlement, navigation, runtime permissions and quality remain integration
  checks. The D2 probes supply fixed positive-control IDF to exercise the
  candidate ranker without a synthetic FTS corpus.
- Auth grants, generation compatibility and publication scheduling are
  modeled as finite input facts. The prepared state is in-memory and uses
  coarse lane dependencies. It establishes observable equivalence for these
  transitions. SQLite transactions, filesystem races, traversal cost, version
  ledgers and actual prepared/vector cache behavior require the owner-specific
  tests. There is no Phase 5 performance inference from the reference.
