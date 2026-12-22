# Phase 0 review request: LearningOS architecture consolidation

**Written by:** the implementing session, 2026-12-22.
**Purpose:** a request for review. This is not an approval. Phase 1 does not start until this review is done and the conductor admits it.

Everything is under `~/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0/`. Paths below are relative to it.

## What to review, in order

1. **The witness commit.** Core `ff1337b9266dbba0b1c8c7ca2251c28ff16ddb07` on `consolidation/knowledge-centric`, parent `86124cfe`. It changes one file, `tests/test_concept_topics_revise.py`.
   - The patch: `evidence/witness/witness-commit.patch`. The same commit as a bundle: `evidence/witness/witness-commit.bundle`.
   - It adds six cases: add a secondary topic, remove a secondary topic, clear all, promote, exact replay with a stale approval, and the negative control.
   - Before the change the file passed 10 cases (`evidence/witness/pytest-before.log`); with the change it passes 16 (`evidence/witness/pytest-after.log`).
   - Check that the witness asserts both lists of the ticket: what must change and what must not.
2. **The negative control.** `evidence/witness/negative-control.txt` shows one run. After a real promotion the comparison reports nothing. Each of four deliberately corrupted observations is reported by name. The permanent form is the test case `test_topic_revision_witness_rejects_a_corrupted_observation`.
3. **That the baseline was protected.**
   - `evidence/protection/baseline-readonly-proof.txt`: no file under the baseline pair has a modification time newer than the marker. 15,138 and 1,064 regular files were checked. The check ran inside the sandbox, where a write to the baseline pair would have failed.
   - `evidence/protection/baseline-identity.json` and `evidence/protection/final-state.txt`: the protected values at the start and at the end.
4. **That each comparison ran the code it claims.** Finding F2 of the first review.
   - `evidence/determinism/diff-outputs/*/a_identity.json` and `b_identity.json`: written by each side's own process before it generated anything.
   - `evidence/determinism/side-audit-test-file.json` and `side-audit.json`: every Python process of the comparator runs, recorded at exit by `tools/sitecustomize.py`.
   - `evidence/determinism/diff-outputs/control-wrong-*`: a side with a wrong revision, or with another tree's code first on its path, is refused.
5. **The comparisons.**
   - `evidence/determinism/diff-outputs/determinism/diff.json`: two processes, the same tree, 349 files, identical.
   - `evidence/determinism/diff-outputs/baseline-vs-candidate/diff.json`: the baseline pair against the candidate worktree. Two values differ; see the question below.
   - `evidence/determinism/compare-world-results.json` and the files beside it: the repository's own comparator, run six times. Two comparisons of identical code report identity. Tampered data and a changed material stop it with exit 2. A changed projection and an unapproved contract change stop it with exit 1 and name the field.
   - `evidence/determinism/pytest-test_arch_world.log`: the comparator's test file, 12 passed and 1 skipped.
6. **The hosted evidence.** `evidence/qualification/`.
   - `skip-register.json`: all 44 skipped Linux cases with their reasons.
   - `archive-verification.json`: the nine downloaded JUnit archives, checked locally.
   - `hosted/resolved-core.json`: the Core revision that the UI run was paired with.
   - `hosted/download-digests.json`: each downloaded archive against the digest the first review recorded.
7. **The inventory and the registers.** `inventory/`, `verification/known-baseline-defects.json`, `verification/invariant-witness-map.json`.

## Questions for the reviewer

1. **The rule for comparing two commits.** The plan assumed that a fixed generation timestamp makes two commits generate identical files. They do not. `manifest.json` records the commit of the tree that was built, in `_generated/source_revision`, and `manifest.identity.json` records the digest of that manifest. The first comparison reported both as blocking (`evidence/determinism/diff-outputs/first-run-policy-1/`). I then revised `verification/equivalence-policy.json` to explain these two values when each equals a value derived from that side's own commit, and taught `tools/diff_outputs.py` to check the digest instead of trusting it. Every later phase compares two commits, so this rule decides whether Phase 2 can pass at all. Please confirm, change or reject revision 2.
2. **The three UI sites the ticket lists as population leaks.** Two are described in the first review. The third, `relation-editor.ts:275-280`, is recorded from reading the code and has not been reproduced (`verification/known-baseline-defects.json`, UI-POP-3). Should Phase 1 reproduce it before Phase 3 fixes it?
3. **Two hosted cases that run nothing.** On Linux, `tests/test_capability_receipts.py::test_every_committed_write_reports_its_receipt` and `tests/test_scenarios_zz_refusal_sites.py::test_excluded_name_shares_an_entry_point_handler` skip with "got empty parameter set". They are outside this campaign. I record them so that someone can decide whether they matter.
4. **Two hosted cases that expect a mismatch.** `tests/test_procedures.py` has two cases marked as an expected mismatch between the documentation and the behavior, M-09 and M-10. They are outside this campaign and are recorded for the same reason.

## Limits of this phase, stated plainly

- Nothing in Phase 0 ran on hosted CI, by design. The witness commit is qualified on this machine only.
- `shard_completeness` is inherited. I did not repeat the check that the executed tests equal the full collection. It needs the full collection on Linux.
- Three of the four UI static gates were not run. They need packages that the candidate worktree does not have. Their result is inherited from the hosted UI run.
- The eight Core static gates ran in the candidate worktree before the witness commit. The per-process audit did not exist yet. At that time the candidate and the baseline held the same bytes in every tracked file, so the origin of the imported code could not have changed a result.
- The UI benchmark numbers come from a small synthetic fixture. They are a baseline for that fixture only.
- Once, my own comparison driver imported the baseline's copy of the code. The audit caught it. I fixed the driver before it produced any comparison.
