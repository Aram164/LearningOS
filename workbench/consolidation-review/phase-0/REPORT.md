# Phase 0 report: the corrective pass

**Written by:** the implementing session, 2026-12-22.
**Result:** the corrective pass is complete and its state is on the review branch `review/knowledge-centric`. Phase 1 was not started. The seal is still a proposal and waits for review.

This report covers the corrective pass. It answers the peer review of Phase 0 of 2026-12-21, which requested changes on the witness and named four things the reviewer could not see. The report of the first pass is kept unchanged as `first-pass/REPORT.md`, and the review note and seal of that pass beside it. Where this report corrects the first one, it says so.

Everything is under `~/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0/`. Paths below are relative to it. `REVIEW-PACKET.md` holds the evidence the reviewer asked for.

## What the review asked for and where it stands

| Request | Status |
|---|---|
| F1, link the stage to the concept and check the fixture before the operation | Done |
| F2, build negative controls from real values | Done |
| F3, observe `operations/`, including receipts and idempotency data | Done |
| F4, check the identity file field by field | Done |
| F5, observe the published files, not a fresh generation | Done |
| F6, compare whole structures without a text marker for "absent" | Done |
| F7, move shared fixture helpers out of a test module | Done |
| No production code changes, no new CI | Kept to |
| Make the comparison tool, the policy, the benchmark samples and the test runs viewable | Done, in `REVIEW-PACKET.md` and the files it names |
| Explain 309 against 349 files | Done, below |
| Check the protection of the local production pair independently | The proof is in `evidence/protection/`; the reviewer can repeat it with one read-only command |

## The change

- **Commit:** `4b67b859ae09b76c4d728ab533e350a3bf48ba8a` on `consolidation/knowledge-centric`. Its parent is `ff1337b9`, the commit the reviewer read. Its author and committer are Aram Aljanadi.
- **Files:** three, all under `tests/`. `tests/test_concept_topics_revise.py` holds the witness, `tests/repo_builders.py` the shared helpers and `tests/test_practice_verification.py` their former home. The commit changes 887 lines and removes 293 against `ff1337b9`.
- **Production:** unchanged. No file outside `tests/` differs between the baseline `86124cfe` and `4b67b859`.

## Corrections to the first report

1. **The negative control was weaker than the first report said.** The report stated that four corrupted observations were each reported by name. Two of those controls named a value in a form the witness never produced, so they added a value instead of changing one. They showed that the comparison reports an unknown value, not that it reports a changed curriculum membership. The witness no longer names paths: a control is built by changing a value inside the real observation, and it fails if that value is not there.
2. **The first report understated how often code was imported from the wrong tree.** Its departure 8 records one case in a comparison driver. In this pass the same fault happened again: in the evidence script, and in four short scripts I used to read the state of the fixture world. The cause was the same each time. A test file gets its own tree first on its path through pytest, and a script started on its own does not. Every one of these processes only read, and the read-only proof below shows that nothing was written to the baseline pair. The evidence script now takes its tree as an argument and stops if its code came from anywhere else.

## The witness at `4b67b859`

`REVIEW-PACKET.md` section 1 gives the answer to each finding. In short:

- **Before the operation** the witness requires every relationship it protects to exist: the concept's module, unit, stage, knowledge node and source. A world without one of them fails before anything is observed.
- **A committed revision** must add exactly one receipt and change exactly the files a revision writes: the concept's topics and registry entry, the published manifest, backlinks and identity file, one line in the trace log, and one entry each in the idempotency and revision ledgers.
- **A replayed call and a refused call** must change nothing except lines appended to the trace log. A second receipt is reported.
- **Published files** are read from disk and compared with a fresh build of the published state, except the generation stamp. `reading-room.md` is compared with its own earlier text because its wording depends on the build time.
- **The identity file** must exist and pass the production readiness check.

### Runs

Each file was run alone at `4b67b859`, with an audit of every process.

| File | Result | Processes | Code imported from |
|---|---|---|---|
| `tests/test_concept_topics_revise.py` | 16 passed in 92.76 s | 86 | the candidate tree, all 86 |
| `tests/test_practice_verification.py` | 22 passed in 48.25 s | 44 | the candidate tree, all 44 |

`ruff check tools tests` passed. The records are in `evidence/witness-corrective/`.

### Negative controls

63 cases behaved as expected: 55 after a committed revision and 8 after a replayed call. One is the positive control, which changes nothing and requires silence. Five changes made to the real world on disk were each reported, and the witness was silent again after each was undone. The verdict is `EVERY CORRUPTION REPORTED`. `REVIEW-PACKET.md` section 2 lists them with the witness's own messages.

## The comparison rule

The review accepted revision 2 of the equivalence policy in substance, on three conditions: every revision and every derived hash is checked against the actual state, no whole object is ignored, and the code identity is checked correctly when production code changes later. Revision 2 did not meet the first condition. It excused three values by their path names alone.

**Policy revision 3** (`verification/equivalence-policy.json`) states two rules, and `tools/diff_outputs.py` proves each explained value from the state of the same side. Nothing else is ever explained.

| Rule | Values | Condition, checked on each side |
|---|---|---|
| A source revision is the commit of its own side | `/_generated/source_revision`, `/source_revision` | The sides are at different commits, and the value equals the revision recorded for that side's tree |
| The identity file is verified on each side | `/manifest_sha256`, `/code_identity`, `/runtime_digest` | Each equals what that side built or recomputed |

Whether or not the identity file changed, it must on each side name the snapshot of that side's own manifest, carry the digest of that side's own manifest, and carry the code identity and runtime digest that the side recomputed with its own code. The tool refuses to compare when the files on disk do not match what a side's process recorded. It refuses a policy that names a rule it does not implement.

### Results

| Comparison | Files per side | Result |
|---|---|---|
| The candidate tree built by two processes | 349 | identical |
| Baseline `86124cfe` against candidate `4b67b859` | 349 | two values differ, both explained by the rules above |

Each side ran its own code. The code identity the two sides recomputed is the same, which is what a change in tests only should give.

- **Controls of the record:** a side told to expect the wrong revision is refused. A side that imports the baseline's code is refused.
- **Controls of the tool:** 19 fabricated cases, all with the outcome the policy requires. They include a wrong source revision, a wrong manifest digest, the same wrong code identity on both sides, and a body replaced after its side was built.

The records are in `evidence/determinism-corrective/`. They are kept complete, so the tool can check them again; the packet gives the two commands.

### 309 against 349 files

Both numbers are right and they count different things. The 349 are all generated files of the candidate tree. Of these, 309 are under `atlas/`: 162 cards and 147 templates. The plan's 309 counts board files only. `benchmarks/core.json` records both: `generated_files: 349` and `board_files: 309`. The comparison covers all 349.

## Benchmarks

The Core benchmark was measured twice more at `4b67b859`, and its record now names the revision it measured. The medians are within about 2 percent of the first pass. The output digest is the same in every run. `benchmarks/README.md` has the figures of all three runs. The UI tree did not change, so the UI samples were not taken again.

## Protected baseline

The four revisions did not move:

| Value | Revision |
|---|---|
| Core `origin/main` | `86124cfe8c33845ce9495f8f74c069b4fc8a430d` |
| UI `origin/main` | `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645` |
| Live Core checkout HEAD | `86124cfe8c33845ce9495f8f74c069b4fc8a430d` |
| Live UI checkout HEAD | `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645` |

**The baseline pair was not written to.** The marker file dates from 18:57:26 CET on 21 December. The last check, at 01:10 CET on 22 December, after the push to the review branch, found no regular file under the baseline pair with a modification time or a status-change time newer than the marker. It covered 15,138 files in the Core worktree and 1,064 in the UI worktree, ignored files and caches included. I ran the same check after the comparisons, after the documents were placed and again after the push, and it was clear each time (`evidence/protection/baseline-readonly-proof.txt` holds the last one). An empty `git status` is not this proof; the file times are. The installed plugin files, the hook settings and the implementation files of both live checkouts are unchanged.

The reviewer can repeat the proof with one command that only reads:

    find ~/Desktop/semestercontext/outputs/2026-12-21-final-consolidation -type f -newer ~/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0/evidence/protection/READONLY-MARKER

An empty answer means nothing was written.

## Inherited from the first pass and not repeated

- **Hosted runs:** validate `50737461631`, UI CI `50737455784` and release-pair `50737472704`.
- **The repository comparator** (`tools/compare_world.py` of the Core repository) and its four negative controls. I did not run it in this pass. Its rule is the repository's own and is not governed by the equivalence policy.
- **The Core and UI static gates.** I ran `ruff check tools tests` only. The candidate differs from the baseline in tests only, and those tests passed.
- **Inventory, qualification records and the known-baseline-defects file.** Unchanged.

## Departures in this pass

1. **The comparison records are kept complete.** The first pass kept digests only. The reviewer asked for the raw records, and the tool refuses to compare an incomplete one, so `evidence/determinism-corrective/` holds two archives of 49 MB each with the 349 generated bodies of each side.
2. **The benchmark was measured again.** The first record did not name the revision it measured.
3. **Three test modules and one procedure helper still import helpers from `tests/test_practice_verification.py`.** That coupling is older than Phase 0 and is outside the finding. I left it alone to keep the change to what the review names.
4. **The first-pass documents were kept, not edited.** `REPORT.md`, `REVIEW.md` and `BASELINE-SEAL.json` of the first pass are in `first-pass/`, unchanged. The files of the same names in this folder describe this pass.

## Decisions of the reviewer recorded

- Equivalence policy revision 2: accepted in substance, with the restriction that revision 3 now implements.
- `relation-editor.ts:275-280`: to be reproduced immediately before the Phase 3 implementation. Phase 1 is not extended for it.
- The two hosted cases that run with an empty parameter set and the two cases that expect a mismatch: registered as technical debt outside this campaign.

## Review branch

- **Branch:** `review/knowledge-centric` in `Aram164/LearningOS`.
- **Pushed commit:** `4ea1af06b3d29e2119309ef056f6af96df2da490`. It is an empty marker commit on top of `4b67b859`, and its message contains `[skip ci]`. It is not part of the candidate branch.
- **Pushed at:** 2026-12-22T00:08:19Z. The pre-push hook passed and was not bypassed.
- **The push was a forced update, by Aram's decision.** The previous marker `40c5abc5` and the candidate tip `4b67b859` are both children of `ff1337b9`, so the push could not be a fast-forward. I stopped before pushing and asked Aram, who chose to replace the marker on the same branch. The force was limited with a lease: the push was to the review branch only, and it would have been refused if that branch had held any commit other than `40c5abc5`. The replaced marker was empty, and its parent `ff1337b9` remains in the history of the branch.
- **No CI started.** I asked the GitHub API for workflow runs on the branch and for the pushed commit at 00:09:12Z and again at 00:10:28Z. Both answers were zero runs (`evidence/review-branch/no-ci-corrective-first.txt` and `no-ci-corrective-final.txt`).

## Worktrees, scratch directories and symlinks

- **Kept:** the candidate pair `/private/tmp/los-consolidation-2026-12-21/`, Core at `4b67b859` and UI at `91b8ff80`, both clean, with the ignored `.venv` symlink.
- **Worktree lists:** Core has 10 entries and UI has 9, as at the end of the first pass. No entry changed in this pass.
- **Scratch:** `/private/tmp/los-consolidation-2026-12-21/.session-owned/` was recreated for this pass. It held caches and the trial runs, 233 MB. Its evidence is copied into the campaign folder and the directory is removed.

## Statements

Phase 1 was not started. No branch other than the review branch was pushed. The push to the review branch was a forced update that replaced one empty marker commit, by Aram's decision. No workflow was started. Production was not modified: no live file, no installed plugin file, no file under the baseline pair and no reference on `main` changed. The candidate branch differs from the baseline in three files under `tests/` only.
