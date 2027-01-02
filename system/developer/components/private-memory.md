# private-memory

## Purpose

Persist private learner memory, study marks, private exercises, and expiring chat
questions strictly outside Core Git with atomic framing, idempotency, and recovery.

## Owned paths

- `tools/learning_os/store/diary.py`
- `tools/learning_os/store/private_journal.py`
- `tools/learning_os/store/study_store.py`
- `tools/learning_os/store/chat_questions.py`
- `tools/learning_os/store/personal.py`

## Entry points

- `tools/learning_os/store/diary.py::DiaryStore`
- `tools/learning_os/store/study_store.py::StudyStore`
- `tools/learning_os/store/private_journal.py::PrivateJournalStore`
- `tools/learning_os/store/personal.py::joined`

## Depends on and used by

<!-- system-map:begin name=edges -->
Depends on: `contracts`, `domain`, `loading`, `materials`, `session-ledger`.

Used by: `backup`, `cli-adapter`, `diagnostics`, `learner-derivations`, `materials`, `operation-handlers`, `operation-pipeline`, `personal-progress`, `plan-gate`, `semantics`.
<!-- system-map:end -->

## Invariants

- All private stores live under `LearningOS/reading-memory/` or private owner-only state outside Git, enforce `0o700`/`0o600` modes, `O_NOFOLLOW`, hardlink refusal, and non-swallowed `F_FULLFSYNC` file + directory barriers. Pinning: `tests/test_private_persistence_kernel.py`.
- `DiaryStore` stores versioned length- and CRC32-framed JSONL batches under `reading-memory/diary/log.jsonl` with exact `op_id` + `intent_sha256` replay, lock-serialized uncertain reconciliation, torn-tail quarantine, and fail-closed corruption containment. Pinning: `tests/test_private_persistence_kernel.py`.
- A diary that ends before the mark in the checkout's Git state, or has no mark, is refused by every reader, writer and backup until the learner accepts it; his withdrawals and his pause then hold in it again. Pinning: `tests/test_private_persistence_kernel.py`.
- `PrivateJournalStore.commit` rolls back partial failures cleanly without phantom resurrection and exposes non-destructive corrupt-journal quarantine; `backup_manifest` checks pending journals and diary integrity uniformly across all private stores. Pinning: `tests/test_private_persistence_kernel.py`, `tests/test_study_store.py`.
- `store/personal.py` lays his part over the plan. The overview with it equals the one built from the joined library, and a session bound to a course gets that course only and says so. Pinning: `tests/test_personal_progress.py`.

## Pinning tests

- `tests/test_private_persistence_kernel.py`
- `tests/test_learner_memory.py`
- `tests/test_study_store.py`
- `tests/test_chat_questions.py`
- `tests/test_personal_progress.py`

## Binding ADRs

- `system/adr/ADR-021-private-reading-memory-2026-11-12.md`
- `system/adr/ADR-036-private-learner-memory-2027-01-02.md`
- `system/adr/ADR-038-progress-apart-from-the-plan-2027-01-02.md`
