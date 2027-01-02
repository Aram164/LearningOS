# Core tool lifecycle index

This directory contains executable code, not LearningOS content.  The table is
the first place to answer whether a script is a supported entrypoint, a bounded
maintenance tool, a compatibility surface, or retained history.  Do not infer
status from file age, and do not delete a file merely because normal execution
does not import it.

`make code-check` parses the Python import graph without importing LearningOS or
reading canonical records. It fails on an unclassified `tools/*.py` file, an
unreachable package module, a dependency cycle, or a package import back into
an executable entrypoint. Its result is static architecture evidence, not
runtime coverage; the exact roots and historical allowlist live in
`code_reachability.py`.

## Supported and bounded tools

| Tool | Lifecycle | Purpose |
|---|---|---|
| `los.py` | supported public interface | Stable human, agent, and UI CLI; the `los` package script points here. |
| `validate.py` | supported gate | Offline/online canonical validator. |
| `generate.py` | supported gate | Deterministic generated-view publisher. |
| `warning_baseline.py` | supported gate | No-new-warning policy. |
| `verify_plan_receipt.py` | supported gate | Receipt/projection check for one plan transaction (`make plan-check`). |
| `code_reachability.py` | supported code gate | Static, code-only import/reachability report. |
| `schema_contract.py` | supported contract tool | Stored-record contract check and deliberate bump entrypoint. |
| `system_map.py` | supported development gate | Checks module ownership, named references, layers and generated developer-map blocks; `--write` regenerates those blocks. Never a canonical validation rule. |
| `tree_contract.py` | supported contract tool | Checks both generated architecture trees by default and regenerates them with `--write`. |
| `doc_blocks.py` | supported contract tool | Checks or regenerates documentation counts, command names and procedure links from their metadata owners; validation blocks stale or malformed projections. |
| `manifest_contract.py` | supported contract tool | Published-manifest contract check and deliberate bump entrypoint. |
| `contract_bundle.py` | supported contract tool | Manifest contract bundler over the transitive `$ref` schema closure; build/check only, never a canonical writer. |
| `generate_capability_schemas.py` | supported maintenance | Rebuilds capability payload schemas after an approved CLI contract change (`--check` compares instead of writing). |
| `release_pair_receipt.py` | supported release tool | Produces or verifies exact Core/UI release evidence. |
| `stress_check.py` | supported deep gate | Explicit, expensive local stress checks; not a routine edit gate. |
| `retrieval_benchmark.py` | bounded evaluation tool | Offline retrieval benchmark (R3): scores retrieval arms over a gold query set against one world, one table per run; `--aggregate-only` prints only aggregates and the EVALUATION-PROTOCOL §2.3 default decision. Reads the world; writes only `--out`. |
| `codex_obsidian.py` | compatibility/security adapter | Fail-closed wrapper retained for the existing Agentic Copilot boundary. |
| `obsidian_chat_plugin.py` | isolated integration tooling | Verify and patch a digest-pinned Agentic Copilot copy for the LearningOS chat protocol. |
| `assemble_lecture_study_maps.py` | bounded authoring tool | Builds review drafts from already-authored maps; never a general canonical writer. |
| `build_materials_index.py` | bounded materials maintenance | Builds plain-text material catalogues; its HTML surface is retired unless explicitly requested. |
| `build_material_search_index.py` | bounded materials maintenance | Builds the disposable, self-describing read-only SQLite FTS5 search index (`generated/material-search/index-<F[:16]>.sqlite3`) over `generated/.text-cache/` for `material.search`. On a Mac it first reads pages without text with the system's own recogniser, each page once and at low priority. |
| `build_material_semantic_index.py` | bounded materials maintenance | Reports, verifies, calibrates or builds the dense page-text index under `generated/material-semantic/`. See [semantic index maintenance](#semantic-index-maintenance). |
| `build_materials_tree.py` | bounded materials maintenance | Maintains the physical topic tree and `.flat` compatibility links. Dry-run plan by default; acts only with `--apply`. |
| `export_learnkit.py` | bounded delivery tool | Append-only LearnKit export into a separately marked practice vault: `--init` marks an absent/empty vault, `--check` writes an explicit plan, `--apply` publishes create-only and never edits an existing card. |
| `refresh_materials.py` | bounded materials maintenance | `make materials` inventories local files and refreshes page text, outlines and both indexes. Use `ARGS=--check` for a read-only preview or `ARGS=--deep` to rehash. |
| `material_text.py` | bounded authoring tool | Digest-keyed page-text cache for local materials; read cached pages instead of re-extracting. |
| `material_toc.py` | bounded authoring tool | Reads local material structure while authoring or checking exact locators. |
| `material_outline.py` | bounded materials maintenance | Harvests PDF bookmarks into the digest-keyed outline-section cache (`generated/material-outlines/<sha256>.json`) that `material.search` groups hits by; `--check` reports, `--refresh` writes missing or invalid entries and prunes orphans. |
| `material_summarize.py` | bounded authoring tool | Admits reviewed chapter summaries; `--read --material PATH --pages START-END` returns one reusable summary with live source checks, explicit hit/missing/stale/refused status, and content integrity — serving a durable analysis note first when one binds the exact source and range. |
| `materials_manifest.py` | bounded integrity tool | Builds/verifies the external-material checksum inventory. |
| `study_hooks.py` | study-profile UX hook | Optional Claude Code and Antigravity (`agy`) UX hooks for the study profile (ADR-021, Plan D): `session-start` injects the entry hint, inline card shape/excerpt rules, and owed reading entries, `stop` / `SubagentStop` collect reading debts up to twice (`STOP_ASKS = 2`) before marking remaining entries overdue, `session-end` records standalone session exit (no-op when `LOS_GATE_SOCK` is set), subcommands accept `--format {claude,agy}`, and `profile --out DIR [--runtime {claude,agy}]` writes an opt-in `DIR/.claude/settings.json` or `DIR/.gemini/config/hooks.json` without `PreToolUse` AST/path parsing; forwards through `LOS_GATE_SOCK` when sandboxed, or writes the private reading store through `learning_os.store.materials.reading_cards`. |
| `study_launch.py` | supported study launcher | Foreground macOS Seatbelt (`/usr/bin/sandbox-exec`) + default-deny `LOS_GATE_SOCK` study-broker launcher (`learning_os.adapters.study_broker`) for Claude Code, Codex, Gemini CLI, Antigravity (`agy`), or `--cmd` (ADR-021, Plan D); allocates `$LOS_SCRATCH_DIR` (ephemeral and deleted on exit by default; opt-in `--persist-scratch` / `--scratch-dir` initialize a dedicated `0700` directory with `.learningos-scratch.json` bound to that LearningOS checkout and session UUID, refusing unrelated or foreign-session directories until manually removed), gives Claude Code and Codex a per-session home (`CLAUDE_CONFIG_DIR` / `CODEX_HOME` under `~/.local/state/learningos/study-runtimes/`, kept for resumed launches and removed after 30 days unused; Codex only at versions verified to save its login in place), passes Claude Code the dedicated study token from `~/.config/learningos/claude_study_token` (through an inherited pipe named by `CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR`, never the environment, #125; failing closed if missing/invalid and read/write-denying `~/.config/learningos` in every launch) so Claude never touches the login keychain or refresh locks, allows writes only to scratch, that home and Codex/agy/Gemini's shared paths, denies connecting to the SSH agent, read-denies closed LearningOS/material/cache trees and write-denies `LearningOS/`, pins `--root`, `LOS_OBSERVATIONS`, and authoritative UUID sessions, and records `session_end` on exit. |
| `research_tool_server.py` | managed research tool | Stdio MCP server exposing only the managed, read-only `material_span` operation ([opt-in chat route](../system/developer/components/cli-adapter.md#managed-pdf-reads)): typed request validation, one terminal outcome per call, a shared bounded concurrency budget, and process-group cleanup. |
| `research_confined_server.py` | managed research launch wrapper | Launches `research_tool_server.py` under an independent macOS Seatbelt profile with an explicit read allowlist (checkout, data root, scratch, Python/system runtime and explicit dependency roots), scratch-only writes, no network and no shell; refuses broad runtime roots and scratch overlapping protected data or containing hard links. |
| `move_map.py` | supported maintenance | Applies a module move map to files, imports and path-keyed text (OD9); `--check` plans, `--apply` moves. |
| `ingest_transcript.py` | bounded materials maintenance | Legacy caption import for already managed material; not the two-pass YouTube examination path, which uses Gemini Notebook on demand (WORKFLOWS §6a). Writes only under `LearningOS/materials/`, never canonical state. |
| `refresh_amls_fixture.py` | bounded fixture maintenance | Refreshes the checked-in AMLS paper inventory when its external source changes. |
| `legacy_exit_review.py` | read-only diagnostic | Reviews the frozen legacy tree without moving or deleting it. |
| `library_reconciliation.py` | read-only diagnostic | Occurrence-level reconciliation of the old resource lists against the source registry (two-pass source intake); reads only declared inputs and writes only inside its workspace, never canonical records. |
| `link_coverage.py` | read-only tool | Reports topic-link coverage for one course (`COURSE`), prints the independent second-reading sheet (`--sample SEED`), and lists partner suggestions from shared book pages, shared words and neighbouring lectures (`--partners`, excluding connected/vetoed/retracted pairs and never storing suggestions); `--questions` prints topics and two numbers from the private question log, never its words. |
| `evaluate_operator_questions.py` | read-only evaluation tool | Offline question-to-procedure evaluation over the held-out operator questions in `tests/fixtures/verified_operator_questions/`: `prepare` emits the public task package without the answer key, `score` grades submitted answers against it. Writes only the `--out` file it is given. |
| `plan_write_audit.py` | read-only diagnostic | Reports commit co-occurrence of plan changes and newly added receipt documents across available Git refs; it does not prove per-write gateway provenance. |
| `receipt_drift.py` | read-only diagnostic (`make receipt-drift`) | Reports canonical plan/module files whose bytes no longer match the last gateway receipt, records under no receipt, and snapshot-chain gaps — the boundary 16 hand-edit detector; report-only, gates nothing. |
| `normalise_material_uris.py` | read-only diagnostic | Read-only check reporting former physical-path material URIs that are not yet ID-based (`--apply` is retired and fails closed with exit 2). |
| `diagnostics_prune.py` | bounded maintenance | Prunes the disposable diagnostics trace store to its retention bound. |
| `affected_tests.py` | supported test tool | Maps changed files to test groups for `make test-affected`; a rerun minimizer, never a gate. |
| `seal_envelope.py` | bounded authoring tool | Seals one GatewayEnvelopeV2 from caller intent (WORKFLOWS §25c); reads the repo, writes nothing canonical. |
| `agent_run.py` | experimental operator runner | One call batches CLI steps over an explicitly selected data root. Plans with derived, canonical or undeclared effects require a stable `session_id`; only operations explicitly declaring read effects count as reads, consistently for `argv` and `use`; logs also require unique explicit retry keys. Presealed gateway files must bind the same session, and approved bytes are preserved. `on_error` defaults to `stop`, reporting skipped steps; `continue` keeps independent steps running. Dependent reads require a projection from a successful write at or after the latest required write. Missing/pending readiness and unknown snapshots refuse. Nonfinite output fails its step; summaries name `_missing_fields` under their UTF-8 byte budget. Optional typed preflight reuses the pinned validation cache and refuses every validation error. Cluster previews retain counts and a supported expansion. Bounded read sessions memoize eligible reads under manifest pins; `read_workers` (1-4, default 1) runs contiguous eligible read waves in isolated processes; `deadline_s` (default 120) stops admission; `report_max_bytes` bounds the whole report with a private full-report artifact on every run (`--report-dir` chooses its parent). `--expand-report PATH [--step ID]` verifies report and raw-output digests before expansion. No bulk learner decisions. |
| `capture_world.py` | supported contract tool | Captures one world (data, pins, observations, material inventory) for captured-world identity (SPEC §6). |
| `compare_world.py` | supported gate | Compares two revisions against one captured world; exits 0 on identity, 1 on difference (SPEC §6). |
| `compare_states.py` | read-only diagnostic | Compares two repository knowledge states record-by-record by ID (Git refs or directories), emits a one-page grouped-by-kind report or an invertible patch, verifies exact round-trip with `--check-roundtrip`, and inspects per-record Git commit history with `--record ID`. |

The `materials_index/` package is private implementation for
`build_materials_index.py`.  The `learning_os/` package structure and allowed
dependency direction are documented in `learning_os/README.md`.

### Semantic index maintenance

Start with `build_material_semantic_index.py --status`. Use `--verify` to check the existing generation and record its verification state. The ordinary build reuses verified rows, `--force` republishes even when current, and `--clean` re-embeds all documents. The recovery workflow and status exit codes are in [the materials component](../system/developer/components/materials.md#invariants).

## Entrypoint contract

Every `tools/*.py` entrypoint parses arguments with `argparse` as its first
act: `--help` prints usage and exits 0, an unknown flag exits 2, both before
any write. The materials tree builder additionally defaults to a dry-run
plan and acts only with an explicit `--apply`, because the materials tree
has no git history to review a write against.
`tests/test_tool_entrypoint_contract.py` runs every entrypoint with `--help`
in a scratch copy and asserts exit 0 and no file changed.

## Migration status

`tools/migrations/` is preserved executable evidence.  A completed migration is
not an alternative writer for current records.  Unless noted as a compatibility
planner below, its apply path is retired by
`learning_os.store.contracts.migration_lifecycle` because the current stored-record
contract is newer than the last generation it understands.

| Migration | Status | Current relationship |
|---|---|---|
| `curriculum_v2.py` | retired after v0 | Historical module-first migration and fixture evidence. |
| `route_identity_v13.py` | apply retired after v13; compatibility planner retained | The public compatibility command still imports its deterministic planner and fails closed on current apply. |
| `private_progress_v76.py` | active through v76 | One-time operator move of personal progress, exams, terms, coordination sections, next actions, resume pointer and result rows from plan files into his private diary (ADR-038); dry-run count by default, applies only with the approved digest. |

When the current contract needs a data rewrite, add a new migration with a new
identifier and supported-through declaration.  Do not revive or broaden a
retired one.

`check_shard_completeness.py` is a hosted-CI proof tool: it checks the manifest file partition, exact collected/executed test-ID multiplicities, and visible failures/skips. Both release workflows use its collision-refusing audit-log copy helper. It changes no learner state.
