# Classification contract

- **Written by:** the Phase 1 session, on 2026-12-22, for Stage 1A, step 1A-3.
- **Purpose:** to state which facts about a concept are different facts, what a change to one of them may touch, and which states of a concept must be counted separately. Phase 2 and Phase 3 build on this file.
- **Trees read:** Core at `4b67b859ae09b76c4d728ab533e350a3bf48ba8a` (production code equal to `86124cfe8c33845ce9495f8f74c069b4fc8a430d`) and the UI at `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645`.
- **Where the figures come from:** `reconciliation/concept-provenance.json`, unless a sentence names another file. Core paths are relative to `tools/learning_os/`.
- **Status:** a record of what the code does today and of the rules that the approved decisions impose. It changes no contract, no schema and no ADR.

## 1. Predicates that cannot stand in for one another

Each row is a different fact. None of them can be read off another one.

| Predicate | Where it lives | The fact it states | What it does not state | Figures of the corpus |
| --- | --- | --- | --- | --- |
| `concept.topics` | The concept record in `knowledge/concepts.yaml` | What a concept is about, as an ordered list. The first topic is the primary topic. | Where the concept is taught. Where its notes are filed. | 162 of 162 live concepts have at least one topic. They hold 277 topic assignments and use 35 of the 38 topics. |
| `thematic_groups` | `curriculum/thematic-groups.yaml` | The identity and the display order of the eight thematic groups. | An Atlas domain. | 8 groups. |
| `THEMATIC_GROUP_DOMAINS` | `derive/projection/atlas.py:31-40` | The Atlas domains of one thematic group. | The group of a domain. The table points one way and loses information: `thematic-group-mathematics` and `thematic-group-optimization` both map to `mathematics`. | 8 groups map to 7 domains. |
| `module_concept_edges` | `manifest.json`, built at `projection/atlas.py:106-143` | That a module teaches a concept, with the evidence for it. The evidence is a stage or a knowledge node. | What the concept is about. | 172 edges. 133 concepts have at least one and 29 have none. |
| The note bucket of a concept | The `domain_bucket` of each note that links the concept, read at `projection/atlas_boards.py:183-194` | Where the notes that explain a concept are filed. | What the concept is about. | 152 concepts have at least one linked note with a bucket and 10 have none. |
| `_concept_domains` | `projection/atlas_boards.py:246` | On which domain boards a concept has a card. | The group of the concept on the global board. | 355 pairs of concept and domain today. |
| `_global_layout_domain` | `projection/atlas_boards.py:254` | The one group of a concept on the global board. | On which domain boards the concept has a card. | 50 concepts are in the group `cross-domain`. |
| `domain_hints` | The concept record in `knowledge/concepts.yaml` | An affinity to a domain that an author chose for a concept. The list is ordered. | A topic. A group. The topics of a concept are never derived from its hints. | 80 of 162 concepts carry hints and 34 of them carry more than one. |

**The rules that follow from the table.**

1. A topic is not a domain. A topic names a thematic group, and the group names Atlas domains through `THEMATIC_GROUP_DOMAINS`. The identifier of a topic is never used as a domain.
2. A thematic group is not a domain. Two groups can share one domain, so a domain cannot be turned back into one group.
3. Teaching a concept is not knowing what it is about. `module_concept_edges` is built from stages and knowledge nodes. It takes nothing from `concept.topics`.
4. A hint is not a topic. `domain_hints` is kept as authored metadata. No code derives topics from hints.
5. Membership and grouping are two different rules. A concept can be on several domain boards. It has exactly one group on the global board.

## 2. Two readings of one field

The concept record publishes `domain_hints` at `projection/records_knowledge.py:176-181`. The published list and the list that the boards use differ for 33 of the 80 hinted concepts.

- The published list is sorted and keeps the hint as it was authored. The board list keeps the authored order and resolves an alias.
- 19 concepts differ by an alias. `concept-agent-computer-interface` has the hints `software` and `machine-learning`. The published list is `machine-learning, software`. The board list is `programming, machine-learning`. Its group on the global board is `programming`.
- 14 concepts differ by the order alone. `concept-condition-number` has the hints `mathematics` and `machine-learning`. The published list is `machine-learning, mathematics`. Its group on the global board is `mathematics`, because the boards use the first authored hint.

An interface must therefore not read the group of a concept off the published list.

## 3. The invariants of noninterference

Each invariant states what a change may touch and what it may never touch. The last column names where the rule is visible in the code or where a test pins it.

| Number | Invariant | Where it is visible |
| --- | --- | --- |
| N1 | Only the operation `concept.topics.revise` writes the topics of a concept. The operation `concept.create` sets them when it creates a record. No change to a module, a unit, a stage, a note, a source or a canvas writes them. | The only code that writes the topics of a concept is `app/handlers/atlas.py`, at lines 1098, 1163 and 1343. |
| N2 | A revision of the topics of one concept changes the `topics` of that concept and no other authored record. | `test_topic_revision_changes_only_the_concept_topics`, at `tests/test_concept_topics_revise.py:1394`. |
| N3 | The topics of a concept never create a curriculum edge and never create a relation. The edges come from stages and knowledge nodes. The relations come from `knowledge/concept-relations.yaml`. | `projection/atlas.py:106-143`. The function receives the concept registry only to know which identifiers exist (`projection/atlas.py:125`). |
| N4 | Under the rule that stands today, the topics of a concept take no part in the membership of the domain boards and no part in the group on the global board. | `projection/atlas_boards.py:234-269` reads hints, note buckets and module domains. It does not read `topics`. |
| N5 | A call that commits nothing changes no ledger and no receipt. Such a call is a replay or a refusal. | `_ni_operations_problems`, at `tests/test_concept_topics_revise.py:899`. |
| N6 | Every live concept has exactly one card on the global board. | `projection/atlas_boards.py:553-584` puts every concept into one group and writes one card for each. |
| N7 | A source keeps its own thematic groups. A module that routes the source and a shelf that holds it do not change them. | `projection/grouping.py:28-46`. |
| N8 | `domain_hints` stays an authored field. It stays in the schema and in the inspector. | `derive/validation/registries.py:96-104` and `src/features/atlas/inspector.ts:150` and `:854`. |

The approved policy of Phase 3, Track 3-II changes N4 on purpose. From then on, the topics of a concept are one source of its membership and the first source of its group. N1, N2, N3, N5, N6, N7 and N8 stay as they are.

## 4. The five states of a concept

The five states are counted separately. A concept can be in more than one of them at the same time, so the counts must not be added to obtain the number of live concepts.

| State | Definition | How it is counted | In the corpus | Example |
| --- | --- | --- | --- | --- |
| `unassigned` | A live concept that has no topic. | A live concept whose ordered list of topics is empty. | 0 concepts. | The corpus has none. |
| `ungrouped` | A live concept whose membership is the fallback, because it has no hint, no note bucket and no module domain. | A live concept whose board membership is `ungrouped` alone. | 0 concepts. | The corpus has none. |
| `cross-domain` | A concept that belongs to more than one domain. It is a real destination and not a fallback. It is counted in two ways. | A live concept whose group on the global board is `cross-domain`. Separately, a live concept that is a member of the domain board `cross-domain`. | 50 concepts are in the group. 42 concepts are members of the board. 41 concepts are both. | `concept-adam-optimizer`. It has no hint. Its notes are filed under three buckets: `cross-domain`, `machine-learning` and `systems`. Its group today is `cross-domain`. |
| `deprecated` | A concept that the registry marks as deprecated. | A concept record with `deprecated` set. | 0 concepts. | The corpus has none. |
| `missing-reference` | A concept that names something that does not exist: a topic that is not in the vocabulary, a topic whose domain is not a known group, or a replacement that is not a concept. | The validator reports `REF-TOPIC`, `REF-TOPIC-DOMAIN` or `REF-REPLACED-BY`. | 0 concepts. The validator reports none of the three. | The corpus has none. |

**What the census also found about the three sources of a membership.** Every concept of the corpus has a hint, a note bucket or a module domain. No concept has only a hint and no concept has only a module domain. The table gives the number of concepts for each combination.

| Has a hint | Has a note bucket | Has a module domain | Concepts |
| --- | --- | --- | --- |
| no | yes | no | 12 |
| no | yes | yes | 70 |
| yes | no | yes | 10 |
| yes | yes | no | 27 |
| yes | yes | yes | 43 |

The combination of no hint, no note bucket and only a module domain does not occur in the corpus. Phase 3 must therefore cover it with a synthetic case. Stage 1B does so in step 1B-2.
