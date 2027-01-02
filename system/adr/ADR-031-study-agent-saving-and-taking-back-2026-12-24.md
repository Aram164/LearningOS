# ADR-031: A Door and Receipt Form for the Study Agent's Saving

**Date:** 2026-12-24. **Status:** accepted. **Supersedes nothing.**

## Context

Aram's standing word of 2026-12-23 lets the study chat's agent keep
explanations, exercises and loose connections for one year without asking,
and stops it with one word in one file. That permission needs a write door
whose provenance cannot be claimed by an ordinary shell flag, a receipt that
names the exact policy and stable items being saved, and a way to take a save
back without touching anything Aram changed later.

## Decision

1. **The door and its entries.** `study-chat` is an ingress of its own
   (`INGRESS_STUDY_CHAT`), implemented like the Atlas Keeper's confined
   broker-internal ingress (`adapters/study_ingress.py`, parent side in
   `adapters/study_broker.py`). It passes only the `seal` and `capability`
   tools and only the capabilities `study.save` and `study.take-back`;
   `ingress_refusal` admits those two only at this door or with a normal
   approval, and refuses every other capability here. Channel is `codex`,
   approval kind `operator-approval`.
2. **One permission file.** `system/contracts/delegations/study-agent.yaml`
   has the same closed key set as `atlas-keeper.yaml`, is granted
   2026-12-23 and expires 2027-12-22, allows at most 8 operations per save,
   and stands at `status: suspended` until the Step 3 proof list is in the
   log. The study handler reads it on every study-chat write, checks keys,
   dates and `status: active`, and stamps `metadata.delegation_sha256` with
   the SHA-256 of its exact bytes. A missing, malformed, suspended or expired
   file, or a caller outside this door, needs the ordinary visible approval.
3. **Receipt form 75.** The v2 receipt metadata gains optional `run`
   (`{id, items: [{id, sha256}]}`), `created_ids` and `updated_ids`; a
   connection is named `FROM.KIND.TO` and fingerprinted by its row bytes,
   a note by its file bytes. `ingress` gains `study-chat`, and the closed
   `then` conditional gains a study-chat branch requiring
   `delegation_sha256`, channel `codex` and operator approval. Existing
   receipts in earlier formats stay valid; the change is additive.
4. **Earlier file fingerprints.** A materials-manifest file entry may carry
   optional `earlier: [{sha256, date, pages}]`, where `pages` maps an old
   positive page number to the new page number or `null` when the stored
   words were not found. Page 0 never validates. The handler writes this
   field itself; a caller sends only `size` and `sha256` (package 3.5).
5. **Known limit carried from ADR-024.** A process running as the same user
   can build the broker handshake on purpose. The door removes the ordinary
   one-flag route and makes the provenance honest and auditable; it is not a
   boundary against a deliberately hostile same-user process.

## Verification

Run `tests/test_study_save.py`, `tests/test_format_fixtures.py`,
`tests/test_contract_register.py`, `tests/test_contract_rebump.py`,
`tests/test_normative_corpus.py`, and `make contract`.

Amended by [ADR-037](ADR-037-one-validation-per-save-2027-01-02.md): the library is validated once, at the save, and not in the check before it.
