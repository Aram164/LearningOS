---
defaults:
  environment:
    TZ: Europe/Berlin
---

# Bootstrap order (CLAUDE §2)

Executable transcript of the agent startup order: discover the
task-shaped entry, start from one bootstrap read, enter material
maintenance through the guarded route context, look records up
directly, resume interrupted study instead of re-deriving it, and
enter an authorized mutation through the capability contract. All
reads; none writes a canonical record. The first read finds no
current projection and publishes it as generation would. The
fixture ships no repository-root `CLAUDE.md`, so the single-copy
rule has no link to show. `tests/test_procedures.py` runs it with
Scrut; `<REPO>` comes from the `LOS_REPO` environment variable the
test sets.

## Shared operating rules


Start with `system/OPERATOR.md` and its task-shaped entry (`capabilities
--compact --json` for discovery, then the one entry read the task needs).
Consult `system/contracts/normative-corpus.yaml` before treating a document
as binding. `CLAUDE.md` at the repository root links to this file; do not
read both copies. The complete catalogue and full bootstrap remain available
for bulk work, but are not the default context for an agent task. Start
with one of `bootstrap --brief` and `bootstrap --compact`, not both as
routine startup; expand to the other later only when the task needs it.
For material maintenance, start from `plan-edit-context UNIT_ID --route-id
ROUTE_ID` (or the `--route-ids` batch) for a named route, `--stage-id` for
a named stage, and follow the reviewed `route.patch` preflight/apply
workflow in WORKFLOWS §25a. Reach for the unit `--brief` only for unit
coverage, source-completeness, or unknown ids. Core expands shared
material references for the app; the agent should not reproduce those copies.

Read the applicable contracts before acting, according to the task:

- **Lookup or study support:** for a named record use `inspect`, `search`,
  `related`, or `note-read` directly; discover units with exact filters
  through `unit-list --compact`, then `inspect` the chosen ID; for an
  open "what should I work on?"
  use `bootstrap --brief` first. Batch known record IDs in one `inspect`
  call. Return to interrupted study with `los resume` (one screen: stage,
  requirement, observations, open items, exam sittings) instead of
  re-deriving state. Read the relevant workspace and coordination facts
  when they bear on the question. For cross-domain discovery, orient with
  the `domain_atlas` glance on `bootstrap --brief` before narrowing (the
  generated domain atlas is the fallback when it is not enough).
- **An authorized mutation:** fetch `capabilities NAME --json`, then read the
  owning sections of `system/ARCHITECTURE.md` and `system/WORKFLOWS.md`, the
  relevant schema and its referenced definitions, and the relevant rules in
  `system/VALIDATION.md`. Plan creation/revision also follows
  `system/PLAN-CREATION-SOP.md`. This changes reading scope, never approval,
  snapshot, receipt, validation, or source-completeness requirements.
- **Architecture, validation, or a system-wide audit:** read the relevant
  architectural and validation contracts broadly enough to cover every
  affected owner. Check relevant open points in `system/CRITIQUE-POINTS.md`
  before proposing changes; open points remain deferred judgments, not tasks.

Use `system/PHILOSOPHY.md` to resolve intent and `system/WHY-REDESIGN.md` for
historical rationale when needed. Do not preload all schemas or unrelated
workflows for every task. Follow referenced dependencies and expand the
reading scope whenever the task crosses a boundary; all binding rules apply.

Generated files are never authoritative over canonical artifacts.

---


## Build the fixture

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world)" && export H=$LOS_REPO/tests/procedure_helpers
```

## Discover the task-shaped entry

```scrut
$ los capabilities --compact --json | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["contract_version"]); print(len(d["queries"]), len(d["commands"])); print(d["operator_contract"])'
2
31 55
system/OPERATOR.md
```

## Start from the brief bootstrap

```scrut {interpolated: true}
$ los bootstrap --brief | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["contract"], d["snapshot_id"]); print(d["session_identity"]["session_id"], d["session_identity"]["source"]); print(d["pointer_state"], d["resume_pointer"]["unit_id"], d["resume_pointer"]["stage_id"]); print(d["counts"]["notes"], d["counts"]["concepts"], d["counts"]["sources"], d["counts"]["workspaces_active"])'
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
bootstrap-brief $LOS_FIXTURE_SNAPSHOT_1
channel:operator channel
confirmed unit-demo-l01 stage-demo
2 2 1 2
```

## Orient across domains with the atlas glance

```scrut
$ los bootstrap --brief | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); [print(a["domain"], a["notes"], a["crosswalks"], a["shelves"]) for a in d["domain_atlas"]] '
mathematics 2 0 0
machine-learning 0 0 0
systems 0 0 0
data-systems 0 0 0
algorithms 0 0 0
programming 0 0 0
cross-domain 0 0 1
```

## Expand to the compact bootstrap when the task needs it

```scrut {interpolated: true}
$ los bootstrap --compact | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["contract"], d["snapshot_id"]); print(d["collections"]["units"]["total"], d["collections"]["study_maps"]["total"]); print(d["resume_pointer"]["unit_id"], d["counts"]["units_needing_map"])'
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
bootstrap-summary $LOS_FIXTURE_SNAPSHOT_1
2 1
unit-demo-l01 1
```

## Enter material maintenance through the named route

```scrut
$ los plan-edit-context unit-demo-l01 --route-id route-b2f1f80014860a929a3af0bc | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["contract"], d["unit_id"]); print(d["route"]["id"], d["route"]["title"]); print(d["patch_capability"])'
plan-edit-context unit-demo-l01
route-b2f1f80014860a929a3af0bc Demo book — expected-value derivation
route.patch
```

## Enter through the named stage

```scrut
$ los plan-edit-context unit-demo-l01 --stage-id stage-demo | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["contract"], d["requested_stage_id"]); print(d["stage"]["id"], d["stage"]["title"], d["stage"]["status"]); print(d["scope"])'
plan-edit-context-stage stage-demo
stage-demo Derive expected value active
one stage only — universe questions (e.g. no source covers X) need the full unit context
```

## Discover units with exact filters

```scrut {interpolated: true}
$ los unit-list --compact
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":1,"snapshot_id":"$LOS_FIXTURE_SNAPSHOT_1","contract":"unit-list-summary","filters":{},"items":[{"id":"unit-demo-l01","title":"Expected value","status":"active","module_id":"module-demo","order":1,"current_study_map":"study-map-demo-l01","needs_study_map":false},{"id":"unit-demo-l02","title":"Variance","status":"active","module_id":"module-demo","order":2,"needs_study_map":true}],"total":2,"next_offset":null,"detail":"inspect UNIT_ID"}
```

## Batch known record ids in one inspect call

```scrut {interpolated: true}
$ los inspect note-demo concept-expected-value
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":1,"snapshot_id":"$LOS_FIXTURE_SNAPSHOT_1","contract":"record-batch","requested_ids":["note-demo","concept-expected-value"],"records":[{"atlas_question":null,"attachments":[],"authorship":null,"claim_refs":[],"claims":[],"concepts":["concept-expected-value"],"contexts":[],"domain":"mathematics","domain_bucket":"mathematics","evidence":[],"id":"note-demo","material_analysis":null,"path":"knowledge/notes/mathematics/note-demo.md","reviewed":null,"role":"synthesis","semantic_review":null,"sources":["source-demo-book"],"state":null,"summary":"Body prose.","supersedes":[],"title":"Demo note","transcription":null,"type":"note"},{"aliases":["Erwartungswert"],"deprecated":false,"id":"concept-expected-value","path":"knowledge/concepts.yaml","title":"Expected value","type":"concept"}]}
```

## Resolve the id through its alias

```scrut
$ los search Erwartungswert
[{"id":"concept-expected-value","type":"concept","title":"Expected value","path":"knowledge/concepts.yaml","status":null,"state":null,"deprecated":false,"semantic_review":null,"authorship":null}]
```

## Read the concept's relations with their reasons

```scrut {interpolated: true}
$ los related concept-expected-value
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":1,"snapshot_id":"$LOS_FIXTURE_SNAPSHOT_1","contract":"related-records","id":"concept-expected-value","items":[{"id":"concept-variance","type":"concept","title":"Variance","path":"knowledge/concepts.yaml","via":["relation"]},{"id":"note-demo","type":"note","title":"Demo note","path":"knowledge/notes/mathematics/note-demo.md","via":["backlink:concept_to_notes"]},{"id":"note-demo-analysis","type":"note","title":"Expected value — analysis of Demo Book §1","path":"knowledge/notes/mathematics/note-demo-analysis.md","via":["backlink:concept_to_notes"]},{"id":"unit-demo-l01","type":"unit","title":"Expected value","path":"curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml","via":["stage-concept:stage-demo-pending"]}],"total":4,"offset":0,"next_offset":null,"retention":{"about":"concept-expected-value","lane_limits":{"compare":2,"bridge":2,"evidence":1},"compare":[{"id":"note-demo-analysis","type":"note","title":"Expected value — analysis of Demo Book §1","shows":"","needs":"","leaves_out":"","authorship":null,"role":"reference","concepts":["concept-expected-value"],"section":"Expected value — analysis of Demo Book §1","excerpt":"The derivation weights every outcome by its probability.","lane":"compare","reason":"same topic: Expected value; shares terms: analysis, book, demo, expected; same source source-demo-book/book.pdf pages 1","via":["topic:concept-expected-value","term:analysis","term:book","term:demo","term:expected","material"],"material":{"material":"source-demo-book/book.pdf","recorded_source_digest":"61b4d4e33f928a4f6801ae74b3e940e0cfac1285aa4a958d46ce0ae142b49ed6","inspected_range":{"start":1,"end":1}}},{"id":"note-demo","type":"note","title":"Demo note","shows":"","needs":"","leaves_out":"","authorship":null,"role":"synthesis","concepts":["concept-expected-value"],"section":"","excerpt":"Body prose.","lane":"compare","reason":"same topic: Expected value; shares terms: demo, note","via":["topic:concept-expected-value","term:demo","term:note"]}],"bridge":[],"evidence":[],"searched":{"notes":2,"topics":1,"neighbours":1},"empty_reason":null}}
```

## Open the note body

```scrut {interpolated: true}
$ los note-read note-demo
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":1,"snapshot_id":"$LOS_FIXTURE_SNAPSHOT_1","contract":"note-content","note_id":"note-demo","path":"knowledge/notes/mathematics/note-demo.md","content_sha256":"sha256:5bfb18040cdeba3b47d06700b13c0edf6ebcac90d085e6fc78cfe8565261d276","offset":0,"offset_unit":"unicode_characters","total_characters":162,"start_line":1,"content":"---\nid: note-demo\ntype: note\ntitle: Demo note\ncreated: 2026-07-16\nrole: synthesis\nconcepts: [concept-expected-value]\nsources: [source-demo-book]\n---\n\nBody prose.\n","next_offset":null}
```

## Return to interrupted study without re-deriving it

```scrut
$ los resume | grep -v "decide per goal id" | grep -v "^  Next"
Demo Module · Expected value · stage-demo
  (via resume pointer; pointer updated 2026-09-20 (11 days ago))

  Recorded aims (compare with current dates and state):
    Coordination priorities (undated): (none)
      source: work/COORDINATION.md#Priorities
    Workspace workspace-demo: Do the demo thing.
      source: work/active/workspace-demo/CONTEXT.md#Next-Action

  Requirement  req-demo-l01-demo
               concept: knowledge-demo-expectation
               capability: {"kind": "explain", "operands": ["expectation"]}
               under: unfamiliar-example
               evidence: explain-reason

  Evidence     none recorded yet
  Last result  none
  Stage note   nothing recorded yet (curriculum/modules/module-demo/units/unit-demo-l01/stages/stage-demo/notes.md)

  Open here    —

  Exam         2. Termin — 2026-10-09 (8 days)
```

## Enter a mutation through the capability contract

```scrut
$ los capabilities note.create --json | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); c = d["commands"]["note.create"]; print(c["handler"], c["cli_command"], c["writes"])'
note_create note-create ['knowledge/notes/**']
```

## Consult the corpus before treating a document as binding

```scrut
$ $LOS_REPO/.venv/bin/python -c 'import yaml; d = yaml.safe_load(open("system/contracts/normative-corpus.yaml")); docs = {x["path"]: x for x in d["documents"]}; [print(d[k], docs[d[k]]["class"], docs[d[k]]["authority"], docs[d[k]]["audience"]) for k in ("entrypoint", "developer_entrypoint")]'
system/OPERATOR.md contract binding both
system/DEVELOPER.md contract binding developer
```

## The fixture ships no root CLAUDE.md to link

```scrut
$ $H/los-assert-file CLAUDE.md --absent
```

## Reads write no canonical record

The first read published the missing projection. That clears the
fixture's one `HYGIENE-VIEWS` warning (views absent) and changes
nothing else.

```scrut
$ los validate | tail -n 1
0 error(s), 12 warning(s) — OK
```
