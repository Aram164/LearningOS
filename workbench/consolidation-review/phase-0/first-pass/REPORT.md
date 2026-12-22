# Phase 0 report: LearningOS architecture consolidation

**Written by:** the implementing session, 2026-12-22, 00:20 CET.
**Result:** Phase 0 is complete. Its state is on the review branch `review/knowledge-centric`. The seal is proposed and waits for review.

Everything is under `~/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0/`. Paths below are relative to it.

## Protected baseline

I re-verified four values at the start and again at the end, and they did not move:

| Value | Revision |
|---|---|
| Core `origin/main` | `86124cfe8c33845ce9495f8f74c069b4fc8a430d` |
| UI `origin/main` | `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645` |
| Live Core checkout HEAD | `86124cfe8c33845ce9495f8f74c069b4fc8a430d` |
| Live UI checkout HEAD | `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645` |

The installed plugin files, the hook settings and the implementation files of both live checkouts are unchanged. Aram's live academic data did not change during the session (`evidence/protection/final-state.txt`).

**The baseline pair was not written to.** The marker file was created at 18:57:26 CET on 21 December, before any other work. The last check, at 00:16:30 CET on 22 December, found no regular file under the baseline pair with a modification time newer than the marker. It covered 15,138 files in the Core worktree and 1,064 in the UI worktree, ignored files and caches included. Status-change times were checked too and were also clear (`evidence/protection/baseline-readonly-proof.txt`). The check ran inside the sandbox, where a write to the baseline pair would have failed.

## The witness

- **Commit:** `ff1337b9266dbba0b1c8c7ca2251c28ff16ddb07` on `consolidation/knowledge-centric`. Its parent is `86124cfe`.
- **File:** `tests/test_concept_topics_revise.py`. It is the only file the commit changes.
- **Cases added:** six. A concept's secondary topic is added, removed, cleared entirely, and promoted to primary. One case runs an exact replay and a stale approval. One is the negative control.
- **Pass counts:** the file passed 10 cases before the change and 16 after it.
- **What the witness shows on the baseline:** a topic revision changes the concept's topics, the concept registry's revision and the snapshot identity. It changes nothing else that was observed: no other generated file, no other manifest value, no canonical file, and no concept's domain-board membership or global group.
- **Negative control:** after a real promotion the comparison reports nothing. Four deliberately corrupted observations are each reported by name: a second curriculum membership, a changed domain-board membership, a changed note file and a changed board file (`evidence/witness/negative-control.txt`). The control is also a permanent test case.

The commit is exported as a patch and as a bundle in `evidence/witness/`.

## Comparisons and the code each side ran

Every side recorded, from inside its own process, the revision it expected, the revision its tree had, the path of the `learning_os` package it imported and its working directory.

| Comparison | Side A ran | Side B ran | Result |
|---|---|---|---|
| Output comparison, same tree twice | Candidate worktree at `ff1337b9`, code from that worktree | The same | 349 files, identical |
| Output comparison, baseline against candidate | Baseline pair at `86124cfe`, code from the baseline pair | Candidate worktree at `ff1337b9`, code from that worktree | Two values differ, both derived from each side's own commit |
| Repository comparator, pinned revision against itself | Disposable worktree at `ff1337b9` | The same worktree | Identical |
| Repository comparator, `86124cfe` against `ff1337b9` | Disposable worktree at `86124cfe` | Disposable worktree at `ff1337b9` | Identical |

- In the comparator runs, 24 Python processes were recorded. All imported their code from the disposable worktree or scratch clone they were run in.
- The comparator's test file started 29 processes. None imported code from the baseline pair or from a live checkout.
- The witness test file started 83 processes. All imported the candidate's code.
- Two controls confirm that the record is enforced. A side told to expect `86124cfe` in a tree at `ff1337b9` is refused. A side that claims the candidate tree but imports the baseline's code is refused.

**The four negative controls of the comparator each stop it.** Tampered world data and a changed material give exit 2. A changed projection and an unapproved contract change give exit 1 and name the field (`evidence/determinism/compare-world-results.json`). The comparator's test file passed 12 cases, and 1 was skipped because this checkout has no default materials tree. That case is skipped on hosted CI as well.

## Proposed seal

`BASELINE-SEAL.json` holds the full text. I propose it; I do not approve it.

| Key | Status | Reason, in short |
|---|---|---|
| `identity` | PASS | 14 protected values measured twice and equal to the expected ones |
| `core_qualification` | INHERITED | Hosted validate run `50737461631` succeeded and was not repeated |
| `ui_qualification` | PASS | The downloaded provenance artifact pins Core `86124cfe` and UI `91b8ff80` |
| `pair_receipt` | INHERITED | Verified by the first review and not downloaded again |
| `shard_completeness` | INHERITED | Proven by the hosted gate jobs on Linux; corroborated locally from the nine downloaded archives |
| `projection_determinism` | PASS | Two processes, 349 identical files; the comparator reports identity |
| `witness_commit_sha` | PASS | `ff1337b9`, 16 cases pass locally, the commit is exported |
| `private_material_scope` | PASS, `FIXTURES_ONLY` | The only captured world is a synthetic fixture |

## Inherited or not run, instead of measured

- **Hosted runs.** I inherited validate `50737461631`, UI CI `50737455784` and release-pair `50737472704`. I queried their status again and all three succeeded on attempt 1.
- **Pair receipt and the Seatbelt result** (46 passed, 0 skipped). Inherited from the first review.
- **Shard completeness at the level of single tests.** The hosted gate jobs compared the executed tests with the full collection on Linux. I did not repeat that. Locally I checked the nine downloaded archives: their digests equal the first review's record, they hold 12,153 cases with none failed and 44 skipped, all 277 assigned test files are present, and the four mandatory witness families ran without a skip. `evidence/qualification/skip-register.json` lists every skipped case with its reason.
- **Three of the four UI static gates.** `check:code`, `contract:check` and `check:parity` need packages that the candidate worktree does not have. I inherited their result from the hosted UI run. `check-host-surface.mjs` needs no package and passed.
- **The eight Core static gates** passed in the candidate worktree at the clean baseline revision, before the witness commit. The per-process audit did not exist yet. The candidate and the baseline then held the same bytes in every tracked file, so the origin of the imported code could not have changed a result.
- **Benchmarks B01 to B18.** All are unmeasured. I measured the five operations the ticket names (`benchmarks/README.md`).

## Departures from the ticket and from the Phase 0 instruction

1. `tools/diff_outputs.py` is 124 lines, not about 60. The extra lines record each side's identity and apply the equivalence rule.
2. I revised `verification/equivalence-policy.json` once, during Phase 0. The plan assumed that a fixed generation timestamp makes two commits generate identical files. They do not: `manifest.json` records the commit of the tree that was built, and the identity file records the digest of that manifest. The first comparison reported both as blocking, and I kept that output. Revision 2 explains these two values when each equals a value derived from that side's own commit. The reviewer decides whether this stands.
3. I captured the synthetic world only. I did not copy the tracked academic data into a world. The output comparison and the Core benchmarks read it in place from the candidate worktree, and I deleted the generated file bodies afterwards. The evidence holds digests only.
4. The UI benchmark read two already-installed packages, `ajv` and `ajv-formats`, from the baseline UI worktree. Nothing was installed and nothing was written there.
5. Running the repository comparator created and removed worktrees of the production repository. Its cleanup also pruned one stale worktree entry, `/private/tmp/los-mre-2026-12-16/repository`. Both changes are on the allowed list.
6. I produced `verification/invariant-witness-map.json`. The ticket asks for it under step 0D and the instruction does not mention it. The invariant identifiers are the planning archive's shorthand.
7. I did not emit the UI application surface with its script, which needs a package. `inventory/ui-application-surface.txt` cites the committed source that the script reads.
8. One comparison driver of mine imported the baseline's code once, before it produced any comparison. The per-process audit caught it, and I corrected the driver.

## Worktrees, scratch directories and symlinks

- **Created and kept:** the candidate pair `/private/tmp/los-consolidation-2026-12-21/repository` and `/private/tmp/los-consolidation-2026-12-21/obsidian-ui`, both on `consolidation/knowledge-centric`. Core is at `ff1337b9` and UI at `91b8ff80`. Both are clean. Later phases use them.
- **Created and kept:** one ignored symlink, `repository/.venv` in the candidate pair, which points to the baseline Python environment.
- **Created and removed:** the comparator's disposable worktrees and scratch clones. None is left.
- **Pruned:** the stale worktree entry named above.
- **Removed:** this session's scratch directory `/private/tmp/los-consolidation-2026-12-21/.session-owned/`, 33 MB.
- **Worktree lists:** Core has 10 entries, as before. One stale entry left and the candidate entered. UI has 9 entries, where it had 8. No other entry changed.

## Review branch

- **Branch:** `review/knowledge-centric` in `Aram164/LearningOS`.
- **Pushed commit:** `40c5abc56deba2c2e7df9c4cd106218e87f96d5e`. It is an empty marker commit on top of `ff1337b9`, and its message contains `[skip ci]`. It is not part of the candidate branch.
- **Pushed at:** 2026-12-21T23:14:15Z. The pre-push hook passed. I did not bypass it and I did not force the push.
- **No CI started.** I asked the GitHub API for workflow runs on the branch and for the pushed commit at 23:14:41Z and again at 23:16:16Z. Both answers were zero runs (`evidence/review-branch/`).

## What I found that was not in the plan

- **A scheduled hosted run at the baseline revision failed.** Validate run `50819658847` ran on `main` at `86124cfe` on a schedule. Eleven of its twelve jobs succeeded. The `gate` job failed in its weekly online link audit (`evidence/qualification/scheduled-run-50819658847-jobs.json`). A push-triggered validate on `main`, `50805002579`, succeeded. I did not download the log of the failed run.
- **Two hosted cases run nothing on Linux.** `tests/test_capability_receipts.py::test_every_committed_write_reports_its_receipt` and `tests/test_scenarios_zz_refusal_sites.py::test_excluded_name_shares_an_entry_point_handler` skip with "got empty parameter set". They are outside this campaign.
- **Two hosted cases expect a mismatch.** In `tests/test_procedures.py`, cases M-09 and M-10 are marked as an expected mismatch between the documentation and the behavior. They are outside this campaign.
- **A third UI site is not reproduced.** The ticket lists `relation-editor.ts:275-280` among the population leaks. I describe what the code does there and record it as not reproduced (`verification/known-baseline-defects.json`).

## What I need from Aram

Nothing for Phase 0. What follows is the review:

1. A peer review of Phase 0, starting with `REVIEW.md`.
2. A decision on departure 2, the rule for comparing two commits. Every later phase compares two commits, so Phase 2 depends on it.

## Statements

Phase 1 was not started. No branch other than the review branch was pushed. No workflow was started. Production was not modified: no live file, no installed plugin file, no file under the baseline pair, and no reference on `main` changed.
