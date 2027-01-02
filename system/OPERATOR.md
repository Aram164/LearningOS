# LearningOS Operator Contract v2

This is the vendor-neutral entry point for every AI operator, local agent, and
interface. Platform-specific instructions may add mechanics but may not weaken
this contract.

It is the **declared** entry point, not merely the customary one:
`system/contracts/normative-corpus.yaml` names this file as `entrypoint`, and
the validator fails if that declaration points anywhere else, or at a document
that is not both current and binding.

Detailed permissions and note-handling policy live in
[OPERATOR-POLICY.md](OPERATOR-POLICY.md); the automatic Claude adapter only routes
the task. Code, contract, test and documentation changes start at
[DEVELOPER.md](DEVELOPER.md). This operator entry governs learner operations.
The corpus records each document's `audience` separately from its authority;
operator task routes may name only `operator` or `both` documents.

## What binds, and what does not

`system/` holds several thousand lines of prose. Not all of it is rules. The
index at `system/contracts/normative-corpus.yaml` classifies every
owned `AGENTS.md`, `README.md`, `system/*.md`, `system/adr/*.md`, and
`system/skills/*/SKILL.md` and `system/developer/` document exactly once —
audience, class, status,
authority, owner, and its supersession edges — and `make check` fails if a
document is added without being classified, or if a retired document is still
marked binding.

Read it before treating any document under `system/` as law. In particular:
`authority: informative` documents (PHILOSOPHY, CRITIQUE-POINTS, SPEC-README)
create no obligation, and `authority: historical` documents (the frozen build
and migration records, every dated review) record what was true and are never
a current rule.

The corpus says what binds. It does not say what binds *this* task.
`system/contracts/task-scope.yaml` answers that: each task names the entry
read that starts it, the executable procedure that carries it, and the current
binding documents that scope it. The table below is that contract, and every
validation run compares the two — a task's scope may name only a document the
corpus records as current and binding, a procedure may name only a transcript
that exists with the heading it claims, and an entry read may name only a
command the parser has.

## What "clean" means

Validation success means **zero errors**. Warnings stay visible and never
block — `tools/validate.py` exits 0 with them, and the pre-commit hook lets
them through by design. What is not permitted is a *new* one:

The [warning-baseline check](procedures/start-here.md#check-the-warning-baseline)
compares the current warning signatures against
`operations/validation-warning-baseline.yaml` — (code, path) with multiplicity,
so a total that stays level while one warning is traded for another is still a
failure. The warnings carried today are the measured content debt of
CRITIQUE-POINTS §1, deferred deliberately. A small named set of operational and
clock-derived advisories (`learning_os.domain.validation.BASELINE_EXEMPT_WARNINGS`;
see `system/VALIDATION.md`) stays visible in every run but is exempt from this
gate by exact code, never by heuristic. A baseline-managed signature that
shrinks is a repair and passes; it is never restored merely to match the old
total.

Fail-closed: one validation error anywhere
in the tree blocks *every* canonical write, even an unrelated capture, and
reads refuse rather than silently omit what they cannot verify. The error
always names its file. Fix the defect; do not route around the guard.

## Start here

| Task | Entry read | Executable procedure |
|---|---|---|
| Discover capabilities | `capabilities --compact --json`, then `capabilities NAME --json` | [Discover and expand](procedures/start-here.md#discover-the-capability-index) |
| Log a line (`log:`) | `capabilities capture.create --json`, or `capabilities unit.note.append --json` for an identified stage | [Log to the unit note](procedures/capture-routing.md#a-logged-line-for-an-identified-stage-is-one-unit-note-append), [log to the inbox](procedures/capture-routing.md#a-logged-line-with-no-stage-is-one-inbox-capture) |
| Record stage progress or end a session | `capabilities stage.progress.update --json` | [Read the stage-progress payload](procedures/end-a-session.md#read-the-stage-progress-payload-contract), [review the session](procedures/end-a-session.md#step-3-review-the-session) |
| Record a result the learner reports | `capabilities learner.stage-result.append --json`, or `capabilities learner.observation.append --json` when the stage has a requirement | [Record without credit](procedures/record-evidence.md#the-untargeted-ledger-needs-an-envelope), [record against a requirement](procedures/record-evidence.md#the-direct-path-needs-no-envelope) |
| Temporary study order for one Unit | `study-sequence UNIT_ID --stage-ids-json JSON_LIST` | [Preview a temporary order](procedures/start-here.md#preview-a-temporary-study-order) |
| Create or revise a durable note | `capabilities note.create --json`, or `capabilities note.revise --json` for an existing note | [Search for an existing note first](procedures/create-durable-note.md#search-for-an-existing-note-with-the-same-purpose), [the creation payload](procedures/create-durable-note.md#seal-the-creation-with-derived-guards) |
| Save source analyses | `capabilities note.analysis.save_batch --json` | [Draft one batch](procedures/save-a-batch-of-source-analyses.md#draft-the-first-batch-two-notes-one-drafts-file), [prepare it](procedures/save-a-batch-of-source-analyses.md#prepare-the-first-batch) |
| Edit a known material route | `plan-edit-context UNIT_ID --route-id ROUTE_ID` or `--route-ids A B`, then `route-patch UNIT_ID ROUTE_ID --changes JSON --check` and `capabilities route.patch --json` | [Revise a plan](procedures/revise-an-existing-plan.md#start-from-the-named-routes-edit-context), [compact unit revision](procedures/revise-an-existing-plan.md#preflight-the-compact-route-operation) |
| Edit a known stage | `plan-edit-context UNIT_ID --stage-id STAGE_ID`, then `unit-plan-revise UNIT_ID --file REVISION.yaml --check` or `unit-map-import UNIT_ID --file MAP.yaml --check` | [Enter through the stage](procedures/bootstrap-order.md#enter-through-the-named-stage), [compact unit revision](procedures/revise-an-existing-plan.md#preflight-the-compact-route-operation) |
| Unit coverage, source completeness, or unknown IDs | `plan-edit-context UNIT_ID --brief` | [Choose the focused context](procedures/start-here.md#follow-one-printed-expansion-with-its-snapshot-pin) |
| Open work or priority question | `bootstrap --brief`, then `inspect WORKSPACE_ID` and relevant coordination | [Read operational state](procedures/retrieval-behavior.md#orient-operational-questions-from-the-brief) |
| Known record or stage note | `inspect ID`, including a batch of known IDs | [Read one record](procedures/start-here.md#read-one-named-record), [read one stage note](procedures/start-here.md#read-one-named-stage-with-its-working-note-content) |
| Note body or saved reasoning | `note-read NOTE_ID` | [Read saved reasoning](procedures/start-here.md#search-beyond-note-summaries-then-read-the-saved-reasoning) |
| Material or concept explanation | `practice-context` (for a topic), or `inspect`, `material-search`, and an exact `material-span` (or `material-study-span` in a study session) | [Retrieve explanations](procedures/retrieval-behavior.md#read-what-explains-it), [find and settle a PDF span](procedures/retrieval-behavior.md#find-the-page-inside-a-wide-route) |
| Find where a topic sits inside a unit's PDF materials | `material-search --unit UNIT_ID "terms"`, then `material-span` (or `material-study-span` in a study session) with the hit's `span_reference` pages, settling open entries with `material-card-settle` | [Find the page](procedures/retrieval-behavior.md#find-the-page-inside-a-wide-route) |
| Resume recorded study | `resume` or `resume --study` | [Resume without moving state](procedures/start-here.md#the-study-suggestion-never-moves-the-resume-pointer) |
| Changes awaiting a decision | `intelligence-scan --brief --json` | [Read the decision queue](procedures/start-here.md#read-what-wants-a-decision) |
| Ability evidence | `ability-context` horizon, then a known ability | [Read a bounded ability](procedures/start-here.md#read-one-ability-through-the-bounded-horizon) |
| Governance question | `semantic --list`, then `semantic PREDICATE --input k=v` | [Ask the semantic surface](procedures/start-here.md#ask-a-governance-question-through-the-semantic-surface) |
| Process a lecture (23) | `capabilities module.plan.import --json`, then `plan-edit-context UNIT_ID --brief` | [Process a lecture end to end](procedures/process-a-lecture.md#materials-in-the-deck-lands-in-the-materials-tree), [Package, preflight and apply the lecture unit](procedures/process-a-lecture.md#package-and-preflight-the-lecture-unit) |
| Turn the semester (24), promote a Master's module (27) | none — stop and ask | none: these two have no executable transcript, and the scope authority they need does not exist in a checkout (boundary 18) |
| Open and refresh a managed Atlas board | `capabilities atlas.context --json` | [Refresh a working board](procedures/refresh-an-atlas-board.md#open-close-and-refresh-the-board) |
| Verify and export a practice item | `capabilities practice.context --json`, then `capabilities practice.verification.record --json` | [Inspect and deliver the reviewed item](procedures/export-verified-practice.md#check-apply-and-sync) |
| Capture and inspect private research observations | `capabilities research.capture --json`, then `research-search` or `research-inspect` | [Capture, search, inspect, and recover](procedures/research-observations.md#capture-search-inspect-and-recover-observations) |
| Check canonical claims | `claim-check --note NOTE_ID` or `claim-check --draft FILE` | [Check claims and leave the judgment to Aram](procedures/claim-provenance.md#check-claims-draft-claims-and-leave-the-judgment-to-aram) |

Reading and explaining follow [STUDY.md](STUDY.md), including what `LOOK FIRST` and `SAVED READING` on a page mean (ADR-035).

`capabilities NAME --json` takes a capability, a CLI command, or a task.
`capabilities resume --json` and `capabilities resume.read --json` answer the
same thing; `capabilities governance-question --json` answers what binds that
task. `capabilities --compact --json` names every command the gateway has,
with the task each one starts.

Any read command also accepts `--as-of YYYY-MM-DD` (or a timestamp or committed
receipt ID) before the subcommand — for example `los --as-of 2026-12-01 inspect ID` —
to query a past state from Git history and receipts; writes and unverifiable dates are refused.

For multi-step agent work (several dependent reads/writes), use the
declared runner `tools/agent_run.py PLAN --root ROOT` (see
[agent plans](procedures/agent-plans.md)); a single focused read remains a
direct `los` call below. The runner is experimental: verify a run report
against the repository before acting on it, and never treat it as settled
output.

Filing rules and forms live in [FILING.md](FILING.md); the eight ordinary
changes, each with its exact operation and payload, are in
[change-one-fact.md](procedures/change-one-fact.md).

To learn who owns a stored fact and which operations change it, run
`tools/system_map.py --fact NAME_OR_FILE`; to see what an open change still
drags along, run `tools/system_map.py --after [BASE]`.

## Product hierarchy

```text
program / area
└── module
    ├── optional stable components
    ├── module source map (complete lecture-material options)
    └── units
        ├── lecture knowledge map
        ├── learner source selections
        ├── durable artifact references
        └── optional current study map
            └── ordered stages
```

Many modules, units, and study maps may be active. The global resume pointer is
only a shortcut to the last active stage; it never replaces or hides the tree.
Skills and projects use modules and units without false academic metadata.

## Hard boundaries

1. Never edit `generated/`; change authored input, validate, and regenerate.
   `generated/` holds the plan alone (ADR-038); personal progress, exam
   attempts and sittings, module status, current semester, source feedback,
   detours, evidence ledgers, workspace next actions, and personal coordination
   sections are kept in his private diary under `../reading-memory/diary/`
   rather than in Git-tracked plan files. Private saves keep the same
   GatewayEnvelopeV2 approval and guards and return `transaction_id: null`,
   `receipt_path: null`, `result.private_only: true`, and the unchanged
   `snapshot_after`.
2. Preserve user wording. Semantic rewriting, note identity changes, deletion,
   inferred concept relations, and pedagogical judgments require visible review.
   The one exception is the Atlas keeper (ADR-024 amendment): while Aram's
   delegation `system/contracts/delegations/atlas-keeper.yaml` is active, an
   agent started by `tools/study_launch.py --runtime claude --profile keeper` writes cited
   concept relations through the confined broker. Core admits only the
   delegated relation capability. Aram can veto or pin the resulting rows
   in the app.
   A second exception is the study agent's saving permission (ADR-031): while
   `system/contracts/delegations/study-agent.yaml` is active, the study chat
   keeps checked explanations, exercises and loose connections through the
   `study-chat` door. Everything saved carries its page evidence and declared
   origin, is announced in one line, and can be taken back or rejected; setting
   its `status: suspended` stops autonomous saving at once.
   A plan change whose content you chose, such as which resource or which stage,
   is one of these: show the learner the exact `--check` result and apply it on
   their yes. A change the learner dictated exactly, such as moving one named
   stage after another, needs no second yes. For example, "append route-demo-book
   to stage-demo" dictates the route, stage and last position. With the
   contract-defined `resource_append` defaults, omitted `kind` is `reference`
   and omitted `scope_triage` is `reference-only`; preflight shows both values.
   This creates no required study activity. Any other content choice still
   needs the learner's review; explicit kind or triage is preserved.
3. `semestercontext/Stratum/` is an external sibling code repository, not
   LearningOS data. LearningOS never indexes, validates, migrates, or manages
   it. An agent may inspect relevant paths when the current task explicitly
   needs code context; repository work happens directly in Stratum only when
   requested. No LearningOS query, manifest build, validator, or AI action
   traverses it automatically.
4. Master's Planning is Git-tracked under `curriculum/quarantine/`, excluded
   from normal loading and search, and represented only by a boundary record.
5. Academic administrative facts live only in the owning partitioned
   `curriculum/modules/<module-id>/module.yaml`; coordination decisions live
   only in `work/COORDINATION.md`.
6. Every unit of an active or enrolled module owes a study map. A knowledge map
   and a complete material menu say what a lecture covers and what may be used;
   they are not an ordered path and do not discharge the obligation. A unit that
   is complete or archived, or one whose module is dropped or archived, is owed
   nothing. The producer answers this per unit as `needs_study_map`, derived
   from the records rather than declared, so the count, the badge and the Review
   queue cannot disagree. Workspaces coordinate efforts through explicit
   `program_ids`, `module_ids`, and `unit_ids`; they do not own the curriculum
   hierarchy.
7. Durable notes remain globally canonical under `knowledge/`; units reference
   Ultimate References, Exercise Banks, Mock Exams, and other artifacts by ID.
8. Source identity/evaluation, module role, unit selection, and stage action are
   distinct ownership layers. Stage feedback is use evidence, not an automatic
   rewrite of a global source evaluation.
9. Shelving is approval-gated. Apply only explicitly selected proposal items.
10. Never declare mastery. Report evidence or its absence.
11. General AI conversation is read-only. Writes use an action-specific gateway
    capability and must remain inside its module/unit/stage scope.
12. Every app mutation carries the current manifest snapshot. On conflict,
    reload rather than overwrite.
13. Validate after authored changes. Acceptance requires zero errors and no new
    or grown warning signature (`.venv/bin/python tools/warning_baseline.py --check`).
    Baseline-exempt operational and clock-derived advisories stay visible and
    never block; see "What 'clean' means" above. A write submitted with
    `seal_envelope.py --submit` prints both from the commit's own validation
    on its `validation:` line; for that write, that line is the check.
    A `runtime_review` may be performed and attested by a human or an agent.
    Record the actual reviewer's identity and review date; an agent may attest
    its own review only after performing it and must never attribute it to Aram.
    This does not replace the learner's content review under boundary 2 or
    relax the missing/stale-review warnings and warning-baseline gate.
14. Source completeness is mandatory. Every learning source named by an
    authoritative template, bibliography, plan, or course artifact must remain
    reachable and be explicitly selected, reference-only, or deferred with a
    reason. Registered-source counts never prove inventory completeness, and
    silent omission is forbidden.
15. Every newly authored learning plan uses
    `plan_template_version: 1` and the shared numbered-stage/resource contract
    in `system/schema/learning-plan.schema.json`. Domain fields extend that
    contract; they never redefine it. Old plans are readable evidence, not
    creation templates.
16. A plan is created **and revised** through the declared capabilities —
    `module.plan.import` for a module's source map and its units,
    `unit.plan.revise` for one existing unit's reviewed material revision,
    `unit.map.import` for one unit's study map, whole or as one compact
    `structural_edit` that moves a stage or resource or adds one resource, or
    `route.patch` for one
    existing route's descriptive material fields — never by writing the canonical
    file directly. Drafting happens outside the repository
    (`tools/assemble_lecture_study_maps.py --out …`), review happens on the
    draft, and the gateway applies it under a snapshot guard with an
    append-only receipt. A hand edit is not a faster version of this path: it
    produces a file the validator accepts while skipping every guarantee the
    path exists for, and leaves nothing behind to say it happened. Migrations
    under `tools/migrations/` are the one exception, because they are recorded.
    `module.materials.compact` is the governed, lossless conversion to shared
    material references; it requires the reviewed preflight plan hash. It
    preserves every expanded map and commits stable route IDs with the references.
    The records a module rests on are created the same way: `module.create`
    creates one module record and its source map, and `collection.create`
    creates one source collection, both from a reviewed file bound to its
    exact SHA-256, both refusing a destination that already exists. A
    module record that is written by hand is outside this boundary for the
    same reason a hand-edited plan is: it leaves no receipt, no snapshot and
    no revision behind to say what was decided. The term a program is in is
    the same kind of fact: `program.semester.update` turns one program's
    current semester from a reviewed package, writing the program record and
    nothing else. It never rolls the term forward on its own — the reviewed
    package names the semester that becomes current, the previous one becomes
    `previous`, and no semester record is dropped. A program record edited by
    hand is outside this boundary for the same reason as the others.
17. `system/CRITIQUE-POINTS.md` is an append-only log of unresolved judgments
    about the system itself. **An open point is not a work item.** It is
    recorded precisely so it can be deferred, and acting on one — fixing it,
    or "improving" it as a side effect of unrelated work — requires Aram to say
    so in that session. Appending a point verbatim and adding measured evidence
    to an open one are always allowed; closing one is his alone.
18. Workflow 23 (process a lecture) runs its executable transcript when the
    lecture's scope authority — the slides as taught — exists in the
    materials tree (workflow 6a). Run the procedure up to and including the
    `module-plan-import … --check` preflight, show the package and the check
    result, then apply on the green check — no separate human yes is required
    (Aram removed the wait-for-approval gate on 2026-10-31; it existed because
    an agent-run plan pass once broadcast wrong locators onto six routes and
    the validator scored it perfect. The safeguards stay: the snapshot-guarded
    gateway apply records an append-only receipt, so every applied package
    remains visible and revertible). The removed gate governs only
    deck-dictated content: a plan change whose content the agent chose is
    still a boundary 2 change — show the exact `--check` result and apply on
    the learner's yes. Without the deck, stop and ask: never
    scope a lecture from textbook chapter titles, keyword matches, or a source
    the module never adopted. Workflows 24 (turn the semester) and 27 (promote
    a future Master's module) still have **no executable transcript**, and the scope
    authority each needs does not exist in a checkout: a real term boundary
    with human judgments, a program that has actually begun. When a task
    reaches one of them, stop and ask, and do not stand in for the human
    judgment the workflow requires. The gap is declared, not hidden — the
    procedure index reads "Untranscribable" for exactly these two.

## Procedures

<!-- los:generated name=procedure-index -->
| Source | Procedure | Execution |
|---|---|---|
| [system/OPERATOR.md](OPERATOR.md) | Start here | [Transcript](procedures/start-here.md) |
| [system/OPERATOR.md](OPERATOR.md) | Procedures | [Transcript](procedures/unit-workflow.md) |
| [system/OPERATOR.md](OPERATOR.md) | Capture routing | [Transcript](procedures/capture-routing.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 1. Start a workspace | [Transcript](procedures/start-a-workspace.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 2. Capture temporary material | [Transcript](procedures/capture-temporary-material.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 3. Create or evolve a durable note | [Transcript](procedures/create-durable-note.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 4. Add a concept | [Transcript](procedures/add-a-concept.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 5. Add a concept relation | [Transcript](procedures/add-concept-relation.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 6. Add or evaluate a source | [Transcript](procedures/add-or-evaluate-a-source.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 8. Record evidence | [Transcript](procedures/record-evidence.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 9. Update coordination | [Transcript](procedures/update-coordination.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 10. Record a module event | [Transcript](procedures/record-module-event.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 11. Complete and archive a workspace | [Transcript](procedures/complete-and-archive-a-workspace.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 12. Generate indexes and reports | [Transcript](procedures/generate-indexes-reports.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 13. Review a note | [Transcript](procedures/review-a-note.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 14. Move or rename a note | [Transcript](procedures/move-or-rename-a-note.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 15. Deprecate or supersede | [Transcript](procedures/deprecate-or-supersede.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 16. Maintain a crosswalk | [Transcript](procedures/maintain-crosswalk.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 17. Ingest a handwritten note | [Transcript](procedures/ingest-a-handwritten-note.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 18. Start a module | [Transcript](procedures/start-a-module.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 19. Close a module | [Transcript](procedures/close-a-module.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 20. Carry work across semesters | [Transcript](procedures/carry-work-across-semesters.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 21. Process the inbox | [Transcript](procedures/process-inbox.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 22. End a session | [Transcript](procedures/end-a-session.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 23. Process a lecture | [Transcript](procedures/process-a-lecture.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 24. Turn the semester | Untranscribable: composites workflow 19 and a real term boundary with human Garden judgments and push; fixture has no remote; affected steps: close/carry fork, harvest, push |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 25a. Revise an existing plan | [Transcript](procedures/revise-an-existing-plan.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 25b. Save a batch of source analyses | [Transcript](procedures/save-a-batch-of-source-analyses.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 25c. Build a write envelope (GatewayEnvelopeV2) | [Transcript](procedures/build-write-envelope.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 26. Source routing and feedback | [Transcript](procedures/source-routing-and-feedback.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 27. Promote a future Master's module | Untranscribable: needs a future program that has actually begun, with confirmed modules and quarantined originals; affected steps: boundary entry, module selection, migration |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 28. Read an operation (`los operations`) | [Transcript](procedures/read-an-operation.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 29. Review a stage's material angle | [Transcript](procedures/review-a-stage-material-angle.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 30. Review exact goal decisions together | [Transcript](procedures/review-exact-goal-decisions-together.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 31. Back up and restore | [Transcript](procedures/back-up-and-restore.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 32. Open and refresh a managed Atlas board | [Transcript](procedures/refresh-an-atlas-board.md) |
| [system/WORKFLOWS.md](WORKFLOWS.md) | 33. Verify and export a practice item | [Transcript](procedures/export-verified-practice.md) |
| [system/CLAUDE.md](CLAUDE.md) | 2. Bootstrap order | [Transcript](procedures/bootstrap-order.md) |
| [system/CLAUDE.md](CLAUDE.md) | 7. Retrieval behavior | [Transcript](procedures/retrieval-behavior.md) |
<!-- /los:generated -->

### Unit workflow

Procedure: [the governed stage write](procedures/end-a-session.md#read-the-stage-progress-payload-contract).

`unit-source-selection` accepts only a rich material route already exposed on
that unit. It changes the learner's choice list, not the source map or the
complete menu. Removing a choice already wired into a study path is refused.

`unit-note` appends one session-level section to the unit's working note,
optionally naming the relevant stages with `--stage-id`.

An explicitly reviewed semantic replacement of one existing durable note uses
the `note.revise` capability. Running `note-revise NOTE_ID --file REVISED.md`
without `--approve` is refused, and with `--approve` the direct CLI write is
disabled; a revision is applied through a sealed GatewayEnvelopeV2 for
`note.revise` (see [write envelopes](procedures/build-write-envelope.md)). It
preserves the note's ID, path, and role; moves, merges, splits, and role
changes remain outside this capability.

A stage owns its working note, attachments, exact resources, source-use
feedback, and optional detour relationship. A detour records its originating
stage and return stage; there is no canonical session entity.

Procedure: [unit workflow](procedures/unit-workflow.md).

### Shelving and session closure

Procedure: [shelving and session closure](procedures/shelving-session-closure.md).

### Research observations (private memory)

Procedure: [research observations](procedures/research-observations.md).

### Canonical claims

Use `claim-check --workspace WORKSPACE_ID` to inspect claims on notes in a
workspace. Aram records scientific judgments in the app through
`claim.review.record`.

Procedure: [canonical claims](procedures/claim-provenance.md).

## Capture routing

Stage-specific learning belongs in its stage note. Unrelated quick capture goes
to `work/inbox/`. A deliberately half-formed idea that should gestate goes to
`knowledge/garden/`. The operator, not the learner, handles filing. Every one
of these writes goes through a GatewayEnvelopeV2 (WORKFLOWS §25c), sealed and
submitted in one call: `.venv/bin/python tools/seal_envelope.py --capability
NAME --payload JSON --key KEY --submit`. It binds any file the payload names
to its bytes; a write that needs review first is `--guards auto --check-out
REC`, then `--guards-from REC --submit`. Use a fresh, attempt-specific
`REC` outside the repository (under `$LOS_SCRATCH_DIR` in a study launch, or
another external temporary directory), inspect `REC` directly to review the
proposed change, exact target, and guards, and only then submit in a separate
invocation. If the read check record is truncated or incomplete, do not
submit. Never chain check and submit in one invocation, and never treat a
successful check exit as approval.
When Aram starts a message with `log:`, treat the following text as an explicit
request to capture it verbatim. If the stage was explicitly identified in the
current conversation, append it to the unit's working note with that stage id
through `unit.note.append`; otherwise use `capture.create` for the inbox. Report
the destination and receipt. The capture does not imply progress or mastery and
does not move the resume pointer.

Agent friction — an agent's own observation about navigating or changing
LearningOS — is not a learner capture: follow the
[problem-reporting rule](#report-observed-problems), never use the inbox. A routed inbox
drop leaves through `inbox.resolve`, naming where it went (WORKFLOWS
§21); the inbox trends toward empty.

Read the applicable platform adapter, then what `capabilities TASK --json`
returns for the task before acting: its `read` carries the procedure and the
binding sections of `system/ARCHITECTURE.md` and `system/WORKFLOWS.md` that
scope the task, and a section it cut names where the rest is. Run that entry
read first; do not precede it with directory listings, `--help` probes, or
source-file exploration unless it fails or the task needs more than it
declares. Open a whole document only through that pointer, or when the task
crosses an ownership or workflow boundary its scope does not cover. Consult
`system/PHILOSOPHY.md` for unresolved intent. All binding rules still apply. A routine lookup does not
require loading every schema, historical review, or unrelated workflow into
context.

Procedure: [capture routing](procedures/capture-routing.md); [write envelopes](procedures/build-write-envelope.md).

### Sandboxed study mode

To study a PDF with R0 reading cards (`material-study-span`, `material-card`,
`material-card-settle`), start `tools/study_launch.py --runtime codex --profile study`
from the repository root (`LearningOS/repository`). The Obsidian chat keeps the
ADR-021 boundary and directs PDF reading-card study to that launcher.

Study sessions launch across runtimes (such as `.venv/bin/python
tools/study_launch.py --runtime claude`, `--runtime codex`, `--runtime gemini`,
`--runtime agy`, or `--cmd -- ...`) via `tools/study_launch.py`,
which enforces the closed-tree and read-only `LearningOS/` boundary with macOS
`/usr/bin/sandbox-exec` Seatbelt and forwards gateway calls over
`LOS_GATE_SOCK` through the host-side default-deny broker
(`tools/learning_os/adapters/study_broker.py`). Seatbelt denies reads to
`LearningOS/.env`,
`LearningOS/materials/`, `LearningOS/reading-memory/`,
`generated/.text-cache/`, `generated/material-search/`,
`generated/material-outlines/`, `generated/derived-state/`,
`knowledge/summaries/`, and non-`.gitkeep`
entries under `operations/ai-actions/requests/`, and denies every write
except to `$LOS_SCRATCH_DIR`, `/dev`, `/private/tmp`, the launched runtime's
own study home and, for Codex/agy/Gemini only, the login or keychain paths
those runtimes share with unsandboxed sessions. Claude Code and Codex get a
home of their own for each study session (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`),
and Claude Code runs on Aram's dedicated study token
(`~/.config/learningos/claude_study_token`, handed over through an inherited
pipe rather than the environment, without touching the system keychain or
refresh locks; `~/.config/learningos`
is read- and write-denied in every launch); agy launches keep agy's
traced state paths. `LearningOS/`, instruction, config and executable paths,
and the rest of the real runtime folders stay denied. It also filters
inherited environment variables and allocates `$LOS_SCRATCH_DIR` outside
`LearningOS/` for temporary files and `--check-out` / `--out` artifacts.

Boundary scope: reads and outbound HTTPS stay open outside the closed trees;
writes are default-deny, so runtime state outside `LearningOS/` (a study
home's transcripts, agy's conversation logs) persists after `$LOS_SCRATCH_DIR`
cleanup. Study homes live under `~/.local/state/learningos/study-runtimes/`;
one unused for 30 days is removed at the next Claude Code or Codex launch. A
resumed launch (`--session`, or `--resume-runtime-id` with the runtime's own
session id) returns to its home. The SSH agent is unreachable inside the
sandbox, and Codex runs only at versions verified to save its login in
place. ADR-022 §3 lists the residuals that stay writable.
`tools/study_launch.py` owns session creation, `--root` and host
`LOS_OBSERVATIONS` pinning, and `session_end` on exit; `tools/study_hooks.py`
supplies only optional UX lifecycle nudges (`session-start`, `stop`,
`SubagentStop`, `--format {claude,agy}`, and opt-in `profile --out DIR
[--runtime {claude,agy}]`, loaded via `-- --settings
../LearningOS/.claude/settings.json` when running `claude` from
`LearningOS/repository/`, or `.gemini/config/hooks.json` for `agy`). Study-mode
v1 release certification covers
Claude Code; `codex`, `gemini`, and `agy` launch modes remain non-certified
outside macOS Seatbelt / host acceptance.

Study workflow boundaries:

- **Reuse existing reading memory first:** Run `material-search` first (with
  study scope, `material-search` attaches matching compact cards on
  `hits[].cards` alongside top-level `study`), call `material-card CARD` when a
  compact card truncates `paraphrase` or holds additional pointers beyond
  `pointer_labels`, target exact `span_reference` / uncovered pages rather than
  wide unsectioned PDF ranges, pass `--omit-covered-text` on
  `material-study-span` (or `material-span ... --extract`) when checking
  covered cards (or contiguous unions of adjacent cards and your own
  dismissals) without repeating raw PDF text, and dismiss isolated off-topic
  pages via `material-card-settle ENTRY --dismiss irrelevant --reason '...'`.
- **Scratch, validation, and closing:** Point `--check-out`, `--out`, and
  `--report-out` under `$LOS_SCRATCH_DIR`. By default `$LOS_SCRATCH_DIR` is
  ephemeral and removed on exit. Opt-in `--persist-scratch` or
  `--scratch-dir DIR` on `tools/study_launch.py` initializes a dedicated `0700`
  directory outside `LearningOS/` stamped with `.learningos-scratch.json` and
  bound to that LearningOS checkout and `--session` UUID (pre-existing
  unrelated directories and cross-session reuse are refused); remove retained
  scratch directories manually (`rm -rf`) once the resumed session is done; if
  an earlier `--check-out` file is absent on a resumed turn, re-run
  `--check-out` / `--check` and inspect the fresh record rather than bypassing
  review (`--submit` without `--guards-from` is refused for replacement, import,
  and revision capabilities). Inside
  Seatbelt, `materials/` is unmounted (`W MATERIALS-OFFLINE`) and `LearningOS/`
  is read-only: use
  `.venv/bin/python tools/validate.py --compact --no-report` if running manual
  validation, rely on host validation printed by `tools/seal_envelope.py --submit`,
  and commit or run `session-end` outside study mode.

## Report observed problems

Aram's standing instruction: whenever an operator encounters a problem, a
missing capability, unnecessary complexity, or measurable inefficiency during
an authorized task, preserve the evidence and, after finishing the main work,
file a GitHub issue in the task's owning repository before the final response.
This instruction authorizes that issue filing without asking again each time.
It does not require an extra audit or authorize an unrelated implementation.

Record the observation promptly in `work/complaints/`, following its README.
Search existing issues before filing. For a matching unresolved issue, add the
new evidence there instead of creating a duplicate; keep distinct problems
separate. Choose the repository by ownership, such as Core for its gateway or
validation and the sibling UI for interface behavior.

Every report must identify the affected workflow and impact, expected versus
observed behavior, the reproduction steps, and the proof: bounded command
output or UI observations, relevant paths, tested commit/environment, and
receipt or artifact identifiers when applicable. Distinguish verified facts
from inference, mark unverified repository claims as ASSUMPTION, and state
the limits of the experiment. Propose the smallest improvement to investigate
and concrete acceptance criteria while preserving the safeguards involved.
Do not publish secrets or unnecessary personal data.

Link the filed issue from the retained complaint note and report its URL to
Aram. Local notes alone do not complete this requirement. If filing is blocked
by access or service availability, preserve the ready-to-file issue body and
evidence locally, report the exact blocker, and do not claim the issue exists.
Filing never authorizes fixing or closing an open critique point or making
unrelated changes; those decisions retain their existing approval boundaries.
