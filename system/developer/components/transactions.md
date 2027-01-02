# transactions

## Purpose

Own atomic canonical commits, artifact revisions, before-images and receipts.

## Owned paths

- `tools/learning_os/store/transactions.py`
- `tools/learning_os/store/revisions.py`
- `tools/learning_os/store/receipt_chain.py`
- `tools/learning_os/store/as_of.py`
- `tools/learning_os/store/fingerprint.py`
- `tools/learning_os/store/digests.py`
- `tools/learning_os/store/manifest_identity.py`

## Entry points

- `tools/learning_os/store/transactions.py::TransactionService.commit`
- `tools/learning_os/store/transactions.py::reconcile_inflight_transactions`

## Depends on and used by

<!-- system-map:begin name=edges -->
Depends on: `contracts`, `derived-store`, `diagnostics`, `domain`, `evidence`, `loading`, `materials`, `package-root`.

Used by: `ai-action-store`, `ai-delivery`, `cli-adapter`, `contracts`, `derived-store`, `diagnostics`, `evidence`, `learner-derivations`, `masters-planning`, `materials`, `operation-handlers`, `operation-pipeline`, `personal-progress`, `plan-gate`, `practice`, `projection`, `search`, `semantics`, `validation`.
<!-- system-map:end -->

## Invariants

- Only the application may invoke this writer; rollback must restore the complete bounded set. Pinning: `tests/test_transactions.py`.
- Durability is `os.fsync` plus `F_FULLFSYNC` on macOS for every file and receipt descriptor (`store/fs.py::sync_fd`), and plain `os.fsync` for directory entries (`private_journal._fsync_dir`). Process-kill and injected I/O-failure tests prove the recovery boundary, not power-loss durability: a host that loses power can still lose bytes the drive cache had not flushed. Covered by fault injection: the six named commit points (`tests/test_scenarios_recovery.py` over `tests/crash_points.py`), receipt EIO and ENOSPC, uncertain publication, a damaged journal, torn view exposure and interrupted replay (`tests/test_transaction_faults.py`). Not covered: a process kill at a private-journal step (the tests abort in process and inject one torn append, `tests/test_research_memory.py`), a failure inside `sync_fd` or `sync_directory`, and power loss. Pinning: `tests/test_transaction_faults.py`, `tests/test_scenarios_recovery.py`, `tests/test_research_memory.py`.

Every declared canonical mutation now passes through `TransactionService`.
The service applies one bounded write set, checks artifact-level expected
revisions, validates the resulting repository, republishes disposable views,
and records exactly one append-only receipt under
`operations/transactions/`. A pre-commit failure rolls the complete write set back.
Interfaces discover the executable catalogue in
`system/contracts/capabilities.yaml`; they do not invent write paths.

Artifact revisions are coordination tokens, not replacements for Git history.
Revision zero is implicit for authored records that have not yet been changed
through the transaction service.

Rollback applies before receipt publication is proven durable. Once the receipt
is durable, a later bookkeeping failure preserves the commit and reports a
post-commit failure. Uncertain receipt publication preserves forward state and
the journal unless receipt absence is proven; reconciliation settles it.
Dependencies on this component may use its read-only fingerprint, digest and
revision helpers. They do not grant access to the transaction writer.

## Pinning tests

- `tests/test_transactions.py`
- `tests/test_transaction_faults.py`
- `tests/test_scenarios_recovery.py`
- `tests/test_research_memory.py`

## Binding ADRs

- `system/adr/ADR-018-operations-boundary-and-enforced-architecture-2026-10-03.md`
