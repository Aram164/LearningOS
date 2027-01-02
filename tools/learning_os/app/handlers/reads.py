"""Reads-area converted handlers (PLAN D4)."""

from __future__ import annotations

import json
from pathlib import Path
from zoneinfo import ZoneInfo

from learning_os import __version__
from learning_os.app.context import OpContext
from learning_os.app.encoders import dumps_compact
from learning_os.app.handlers._shared import inbox_search_rows as _inbox_search_rows
from learning_os.app.handlers._shared import window_values as _window_values
from learning_os.app.projection import manifest_and_repo_as_he_sees, view_of_him
from learning_os.app.projection import manifest_as_he_sees as _manifest
from learning_os.app.proposal import Result
from learning_os.app.ranking import ranked_scan
from learning_os.app.registry import OperationEffects, register
from learning_os.app.validation_service import status_issues
from learning_os.derive.learning_runtime import (
    RuntimeInputError,
    collect_requirements,
    temporary_study_sequence,
)
from learning_os.derive.projection import adoption_counts, exam_spine
from learning_os.derive.projection.learner_interpreter import (
    collect_and_interpret as _collect_and_interpret,
)
from learning_os.derive.projection.projection.atlas import STAGE_CONCEPT
from learning_os.derive.projection.session_compiler import compile_session, replan_session
from learning_os.derive.semantics.goals import RankedCluster, goal_to_dict
from learning_os.derive.semantics.predicates import (
    PREDICATES,
    evaluate,
    module_record_is_owned,
    needs_scope,
)
from learning_os.derive.semantics.recipes import RecipeError, recipes_for
from learning_os.derive.semantics.scan import observe_goal_ledger
from learning_os.derive.semantics.session_counts import FeedError, feed_scan_kwargs
from learning_os.derive.semantics.source_use import evidence_label as _evidence_label
from learning_os.derive.semantics.source_use import use_evidence as _use_evidence
from learning_os.domain.curriculum.lifecycle import UNIT_STATUSES
from learning_os.domain.failures import NotFound, StaleSnapshot, WriteRefused, unreadable_refusal
from learning_os.domain.suggest import expansion, not_found, with_suggestions
from learning_os.store import observations
from learning_os.store.contracts.capability_catalog import load_capability_catalog
from learning_os.store.contracts.json_schema import ContractValidationError, validate_contract
from learning_os.store.contracts.task_scope import entry_read_verbs, task_reading
from learning_os.store.contracts.verb_catalogue import (
    VerbCatalogueError,
    build_verb_catalogue,
)
from learning_os.store.fingerprint import snapshot as _snapshot
from learning_os.store.layout import PathBoundaryError, read_text_inside
from learning_os.store.session.githistory import GitHistoryError
from learning_os.store.session_ledger import SESSION_ID_ENV
from learning_os.store.session_ledger import resolve_session_identity as _resolve_session_identity
from learning_os.store.validation_cache import observe_pins


def _domain_glance(manifest):
    """Summarize the complete projection, independently of record pagination.

    Reads the published manifest — the ordered domain catalog (``domains``)
    and each note's ``domain_bucket`` — and never re-derives buckets from
    paths: the catalog is the one place the placement rule lives (D5).
    """
    catalog = [row.get("id") for row in manifest.get("domains", [])]
    domains = {domain: {"domain": domain, "notes": 0, "crosswalks": 0,
                        "shelves": 0, "entries": 0}
               for domain in catalog}
    for record in manifest.get("records", []):
        kind = record.get("type")
        if kind not in {"note", "collection", "topic-pack"}:
            continue
        if kind == "note":
            domain = record.get("domain_bucket") or "cross-domain"
        else:
            domain = record.get("domain") or "cross-domain"
        row = domains.setdefault(domain, {"domain": domain, "notes": 0,
                                         "crosswalks": 0, "shelves": 0, "entries": 0})
        if kind == "note":
            row["notes"] += 1
            row["crosswalks"] += record.get("role") == "crosswalk"
        else:
            row["shelves"] += 1
            row["entries"] += len(record.get("entries") or [])
    order = [*catalog, *sorted(set(domains) - set(catalog))]
    return [domains[domain] for domain in order]


#: What the brief's ``pointer_state`` means. A confirmed pointer is the
#: learner's last explicit study action -- where study stopped -- never a
#: recommendation. The note ships in the payload so an agent reading only
#: this page cannot mistake one for the other.
POINTER_STATE_NOTE = "confirmed = where study stopped, not a recommendation"


def _recorded_options(manifest) -> list[dict]:
    """Every active track's recorded next action, in id order, unranked.

    Shown regardless of pointer state: the pointer says where study stopped,
    not which active workspace to choose next. Each active workspace's own
    next action carries its id and source path, never a derived ranking. A
    workspace with no recorded action still appears, with an empty action,
    so no track silently drops out of the page. A track whose linked modules
    have no sitting left says so in ``past_last_sitting``; it stays listed, and
    the date is a fact to weigh, not a ranking.
    """
    from learning_os.store import observations

    sittings = _last_sittings(manifest)
    today = observations.today().isoformat()
    options = []
    for record in manifest.get("records", []):
        if not isinstance(record, dict) or record.get("type") != "workspace":
            continue
        if record.get("archived") or record.get("status") != "active":
            continue
        option = {
            "workspace_id": record.get("id"),
            "next_action": record.get("next_action") or "",
            "source": record.get("path") or "",
        }
        linked = {mid: sittings[mid] for mid in record.get("module_ids") or [] if mid in sittings}
        if linked and all(last < today for last in linked.values()):
            option["past_last_sitting"] = dict(sorted(linked.items()))
        options.append(option)
    return sorted(options, key=lambda row: str(row["workspace_id"]))


def _last_sittings(manifest) -> dict[str, str]:
    """Each module's last examination day, for modules that declare sittings."""
    last: dict[str, str] = {}
    for record in manifest.get("records", []):
        if not isinstance(record, dict) or record.get("type") != "module":
            continue
        days = [str(sitting.get("end_date") or sitting.get("date") or "")
                for sitting in (record.get("examination") or {}).get("sittings") or []
                if isinstance(sitting, dict)]
        days = [day for day in days if day]
        if days:
            last[str(record.get("id"))] = max(days)
    return last


def _brief_deadlines(manifest: dict) -> list[dict]:
    """Brief-visible deadlines: absence of evidence reads as a missing fact.

    The projection says ``unregistered`` for a sitting with no recorded
    attempt; the brief is the surface where that absence is most easily
    misread as a decision, so it says ``registration not recorded``
    instead. ``unrecorded`` (elapsed — the record should exist by now)
    passes through unchanged. Row count and order are preserved.
    """
    rows = []
    for row in manifest.get("academic_deadlines", []):
        if isinstance(row, dict) and row.get("registration_state") == "unregistered":
            row = {**row, "registration_state": "registration not recorded"}
        rows.append(row)
    return rows


def _compact_bootstrap(ctx: OpContext, req: dict) -> Result:
    """Bounded summary pages with snapshot-bound continuation (R1 delegate)."""
    root = ctx.root
    try:
        offset, limit = _window_values(
            req.get("offset"), req.get("limit"),
            req.get("expected_snapshot"), 50)
    except WriteRefused as exc:
        exc.site = f"{ctx.operation}.bad-window"
        exc.gateway_message = f"los: {exc}"
        exc.exit_code = 2
        raise
    try:
        snapshot = _snapshot(root, req.get("expected_snapshot"))
        manifest = _manifest(root, snapshot_id=snapshot)
        fields = ("id", "title", "status", "module_id", "program_id", "unit_id",
                  "current_study_map", "current_stage", "needs_study_map",
                  "is_study_candidate")
        collections = {}
        for name in ("programs", "modules", "units", "study_maps"):
            rows = sorted(manifest.get(name, []), key=lambda row: row["id"])
            items = [{key: row[key] for key in fields if key in row}
                     for row in rows[offset:offset + limit]]
            collections[name] = {"items": items, "total": len(rows),
                                 "next_offset": offset + limit if offset + limit < len(rows) else None}
        _snapshot(root, snapshot)
        return Result(
            {"schema_version": 1, "snapshot_id": snapshot,
             "contract": "bootstrap-summary", "collections": collections,
             "resume_pointer": manifest.get("resume_pointer", {}),
             "counts": manifest.get("counts", {}),
             "domain_atlas": _domain_glance(manifest),
             "detail": {"record": "inspect ID", "notes": "note-read NOTE_ID",
                        "content_search": "search QUERY --type note --content",
                        "capabilities": "capabilities --compact --json",
                        "continuation": "bootstrap --compact --offset NEXT_OFFSET --expected-snapshot SNAPSHOT"},
             },

        )
    except StaleSnapshot as exc:
        raise StaleSnapshot(
            str(exc),
            site=f"{ctx.operation}.stale-snapshot",
            prefixed=True,
            exit_code=3,
        ) from exc
    except OSError as exc:
        raise WriteRefused(
            str(exc),
            site=f"{ctx.operation}.read-failed",
            prefixed=True,
            exit_code=2,
        ) from exc


def _brief_bootstrap(ctx: OpContext, req: dict) -> Result:
    """One-page session entry: guards, resume, owed work, deadlines, expands.

    The plan-edit-context-brief shape applied to startup: identities and
    runnable commands, never collections or prose. Owed study maps name the
    units to prep, active maps name the stages to resume, deadlines carry
    the structured exam spine, and every follow-up read is a listed
    command. Single page by construction: paging belongs to --compact.
    """
    if req.get("compact"):
        raise WriteRefused(
            "bootstrap takes one of --brief, --compact",
            site=f"{ctx.operation}.brief-and-compact",
            prefixed=True,
            exit_code=2,
        )
    if req.get("offset"):
        raise WriteRefused(
            "bootstrap --brief is a single page; "
            "page the collections with --compact instead",
            site=f"{ctx.operation}.brief-with-offset",
            prefixed=True,
            exit_code=2,
        )
    root = ctx.root
    try:
        snapshot = _snapshot(root, req.get("expected_snapshot"))
        manifest, repo = manifest_and_repo_as_he_sees(root, snapshot_id=snapshot)
        units = sorted(manifest.get("units", []),
                       key=lambda row: row["id"])
        owed = sorted(row["id"] for row in units
                      if row.get("needs_study_map"))
        # The module-level counterpart of the unit obligation above: a
        # studied academic module whose record names no units. No unit-level
        # obligation can fire for it, so it would otherwise be enrolled and
        # invisible. Derived from the same published rows the unit
        # obligation is derived from, so the two can never disagree.
        unit_counts: dict[str, int] = {}
        for row in units:
            module_id = str(row.get("module_id") or "")
            if module_id:
                unit_counts[module_id] = unit_counts.get(module_id, 0) + 1
        owed_module_scopes = sorted(
            str(row["id"]) for row in manifest.get("modules", [])
            if needs_scope(
                module_kind=row.get("kind", "academic"),
                module_status=row.get("status"),
                unit_count=unit_counts.get(str(row.get("id") or ""), 0),
                owned=module_record_is_owned(row.get("path")),
            )
        )
        # Candidate study maps published once by Core (`is_study_candidate`).
        study_candidates = sorted(
            ({"id": row["id"], "unit_id": row.get("unit_id"),
              "status": row.get("status"),
              "current_stage": row.get("current_stage")}
             for row in manifest.get("study_maps", [])
             if row.get("is_study_candidate") is True),
            key=lambda row: row["id"])
        deadlines = _brief_deadlines(manifest)
        pointer = manifest.get("resume_pointer", {})
        # Manifest production already applies the shared resume resolver.
        # The loaded record distinguishes an invalid pointer from an absent one.
        state = "confirmed" if pointer else ("invalid" if repo.resume_pointer else "missing")
        session_id, session_source = _resolve_session_identity()
        _snapshot(root, snapshot)
        return Result(
            {"schema_version": 1, "snapshot_id": snapshot,
             "contract": "bootstrap-brief",
             "session_identity": {
                 "session_id": session_id,
                 "source": session_source,
                 "how_to_set": (
                     f"name it before the first write — export "
                     f"{SESSION_ID_ENV}=<id> when the shell persists, or "
                     f"seal session_id in each write envelope "
                     f"(.venv/bin/python tools/seal_envelope.py --session-id <id>); without "
                     f"either, writes share this channel's ledger"
                 ),
             },
             "resume_pointer": pointer,
             "pointer_state": state,
             "pointer_state_note": POINTER_STATE_NOTE,
             "recorded_options": _recorded_options(manifest),
             "recorded_options_note": (
                 "workspace next actions are recorded options, not current "
                 "priorities and not a target selection for the current request; "
                 "follow the learner's named module, unit or stage; "
                 "compare with current dates and state"
             ),
             "counts": manifest.get("counts", {}),
             "owed_study_maps": owed,
             "owed_module_scopes": owed_module_scopes,
             "study_candidates": study_candidates,
             "academic_deadlines": deadlines,
             "deadline_count": len(deadlines),
             "domain_atlas": _domain_glance(manifest),
             "expand": {
                 "full_compact": expansion(
                     "bootstrap", "--compact",
                     "--expected-snapshot", snapshot),
                 "continuation": expansion(
                     "bootstrap", "--compact", "--offset", "NEXT_OFFSET",
                     "--expected-snapshot", "SNAPSHOT"),
                 "resume": expansion("resume", "--json"),
                 "inspect": expansion("inspect", "ID"),
                 "coordination": expansion("inspect", "coordination"),
                 "intelligence_scan": expansion(
                     "intelligence-scan", "--brief", "--json"),
                 "note_read": expansion("note-read", "NOTE_ID"),
                 "inbox_list": expansion("inbox-list"),
                 "inbox_read": expansion("inbox-read", "NAME"),
                 "content_search": expansion(
                     "search", "QUERY", "--type", "note", "--content"),
                 "material_search": expansion("material-search", "QUERY"),
                 "ability_context": expansion(
                     "ability-context", "--expected-snapshot", snapshot),
                 "material_span": expansion(
                     "material-span", "UNIT_ID", "ROUTE_ID"),
                 "capability_detail": expansion(
                     "capabilities", "NAME", "--json"),
                 "plan_brief": [expansion(
                     "plan-edit-context", unit_id, "--brief",
                     "--expected-snapshot", snapshot)
                                for unit_id in owed],
             },
             },

        )
    except StaleSnapshot as exc:
        raise StaleSnapshot(
            str(exc),
            site=f"{ctx.operation}.stale-snapshot",
            prefixed=True,
            exit_code=3,
        ) from exc
    except OSError as exc:
        raise WriteRefused(
            str(exc),
            site=f"{ctx.operation}.read-failed",
            prefixed=True,
            exit_code=2,
        ) from exc


@register("operator.bootstrap", kind="query", parallel_safe=True, memo_profile="manifest-brief", read_session_profile="manifest-brief", effects=OperationEffects.READ)
def bootstrap(ctx: OpContext, req: dict) -> Result:
    """Serve the operator bootstrap: full, brief, or compact pages."""
    if req.get("brief"):
        return _brief_bootstrap(ctx, req)
    if req.get("compact"):
        return _compact_bootstrap(ctx, req)
    root = ctx.root
    manifest = _manifest(root, restamp=True)
    payload = {
        "capabilities": _capabilities(root),
        "snapshot": manifest.get("_generated", {}),
        "programs": manifest.get("programs", []),
        "modules": manifest.get("modules", []),
        "units": manifest.get("units", []),
        "study_candidates": [m for m in manifest.get("study_maps", [])
                             if m.get("is_study_candidate") is True],
        "resume_pointer": manifest.get("resume_pointer", {}),
        "next": "Resume the pointer or choose any visible module and unit.",
    }
    return Result(payload)


@register("program.list", kind="query", effects=OperationEffects.READ)
def program_list(ctx: OpContext, req: dict) -> Result:
    """List programs as discovery rows."""
    manifest = _manifest(ctx.root)
    return Result(manifest.get("programs", []))


@register("overview.private", kind="query", effects=OperationEffects.READ)
def overview_private(ctx: OpContext, req: dict) -> Result:
    """What is private about him in the overview, for the app to lay over ``manifest.json``."""
    return Result(view_of_him(ctx.root))


def _human_status(payload: dict, view: dict | None = None) -> str:
    """The exact status screen: counts, exam spine, validation, home page."""
    c = payload["counts"]
    adoption = payload["adoption"]
    spine = payload["exam_spine"]
    validation = payload["validation"]
    today = view.get("today") if isinstance(view, dict) else None
    lines = [
        f"Learning OS v3 · learning_os v{payload['learning_os']} · {payload['root']}",
        f"  notes {c['notes']} · concepts {c['concepts']} · "
        f"relations {c['concept_relations']} · sources {c['sources']}",
        f"  programs {c['programs']} · modules {c['modules']} "
        f"({c['modules_enrolled']} enrolled) · units {c['units']} · "
        f"study maps {c['study_maps']} · "
        f"workspaces {c['active_workspaces']} active "
        f"({c['standing_workspaces']} standing), "
        f"{c['archived_workspaces']} archived",
        f"  inbox {c['inbox_items']} top-level · {c['inbox_files']} files · "
        f"garden {c['garden_notes']} · "
        f"reviewed {adoption['notes_reviewed']}/{c['notes']} · "
        f"evidence {adoption['notes_with_evidence']}/{c['notes']}",
    ]
    if spine:
        for e in spine:
            past = (
                ", past, no result recorded"
                if isinstance(today, str) and str(e["date"]) < today
                else ""
            )
            lines.append(f"  exam: {e['date']} — {e['title']} (Termin {e['termin']}){past}")
    else:
        lines.append("  exam: no registered attempt in any module's module.yaml")
    if validation == {"skipped": True}:
        lines.append("  validation: skipped (--no-validate)")
    else:
        errors = validation["errors"]
        warnings = validation["warnings"]
        state = f"{errors} error(s)" if errors else "OK"
        if warnings:
            state += (f" · {warnings} warning(s), visible and nonblocking "
                      "(`make warnings` for the delta)")
        lines.append(f"  validation: {state}")
    lines.append("  human home page: generated/reading-room.md (make views)")
    return "\n".join(lines)


@register("status.read", kind="tool", human=_human_status, effects=OperationEffects.DERIVED_WRITE)
def status(ctx: OpContext, req: dict) -> Result:
    """Serve the status screen: counts, exam spine, and validation."""
    root = ctx.root
    no_validate = req.get("no_validate")
    # Cache pins are observed before anything is read, so a write landing
    # mid-read can only cost a later miss, never a stale hit.
    pins = None if no_validate else observe_pins(root)
    repo = ctx.repo()
    if repo.parse_failures:
        # Fail closed like every other manifest-backed read: the counts
        # below would silently exclude whatever could not be read.
        message = unreadable_refusal(root, repo.parse_failures, "status")
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.unreadable-records",
            prefixed=True,
            exit_code=2,
        )
    # --no-validate skips validation but never the refusal above: an
    # unreadable tree refuses before these counts are even considered.
    if no_validate:
        errors = warnings = 0
    else:
        issues = status_issues(ctx.plan(), pins)  # the files are what is checked
        errors = sum(1 for i in issues if i.severity == "E")
        warnings = sum(1 for i in issues if i.severity == "W")

    inbox = root / "work" / "inbox"
    n_inbox = len([f for f in inbox.iterdir()
                   if not f.name.startswith(".")]) if inbox.is_dir() else 0
    # The recursive file count agrees with `inbox-list` by construction:
    # it is the same discovery rows `inbox-list` prints. `inbox_items`
    # keeps its top-level meaning, so a folder drop still counts 1 there.
    n_inbox_files = len(_inbox_search_rows(root))
    active = repo.active_workspaces()
    ad = adoption_counts(repo)
    # Programs and modules count the way the manifest does: the quarantined
    # Master's Planning program and compatibility-only (project-migrated)
    # modules are boundary records, not study records. The projection in
    # genout/projection/records_curriculum.py (project_programs,
    # project_modules) is the authority for the filters; the
    # status/bootstrap parity test fails if the two drift apart.
    programs = [p for p in repo.programs.values()
                if p.data.get("status") not in {"quarantined", "boundary-only"}
                and p.data.get("kind") not in {"quarantine", "boundary"}]
    modules = {mid: m for mid, m in repo.modules.items()
               if not m.get("compatibility_only")}
    spine = [
        {"date": date, "module_id": mid,
         "title": module.get("title", mid), "termin": att.get("termin")}
        for date, mid, module, att in exam_spine(repo)
    ]

    payload = {
        "learning_os": __version__,
        "root": str(root),
        "counts": {
            "notes": len(repo.notes),
            "concepts": len(repo.concepts),
            "concept_relations": len(repo.relations),
            "sources": len(repo.sources),
            "programs": len(programs),
            "programs_quarantined": len(repo.programs) - len(programs),
            "modules": len(modules),
            "modules_compatibility_only": len(repo.modules) - len(modules),
            "modules_enrolled": sum(
                1 for m in modules.values() if m.get("status") == "enrolled"),
            "active_workspaces": len(active),
            "standing_workspaces": sum(1 for w in active if w.standing),
            "archived_workspaces": len(repo.archived_workspaces()),
            "inbox_items": n_inbox,
            "inbox_files": n_inbox_files,
            "garden_notes": len(repo.garden_notes),
            "units": len(repo.units),
            "study_maps": len(repo.study_maps),
        },
        "adoption": {
            "notes_reviewed": ad["notes_reviewed"],
            "notes_with_evidence": ad["notes_with_evidence"],
        },
        "exam_spine": spine,
        # `ok` means what validation success means: zero errors. It used to
        # require zero warnings too, which made this field permanently false
        # against a repository carrying 535 deliberately deferred warnings —
        # an always-red light nobody can act on is not a signal. Whether a
        # warning is NEW is a separate question with its own gate,
        # `tools/warning_baseline.py --check`; status does not run it, because
        # a status read must not depend on a recorded baseline being current.
        "validation": {"skipped": True} if no_validate else {
            "errors": errors, "warnings": warnings, "ok": errors == 0},
    }
    return Result(payload,
                  human_view={"today": observations.today().isoformat()},
                  diagnostic_failed=bool(errors))


def _coerce(raw: str) -> object:
    """One ``--input k=v`` value. JSON first (numbers, booleans, arrays,
    objects, quoted strings), falling back to the bare string — so
    ``--input scope=current`` and ``--input
    entries='[{"type":"derivation","ref":"note://x"}]'`` both work."""
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return raw


@register("semantic.query", kind="tool", effects=OperationEffects.READ)
def semantic(ctx: OpContext, req: dict) -> Result:
    """Evaluate one predicate, list the registry, or serve a recipe."""
    if req.get("recipe"):
        try:
            rows = recipes_for(req["recipe"])
        except RecipeError as exc:
            raise WriteRefused(
                str(exc),
                site=f"{ctx.operation}.bad-recipe",
                prefixed=True,
                exit_code=2,
            ) from exc
        return Result({"class": req["recipe"], "recipes": rows})
    if req.get("list"):
        return Result(
            [{"name": name,
              "inputs": list(PREDICATES[name].authoritative_inputs),
              "authority": PREDICATES[name].authority,
              "description": PREDICATES[name].description}
             for name in sorted(PREDICATES)])
    name = req.get("predicate")
    if name not in PREDICATES:
        message = f"unknown semantic predicate: {name}"
        see = (f"los: see `los semantic --list` for the {len(PREDICATES)} "
               "registered names")
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.unknown-predicate",
            extra_stderr=(see,),
            gateway_message=f"los: {message}\n{see}",
            exit_code=2,
        )
    inputs: dict[str, object] = {}
    for item in req.get("input") or []:
        key, separator, value = item.partition("=")
        if not separator or not key.strip():
            raise WriteRefused(
                f"--input takes k=v, got {item!r}",
                site=f"{ctx.operation}.bad-input",
                prefixed=True,
                exit_code=2,
            )
        inputs[key.strip()] = _coerce(value)
    try:
        verdict = evaluate(name, **inputs)
    except TypeError as exc:
        raise WriteRefused(
            f"malformed inputs for {name}: {exc}",
            site=f"{ctx.operation}.malformed-inputs",
            prefixed=True,
            exit_code=2,
        ) from exc
    return Result({"predicate": name, "verdict": verdict,
                   "inputs": inputs})


#: Brief cap: at most this many ranked groups, whatever the tiers hold. The
#: top two tiers alone held 61 groups on 2026-09-23, so a tier cutoff cannot
#: bound the page -- only a rank cutoff can.
BRIEF_GROUP_LIMIT = 5

#: Member goal ids sampled per brief group summary. The rest count toward
#: ``omitted_members`` and never print: a summary stays a summary even for
#: the largest cluster.
BRIEF_MEMBER_SAMPLE = 6


def _tier_label(row: RankedCluster) -> str:
    if row.tier == 1:
        return f"before {row.nearest_sitting} ({row.days_until}d)"
    if row.tier == 2:
        return f"ahead of {row.nearest_sitting} ({row.days_until}d)"
    if row.tier == 3:
        return "active study, no dated pressure"
    if row.tier == 5:
        return "retired module"
    return "no dated pressure"


def _full_result_route(req) -> str:
    """The runnable command for the un-truncated scan behind a brief page."""
    parts = ["intelligence-scan"]
    if req.get("days", 30) != 30:
        parts += ["--days", str(req["days"])]
    if req.get("feed"):
        parts += ["--feed", str(req["feed"])]
    return " ".join([*parts, "--json"])


def _brief_group_summary(number: int, row: RankedCluster) -> dict:
    """One bounded ranked-group summary for the brief page."""
    cluster = row.cluster
    members = list(cluster.member_ids)
    sample = members[:BRIEF_MEMBER_SAMPLE]
    return {
        "rank": number,
        "cluster_id": cluster.cluster_id,
        "detector": cluster.detector,
        "title": cluster.title,
        "tier": row.tier,
        "tier_label": _tier_label(row),
        "nearest_sitting": row.nearest_sitting,
        "days_until": row.days_until,
        "member_count": len(members),
        "sample_goal_ids": sample,
        "omitted_members": len(members) - len(sample),
    }


def _brief_scan_page(req, goals, ranked) -> dict:
    """At most five ranked groups plus totals; the agent entry path.

    Bounded by rank, never by tier: even when every shown group bears on
    an exam, the page stays five summaries. The omitted counts and
    ``full_result`` route to the complete scan; the full ``--json`` shape
    is untouched for consumers that need every goal.
    """
    quiet_ids = {goal.goal_id for goal in goals if goal.quiet}
    ranked = [row for row in ranked if not set(row.cluster.member_ids).issubset(quiet_ids)]
    shown = list(ranked[:BRIEF_GROUP_LIMIT])
    summaries = [_brief_group_summary(number, row)
                 for number, row in enumerate(shown, start=1)]
    shown_goals = sum(item["member_count"] for item in summaries)
    total_goals = sum(len(row.cluster.member_ids) for row in ranked)
    return {
        "contract": "intelligence-scan-brief",
        "groups": summaries,
        "total_groups": len(ranked),
        "total_goals": total_goals,
        "omitted_groups": len(ranked) - len(shown),
        "omitted_goals": total_goals - shown_goals,
        "full_result": _full_result_route(req),
    }


def _unique_feed_object(pairs: list[tuple[str, object]]) -> dict:
    """Refuse ambiguous JSON before a duplicate key can discard evidence."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise FeedError(f"malformed feed: duplicate JSON key {key!r}")
        result[key] = value
    return result


def _human_intelligence_scan(payload, view) -> str:
    """The exact scan screen, rendered from the handler's view (SPEC (bu) 1)."""
    if view["brief"]:
        view = {**view, "ranked": [row for row in view["ranked"] if not row.get("quiet")]}
        view["goal_count"] = sum(len(row["members"]) for row in view["ranked"])
    if view["goal_count"] == 0:
        return ("intelligence scan: no candidates — "
                "nothing moved that the detectors cover")
    lines = [f"intelligence scan: {view['goal_count']} candidate(s) in "
             f"{len(view['ranked'])} group(s) — review before Aram decides:"]
    attention = [row for row in view["ranked"] if row["tier"] <= 2]
    upcoming = [row["days_until"] for row in attention
                if row["days_until"] is not None]
    if upcoming:
        urgent_goals = sum(len(row["members"]) for row in attention)
        lines.append(f"{len(attention)} group(s), {urgent_goals} goal(s), bear on a "
                     f"sitting in the next {min(upcoming)}d.")
    visible = view["ranked"][:BRIEF_GROUP_LIMIT] if view["brief"] else view["ranked"]
    for number, row in enumerate(visible, start=1):
        lines.append(f"{number}. [{row['tier_label']}] {row['title']}")
        members = row["members"]
        if len(members) == 1 and members[0] in view["evidence"]:
            lines.append(f"   evidence: {', '.join(view['evidence'][members[0]])}")
        else:
            shown = ", ".join(members[:6])
            if len(members) > 6:
                shown += f" … +{len(members) - 6} more"
            lines.append(f"   goals ({len(members)}): {shown}")
    if view["brief"] and len(view["ranked"]) > len(visible):
        omitted = view["goal_count"] - sum(len(row["members"]) for row in visible)
        lines.append(f"({len(view['ranked']) - len(visible)} more group(s), {omitted} goal(s) "
                     "omitted -- rerun without --brief for the full queue)")
    lines.append("Record Aram's explicit decision per goal id: "
                 "los goal <id> --reject|--defer|--close")
    if view["hidden_count"]:
        lines.append(f"({view['hidden_count']} decided goal(s) stay hidden — see `los goal`)")
    return "\n".join(lines)


@register("intelligence.scan", kind="tool", human=_human_intelligence_scan, parallel_safe=True, memo_profile="manifest-brief", read_session_profile="manifest-brief", effects=OperationEffects.READ)
def intelligence_scan(ctx: OpContext, req: dict) -> Result:
    """Run one observation loop: observe, interpret, propose.

    ``--brief`` caps the page at five ranked groups plus totals; with
    ``--json`` that is the agent entry path. ``--feed`` reads a
    caller-owned JSON session-count file (see session_counts) so the
    three count detectors can fire; the scan never writes it.
    """
    if req["days"] < 0:
        raise WriteRefused(
            "intelligence scan: --days is never negative",
            site=f"{ctx.operation}.negative-days",
            exit_code=2,
        )
    feed = None
    if req.get("feed"):
        try:
            raw = Path(req["feed"]).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise WriteRefused(
                f"intelligence scan: cannot read --feed: {exc}",
                site=f"{ctx.operation}.unreadable-feed",
                exit_code=2,
            ) from exc
        try:
            feed = json.loads(raw, object_pairs_hook=_unique_feed_object)
        except FeedError as exc:
            raise WriteRefused(
                f"intelligence scan: {exc}",
                site=f"{ctx.operation}.malformed-feed",
                exit_code=2,
            ) from exc
        except (ValueError, RecursionError) as exc:
            raise WriteRefused(
                f"intelligence scan: --feed is not JSON: {exc}",
                site=f"{ctx.operation}.feed-not-json",
                exit_code=2,
            ) from exc
        try:
            feed_scan_kwargs(feed)
        except FeedError as exc:
            raise WriteRefused(
                f"intelligence scan: {exc}",
                site=f"{ctx.operation}.invalid-feed",
                exit_code=2,
            ) from exc
    root = ctx.root
    try:
        ledger = observe_goal_ledger(root)
        goals, ranked, hidden = ranked_scan(root, days=req["days"], feed=feed, goal_ledger=ledger)
    except GitHistoryError as exc:
        raise WriteRefused(
            f"intelligence scan: cannot read Git history: {exc}",
            site=f"{ctx.operation}.git-history",
            exit_code=2,
        ) from exc
    except (OSError, ValueError) as exc:
        raise WriteRefused(
            f"intelligence scan: cannot rank the queue: {exc}",
            site=f"{ctx.operation}.unrankable-queue",
            exit_code=2,
        ) from exc
    if req.get("brief"):
        payload = _brief_scan_page(req, goals, ranked)
        payload["detectors"] = {key: dict(row) for key, row in ledger.metrics.items()}
    else:
        payload = {"goals": [goal_to_dict(goal) for goal in goals]}
    quiet_ids = {goal.goal_id for goal in goals if goal.quiet}
    view = {
        "brief": bool(req.get("brief")),
        "goal_count": len(goals),
        "ranked": [{
            "tier": row.tier,
            "nearest_sitting": row.nearest_sitting,
            "days_until": row.days_until,
            "title": row.cluster.title,
            "members": list(row.cluster.member_ids),
            "quiet": set(row.cluster.member_ids).issubset(quiet_ids),
            "tier_label": _tier_label(row),
        } for row in ranked],
        "evidence": {goal.goal_id: list(goal.evidence) for goal in goals},
        "hidden_count": hidden,
    }
    return Result(payload,  human_view=view)


# The OPERATOR contract (system/OPERATOR.md) — what `los.py capabilities`
# announces about the gateway itself. This is a third, independent version:
#   operator/gateway contract  here (CONTRACT_VERSION below)
#   canonical record format    system/contracts/data-contract.yaml
#   published manifest shape   system/contracts/manifest-contract.yaml
# Three contracts sharing the name "contract_version" is how the manifest came
# to be published under an old version after its shape had already changed
# (2026-08-08). Stored and projected versions must always be read from their
# producer-owned declarations, never copied into this comment.
CONTRACT_VERSION = 2

#: The compact payload places the task router right after this identity key,
#: before the query/command/verb inventories it indexes.
_TASK_ROUTER_ANCHOR = "operator_contract"


def _capabilities(root: Path) -> dict:
    """Return the executable capability catalogue, not a duplicated list."""
    import copy

    from learning_os.app.read_session import current_session

    session = current_session(root)
    cached = session.get(("resource", "capability-catalogue")) if session is not None else None
    catalogue = copy.deepcopy(cached) if isinstance(cached, dict) else load_capability_catalog(root)
    if cached is None and session is not None:
        session.put(("resource", "capability-catalogue"), copy.deepcopy(catalogue))
    return {
        "contract_version": CONTRACT_VERSION,
        "capability_contract_version": catalogue["contract_version"],
        "cli_protocol": catalogue.get("cli_protocol", 3),
        "gateway": "tools/los.py",
        "projection": "generated/manifest.json",
        "operator_contract": "system/OPERATOR.md",
        "queries": catalogue.get("queries", {}),
        "commands": catalogue.get("commands", {}),
        "private_commands": catalogue.get("private_commands", {}),
        "rules": {
            "canonical_writes_are_transactional": True,
            "successful_writes_have_receipts": True,
            "artifact_revision_conflicts_fail_closed": True,
            "shelving_requires_explicit_approval": True,
            "ordinary_interfaces_read_projection_only": True,
            "module_plan_preflight_required": True,
            "ai_actions_are_provider_independent": True,
            "bounded_ai_actions_use_exact_context": True,
        },
        "root": str(root),
    }


def _verb_catalogue(root: Path):
    """The merged catalogue: one row per CLI verb, with the task it starts."""
    from learning_os.app.read_session import current_session

    session = current_session(root)
    cached = session.get(("resource", "verb-catalogue")) if session is not None else None
    if cached is not None:
        return cached
    try:
        catalogue = build_verb_catalogue(root)
        if session is not None:
            session.put(("resource", "verb-catalogue"), catalogue)
        return catalogue
    except VerbCatalogueError as exc:
        raise WriteRefused(
            f"the declared CLI surfaces do not join into one catalogue: "
            f"{'; '.join(exc.problems)}",
            site="capabilities.read.unjoined-catalogue",
            prefixed=True,
            exit_code=2,
        ) from exc


def _human_capabilities(payload, view) -> str:
    """The exact capabilities screen (SPEC (bu) 1).

    The name/compact branches print JSON even without ``--json``; the
    human renderer replays those exact bytes, selected by the view's
    branch. The default branch renders the five-line screen.
    """
    if view["branch"] in ("name", "compact"):
        return dumps_compact(payload)
    return "\n".join(
        [f"LearningOS operator contract v{payload['contract_version']}",
         f"  gateway: {payload['gateway']}",
         f"  projection: {payload['projection']}",
         "  transactional commands: " + ", ".join(sorted(payload["commands"])),
         "  every successful canonical write has one receipt"])


@register("capabilities.read", kind="tool", human=_human_capabilities, parallel_safe=True, memo_profile="catalogue", read_session_profile="catalogue", effects=OperationEffects.READ)
def capabilities(ctx: OpContext, req: dict) -> Result:
    """Serve the machine discovery/read catalogue, in full or in part.

    ``NAME`` names one thing: a capability, a CLI command, or a task. The
    operator contract writes the command; the capability catalogue writes the
    capability; the task contract writes the task. Rejecting two of the
    three left the documented expansion path — ``capabilities NAME --json``,
    where every other document names the command — refusing the names the
    contract itself uses.
    """
    root = ctx.root
    payload = _capabilities(root)
    name = req.get("name")
    compact = req.get("compact")
    if name and compact:
        raise WriteRefused(
            "choose --compact or one capability name",
            site=f"{ctx.operation}.compact-and-name",
            prefixed=True,
            exit_code=2,
        )
    catalogue = _verb_catalogue(root)
    if name:
        row = catalogue.capability(name) or catalogue.verb(name) \
            or catalogue.operation(name)
        task = catalogue.task(name)
        if row is None and task is None:
            raise WriteRefused(
                f"unknown or non-public capability: {name}",
                site=f"{ctx.operation}.unknown-capability",
                prefixed=True,
                exit_code=2,
            )
        if task is not None:
            payload["task"] = task.as_dict()
            payload["verbs"] = [
                catalogue.verb(verb).as_dict()
                for verb in dict.fromkeys(entry_read_verbs(task.entry_read))
                if catalogue.verb(verb) is not None
            ]
            payload["tasks"] = [task.as_dict()]
            # The sections the task binds, inline and bounded, so the entry
            # read is the reading instead of a list of documents to open.
            payload["read"] = task_reading(root, task.procedures, task.scope)
            for key in ("queries", "commands", "private_commands"):
                payload[key] = {}
            return Result(payload, human_view={"branch": "name"})
        capability = row.capability
        section = next(
            (key for key in ("queries", "commands", "private_commands") if capability in payload[key]),
            None,
        )
        if section is None:
            for key in ("queries", "commands", "private_commands"):
                payload[key] = {}
        else:
            definition = payload[section][capability]
            for key in ("queries", "commands", "private_commands"):
                payload[key] = {capability: definition} if key == section else {}
            if section in ("commands", "private_commands"):
                relative = f"system/schema/capabilities/{capability}.schema.json"
                try:
                    schema = json.loads(read_text_inside(root, root / relative))
                    if not isinstance(schema, dict):
                        raise ValueError("payload schema must be an object")
                except (OSError, PathBoundaryError, ValueError) as exc:
                    raise WriteRefused(
                        f"cannot read declared payload schema: {exc}",
                        site=f"{ctx.operation}.unreadable-payload-schema",
                        prefixed=True,
                        exit_code=2,
                    ) from exc
                payload["payload_schema_path"] = relative
                payload["payload_schema"] = schema
        payload["verb"] = row.as_dict()
        payload["invocation"] = catalogue.invocations[row.verb]
        payload["verbs"] = [row.as_dict()]
        payload["tasks"] = [
            catalogue.task(task_id).as_dict()
            for task_id in row.tasks
            if catalogue.task(task_id) is not None
        ]
        # A task whose entry read is this very expansion (`log:` starts at
        # `capabilities capture.create --json`) gets its reading here, as
        # `capabilities TASK --json` would give it: the documented entry is
        # the reading, not a pointer to a second call (#22).
        entered = catalogue.entered_at(name, row.capability, row.verb)
        if len(entered) == 1:
            payload["read"] = task_reading(root, entered[0].procedures,
                                           entered[0].scope)
        return Result(payload,
                      human_view={"branch": "name"})
    if compact:
        for key in ("queries", "commands", "private_commands"):
            payload[key] = sorted(payload[key])
        # Task-first discovery: the router that says what each task's entry
        # read is comes before the command/query/verb inventories it indexes.
        # Identity metadata stays first; verbose inventories follow. Insertion
        # order is the wire order (no serializer here sorts object keys).
        tasks = [
            {"id": task.id, "task": task.task, "entry_read": task.entry_read}
            for task in catalogue.tasks
        ]
        verbs = [row.verb for row in catalogue.verbs]
        ordered: dict = {}
        for key, value in payload.items():
            ordered[key] = value
            if key == _TASK_ROUTER_ANCHOR:
                ordered["tasks"] = tasks
        if "tasks" not in ordered:
            ordered["tasks"] = tasks
        ordered["verbs"] = verbs
        ordered["detail"] = "capabilities NAME --json"
        return Result(ordered,
                      human_view={"branch": "compact"})
    payload["verbs"] = [row.as_dict() for row in catalogue.verbs]
    payload["tasks"] = [task.as_dict() for task in catalogue.tasks]
    return Result(payload,
                  human_view={"branch": "screen"})


def _use_evidence_from_manifest(manifest: dict) -> dict[str, dict[str, int]]:
    """Recorded stage-use evidence per source id, read from the manifest.

    The same tally `_use_evidence` computes from the loaded repo: every
    study map is projected and projected stages keep `source_feedback`
    verbatim, so the two agree exactly. Lets `related` skip the repo load
    on the manifest-reuse fast path (#83).
    """
    tallies: dict[str, dict[str, int]] = {}
    for study_map in manifest.get("study_maps", []) or []:
        if not isinstance(study_map, dict):
            continue
        for stage in study_map.get("stages", []) or []:
            if not isinstance(stage, dict):
                continue
            for entry in stage.get("source_feedback", []) or []:
                if not isinstance(entry, dict):
                    continue
                source_id = entry.get("source_id")
                if not source_id:
                    continue
                tally = tallies.setdefault(source_id, {})
                value = entry.get("feedback")
                if not value:
                    continue
                tally[value] = tally.get(value, 0) + 1
    return tallies


#: Declared-edge fields walked from the record itself, in stable order.
RELATED_LIST_FIELDS = ("concepts", "sources", "contexts", "notes",
                       "program_ids", "module_ids", "unit_ids", "unit_order",
                       "related_module_ids", "supersedes")
RELATED_SCALAR_FIELDS = ("workspace_id", "area_id", "module_id", "unit_id",
                         "current_study_map")

#: Backlink tables walked in both directions. Every table maps an owner to
#: its members; the walk answers the direct lookup and the inverse scan, so
#: membership in one direction always implies the reverse edge (JF-15). The
#: differently-shaped concept_relations table stays out: concept relations
#: are already walked both ways from the manifest relations list.
RELATED_BACKLINK_TABLES = ("concept_to_notes", "source_to_notes",
                           "workspace_to_notes", "module_to_workspaces",
                           "unit_to_workspaces", "module_to_units",
                           "source_to_units", "note_incoming")

#: The read-time label for a note→source analysis edge (#81). The edge says
#: "this note analyses pages of that source", not "this note cites it".
ANALYSES_VIA = "analyses"


def _analysis_source_of(record) -> str | None:
    """The registered source a record's resolved analysis binds, or None."""
    binding = record.get("material_analysis") if isinstance(record, dict) else None
    if not isinstance(binding, dict) or binding.get("resolution") != "resolved":
        return None
    source_id = binding.get("source_id")
    return source_id if isinstance(source_id, str) else None


def related_records(manifest: dict, raw_id: str, repo=None, *, tallies=None) -> list[dict]:
    """Ranked one-hop connections for one record id.

    Pure over the manifest (plus recorded use-evidence tallied from the
    repo when given, or the precomputed `tallies` when the caller read
    them from the manifest instead): the record's own declared edges,
    every backlink table in both directions, concept relations both ways,
    project relationships both ways, and the published module-concept
    edges between a concept and the units whose stages tag it (each edge
    reasoned by its stage, `stage-concept:<stage-id>`). Unknown ids
    answer [] — the caller owns the not-found error. Aliases resolve
    through project_aliases.

    Ranking is deterministic: more distinct edges first, then recorded
    stage use-evidence per source exactly as material-context ranks it
    (positive counts first, mismatch counts last), then stable id order.
    Each result names the edges that produced it in `via`. A source↔note
    edge through `source_to_notes` gains the additional `analyses` token
    when the note's resolved material analysis binds that source (#81).
    """
    by_id = {r.get("id"): r for r in manifest.get("records", [])}
    resolved = (manifest.get("project_aliases") or {}).get(raw_id, raw_id)
    rec = by_id.get(resolved)
    if rec is None:
        return []
    reasons: dict[str, set[str]] = {}

    def link(rid, why):
        if isinstance(rid, str) and rid in by_id:
            reasons.setdefault(rid, set()).add(why)

    for key in RELATED_LIST_FIELDS:
        for rid in rec.get(key, []) or []:
            link(rid, key)
    for key in RELATED_SCALAR_FIELDS:
        if rec.get(key):
            link(rec[key], key)
    backlinks = manifest.get("backlinks", {}) or {}
    for table in RELATED_BACKLINK_TABLES:
        members = (backlinks.get(table) or {}).get(resolved, []) or []
        for rid in members:
            link(rid, f"backlink:{table}")
            if table == "source_to_notes" \
                    and _analysis_source_of(by_id.get(rid)) == resolved:
                link(rid, ANALYSES_VIA)
        for owner, owned in ((backlinks.get(table) or {}).items()):
            if isinstance(owned, list) and resolved in owned:
                link(owner, f"inverse:{table}")
                if table == "source_to_notes" \
                        and _analysis_source_of(by_id.get(resolved)) == owner:
                    link(owner, ANALYSES_VIA)
    for relation in manifest.get("relations", []) or []:
        if not isinstance(relation, dict):
            continue
        if relation.get("from") == resolved:
            link(relation.get("to"), "relation")
        if relation.get("to") == resolved:
            link(relation.get("from"), "relation")
    # Stage concept tags ride the published module-concept edges (#97): a
    # concept links to the units whose stages tag it, and a unit links to
    # its stages' concepts, each edge reasoned by its exact stage. Stages
    # are structural sub-ids, not records, so they reason the edge rather
    # than row in it. Knowledge-node evidence stays out: the edge kind and
    # the issue scope are stage tags only.
    for edge in manifest.get("module_concept_edges", []) or []:
        if not isinstance(edge, dict):
            continue
        concept_id = edge.get("concept_id")
        for evidence in edge.get("evidence") or []:
            if not isinstance(evidence, dict):
                continue
            if evidence.get("kind") != STAGE_CONCEPT:
                continue
            unit_id = evidence.get("unit_id")
            stage_id = evidence.get("stage_id")
            if not unit_id or not stage_id:
                continue
            reason = f"{STAGE_CONCEPT}:{stage_id}"
            if resolved == concept_id:
                link(unit_id, reason)
            if resolved == unit_id:
                link(concept_id, reason)
    if repo is not None:
        tallies = _use_evidence(repo)
    elif tallies is None:
        tallies = {}
    ranked = []
    for rid, whys in reasons.items():
        tally = tallies.get(rid, {}) if by_id[rid].get("type") == "source" else {}
        label = _evidence_label(tally)
        ranked.append((-len(whys), -label["positive"], label["mismatch"], rid))
    ranked.sort()
    return [{"id": rid, "type": by_id[rid].get("type"),
             "title": by_id[rid].get("title"), "path": by_id[rid].get("path"),
             "via": sorted(reasons[rid])}
            for _, _, _, rid in ranked]


@register("related.read", kind="query", effects=OperationEffects.READ)
def related(ctx: OpContext, req: dict) -> Result:
    """Ranked one-hop connections for one record id."""
    root = ctx.root
    try:
        offset, limit = _window_values(
            req.get("offset", 0),
            req.get("limit", _COMPACT_LIMIT_DEFAULT),
            req.get("expected_snapshot"),
            50,
        )
    except WriteRefused as exc:
        exc.site = f"{ctx.operation}.bad-window"
        exc.gateway_message = f"los: {exc}"
        exc.exit_code = 2
        raise
    try:
        snapshot = _snapshot(root, req.get("expected_snapshot"))
        manifest = _manifest(root, snapshot_id=snapshot)
        by_id = {r.get("id"): r for r in manifest["records"]}
        resolved_id = (manifest.get("project_aliases") or {}).get(req["id"], req["id"])
        if resolved_id not in by_id:
            message = not_found("record", req["id"], by_id)
            raise NotFound(
                "record", req["id"], by_id,
                site=f"{ctx.operation}.unknown-id",
                gateway_message=f"los: {message}",
                exit_code=2,
            )
        # Tallies come from the manifest itself (identical to the repo tally),
        # so related skips the repo load on the reuse fast path (#83).
        rows = related_records(manifest, resolved_id, None,
                               tallies=_use_evidence_from_manifest(manifest))
        total = len(rows)
        items = rows[offset:offset + limit]
        payload = {
            "schema_version": 1,
            "snapshot_id": snapshot,
            "contract": "related-records",
            "id": resolved_id,
            "items": items,
            "total": total,
            "offset": offset,
            "next_offset": offset + limit if offset + limit < total else None,
        }
        if by_id[resolved_id].get("type") in ("concept", "note"):
            try:
                from learning_os.derive.retention import retention_candidates

                payload["retention"] = retention_candidates(ctx.repo(), resolved_id)
            except Exception:
                payload["retention"] = {
                    "about": resolved_id,
                    "compare": [],
                    "bridge": [],
                    "evidence": [],
                    "empty_reason": "the comparison could not be computed; nothing was searched",
                    "unavailable": True,
                }
        if by_id[resolved_id].get("type") == "source":
            try:
                from learning_os.derive.semantics.change_impact import what_rests_on

                payload["rests_on"] = what_rests_on(ctx.repo(), resolved_id).to_dict()
            except Exception:
                payload["rests_on"] = {
                    "target": resolved_id,
                    "target_kind": "source",
                    "summary": "reverse dependencies could not be computed",
                    "unavailable": True,
                }
        _snapshot(root, snapshot)
        return Result(payload)
    except StaleSnapshot as exc:
        raise StaleSnapshot(
            str(exc),
            site=f"{ctx.operation}.stale-snapshot",
            prefixed=True,
            exit_code=3,
        ) from exc
    except OSError as exc:
        raise WriteRefused(
            str(exc),
            site=f"{ctx.operation}.read-failed",
            prefixed=True,
            exit_code=2,
        ) from exc


@register("runtime.session", kind="porcelain", effects=OperationEffects.READ)
def runtime_session(ctx: OpContext, req: dict) -> Result:
    """Propose (or repair) one runtime study session. Read-only."""
    root = ctx.root
    try:
        before = ctx.snapshot_id()
        if req["expected_snapshot"] is not None and req["expected_snapshot"] != before:
            raise StaleSnapshot(
                "snapshot changed; reload before proposing a session",
                site=f"{ctx.operation}.stale-snapshot",
            )
        context = json.loads(req["context_json"])
        repo = ctx.repo()
        requirement = next((r for r in collect_requirements(repo) if r["id"] == req["requirement"]), None)
        if requirement is None:
            raise RuntimeInputError(f"unknown requirement: {req['requirement']}")
        interpretation = _collect_and_interpret(repo)[requirement["id"]]
        if bool(req["previous_json"]) != bool(req["event"]):
            raise RuntimeInputError("bounded repair requires both --previous-json and --event")
        if req["previous_json"]:
            previous_packet = json.loads(req["previous_json"])
            validate_contract(root, "runtime-session.schema.json", previous_packet)
            if previous_packet.get("snapshot_id") != before:
                raise StaleSnapshot(
                    "previous proposal belongs to a different snapshot; propose a fresh session",
                    site=f"{ctx.operation}.previous-stale",
                )
            session = replan_session(repo, previous_packet, requirement,
                                     interpretation, context, req["event"], before)
        else:
            session = compile_session(repo, requirement, interpretation, context)
        result = {"contract": "runtime-session-v1", "schema_version": 1,
                  "snapshot_id": before, "session": session}
        validate_contract(root, "runtime-session.schema.json", result)
        if before != _snapshot(ctx.root):
            raise StaleSnapshot(
                "snapshot changed during runtime read; retry",
                site=f"{ctx.operation}.mid-read-stale",
            )
        return Result(result)
    except (RuntimeInputError, ContractValidationError,
            json.JSONDecodeError, OSError) as exc:
        raise WriteRefused(
            str(exc),
            site=f"{ctx.operation}.bad-input",
            prefixed=True,
            exit_code=2,
        ) from exc


_UNIT_SUMMARY_FIELDS = ("id", "title", "status", "module_id", "component_id",
                        "order", "current_study_map", "needs_study_map")
_COMPACT_LIMIT_DEFAULT = 20


def _unit_summary(row):
    """The eight discovery fields, with explicit nulls kept and absent dropped."""
    return {key: row[key] for key in _UNIT_SUMMARY_FIELDS if key in row}


def _component_ids(manifest) -> set[str]:
    """Every known component: declared on a module or named by a unit."""
    ids = set()
    for module in manifest.get("modules", []) or []:
        if not isinstance(module, dict):
            continue
        for component in module.get("components", []) or []:
            if isinstance(component, dict) and component.get("id"):
                ids.add(component["id"])
            elif isinstance(component, str) and component:
                ids.add(component)
    for row in manifest.get("units", []) or []:
        if isinstance(row, dict) and row.get("component_id"):
            ids.add(row["component_id"])
    return ids


def _filtered_units(manifest, req, operation):
    rows = manifest.get("units", [])
    if req.get("module_id"):
        modules = [row.get("id") for row in manifest.get("modules", []) or []
                   if isinstance(row, dict) and row.get("id")]
        if req["module_id"] not in modules:
            message = not_found("module", req["module_id"], modules)
            raise NotFound(
                "module", req["module_id"], modules,
                site=f"{operation}.unknown-module",
                gateway_message=f"los: {message}",
                exit_code=2,
            )
        rows = [row for row in rows if row.get("module_id") == req["module_id"]]
    if req.get("component_id"):
        known = _component_ids(manifest)
        if req["component_id"] not in known:
            message = not_found("component", req["component_id"], known)
            raise NotFound(
                "component", req["component_id"], known,
                site=f"{operation}.unknown-component",
                gateway_message=f"los: {message}",
                exit_code=2,
            )
        rows = [row for row in rows if row.get("component_id") == req["component_id"]]
    if req.get("status"):
        if req["status"] not in UNIT_STATUSES:
            message = with_suggestions(
                f"unknown status: {req['status']}", req["status"], UNIT_STATUSES)
            raise WriteRefused(
                message,
                site=f"{operation}.unknown-status",
                prefixed=True,
                exit_code=2,
            )
        rows = [row for row in rows if row.get("status") == req["status"]]
    return rows


def _unit_list_compact(ctx: OpContext, req: dict) -> Result:
    root = ctx.root
    try:
        try:
            offset, limit = _window_values(
                req.get("offset"), req.get("limit"),
                req.get("expected_snapshot"), 50)
        except WriteRefused as exc:
            exc.site = f"{ctx.operation}.bad-window"
            exc.gateway_message = f"los: {exc}"
            exc.exit_code = 2
            raise
        snapshot = _snapshot(root, req.get("expected_snapshot"))
        manifest = _manifest(root, snapshot_id=snapshot)
        rows = sorted(_filtered_units(manifest, req, ctx.operation),
                      key=lambda row: row["id"])
        total = len(rows)
        items = [_unit_summary(row) for row in rows[offset:offset + limit]]
        _snapshot(root, snapshot)
        return Result(
            {"schema_version": 1, "snapshot_id": snapshot,
             "contract": "unit-list-summary",
             "filters": {key: value for key, value in (
                 ("module_id", req.get("module_id")),
                 ("component_id", req.get("component_id")),
                 ("status", req.get("status"))) if value is not None},
             "items": items, "total": total,
             "next_offset": offset + limit if offset + limit < total else None,
             "detail": "inspect UNIT_ID"})
    except StaleSnapshot as exc:
        raise StaleSnapshot(
            str(exc),
            site=f"{ctx.operation}.stale-snapshot",
        ) from exc
    except OSError as exc:
        raise WriteRefused(
            str(exc),
            site=f"{ctx.operation}.read-failed",
            prefixed=True,
            exit_code=2,
        ) from exc


@register("unit.list", kind="query", effects=OperationEffects.READ)
def unit_list(ctx: OpContext, req: dict) -> Result:
    """List units, optionally filtered; compact serves the summary page."""
    root = ctx.root
    if req.get("compact"):
        return _unit_list_compact(ctx, req)
    if (req.get("offset") or req.get("limit") != _COMPACT_LIMIT_DEFAULT
            or req.get("expected_snapshot") is not None):
        raise WriteRefused(
            "--offset/--limit/--expected-snapshot need --compact",
            site=f"{ctx.operation}.window-needs-compact",
            prefixed=True,
            exit_code=2,
        )
    manifest = _manifest(root)
    return Result(_filtered_units(manifest, req, ctx.operation))


@register("module.list", kind="query", effects=OperationEffects.READ)
def module_list(ctx: OpContext, req: dict) -> Result:
    """List modules with optional program/status filters."""
    root = ctx.root
    manifest = _manifest(root)
    rows = manifest.get("modules", [])
    if req.get("program_id"):
        rows = [row for row in rows if row.get("area_id") == req["program_id"]]
    if req.get("status"):
        rows = [row for row in rows if row.get("status") == req["status"]]
    return Result(rows)


@register("study.sequence", kind="porcelain", effects=OperationEffects.READ)
def study_sequence(ctx: OpContext, req: dict) -> Result:
    """Preview a temporary Unit-stage order without creating a session record."""
    try:
        before = ctx.snapshot_id()
        if req.get("expected_snapshot") and req["expected_snapshot"] != before:
            raise StaleSnapshot("snapshot changed; reload before choosing a temporary sequence",
                                site="study.sequence.stale-snapshot")
        ids = json.loads(req["stage_ids_json"]) if req.get("stage_ids_json") is not None else None
        if req.get("stage_ids_json") is not None and ids is None:
            raise RuntimeInputError("stage IDs must be an ordered list, not null")
        repo = ctx.repo()
        if req["unit_id"] not in repo.units:
            raise NotFound("unit", req["unit_id"], repo.units,
                           site="study.sequence.unknown-unit", exit_code=2)
        result = temporary_study_sequence(repo, req["unit_id"], ids)
        from learning_os.store import observations
        result.update(contract="study-sequence-v1", snapshot_id=before,
                      valid_on_date=observations.now().astimezone(ZoneInfo("Europe/Berlin")).date().isoformat(),
                      timezone="Europe/Berlin", lifetime="unit-view-and-snapshot", canonical_files_written=0)
        validate_contract(ctx.root, "study-sequence.schema.json", result)
        if before != _snapshot(ctx.root):
            raise StaleSnapshot("snapshot changed during sequence preview; retry",
                                site="study.sequence.stale-snapshot")
        return Result(result)
    except (RuntimeInputError, ContractValidationError, json.JSONDecodeError, OSError) as exc:
        raise WriteRefused(str(exc), site="study.sequence.bad-input", prefixed=True, exit_code=2) from exc
