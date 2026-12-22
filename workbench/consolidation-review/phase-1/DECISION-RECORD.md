# Decision record of Phase 1

- **Written by:** the Phase 1 session, on 2026-12-22, at the end of Stage 1B.
- **Status:** a record for review. It records a policy that the plan approved and that Stage 1B verified by reading and by comparison. No line of the policy is implemented in a repository. Phase 2 and Phase 3 are not released.
- **Purpose:** a later session that writes the handoff of Phase 2 or of Phase 3 finds here the policy of Track 3-II, what Stage 1B found at its boundaries, and the decisions of the reviews and of Aram that bind those phases. Such a session has no working memory of this campaign.

## Names used in this record

Paths are relative to the folder `semestercontext`, unless a table of the Phase 1 folder says otherwise.

| Name | Path |
| --- | --- |
| `PHASE-3.md` | `outputs/2026-12-21-architecture-consolidation-plan/PHASE-3.md`, the plan of Phase 3. Lines 36 to 39 state the policy of Track 3-II. |
| `REVIEW-DECISIONS.md` | `outputs/2026-12-21-architecture-consolidation-plan/REVIEW-DECISIONS.md` |
| Baseline Core tree | `outputs/2026-12-21-final-consolidation/repository` |

## 1. The policy of Track 3-II

Track 3-II changes two things in the Atlas. The first is the set of domain boards on which a concept appears. The second is the group in which the concept is first placed on the global board. `PHASE-3.md`, lines 36 to 39, states the policy in three points. This section records each point, its reason and the evidence of Stage 1B for it. `tools/topic_first_policy.py` states the policy once, as campaign-local code, and the three comparisons of Stage 1B use that file.

### 1.1 Membership on the domain boards

- **Decision.** A concept appears on the domain boards of `S ∪ H ∪ N ∪ M`. When that union is empty, the concept appears on the board `ungrouped` alone.
- **The four sets.** `S` is the set of Atlas domains that the topics of the concept resolve to. A topic resolves through its thematic group in `sources/topics.yaml` and through the table `THEMATIC_GROUP_DOMAINS` in `derive/projection/atlas.py`. `H` is the set of the resolved `domain_hints` of the concept. `N` is the set of the folders of the notes that link the concept. `M` is the set of the Atlas domains of the modules that teach the concept.
- **Reason.** The topics of a concept are its classification in the vocabulary of the corpus. Until now they took no part in the Atlas (ADR-025). The three other sets describe where a concept is used, and they stay. The union adds and never removes.
- **Evidence.** On the corpus at the production baseline, the 162 live concepts have 355 memberships under the rule that stands today and 369 under the policy. 14 memberships are added, on 6 domain boards: 5 on `machine-learning`, 4 on `programming`, 2 on `systems`, 1 on `cross-domain`, 1 on `data-systems` and 1 on `mathematics`. No membership is lost. The record is `reconciliation/topic-first-overlay.json`, and `reconciliation/topic-first-changes.json` holds one row for each concept.

### 1.2 The first group on the global board

- **Decision.** A concept is first placed in the group of the Atlas domain of its first topic. The first topic is the first one in the order in which the concept lists its topics. The identifier of a topic is never read as the name of a domain. It is resolved through the vocabulary of the topics, then through the thematic groups, then through `THEMATIC_GROUP_DOMAINS`.
- **The fallback.** When the first topic gives no single domain, the group is found by the precedence that stands today: the first resolved hint, then the one folder of the linked notes, then the one Atlas domain of the modules, then `cross-domain` when there is more than one folder or more than one domain, then `ungrouped`. The first topic gives no single domain in four cases. The concept has no topic. The first topic is not in the vocabulary. Its thematic group has no entry in `THEMATIC_GROUP_DOMAINS`. Its group maps to more than one domain.
- **Reason.** The first topic is the primary classification of a concept. A concept keeps exactly one card on the global board under the policy, so no concept is lost by the fallback.
- **Evidence.** Under the policy, 64 concepts change group on the corpus: 13 that carry a hint and 51 that carry none. 50 concepts leave `cross-domain`. The fallback is used for no concept of the corpus. The causes of the 160 cards that move are in section 2 of `REPORT.md`.

### 1.3 The catalog of domains

- **Decision.** The builder of the catalog of domains, `build_domain_catalog`, receives the Atlas domains that the topics of the live concepts resolve to. It receives them beside the folders of the notes, the domains of the shelves and the hints of the live concepts. The builder is called in three places: `atlas_boards.py`, `manifest.py` and `atlas.py`.
- **Reason.** A domain that a topic resolves to must have a row in the published catalog. A consumer that reads the rows of the catalog would otherwise miss a domain board that exists.
- **Evidence.** No domain that a topic of the corpus resolves to lies outside the catalog. A domain of the future, `medical-imaging`, receives a row when it arrives through a hint and when it arrives through a topic. The record is `reconciliation/topic-first-boundaries.json`.

### 1.4 What the policy leaves as it is

- `domain_hints` stay in the canonical data and keep their part in the membership and in the fallback. The residual hints R0 to R7 are not adjudicated, and no canonical migration takes place.
- The placement of the cards is not changed. The functions that pack the groups and that wrap the columns keep their code. The cards move because their group or their board changes, not because the packing changes.
- Every live concept keeps exactly one card on the global board. The content of no card changes.
- The boards of the other kinds do not change. No template for a semester, a module, a lecture or an exam changes on the corpus, and no value under `indexes`, `module_concept_edges`, `domains` or `records` of the manifest changes.

## 2. What Stage 1B found at the boundaries

The corpus has one state only: every live concept that has a topic has a topic in a group that maps to one Atlas domain. The other cases were therefore built as synthetic worlds. Each world is the world of the witness, `tests/test_concept_topics_revise.py::_ni_world`, with one change. In every world the concept watched is `concept-variance`, the concept of that fixture that has no topic. The tool is `tools/topic_first_boundaries.py`, the record is `reconciliation/topic-first-boundaries.json`, and all fourteen worlds behave as the handoff requires.

| World | The one change | Membership under the policy | Group under the policy | Group today | What the validator reports |
| --- | --- | --- | --- | --- | --- |
| No topic and nothing else | None | `ungrouped` | `ungrouped` | `ungrouped` | Nothing |
| One hint | `domain_hints: [systems]` | `systems` | `systems` | `systems` | Nothing |
| One folder of notes | A note that links the concept lies in `data-systems` | `data-systems` | `data-systems` | `data-systems` | Nothing |
| The module only | The module teaches the concept | `mathematics` | `mathematics` | `mathematics` | Nothing |
| A hint and a folder of notes | The two rows above together | `data-systems`, `systems` | `systems` | `systems` | Nothing |
| A folder of notes and the module | The two rows above together | `data-systems`, `mathematics` | `data-systems` | `data-systems` | Nothing |
| Two folders of notes | One note in `data-systems` and one in `systems` | `data-systems`, `systems` | `cross-domain` | `cross-domain` | Nothing |
| An empty list | `topics: []` | `ungrouped` | `ungrouped` | `ungrouped` | Nothing |
| An unknown topic | A topic that the vocabulary does not hold | `ungrouped` | `ungrouped` | `ungrouped` | `REF-TOPIC` |
| An unknown first topic | An unknown topic, then `topic-deep-learning` | `machine-learning` | `ungrouped` | `ungrouped` | `REF-TOPIC` |
| A group without a domain | A topic in a group that `THEMATIC_GROUP_DOMAINS` does not list | `ungrouped` | `ungrouped` | `ungrouped` | Nothing |
| A domain of the future, by a hint | `domain_hints: [medical-imaging]` | `medical-imaging` | `medical-imaging` | `medical-imaging` | Nothing |
| A domain of the future, by a topic | A topic in a group that maps to `medical-imaging` | `medical-imaging` | `medical-imaging` | `ungrouped` | Nothing |

Three readings of the table matter for Phase 3.

1. The fallback has the order that the handoff requires. A hint comes before the folder of the notes, and the folder of the notes comes before the module. More than one folder or more than one domain gives `cross-domain`. Nothing else gives `ungrouped`.
2. An unknown topic is an error of validation, and the concept is not dropped. The loader keeps the concept, the topic resolves to no domain, and the card stays on the global board. When the unknown topic is the first one, the membership comes from the known topics and the group comes from the fallback.
3. A topic in a group without an entry in `THEMATIC_GROUP_DOMAINS` is reported by no validator code. The concept is `ungrouped` under the rule of today and under the policy. That is a silent state today, and the policy does not make it worse.

The last world of the table needs a line of code that does not exist yet. The mapping of the group `thematic-group-medical-imaging` to the domain `medical-imaging` was placed in the table `THEMATIC_GROUP_DOMAINS` for the time of that one observation and removed afterwards. A domain that arrives through a hint needs no code, because the catalog accepts every well-formed slug.

In every world the catalog holds each domain of a membership and of a domain board, with one exception that stands today. The board `ungrouped` exists when a concept is ungrouped, and the catalog has no row for it. The docstring of `build_domain_catalog` says that `ungrouped` is a state of presentation and not a domain. Phase 1 recorded this and changed nothing.

## 3. Decisions of Stage 1B

Each decision was made by the Phase 1 session. Each has its reason, so that a reviewer can dispute it.

| Number | Decision | Reason |
| --- | --- | --- |
| B-1 | The policy is stated once, in `tools/topic_first_policy.py`. The comparison on the corpus, the boundary check and the evaluation on the world of the witness import that file. | Three copies of one rule would drift. The register and the boundary check must describe the same rule. |
| B-2 | The comparison on the corpus builds every generated output twice in one process, once with the code as it stands and once with the policy in place of two board functions and of the builder of the catalog. | Only a complete build gives the exact list of outputs that Track 3-II changes. The register needs that list. |
| B-3 | The comparison of the corpus counts the manifest and its identity file on their own. The figure named other outputs leaves both out. | Both files change with the catalog of the boards in any case. Counting them among the other outputs would hide a change that matters. |
| B-4 | The comparison on the corpus ran with the baseline Core tree as its root. The boundary check and the evaluation on the world of the witness ran with the code of the candidate tree at `4b67b859`. | The handoff names the baseline for the first. The helpers of the witness exist only in the candidate tree, and its production code equals that of the baseline. |
| B-5 | The synthetic worlds were built under `SCRATCH`, each from the world of the witness. | The handoff requires that no world lies in either tree. |
| B-6 | The figure of 7 disclosed layout conflicts stays in the record, and its relation to the probe's `clean_conflicts: 0` is recorded in `reconciliation/merge-simulation.md`. A campaign-local probe reproduces exactly 7 conflicts on a partially edited Global board; it is recorded as a probe result, not as proof of the original simulation input. | The probe measures clean merges and never counts the conflicts of its moved-card trials. The figure of the plan is reproducible, and discarding it would hide the limit of Qualification B. |
| B-7 | The silent state of a group without a domain was recorded and not repaired. | Phase 1 changes no Core code, and the state loses no concept. The handoff of Phase 3 decides whether Track 3-II adds a warning of the validator for it. |
| B-8 | Sections 4 and 5 of the witness-impact register were written after Stage 1B and after the commit that closes R1. | Section 4 needs the values that Stage 1B reproduces. Section 5 needs the line numbers at that commit. |

## 4. The baseline that this record is bound to

The policy was verified against one state of the corpus. A comparison that starts from another state must say so.

| What | Value |
| --- | --- |
| `CORE_BASE`, the production baseline of Core | `86124cfe8c33845ce9495f8f74c069b4fc8a430d` |
| `UI_BASE`, the production baseline of the UI | `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645` |
| The canonical snapshot of that state | `sha256:cde36cb8e5bc47ecc7398ff9171e3ee1a6553cc842f005b8a48af46d680dee36` |
| The revision of the census run on the baseline tree | `86124cfe8c33845ce9495f8f74c069b4fc8a430d` |
| The revision of the census run on the candidate tree | `4b67b859ae09b76c4d728ab533e350a3bf48ba8a` |
| The revision of the tree of the comparison on the corpus | `86124cfe8c33845ce9495f8f74c069b4fc8a430d` |
| `R1_COMMIT`, the candidate tip after step 3 | `086eaeb6ff48b82105ebef07d19dc9330ce39b1a` |

The two census runs give the same 162 concept records and the same figures. `PHASE-1A-SEAL.json` records both runs. `WITNESS` remains `4b67b859ae09b76c4d728ab533e350a3bf48ba8a`, the witness commit that the review accepted. `R1_COMMIT` changes one test file and no output; it is the base on which Phase 2 builds.

## 5. Decisions that bind Phase 2 and Phase 3

The rows below are copied without a change from the table of `REVIEW-DECISIONS.md`. A row is here when its column `Binds` names Phase 2, Phase 3, every later phase or every phase. Rows that bind Phase 1 alone are not here. The numbers are those of that file.

| Number | Decision | Source | Binds |
| --- | --- | --- | --- |
| 1 | The corrected Phase 0 witness is accepted. `4b67b859ae09b76c4d728ab533e350a3bf48ba8a` is the corrected `witness_commit_sha`. `86124cfe8c33845ce9495f8f74c069b4fc8a430d` remains the production baseline of Core. The empty review marker is never a base to build on. | Review 3 | Every later phase |
| 3 | Phase 2 is conditional. It is not released until the reviewer has inspected and accepted the comparison infrastructure: `REVIEW-PACKET.md`, the equivalence policy revision 3, the comparison tool and its controls, the benchmark records and the protection evidence. The reviewer has not yet executed or inspected these in full. | Review 3 | Phase 2 |
| 4 | Phase 2 changes production code, so `code_identity` will change for a good reason, beside the source revision and the digest of the manifest. The comparison must tell an identity change that is correctly derived from a regression in behavior. | Review 3 | Phase 2 |
| 5 | Production deployment is not authorized. | Review 3 | Every later phase |
| 7 | R2, the growth of the test infrastructure. The witness file has about 1,500 lines. No later finding may become another hundred lines of custom test infrastructure. | Review 3 | Every later phase |
| 8 | R3, the strength of the witness in Phase 3. Phase 3 will change some of what the witness pins on purpose. It must update the exact expected results. It must never exclude a group of artifacts, such as the Atlas files, from the comparison as a whole. | Review 3 | Phase 3. Phase 1 prepares the list of what Phase 3 may change. |
| 10 | Equivalence policy revision 2 is accepted in substance, with one restriction. Every revision and every derived hash is checked against the actual state. No whole `_generated` object and no identity file is ignored. The code identity is checked correctly for later refactorings. Revision 3 implements the restriction and awaits confirmation under number 3. | Review 1 | Phase 2 |
| 11 | The defect at `relation-editor.ts:275-280` is reproduced immediately before the Phase 3 implementation. Phase 1 is not extended for it. | Review 1 | Phase 3 |
| 13 | Hosted CI is not run again for the baseline, and the baseline campaign is not reopened. | Review 3 | Every later phase |
| 14 | After each phase, the state of the campaign is published to the review branch `review/knowledge-centric` without starting CI, so that it can be peer reviewed. | Aram | Every phase |

### Standing limits

These three limits are copied without a change from `REVIEW-DECISIONS.md`.

- The production baseline is Core `86124cfe8c33845ce9495f8f74c069b4fc8a430d` and UI `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645`.
- The baseline pair under `outputs/2026-12-21-final-consolidation/` is read-only.
- Nothing leaves the machine except read-only queries of GitHub and pushes to the review branch.
- A forced push is never covered by number 14 alone. Each phase needs its own decision by Aram, as number 15 gives for Phase 1.

## 6. Limits of this record

- The policy was compared with the rule of today. It was not implemented, so no test of a repository runs it.
- The corpus has no concept without a topic, no concept with a hint only and no concept with a module only. Those cases rest on the synthetic worlds of section 2.
- Phase 1 did not recover the working board of the original simulation behind the 7 disclosed conflicts that `PHASE-3.md` names for its Qualification B. `reconciliation/merge-simulation.md` shows that the probe's `clean_conflicts: 0` measures an unedited board and reproduces exactly 7 conflicts on a partially edited Global board with one user-authored text card; the original input is not recovered.
