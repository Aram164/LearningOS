# Phase 1 review request: semantic ownership contract, provenance and topic-first overlay

**Written by:** the implementing session, 2026-12-22 (finalized after fast-forward closure push on `review/knowledge-centric`).
**For:** the reviewer of Phase 1.
**State:** Stage 1A and Stage 1B are complete as proposals, R1 is closed, Phase 1 evidence and the corrected differential comparator (`../PHASE-0/tools/diff_outputs.py`, `../PHASE-0/tools/diff_outputs_controls.py`, `evidence/runs/diff-r1-structural/`) are published on `review/knowledge-centric` at marker `e2a2ad759c85c6a9b907031b4525506af97fcd12` (fast-forward on top of `5cb5a404` via `447ef8897ab896ba6dafc45f2c98ea1bbb85e923`) with zero CI workflow runs. Phase 2 was not started and remains blocked. I do not approve my own seals.

Everything is under `~/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-1/`. Paths below are relative to it unless they begin with `../PHASE-0/`. On the review branch the Phase 1 folder is `workbench/consolidation-review/phase-1/` and the Phase 0 folder beside it is `workbench/consolidation-review/phase-0/`.

## Where the code is

- **Candidate branch:** `consolidation/knowledge-centric`, tip `086eaeb6ff48b82105ebef07d19dc9330ce39b1a`, the commit that closes finding R1. Its parent is the accepted witness `4b67b859ae09b76c4d728ab533e350a3bf48ba8a`.
- **Baseline pair:** Core `86124cfe8c33845ce9495f8f74c069b4fc8a430d` and UI `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645`.
- **Review branch:** `review/knowledge-centric` in `Aram164/LearningOS` is at marker `e2a2ad759c85c6a9b907031b4525506af97fcd12` (fast-forward on top of `5cb5a404` via evidence commit `447ef8897ab896ba6dafc45f2c98ea1bbb85e923`), holding `workbench/consolidation-review/phase-0/` and `workbench/consolidation-review/phase-1/` including the closure records, final protection records, and the corrected differential comparator (`../PHASE-0/tools/diff_outputs.py`, `../PHASE-0/tools/diff_outputs_controls.py`, `../PHASE-0/evidence/determinism-corrective/previous-comparator/`, and `evidence/runs/diff-r1-structural/`). The candidate branch is not moved.

## What to review, in order

1. `REPORT.md`. It gives the figures, the runs and their audits, the checks, the comparison at `R1_COMMIT`, the publication and the limits.
2. `DECISION-RECORD.md`. It states the policy of Track 3-II in three points, what Stage 1B found at the boundaries, the baseline it is bound to, the decisions that bind Phase 2 and Phase 3, and its own limits.
3. `PHASE-1A-SEAL.json` and `PHASE-1B-SEAL.json`. Each status key names its evidence. The seal of Stage 1B has an additive correction; its historical fields are unchanged.
4. `WITNESS-IMPACT-REGISTER.md`. Sections 1 to 3 cover Phase 2, Track 3-I and Track 3-III. Section 4 covers Track 3-II. Section 5 gives the line numbers of every named assertion at `WITNESS` and at `R1_COMMIT`.
5. `CLASSIFICATION-CONTRACT.md` and `inventory/domain-hints-lineage.md`. They define the predicates and invariants of the contract and trace every use of `domain_hints`.
6. `reconciliation/`. It holds the census and its comparison, the overlay and its changes, the boundary worlds, the witness world, the values that depend on code, and the reconciliation of the merge simulation.
7. `tools/`. It holds the six tools of Phase 1. Each run was under the side audit with the tree it read as the expected tree.
8. The commit that closes R1: `evidence/runs/r1-commit/` and `tests/test_concept_topics_revise.py` from line 591. Its test run, negative controls and previous comparison are in `evidence/runs/`.
9. The corrected differential comparator: `../PHASE-0/tools/diff_outputs.py`, `../PHASE-0/tools/diff_outputs_controls.py`, the preserved previous comparator in `../PHASE-0/evidence/determinism-corrective/previous-comparator/`, and the new controls plus pinned baseline-vs-R1 run in `evidence/runs/diff-r1-structural/`.
10. Publication closure and protection records: `evidence/review-branch/` (`no-ci-first.txt`, `no-ci-final.txt`, `review-branch-push.txt`, `lineage.txt`, `no-ci-closure-first.txt`, `no-ci-closure-final.txt`, `review-branch-push-closure.txt`, `lineage-closure.txt`) and `evidence/protection/` (`final-state.txt`, `baseline-readonly-proof.txt`).

## What I am asking for

1. **Is Stage 1A accepted as a proposal?** The census reproduces every figure of the plan and of the probe, the lineage covers every site, and the contract and register are complete.
2. **Is Stage 1B accepted as a proposal?** All 21 figure checks match, 14 of 14 boundary worlds behave as required, the witness world reports the entries the register names, and the policy is recorded.
3. **Is the closure of R1 accepted?** The commit changes one test file. The test file passes with 16 cases and the negative controls report all 68 corruptions.
4. **Is the corrected differential comparator accepted (Phase 2 prerequisite)?** `../PHASE-0/tools/diff_outputs.py` now uses a type-sensitive recursive structural comparison, scopes metadata exceptions strictly to `manifest.json /_generated/source_revision` and `manifest.identity.json` (`manifest_sha256`, `code_identity`, `runtime_digest`), and verifies expected source revisions unconditionally on each side; all 34 controls in `../PHASE-0/tools/diff_outputs_controls.py` pass (`evidence/runs/diff-r1-structural/diff-outputs-controls.json`), and the rerun against `CORE_BASE` and `R1_COMMIT` (`evidence/runs/diff-r1-structural/diff.json`) reports zero unexplained or blocking differences.
5. **Is the reconciliation of finding F1 accepted?** `clean_conflicts: 0` measures an unedited template; a partially edited Global board produces 7 disclosed conflicts under the approved policy. The original simulation input was not recovered; the figure 7 stays.
6. **Is `WITNESS-IMPACT-REGISTER.md` the right list for Phase 3, and are the limits and departures stated plainly?** They are listed in `REPORT.md` section 6.

## Corrections I am making to my own earlier work

- **The seal of Stage 1B was written before R1 and before register sections 4 and 5.** After Aram gave GO to complete Phase 1, the seal gained `r1_commit_sha`, `candidate_after_r1` and a `correction` block that names the R1 commit, its checks, the post-R1 runs, the register sections and the fact that the sealed evidence is unchanged. No historical field was edited.
- **The witness-world tool was extended after the seal.** The sealed record at `WITNESS` lists two direct entries per revision because of the older tool shape. The R1 rerun records the full entries and the controls. The sealed record is unchanged.
- **The register was completed after Stage 1B.** Sections 4 and 5 were added after the values of Stage 1B and after R1; sections 1 to 3 were not changed.
- **The merge simulation needed a reconciliation.** The probe of the first review records `clean_conflicts: 0` and never reads `layoutConflicts` in its moved-card trials. A campaign-local probe reproduces 7 on a partially edited Global board; the record is `reconciliation/merge-simulation.md`.

## Limits of this pass, stated plainly

- **The publication path is an authorized departure.** The original handoff named `consolidation-review/` at the root. The commit hook refused it with `TREE-UNDECLARED` because the tree contract does not declare it. Aram authorized `workbench/consolidation-review/` on 2026-12-22, the directory the tree contract declares for published review documents and execution evidence. The tree contract and `system/ARCHITECTURE.md` were not changed.
- **The published copies of `REPORT.md` and `REVIEW.md` precede the fast-forward push (`447ef889`).** The local campaign copies record the post-push marker `e2a2ad759c85c6a9b907031b4525506af97fcd12`, push timestamps (`2026-12-22T02:14:54Z` to `02:14:57Z`), two zero-CI readings (`2026-12-22T02:14:57Z` and `2026-12-22T02:16:19Z`), and final protection proof (`2026-12-22 03:16:21–22 CET`).
- **The corpus has one topic state only.** The other states and boundaries rest on synthetic worlds.
- **A topic in a thematic group that `THEMATIC_GROUP_DOMAINS` does not list is reported by no validator code.** Phase 1 recorded the state and repaired nothing.
- **The ruff run has no side audit.** Ruff imports no repository code. The log is kept; the audit wrapper recorded no process and is not kept.
- **The comparison at `R1_COMMIT` changes tests only.** The behavior of the corrected comparison tool when production code changes rests on reading the code and on synthetic controls, and will be exercised in Phase 2.
- **The original input of the merge simulation is not recovered.** The figure 7 is reproducible as a campaign-local probe result, not as the original run.
- **No CI was started.** Both pushes used empty marker commits ending in `[skip ci]`: `5cb5a404` (`2026-12-22T01:58:26Z` and `2026-12-22T02:05:48Z`) and `e2a2ad75` (`2026-12-22T02:14:57Z` and `2026-12-22T02:16:19Z`) each passed two GitHub API readings confirming zero workflow runs on the branch and for the pushed commit.
- **Scratch was removed after evidence preservation.** `/private/tmp/los-consolidation-2026-12-21/.session-owned/` was cleaned up after all records were copied; the candidate Core and UI worktrees (and `.venv` link) remain intact and clean.
- **Phase 2 was not started.** It remains blocked.
