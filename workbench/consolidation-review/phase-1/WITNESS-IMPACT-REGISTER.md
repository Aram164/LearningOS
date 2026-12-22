# Witness-impact register

- **Written by:** the Phase 1 session, on 2026-12-22, for Stage 1A, step 1A-3. Stage 1B supplied the values of section 4, and the commit that closes R1 supplied the line numbers of section 5.
- **Purpose:** the list of assertions that a later phase may change on purpose. Every assertion of the witness that is not in this list stays as it is.
- **Witness:** `tests/test_concept_topics_revise.py`, in the Core tree. Its noninterference part starts at the function `_ni_world`. The line numbers of sections 1 to 3 are those of commit `4b67b859ae09b76c4d728ab533e350a3bf48ba8a`. The commit that closes R1 moves some of them. Section 5 gives the line numbers at that commit, `086eaeb6ff48b82105ebef07d19dc9330ce39b1a`.
- **Rule for Phase 3 (decision 8 of the review):** Phase 3 updates exactly the rows of section 4. It must never exclude a group of artifacts, such as the Atlas files, from a comparison as a whole. Where a row says that a value is left out, the value is named exactly.

## 1. Phase 2 changes production code and must change no output

Phase 2 binds `PREREQ_TYPES` to one definition, replaces eight comparisons of a relation status by one function, and introduces one function that builds the domain read model of the UI. None of these may change a generated output or a rendered result.

| Row | Planned change | Assertions that report an output change | Expected new value |
| --- | --- | --- | --- |
| P2-1 | `PREREQ_TYPES` at `derive/projection/concepts.py:216` is bound to `PREREQUISITE_RELATIONS`. | In the witness: `_ni_assert_fixture` (lines 1028 to 1062), the comparison of the manifest (line 992), the comparison of every generated file (lines 998 to 1009). Beside the witness: the literal assertions on prerequisites in `tests/test_atlas_boards.py` and in `tests/test_concept_graph.py` (`PHASE-2.md`, line 37). | None. Every assertion keeps its value. |
| P2-2 | The status comparison at `derive/projection/atlas_boards.py:149` is replaced. | The board templates, through their digests in `observation["fresh"]` (lines 998 to 1000) and in `observation["published"]` (lines 1007 to 1009). The catalog of the boards, through line 992. The status of the one relation that names the revised concept (lines 1052 and 1053). | None. |
| P2-3 | The status comparisons at `derive/projection/canvas.py:78`, `:130` and `:169` are replaced. | The file `concept-canvas.canvas`, through lines 998 to 1009. | None. |
| P2-4 | The status comparisons at `derive/projection/concepts.py:91`, `:227` and `:340` are replaced. | The relation rows of the manifest, through line 992. | None. |
| P2-5 | The status comparison at `derive/validation/registries.py:154` is replaced. | No assertion of the witness observes the result of this comparison directly. The comparison belongs to the check for cycles among prerequisites (`derive/validation/registries.py:135-170`). | None. |
| P2-6 | `buildDomainReadModel` and its helpers are added to `src/features/atlas/domain-model.ts`, and `domains.ts` and `atlas-notes.ts` call them. | No assertion of the witness, because the witness reads no UI code. The UI suites `domain-atlas` and `study-desk-notes-view` pin the rendered result. | None. |

The proof that Phase 2 changes no output is not a witness. It is the comparison of generated outputs between the production baseline and the tip of Phase 2, described in `reconciliation/code-sensitive-generated-values.md`.

## 2. Phase 3, Track 3-I changes UI code and must change no Core output

| Row | Planned change | Assertions that report an output change | Expected new value |
| --- | --- | --- | --- |
| 3I-1 | `isLiveAtlasConcept` is added to `src/features/atlas/graph.ts`, and three surfaces count live concepts only: `topics.ts`, `src/designs/study-desk/atlas.ts` and `relation-editor.ts`. | No assertion of the witness. In the UI: `tests/dashboard/atlas-browser.js`, lines 249 to 284, pins the hints and the replacement of a deprecated concept. `tests/test-atlas-graph.js`, lines 720 to 727, pins that a deprecated record keeps its hints. | None in the Core. The two UI assertions keep their value. |

## 3. Phase 3, Track 3-III changes documents

| Row | Planned change | What it touches | Expected new value |
| --- | --- | --- | --- |
| 3III-1 | The text of `system/ARCHITECTURE.md` at lines 309 and 329 to 333 is corrected. | No canonical root, so `source_fingerprint` does not move. Phase 1 did not examine whether a generated output embeds the text of that file. | None, if the comparison of generated outputs before and after the track finds none. |
| 3III-2 | The comment at `src/features/atlas/domain-model.ts:11` is corrected. | No canonical root. | None in a generated output. |
| 3III-3 | ADR-025 is amended, or a new ADR is written, and the normative corpus names it. | `system/contracts` is a canonical root. `source_fingerprint` and `snapshot_id` move. The scenario recordings pin the content of that folder (`system/DEVELOPER.md`, lines 116 to 118). | A difference that no rule of the equivalence policy explains. Phase 3 needs a decision on how to compare before it starts this row. |

## 4. Phase 3, Track 3-II changes the topic-first overlay

Stage 1B evaluated the approved policy of `DECISION-RECORD.md` section 1 on the corpus at `CORE_BASE` and on the world of the witness at `R1_COMMIT`. The corpus record is `reconciliation/topic-first-overlay.json` with `reconciliation/topic-first-changes.json`; the record on the world of the witness is `reconciliation/witness-world-overlay-r1.json`. The policy is stated once in `tools/topic_first_policy.py`. Each row below is one planned change of Track 3-II. The assertions are named at `R1_COMMIT`, and section 5 gives their line numbers. The amendment of ADR-025 belongs to this track and is row 3III-3.

| Row | Planned change | Assertions that report an output change | Expected new value |
| --- | --- | --- | --- |
| 3II-1 | `_concept_domains` at `derive/projection/atlas_boards.py:246` returns `S ∪ H ∪ N ∪ M`, and `{"ungrouped"}` when that union is empty. | `_ni_interference`: the comparison of domain-board membership (line 1032), the manifest (lines 1008 to 1009), the fresh outputs (lines 1014 to 1016) and the published outputs (lines 1023 to 1025). `_ni_assert_fixture`: the memberships of the fixture (lines 1074 to 1075) and the publication check (line 1078). The controls `the concept changes domain board` and `another concept changes domain board` (lines 1331 to 1333 and 1337 to 1339). | In the world of the witness the memberships become `concept-expected-value`: `["machine-learning", "mathematics"]`, `concept-chain-rule`: `["mathematics"]`, `concept-variance`: `["ungrouped"]`. The domain templates `machine-learning`, `mathematics` and `ungrouped` change, and with them `manifest.json` and `manifest.identity.json`. On the corpus, 369 memberships replace 355; 14 are added on 6 domain boards and none is lost: `cross-domain` 1, `data-systems` 1, `machine-learning` 5, `mathematics` 1, `programming` 4, `systems` 2. No concept card changes. On the revisions of the witness, `add-secondary` reports nothing under both rules; `remove-secondary` and `clear-all` report `domain-board membership: /concept-expected-value/[1]`, `generated/atlas/templates/domain/machine-learning.canvas`, `generated/manifest.json: /atlas_boards/[3]/concept_count, /atlas_boards/[3]/sha256` and `published/atlas/templates/domain/machine-learning.canvas`. |
| 3II-2 | `_global_layout_domain` at `derive/projection/atlas_boards.py:254` returns the one Atlas domain to which `topics[0]` resolves through `repo.topics`, the thematic groups and `THEMATIC_GROUP_DOMAINS`, and the precedence of today when no single domain results. | `_ni_interference`: the comparison of the initial global grouping (line 1033), the manifest (lines 1008 to 1009), the fresh outputs (lines 1014 to 1016) and the published outputs (lines 1023 to 1025). `_ni_assert_fixture`: the initial group (line 1076) and the publication check (line 1078). The control `the concept changes initial group` (lines 1334 to 1336). | In the world of the witness `concept-expected-value` stays `mathematics`, because its first topic `topic-analysis-calculus` maps to `mathematics`; `concept-chain-rule` moves from `ungrouped` to `mathematics`; `concept-variance` stays `ungrouped`. `atlas/templates/global/atlas.canvas`, `manifest.json` and `manifest.identity.json` change. On the corpus, 64 concepts change group: 13 with a hint and 51 without one; 50 leave `cross-domain`; the fallback is used for no concept. Of the 160 cards that move, 50 are rescued from `cross-domain`, 14 move between domains, 42 move only because their group box moves, 25 move by an internal reflow only, 29 move by both, and 2 do not move. On the revisions of the witness, `promote` reports `generated/atlas/templates/global/atlas.canvas`, `generated/manifest.json: /atlas_boards/[8]/sha256`, `initial global grouping: /concept-expected-value` and `published/atlas/templates/global/atlas.canvas`; the other revisions report no change of group. |
| 3II-3 | `build_domain_catalog` at `derive/projection/atlas.py:83` receives the Atlas domains that the topics of the live concepts resolve to, at its three call sites `derive/projection/atlas_boards.py:300`, `derive/projection/manifest.py:304` and `derive/projection/atlas.py:201`. | The manifest comparison (lines 1008 to 1009) and the publication check (line 1078), through the rows of the catalog. No other assertion observes the catalog directly. | None in the world of the witness and none on the corpus, because every domain that a topic resolves to there already has a row. A domain that arrives through a topic gets its row: `reconciliation/topic-first-boundaries-r1.json`, world `future-domain-by-topic`, adds `medical-imaging` to membership, group and catalog. |

Under the policy the witness still reports nothing for a replayed call, and all 11 replay controls keep their report. For a committed revision, 20 of the 57 controls report a different difference for `remove-secondary`, `clear-all` and `promote`, and 1 of 57 for `add-secondary`; those controls name the manifest leaves `/atlas_boards/[3]` or `/atlas_boards/[8]` or the index of a domain membership of `concept-expected-value`, which the policy moves. Phase 3 updates them with the row that moves them.

## 5. Line numbers at the commit that closes R1

The line numbers of sections 1 to 3 are those of `WITNESS`, `4b67b859ae09b76c4d728ab533e350a3bf48ba8a`. The commit that closes R1, `086eaeb6ff48b82105ebef07d19dc9330ce39b1a`, changes 34 lines and replaces 3, all in `tests/test_concept_topics_revise.py`; the file has 1,499 lines at `WITNESS` and 1,530 at `R1_COMMIT`. The table gives both positions for every element that the register names. Section 4 already uses the column `R1_COMMIT`.

| Element | WITNESS | R1_COMMIT |
| --- | --- | --- |
| `_ni_observe` | 779 | 779 |
| `ledger` inside `_ni_observe` | 793 | 793 |
| `_ni_changed_paths` | 846 | 851 |
| `_ni_part` | 864 | 869 |
| `_ni_publication_problems` | 873 | 878 |
| `_ni_operations_problems` | 899 | 904 |
| `_ni_interference` | 970 | 986 |
| manifest comparison in `_ni_interference` | 992 to 993 | 1008 to 1009 |
| fresh-output comparison in `_ni_interference` | 998 to 1000 | 1014 to 1016 |
| published-output comparison in `_ni_interference` | 1007 to 1009 | 1023 to 1025 |
| domain-board membership comparison in `_ni_interference` | 1016 | 1032 |
| initial global grouping comparison in `_ni_interference` | 1017 | 1033 |
| `_ni_manifest_topics` | 1023 | 1039 |
| `_ni_assert_fixture` | 1028 | 1044 |
| relation status in `_ni_assert_fixture` | 1052 to 1053 | 1068 to 1069 |
| topics assertions in `_ni_assert_fixture` | 1055 to 1057 | 1071 to 1073 |
| domain memberships in `_ni_assert_fixture` | 1058 to 1059 | 1074 to 1075 |
| initial group in `_ni_assert_fixture` | 1060 | 1076 |
| publication check in `_ni_assert_fixture` | 1062 | 1078 |
| `_ni_assert_revision` | 1065 | 1081 |
| `_ni_assert_untouched` | 1086 | 1102 |
| `_ni_replace` | 1092 | 1108 |
| `_ni_corruptions` | 1101 | 1117 |
| control `the concept changes domain board` | 1309 to 1311 | 1331 to 1333 |
| control `the concept changes initial group` | 1312 to 1314 | 1334 to 1336 |
| control `another concept changes domain board` | 1315 to 1317 | 1337 to 1339 |
| `_ni_replay_corruptions` | 1323 | 1345 |
| `_ni_check_corruptions` | 1367 | 1398 |
| `test_topic_revision_changes_only_the_concept_topics` | 1394 | 1425 |
| `test_topic_revision_replay_and_stale_approval_change_nothing` | 1411 | 1442 |
| `test_topic_revision_witness_rejects_a_corrupted_observation` | 1467 | 1498 |

The commit changes the observation of the two ledgers in `_ni_observe`, the comparison of a committed revision in `_ni_operations_problems`, and adds two controls to `_ni_corruptions` and three to `_ni_replay_corruptions`. The negative controls rise from 63 to 68. The sealed run of `reconciliation/witness-world-overlay.json` and the sealed run of `reconciliation/topic-first-boundaries.json` were made at `WITNESS`; the runs at `R1_COMMIT` are `reconciliation/witness-world-overlay-r1.json` and `reconciliation/topic-first-boundaries-r1.json`.
