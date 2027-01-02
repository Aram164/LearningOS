"""Academic module views, exam spine and deadline rows."""

from __future__ import annotations

from learning_os.derive.projection.common import NOT_ABOUT_HIM
from learning_os.derive.projection.common import md_header as _md_header
from learning_os.domain.curriculum.lifecycle import is_retired
from learning_os.domain.snapshot import Repo
from learning_os.store import observations


def exam_spine(repo: Repo) -> list[tuple[str, str, dict, dict]]:
    """(date, module_id, module, attempt) for attempts with result=registered."""
    spine = []
    for mid in sorted(repo.modules):
        module = repo.modules[mid]
        for att in module.get("attempts", []) or []:
            if att.get("result") == "registered" and att.get("date"):
                spine.append((str(att["date"]), mid, module, att))
    spine.sort()
    return spine


#: Attempt results that settle a termin: once one is recorded, the
#: withdrawal deadline no longer governs any decision.
_SETTLED_RESULTS = frozenset({"withdrawn", "sat", "passed", "failed"})


def _withdrawal_deadline_row(module_id: str, module: dict, sitting: dict,
                             termin: int, state: str, today: str) -> dict | None:
    """A dated withdrawal-deadline row, or None while it is not relevant.

    The Rücktritt deadline governs the register/withdraw decision itself,
    so it shows both for a registered sitting and for one with no attempt
    recorded yet. It disappears once the date passes or the termin is
    settled as withdrawn, sat, passed, or failed.
    """
    deadline = str(sitting.get("withdrawal_deadline") or "")
    if not deadline or deadline < today:
        return None
    if state in _SETTLED_RESULTS:
        return None
    label = sitting.get("label") or f"Termin {termin}"
    return {
        "kind": "withdrawal-deadline",
        "start_date": deadline,
        "end_date": deadline,
        "module_id": module_id,
        "title": module.get("title", module_id),
        "termin": termin,
        "label": f"{label} withdrawal deadline",
        "registration_state": state,
    }


def _safe_int(value: object, *, field: str) -> int:
    """Coerce an authored integer without accepting bools or containers as TypeError."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"invalid integer for {field}: {value!r}")
    return int(value)


def academic_deadlines(repo: Repo, *, reference_date: str | None = None) -> list[dict]:
    """Project structured exam sittings and registration windows for interfaces.

    Attempts remain the authority for what the learner actually registered,
    withdrew from, sat, or passed.  Examination sittings describe available
    dates even before an attempt exists; correlating the two here keeps that
    business rule out of every interface.

    An elapsed sitting with no recorded attempt is a missing record, not a
    choice: it stays visible as ``unrecorded`` until an attempt settles it.
    Retired (archived/dropped) modules and closed registration windows
    contribute nothing — the list is for work ahead.

    Live callers leave ``reference_date=None`` to evaluate windows against
    ``observations.today()``. Deterministic static views (Reading Room) pass
    a Git-derived ``reference_date`` explicitly.
    """
    deadlines: list[dict] = []
    represented_attempts: set[tuple[str, int, str]] = set()
    grouped_windows: dict[tuple[str, str, str], dict] = {}
    today = reference_date if reference_date is not None else observations.today().isoformat()

    for mid in sorted(repo.modules):
        module = repo.modules[mid]
        if is_retired(module):
            continue
        examination = module.get("examination") or {}
        attempts = module.get("attempts", []) or []

        for sitting in examination.get("sittings", []) or []:
            start = str(sitting.get("date", ""))
            if not start:
                continue
            end = str(sitting.get("end_date") or start)
            termin = _safe_int(sitting.get("termin", 1), field="sitting.termin")
            matching = [
                attempt for attempt in attempts
                if _safe_int(attempt.get("termin", 0), field="attempt.termin") == termin
                and start <= str(attempt.get("date", "")) <= end
            ]
            state = "unregistered"
            for result in ("registered", "sat", "passed", "failed", "withdrawn"):
                if any(attempt.get("result") == result for attempt in matching):
                    state = result
                    break
            represented_attempts.update(
                (mid, termin, str(attempt.get("date")))
                for attempt in matching if attempt.get("date")
            )
            if state == "unregistered" and end < today:
                state = "unrecorded"
            deadlines.append({
                "kind": "exam",
                "start_date": start,
                "end_date": end,
                "module_id": mid,
                "title": module.get("title", mid),
                "termin": termin,
                "label": sitting.get("label") or f"Termin {termin}",
                "time": sitting.get("time"),
                "notes": sitting.get("notes"),
                "registration_state": state,
            })
            withdrawal = _withdrawal_deadline_row(
                mid, module, sitting, termin, state, today)
            if withdrawal is not None:
                deadlines.append(withdrawal)

        for window in examination.get("registration_windows", []) or []:
            opens = str(window.get("opens", ""))
            closes = str(window.get("closes", ""))
            label = str(window.get("label", "Registration window"))
            if not opens or not closes:
                continue
            if closes < today:
                continue
            key = (opens, closes, label)
            grouped = grouped_windows.setdefault(key, {
                "kind": "registration-window",
                "start_date": opens,
                "end_date": closes,
                "label": label,
                "modules": [],
            })
            grouped["modules"].append({
                "module_id": mid,
                "title": module.get("title", mid),
                "action": window.get("action"),
                "termins": list(window.get("termins", []) or []),
            })

    # A registered attempt remains visible even if its module has not yet been
    # backfilled with an available-sitting record. Retired modules stay out
    # here too: their registered rows are history, not deadlines.
    for date, mid, module, attempt in exam_spine(repo):
        if is_retired(module):
            continue
        key = (mid, _safe_int(attempt.get("termin", 1), field="attempt.termin"), date)
        if key in represented_attempts:
            continue
        deadlines.append({
            "kind": "exam",
            "start_date": date,
            "end_date": date,
            "module_id": mid,
            "title": module.get("title", mid),
            "termin": attempt.get("termin"),
            "label": f"Termin {attempt.get('termin', '')}".strip(),
            "time": None,
            "notes": attempt.get("notes"),
            "registration_state": "registered",
        })

    for grouped in grouped_windows.values():
        grouped["modules"].sort(key=lambda row: row["module_id"])
        deadlines.append(grouped)
    deadlines.sort(key=lambda row: (
        row.get("start_date", ""),
        0 if row.get("kind") == "registration-window" else 1,
        row.get("label", ""),
        row.get("module_id", ""),
    ))
    return deadlines


def exam_spine_lines(repo: Repo) -> list[str]:
    lines = []
    spine = exam_spine(repo)
    if spine:
        lines.append("| Date | Module | Termin | Notes |")
        lines.append("|---|---|---|---|")
        for date, mid, module, att in spine:
            lines.append(f"| {date} | {module.get('title', mid)} (`{mid}`) "
                         f"| {att.get('termin', '')} | {att.get('notes', '')} |")
    else:
        lines.append("(no registered attempt in any module's module.yaml)")
    deadlines = academic_deadlines(repo)
    # Pending means no attempt recorded: upcoming sittings read as a
    # missing fact ("registration not recorded", the brief's phrase) and
    # elapsed ones as the missing record they are ("unrecorded").
    pending = [row for row in deadlines
               if row.get("kind") == "exam"
               and row.get("registration_state") in {"unregistered", "unrecorded"}]
    if pending:
        lines.append("")
        lines.append("**Sittings with no registered attempt yet:**")
        lines.append("")
        for row in pending:
            date = row["start_date"]
            if row.get("end_date") != date:
                date += f" to {row['end_date']}"
            state = ("registration not recorded"
                     if row.get("registration_state") == "unregistered"
                     else "unrecorded")
            lines.append(f"- **{date}** — {row['title']} (`{row['module_id']}`), "
                         f"{row['label']} — {state}"
                         + (f" · {row['notes']}" if row.get("notes") else ""))
    windows = [row for row in deadlines if row.get("kind") == "registration-window"]
    if windows:
        lines.append("")
        lines.append("**Registration windows:**")
        lines.append("")
        for row in windows:
            titles = ", ".join(module["title"] for module in row["modules"])
            lines.append(f"- **{row['start_date']} to {row['end_date']}** — "
                         f"{row['label']}: {titles}")
    return lines


def build_module_view(repo: Repo, generated_at: str) -> str:
    lines = [*_md_header("Module view", generated_at), NOT_ABOUT_HIM, ""]
    lines.append("## Upcoming exam spine (registered attempts, sorted by date)")
    lines.append("")
    lines.extend(exam_spine_lines(repo))
    lines.append("")
    for mid in sorted(repo.modules):
        m = repo.modules[mid]
        lines.append(f"## {m.get('title', mid)}")
        lines.append("")
        ident = [f"`{mid}`", m.get("institution", ""), m.get("code", "")]
        lines.append(" · ".join(str(x) for x in ident if x))
        lines.append("")
        facts = []
        if m.get("credits") is not None:
            facts.append(f"credits: {m['credits']}")
        if m.get("semester"):
            facts.append(f"semester: {m['semester']}")
        facts.append(f"status: {m.get('status', '')}")
        if m.get("examination"):
            ex = m["examination"]
            facts.append(f"examination: {ex.get('type', '')}"
                         + (f" ({ex.get('notes')})" if ex.get("notes") else ""))
        if m.get("grade") is not None:
            facts.append(f"final grade: {m['grade']}")
        lines.append(" · ".join(facts))
        if m.get("components"):
            lines.append("")
            component_titles = [c.get("title", c.get("id", "")) if isinstance(c, dict)
                                else str(c) for c in m["components"]]
            lines.append("Components (one grade): " + " + ".join(component_titles))
        attempts = m.get("attempts", []) or []
        if attempts:
            lines.append("")
            lines.append("| # | Termin | Date | Result | Grade | Notes |")
            lines.append("|---|---|---|---|---|---|")
            for i, att in enumerate(attempts, 1):
                lines.append(f"| {i} | {att.get('termin', '')} | {att.get('date', '')} "
                             f"| {att.get('result', '')} | {att.get('grade', '')} "
                             f"| {att.get('notes', '')} |")
        lines.append("")
    return "\n".join(lines)
