# Learning OS v3 — Validation Rules (Consolidated v3.1)

Structure is validated by `system/schema/*.schema.json` (canonical structural contracts). This file defines the **cross-file semantic rules** that JSON Schema cannot express. `tools/validate.py` enforces both. Severity: **E** = error (blocks acceptance), **W** = warning.

## What a passing run means

**Zero errors.** Warnings are visible and never block: `tools/validate.py`
exits 0 while reporting them, and the pre-commit hook is written to let them
through. That is deliberate — the warnings carried today are the measured
content debt of CRITIQUE-POINTS §1 (vague locators, missing angle detail), and
backfilling them is a decision Aram has deferred, not an oversight.

Deferring them cost the ability to tell a deferred warning from a new one.
`operations/validation-warning-baseline.yaml` restores it: every warning
signature — **(code, path) with its multiplicity** — is recorded, and
`.venv/bin/python tools/warning_baseline.py --check` fails on a new signature or a grown
one. A signature rather than a total, because a total is gamed by trading one
warning for another.

Two exact, named sets are excluded from the baseline — `BASELINE_EXEMPT_WARNINGS`
in `learning_os.domain.validation`, never a prefix, severity band, or path heuristic:

- **Environmental** (`ENVIRONMENTAL_WARNINGS`: `MATERIALS-OFFLINE`,
  `HYGIENE-VIEWS`, `HYGIENE-LOCK`, and the rest) describe the machine, not the
  content, and differ between one checkout and the next.
- **Dynamic advisory** (`DYNAMIC_ADVISORY_WARNINGS`: `WS-NEGLECT`,
  `INBOX-STALE`) are clock-derived: they can newly appear with no authored file
  changed, purely because days elapsed.

Both categories remain fully visible in normal `validate.py` output and normal
health reporting — exemption applies only to the baseline gate's regression
check. Every other warning code, including one not yet invented, is
baseline-managed by default: a new or grown signature fails
`warning_baseline.py --check` regardless of how sympathetic the cause. A
baseline-managed signature that *shrinks* is reported as a repair and passes;
it is never restored merely to match a prior total.

Adopting a new baseline is an explicit act with a stated reason
(`--update --note "…"`, or `--update --ratchet --note "…"` to adopt only
repairs — a ratchet never raises a count and refuses new or grown
signatures). An unexplained move is indistinguishable from a silent
regression.

## The normative corpus

- **E** `NORMATIVE-CORPUS-MISSING` — a `system/*.md` or `system/adr/*.md` file
  that `system/contracts/normative-corpus.yaml` does not classify.
- **E** `NORMATIVE-CORPUS-ORPHAN` — an index entry naming a file that does not exist.
- **E** `NORMATIVE-CORPUS-DUPLICATE` — one path indexed twice.
- **E** `NORMATIVE-CORPUS-EDGE` — a `supersedes`/`amends` edge to an unindexed path.
- **E** `NORMATIVE-CORPUS-CYCLE` — a supersession cycle; no rule in it resolves as current.
- **E** `NORMATIVE-CORPUS-STATUS` — retired by an edge but still `current`, or
  `superseded` with nothing superseding it.
- **E** `NORMATIVE-CORPUS-AUTHORITY` — a retired or frozen document still `binding`.
- **E** `NORMATIVE-CORPUS-NO-NOTICE` — a retired document whose own text never
  names what retired it. An agent that opens the file directly never sees the
  index, so the notice has to be in the document.
- **E** `NORMATIVE-CORPUS-ENTRYPOINT` — the declared entry point is missing,
  retired, or not binding.
- **E** `NORMATIVE-CORPUS-UNREADABLE` — the index or its schema cannot be read.

Errors rather than warnings: the failure mode is an agent reading a retired
rule as current, which is indistinguishable from the rule being wrong.

## Generated documentation

- **E** `DOC-BLOCK-STALE` — a generated documentation block is stale, missing,
  malformed or has an unreadable metadata owner. Capability counts come from
  the capability catalogue, predicate names from the semantic registry, CLI
  names from generated-parser request metadata and procedures from their index.
  Regenerate with `.venv/bin/python tools/doc_blocks.py --write`; the tool also
  compares schema command names with the actual generated parser. Checking is
  read-only. Unmarked synthetic learner-data roots without the documentation
  spine are outside this documentation check; any declared block activates it.

## Identity

- **E** IDs unique within each family (note, concept, source, workspace,
  program, module, component, unit, study map, stage, detour).
- **E** Every ID matches its entity-family prefix and lowercase kebab-case
  contract; component, unit, map, stage and detour references resolve.
- **W** Numeric suffix present without a collision counterpart (gratuitous suffix).

## References

- **E** Every note `concepts` entry resolves in the concept registry.
- **E** Every note `sources` entry resolves in the source registry.
- **E** Every relation `from`/`to` resolves; endpoints are distinct.
- **E** Every `supersedes` / `replaced_by` target resolves.
- **E** A question's `atlas_question.answer_notes` resolve to other existing notes; self references are refused.
- **E** Workspace IDs cited in COORDINATION.md dependencies resolve to active workspaces.
- **E** Evidence refs use a valid URI scheme (`note://`, `source://`, `concept://`, `workspace://`, `material://`, `project://`, `github://`, or https URL).
- **W** `material://` or `project://` URI does not resolve on disk (reported, not fatal — media may be offline).
- **E** `RESOURCE-ROUTE-OWNER` — a stage resource names a route that belongs to another unit.
- **E** `REF-RESUME-OWNER` — the resume pointer's module, unit, current study map and stage are each known but do not resolve together (the declared module does not own the unit, the named map is not the unit's current map or belongs to another unit/module, or the stage is not in that map). The manifest publishes no pointer in this state. Governed recovery: make an explicit stage action, which rewrites the pointer in the same transaction, or correct `curriculum/resume.yaml`; `los resume` otherwise follows its governed recovery path — the open study choices as an explicit selection menu first, the historical trail only as labeled context (ADR-023).

## Registries

- **E** No duplicate relation edges (same from/type/to).
- **E** Relation `type` is one of the eight supported types (no `related-to`).
- **E** No cycle among `requires` / `builds-on` edges. Semantic relation types may cycle; only the strict subgraph defines learning order.
- **W** Alias collision: one alias maps to multiple concepts.
- **W** Two source records share title+author or identical URL/identifier (duplicate candidates).
- **E** Concept records contain no body/explanation fields beyond short description.
- **E** `CONCEPT-DOMAIN-HINT` / `NOTE-DOMAIN-BUCKET` — every `domain_hints` entry on a concept and every top-level bucket folder under `knowledge/notes/` is a single-segment lowercase kebab-case slug (`^[a-z0-9]+(?:-[a-z0-9]+)*$`, excluding presentation-reserved `ungrouped`).
- **E** Every `sources/collections/*.yaml` file validates against `collections.schema.json`; filename is kebab-case; every entry's `source` resolves to a registered source.
- **E** Every thematic-group reference on a module, source or collection resolves in `curriculum/thematic-groups.yaml`.
- **E** Every `topic-pack` collection has one explicit non-empty `purpose`; file order remains its manual item order.
- **W** A source is listed more than once within the same collection.

## Ownership boundaries

- **E** No canonical file depends on anything under `generated/` as an input.
  A bare mention of the `generated` directory names no artifact and is prose
  about the tree, not a dependency on it; the dated observation records under
  `work/complaints/` are evidence about the system and are exempt, because
  nothing derives from them.
- **E** No file under `generated/` is tracked by Git.
- **E** COORDINATION.md contains no ISO date equal to any partitioned academic
  module attempt date (exam-date duplication), and no `status:` restatements of
  workspace state. A date written as `archived YYYY-MM-DD` dates a workspace move
  and does not count.
- **W** A `role: crosswalk` note contains Markdown tables whose headers match evaluation vocabulary (strengths/weaknesses/level/best-for) — judgments belong in source records.
- **E** Academic module attempt dates are chronologically ordered per module;
  `grade` only on `passed` attempts or completed modules; `result: registered`
  only on the latest attempt. Academic-only fields are not required on skill,
  project, or foundation modules.

## Curriculum v2

- **E** Exactly one program is the active default Bachelor's program; Skills
  and Thesis/Projects are non-semester active areas.
- **E** Partitioned module records are complete against the frozen legacy
  registry during migration; once a partition exists, it is authoritative.
- **E** Every module's `unit_order` contains all and only its units, once each,
  and agrees with the numeric `order` on those units.
- **E** Every component ID is stable and owned by the same module as its units.
- **E** Every unit has one owning module, a valid kind/status, resolvable scope
  sources and artifacts, and at most one current study map.
- **E** Every current map points back to its unit/module, has ordered unique
  stages, and names exactly one current active/paused stage when operational.
- **E** Stage working notes and attachments remain inside the owning unit's
  stage folder. Source actions use registered source IDs and exact locators
  where selection is required.
- **E** Detours name an originating stage, classification, and return stage;
  open required-now detours pause their origin rather than silently replacing
  it.
- **E** Module source maps use global source IDs, declared roles, valid unit
  routes, and do not duplicate global evaluations.
- **E** V2 workspaces declare `program_ids`, `module_ids`, and `unit_ids`;
  relationships are not inferred from titles or prose.
- **E** The resume pointer, if present, resolves to one map/unit/stage but has
  no filtering semantics.
- **E** Only `curriculum/quarantine/index.yaml` is normally loaded from the
  Future Master's Planning boundary; its prospective content is absent from
  records, counts, indexes and generated manifest text. Job learning has no
  carve-out: `program-job` modules validate and project like every other module.
- **E** Shelving apply accepts explicit existing proposal IDs and approved
  destinations only. General AI has no write capability.
- **E** Session closure stages only its temporary action ledger and always
  excludes every `.canvas` file, regardless of the default name Obsidian assigns.

## Plan rigour (CRITIQUE-POINTS 1, 2026-08-24)

A plan can satisfy every rule above and still not tell you where to start or why
this source rather than that one. These checks are about the *content* of a
route, and the definitions they enforce are in `PLAN-CREATION-SOP.md`.

- **E** `LOCATOR-ANGLE-FUSED` — no locator carries the angle appended after an
  em dash. The angle is a field (`angle`); the fused form was the pre-2026-08-24
  representation and must not return. Detected as a sentence-shaped tail
  carrying no page, section or file reference, so a legitimately titled locator
  (`Lecture 2 — Linear Regression`) does not trip it.
- **W** `LOCATOR-VAGUE` — a book or paper route names a chapter but no page
  range; or a route of any format hedges ("selections", "topic-matched",
  "relevant") instead of naming the material.
- **E** `ROUTE-LOCATOR-DUPLICATE` — distinct rich routes in one source/unit
  group must have distinct explicit locators after whitespace normalization.
  This is an authoring constraint, including intentionally overlapping material.
- **E** `ROUTE-VAULT-LOCATOR-MISMATCH` — a route's locator names another
  registered or sibling file while omitting its own `material://` vault filename.
  Book locators that name only chapters/pages remain valid; matching normalizes
  Unicode and case and checks complete filenames.
- **W** `ROUTE-ANGLE-MISSING` — a rich route declares no `angle`.
- **W** `ROUTE-ANGLE-DETAIL-MISSING` — a route has a one-line `angle` but no
  `angle_detail` for the hover.
- **W** `ROUTE-NO-TARGET` — a route names no `locator`, `url` or `vault_path`.
- **W** `SOURCE-PLAN-PATH-MISSING` — a study map's repository-relative
  `source_plan.path` does not resolve to a file. A reference URI such as
  `note://…` is checked as a URI instead, a web address is left to the online
  audit, and a `Job/…` origin label from the mini-plan migration names a frozen
  legacy original and is not followed.
- **W** `SOURCE-PLAN-PATH-EXTERNAL` — a study map's `source_plan.path` is an
  absolute path, contains `..`, or escapes the repository through a symlink.
  Cite the reviewed record inside the repository, such as the coverage audit
  in the workspace's `outputs/`.
- **W** `RESOURCE-SCOPE-ROUTE-UNDECLARED` — a stage resource teaches an authored material route that the module's source map does not declare for this unit (undeclared, or owned by another unit).
- **W** `RESOURCE-SCOPE-NO-SOURCE` — a stage resource names no `source_id`, so module adoption cannot be checked.
- **W** `RESOURCE-SCOPE-UNADOPTED` — a stage resource names a source the module's source map does not declare.
- **W** `RESOURCE-SCOPE-NO-DISPOSITION` — the module declares the source, but the unit has no recorded source disposition for it.
- **W** `RESOURCE-SCOPE-NO-ROUTE` — the unit's source disposition is recorded, but no route for this unit matches the resource's source and locator.
- A write that moves a row between scope codes counts as a new signature; bind the row completely in one write.
- **W** `ANGLE-DIVERGES-FROM-ROUTE` — a stage's angle differs from its route
  without a current `angle_review`. A reviewed refinement preserves the
  deliberate stage purpose; a correction additionally names inspected local
  material, its exact content digest, and locator. The attestation names its
  actual reviewer and never grants learning credit or source verification
  beyond the cited scope.
- **W** `ANGLE-REVIEW-STALE` — the review no longer matches its route, source
  identity, stage purpose, or placement. Correction evidence must still resolve
  to that route's exact local file with the recorded digest. Re-review changed
  inputs; do not carry an old review forward by changing its fingerprint alone.
- **W** `ANGLE-REVIEW-UNVERIFIED` — a correction review whose evidence file is
  not on this machine (the materials tree is offline or the file is absent),
  so the recorded digest cannot be checked. Environmental and baseline-exempt,
  like `MATERIALS-OFFLINE`: visible in every run, never a regression. Re-run
  with the tree mounted; a fingerprint mismatch stays `ANGLE-REVIEW-STALE` in
  both environments.

These are warnings and not errors on purpose. The backfill is incremental
(WORKFLOWS §6a repays visibility debt on use, never in bulk), and a rule that
blocked every commit until 2,268 rows were rewritten would be switched off
rather than satisfied. The counts are the point: they are the measured size of
the debt, reported in `generated/study-plans.md`.

## Runtime review (§19.6, first slice)

A stage carrying runtime semantics (`runtime_target`, or any resource with an
`affordance`) must carry a `runtime_review` attestation naming the declared
reviewer and a fingerprint over the reviewed payload (`runtime-review-v1` +
stage id + `runtime_target` + sorted `(route_id, affordance)` pairs).

- **W** `RUNTIME-REVIEW-MISSING` — runtime semantics present, no attestation.
- **W** `RUNTIME-REVIEW-STALE` — the payload no longer matches the fingerprint;
  re-review and refresh it.

An imported map (`unit-map-import`, `module-plan-import`, a unit plan
revision) may declare a review without its fingerprint: the import fills it
from the stage it writes. A fingerprint already written is kept, so a stale
review stays stale until someone re-reviews it. A compact `resource_insert` or
`resource_append` renews one by naming `runtime_review` in the operation.

A human or agent who actually performed the review may attest it. An agent
uses its own truthful identity, never Aram's identity for an agent review.
The same rule governs first-map declarations and renewed reviews; no review
is claimed merely because the import can compute a fingerprint. Learner
content review under OPERATOR boundary 2 remains a separate requirement.

Warnings, never errors: the invariant is being introduced into existing
authored state. `reviewed_by` is a declared attestation, not authenticated
proof — the transaction history proves when the metadata was written, not the
cognitive act of review. Review provenance is not pedagogical validity: a
current attestation says the payload was reviewed and is unchanged, never that
the underlying activity validly elicits the claimed evidence.

## Operating contract

- The vendor-neutral operating entry is `system/OPERATOR.md`. The repository's
  `CLAUDE.md` points to the short adapter in `system/CLAUDE.md`, and the
  `LearningOS/` project-root entry links to that adapter. The detailed policy
  lives in `system/OPERATOR-POLICY.md`.
- **E** Living operator instructions never copy the current data or manifest
  contract number. They point to the producer-owned declaration, while dated
  ADRs and contract history remain free to name historical versions.

## Files

- **E** A note's filename equals `<id>.md`; a mismatch between filename and frontmatter ID is an error.
- **E** Every `attachments` entry resolves to a file under `knowledge/attachments/<note-id>/`.
- **W** A folder under `knowledge/attachments/` has no owning note referencing it (orphaned attachments).
- **W** Binary files under `knowledge/` outside `attachments/` (books/slides belong in materials).
- **W** Items in `work/inbox/` older than 14 days (unrouted capture — the inbox should trend toward empty).

## Workspaces

- **E** Required body sections present (Objective, Current Scope, Open Questions, Next Action).
- **E** Archived workspaces are excluded from generated concept/source indexes.
- **W** More than 7 non-standing active workspaces.
- **W** Active non-standing workspace untouched (per Git) for 21+ days (neglect signal — surfaced in the coordination view).

## Links

- **E** Internal Markdown links (relative paths, `note://` etc.) resolve.
- Online-only (`--online` flag): **E** external URL unreachable after HEAD and bounded-GET checks.
- Online-only (`--online` flag): **W** external URL is access-controlled (`401`, `403`, or `429`) and cannot be verified automatically.

External checks never slow or block ordinary offline validation. The deliberate
online gate blocks confirmed link rot while keeping authentication and rate
limits advisory.

## Hygiene sweep (ADR-004, 2026-08-03)

Every hygiene finding *about the repository's contents* is **W** — they announce
mess the moment it exists so it never accumulates into an audit session; they
nag, never block. The exception is `GIT-HISTORY`, which is not a finding about
the contents but a statement that a check could not be made at all.

- **E** `GIT-HISTORY` — Git history could not be read, so a check that depends
  on it (`HYGIENE-VIEWS`, `WS-NEGLECT`) reached no conclusion. Raised by
  `learning_os.store.session.githistory`, which distinguishes a tree that genuinely has no
  history — an export, an unborn branch, an empty repository — from a Git that
  failed to answer. The first is still an ordinary empty result; only the second
  is this error. It is an error rather than a warning because the alternative is
  reporting a clean repository on the strength of a question nobody answered,
  and it is deliberately **not** in `DYNAMIC_ADVISORY_WARNINGS`: `WS-NEGLECT` is
  exempt from the warning baseline because it moves with the clock, and a failed
  read must never inherit that exemption.
- **W** `HYGIENE-LOCK` — a `.git/index.lock` older than 10 minutes (repository
  or container repo): a crashed git process is silently blocking all commits.
- **W** `HYGIENE-VIEWS` — `generated/manifest.json` absent or older than the
  last commit: the post-commit rebuild did not run (`make views`).
- **W** `HYGIENE-UNFILED` — a loose `.md` outside the legal drop zones
  (repository root beyond README/CLAUDE, `knowledge/` root, bucket-less
  `knowledge/notes/`, `work/` root beyond COORDINATION, `records/`/`sources/`,
  a workspace root beside CONTEXT.md). `work/inbox/`, workspace subfolders and
  the Garden are exempt by design.

Legacy and sibling code repositories are not hygiene roots. Legacy verification
is available only through the deliberate, exact-allowlist
`legacy.archive.inspect` workflow. External worktrees such as Stratum sit
outside LearningOS's canonical roots and are never traversed by validation.

## Generated outputs

- **E** `generated/` contains only the defined deterministic outputs and rebuildable tool caches; agent-computed artifacts (plans, source menus, draft summaries, recommendations) live in workspaces, and promoted chapter summaries live in `knowledge/summaries/`, never in `generated/`.
- **E** Regeneration after deleting `generated/` reproduces byte-identical outputs except timestamp fields.
- **E** Every generated file carries a generated-file warning header.
- **E** Manifest covers every canonical record; index entries resolve; backlinks equal the inverse of canonical forward references.

## Transaction and Project validation

Validation checks first-class Project records, project aliases, project
relationships, capability contracts, and append-only transaction receipts.
A project relationship must resolve to a supported projected target. A
transaction receipt must conform to readable Receipt v1 or authoritative
Receipt v2 and have a unique ID.
The revision ledger is operational metadata and is not interpreted as a
receipt.

- **E** `AI-REQUEST-ID`: every `operations/ai-actions/requests/*/request.yaml`
  bundle carries an `id` matching `^ai-request-[a-z0-9]+(?:-[a-z0-9]+)*$`; any
  other id breaks every projection read, so the bundle must be removed or
  renamed until reads can publish the manifest.
- **E** `AI-REQUEST-BUNDLE`: every request bundle parses as YAML and contains
  a mapping; an unparseable bundle is an error naming its file.
- **E** `TRANSACTION-RECEIPT`: no two committed receipts share one
  idempotency key — ledger loss followed by key reuse commits twice, and
  replay can prove at most one of the pair.
- **E** `TRANSACTION-IDEMPOTENCY`: `operations/transactions/idempotency.yaml`
  parses when present (a missing file is fine: no gateway writes yet), and
  every row resolves via the shared `learning_os.store.evidence` checklist
  against its committed receipt (`schema`, `id`, `request`, `snapshot_*`,
  `artifact_revisions`, live revision floor, `writes`, and authority grants,
  omitting only live capability catalog scope comparison for historical rows;
  a present AI-action delivery bundle is hash-verified); a missing or
  tampered receipt or contradicted ledger fails closed naming the idempotency key.
- **W** `TRANSACTION-DELIVERY-UNVERIFIED`: when the approved AI-action delivery
  bundle is absent, whole-ledger validation checks digest formats, the request
  write, and the policy of the claimed action. It reports that the delivery's
  delegated grants could not be verified. This environmental warning is
  baseline-exempt because Git checkouts omit the bundles. Gateway replay and
  Diagnostics require the original bundle to verify those grants.
- **E** `TRANSACTION-CHAIN-BREAK`: committed `writes` entries for gated
  plan/module/program/source-map records (`curriculum/modules/*/units/*/study-map.yaml`,
  `curriculum/modules/*/source-map.yaml`, `curriculum/modules/*/module.yaml`,
  `curriculum/programs/*.yaml`) must chain `sha256_before == previous.sha256_after`
  across chronologically ordered committed receipts, sharing the implementation
  in `learning_os.store.receipt_chain` with `tools/receipt_drift.py`. Explicit
  migration receipts (`capability: migration.*` or `metadata.migration`) are
  exempt, and historical pre-gate breaks may be recorded in
  `operations/receipt-chain-baseline.yaml`.
- **E** `TRANSACTION-DRIFT`: any receipt-tracked record whose live on-disk
  SHA-256 digest differs from (or was deleted after) its latest committed
  receipt `sha256_after`, and is not covered by a valid `historical_drift`
  entry in `operations/receipt-chain-baseline.yaml`, fails validation (absent
  gitignored AI-action handoff files under
  `operations/ai-actions/{requests,deliveries,incoming}/` are skipped on clean
  checkouts, while any present file whose digest differs or is a symlink still
  fails). Learner prose is the one exception, below.
- **W** `TRANSACTION-DRIFT-PROSE`: the same drift on receipted Markdown under
  `knowledge/`, `curriculum/` or `work/` (notes, unit notes, exercise sheets,
  workspace context) that still exists on disk. These are the learner's own
  files, read and written in Obsidian, so a hand edit is reported rather than
  refused: as an error it stopped every gateway write until the edit was
  reverted. Writes stay safe because every sealed or UI write carries the
  canonical snapshot, which the edit has already moved, so nothing is written
  over it unseen. A deleted note, and drift anywhere else, stays
  `TRANSACTION-DRIFT`. Amended 2026-11-20 (S1 closure check of D-03).
- **E** `TRANSACTION-CHAIN-BASELINE`: `operations/receipt-chain-baseline.yaml`
  (schema `receipt-chain-baseline`) parses, matches its schema, and pins only
  genuine historical breaks/drifts by exact transaction id, path, and SHA-256
  digests; a malformed file exempts nothing.
- **E** `MIGRATION-PROVENANCE-RETIRED`: `type: migration-provenance` is
  retired (D-24); any `operations/migrations/*.yaml` file carrying
  `type: migration-provenance` is rejected except the unmodified historical
  receipt artifact `operations/migrations/job-quarantine-collapse-v1.yaml`.

### Committed history against the revision ledger

The gateway raises an artifact's revision only by one, under the operator
lock, in the same atomic commit as the receipt that records the step, and it
never removes a ledger key (a deletion raises the revision too). A receipt
the ledger contradicts therefore proves the ledger was moved outside the
gateway — a git stash, reset or checkout that took `revisions.yaml` back
while the receipt stayed. Both checks cover every committed receipt, v1 and
v2, and read the per-receipt cache, never re-parsing a receipt. Replay checks
the same floor for one receipt, but only when its idempotency row is
resubmitted, and a rollback removes that row with the ledger.

- **E** `TRANSACTION-REVISION-FLOOR`: for every artifact, the live ledger
  stands at or above the highest revision any receipt recorded for it. The
  error names the receipt holding that revision.
- **E** `TRANSACTION-REVISION-REUSED`: no two receipts record one artifact
  reaching the same revision. A write after a rollback raises the ledger
  again and so satisfies the floor; the duplicate claim is then the only
  trace of the rollback left. The error names the later receipt and, in its
  message, the earlier one.
- **E** `TRANSACTION-RETIREMENT`: `operations/revision-retirements.yaml`
  (schema `artifact-revision-retirements`) parses, matches its schema, and
  names only real claims: each entry's `transaction` is one committed receipt
  and each of its `artifacts` is a revision that receipt recorded, retired
  once. A malformed record retires nothing.
- **W** `TRANSACTION-REVISION-ORPHAN`: a canonical entity key in
  `operations/transactions/revisions.yaml` (`note-*`, `concept-*`,
  `ability-*`, `source-*` other than `source-map-*`, `workspace-*`,
  `program-*`, `module-*`, `unit-*`, or `study-map-*`) has no live
  canonical record — typically a hand rename or deletion outside the
  gateway.

A retirement entry is how a rollback that cannot be undone is recorded
instead of hidden. It removes the named claims of one receipt from both
checks; every other claim on the same artifacts, including any later
receipt's, is still checked. Retiring a claim accepts the loss of what that
transaction wrote, so the learner decides it, like closing a critique point.
First restore the rolled-back state if it still exists, for example from a
stash. A redo through the gateway records the same revision again, so the
original claim must be retired before the redo can commit.
