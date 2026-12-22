# Phase 0 review packet: the corrective pass

This packet gives the reviewer what the two reviews of 2026-12-21 say were not viewable: the comparison tool, the equivalence policy, the raw benchmark samples, the test runs and the protection of the local production pair. Each section names its files relative to this folder.

The pass changed three test files and nothing in production. Its commit is `4b67b859ae09b76c4d728ab533e350a3bf48ba8a` on `consolidation/knowledge-centric`, on top of the witness commit `ff1337b9` the reviewer read. It is on the review branch `review/knowledge-centric` as `4ea1af06`, an empty marker on top of it. Phase 1 was not started.

## 1. Answers to F1 to F7

| Finding | What was wrong at `ff1337b9` | What the witness does at `4b67b859` |
| --- | --- | --- |
| F1 stage link | The stage existed but was not linked to the observed concept. | `_ni_world` links the concept to the stage. `_ni_assert_fixture` requires every protected link to exist before the operation: the module, the unit, the stage, the knowledge node and the source. A world without them fails before anything is observed. |
| F2 control paths | Controls named paths in a form the flattener never produced, so they added keys instead of changing values. | There is no flattener and no path naming. A control is built by `_ni_replace`, which changes a value inside the real observation and refuses a value that is not there. The record controls look the revision up by its identifier. |
| F3 `operations/` | The whole directory was excluded from the comparison. | Every file under `operations/` is observed. For a committed revision the rules are exact: one new receipt, written once; one new line in the trace log; one new entry each in the idempotency and revision ledgers; the transaction record describes exactly one rewrite of `knowledge/concepts.yaml`. For a replayed call and a refused call nothing may change except appended trace-log lines, so a second receipt is reported. |
| F4 identity file | The file was allowed to change with no check of its content, and its disappearance was allowed. | The file must exist. It must pass the production readiness check (`learning_os.app.projection_readiness.observe`), its `manifest_sha256` must equal the digest of the published manifest, and its `snapshot_id` must be that of the published manifest. |
| F5 published files | The witness observed what a fresh generation would produce, not what the transaction published. | The published files on disk are observed. Each generated file must equal a fresh build of the published state, except the generation stamp. `reading-room.md` is compared with its own earlier published text, because its wording depends on the time of the build. |
| F6 comparator | Structures were flattened, a missing dictionary and an empty one compared equal, and a text value served as the "absent" marker. | Two observations are compared as whole structures through `_ni_canon` and `_ni_same`, after the values a revision must change are removed from both. Only the values named in the allowances are removed. |
| F7 helper imports | Fixture helpers were imported from another test module. | The eight helpers moved to `tests/repo_builders.py` under public names. The witness imports them from there. `tests/test_practice_verification.py` imports them back under its old names, so its other users are unchanged. |

Two things are not closed by this pass and are stated here so they are not mistaken for closed:

- Three other test modules and one procedure helper still import helpers from `tests/test_practice_verification.py`: `test_atlas_authoring.py`, `test_atlas_boards.py`, `test_practice_export.py` and `procedure_helpers/los-practice-fixture`. That coupling is older than Phase 0. It was left alone to keep the change to what the finding names.
- The earlier report overstated the controls. It said four corrupted observations were each reported by name. Two of them named values that did not exist in the observation, so they proved less than the report said. The corrected report says so.

## 2. The witness runs

Each file was run alone at `4b67b859`, in its own process, with a disposable test directory, and with an audit that records for every process which `learning_os` package it imported.

| File | Result | Processes recorded | Code imported from |
| --- | --- | --- | --- |
| `tests/test_concept_topics_revise.py` | 16 passed, 92.76 s | 86 | the candidate tree, all 86 |
| `tests/test_practice_verification.py` | 22 passed, 48.25 s | 44 | the candidate tree, all 44 |

`ruff check tools tests` passed at the same revision.

Files: `evidence/witness-corrective/` holds the pytest log and the audit record of both runs, in `witness-final/` and `practice-final/`, the negative-control record, and the commit record with its patch and bundle. The records of the first pass are in `evidence/witness/`.

### Negative controls

The control table has 63 cases: 55 follow a committed revision and 8 follow a replayed call. Each changes the observation after the revision and requires the witness to report it. One of the 55 is the positive control, which changes nothing and requires silence. All 63 behaved as expected.

The same was checked on disk rather than in the observation. Five changes made to the real world after the revision were each reported, and the witness was silent again after each was undone.

| Change made on disk | First message the witness gave |
| --- | --- |
| the published backlinks file is replaced by the one from before the revision | `generated/backlinks.json: the published body is not what the generator gives for this state` |
| the receipt of the revision is deleted | `operations/: the revision added no file instead of exactly its own receipt` |
| the trace log loses its last lines | `operations/diagnostics/traces.jsonl: rewritten instead of appended to` |
| the revision ledger is replaced by the one from before the revision | `generated/: the published projection is not current (operations state moved since the stored build)` |
| the published manifest is rolled back to the one from before the revision | `generated/: the published projection is not current (projection-publication-pending)` |

Verdict: `EVERY CORRUPTION REPORTED`.

One fault in how the evidence was produced is recorded here. The first run of the evidence script in this pass imported the code of the baseline pair in its own process, because a bare script does not get the path that pytest gives a test file. The 13 gateway processes it started used the candidate's code. The script was changed to take its tree as an argument, to place that tree's code first on its path and to stop if the code came from anywhere else. The record above is from the corrected run: 14 processes, all from the candidate tree.

## 3. The comparison tool and the policy

### What the tool does

`tools/diff_outputs.py` builds all outputs of each side in a separate process and compares them.

1. Each side records its expected revision, the real revision of its tree, the path of the `learning_os` package it imported, its working directory, and the code identity and runtime digest it recomputes with its own code. A side at another revision, or that imported the code of another tree, stops and the comparison is not made.
2. Every output is compared by digest. Files present on one side only block. A JSON file that differs is compared value by value.
3. A value may differ only when a rule proves it from the state of the same side. No rule ignores a whole object.
4. On each side, whether or not the file changed, the identity file must name the snapshot of that side's own manifest, carry the digest of that side's own manifest bytes, and carry the code identity and runtime digest that the side recomputed. Any failure blocks.
5. The tool refuses to compare when the files on disk do not match the inventory its process recorded, or when a body does not have its recorded digest.

### Policy revision 3

`verification/equivalence-policy.json` has two rules. The tool refuses a policy that names a rule it does not implement.

| Rule | Values it explains | Condition, proved per side |
| --- | --- | --- |
| A source revision is the commit of its own side | `/_generated/source_revision`, `/source_revision` | The sides are at different commits, and on each side the value equals the revision recorded for that side's tree. |
| The identity file is verified on each side | `/manifest_sha256`, `/code_identity`, `/runtime_digest` | Each equals what the same side built or recomputed. The digest of the manifest is explained only when the manifests differ in values that a rule explained. |

Nothing else is ever explained. In particular `operations_digest`, `materials_digest` and `built_date` in the identity file are never explained. A phase that needs one of them adds a rule that recomputes it on the side that claims it.

This meets the restriction in the first review: every revision and every derived hash is checked against the actual state, no `_generated` object and no identity file is ignored as a whole, and the code identity is checked for later refactorings.

### Results

| Comparison | Files per side | Result |
| --- | --- | --- |
| The candidate tree built by two processes | 349 | identical |
| Baseline `86124cfe` against candidate `4b67b859` | 349 | two values differ, both explained: the source revision, which equals each side's own commit, and the manifest digest, which equals the digest of each side's own manifest |
| Control: a side told to expect the wrong revision | | refused |
| Control: a side that imports the code of the baseline | | refused |

Each side ran its own code: side `a` from `2026-12-21-final-consolidation/repository/tools`, side `b` from the candidate worktree. The code identity each side recomputed is the same for both trees, which is what a change in tests only should give.

The comparison records are kept complete, so the tool can check them again. They are `evidence/determinism-corrective/determinism.tar` and `evidence/determinism-corrective/baseline-vs-candidate.tar`, each with a `.sha256` file beside it. The records of the first pass are in `evidence/determinism/`. A record contains the 349 generated bodies of each side. To check one, unpack it and run the tool on the unpacked folder:

    tar -xf determinism.tar
    python diff_outputs.py --recompare determinism --policy equivalence-policy.json

The expected exit status is 0. The report is written to `determinism/diff.json`.

### Controls of the tool itself

`tools/diff_outputs_controls.py` builds two small fabricated sides and tampers with them in 19 ways. All 19 behaved as the policy requires. The record is `evidence/determinism-corrective/diff-outputs-controls.json`.

| Control | Required outcome |
| --- | --- |
| two commits, only the revisions and the digests that follow differ | nothing blocking |
| a source revision is not the commit of its own side | blocks |
| another value of `_generated` differs, identity file repinned | blocks |
| the identity file carries a digest that is not its manifest's | blocks |
| the identity file names another snapshot than its manifest | blocks |
| the operations digest in the identity file differs | blocks |
| the built date in the identity file differs | blocks |
| a runtime digest differs from what its side recomputed | blocks |
| the code identity differs and equals what each side recomputed | nothing blocking |
| both identity files carry the same wrong code identity | blocks |
| the side record lacks a recomputed code identity | blocks |
| the text of an output differs | blocks |
| a file present on one side only, in either direction | blocks |
| a body replaced after its side was built | the tool refuses to compare |
| a file on disk that the inventory does not name | the tool refuses to compare |
| the inventory names a file that is not on disk | the tool refuses to compare |
| a policy without rules | blocks |
| a policy naming a rule the tool does not implement | the tool refuses |

## 4. Raw benchmark samples

`benchmarks/core.json` holds every sample. Five samples were taken at revision `4b67b859`, each in a fresh process, one after another. The file records the revision, the code each sample imported, the digest of what was built and the raw values, including peak memory. The medians below are computed from the raw values.

| Measurement | Median of five | Unit |
| --- | --- | --- |
| `load_repo` | 0.2897 | seconds |
| `generate_all`, first call in a fresh process | 2.2379 | seconds |
| `generate_all`, second call in the same process | 1.8686 | seconds |
| `build_atlas_boards`, first call | 0.0231 | seconds |
| `build_atlas_boards`, second call | 0.0226 | seconds |
| peak memory | 572,276,736 | bytes |

The same outputs and the same boards were produced twice inside every sample. The output digest was the same in every sample and equal to the digest of the earlier Phase 0 run.

Timings vary between runs. The measurement was taken twice in this pass at the same revision, and once in the earlier Phase 0 run. The median of the first call of `generate_all` was 2.1924 s in the first run of this pass, 2.2379 s in the second, and 2.2238 s in the earlier Phase 0 run. The table gives the second run of this pass, which is the one that records peak memory per sample.

The UI tree is at `91b8ff80` and did not change in this pass, so the UI samples were not taken again. They remain `benchmarks/ui-topics-1.json` to `ui-topics-5.json`, `ui-domains-1.json` to `ui-domains-5.json` and the two `.samples` files. They do not record the revision of the tree they measured. Timings on this machine are not comparable with the hosted runner.

## 5. Why the plan says 309 files and the report says 349

Both numbers are right and they count different things.

- The tool's 349 are all generated files of the candidate tree: 309 under `atlas/` (162 cards and 147 templates), 20 under `collections/`, 19 at the top level and 1 under `reports/`.
- The plan's 309 counts board files only. It is `baseline_files` in `evidence/boards.json` of the architecture-consolidation review, which is the folder `2026-12-21-architecture-consolidation-review` beside the campaign folder.

`benchmarks/core.json` counts both in its `workload`: `generated_files: 349` and `board_files: 309`. The comparison covers all 349.
