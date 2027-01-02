# personal-progress

## Purpose

Save what he did into his private diary, apart from the public plan.

## Owned paths

- `tools/learning_os/app/personal.py`

## Entry points

- `tools/learning_os/app/personal.py::commit_personal`
- `tools/learning_os/app/personal.py::check_personal`

## Depends on and used by

<!-- system-map:begin name=edges -->
Depends on: `contracts`, `diagnostics`, `domain`, `loading`, `materials`, `operation-pipeline`, `private-memory`, `transactions`, `validation`.

Used by: `operation-pipeline`.
<!-- system-map:end -->

## Invariants

- A command that changes him writes one diary batch and no file of the library; an exact repeat adds nothing. Pinning: `tests/test_personal_progress.py`.
- A command that rewrites the plan reads the files alone, and refuses to replace a plan while his part cannot be read. Pinning: `tests/test_personal_progress.py`.

## Pinning tests

- `tests/test_personal_progress.py`

## Binding ADRs

- `system/adr/ADR-036-private-learner-memory-2027-01-02.md`
- `system/adr/ADR-038-progress-apart-from-the-plan-2027-01-02.md`
