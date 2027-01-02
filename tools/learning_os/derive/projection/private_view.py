"""His part of the published overview, for a reader that may see him (ADR-038).

``generated/manifest.json`` is the plan alone. What his progress, exams and terms change in
it is worked out here once, from the overview's own rows: a few keys by record, and the few
lists that count or order them. The Core's readers lay this over the overview they serve, and
the interface asks for the same view and does the same.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import cast

from learning_os.derive.projection.atlas_boards import build_atlas_boards
from learning_os.derive.projection.common import excerpt, first_para
from learning_os.derive.projection.modules_view import academic_deadlines
from learning_os.derive.projection.projection.tallies import build_progress
from learning_os.derive.projection.review import planning_items, shelving_items
from learning_os.derive.semantics import predicates
from learning_os.domain.curriculum.lifecycle import module_lifecycle
from learning_os.domain.curriculum.stages import (
    is_study_candidate,
    resolve_resume_target,
    stage_is_open,
)
from learning_os.domain.markdown import md_section
from learning_os.domain.personal import (
    COORDINATION_SECTIONS,
    MAP_FIELDS,
    NEXT_ACTION,
    PROGRAM_FIELDS,
    STAGE_FIELDS,
    UNIT_FIELDS,
    Personal,
    lay_over,
)
from learning_os.domain.snapshot import Program, Repo, StudyMap, Unit

type Row = dict[str, object]

#: The overview does not carry the notes on a step's progress; the Core reads those itself.
SHOWN_STAGE_FIELDS = tuple(name for name in STAGE_FIELDS if name != "progress")

LISTS = ("records", "modules", "units", "study_maps", "programs", "stages")


def _rows(overview: Mapping[str, object], key: str) -> list[Row]:
    return cast("list[Row]", overview[key])


def _plan(overview: Mapping[str, object]) -> Repo:
    """The overview's rows as the records they were made from."""
    here = Path()
    return Repo(
        root=here,
        modules={str(row["id"]): row for row in _rows(overview, "modules")},
        units={str(row["id"]): Unit(str(row["id"]), here, row, str(row["module_id"]))
               for row in _rows(overview, "units")},
        study_maps={str(row["id"]): StudyMap(str(row["id"]), here, row, str(row["module_id"]), str(row["unit_id"]))
                    for row in _rows(overview, "study_maps")},
        programs={str(row["id"]): Program(str(row["id"]), here, row) for row in _rows(overview, "programs")},
        resume_pointer=cast("dict[str, object] | None", overview["resume_pointer"] or None),
    )


def _seen_rows(seen: Repo) -> dict[str, Row]:
    """Every row's keys that depend on him, by record; a step is ``MAP/STEP``."""
    by_module: dict[str, list[str]] = {name: [] for name in seen.modules}
    for unit in seen.units.values():
        by_module.setdefault(unit.module_id, []).append(str(unit.data.get("status", "")))
    mapped = {study_map.unit_id for study_map in seen.study_maps.values()}
    rows: dict[str, Row] = {}
    for name, module in seen.modules.items():
        rows[name] = {
            "status": module.get("status", ""), "semester": module.get("semester"),
            "examination": module.get("examination"), "attempts": list(module.get("attempts") or []),
            "grade": module.get("grade"), **module_lifecycle(module, by_module[name])}
    for name, unit in seen.units.items():
        owner = seen.modules.get(unit.module_id, {})
        rows[name] = {**_named(unit.data, UNIT_FIELDS), "needs_study_map": predicates.needs_study_map(
            unit_status=unit.data.get("status"), module_status=owner.get("status"),
            has_study_map=name in mapped)}
    for name, study_map in seen.study_maps.items():
        rows[name] = {**_named(study_map.data, MAP_FIELDS),
                      "is_study_candidate": is_study_candidate(seen, study_map)}
        for stage in study_map.data["stages"]:
            rows[f"{name}/{stage['id']}"] = {
                **_named(stage, SHOWN_STAGE_FIELDS), "is_open": stage_is_open(stage)}
    for name, program in seen.programs.items():
        rows[name] = _named(program.data, PROGRAM_FIELDS)
    return rows


def _named(row: Mapping[str, object], names: tuple[str, ...]) -> Row:
    return {name: row[name] for name in names if name in row}


def _pages(overview: Mapping[str, object], his: Personal) -> dict[str, Row]:
    """The two kinds of page whose text is partly his: workspaces and coordination."""
    rows: dict[str, Row] = {}
    for record in _rows(overview, "records"):
        rec_id = str(record["id"])
        if record.get("type") == "workspace":
            text = his.fields.get(f"workspace:{rec_id}", {}).get(NEXT_ACTION)
            if text is not None:
                rows[rec_id] = {"next_action": excerpt(first_para(_as_read(NEXT_ACTION, text)), 1200)}
        elif record.get("type") == "coordination":
            fields = his.fields.get("coordination:", {})
            existing = cast("Mapping[str, object]", record["sections"])
            rows[rec_id] = {"sections": {
                **existing,
                **{name: _as_read(name, fields[name]) for name in COORDINATION_SECTIONS if name in fields}}}
    return rows


def _as_read(heading: str, text: object) -> str:
    return md_section(f"## {heading}\n\n{text}\n", heading) or ""


def private_view(
    overview: Mapping[str, object], his: Personal, boards: list[Row] | None = None,
) -> dict[str, object]:
    """What changes in the overview once he is known: ``rows``, ``gone`` keys, whole ``sections``.

    ``boards`` are the Atlas boards as he sees them (``boards_of_him``). Only the interface
    opens boards, so the Core's own readers leave the published catalog as it is.
    """
    plan = _plan(overview)
    seen = lay_over(plan, his)
    plan_rows = _seen_rows(plan)
    before = {**plan_rows, **{str(row["id"]): row for row in _rows(overview, "records")
                              if row.get("type") in ("workspace", "coordination")}}
    rows: dict[str, Row] = {}
    gone: dict[str, list[str]] = {}
    for name, row in {**_seen_rows(seen), **_pages(overview, his)}.items():
        was = before.get(name, {})
        moved = {key: value for key, value in row.items() if key not in was or was[key] != value}
        if moved:
            rows[name] = moved
        if lost := [key for key in plan_rows.get(name, ()) if key not in row]:
            gone[name] = lost
    view: dict[str, object] = {"rows": rows, "gone": gone, "sections": {}}
    laid = with_private_view(overview, view)
    target = resolve_resume_target(seen)  # type: ignore[no-untyped-call]
    laid_stages = _rows(laid, "stages")
    laid_units = _rows(laid, "units")
    laid_modules = _rows(laid, "modules")
    laid_study_maps = _rows(laid, "study_maps")
    laid_programs = _rows(laid, "programs")
    overview_counts = cast("Mapping[str, object]", overview["counts"])
    sections: dict[str, object] = {
        "semesters": [{**semester, "program_id": program["id"]} for program in laid_programs
                      for semester in cast("list[Row]", program.get("semesters") or [])],
        "progress": build_progress(laid_modules, laid_units, laid_study_maps),
        "review_items": [
            *shelving_items(laid_units, laid_study_maps),
            *(row for row in _rows(overview, "review_items") if row["category"] == "inbox"),
            *planning_items(laid_units)],
        "resume_pointer": dict(seen.resume_pointer or {}) if target is not None else {},
        "academic_deadlines": academic_deadlines(seen),
        "atlas_boards": overview["atlas_boards"] if boards is None else boards,
        "counts": {**overview_counts,
                   "stages_complete": sum(row.get("status") == "complete" for row in laid_stages),
                   "source_feedback_records": sum(
                       len(cast("list[object]", row.get("source_feedback") or [])) for row in laid_stages),
                   "units_needing_map": sum(bool(row.get("needs_study_map")) for row in laid_units)},
    }
    view["sections"] = {name: value for name, value in sections.items() if value != overview[name]}
    return view


def boards_of_him(overview: Mapping[str, object], seen: Repo) -> list[Row]:
    """The Atlas boards with his terms on them. A board that is not published carries its drawing."""
    catalog, drawings = build_atlas_boards(seen, cast("Mapping[str, object]", overview["indexes"]))
    published = {(row["template_path"], row["sha256"]) for row in _rows(overview, "atlas_boards")}
    return [
        {**row} if (row["template_path"], row["sha256"]) in published
        else {**row, "canvas": drawings[str(row["template_path"])]} for row in catalog]


def with_private_view(overview: Mapping[str, object], view: Mapping[str, object]) -> dict[str, object]:
    """The overview as he sees it. The published one stays as it is."""
    rows = cast("Mapping[str, Row]", view["rows"])
    gone = cast("Mapping[str, list[str]]", view["gone"])
    sections = cast("Mapping[str, object]", view["sections"])

    def laid(row: Row, name: str) -> Row:
        if name not in rows and name not in gone:
            return row
        lost = gone.get(name, ())
        return {**{key: value for key, value in row.items() if key not in lost}, **rows.get(name, {})}

    def record(row: Row) -> Row:
        row = laid(row, str(row.get("id")))
        if row.get("type") == "study-map":
            row = {**row, "stages": [
                laid(stage, f"{row['id']}/{stage['id']}") for stage in cast("list[Row]", row["stages"])]}
        return row

    lists: dict[str, object] = {
        name: [laid(row, f"{row['study_map_id']}/{row['id']}") for row in _rows(overview, name)]
        if name == "stages" else [record(row) for row in _rows(overview, name)]
        for name in LISTS
    }
    return {**overview, **lists, **sections}
