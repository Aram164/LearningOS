# Phase 2 Review Request: Behavior-Preserving Consolidation of Equivalent Rules

**Written by:** the Phase 2 session, `2026-12-22`.  
**For:** the reviewer of Phase 2 and Aram.  
**State:** All four behavior-preserving slices (`2B-1`, `2B-2`, `2C-1` on Core; `2E-1` on UI) are committed cleanly on `consolidation/knowledge-centric`, local differential parity is `VERIFIED` (`0` blocking diffs across `349` outputs), and baseline protection holds (`0` newer files on `BASE`). Upstream qualification is `QUALIFICATION_PENDING`, and publication onto `review/knowledge-centric` awaits Aram's explicit lease-limited forced-push authorization referencing `e2a2ad759c85c6a9b907031b4525506af97fcd12`.

All paths below are relative to `outputs/2026-12-21-architecture-consolidation-campaign/PHASE-2/` unless prefixed with `../PHASE-0/`.

---

## 1. Candidate Revisions Under Review

- **Core candidate (`consolidation/knowledge-centric`):** `d4060954557a226d1e19290a3e2a642a3e1d8705` (parent chain `086eaeb6` -> `1eb515c6` -> `c99c330e` -> `d4060954`).
- **UI candidate (`consolidation/knowledge-centric`):** `db61f240a74a8ba530ca79138165afcb3479f739` (parent `91b8ff80`).
- **Production baseline (read-only):** Core `86124cfe8c33845ce9495f8f74c069b4fc8a430d`, UI `91b8ff80fdbdce21cd517fc1bfafa4de3ce46645`.

---

## 2. What to Review in Order

1. `REPORT.md` and `PHASE-2-SEAL.json` — Complete summary, verified status tuple, and scope limits.
2. `../PHASE-0/verification/equivalence-policy.json` and `../PHASE-0/evidence/determinism-corrective/previous-comparator/equivalence-policy.json` — Review 4 `F2` policy doc alignment and `evidence/2A-1/diff-outputs-controls.json` (`34/34` pass).
3. `inventory/extraction-ledger.json`, `inventory/retired-implementations.json`, and `evidence/2F-1/retired-caller-audit.txt` — Extraction map, `0` remaining unconsolidated duplicate callers, and explicit `DEFERRED` record for `source_to_modules` and double `build_atlas_boards`.
4. Core slices: `evidence/2B-1/slice1.patch`, `evidence/2B-2/slice2.patch`, and `evidence/2C-1/slice3.patch` alongside their static gates and per-file side-audited pytest logs.
5. UI slice: `evidence/2E-1/pre-edit-differential.json` (`9` boundaries), `evidence/2E-1/slice4-src-tests.patch` (preserving `AUTHOR_LABELS` `'User authored'` vs `'My note'`), and `evidence/2E-1/ui-checks.log`.
6. Differential parity and baseline protection: `evidence/2G-1/diff-outputs/diff.json`, `evidence/2G-1/compare-world/report.json`, `evidence/2G-1/witness/`, `measurements/decision-site-metrics.json`, and `evidence/2G-2/p0_0g_final_state.log`.

---

## 3. Questions for Review & Explicit Authorization Needed

1. **Is the `F2` documentation alignment of `equivalence-policy.json` accepted?** (`../PHASE-0/tools/diff_outputs.py` and `diff_outputs_controls.py` stayed frozen; `34/34` controls pass.)
2. **Are Slices 1–4 (`1eb515c6`, `c99c330e`, `d4060954`, `db61f240`) accepted as behavior-preserving (`0` semantic/count/layout/wire changes across `349` Core outputs and `127` UI dashboard checks)?**
3. **Authorization needed before `review/knowledge-centric` publication:** Because `review/knowledge-centric` sits at Phase 1 empty marker `e2a2ad759c85c6a9b907031b4525506af97fcd12` (branched from `086eaeb6` via evidence commits) while Core candidate tip `d4060954557a226d1e19290a3e2a642a3e1d8705` introduces the three Phase 2 commits on top of `086eaeb6`, a fast-forward push is not possible. Please confirm explicit lease-limited forced-push authorization (`git push --force-with-lease=refs/heads/review/knowledge-centric:e2a2ad759c85c6a9b907031b4525506af97fcd12`) with `[skip ci]`, or confirm proceeding to Phase 3 locally first and combining review/CI qualification.
