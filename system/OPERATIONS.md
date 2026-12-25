# Every operation, one door for each job

Which operation does what, and who uses it. What an operation may write stands in
`system/contracts/capabilities.yaml`, which kind of fact it owns in
`system/developer/facts.yaml`; this page does not repeat it. `tools/system_map.py --check`
stops when an operation is missing here, stands here twice, or is gone.

Jobs of the agent: **T** co-teacher, **P** planner, **N** navigator, **B** bookkeeper.
Besides these there are commands without a contract, such as `goal`, the status views and
the checks.

A door closes when another one does its job and every caller has moved, never because it
is rarely used.

## Open

| Where it is named | Who uses it | Jobs | Operations |
|---|---|---|---|
| Named in the start text | any study chat | T P N B | `practice.context`, `material.search`, `material.span`, `study.save`, `study.take-back` |
| Named in the "Next" line of a reply | any chat | T P N | `study.sequence`, `note.content`, `note.search`, `ability.context`, `operator.bootstrap`, `study.kept` |
| Looks up a place | any chat | N | `material.context` |
| His clicks in the app | Aram, in the app; the first two also from the chat with a code | T N B | `stage.progress.update`, `unit.note.append`, `stage.attachment.add`, `source.feedback.record`, `unit.source-selection.set`, `detour.create`, `detour.resolve`, `atlas.context`, `atlas.question.save`, `concept.relations.change`, `practice.verification.record`, `claim.review.record`, `review.prepare`, `review.apply`, `garden.seed.create`, `capture.create`, `ability.candidate.append`, `learner.ability-observation.append`, `learner.observation.append`, `workspace.complete`, `understood.set` |
| Records on his word | the chat, with a code | B | `learner.stage-result.append`, `note.create`, `module.attempt.record`, `module.sitting.update`, `module.status.update`, `program.semester.update`, `workspace.next-action.update` |
| Replaced | nobody new | B | `stage.note.write`, `note.analysis.save` |
| Thesis | any chat | N B | `research.context`, `research.search`, `research.inspect`, `research.capture`, `research.recover`, `claim.check`, `note.evidence.add` |
| Study in the terminal | terminal | T | `material.study-span`, `material.card.read`, `material.card.settle`, `runtime.session` |
| Work on plans, sources, topics | a session he orders | P B | `plan.edit-context`, `plan.template`, `module.plan.import`, `module.create`, `unit.plan.revise`, `unit.map.import`, `unit.map.import.preview`, `route.patch`, `module.materials.compact`, `unit.material-synthesis.publish`, `source.intake.record`, `source.record.revise`, `source.topics.revise`, `collection.create`, `collection.entry.revise`, `materials.manifest.sync`, `inbox.list`, `inbox.content`, `inbox.resolve`, `note.revise`, `note.analysis.save_batch`, `concept.create`, `concept.topics.revise`, `lineage.restamp`, `coordination.section.revise`, `masters-planning.dashboard`, `masters-planning.catalog.update`, `masters-planning.comparison.publish` |
| Bundles for another AI | a session he orders | P | `ai-action.delivery.preview`, `ai-action.delivery.apply` |
| Upkeep | builder or operator | B | `semantic.query`, `health.report`, `backup.manifest`, `legacy.archive.inspect`, `legacy.archive.status`, `legacy.archive.lock.publish` |
| Inside the program | called by other operations | B | `goal.decision.record` |

## Closed

| Door | Its job is done by | Closed |
|---|---|---|
| `related --text` | `search` with the whole text as its question | 2026-12-25 |

Waiting to close in one paired Core + UI pass once the UI design branch lands:
`note.analysis.save` (replaced by `note.analysis.save_batch` / `study.save`),
`material.context` (replaced by `practice-context` / `inspect` + `material-search` + `material-span`),
and `stage.note.write` (replaced by `unit.note.append`). All three remain pinned by
`obsidian-ui` (`contracts/capability-schemas.generated.json`, plus `tests/ability-fixtures.js`
and `src/gateway-client.ts`) and cannot be removed in Core while the app stays frozen at
`28f54ce` for the UI work.
