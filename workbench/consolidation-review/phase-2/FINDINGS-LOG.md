# Phase 2 Findings Log

## F-001 · `2A-1`: `F2` alignment of `PHASE-0/verification/equivalence-policy.json` & frozen comparator check

- **Timestamp:** `2026-12-22T02:26:30Z` (`2026-12-22T03:26:30+0100`)
- **Substep:** `2A-1`
- **Finding:**
  - Preserved Revision 3 `equivalence-policy.json` (`sha256: 38797c2947b07793726636107beaf7da2146503e9aa2eb77ebdc017711623675`) under `PHASE-0/evidence/determinism-corrective/previous-comparator/equivalence-policy.json` (leaving `previous-comparator/SHA256SUMS` intact for the two earlier comparator scripts).
  - Updated `PHASE-0/verification/equivalence-policy.json` (`sha256: 28df57e327faadcbacf934d81a32099836697fade64ab0fe0f6ed9f4a12b7a7c`) to remove `"/source_revision"` from `what_the_rules_explain.source_revision_is_the_side_own_commit.leaves`, aligning the policy doc with frozen `diff_outputs.py` (`459` lines, `AUTHORIZED_SOURCE_REVISION_TOKENS = ("_generated", "source_revision")` in `manifest.json` only).
  - Re-ran `diff_outputs_controls.py` (`350` lines): `34/34` controls passed (`EVERY CONTROL AS EXPECTED`).

## F-002 · `2A-1`: Candidate UI `node_modules` absence & ESM resolution observation

- **Timestamp:** `2026-12-22T02:26:30Z` (`2026-12-22T03:26:30+0100`)
- **Substep:** `2A-1`
- **Finding:**
  - `/private/tmp/los-consolidation-2026-12-21/obsidian-ui/` does not have a local `node_modules/` directory, while `outputs/2026-12-21-final-consolidation/obsidian-ui/node_modules/` exists (`esbuild`, `typescript`, `ajv`, `ajv-formats`) and `.gitignore` ignores `node_modules/`.
  - Because `build.mjs` and `scripts/check-source-graph.mjs` use ESM `import` (which ignores `NODE_PATH`), executing UI gates (`npm run build`, `npm run check:code`, `npm run contract:check`) in `2E-1` will require either a gitignored symlink to `outputs/2026-12-21-final-consolidation/obsidian-ui/node_modules` (parallel to `.venv`) or verified read-only resolution without mutating baseline timestamps. Will inspect and verify baseline `READONLY-MARKER` safety in `2E-1`.

## F-003 · `2B-1`: Strict `mypy` requires explicit export assignment for `PREREQ_TYPES` in `concepts.py`

- **Timestamp:** `2026-12-22T02:29:00Z` (`2026-12-22T03:29:00+0100`)
- **Substep:** `2B-1`
- **Finding:**
  - Replacing `PREREQ_TYPES = ("requires", "builds-on")` with `from learning_os.domain.vocabulary import PREREQUISITE_RELATIONS as PREREQ_TYPES` failed `mypy` under `strict = true` (`atlas_boards.py:42: error: Module "learning_os.derive.projection.concepts" does not explicitly export attribute "PREREQ_TYPES" [attr-defined]`).
  - Importing `PREREQUISITE_RELATIONS` and binding `PREREQ_TYPES: tuple[str, str] = PREREQUISITE_RELATIONS` in `concepts.py` preserves both `PREREQ_TYPES is PREREQUISITE_RELATIONS` and strict `mypy` explicit-export rules (`78` files checked, `0` errors).

## F-004 · `2C-1`: Symlinked UI `node_modules` & `test_contract_differential.py` local full-scale skip

- **Timestamp:** `2026-12-22T02:33:30Z` (`2026-12-22T03:33:30+0100`)
- **Substep:** `2C-1`
- **Finding:**
  - Created gitignored symlink `/private/tmp/los-consolidation-2026-12-21/obsidian-ui/node_modules -> ~/Desktop/semestercontext/outputs/2026-12-21-final-consolidation/obsidian-ui/node_modules` (`git status --porcelain` remains `[]`). Running `node` / `ajv` / `typescript` via the symlink left `0` regular files newer than `READONLY-MARKER` in `outputs/2026-12-21-final-consolidation/obsidian-ui`.
  - In `tests/test_contract_differential.py`, `5 passed, 1 skipped` locally: `test_full_scale_core_manifest` skips when `repository/generated/manifest.json` is absent (in upstream CI `.github/actions/core-test-shard/action.yml` runs `tools/generate.py` before this file).
  - Observed during `test_core_ui_relation_semantics_set_parity`: UI `graph.ts` puts all relations (including `retracted`/`vetoed`) in `graph.edges` (`relationByIdentity`), while active-only traversal lives in `prerequisiteEdges` / `dependentEdges` / `semanticEdges` and inactive rows live in `historyEdges`.

## F-005 · `2E-1`: Pre-edit differential comparison of `domains.ts::domainIndex` vs `atlas-notes.ts::buildDeskDomainIndex` across 9 boundaries

- **Timestamp:** `2026-12-22T02:35:00Z` (`2026-12-22T03:35:00+0100`)
- **Substep:** `2E-1`
- **Finding:**
  - Before editing any UI source file, ran an in-memory differential comparison (`PHASE-2/evidence/2E-1/pre-edit-differential.json`) over `domains.ts::domainIndex`/`shelfCounts` and `atlas-notes.ts::buildDeskDomainIndex`/`shelfCounts` across all 9 required boundaries:
    1. Empty catalog domains retained (`empty-catalog-domain` present with 0 notes, 0 shelves),
    2. New valid future domain bucket included (`future-biophysics` ordered after ranked catalog domains),
    3. Missing domain fallback (`cross-domain` collects unbucketed notes and packs),
    4. Identical titles tiebroken by `id` (`note-a` < `note-b`, `cat-a` < `cat-b`),
    5. Duplicate source IDs resolved identically (last entry wins: `"Second Copy Wins"`),
    6. Repeated shelf placements counted individually (`5 ordered entries`),
    7. Distinct valid source IDs counted cleanly (`3 sources`, ignoring blank `""`),
    8. Missing source references counted in distinct sources (`source-missing`) without crashing or mutating,
    9. Zero mutation of store records (`mutated_store: false`).
  - Both implementations matched identically (`equal: true`). Note that `domains.ts` uses `AUTHOR_LABELS['user'] = 'User authored'` while `notes-organization.ts` uses `NOTE_AUTHOR_LABELS['user'] = 'My note'` — kept intentionally separate per Decision D7.

## F-006 · `2G-1`: `diff_outputs.py` (`code_identity` verified) & `compare_world.py` side-audit profile

- **Timestamp:** `2026-12-22T02:38:00Z` (`2026-12-22T03:38:00+0100`)
- **Substep:** `2G-1`
- **Finding:**
  - `diff_outputs.py` (`86124cfe` vs `d4060954`) exited `0` across all `349` outputs: `0` added, `0` removed, `0` unverified, `0` blocking. Only `manifest.json` (`/_generated/source_revision`) and `manifest.identity.json` (`/code_identity`: `bd051789b94b230b8adb290ebc211b485b0df762b3e5a1c6ee170e1de5bf5d27` → `cb81dc716d08ec846d53ec91f2134ea3c5a7776ae88b9cc9d2a78f01e0c8789a`, `/manifest_sha256`) changed, and all `3` leaves were marked `explained: true` after independent per-side recomputation. All `347` remaining outputs (all `309` board templates/cards, `backlinks.json`, `concept-canvas.canvas`, etc.) are byte-identical.
  - `compare_world.py` (`synthetic-rich`) exited `0` (`identical: true`, `semantic.equal: true`, `differences: []`). Its `side-audit.json` reported `FAIL` only because `side_audit_summary.py` checks against a single tree whereas `compare_world.py` intentionally checks out two temporary worktrees under `--work-dir` (`world-86124cfe...` and `world-d4060954...`, `2` processes each + `1` coordinator process in candidate repo) and deletes `--work-dir` afterwards (`work_dir_exists=no`).

## F-007 · `P2-PUB`: Core tip SHA typo corrected before `review/knowledge-centric` publication

- **Timestamp:** `2026-12-22T02:42:30Z` (`2026-12-22T03:42:30+0100`)
- **Substep:** `P2-PUB`
- **Finding:**
  - Verified against `/private/tmp/los-consolidation-2026-12-21/repository` (`git rev-parse HEAD`) and all machine-generated Phase 2 evidence logs (`evidence/2C-1/commit-meta.txt`, `evidence/2G-1/diff-outputs/diff.json`, `evidence/2G-1/compare-world/report.json`, `evidence/2G-1/witness/tree-head.txt`, `evidence/2G-2/final-state.txt`) that the actual Phase 2 Core candidate tip SHA is `d4060954557a226d1e19290a3e2a642a3e1d8705`.
  - Earlier Phase 2 summary files (`PHASE-2-SEAL.json`, `REPORT.md`, `REVIEW.md`, `PROGRESS.md`, `inventory/retired-implementations.json`, `measurements/decision-site-metrics.json`) contained a copy-paste hybrid typo (`d4060954557a226d1e9f1d3d805581bf5c363b57`, combining the `d4060954557a226d` prefix with the last 24 hex characters of parent commit `c99c330eab6a68a91e9f1d3d805581bf5c363b57`).
  - Corrected all 6 summary/JSON files to `d4060954557a226d1e19290a3e2a642a3e1d8705` prior to collecting `phase-2/` for `review/knowledge-centric` so the published seal matches Git commit objects 1:1.
