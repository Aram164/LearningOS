# Phase 0 benchmarks

Measured once, in Phase 0, on one machine with nothing else from the session running. They are a baseline for comparing later phases on the same machine and the same data. They are not comparable with the hosted runner.

Environment: Python 3.14.4, Node v26.6.0, 27.2.1, Apple M4 Pro. Clock: `time.perf_counter` for Core and `performance.now` for the UI.

| Operation | What was timed | Planning-archive rows | Condition | Median | Samples |
|---|---|---|---|---|---|
| 1 | Full projection generation (Core, generate_all) | B03 fresh projection, B04 warm regeneration, B05 verified reuse | cold | 2.22 s | first call in each of 5 fresh processes |
| 1 | Full projection generation (Core, generate_all) | B03, B04, B05 | warm | 1.87 s | second call in the same 5 processes |
| 1 | Loading the repository before generation (Core, load_repo) | B01 | cold | 0.29 s | measured on the way; B01 itself stays UNMEASURED |
| 2 | Atlas graph and Topics model (UI, built while the Atlas home renders) | B09, B10 | cold | 3.0 ms | first open in each of 5 fresh processes |
| 2 | Atlas graph and Topics model (UI) | B09, B10 | warm | 0.106 ms | median of per-process medians, 100 renders in all |
| 3 | Topics model (UI): included in row 2; the view builds the graph and the model together | B10 | cold and warm | see row 2 | not separable through the built plugin |
| 4 | Atlas boards (Core, build_atlas_boards) | part of B03 | cold | 22.7 ms | builds 309 board files |
| 4 | Atlas boards (Core, build_atlas_boards) | part of B03 | warm | 22.1 ms | second call in the same process |
| 5 | Notes and Shelves index (UI, built while the Notes and Shelves view renders) | B08 UI index time | cold | 1.8 ms | first open in each of 5 fresh processes |
| 5 | Notes and Shelves index (UI) | B08 UI index time | warm | 0.071 ms | median of per-process medians, 100 renders in all |

Workloads. Core: the tracked data of the candidate worktree at the pinned revision, 349 generated files, outputs digest `sha256:0416a120fc4f…`. Every sample built the same outputs, and two builds in one process were equal. UI: the synthetic fixture vault of the UI tests, snapshot `111111111111…`, with the committed plugin bundle `6ddd4122…`. Peak memory of a Core sample: 569 MB.

Limits of these numbers:

- The UI operations are built inside a view and are not exposed on their own, so each UI row is the time of the whole render of that view, under the DOM stand-in of the test harness.
- The UI fixture is small. Its times say little about the live vault. `domainIndex` in `domains.ts` belongs to the classic shell, which the default design did not reach from this benchmark; the row for operation 5 measures `buildDeskDomainIndex`.
- The UI harness needs two packages, `ajv` and `ajv-formats`. The candidate UI worktree has none installed, so the benchmark read them from the already installed copy in the baseline UI worktree through `NODE_PATH`. Nothing was installed, and nothing was written there.

Planning-archive rows B01 to B18: all **UNMEASURED** as rows. Where a measured operation overlaps a row, the table above says so; the row itself is not filled in.

| Rows | Subject | Status |
|---|---|---|
| B01, B02 | fresh repository load and validation | UNMEASURED |
| B03, B04, B05 | fresh projection, warm regeneration, verified reuse | UNMEASURED |
| B06, B07, B08 | manifest bytes, UI parse and validation, UI index time and memory | UNMEASURED |
| B09, B10 | Atlas graph and topic read model construction | UNMEASURED |
| B11, B12, B13 | Atlas and global search, Core resolver latency | UNMEASURED |
| B14 | research context assembly | UNMEASURED |
| B15, B16 | write preparation and transaction publication | UNMEASURED |
| B17, B18 | independent rebuild equivalence, UI route readiness | UNMEASURED |

Raw samples: `core.json`, `ui-topics-1.json` to `ui-topics-5.json`, `ui-domains-1.json` to `ui-domains-5.json`, `ui-summary.json`. Scripts: `../tools/bench_core.py` and `../tools/bench_ui.js`.

## Core measured again in the corrective pass

The Core measurement was taken twice more in the corrective pass, at revision `4b67b859`. `core.json` now holds the second of those runs, which is the one that records peak memory per sample. The earlier Phase 0 run is kept unchanged as `earlier-phase-0/core.json`, and the first run of the pass as `corrective-first-run.json`. The table's columns are those three files, in that order. The UI samples were not taken again: the UI tree did not change.

| Operation | Condition | Earlier Phase 0 run | First run of the pass | Second run of the pass |
|---|---|---|---|---|
| 1 | full projection generation, cold | 2.2238 s | 2.1924 s | 2.2379 s |
| 1 | full projection generation, warm | 1.8661 s | 1.8441 s | 1.8686 s |
| 1 | loading the repository, on the way | 0.2879 s | 0.2805 s | 0.2897 s |
| 4 | Atlas boards, cold | 22.7 ms | 22.6 ms | 23.1 ms |
| 4 | Atlas boards, warm | 22.1 ms | 22.0 ms | 22.6 ms |
| 1 | peak memory, median | 568,868,864 bytes | 571,998,208 bytes | 572,276,736 bytes |

The differences between the runs are the ordinary variation of timings. The earlier run and the UI samples do not record the revision of the tree they measured; from the second run of the pass on, `core.json` records it under `measured_at_revision`. The table in the first section keeps the figures of the earlier Phase 0 run.
