# Phase 0 review request: the corrective pass

**Written by:** the implementing session, 2026-12-22.
**For:** the reviewer of Phase 0.
**State:** Phase 1 is not started. The seal is a proposal and I do not approve it myself.

This note replaces the review note of the first pass, which is kept unchanged as `first-pass/REVIEW.md`. It answers the two reviews of 2026-12-21: the one that recommended a small corrective pass and the one that requested changes, F1 to F7.

Everything is under `~/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0/`.

## Where the code is

- **Candidate branch:** `consolidation/knowledge-centric`, tip `4b67b859ae09b76c4d728ab533e350a3bf48ba8a`. Its parent is `ff1337b9`, the commit the reviewer read.
- **Review branch:** `review/knowledge-centric` in `Aram164/LearningOS` holds `4ea1af06`, an empty marker on top of `4b67b859`. The corrective pass is on GitHub.
- **Exported as well:** `evidence/witness-corrective/corrective-commit.patch` and `corrective-commit.bundle` hold the complete commit.

## What to review, in order

1. `REPORT.md`. It says what changed, what it corrects in the first report, and what was inherited rather than repeated.
2. `REVIEW-PACKET.md`. It holds what the second review says was not viewable: the answers to F1 to F7, the witness runs with the audit of every process, the comparison tool and its policy, the raw benchmark samples, and the explanation of 309 against 349 files.
3. The witness itself: `tests/test_concept_topics_revise.py` from line 591, `tests/repo_builders.py` and the top of `tests/test_practice_verification.py`.
4. `verification/equivalence-policy.json`, revision 3, with `tools/diff_outputs.py` and its controls in `tools/diff_outputs_controls.py`.
5. `BASELINE-SEAL.json`.

## What I am asking for

1. **Is the witness sufficient now?** Each finding F1 to F7 has a change and a record. If one of them is not met, name it.
2. **Does policy revision 3 meet the restriction?** The review accepted the rule in substance on the condition that every revision and every derived hash is checked against the actual state, that no whole object is ignored, and that the code identity is checked when production code changes. The tool now proves each explained value from the same side's state and blocks when the identity file disagrees with what that side recomputed.
3. **Is the comparison record viewable?** The two archives in `evidence/determinism-corrective/` are complete, and the packet gives the command to check one again.
4. **Is the explanation of 309 against 349 files accepted?** The 349 are all generated files and the 309 are the board files among them.

## Corrections I am making to my own earlier report

- The first report said four corrupted observations were each reported by name. Two of those controls changed a value that did not exist. They proved less than the report said.
- The first report recorded one process that imported code from the wrong tree. In this pass the same fault happened again, in one evidence script and in four scripts of mine that only read. The report of this pass says so, and the read-only proof shows that nothing was written to the baseline pair.

## Limits of this pass, stated plainly

- **The review branch was updated with a forced push.** By Aram's decision, the empty marker of the first pass was replaced by an empty marker on the new candidate tip. No commit that holds a change left the branch.
- **I did not run the repository comparator, the hosted runs or the full static gates again.** They are inherited from the first pass. This pass changed tests only.
- **Three test modules and one procedure helper still import helpers from another test module.** That coupling is older than Phase 0. I left it because it is outside the finding.
- **The UI benchmark samples do not name the revision they measured.** The UI tree did not change, so I did not take them again.
- **The comparison records are large.** They are complete so that they can be checked again, 49 MB each.
- **Four of my own scripts and one evidence script imported the baseline's code while reading.** They wrote nothing. The evidence script is corrected, and its record is from the corrected run.
