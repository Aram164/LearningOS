"""Keeps his part of a plan record in the private diary (ADR-038).

A command about his progress, exams or terms computes the new records as it always did. Here
the fields that are about him are taken out of them and kept in one diary entry; a change to
anything else is refused. No plan file, receipt or overview moves, so the approved snapshot
stays the current one.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import cast

from learning_os.app.check import impact_of
from learning_os.app.context import OpContext
from learning_os.app.proposal import (
    CommitIssues,
    CommitOutcome,
    TransactionProposal,
)
from learning_os.derive.validation import Validator
from learning_os.domain.codes import INTERNAL_FAILURE, REVISION_CONFLICT
from learning_os.domain.failures import Refusal, TransactionIdempotencyConflict, WriteRefused
from learning_os.domain.learner_state import DIARY_SCHEMA_VERSION
from learning_os.domain.personal import (
    COORDINATION_SECTIONS,
    MAP_FIELDS,
    MODULE_FIELDS,
    NEXT_ACTION,
    PROGRAM_FIELDS,
    STAGE_FIELDS,
    UNIT_FIELDS,
    Change,
    Personal,
    Row,
    field_changes,
    his_sections,
    lay_over,
    lay_sections,
    personal_part,
    without,
)
from learning_os.domain.snapshot import Coordination, Repo, StudyMap, Workspace
from learning_os.store import observations
from learning_os.store.contracts.gateway import GatewayRequestContext, current_gateway_request
from learning_os.store.diagnostics import conventions as diag_conventions
from learning_os.store.diagnostics import tracer as diag_tracer
from learning_os.store.diary import (
    DiaryConflictError,
    DiaryError,
    DiaryStore,
    DiaryUncertainError,
)
from learning_os.store.loader import load_repo
from learning_os.store.loading.yamlio import parse_frontmatter, parsed_yaml
from learning_os.store.personal import his_part
from learning_os.store.revisions import load_revisions

NEEDS_GATEWAY = (
    "canonical writes must use GatewayEnvelopeV2; direct CLI application is disabled — apply it "
    "with `los capability {name} --payload-file ENVELOPE.json` (payload schema: `los capabilities "
    "{name} --json`; envelope: WORKFLOWS §25c)"
)


def _refuse_plan_change(path: str) -> WriteRefused:
    return WriteRefused(f"{path}: a command about him may not change the plan itself")


def _map_changes(study_map: StudyMap, after: Row, rel: str) -> Iterator[Change]:
    """His fields of one plan and its steps; the plan's own text has to stay."""
    plan = study_map.authored_data or study_map.data
    old = {row["id"]: row for row in cast("list[Row]", study_map.data["stages"])}
    plain = [without(row, STAGE_FIELDS) for row in cast("list[Row]", plan["stages"])]
    rows = cast("list[Row]", after["stages"])
    if (without(plan, (*MAP_FIELDS, "stages")) != without(after, (*MAP_FIELDS, "stages"))
            or plain != [without(row, STAGE_FIELDS) for row in rows]):
        raise _refuse_plan_change(rel)
    unit, course = study_map.unit_id, study_map.module_id
    yield from field_changes(f"map:{unit}", MAP_FIELDS, study_map.data, after, course)
    for row in rows:
        yield from field_changes(f"stage:{unit}/{row['id']}", STAGE_FIELDS, old[row["id"]], row, course)


def _record_changes(repo: Repo, path: Path, text: str) -> Iterator[Change]:
    """His fields that one proposed file changes, against what is known now."""
    rel = path.relative_to(repo.root).as_posix()
    if path.suffix == ".jsonl":
        kept = path.read_text(encoding="utf-8") if path.exists() else ""
        if not text.startswith(kept):
            raise _refuse_plan_change(rel)
        for line in text[len(kept):].splitlines():
            if line.strip():
                yield Change(rel, "row", parsed_yaml(line), adds_row=True)
        return
    if path.suffix == ".md":
        meta, body = parse_frontmatter(text, path)
        page: Coordination | Workspace
        headings: tuple[str, ...]
        if repo.coordination is not None and repo.coordination.path == path:
            page, address, headings = repo.coordination, "coordination:", COORDINATION_SECTIONS
        else:
            ws = next(row for row in repo.workspaces.values() if row.path == path)
            page, address, headings = ws, f"workspace:{ws.id}", (NEXT_ACTION,)
        before, after = his_sections(page.body, headings), his_sections(body, headings)
        moved = {name: value for name, value in after.items() if value != before.get(name)}
        if meta != page.meta or lay_sections(page.body, moved).strip() != body.strip():
            raise _refuse_plan_change(rel)
        yield from field_changes(address, headings, before, after, "")
        return
    data = cast(Row, parsed_yaml(text))
    if path == repo.root / "curriculum" / "resume.yaml":
        yield from field_changes("resume:", ("pointer",), {"pointer": repo.resume_pointer}, {"pointer": data}, "")
        return
    for study_map in repo.study_maps.values():
        if study_map.path == path:
            yield from _map_changes(study_map, data, rel)
            return
    address, names, old, course = next(_plain_records(repo, path))
    if without(old, names) != without(data, names):
        raise _refuse_plan_change(rel)
    yield from field_changes(address, names, old, data, course)


def _plain_records(repo: Repo, path: Path) -> Iterator[tuple[str, tuple[str, ...], Row, str]]:
    for unit in repo.units.values():
        if unit.path == path:
            yield f"unit:{unit.id}", UNIT_FIELDS, unit.data, unit.module_id
    for name, origin in repo.module_origins.items():
        if origin == path:
            yield f"module:{name}", MODULE_FIELDS, repo.modules[name], name
    for program in repo.programs.values():
        if program.path == path:
            yield f"program:{program.id}", PROGRAM_FIELDS, program.data, ""


def _changes(ctx: OpContext, proposal: TransactionProposal) -> list[Change]:
    repo = ctx.repo()
    return [
        change for path, text in proposal.writes.items()
        for change in _record_changes(repo, path, text if isinstance(text, str) else text.decode("utf-8"))
    ]


def _problems(after: Repo, changes: list[Change]) -> list[str]:
    """What the library's own rules say about the records as he would then see them."""
    units = {name.partition("/")[0] for kind, _, name in
             (change.record.partition(":") for change in changes) if kind in ("unit", "map", "stage")}
    named = {change.record.partition(":")[2] for change in changes}
    touched = Repo(
        root=after.root, module_origins=after.module_origins, workspaces=after.workspaces,
        modules={name: row for name, row in after.modules.items() if name in named},
        programs={name: row for name, row in after.programs.items() if name in named},
        units={name: row for name, row in after.units.items() if name in units},
        study_maps={name: row for name, row in after.study_maps.items() if row.unit_id in units},
        resume_pointer=after.resume_pointer if "" in named else None,
        resume_pointer_path=after.root / "curriculum" / "resume.yaml",
    )
    rules = Validator(touched)
    rules.check_schemas()  # type: ignore[no-untyped-call]
    rules.check_modules()  # type: ignore[no-untyped-call]
    rules.check_lifecycle_coherence()  # type: ignore[no-untyped-call]
    rules.check_study_maps()  # type: ignore[no-untyped-call]
    return [str(issue) for issue in rules.issues if issue.severity == "E"]


def _batch(changes: list[Change], request: GatewayRequestContext, reply: Row) -> dict[str, object]:
    day = observations.today().isoformat()
    return {
        "v": DIARY_SCHEMA_VERSION, "op_id": request.idempotency_key,
        "intent_sha256": request.intent_sha256.removeprefix("sha256:"), "source": request.channel,
        "events": [change.event(f"{request.idempotency_key}:{index}", day)
                   for index, change in enumerate(changes)],
        "reply": reply,
    }


def _laid_with(ctx: OpContext, changes: list[Change]) -> Repo:
    """The library as he would see it after these changes."""
    his = personal_part([{"events": [change.event("new", "") for change in changes]}])
    return lay_over(ctx.repo(), Personal(his.fields, {}))


def commit_personal(
    ctx: OpContext, proposal: TransactionProposal, gesture: GatewayRequestContext | None, reply: Row,
) -> CommitOutcome:
    """Keep what one command found out about him. Same approval, same guards, no plan file."""
    request = gesture or current_gateway_request()
    if request is None:
        return CommitOutcome(2, [NEEDS_GATEWAY.format(name=proposal.capability)], {})
    known = load_revisions(ctx.root)
    moved = {name: {"expected": wanted, "actual": known.get(name, 0)}
             for name, wanted in (proposal.expected_revisions or {}).items() if known.get(name, 0) != wanted}
    if moved:
        return CommitOutcome(3, CommitIssues(
            ["artifact revision conflict — reload the affected record before writing"],
            details={"conflicts": moved}), {}, refusal=Refusal(REVISION_CONFLICT, True))
    problem = ctx.repo().private_problem
    if problem is not None:
        return CommitOutcome(2, [f"his private notes cannot be used: {problem}"], {})
    changes = _changes(ctx, proposal)
    problems = _problems(_laid_with(ctx, changes), changes)
    if problems:
        return CommitOutcome(2, problems, {})
    replayed = False
    if changes:
        try:
            batch = _batch(changes, request, {**reply, "private_only": True})
            replayed = DiaryStore(ctx.root).commit_batch(batch).replayed
        except DiaryConflictError as exc:
            raise TransactionIdempotencyConflict(str(exc)) from exc
        except DiaryUncertainError as exc:
            return CommitOutcome(2, [f"whether this was saved is unknown: {exc}"], {},
                                 refusal=Refusal(INTERNAL_FAILURE, True))
        except DiaryError as exc:
            return CommitOutcome(2, [f"his private notes cannot be used: {exc}"], {})
        if not replayed:
            diag_tracer.emit_event(diag_conventions.EVENT_CORE_TRANSACTION_COMMITTED, attrs={"private": True})
    return CommitOutcome(0, [], {
        "snapshot_after": request.expected_snapshot or ctx.snapshot_id(), "replayed": replayed,
        "private_only": True})


def keep_beside(root: Path, changes: Sequence[Change], purpose: str) -> None:
    """Keep what belongs with a plan write as an entry of its own, under the same approval."""
    request = current_gateway_request()
    assert request is not None, "a plan changes inside a gateway request"
    batch = _batch(list(changes), request, {})
    try:
        DiaryStore(root).commit_batch({**batch, "op_id": f"{request.idempotency_key}:{purpose}"})
    except DiaryError as exc:
        raise WriteRefused(f"his private notes cannot be used: {exc}") from exc


def start_afresh(root: Path, unit_id: str) -> None:
    """Lay the replaced plan's own words over what he did with the old one. Runs after its commit."""
    plan = load_repo(root)
    changes = []
    for address, fields in his_part(root, whole=True).fields.items():
        kind, _, name = address.partition(":")
        lecture, _, stage_id = name.partition("/")
        if kind not in ("unit", "map", "stage") or lecture != unit_id:
            continue
        unit = plan.units[unit_id]
        row = unit.data if kind == "unit" else plan.study_maps[unit.data["current_study_map"]].data
        if kind == "stage":
            row = next((stage for stage in row["stages"] if stage["id"] == stage_id), {"status": "pending"})
        changes += [Change(address, field, row.get(field), unit.module_id) for field in fields]
    if changes:
        keep_beside(root, changes, "fresh")


def check_personal(ctx: OpContext, proposal: TransactionProposal) -> dict[str, object]:
    """What a command would keep about him, and whether it may. Nothing is staged or written."""
    changes = _changes(ctx, proposal)
    after = _laid_with(ctx, changes)
    errors = _problems(after, changes)
    known = load_revisions(ctx.root)
    return {
        "schema": 1, "capability": proposal.capability, "ok": not errors, "errors": errors,
        "payload_errors": errors, "environment_errors": [], "environment_findings": [],
        "failure_class": "content" if errors else "ok", "validated": True, "warnings_delta": [],
        "expected_snapshot": ctx.snapshot_id(),
        "expected_revisions": {name: known.get(name, 0) for name in proposal.artifact_ids},
        "writes": [], "deletes": [],
        "private": [{"record": change.record, "field": change.field} for change in changes],
        "impact": impact_of(ctx.repo(), after),
    }


def kept_answer(root: Path, request: GatewayRequestContext) -> Mapping[str, object] | None:
    """What an exact repeat of a private save is answered with."""
    try:
        batches = DiaryStore(root).read_batches()
    except DiaryError as exc:
        raise WriteRefused(f"his private notes cannot be used: {exc}") from exc
    for batch in batches:
        if batch["op_id"] == request.idempotency_key and "reply" in batch:
            if batch["intent_sha256"] != request.intent_sha256.removeprefix("sha256:"):
                raise TransactionIdempotencyConflict(
                    "this idempotency key already belongs to a different private save")
            return cast("Mapping[str, object]", batch["reply"])
    return None
