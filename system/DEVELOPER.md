# LearningOS developer entry

Use this route to change Core code, contracts, tests or documentation. To operate
learner records, enter through [OPERATOR.md](OPERATOR.md). This page assigns no
agent role and grants no additional write authority.

## Read in this order

1. Read OPERATOR's [hard boundaries](OPERATOR.md#hard-boundaries): learner
   ownership, review, canonical writes and external-repository boundaries still
   bind implementation work. Relevant permissions remain in
   [OPERATOR-POLICY.md](OPERATOR-POLICY.md); the short adapter does not relax them.
2. Read [CODEMAP](developer/CODEMAP.md), then the component page under
   `system/developer/components/` owning the change.
3. Read [C4](developer/C4.md) for runtime structure and [FLOWS](developer/FLOWS.md)
   for execution order. Static import arrows are not runtime calls.
4. Follow the task row below; read only the relevant contracts and ADRs next.

The corpus declares this entry as `developer_entrypoint`. Audience selects the
reading route; authority and status determine what binds. An informative or
historical page gains no authority by being useful to a developer.

## How do I change it?

| Task | Owning starting point | Verification |
|---|---|---|
| Add/change a CLI verb or capability | `system/schema/requests/`, `system/contracts/capabilities.yaml`, `tools/learning_os/app/registry.py`, then [cli-adapter](developer/components/cli-adapter.md), [operation-pipeline](developer/components/operation-pipeline.md) and [operation-handlers](developer/components/operation-handlers.md) | `.venv/bin/python tools/generate_capability_schemas.py --check`, `.venv/bin/python tools/doc_blocks.py --check`, `make code-check`, and `tests/test_cli.py`, `tests/test_capability_dispatch.py`, `tests/test_ops_pipeline.py` |
| Change stored records or the published manifest | [Changing contracts](developer/changing-contracts.md), `system/contracts/data-contract.yaml`, `system/contracts/manifest-contract.yaml`, [loading](developer/components/loading.md) and [projection](developer/components/projection.md) | `make contract`, `tests/test_format_fixtures.py`, `tests/test_projection_fidelity.py`, `make test-paired` and sibling `npm --prefix ../obsidian-ui run contract:check` |
| Change Atlas boards or practice | [ADR-024](adr/ADR-024-native-atlas-and-practice-vault-2026-11-23.md), [projection](developer/components/projection.md), [practice](developer/components/practice.md) and the sibling UI's `src/features/atlas/` | Core `tests/test_atlas_boards.py`, `tests/test_practice_verification.py`, `tests/test_practice_export.py`, UI `npm run test:atlas-boards`, paired `make system-check` |
| Change material resolution, search or reading memory | [materials](developer/components/materials.md) (`tools/learning_os/store/materials/`), [search](developer/components/search.md), `system/schema/material-*.schema.json`, `tools/study_launch.py` and `tools/learning_os/adapters/study_broker.py` | `tests/test_material_span.py`, `tests/test_material_search.py`, `tests/test_material_reading_cards.py`, `tests/test_study_broker.py`, `tests/test_study_launch.py` |
| Add/change a validation rule | [validation](developer/components/validation.md) (`tools/learning_os/derive/validation/`), `system/VALIDATION.md`, `operations/validation-warning-baseline.yaml`, contract register if declaring a contract | `make check`, `make warnings`, and focused rule/refusal tests (`tests/test_validation.py`, `tests/test_warning_baseline.py`) |
| Add/change a system document or procedure transcript | `system/contracts/normative-corpus.yaml`, `system/contracts/task-scope.yaml`, `system/procedures/INDEX.yaml` and [contracts](developer/components/contracts.md) | `.venv/bin/python tools/doc_blocks.py --check`, `tests/test_normative_corpus.py`, `tests/test_procedures.py` (`.venv/bin/scrut test system/procedures/<name>.md`) |
| Add/split a package module | owning component page under `system/developer/components/`, `tools/learning_os/README.md`, `pyproject.toml` layer contracts | `.venv/bin/python tools/system_map.py --check`, `make code-check`, `.venv/bin/lint-imports --no-cache`, `tests/test_arch_layers.py` |
| Add an executable tool | `tools/code_reachability.py` entry points, `tools/README.md`, `build_parser()` | `make code-check`, `tests/test_code_reachability.py`, `tests/test_tool_entrypoint_contract.py` |
| Add a test file | `tests/group_map.py`, `tests/GROUPS.md` and `.github/shard-manifest.json` | `tests/test_test_groups.py`, `tests/test_workflows.py` |
| Run development and release gates | `Makefile`, `tests/architecture/`, [changing contracts](developer/changing-contracts.md) | focused pytest file or `make test-group G=<area>`, `make commit-check` locally; upstream GitHub Actions `validate` (`.github/workflows/validate.yml`), `UI CI` (`../obsidian-ui/.github/workflows/ui-ci.yml`) and exact-SHA `release-pair` (`.github/workflows/release-pair.yml`) close the change |
| Plan an architecture or contract change | `system/ARCHITECTURE.md`, the owning ADR in `system/adr/`, and `system/contracts/`. An open point in `system/CRITIQUE-POINTS.md` is acted on only on Aram's word. | a plan reviewed against the workspace `AGENTS.md` at the `semestercontext/` root, plus an ADR when a binding contract changes |

## What a good change looks like

1. Run the closest existing command first and write down what came back. Extend it;
   build something new only when that shows why extending cannot work.
2. One door for each job. [OPERATIONS.md](OPERATIONS.md) lists them all. An old one closes
   when every caller has moved, never because it is rarely used.
3. One fact, one place: `system/developer/facts.yaml` says which file owns which kind of
   fact and which operation may write it. A change is made where the fact lives and a
   program spreads it. A new kind of fact or a new operation gets its row in the same
   commit. A new stored field only when no existing one can hold the fact.
4. An ordinary change stays ordinary: one operation, one stored file, at most 30 seconds,
   nothing left to repair by hand.
5. What matters is enforced by the program, not asked of the agent. An error costs Aram a
   sentence, never his answer.
6. Nothing asks him to sort, check or confirm lists. What he sees is short and plain,
   without internal words.
7. His messages, his question log, his "understood" marks, reading memory and other
   people's texts stay private. His notes, his own exercises and kept explanations are public.
8. A chat's start text stays under 5,200 bytes. The rest goes into a reply.

A wish that comes later passes the same list, and before it one question: which moment of
his studying gets better? If none does, it is not built. The yes-or-no test is written
before the code.

Work in steps with one purpose each: its own tests, one commit in Core and, if needed, one
in the app. `.venv/bin/python -B tools/system_map.py --after` reads the open change and
names what usually follows it and is still missing.

## Local resource management (mandatory)

A diagnostic on 29 November 2026 captured ~3.39 million filesystem events —
~1.8 million referencing pytest directories, ~1.5 million referencing `.git/`
internals and 787,630 `unlinkat` calls — caused predominantly by accumulated
Phase 4/5 temporary test artifacts: pytest fixtures holding complete Git
repositories (for example
`pytest-of-aramaljanadi/pytest-25/test_…/case/fx/LearningOS/repository/.git/objects/…`).
The suites had finished; macOS cleanup of what they left behind kept the
machine under load long after. A green test run that leaves this behind is
not a completed task. The rules below are a completion criterion, not an
optimisation.

1. **Upstream validation only for expensive work.** Full test suites,
   integration tests, release-pair validation and regression campaigns run
   in GitHub Actions, never locally. Do not repeat expensive local validation
   to reproduce existing upstream evidence. Local work is static inspection
   and lightweight, bounded, focused checks (one test file, one
   `make test-group`, `make commit-check`). Any exception needs Aram's
   explicit approval first.
2. **Reuse worktrees; never copy whole repositories.** Reuse an existing
   appropriate worktree instead of creating another clone or copy. Never
   recursively copy a repository including its `.git` object database, and
   never clone merely to collect evidence or review. Remove a disposable
   worktree you created, with `git worktree remove`, only after verifying
   its work and evidence are preserved.
3. **Every temporary directory has a lifecycle.** Each scratch, fixture or
   pytest temporary directory has a stated purpose, an owner (this session)
   and a cleanup step. Use dedicated, clearly named scratch directories; do
   not let pytest fixtures accumulate across runs. Where local testing is
   authorised, isolate its temporary output and clean it up on completion.
   Preserve required evidence, uncommitted changes and unpushed commits
   before any cleanup. Never delete another agent's workspace or temporary
   directory, and never indiscriminately clean `/tmp`, `/private/tmp`,
   system directories or the home directory.
4. **Minimal fixtures.** Prefer minimal fixtures over complete repository
   copies; do not duplicate a large Git object database per test case when
   equivalent isolation is cheaper, and do not duplicate virtualenvs,
   dependency installs or build artifacts needlessly. Review fixture scope,
   retention and teardown when touching test infrastructure. Never weaken
   coverage or isolation for speed; a fixture redesign outside the current
   task's scope is a separate task needing approval.
5. **Bound concurrency.** Do not run concurrent builds, test suites,
   indexing or repository copies without need, and coordinate with other
   agents sharing this workstation. Launch no unbounded background
   processes. If sustained CPU, filesystem or load contention appears, stop
   and investigate rather than adding work.
6. **Bound diagnostic output.** Never stream unrestricted high-volume
   traces (filesystem, process or log firehoses) into a terminal. Time-limit
   monitoring commands, write large output to a file, report aggregates and
   targeted excerpts, and delete obsolete diagnostic artifacts once their
   evidence is preserved. Terminal scrollback is not storage.
7. **Session closure.** Before declaring a task complete: list the
   worktrees, clones and temporary directories this session created; verify
   required changes and evidence are preserved; remove the disposable ones
   it is safe to remove; name any intentionally retained artifact and why
   it remains; confirm no unnecessary background process is still running;
   and report upstream validation status instead of launching redundant
   local validation.
8. **Safety boundaries.** Never disable macOS services, Spotlight, security
   protections or system maintenance to work around an inefficient
   workflow — fix the workflow. Do not modify unrelated repositories,
   including Stratum, as part of LearningOS resource management. Resource
   efficiency never overrides correctness, reproducibility, evidence
   preservation, repository integrity or the execution plan.

## Landing

The live folders hold more than GitHub knows: his clicks and notes, and what agents kept.

1. That goes first. Look at `git status --porcelain` and
   `git rev-list --count origin/main..HEAD` in both live folders, commit the files a receipt
   names, push them, and rebase the change on top. Ask him about anything else that is open;
   never stash it or throw it away.
2. Upload the branch of both repositories after his yes. `validate`, `UI CI` and
   `release-pair` must be green on exactly these commits.
3. Move `main` and the live folders forward only with a fast-forward (`--ff-only`). Never
   `git reset --hard` or `git checkout -B` there: it takes saved notes away without a word.
4. A stored form that has been used is never taken away. If something is wrong, switch the
   function off and repair forward.
5. Before stored data is changed on a large scale, there is a copy outside this Mac that is
   at most 14 days old.

## Before calling a change complete

Validate with zero errors and no new warning signature (`make check && make warnings`).
Preserve the public `tools/los.py` CLI command names, request/response schemas,
exit codes (`0` ok, `1` validation error, `2` usage/refusal, `3` concurrency
conflict), snapshot and artifact-revision guards, append-only receipts under
`operations/transactions/`, established package facades (`learning_os.store.loader`,
`learning_os.derive.validation`, `learning_os.derive.projection`), and registered
compatibility operations (`path.*`, legacy archive, route-identity planner; see
`tools/learning_os/README.md`). Exercise write paths against synthetic fixtures
(`mini_repo`, `rich_world`) or an isolated disposable worktree — never against live
learner records. If `system/contracts/*` or `system/schema/*` content changed,
re-record scenario expectations (`LOS_RECORD_SCENARIOS=1`, see
[changing contracts](developer/changing-contracts.md#scenario-recordings-pin-contract-content--re-record-last))
last; the historical engine oracle (`tests/architecture/engine-baseline.json`)
freezes its `074f4717` contract inventory independently of current contracts.

Compare the generated system map and tree; run the owning tests and existing
architecture gates. Keep stored-record and manifest changes under their own
contracts. Generated dependency blocks come from `tools/system_map.py --write`;
compare them with `tools/system_map.py --check`. The map check is a development
gate, not a learner write gate. Its symbols prove names exist, not that a flow has
executed.

For sibling Obsidian UI implementation work, start at `../obsidian-ui/AGENTS.md`
and `../obsidian-ui/ARCHITECTURE.md`. Core describes its public consumer boundary
here without becoming the owner of UI implementation rules.
