"""Which fields of a plan record are about him, and how they lie over the plan (ADR-038).

The plan is public: lectures, steps, sources. What he did with it, and his exams and terms,
is private. It lives in the diary, one event per field of a record, and the last one counts.
A reader that may see him lays these over the plan. A plan file that still holds such a field
from earlier is read as before, until the diary says something else about it.
"""

from __future__ import annotations

import copy
import dataclasses
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import cast

from learning_os.domain.curriculum.lifecycle import is_retired
from learning_os.domain.render import parse_sections, replace_h2_section
from learning_os.domain.snapshot import Repo

type Row = Mapping[str, object]

STAGE_FIELDS = ("status", "completed", "progress", "source_feedback", "detour_id")
MAP_FIELDS = ("status", "current_stage", "detours", "shelving")
UNIT_FIELDS = ("status",)
MODULE_FIELDS = ("status", "semester", "examination", "attempts", "drop", "grade")
PROGRAM_FIELDS = ("semesters",)
NEXT_ACTION = "Next Action"
COORDINATION_SECTIONS = ("Commitments", "Priorities", "Dependencies", "Deferrals")

#: The status a plan gives a record by itself. The first one stands in for his.
PLAN_STATUS: Mapping[str, tuple[str, ...]] = {
    "stage": ("pending",),
    "map": ("ready", "not-started"),
    "unit": ("ready", "not-started", "needs-map"),
    "module": ("planned", "archived"),
}
RECORD_FIELDS: Mapping[str, tuple[str, ...]] = {
    "stage": STAGE_FIELDS, "map": MAP_FIELDS, "unit": UNIT_FIELDS,
    "module": MODULE_FIELDS, "program": PROGRAM_FIELDS,
}
#: The result rows beside a workspace's page.
LEDGERS = ("observations.jsonl", "stage-results.jsonl", "ability-observations.jsonl")
#: What a public page says where his own words were.
KEPT_APART = "Kept in his private notes."
#: Once this file is there, a plan record that says something about him is a fault.
APART_SINCE = "operations/migrations/private-progress-v76.yaml"


@dataclasses.dataclass(frozen=True)
class Personal:
    """His part: the fields by record address, and the result rows by ledger path."""

    fields: Mapping[str, Mapping[str, object]]
    rows: Mapping[str, Sequence[Row]]


@dataclasses.dataclass(frozen=True)
class Change:
    """One private fact: a field of a record, or one more row of a ledger."""

    record: str
    field: str
    value: object
    course: str = ""
    adds_row: bool = False

    def event(self, event_id: str, day: str) -> dict[str, object]:
        """The diary's form of it. An empty value means the field is gone."""
        return {
            "id": event_id, "kind": "row" if self.adds_row else "field", "basis": "said",
            "at": day, "activity": False, "subject": {"course": self.course},
            "record": self.record, "field": self.field, "value": self.value,
        }


def in_reach(event: Row, course: str | None, exams: bool) -> bool:
    """Whether a reader bound to one course may see it. Exam and term records need their own question."""
    about_exams = str(event["record"]).startswith(("module:", "program:", "coordination:"))
    return (exams or not about_exams) and course in (None, cast(Row, event["subject"])["course"])


def personal_part(batches: Sequence[Row], course: str | None = None, exams: bool = True) -> Personal:
    """Every field and row the diary holds within reach, the last word per field."""
    fields: dict[str, dict[str, object]] = {}
    rows: dict[str, list[Row]] = {}
    for batch in batches:
        for event in cast("list[Row]", batch["events"]):
            if event["kind"] not in ("field", "row") or not in_reach(event, course, exams):
                continue
            if event["kind"] == "field":
                fields.setdefault(str(event["record"]), {})[str(event["field"])] = event["value"]
            else:
                rows.setdefault(str(event["record"]), []).append(cast(Row, event["value"]))
    return Personal(fields, rows)


def his_sections(body: str, names: Sequence[str]) -> dict[str, object]:
    """The named sections of a page, read by the same rules the section editor writes by."""
    found = {section.heading: "\n".join(section.lines).strip() for section in parse_sections(body)[1]}
    return {name: found[name] for name in names if name in found}


def lay_sections(body: str, fields: Row) -> str:
    """A page with his sections in place of the plan's."""
    for heading, text in fields.items():
        try:
            body = replace_h2_section(body, heading, str(text))
        except ValueError:
            body = f"{body.rstrip()}\n\n## {heading}\n\n{str(text).strip()}\n"
    return body


def _laid(data: dict[str, object], fields: Row) -> dict[str, object]:
    for name, value in fields.items():
        if value is None:
            data.pop(name, None)
        else:
            data[name] = copy.deepcopy(value)
    return data


def _lay_map(data: dict[str, object], his: Row, by_stage: Mapping[str, Row]) -> dict[str, object]:
    stages = [
        _laid(dict(row), by_stage[str(row["id"])]) if str(row.get("id")) in by_stage else row
        for row in cast("list[dict[str, object]]", data["stages"])
    ]
    # A proposal he reviews is part of the plan, and newer than "this lecture is finished".
    reviewed = cast(Row, data.get("shelving") or {}).get("state") not in (None, "none", "draft")
    laid = _laid(dict(data), {key: value for key, value in his.items()
                              if not (key == "shelving" and reviewed)})
    laid["stages"] = stages
    # A plan rewritten under him: what no longer names a step falls back to what does.
    active = [row["id"] for row in stages if row.get("status") == "active"]
    if laid.get("current_stage") not in [row.get("id") for row in stages]:
        laid["current_stage"] = active[0] if active else data.get("current_stage")
    if laid.get("status") == "active" and not active:
        laid["status"] = "ready"
    return laid


def lay_over(repo: Repo, his: Personal) -> Repo:
    """The plan with his part on top. ``repo`` and its records stay as they are."""
    if not his.fields and not his.rows:
        return repo
    modules, units, maps = dict(repo.modules), dict(repo.units), dict(repo.study_maps)
    programs, workspaces = dict(repo.programs), dict(repo.workspaces)
    coordination, pointer = repo.coordination, repo.resume_pointer
    by_unit: dict[str, dict[str, Row]] = {}
    for address, fields in his.fields.items():
        kind, _, name = address.partition(":")
        if kind == "module" and name in modules:
            modules[name] = _laid(dict(modules[name]), fields)
        elif kind == "unit" and name in units:
            units[name] = dataclasses.replace(units[name], data=_laid(dict(units[name].data), fields))
        elif kind == "program" and name in programs:
            programs[name] = dataclasses.replace(
                programs[name], data=_laid(dict(programs[name].data), fields))
        elif kind in ("map", "stage"):
            unit_id, _, stage_id = name.partition("/")
            by_unit.setdefault(unit_id, {})[stage_id] = fields
        elif kind == "workspace" and name in workspaces:
            workspaces[name] = dataclasses.replace(
                workspaces[name], body=lay_sections(workspaces[name].body, fields))
        elif kind == "coordination" and coordination is not None:
            coordination = dataclasses.replace(
                coordination, body=lay_sections(coordination.body, fields))
        elif kind == "resume":
            pointer = cast("dict[str, object] | None", fields["pointer"])
    for map_id, study_map in maps.items():
        if study_map.unit_id in by_unit:
            stages = by_unit[study_map.unit_id]
            maps[map_id] = dataclasses.replace(
                study_map, data=_lay_map(study_map.data, stages.get("", {}), stages))
    return dataclasses.replace(
        repo, modules=modules, units=units, study_maps=maps, programs=programs,
        workspaces=workspaces, coordination=coordination, resume_pointer=pointer,
        private_rows=his.rows,
    )


def field_changes(
    address: str, names: Sequence[str], before: Row, after: Row, course: str,
) -> Iterator[Change]:
    """The personal fields that differ between two forms of one record."""
    for name in names:
        if before.get(name) != after.get(name):
            yield Change(address, name, after.get(name), course)


@dataclasses.dataclass(frozen=True)
class PlanRecord:
    """One record of the plan that can hold fields about him."""

    kind: str
    address: str
    data: Row
    path: Path
    course: str


def plan_records(repo: Repo) -> Iterator[PlanRecord]:
    """Every course, lecture, map, step and program, each with the address his part is kept under."""
    for name, module in repo.modules.items():
        yield PlanRecord("module", f"module:{name}", module, repo.module_origins[name], name)
    for unit in repo.units.values():
        yield PlanRecord("unit", f"unit:{unit.id}", unit.data, unit.path, unit.module_id)
    for plan in repo.study_maps.values():
        yield PlanRecord("map", f"map:{plan.unit_id}", plan.data, plan.path, plan.module_id)
        for stage in cast("list[Row]", plan.data["stages"]):
            yield PlanRecord(
                "stage", f"stage:{plan.unit_id}/{stage['id']}", stage, plan.path, plan.module_id)
    for program in repo.programs.values():
        yield PlanRecord("program", f"program:{program.id}", program.data, program.path, "")


def plan_says(kind: str, record: Row) -> dict[str, object]:
    """The fields of a plan record that tell something about him, and what the plan says there.

    ``None``: the plan says nothing, so the field goes.
    """
    said: dict[str, object] = {}
    for name in RECORD_FIELDS[kind]:
        value = record.get(name)
        if name == "status":
            if value is not None and value not in PLAN_STATUS[kind]:
                said[name] = _plan_status(kind, record)
        elif name == "current_stage":
            first = next((row.get("id") for row in cast("list[Row]", record.get("stages") or [])), value)
            if value != first:
                said[name] = first
        elif name == "shelving":
            if cast(Row, value or {}).get("state") == "draft":
                said[name] = {"state": "none"}
        elif value not in (None, []):
            said[name] = [] if isinstance(value, list) else None
    return said


def _plan_status(kind: str, record: Row) -> str:
    if kind == "unit" and not record.get("current_study_map"):
        return "needs-map"
    # A plan nobody keeps up any more says so, but not why he left the course.
    return "archived" if kind == "module" and is_retired(record) else PLAN_STATUS[kind][0]


def page_says(body: str, names: Sequence[str]) -> dict[str, object]:
    """The same for the sections of a page that are his."""
    return {name: KEPT_APART for name, text in his_sections(body, names).items() if text not in ("", KEPT_APART)}


def without(data: Row, names: Sequence[str]) -> dict[str, object]:
    """What a record says about the plan alone."""
    return {key: value for key, value in data.items() if key not in names}
