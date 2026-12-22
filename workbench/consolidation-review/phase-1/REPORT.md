# Phase 1 report: semantic ownership contract, provenance and topic-first overlay

**Written by:** the Phase 1 session, 2026-12-22 (closed after resumption following HTTP 429 termination). The session started at 01:28 CET, was stopped at 02:20 CET, resumed after Aram gave GO to complete Phase 1 on 2026-12-22, published to `review/knowledge-centric`, and resumed again at 03:04 CET to finish closure, correct the differential comparator, and publish the updated review evidence as a fast-forward update on `review/knowledge-centric` (`e2a2ad759c85c6a9b907031b4525506af97fcd12`).
**Result:** Stage 1A and Stage 1B are done and sealed as proposals. One commit closes finding R1 (`086eaeb6ff48b82105ebef07d19dc9330ce39b1a`), and comparison of generated outputs shows that it changed no output. The Phase 0 and Phase 1 evidence was first published under `workbench/consolidation-review/` on `review/knowledge-centric` at marker `5cb5a404ce3a9ac3a82d4056d4af23aea619bbba` (evidence commit `cce21cd3a7a5b51077d96c3a57803f6e6a16c7d0`), with two GitHub CI checks confirming zero workflow runs. After publication, following independent review findings against the Phase 0 comparator, `../PHASE-0/tools/diff_outputs.py` and `../PHASE-0/tools/diff_outputs_controls.py` were corrected and re-run against `CORE_BASE` and `R1_COMMIT` (`evidence/runs/diff-r1-structural/`), while preserving the previous comparator and all earlier evidence. The completed Phase 1 closure and corrected comparator evidence were then pushed on top of `5cb5a404` as a fast-forward update (`447ef8897ab896ba6dafc45f2c98ea1bbb85e923` and marker `e2a2ad759c85c6a9b907031b4525506af97fcd12`), with two GitHub CI checks confirming zero workflow runs. Phase 2 was not started and remains blocked.

Everything is under `~/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-1/`. Paths below are relative to it unless they begin with `../PHASE-0/`. On the review branch the Phase 1 folder is `workbench/consolidation-review/phase-1/` and the Phase 0 folder beside it is `workbench/consolidation-review/phase-0/`. The record of the stop, `STATE-AT-STOP.md`, is not published.

## 1. The handoff steps

| Step of `PHASE-1-HANDOFF.md` | State | Record |
| --- | --- | --- |
| 0, start | Done | `evidence/protection/start.txt`, `evidence/protection/starting-conditions.txt` |
| 1, Stage 1A | Done and sealed as a proposal | `PHASE-1A-SEAL.json`, `reconciliation/concept-provenance.json`, `inventory/domain-hints-lineage.md`, `CLASSIFICATION-CONTRACT.md` |
| 2, Stage 1B | Done and sealed as a proposal, with an additive correction after R1 | `PHASE-1B-SEAL.json`, `DECISION-RECORD.md`, `reconciliation/topic-first-overlay.json`, `reconciliation/topic-first-boundaries.json` |
| 3, close R1 | Done | `evidence/runs/r1/`, `evidence/runs/r1-commit/`, `evidence/runs/negative-control/` |
| 4, compare generated outputs at `R1_COMMIT` | Done | `evidence/runs/diff-r1/` |
| 5, publish to the review branch | Done (`5cb5a404ce3a9ac3a82d4056d4af23aea619bbba`, evidence commit `cce21cd3a7a5b51077d96c3a57803f6e6a16c7d0`) | `evidence/run-scripts/`, `evidence/review-branch/`, `STATE-AT-STOP.md` |
| 6, close the phase | Done | this report, `REVIEW.md`, `evidence/protection/final-state.txt`, `evidence/protection/baseline-readonly-proof.txt` |
| Post-publication comparator fix & closure publication | Done (`e2a2ad759c85c6a9b907031b4525506af97fcd12`, evidence commit `447ef8897ab896ba6dafc45f2c98ea1bbb85e923`) | `../PHASE-0/tools/diff_outputs.py`, `../PHASE-0/tools/diff_outputs_controls.py`, `../PHASE-0/evidence/determinism-corrective/previous-comparator/`, `evidence/runs/diff-r1-structural/`, `evidence/run-scripts/p1_review_branch_ff_push.sh`, `evidence/review-branch/review-branch-push-closure.txt` |

## 2. Stage 1A

### Starting conditions

All eight starting conditions of section 3 of the handoff held at 01:29 CET. The candidate Core worktree was on `consolidation/knowledge-centric` at `WITNESS`, `4b67b859ae09b76c4d728ab533e350a3bf48ba8a`; the candidate UI worktree was at `UI_BASE`, `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645`; the baseline pair and the live checkouts were at `CORE_BASE`, `86124cfe8c33845ce9495f8f74c069b4fc8a430d`, and `UI_BASE`; and the review branch was at `REVIEW_HEAD`, `4ea1af06b3d29e2119309ef056f6af96df2da490`. Between `CORE_BASE` and `WITNESS` exactly three files differ, all under `tests/`: `tests/repo_builders.py`, `tests/test_concept_topics_revise.py` and `tests/test_practice_verification.py`. The baseline pair had 0 regular files newer than the marker, on each side (18,041 entries under Core, 1,213 under UI). The candidate Core worktree has an ignored `.venv` link to the baseline virtual environment. The records are `evidence/protection/starting-conditions.txt` and `evidence/protection/start.txt`.

### Census of every concept

The census ran twice, once with the frozen baseline tree as its root and once with the candidate tree. Both runs imported `learning_os` from their own tree, ran inside the sandbox, and recorded their root, revision, package path and working directory. The two runs give the same 162 concept records, with record digest `1cf79013bfe0843aa510ce415fbad0d3768cdd3d9e535ab225ffa824b5cf8171`, and the same snapshot `sha256:cde36cb8e5bc47ecc7398ff9171e3ee1a6553cc842f005b8a48af46d680dee36`. Each side audit reports one process and verdict `OK`. The records are `reconciliation/concept-provenance.json`, `reconciliation/concept-provenance.candidate.json` and `reconciliation/concept-provenance-comparison.json`.

The figures are:

| Figure | Value |
| --- | --- |
| Live concepts | 162 |
| Deprecated concepts | 0 |
| Assigned concepts (with a topic) | 162 |
| Topic assignments (memberships) | 277 |
| Used topics of the vocabulary | 35 of 38 |
| Thematic groups | 8 |
| `module_concept_edges` | 172 |
| Baseline pairs (topic, domain) | 355 |
| Baseline scopes | 147 |
| Baseline generated board files | 309 |
| Concepts with a hint | 80 |
| Concepts without a hint | 82 |
| Unmapped topics | 0 |

All seven figures of the plan and of the record of the probe, `evidence/runs/probe-baseline/boards.json`, match: 162 live concepts, 277 memberships, 355 pairs, 147 scopes, 309 generated board files, 80 hinted concepts and 82 concepts without a hint. The hint comparison of that record is also reproduced: equal 58, hint subset 9, subject subset 11, disjoint 1, overlap 1 and no hint 82. The states are: `cross-domain` group 50 (42 on the `cross-domain` board), `deprecated` 0, `missing-reference` 0, `unassigned` 0 and `ungrouped` 0. The wire `domain_hints` differ from the layout hints for 33 concepts. The reference validation reports 0 `REF-TOPIC`, 0 `REF-TOPIC-DOMAIN` and 0 `CONCEPT-DOMAIN-HINT` issues. The corpus therefore has no concept in four of the five states; those states are shown by synthetic worlds only.

### Consumer lineage and documentation drift

`inventory/domain-hints-lineage.md` documents the producer, the wire field and the consumer of all six Core sites of `domain_hints`, with Core paths relative to `tools/learning_os/`: `app/handlers/atlas.py:741`, `derive/validation/registries.py:96-104`, `derive/projection/manifest.py:304-314`, `derive/projection/atlas.py:192-202`, `derive/projection/atlas_boards.py:234-269`, and `derive/projection/projection/records_knowledge.py:176-181`. It does the same for the two UI inspector sites `src/features/atlas/inspector.ts:150,854`, which `tests/dashboard/atlas-browser.js:249-284` pins; for `app/handlers/reads.py::_domain_glance`, `src/features/atlas/browser.ts::conceptPlaces` and `src/features/atlas/domain-model.ts::browsingDomains`; and for the generated `generated/domain-atlas.md`, built at `derive/projection/atlas.py:166`.

It records the two documentation drifts that the plan verified: `system/ARCHITECTURE.md:309,329-333` describes a contextual source grouping that `derive/projection/projection/grouping.py:28-46` contradicts, and Phase 3 Track 3-III fixes it; `src/features/atlas/domain-model.ts:11` refers to `study-desk/atlas-model.ts`, which does not exist, and Phase 2 fixes it. It confirms that notes, sources and collections are independent facets: `domain` against `domain_bucket` and the reachability of an unlinked note; `thematic_group_ids` and the sparse `topics` of a source (ADR-009); and `ATLAS_COLLECTION_DOMAIN` against authored curation and repeated placements.

### Contract and witness-impact register

`CLASSIFICATION-CONTRACT.md` defines the eight predicates that cannot stand in for one another, the eight invariants of noninterference, the two readings of `domain_hints`, and the five states `unassigned`, `ungrouped`, `cross-domain`, `deprecated` and `missing-reference`.

`WITNESS-IMPACT-REGISTER.md` has one row for each planned change. Section 1 covers Phase 2 (`P2-1` to `P2-6`), section 2 covers Phase 3 Track 3-I (`3I-1`), section 3 covers Track 3-III (`3III-1` to `3III-3`), section 4 covers Track 3-II (`3II-1` to `3II-3`) and section 5 gives the line numbers of every named assertion at `WITNESS` and at `R1_COMMIT`. Sections 1 to 3 were written at Stage 1A; sections 4 and 5 were written after Stage 1B and after the commit that closes R1, as the correction of the Stage 1B seal records. The register says that everything not listed stays pinned and that Phase 3 must update exactly the rows and must never exclude a group of artifacts from the comparison as a whole.

### Checks of Stage 1A

- `tests/test_thematic_navigation_projection.py` passed with 4 cases in 3.53 seconds in the candidate Core worktree at `WITNESS`. The audit reports 1 process, verdict `OK`, imported from the candidate tree. Evidence: `evidence/runs/stage-1a-core/pytest.log` and `evidence/runs/stage-1a-core/side-audit.json`.
- The UI suite `atlas-browser` passed with 49 checks in the candidate UI worktree at `UI_BASE`. It read the packages of the baseline UI worktree through `NODE_PATH`, installed nothing, and the worktree was clean afterwards. Evidence: `evidence/runs/stage-1a-ui/suite.log`.
- At the end of Stage 1A no regular file of the baseline pair was newer than the marker, on either side, and both worktrees were clean. Evidence: `evidence/protection/end-of-stage-1A.txt`.

## 3. Stage 1B

### Runs and their audits

Stage 1B ran four tools, each under the side audit with the tree it read as the expected tree.

| Run | Tree and revision | Audit | Record |
| --- | --- | --- | --- |
| Topic-first overlay on the corpus | Baseline, `86124cfe` | 1 process, `OK`, imported from the baseline tree | `reconciliation/topic-first-overlay.json`, `evidence/runs/overlay-baseline/` |
| Probe of the first review, unchanged | Baseline, `86124cfe` | 1 process, `OK` | `evidence/runs/probe-baseline/boards.json` |
| Fourteen boundary worlds | Candidate, `WITNESS` | 4 processes, `OK`, imported from the candidate tree | `reconciliation/topic-first-boundaries.json`, `evidence/runs/boundaries-candidate/` |
| Witness world, four revisions | Candidate, `WITNESS` | 12 processes, `OK`, imported from the candidate tree | `reconciliation/witness-world-overlay.json`, `evidence/runs/witness-overlay/` |

The probe of the first review ran from the baseline tree without a change and its output equals the recorded `boards.json` of that review in content. After R1 the boundary worlds and the witness world ran again at `R1_COMMIT`, each with its own record: `reconciliation/topic-first-boundaries-r1.json` (14 of 14 worlds, 4 processes, audit `OK`) and `reconciliation/witness-world-overlay-r1.json` (27 processes, audit `OK`). Both reruns are separate files; the sealed records of `WITNESS` stay as they were, in the older tool shape.

### Figures of the overlay on the corpus

All 21 figure checks of the tool match. The figures are:

| Figure | Value |
| --- | --- |
| Global cards | 162 |
| Duplicate global cards | 0 |
| Canonical files written | 0 |
| Memberships before and after | 355 and 369 |
| Memberships added and lost | 14 and 0 |
| Domain boards gaining members | 6: `cross-domain` 1, `data-systems` 1, `machine-learning` 5, `mathematics` 1, `programming` 4, `systems` 2 |
| Concepts without a hint leaving `cross-domain` | 50 |
| Concepts with a hint leaving `cross-domain` | 0 |
| Global group changes | 64: 13 with a hint, 51 without one |
| Cards that move | 160: 50 rescued from `cross-domain`, 14 between domains, 42 box shift only, 25 internal reflow only, 29 both, 2 unchanged |
| Outputs built | 349 |
| Outputs changed, added, removed | 9 changed, 0 added, 0 removed |
| Outputs unchanged | 340, with all 162 concept cards unchanged |
| Manifest leaves changed | 15: `concept_count` 6, `relation_count` 2, `sha256` 7 |
| Catalog entries changed | 7 |
| Leaves of `manifest.identity.json` changed | `/manifest_sha256` only |
| Fallback used for | 0 concepts |
| Topic domains outside the catalog | empty |

The nine changed outputs are the six domain boards, `atlas/templates/global/atlas.canvas`, `manifest.json` and `manifest.identity.json`. The full per-concept changes are in `reconciliation/topic-first-changes.json`. The tool is `tools/topic_first_overlay.py` with `tools/topic_first_policy.py`.

### Boundary worlds

`tools/topic_first_boundaries.py` built 14 synthetic worlds under the scratch folder. All 14 behave as the policy requires, at `WITNESS` and again at `R1_COMMIT`. The worlds are `witness-world`, the six `no-topics-*` worlds (nothing else, one hint, one note bucket, module only, hint and note bucket, note bucket and module), `no-topics-two-note-buckets`, `empty-topics-list`, `unknown-topic`, `unknown-first-topic`, `topic-in-a-group-without-a-domain`, `future-domain-by-hint` and `future-domain-by-topic`. The last adds `medical-imaging` as a domain that exists only through a topic. In each world the watched concept falls back in the required order, stays on the global board, or receives a domain of the future; the catalog holds every domain of a membership. The record is `reconciliation/topic-first-boundaries.json` and its R1 rerun.

### Witness world

In the witness fixture the three concepts have domains `expected-value`: `machine-learning` and `mathematics`, `chain-rule`: `mathematics`, and `variance`: `ungrouped`; their groups are `expected-value`: `mathematics`, `chain-rule`: `mathematics`, and `variance`: `ungrouped`. Six generated outputs differ from the fixture of today: `atlas/templates/domain/machine-learning.canvas`, `atlas/templates/domain/mathematics.canvas`, `atlas/templates/domain/ungrouped.canvas`, `atlas/templates/global/atlas.canvas`, `manifest.identity.json` and `manifest.json`.

The four revisions of the witness report, at `R1_COMMIT`:

| Revision | What the witness reports under the policy | Controls changed |
| --- | --- | --- |
| `add-secondary` | nothing (`[]`) | 1 of 57 |
| `remove-secondary` | domain-board membership `/concept-expected-value/[1]`, `generated/atlas/templates/domain/machine-learning.canvas`, `generated/manifest.json`: `/atlas_boards/[3]/concept_count` and `/atlas_boards/[3]/sha256`, `published/atlas/templates/domain/machine-learning.canvas` | 20 of 57 |
| `clear-all` | the same four entries as `remove-secondary` | 20 of 57 |
| `promote` | `generated/atlas/templates/global/atlas.canvas`, `generated/manifest.json`: `/atlas_boards/[8]/sha256`, `initial global grouping: /concept-expected-value`, `published/atlas/templates/global/atlas.canvas` | 20 of 57 |

A replayed call reports nothing and leaves 11 of 11 controls unchanged. Under the rule of today the witness reports nothing for the three comparisons the tool reads. The sealed record at `WITNESS` has the older shape and lists two direct entries per revision; the R1 rerun has the controls and the full entries. `tools/witness_world_overlay.py` was extended after the seal to record them; the four Stage 1B tools have 804 lines together, 192 of them in that file, and the six tools of Phase 1 have 1125 lines.

### The merge simulation and the 7 conflicts

Finding F1 of the review of the first pass asked whether `clean_conflicts: 0` in the probe contradicts the 7 layout conflicts disclosed on a partially edited Global board. The reconciliation is `reconciliation/merge-simulation.md`. In short: neither figure is wrong. `clean_conflicts` measures a merge into an unedited template, which holds no protected object and so cannot disclose a conflict, and the moved-card trials of the probe never read `layoutConflicts`. A campaign-local probe, `evidence/runs/merge-simulation/reproduce.cjs`, adds one user-authored 800 by 600 text card at `(1000,500)` to the Global board and gets exactly 7 conflicts, all between the card and a generated card. A scan of one user card over 1,350 positions gives 0 to 18 conflicts and 7 in 13 positions; a scan of one moved concept card over 41,472 runs gives at most 4. This is a reproduced probe result; the original simulation input was not recovered. The figure 7 stays, and Phase 3 must keep disclosing conflicts on partially edited boards.

### Policy and decisions

`DECISION-RECORD.md` states the policy of Track 3-II in three points (membership on the domain boards, the first group on the global board, the catalog of domains), what Stage 1B found at the boundaries, the decisions of Stage 1B, the baseline it is bound to, the decisions of `REVIEW-DECISIONS.md` that bind Phase 2 and Phase 3 (rows 1, 3, 4, 5, 7, 8, 10, 11, 13 and 14, with the standing limits), and its own limits. Row 15 binds Phase 1 only. `reconciliation/code-sensitive-generated-values.md` shows that the only generated value that follows a change to the code is `code_identity` in `manifest.identity.json`, which revision 3 of the policy explains when each side recomputes it; `source_fingerprint` and `snapshot_id` do not follow code. Phase 2 therefore needs no new rule on one condition: it keeps the version of the package unchanged.

### Checks of Stage 1B

- No production code, canonical data, schema, accepted ADR, test file or generated file changed in Stage 1B; both worktrees were clean at the end of it. Evidence: `evidence/protection/end-of-stage-1B.txt`.
- At the end of Stage 1B no regular file of the baseline pair was newer than the marker, on either side.

## 4. Finding R1 and the comparison at `R1_COMMIT`

### The commit

`R1_COMMIT` is `086eaeb6ff48b82105ebef07d19dc9330ce39b1a`, the child of `WITNESS`, `4b67b859ae09b76c4d728ab533e350a3bf48ba8a`. It changes one file, `tests/test_concept_topics_revise.py`, with 34 insertions and 3 deletions, and its message is `test(topics): require unchanged transaction ledgers for replayed and refused calls`. The witness had compared the two transaction ledgers through their extracted parts only: the entries of the idempotency ledger and the counters of the revision ledger. A change anywhere else in either file was not reported.

The commit makes each ledger compare as one document. A call that commits nothing may append to the trace log and change no other file under `operations/`; both ledgers stay as they were, byte for byte, and a changed digest of either file is reported. The observation keeps the whole parsed document of each ledger beside the extracted parts that eight existing controls corrupt by name. Five controls cover the two rules: three after a replayed call and two after a committed revision.

The commit was made on `consolidation/knowledge-centric` with the hooks installed; the commit hook ran and passed with 0 errors and 24 warnings. Evidence: `evidence/runs/r1-commit/r1-commit.txt`, `evidence/runs/r1-commit/r1-commit.patch`, `evidence/runs/r1-commit/numstat-before-commit.txt`, `evidence/runs/r1-commit/numstat-after-commit.txt`, `evidence/runs/r1-commit/commit.log` and `evidence/runs/r1-commit/runner.log`.

### Checks of R1

- `tests/test_concept_topics_revise.py` passed with 16 cases in 94.86 seconds, run at `WITNESS` with the modified test file in the tree. The side audit recorded 86 processes, all importing `learning_os` from the candidate tree, verdict `OK`. Evidence: `evidence/runs/r1/`.
- The negative controls reported every one of 68 corruptions as expected: 57 after a committed revision and 11 after a replayed call. The side audit recorded 14 processes, verdict `OK`. Evidence: `evidence/runs/negative-control/`.
- `ruff check tools tests` reported `All checks passed!`. Ruff imports no repository code, so the side audit does not apply to it. The log is `evidence/runs/r1-ruff/ruff.log`.
- The boundary worlds and the witness world ran again at `R1_COMMIT` with the results in section 3; their records are `reconciliation/topic-first-boundaries-r1.json`, `reconciliation/witness-world-overlay-r1.json`, `evidence/runs/boundaries-r1/` and `evidence/runs/witness-overlay-r1/`.

### Comparison of generated outputs

Step 4 ran the comparison tool of Phase 0, `../PHASE-0/tools/diff_outputs.py`, with the policy revision 3 of Phase 0, `../PHASE-0/verification/equivalence-policy.json`, from the baseline tree `CORE_BASE`, `86124cfe`, to `R1_COMMIT`, `086eaeb6`. The result is `identical: false`, `blocking: false`, `unverified: 0`. Each side has 349 files, with 0 added, 0 removed and 2 changed. The two changed files are:

- `manifest.identity.json`, leaf `/manifest_sha256`, from `sha256:9d2550e1...` to `sha256:d18d0bee...`, explained because the identity file is verified on each side.
- `manifest.json`, leaf `/_generated/source_revision`, from `86124cfe...` to `086eaeb6...`, explained because the source revision is the side's own commit.

The values verified on each side are `snapshot_id`, `manifest_sha256`, `code_identity` and `runtime_digest`. The `code_identity` is the same on both sides, `bd051789b94b230b8adb290ebc211b485b0df762b3e5a1c6ee170e1de5bf5d27`, as expected when only a test file changes. The report is `evidence/runs/diff-r1/diff.json`; the identity and inventory records of each side are in `evidence/runs/diff-r1/a/` and `evidence/runs/diff-r1/b/`, with the logs `evidence/runs/diff-r1/a.log` and `evidence/runs/diff-r1/b.log`. The generated bodies were not kept. This is the single run of the tool in Phase 1 that shows it at work.

### Post-publication correction of `../PHASE-0/tools/diff_outputs.py`

After publication at `cce21cd3`, an independent review of `../PHASE-0/tools/diff_outputs.py` demonstrated six false-negative structural comparisons in its leaf flattener (`leaves()` + `dict(leaves(...))`), unscoped metadata exception matching, and `source_revision` checks gated only on changed files. The previous comparator (`220` lines) and its control script (`254` lines) were preserved verbatim with checksums in `../PHASE-0/evidence/determinism-corrective/previous-comparator/`, and all earlier evidence in `../PHASE-0/evidence/determinism-corrective/` and `evidence/runs/diff-r1/` remains untouched. No production code, canonical data, or hook was changed.

Exact implementation changes in `../PHASE-0/tools/diff_outputs.py` (`459` lines) and `../PHASE-0/tools/diff_outputs_controls.py` (`350` lines):

1. **Type-sensitive recursive structural comparison (`strict_loads`, `strict_equal`, `diff_json`, `format_path`).** Replaced `leaves()` and `x.get(key) != y.get(key)` with recursive tree traversal over strict JSON (`strict_loads` rejects duplicate object keys and non-standard `NaN`/`Infinity` constants; `strict_equal` checks `type(left) is type(right)`, distinguishing `bool` vs `int`, `int` vs `float`, `list` vs `dict`, and `-0.0` vs `0.0`). Missing dictionary keys and out-of-range array elements emit `kind: "missing"` with `ABSENT = {"__absent__": True}` and `a_type`/`b_type` metadata instead of `.get()` returning `None`, catching missing vs empty containers (`{}` vs `{"a": {}}` or `{"a": []}`), empty lists vs empty mappings (`[]` vs `{}`), and missing vs explicit `null`. Structural paths are tracked as `(str | int, ...)` token tuples and formatted injectively by `format_path()` (`~`->`~0`, `/`->`~1`, `[`->`~2`, `]`->`~3`, `[index]` for arrays), eliminating path collisions such as `{"a/b": 1}` vs `{"a": {"b": 1}}`, colliding keys within one mapping, and `{"[0]": 1}` vs `[1]`.
2. **Scoped metadata exceptions (`explain()`).** Restricted `source_revision_is_the_side_own_commit` exclusively to artifact `manifest.json` and structured token path `("_generated", "source_revision")` with `kind == "value_mismatch"`, `revisions_ok`, and differing side `head` revisions. Restricted `identity_file_is_verified_on_each_side` exclusively to `manifest.identity.json` fields `("manifest_sha256",)`, `("code_identity",)`, and `("runtime_digest",)` with `kind == "value_mismatch"` and non-empty string checks. Restricted `manifest_explained` to require `manifest_verified`, `manifest.json` not added/removed, and valid JSON comparison leaves.
3. **Unconditional per-side expected revision verification (`compare()`).** Added unconditional per-side checks in `compare()` (independent of whether files changed and independent of enabled policy rules): each side's `identity.json` must carry non-empty string `expected_revision` and `head` that strictly match, and `manifest.json` `_generated.source_revision` must strictly match `expected_revision`. Failures append to `unverified` and block; `verified_on_each_side` now lists six invariants (`expected_revision`, `source_revision`, `snapshot_id`, `manifest_sha256`, `code_identity`, `runtime_digest`).
4. **Focused negative controls (`../PHASE-0/tools/diff_outputs_controls.py`).** Updated existing control #1 (`wrong_revision` on side `a`) to expect `unverified: ["side a"]` instead of `[]` because source revisions are verified unconditionally per side, and added 15 focused negative controls covering all six structural false-negative classes, slash-key path spoofing, artifact/field metadata scoping, and unconditional source-revision mismatches. All `34` of `34` controls pass (`EVERY CONTROL AS EXPECTED`, exit `0`; `evidence/runs/diff-r1-structural/diff-outputs-controls.json`).

**Corrected run against the pinned baseline and R1 candidate (`evidence/runs/diff-r1-structural/`):** Running `../PHASE-0/tools/diff_outputs.py` with `../PHASE-0/verification/equivalence-policy.json` from `CORE_BASE` (`86124cfe`) to `R1_COMMIT` (`086eaeb6`) exited `0` (`identical: false`, `blocking: false`, `unverified: 0`, `files: {"a": 349, "b": 349}`, `added: 0`, `removed: 0`, `changed: 2`, `verified_on_each_side: 6`). Only `manifest.identity.json /manifest_sha256` and `manifest.json /_generated/source_revision` differ (both `kind: "value_mismatch"`, `a_type: "string"`, `b_type: "string"`, `explained: true`). Recomparing the preserved Phase 1 full output pair and both Phase 0 corrective archives (`determinism.tar` and `baseline-vs-candidate.tar`, both SHA-256 verified) with the corrected tool also exited `0`.

## 5. Publication to the review branch

The evidence of Phase 0 and Phase 1 was published under `workbench/consolidation-review/` on the branch `review/knowledge-centric` in `Aram164/LearningOS`. The original handoff named `consolidation-review/` at the root of the repository. The commit hook refused that path with `E TREE-UNDECLARED`, because `system/contracts/tree-contract.yaml` does not declare a top-level folder of that name. The contract declares `workbench/` for published migration review documents and execution evidence. On 2026-12-22 Aram authorized the publication under `workbench/consolidation-review/` as a publication-path correction and departure from the original handoff. The tree contract and `system/ARCHITECTURE.md` were not changed. The failed attempt at the root path is kept in `evidence/review-branch/push-attempt-1/`. The publication added `workbench/consolidation-review/phase-0/` and `workbench/consolidation-review/phase-1/` on a detached review line; the candidate branch `consolidation/knowledge-centric` stays at `R1_COMMIT` and received no commit.

- **What was published at `cce21cd3` (`298` files) and what this update adds.** The initial Phase 1 publication pushed `298` files (`203` in `phase-0/`, `95` in `phase-1/`, `evidence/review-branch/copied-files.txt`), including the `10` files of `push-attempt-1/`, while excluding `STATE-AT-STOP.md`, the two `49` MB archives (`../PHASE-0/evidence/determinism-corrective/*.tar`), Phase 0 `worlds`, and `evidence/qualification`. Because `REPORT.md` and `REVIEW.md` were required inside that copy, `cce21cd3` held pre-push versions of those documents and the earlier `diff_outputs.py` / `diff-r1/` evidence. On Aram's instruction to push the completed phase state to the review branch without CI, the updated `workbench/consolidation-review/` tree (adding the closure records, final protection records, preserved `previous-comparator/`, updated `diff_outputs.py` and `diff_outputs_controls.py`, `evidence/runs/diff-r1-structural/`, and updated `REPORT.md`/`REVIEW.md`) is published as a fast-forward update on top of `5cb5a404`. Because `REPORT.md` and `REVIEW.md` inside the published copy precede the fast-forward push, the new marker SHA, push time, and two new CI readings are recorded in the local campaign copies after the push.
- **Privacy and path checks.** Every published file derives from tracked repository files or synthetic fixtures, with no private note bodies, no reading memory, no credentials, and no file over 1 MB (largest in Phase 1: 390,878 bytes). All Phase 0 document paths resolved except the four documented external/local exclusions.
- **Initial Phase 1 push (`cce21cd3` / `5cb5a404`, `evidence/review-branch/`).** The evidence commit `cce21cd3a7a5b51077d96c3a57803f6e6a16c7d0` (parent `R1_COMMIT`, `086eaeb6ff48b82105ebef07d19dc9330ce39b1a`) and the empty marker commit `5cb5a404ce3a9ac3a82d4056d4af23aea619bbba` (parent `cce21cd3...`, first message line ending in `[skip ci]`) were created on a detached HEAD with the repository commit hook running and passing (`evidence/review-branch/evidence-commit.log`, `marker-commit.log`, `lineage.txt`). `p1_review_branch_push.sh` pushed `HEAD:refs/heads/review/knowledge-centric` at `2026-12-22T01:58:14Z` (finished `2026-12-22T01:58:17Z`, exit `0`) using `--force-with-lease=refs/heads/review/knowledge-centric:4ea1af06b3d29e2119309ef056f6af96df2da490` (`evidence/review-branch/push.log`, `review-branch-push.txt`), then checked out `consolidation/knowledge-centric` cleanly at `R1_COMMIT` with `workbench/consolidation-review/` removed.
- **No CI started on `5cb5a404` (`evidence/review-branch/no-ci-first.txt`, `no-ci-final.txt`).** Two read-only GitHub API checks via `evidence/run-scripts/p1_review_branch_ci_check.sh`, more than seven minutes apart, confirmed `remote_branch_head: 5cb5a404ce3a9ac3a82d4056d4af23aea619bbba`, `runs_on_branch: 0`, and `runs_for_pushed_commit: 0`:
  - First reading: `2026-12-22T01:58:26Z` (`remote-branch-first.json`, `runs-on-branch-first.json`, `runs-for-commit-first.json`, `newest-runs-first.json`).
  - Second reading: `2026-12-22T02:05:48Z` (`remote-branch-final.json`, `runs-on-branch-final.json`, `runs-for-commit-final.json`, `newest-runs-final.json`).
- **Fast-forward closure update on top of `5cb5a404` (`447ef889` / `e2a2ad75`).** `evidence/run-scripts/p1_review_branch_ff_push.sh` committed `344` files (`206` in `phase-0/`, `138` in `phase-1/`) in `447ef8897ab896ba6dafc45f2c98ea1bbb85e923` on top of `5cb5a404ce3a9ac3a82d4056d4af23aea619bbba` (detached HEAD, pre-commit hook passing) and added empty marker `e2a2ad759c85c6a9b907031b4525506af97fcd12` (first line ending `[skip ci]`). It pushed fast-forward (`5cb5a404..e2a2ad75`, no force) at `2026-12-22T02:14:54Z` (finished `2026-12-22T02:14:57Z`, exit `0`; `evidence/review-branch/push-closure.log`, `review-branch-push-closure.txt`, `lineage-closure.txt`) and returned to `consolidation/knowledge-centric` cleanly at `R1_COMMIT` (`workbench/consolidation-review/` absent).
- **No CI started on `e2a2ad75` (`evidence/review-branch/no-ci-closure-first.txt`, `no-ci-closure-final.txt`).** Two `p1_review_branch_ci_check.sh` readings, over 80 seconds apart, confirmed `remote_branch_head: e2a2ad759c85c6a9b907031b4525506af97fcd12`, `runs_on_branch: 0`, and `runs_for_pushed_commit: 0`:
  - First reading: `2026-12-22T02:14:57Z` (`remote-branch-closure-first.json`, `runs-on-branch-closure-first.json`, `runs-for-commit-closure-first.json`, `newest-runs-closure-first.json`).
  - Second reading: `2026-12-22T02:16:19Z` (`remote-branch-closure-final.json`, `runs-on-branch-closure-final.json`, `runs-for-commit-closure-final.json`, `newest-runs-closure-final.json`).

## 6. Closing the phase

### Departures

1. **The publication path was corrected by Aram's authorization.** The original handoff named `consolidation-review/` at the root of the repository. The commit hook refused that path with `TREE-UNDECLARED`, because the tree contract does not declare it. On 2026-12-22 Aram authorized `workbench/consolidation-review/`, which the tree contract declares for published review documents and execution evidence. The contract and `system/ARCHITECTURE.md` were not changed.
2. **The published copies of the two documents precede their push.** As section 5 says, the published copy at `cce21cd3` held pre-push `REPORT.md` and `REVIEW.md`; similarly, the fast-forward update on top of `5cb5a404` holds the pre-push copies of the updated `REPORT.md` and `REVIEW.md`, while the post-push marker SHA, push time, and two new CI readings are finalized locally afterwards.
3. **The seal of Stage 1B was corrected additively.** It was written before step 3 made the R1 commit and before sections 4 and 5 of the witness-impact register existed. After Aram gave GO to complete Phase 1, the seal gained `r1_commit_sha`, `candidate_after_r1` and a `correction` block; no historical field was changed.
4. **The witness-world tool was extended after the seal.** `tools/witness_world_overlay.py` now records the witness controls and the R1 revision. The sealed record at `WITNESS` is unchanged and the R1 rerun is a separate file.
5. **The register gained sections 4 and 5 after Stage 1B.** Section 4 holds the Track 3-II rows with the values Stage 1B reproduces; section 5 gives the line numbers at `WITNESS` and at `R1_COMMIT`.
6. **The merge simulation of finding F1 was reproduced locally, not recovered.** The campaign-local probe gives 7 conflicts on a partially edited Global board; the original simulation input is not in the record. The reconciliation states this limit.
7. **The ruff run has no side audit.** Ruff imports no repository code. The log is kept; the side-audit wrapper recorded no process and is not kept.
8. **Post-publication differential comparator correction (`../PHASE-0/tools/diff_outputs.py`).** Corrected after `cce21cd3`; the previous comparator (`diff_outputs.py` and `diff_outputs_controls.py`) and its checksums are preserved in `../PHASE-0/evidence/determinism-corrective/previous-comparator/`, and `../PHASE-0/evidence/determinism-corrective/` and `evidence/runs/diff-r1/` remain untouched. The update is published to `review/knowledge-centric` via a fast-forward update on top of `5cb5a404` without force-pushing.

### Limits

- The corpus has one state for the topics of a concept. The other states and boundaries rest on synthetic worlds.
- A topic in a thematic group that `THEMATIC_GROUP_DOMAINS` does not list is reported by no validator code. Phase 1 recorded the state and repaired nothing.
- The comparison at `R1_COMMIT` changes tests only. The tool's behavior when production code changes is described in `reconciliation/code-sensitive-generated-values.md` and is exercised in Phase 2.
- The evidence of the merge simulation keeps the script and the result, not the intermediate board pairs, 1.6 MB, which are derived and can be rebuilt with `evidence/runs/merge-simulation/extract_pairs.py`.

### Worktrees, scratch folder and final protection

- **Final protection check (`2026-12-22 03:16:21–22 CET`):** `../PHASE-0/evidence/run-scripts/p0_0g_final_state.sh` confirmed `0` regular files newer (mtime or ctime) than `READONLY-MARKER` across `18,041` Core entries and `1,213` UI entries in the baseline pair, unchanged `origin/main` and live checkout HEADs (`86124cfe` and `91b8ff80`), unchanged installed plugin digests and Git hook settings, `10` Core worktrees and `9` UI worktrees, and clean candidate worktrees (`consolidation/knowledge-centric` at `086eaeb6ff48b82105ebef07d19dc9330ce39b1a` with `workbench/consolidation-review/` absent; UI at `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645`). Records: `evidence/protection/final-state.txt`, `evidence/protection/baseline-readonly-proof.txt`, `evidence/protection/worktrees-core-after.txt`, `evidence/protection/worktrees-ui-after.txt`.
- **Kept:** candidate pair `/private/tmp/los-consolidation-2026-12-21/repository` (`R1_COMMIT`, with ignored `.venv` link) and `/private/tmp/los-consolidation-2026-12-21/obsidian-ui` (`UI_BASE`) for Phase 2.
- **Removed:** `/private/tmp/los-consolidation-2026-12-21/.session-owned/` was removed after preserving all publication, protection, and structural comparison records.

### Statements

Stage 1A and Stage 1B are complete as proposals, R1 is closed, Phase 1 closure is complete, the differential comparator has been corrected, and Phase 2 was not started. No production code, canonical data, schema, accepted ADR or generated file changed in Phase 1. The only commit of Phase 1 on the candidate branch is `R1_COMMIT`, which changes `tests/test_concept_topics_revise.py` only. The publication path was corrected to `workbench/consolidation-review/` by Aram's authorization on 2026-12-22, after the commit hook refused the undeclared top-level folder; the tree contract and `system/ARCHITECTURE.md` were not changed. No branch other than `review/knowledge-centric` was pushed, no CI workflow was started, and the closure update on top of `5cb5a404` pushed fast-forward to `e2a2ad759c85c6a9b907031b4525506af97fcd12` with `[skip ci]`. Production was not modified: no live file, no installed plugin file, no file under the baseline pair and no reference on `main` changed. The candidate pair and its `.venv` link are kept, and the scratch folder has been removed after evidence preservation.
