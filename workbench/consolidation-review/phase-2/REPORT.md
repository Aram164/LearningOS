# Phase 2 Report: Behavior-Preserving Consolidation of Equivalent Rules

**Written by:** the Phase 2 session, `2026-12-22` (`2026-12-22T02:40:00Z` / `03:40 CET`).  
**Result:** All four behavior-preserving consolidation slices (`2B-1`, `2B-2`, `2C-1` on Core `consolidation/knowledge-centric` @ `d4060954557a226d1e19290a3e2a642a3e1d8705`; `2E-1` on UI `consolidation/knowledge-centric` @ `db61f240a74a8ba530ca79138165afcb3479f739`) landed cleanly with **zero behavioral, count, layout, schema, or wire diffs** (`local_parity: VERIFIED`, `upstream_qualification: QUALIFICATION_PENDING`). Review-branch publication on `review/knowledge-centric` is paused awaiting Aram's explicit lease-limited forced-push authorization referencing `e2a2ad759c85c6a9b907031b4525506af97fcd12`.

All paths below are relative to `outputs/2026-12-21-architecture-consolidation-campaign/PHASE-2/` unless prefixed with `../PHASE-0/`, `Core:`, or `UI:`.

---

## 1. Entry Verification & Review 4 `F2` Policy Alignment (`2A-1`)

- Verified `../PHASE-0/BASELINE-SEAL.json`, `../PHASE-1/PHASE-1A-SEAL.json`, `../PHASE-1/PHASE-1B-SEAL.json`, candidate starting tips (Core `086eaeb6ff48b82105ebef07d19dc9330ce39b1a`, UI `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645`), `.venv` link, and baseline protection (`evidence/2A-1/entry-check.txt`, `evidence/2A-1/p0_0g_final_state.log`).
- Preserved frozen `../PHASE-0/tools/diff_outputs.py` (`459` lines, SHA-256 `e391a1d148918ff21a87be66bfded95627479381b63cc8b5b934e350bb0906cc`) and `../PHASE-0/tools/diff_outputs_controls.py` (`350` lines, SHA-256 `dcba5f4bedb078ffed6215d90d2fca6b2e50ac0df028efd1d0acc0f16ce36e91`) untouched.
- Copied prior Revision 3 `../PHASE-0/verification/equivalence-policy.json` (SHA-256 `38797c2947b07793726636107beaf7da2146503e9aa2eb77ebdc017711623675`) to `../PHASE-0/evidence/determinism-corrective/previous-comparator/equivalence-policy.json` (+ `.sha256`), applied the Review 4 `F2` documentation alignment (removing `/source_revision` so only `manifest.json` `/_generated/source_revision` and `manifest.identity.json` `/manifest_sha256`, `/code_identity`, `/runtime_digest` are documented; SHA-256 `28df57e327faadcbacf934d81a32099836697fade64ab0fe0f6ed9f4a12b7a7c`), and re-ran `diff_outputs_controls.py`: `34/34` controls passed (`evidence/2A-1/diff-outputs-controls.json`).
- Recorded all slice mappings and `expected_behavior_change: []` in `inventory/extraction-ledger.json`.

---

## 2. Landed Consolidation Slices (`2B-1`, `2B-2`, `2C-1`, `2E-1`)

| Substep | Repository & Commit | Scope | Focused Verification |
| --- | --- | --- | --- |
| `2B-1` | Core `1eb515c6996dc14ef46f0c0261e0834061dde261` | Bound `Core: tools/learning_os/derive/projection/concepts.py` `PREREQ_TYPES` to `learning_os.domain.vocabulary.PREREQUISITE_RELATIONS` via explicit export annotation (`tuple[str, str]`, preserving `derive/projection/__init__.py:26,46` and strict `mypy`). | 8 Core static gates exit `0`; `tests/test_atlas_boards.py` `87 passed` (side audit `OK`, `2` processes; `evidence/2B-1/`). |
| `2B-2` | Core `c99c330eab6a68a91e9f1d3d805581bf5c363b57` | Migrated all 8 exact-match `is_active` sites (`canvas.py:78,130,169`, `concepts.py:91,227,340`, `atlas_boards.py:149`, `registries.py:154`) to `learning_os.domain.relations.is_active`; added 7-state parameterized boundary matrix test (`_ABSENT`, `"active"`, `"retracted"`, `"vetoed"`, `None`, `""`, `"archived-unknown"`) in `tests/test_concept_graph.py`. Preserved `is_decorated`, history views, and mutation/deletion guards. | 8 Core static gates exit `0`; `tests/test_concept_graph.py` `13 passed` (side audit `OK`, `1` process); `tests/test_atlas_boards.py` `87 passed` (side audit `OK`, `2` processes; `evidence/2B-2/`). |
| `2C-1` | Core `d4060954557a226d1e19290a3e2a642a3e1d8705` | Added independent literal `("requires", "builds-on")` and directional/retracted oracle in `tests/test_atlas_boards.py`; added Core/UI relation semantics set-parity test against `UI: src/features/atlas/graph.ts` (`STRICT_RELATION_TYPES`, `SEMANTIC_RELATION_TYPES`, active traversal maps vs `historyEdges`, zero runtime subprocesses) in `tests/test_contract_differential.py`. | 8 Core static gates exit `0`; `tests/test_atlas_boards.py` `88 passed` (side audit `OK`, `2` processes); `tests/test_contract_differential.py` `5 passed, 1 skipped` (side audit `OK`, `1` process; `evidence/2C-1/`). |
| `2E-1` | UI `db61f240a74a8ba530ca79138165afcb3479f739` | Ran pre-edit 9-boundary differential (`equal: true`, `mutated_store: false`, `evidence/2E-1/pre-edit-differential.json`). Implemented `buildDomainReadModel`, `shelfCardinality`, `DomainReadModel`, `DomainReadStore`, `DomainGroupRow`, `ShelfCardinality` in `UI: src/features/atlas/domain-model.ts` and fixed `:11` doc comment. Repointed `UI: src/features/atlas/domains.ts` and `UI: src/designs/study-desk/atlas-notes.ts`, reusing `noteRoleOf`, `noteAuthorOf`, `noteRoleLabel`, `noteTitle`, `noteProse` from `notes-organization.ts` while keeping `AUTHOR_LABELS` (`'User authored'` vs `'My note'`) separate. Rebuilt deterministic `plugin/main.js`. | `npm run build`, `check:code`, `contract:check`, `check:parity`, `check-host-surface.mjs`, `check-build.mjs`, `test:atlas-graph`, `test:atlas-boards`, `test:manifest-store-indexes`, and dashboard suites `domain-atlas`, `study-desk-notes-view`, `atlas-browser` passed (`127` assertions, exit `0`, `179` reachable TS modules, `0` cycles, deterministic `167`-module bundle; `evidence/2E-1/`). |

---

## 3. Formal Deferrals & Retired-Duplicate Proof (`2F-1`)

- Audited all Core and UI call sites via `git grep` (`evidence/2F-1/retired-caller-audit.txt`) and recorded `inventory/retired-implementations.json`:
  - `0` remaining unconsolidated `PREREQ_TYPES` tuple literals outside `domain/vocabulary.py`.
  - `0` remaining exact-match `row.get("status", "active") == "active"` duplicates in `derive/`.
  - `0` remaining duplicated `domainIndex` / `buildDeskDomainIndex` / `shelfCounts` / `roleOf` / `authorOf` / `roleLabel` / `title` / `prose` implementations or `study-desk/atlas-model.ts` references in UI.
  - Formally `DEFERRED`: `source_to_modules` (`library.py:106` vs `projection/indexes.py:63-92`) and double `build_atlas_boards` (`manifest.py:342` vs `outputs.py:110`) remain untouched.

---

## 4. Differential Parity, Witness Continuity & Baseline Protection (`2G-1`, `2G-2`)

- **Review 4 `F1` clean-worktree gate:** Logged empty `git --no-optional-locks status --porcelain` on both candidate Core (`d4060954`) and candidate UI (`db61f240`), plus both `BASE` trees, immediately before and after differential runs (`evidence/2G-1/f1-pre-clean.txt`, `evidence/2G-1/f1-post-clean.txt`).
- **Inherited Phase 0/Phase 1 witness (`tests/test_concept_topics_revise.py`):** `16 passed in 39.44s` at `d4060954` (`86` processes, side audit `OK`, `evidence/2G-1/witness/`).
- **Full-output differential (`../PHASE-0/tools/diff_outputs.py`):** `349` outputs per side (`86124cfe` vs `d4060954`), `0` added, `0` removed, `0` unverified, `0` blocking (`evidence/2G-1/diff-outputs/diff.json`). Exactly `2` metadata files changed across `3` explained leaves:
  - `manifest.json` `/_generated/source_revision`: `86124cfe...` -> `d4060954...` (`explained: true`).
  - `manifest.identity.json` `/code_identity`: `bd051789b94b230b8adb290ebc211b485b0df762b3e5a1c6ee170e1de5bf5d27` -> `cb81dc716d08ec846d53ec91f2134ea3c5a7776ae88b9cc9d2a78f01e0c8789a` (`explained: true`, independently recomputed per side).
  - `manifest.identity.json` `/manifest_sha256`: `explained: true`.
  - All `347` remaining outputs (all `309` Atlas templates/cards, reports, Canvas, backlinks) are byte-identical.
- **Repository world comparator (`Core: tools/compare_world.py`):** On `../PHASE-0/worlds/synthetic-rich`, exited `0` (`identical: true`, `semantic.equal: true`, `differences: []`, `contract.accepted: true`, `work_dir_exists=no`, `evidence/2G-1/compare-world/report.json`).
- **Baseline & live-environment protection (`evidence/2G-2/`):** `p0_0g_final_state.sh` confirmed `0` regular files newer than `READONLY-MARKER` on both `BASE` trees (`18,041` Core entries, `1,213` UI entries); live checkouts, installed plugins, hooks, and `boards/atlas/` remain untouched.

---

## 5. Limits & Open Items

1. **Local `test_full_scale_core_manifest` skip:** In `tests/test_contract_differential.py`, `test_full_scale_core_manifest` skipped locally because `generated/manifest.json` is absent in the candidate Core worktree (it runs in upstream CI after `tools/generate.py`).
2. **UI `node_modules` symlink:** Candidate UI uses a gitignored symlink to `outputs/2026-12-21-final-consolidation/obsidian-ui/node_modules`; `git status --porcelain` is empty and `0` files inside `BASE` were modified.
3. **`compare_world.py` single-tree side-audit behavior:** `side_audit_summary.py` reported `FAIL` only because `compare_world.py` intentionally runs `generate.py` inside two temporary worktrees under `--work-dir` (`2` processes per worktree + `1` coordinator process).
4. **Upstream qualification & review branch push:** Broad Core matrix and exact-pair qualification remain `QUALIFICATION_PENDING` pending Aram's authorization (`F4`); pushing `review/knowledge-centric` (`[skip ci]`) requires Aram's explicit lease-limited forced-push authorization referencing `e2a2ad759c85c6a9b907031b4525506af97fcd12`.
