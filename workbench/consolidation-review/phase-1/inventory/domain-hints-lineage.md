# Lineage of `domain_hints`, and the three independent facets

- **Written by:** the Phase 1 session, on 2026-12-22, for Stage 1A, step 1A-2.
- **Trees read:** Core at `4b67b859ae09b76c4d728ab533e350a3bf48ba8a` (production code equal to `86124cfe8c33845ce9495f8f74c069b4fc8a430d`) and the UI at `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645`.
- **Method:** every line named below was read in those trees. The counts come from the published `generated/manifest.json` of the baseline pair, which the census of step 1A-1 found equal to what the code builds, except for its time stamp.
- **Paths:** Core paths are relative to `tools/learning_os/`. UI paths are relative to the root of the UI tree.

## 1. The six Core sites

| Number | Site | Role | What it does with the field |
| --- | --- | --- | --- |
| 1 | `app/handlers/atlas.py:741` | Where a hint is authored | `domain_hints` is one of the six fields that `concept.create` accepts (`_CONCEPT_CREATE_FIELDS_ORDERED`). |
| 2 | `derive/validation/registries.py:96-104` | Validation | `CONCEPT-DOMAIN-HINT`: every hint must match `DOMAIN_ID_RE` and must not be a reserved id. The rule checks the string as authored, so an alias such as `ml-systems` passes. |
| 3 | `derive/projection/manifest.py:304-314` | The domain catalog | `build_domain_catalog` receives the hints of live concepts beside the note buckets and the collection domains. A hint that resolves to a slug outside `ATLAS_DOMAINS` adds a row to `domains`. |
| 4 | `derive/projection/atlas.py:192-202` | The domain atlas page | `build_domain_atlas` collects `hint_domains` from live concepts and hands them to the same function, so `generated/domain-atlas.md` lists every domain that a hint names. |
| 5 | `derive/projection/atlas_boards.py:234-269` | The boards | `_resolved_concept_hints` resolves each hint through `resolve_domain_id`, drops what does not resolve and keeps the order. `_concept_domains` (line 246) unions the result with the note buckets and the module domains. That union is the membership of the domain boards. `_global_layout_domain` (line 254) takes the first resolved hint as the group on the global board. |
| 6 | `derive/projection/projection/records_knowledge.py:176-181` | The wire field | A concept record carries `domain_hints` only when the registry holds a non-empty list. The value is stripped, sorted and de-duplicated. It is not resolved. |

Sites 3, 4 and 5 resolve a hint before they use it. Site 6 and both inspector sites do not.

## 2. The wire field and its consumers

The producer is site 6. The wire type is `readonly domain_hints?: readonly string[]` at `src/contracts/generated/manifest.types.ts:281`.

| Consumer | Lines | What it reads | What it does |
| --- | --- | --- | --- |
| `src/features/atlas/inspector.ts` | 150 | `record.domain_hints` | The card of a deprecated concept shows `Domain hints: …`. |
| `src/features/atlas/inspector.ts` | 854 | `concept.record.domain_hints` | The definition of a live concept shows `Domain hints: …`. |
| `tests/dashboard/atlas-browser.js` | 249-284 | It patches `concept-bayes` with `['probability', 'statistics']`. | It pins that the inspector shows `Domain hints: probability · statistics` (LG-02). |
| `tests/test-atlas-graph.js` | 720-727 | A deprecated record. | It pins that `deprecatedRecord` keeps the `domain_hints` of a deprecated concept. |
| `app/handlers/reads.py::_domain_glance` | 61-89 | `manifest.domains` and the `domain_bucket` of each note. | It counts notes, crosswalks, shelves and entries for each domain. It never reads `domain_hints`. It depends on the field only through the catalog of site 3. |
| `src/features/atlas/browser.ts::conceptPlaces` | 26-52 | The domain catalog, the `domain_bucket` and the `concepts` of each note, and the `domain` of each shelf. | It builds the places of the Domain browse. A concept belongs to every domain of its linked notes. A concept without a linked note belongs to `ungrouped`. It never reads `domain_hints`. |
| `src/features/atlas/domain-model.ts::browsingDomains` | 73-88 | The `domain_bucket` and the `concepts` of each note. | It returns the union of the buckets over the linked notes of a concept. It never reads `domain_hints`. |
| `generated/domain-atlas.md` | Built at `derive/projection/atlas.py:166` | Note buckets, shelf domains and the resolved hints of live concepts. | The block "At a glance" lists each domain of the catalog with its counts. |

**Finding.** In the UI, `domain_hints` is shown in the inspector and nowhere else. No interface places a concept by its hints. The placement on the boards comes from the templates that Core generates at site 5.

**The wire list against the layout list.** The census of step 1A-1 finds 33 of the 80 hinted concepts whose wire list differs from the ordered layout list.

- 19 differ by alias folding. The wire list keeps `ml-systems`, `software` or `statistics`. The layout list resolves them to `systems`, `programming` or `mathematics`.
- 14 differ by order alone. The wire list is sorted and the layout list keeps the authored order, so the first element can differ. The first element of the layout list is the group of the concept on the global board.

## 3. Documentation drift

| Where | What the document says | What the code does | The phase that fixes it |
| --- | --- | --- | --- |
| `system/ARCHITECTURE.md:309` and `329-333` | The thematic placement of a source is its explicit metadata "plus canonical module/collection relationships, resolved once in the generated manifest". | `grouping.py:28-46` projects the authored `thematic_group_ids` of a source and nothing else. A module route or a shelf entry never changes that placement. Those relationships are published separately, as `indexes.source_to_modules`. | Phase 3, Track 3-III |
| `src/features/atlas/domain-model.ts:11` | The drawing placement "stays in `study-desk/atlas-model.ts`". | No file whose name starts with `atlas-model` exists under `src/`. Phase 1 did not determine where that placement is computed now. | Phase 2 |

## 4. Three facets that do not stand in for one another

| Facet | Fields | What Phase 1 verified |
| --- | --- | --- |
| Notes | `domain` and `domain_bucket` (`records_knowledge.py:106` and `:111`) | `domain` is the name of the deeper subject folder. `domain_bucket` is the first folder under `knowledge/notes/`, resolved through `resolve_domain_id`, or `cross-domain`. Of 167 notes, 19 have the two values unequal: the bucket folds `dataframe-ops`, `dataframe-semantics`, `skrub` and `stratum` into `data-systems`. An unlinked note is reachable: `conceptPlaces` counts every note in its bucket and its folder (`browser.ts:35-40`). It gives no concept a membership. Of 167 notes, 32 are unlinked. |
| Sources | `thematic_group_ids` and `topics` | The groups are authored on the source (`grouping.py:28-46`). `topics` is sparse by design: ADR-009 says that topics "are seeded on use, not in bulk". Of 431 sources, 416 carry groups and 42 carry topics, with 132 assignments. |
| Collections | `ATLAS_COLLECTION_DOMAIN` (`derive/projection/atlas.py:104-115`), authored curation and repeated placements | The `domain` of a collection record comes from that table, with `cross-domain` as the default (`derive/projection/projection/records_library.py:193`). The sources on a shelf are authored in the collection file. A source can be placed more than once: of 210 sources on a shelf, 22 are on more than one shelf, and 136 are also routed by a module. None of these placements changes the groups of the source. |

## 5. Checks of the reference rules

The census ran `check_references` and `check_registries` of the validator on both trees. Each reported no issue at all. In particular, it reported no `REF-TOPIC`, no `REF-TOPIC-DOMAIN` and no `CONCEPT-DOMAIN-HINT`.
