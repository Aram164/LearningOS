# contracts

## Purpose

Load and enforce declared shapes, capabilities, scopes and documentation authority.

## Owned paths

- `tools/learning_os/store/contracts/*`

## Entry points

- `tools/learning_os/store/contracts/normative_corpus.py::load`
- `tools/learning_os/store/contracts/task_scope.py::load_task_scope`

## Depends on and used by

<!-- system-map:begin name=edges -->
Depends on: `derived-store`, `domain`, `loading`, `materials`, `transactions`.

Used by: `ai-action-store`, `ai-delivery`, `backup`, `cli-adapter`, `derived-store`, `diagnostics`, `evidence`, `learner-derivations`, `legacy-archive`, `loading`, `masters-planning`, `materials`, `operation-handlers`, `operation-pipeline`, `personal-progress`, `plan-gate`, `practice`, `private-memory`, `projection`, `semantics`, `session-ledger`, `transactions`, `validation`.
<!-- system-map:end -->

## Invariants

- Never guess a missing or malformed contract; fail with its owning path. Pinning: `tests/test_normative_corpus.py`.

## Pinning tests

- `tests/test_normative_corpus.py`

## Binding ADRs

- `system/adr/ADR-018-operations-boundary-and-enforced-architecture-2026-10-03.md`
