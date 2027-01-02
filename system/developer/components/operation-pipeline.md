# operation-pipeline

## Purpose

Admit, lock, dispatch and settle one operation through the shared application boundary.

## Owned paths

- `tools/learning_os/app/__init__.py`
- `tools/learning_os/app/pipeline.py`
- `tools/learning_os/app/registry.py`
- `tools/learning_os/app/admission.py`
- `tools/learning_os/app/claim_admission.py`
- `tools/learning_os/app/note_claim_admission.py`
- `tools/learning_os/app/commit.py`
- `tools/learning_os/app/build_ahead.py`
- `tools/learning_os/app/context.py`
- `tools/learning_os/app/lock.py`
- `tools/learning_os/app/outcomes.py`
- `tools/learning_os/app/encoders.py`
- `tools/learning_os/app/render.py`
- `tools/learning_os/app/check.py`
- `tools/learning_os/app/proposal.py`
- `tools/learning_os/app/gateway.py`
- `tools/learning_os/app/validation.py`
- `tools/learning_os/app/validation_service.py`
- `tools/learning_os/app/projection.py`
- `tools/learning_os/app/ranking.py`
- `tools/learning_os/app/session.py`
- `tools/learning_os/app/agent_plans.py`
- `tools/learning_os/app/agent_projections.py`
- `tools/learning_os/app/agent_reporting.py`
- `tools/learning_os/app/projection_readiness.py`
- `tools/learning_os/app/read_session.py`
- `tools/learning_os/app/study_replies.py`
- `tools/learning_os/app/question_lines.py`
- `tools/learning_os/app/learner_memory.py`
- `tools/learning_os/app/as_of_read.py`

## Entry points

- `tools/learning_os/app/pipeline.py::run_cli`
- `tools/learning_os/app/pipeline.py::run_gateway`
- `tools/learning_os/app/commit.py::commit_proposal`

## Depends on and used by

<!-- system-map:begin name=edges -->
Depends on: `backup`, `contracts`, `derived-store`, `diagnostics`, `domain`, `evidence`, `learner-derivations`, `legacy-archive`, `loading`, `materials`, `operation-handlers`, `personal-progress`, `plan-gate`, `private-memory`, `projection`, `semantics`, `session-ledger`, `transactions`, `validation`.

Used by: `ai-delivery`, `cli-adapter`, `operation-handlers`, `personal-progress`, `plan-gate`.
<!-- system-map:end -->

## Invariants

- A commit validates its staged content once. A child may build the overview meanwhile and writes nothing. Pinning: `tests/test_build_ahead.py`.
- Never dispatch an unadmitted write or bypass snapshot/replay checks. Pinning: `tests/test_ops_pipeline.py`.
- Declare `OperationEffects` per operation independently of invocation kind. Pinning: `tests/test_agent_run.py`.
  Only `READ` permits the runner to schedule a read. `DERIVED_WRITE` includes
  optional report, cache, staging and export output; `CANONICAL_WRITE` includes
  canonical records and Git/session mutations. The default is `UNKNOWN`, a
  write barrier. This scheduling metadata grants no write authority.
- One `ReadSession` epoch shares one `Repo` across every reader. Pinning: `tests/test_read_session.py::test_one_epoch_shares_the_repo_and_reveals_a_reader_mutation`.
  Readers must treat it as immutable: never assign into a loaded container
  (`repo.concepts[...] = ...`, `repo.relations.append(...)`, `repo.sources.update(...)`). A
  mutation leaks to every later read in the same epoch because the session reuses the object, not a
  copy.

Admission lives in `system/contracts/capabilities.yaml`; `app/admission.py` enforces it with
`GESTURE_ALLOWLIST` and `UI_REVIEWED_ALLOWLIST`. The UI mirrors the gesture set and checks parity itself.

## Pinning tests

- `tests/test_ops_pipeline.py`
- `tests/test_observation_gesture.py`

## Binding ADRs

- `system/adr/ADR-018-operations-boundary-and-enforced-architecture-2026-10-03.md`
- `system/adr/ADR-037-one-validation-per-save-2027-01-02.md`
