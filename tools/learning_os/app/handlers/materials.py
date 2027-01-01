"""Material reading for plan editing: edit context, source spans and material context."""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import closing, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Never, cast

import yaml

from learning_os.app.context import OpContext
from learning_os.app.gateway import prepare_review_envelope
from learning_os.app.handlers._shared import guard_rows as _guard_rows
from learning_os.app.handlers._shared import map_for_unit as _map_for_unit
from learning_os.app.handlers._shared import render_creation_check as _render_creation_check
from learning_os.app.proposal import ResponsePayload, Result, TransactionProposal
from learning_os.app.registry import OperationEffects, register
from learning_os.app.study_replies import (
    material_search_text,
    material_span_text,
    text_reply_payload,
)
from learning_os.derive.learning_runtime import (
    RuntimeInputError,
    read_stage_results,
    stage_results_for,
)
from learning_os.derive.material_synthesis import material_synthesis_freshness
from learning_os.derive.semantics.claim_status import claims_summary, observe_claims_with_audits
from learning_os.domain.failures import NotFound, StaleSnapshot, WriteRefused
from learning_os.domain.material_inventory import (
    earlier_problems,
    moved_pages,
    render_manifest,
)
from learning_os.domain.material_refs import (
    MATERIAL_FIELDS,
    PATCH_FIELDS,
    compact_map,
    matching_routes,
    unit_routes,
)
from learning_os.domain.relations import quote_on_page
from learning_os.domain.suggest import (
    MAX_SUGGESTIONS,
    expansion,
    not_found,
    suggest,
    with_suggestions,
)
from learning_os.store.contracts.write_scopes import WriteScopeError, normalize_relative_path
from learning_os.store.fingerprint import snapshot as _snapshot
from learning_os.store.material_analysis import observe_local_material
from learning_os.store.materials.evidence_verify import (
    pdf_layout_pages,
    pdf_layout_renderings,
    pdf_page_picture,
)
from learning_os.store.materials.handles import MaterialResolver
from learning_os.store.materials.pdf_text import CACHE_EXTRACTOR
from learning_os.store.materials.presentation import (
    COMPACT_STUDY_SPAN_CONTRACT,
    agent_memory_explore_payload,
    agent_search_payload,
    compact_search_payload,
    compact_span_payload,
    evidence_card_payload,
    evidence_cards_payload,
    material_open_url,
)
from learning_os.store.materials.reading_cards import (
    MAX_OPEN_ENTRIES,
    AmbiguousReadingCardError,
    Read,
    ReadingStore,
    ReadingStoreError,
    SettleRefusal,
    entry_view,
    join_adopt_commands,
    join_settle_commands,
    pages_label,
    treatment_kinds_hint,
    valid_session,
)
from learning_os.store.materials.resolution import (
    MaterialPathError,
    open_material_relpath,
    project_material_resource,
    resolve_route_material_files,
    sha256_file,
)
from learning_os.store.materials.retrieval_state import (
    RETRIEVAL_STATE_SCHEMA_VERSION,
    PreparedSearchContext,
    PreparedStateError,
    PreparedStateStore,
    build_completeness,
    build_search_context_data,
    card_membership_fingerprint,
    completeness_notice,
    concepts_fingerprint,
    lifecycle_timer,
    lookup_prepared_search_context,
    open_prepared_store,
    save_prepared_concepts,
    save_prepared_search_context,
    timed_phase,
)
from learning_os.store.materials.search_index import (
    ObservationsChanged,
    resolve_doc_prefix,
    unrefreshed_pdfs,
)
from learning_os.store.materials.slices import (
    MAX_EXCERPT,
    MAX_SLICE_PAGES,
    PDFExcerptUnavailable,
    SlicePart,
    SliceResolutionError,
    describe_layout_delivery,
    describe_page_delivery,
    describe_page_request,
    parse_explicit_page_ranges,
    parse_locator_page_ranges,
    pdf_part_from_bytes,
    verified_cached_poppler_fallback,
)
from learning_os.store.materials.slices import read_part as _read_part
from learning_os.store.materials.slices import unit_note_scope as _unit_note_scope
from learning_os.store.revisions import artifact_revision
from learning_os.store.transactions import parse_expected_revisions

MAX_STAGE_RESULTS = 5

def _analysis_notes(repo):
    return sorted((note for note in repo.notes.values()
                   if isinstance(note.meta.get("material_analysis"), dict)),
                  key=lambda note: note.id)

def _approved_assessments(repo):
    found = []
    for synthesis_id in sorted(repo.unit_material_syntheses):
        data = repo.unit_material_syntheses[synthesis_id]
        if not isinstance(data, dict) or data.get("status") != "approved":
            continue
        unit_id = data.get("unit_id")
        assessments = data.get("route_assessments")
        if not isinstance(assessments, list):
            continue
        for assessment in assessments:
            if isinstance(assessment, dict):
                found.append((synthesis_id, unit_id, assessment))
    found.sort(key=lambda row: (row[1] or "", row[2].get("route_id") or ""))
    return found

def _freshness_label(root, binding, observations=None):
    """Live source freshness: current, stale, or unreadable. Never inferred.

    When `observations` is given, the observed bytes (or their absence)
    are recorded under the material relpath so a paged continuation can
    prove the external state it pages over did not move between pages.
    """
    material = str(binding.get("material") or "")
    observation = observe_local_material(
        root.parent / "materials", material,
        str(binding.get("recorded_source_digest") or ""))
    if observations is not None:
        live = observation.get("live_digest")
        observations[f"material:{material}"] = \
            live if live is not None else observation["status"]
    status = observation["status"]
    if status in ("current", "stale"):
        return status
    return "unreadable"


#: Batch reads serve at most this many routes: one snapshot, one load,
#: and a payload an operator can still review. Mirrors inspect's batch cap.
MAX_BATCH_ROUTES = 20


def _unit(ctx, repo, unit_id):
    """The unit, or an R6 refusal (SPEC (bi) item 7).

    Moved from ``commands.material`` for the plan reads (SPEC (bs)
    item 3): the miss is a ``NotFound`` with the byte-identical legacy
    complaint; the corrupt-catalogue guard stays a site-less plain
    refusal, exactly as it propagated.
    """
    unit = repo.units.get(unit_id)
    if unit is None:
        complaint = with_suggestions(
            f"unit not found: {unit_id}", unit_id, repo.units)
        raise NotFound("unit", unit_id, repo.units, message=complaint,
                       site=f"{ctx.operation}.unknown-unit")
    if unit.module_id not in repo.module_source_maps:
        raise WriteRefused(f"unit {unit_id} has no module source map")
    return unit


def _route(ctx, routes, route_id):
    """One exact route id, or an R6 refusal (SPEC (bi) item 7).

    Moved from ``commands.material`` for the plan reads (SPEC (bs)
    item 3): the miss is a ``NotFound`` with the byte-identical legacy
    complaint; the ambiguous match keeps the legacy plain refusal and
    its text, as ``_require_route`` does.
    """
    matches = [r for r in routes if r["id"] == route_id]
    if len(matches) != 1:
        complaint = with_suggestions(
            f"route {route_id} is missing or ambiguous in this unit",
            route_id, [row["id"] for row in routes])
        if not matches:
            raise NotFound("route", route_id,
                           [row["id"] for row in routes],
                           message=complaint,
                           site=f"{ctx.operation}.unknown-route")
        raise WriteRefused(complaint)
    return matches[0]


def _route_entry(ctx, routes, study_map, source_map, unit, route_id):
    """One exact route plus its stage uses: the scalar and batch shape.

    Both selectors build on this so their per-route fields cannot drift.
    Raises WriteRefused for a missing, cross-unit or ambiguous route id.

    Moved from ``commands.material`` for the plan reads (SPEC (bs)
    item 3); only the context threads through to the lookup.
    """
    route = _route(ctx, routes, route_id)
    uses = []
    if study_map:
        raw_stages = {s["id"]: s for s in (study_map.authored_data or study_map.data)["stages"]}
        for stage in study_map.data.get("stages", []):
            for i, resource in enumerate(stage.get("resources", [])):
                if not isinstance(resource, dict):
                    continue
                raw = raw_stages[stage["id"]]["resources"][i]
                ref = raw.get("material_ref", {}) if isinstance(raw, dict) else {}
                matches = matching_routes(resource, routes)
                if ref.get("route_id") == route["id"] or (
                    len(matches) == 1 and matches[0]["id"] == route["id"]
                ):
                    uses.append({"stage_id": stage["id"], "resource_index": i,
                                 "scope_triage": resource.get("scope_triage"),
                                 "overrides": {k: v for k, v in resource.items()
                                               if k in MATERIAL_FIELDS
                                               and (k in raw if ref else
                                                    v != route.get(MATERIAL_FIELDS[k]))}})
    return {"route": route, "uses": uses,
            "patch_fields": sorted(PATCH_FIELDS),
            "patch_capability": "route.patch"}


def _batch_entries(ctx, routes, study_map, source_map, unit, route_ids):
    """Ordered route entries for 1-20 distinct routes of one unit.

    Every id is resolved before any entry is built, so a missing,
    cross-unit, duplicate or out-of-bounds request refuses the whole
    batch — never a partial payload.

    Moved from ``commands.material`` for the plan reads (SPEC (bs)
    item 3); only the context threads through to the lookups.
    """
    ids = list(route_ids or [])
    if not ids:
        raise WriteRefused(
            "plan-edit-context batch needs at least one route id",
            site=f"{ctx.operation}.empty-batch")
    if len(ids) > MAX_BATCH_ROUTES:
        raise WriteRefused(
            f"plan-edit-context accepts at most {MAX_BATCH_ROUTES} routes per batch",
            site=f"{ctx.operation}.batch-too-many")
    if len(set(ids)) != len(ids):
        raise WriteRefused(
            "plan-edit-context batch route ids are distinct",
            site=f"{ctx.operation}.batch-duplicate")
    for route_id in ids:
        _route(ctx, routes, route_id)
    return [_route_entry(ctx, routes, study_map, source_map, unit, route_id)
            for route_id in ids]


def _stage_entry(ctx, study_map, stage_id):
    """One stage's own flags and placements, without the whole map.

    Returns the stage row as stored (effective, expanded): identity,
    status, triage and exam flags, objective, concepts, runtime target,
    and resource placements. Raises WriteRefused for a missing stage or
    a unit with no study map — never a partial payload.

    Moved from ``commands.material`` for the plan reads (SPEC (bs)
    item 3): the miss is an R6 ``NotFound`` with the byte-identical
    legacy complaint; the ambiguous match keeps the legacy plain
    refusal and its text.
    """
    if study_map is None:
        raise WriteRefused(
            "plan-edit-context --stage-id needs a unit with a study map",
            site=f"{ctx.operation}.stage-needs-map")
    stages = [s for s in study_map.data.get("stages", []) if isinstance(s, dict)]
    matches = [s for s in stages if s.get("id") == stage_id]
    if len(matches) != 1:
        complaint = f"stage {stage_id} is missing or ambiguous in this unit"
        if not matches:
            raise NotFound("stage", stage_id,
                           [s["id"] for s in stages if s.get("id")],
                           message=complaint,
                           site=f"{ctx.operation}.unknown-stage")
        raise WriteRefused(complaint)
    return dict(matches[0])


def _unit_audit(root, repo, unit) -> dict:
    """Deterministic planning audit for one unit: counts and lists, no judgments.

    Reports what the catalogue contains and where it stands — depth, scope,
    triage, placements, synthesis freshness — without deciding what is useful.
    The operator still reads the material; this only makes the shape visible
    before that reading starts.

    Moved verbatim from ``commands.material`` for the plan reads (SPEC
    (bs) item 3).
    """
    from learning_os.app._plan_gate import match_key as _match_key
    from learning_os.derive.material_synthesis import (
        MaterialSynthesisError,
        synthesis_destination,
        validate_unit_material_synthesis,
    )

    source_map = repo.module_source_maps[unit.module_id]
    routes = unit_routes(source_map, unit.module_id, unit.id)
    study_map = _map_for_unit(repo, unit.id)
    stages = study_map.data.get("stages", []) if study_map else []
    placements = [r for s in stages if isinstance(s, dict)
                  for r in (s.get("resources", []) or []) if isinstance(r, dict)]
    placed_keys = {_match_key(r) for r in placements}

    def placed(route):
        return (("route", route.get("id")) in placed_keys
                or ("source", route.get("source_id"), route.get("locator")) in placed_keys)

    by_depth: dict[str, int] = {}
    by_scope: dict[str, int] = {}
    for route in routes:
        by_depth[route.get("depth", "unstated")] = by_depth.get(route.get("depth", "unstated"), 0) + 1
        by_scope[route.get("scope", "unstated")] = by_scope.get(route.get("scope", "unstated"), 0) + 1
    triage_by_stage: dict[str, dict] = {}
    for stage in stages:
        if not isinstance(stage, dict):
            continue
        counts: dict[str, int] = {}
        for resource in stage.get("resources", []) or []:
            if not isinstance(resource, dict):
                continue
            key = resource.get("scope_triage", "untriaged")
            counts[key] = counts.get(key, 0) + 1
        triage_by_stage[stage.get("id", "?")] = counts
    advanced_required = sorted(
        route["id"] for route in routes
        if route.get("depth") == "advanced-reference"
        and any(r.get("scope_triage") in {"required-now", "helpful-now"}
                for r in placements
                if _match_key(r) in (("route", route.get("id")),
                                     ("source", route.get("source_id"),
                                      route.get("locator")))))
    current_unplaced = sorted(
        route["id"] for route in routes
        if route.get("scope") in {"current", "prerequisite"} and not placed(route))
    legacy: dict[str, list] = {}
    for source in source_map.get("sources", []) or []:
        if not isinstance(source, dict):
            continue
        strings = [r for r in source.get("unit_routes", []) or []
                   if isinstance(r, str)]
        if strings:
            legacy[str(source.get("source_id"))] = strings
    legacy_sources = set(legacy)
    exact_with_unresolved = sorted(
        route["id"] for route in routes
        if route.get("source_id") in legacy_sources)
    unplaced = sorted(route["id"] for route in routes if not placed(route))
    try:
        destination = synthesis_destination(root, unit.id, repo=repo)
    except MaterialSynthesisError:
        destination = None
    present = bool(destination and destination.is_file())
    synthesis: dict = {"present": present,
                       "replacement_required_if_evidential_routes_change": present,
                       "replacement_reason": (
                           "an existing dossier needs a staged replacement when evidential routes change"
                           if present else "no existing dossier requires replacement"),
                       "fresh": False, "detail": None,
                       "deep_reviewed": 0, "screened": 0,
                       "unevaluated": 0, "unavailable": 0}
    if synthesis["present"]:
        try:
            dossier = yaml.safe_load(destination.read_text(encoding="utf-8"))
            validate_unit_material_synthesis(root, unit.id, dossier, repo=repo)
            synthesis["fresh"] = True
        except Exception as exc:  # noqa: BLE001 - freshness is best-effort reporting
            synthesis["detail"] = str(exc)
        try:
            for row in (dossier.get("route_assessments", []) or []):
                status = row.get("review_status")
                if status == "deep-reviewed":
                    synthesis["deep_reviewed"] += 1
                elif status == "screened":
                    synthesis["screened"] += 1
                elif status == "unevaluated":
                    synthesis["unevaluated"] += 1
                elif status == "unavailable":
                    synthesis["unavailable"] += 1
        except Exception:  # noqa: BLE001 - counts stay zero on unreadable dossiers
            pass
    adjacent: dict[str, list] = {}
    unit_source_ids = {r.get("source_id") for r in routes}
    for other_id, other in sorted(repo.units.items()):
        if other_id == unit.id or other.module_id != unit.module_id:
            continue
        try:
            other_routes = unit_routes(
                repo.module_source_maps[other.module_id], other.module_id, other_id)
        except Exception:  # noqa: BLE001 - one unreadable neighbour skips, never blocks
            continue
        shared = sorted(unit_source_ids & {r.get("source_id") for r in other_routes})
        if shared:
            adjacent[other_id] = shared
    return {
        "unit_id": unit.id,
        "module_id": unit.module_id,
        "source_records": len(unit_source_ids),
        "routes": len(routes),
        "placements": len(placements),
        "routes_by_depth": by_depth,
        "routes_by_scope": by_scope,
        "triage_by_stage": triage_by_stage,
        "advanced_reference_placed_required_or_helpful": advanced_required,
        "current_or_prerequisite_unplaced": current_unplaced,
        "legacy_string_routes_by_source": legacy,
        "exact_routes_with_unresolved_siblings": exact_with_unresolved,
        "unplaced_routes": unplaced,
        "synthesis": synthesis,
        "adjacent_unit_source_reuse": adjacent,
        "scope_authority": unit.data.get("scope_sources", []),
        "prior_year_boundary": sorted(
            route["id"] for route in routes if route.get("scope") == "prior-year"),
        "out_of_scope_present": sorted(
            route["id"] for route in routes if route.get("scope") == "out-of-scope"),
    }


def _brief_analysis_refs(root, repo, unit, routes, snapshot, *, include_related=False) -> dict:
    """Reusable analysis references for one unit's routes: ids, never bodies.

    The same durable records material-context searches — analysis notes
    standing direct against this unit's routes plus approved unit
    assessments — as identifiers with freshness, review, and resolution
    labels. Same-source-only notes are counted with an expansion hint,
    listed only through --include-related. Follow-up reads fetch bodies
    through the expand commands, never from here.

    Moved verbatim from ``commands.material`` for the plan reads (SPEC
    (bs) item 3).
    """
    pairs = [(route.get("source_id"), route) for route in routes
             if route.get("source_id")]
    refs = []
    related = []
    for note in _analysis_notes(repo):
        binding = note.meta["material_analysis"]
        standing = _unit_note_scope(repo, binding, pairs)
        if standing is None:
            continue
        (refs if standing == "direct" else related).append({
            "note_id": note.id,
            "source_id": binding.get("source_id"),
            "scope": standing,
            "resolution": binding.get("resolution"),
            "review": note.meta.get("semantic_review"),
            "inspected_range": binding.get("inspected_range") or {},
            "freshness": _freshness_label(root, binding),
            "path": note.path.relative_to(root).as_posix(),
        })
    assessed: list[str] = []
    stale: list[str] = []
    freshness_by_synthesis: dict[str, dict] = {}
    for synthesis_id, row_unit, assessment in _approved_assessments(repo):
        if row_unit != unit.id:
            continue
        route_id = assessment.get("route_id")
        if not isinstance(route_id, str):
            continue
        fresh = freshness_by_synthesis.get(synthesis_id)
        if fresh is None:
            dossier = repo.unit_material_syntheses.get(synthesis_id)
            fresh = material_synthesis_freshness(
                root, unit.id, dossier if isinstance(dossier, dict) else {},
                repo=repo)
            freshness_by_synthesis[synthesis_id] = fresh
        (assessed if fresh["status"] == "current" else stale).append(route_id)
    by_resolution: dict = {}
    for ref in refs:
        by_resolution[ref["resolution"]] = by_resolution.get(ref["resolution"], 0) + 1
    out = {"analysis_notes": refs,
           "related_count": len(related),
           "related_expand": expansion(
               "plan-edit-context", unit.id, "--brief", "--include-related",
               "--expected-snapshot", snapshot),
           "approved_assessment_routes": sorted(assessed),
           "stale_assessment_routes": sorted(stale),
           "analysis_by_resolution": by_resolution}
    if include_related:
        out["related_notes"] = related
    return out


def _brief_payload(root, repo, unit, routes, study_map, artifacts, snapshot,
                   *, include_related=False, include_neighbors=False) -> dict:
    """The brief preparation form: what the next command needs, nothing else.

    Identities, guards, id inventories, the audit's missing-evidence lists,
    reusable analysis references, required follow-up inputs, applicable
    preflight checks, and explicit expandable commands. Full route bodies,
    the study map, and analysis prose stay behind the expand references.
    The neighboring-unit source-reuse map is discovery information, not
    coverage: the brief carries its count, and the complete map lists only
    through the explicit expansion.

    Moved verbatim from ``commands.material`` for the plan reads (SPEC
    (bs) item 3).
    """
    route_ids = sorted(r["id"] for r in routes if r.get("id"))
    stages = study_map.data.get("stages", []) if study_map else []
    stage_rows = [s for s in stages if isinstance(s, dict)]
    stage_ids = sorted(s["id"] for s in stage_rows if s.get("id"))
    batches = [
        expansion("plan-edit-context", unit.id, "--route-ids",
                  *route_ids[i:i + MAX_BATCH_ROUTES],
                  "--expected-snapshot", snapshot)
        for i in range(0, len(route_ids), MAX_BATCH_ROUTES)]
    audit = _unit_audit(root, repo, unit)
    neighbors = audit["adjacent_unit_source_reuse"]
    brief_audit = {key: value for key, value in audit.items()
                   if key != "adjacent_unit_source_reuse"}
    brief_audit["adjacent_unit_source_reuse_count"] = len(neighbors)
    if include_neighbors:
        brief_audit["adjacent_unit_source_reuse"] = neighbors
    return {
        "contract": "plan-edit-context-brief",
        "unit_id": unit.id,
        "module_id": unit.module_id,
        "artifact_revisions": _guard_rows(root, artifacts),
        "inventory": {
            "route_ids": route_ids,
            "stage_ids": stage_ids,
            "route_count": len(route_ids),
            "stage_count": len(stage_ids),
            "placement_count": sum(
                len(s.get("resources", []) or []) for s in stage_rows),
        },
        "unit_audit": brief_audit,
        "analysis_refs": _brief_analysis_refs(
            root, repo, unit, routes, snapshot,
            include_related=include_related),
        "required_inputs": {
            "route_patch": {
                "route_id": (f"one of the {len(route_ids)} inventoried route ids"),
                "changes": {
                    "fields": sorted(PATCH_FIELDS),
                    "rules": ("nonempty text per field, at most 16000 characters, "
                              "declared material fields only"),
                },
                "guards": ("artifact_revisions above; the gateway envelope "
                           "carries the snapshot"),
            },
            "plan_replace": {
                "file": ("reviewed package bytes for unit-plan-revise, "
                         "unit-map-import, or module-plan-import"),
                "round_trip": ("save the --check JSON, then apply with "
                               "--apply-reviewed-sha256 and --review-report"),
                "guards": ("artifact_revisions above; the saved report carries "
                           "the exact prepared envelope"),
            },
        },
        "preflight": [
            {"operation": "route-patch",
             "check": expansion(
                 "route-patch", unit.id, "ROUTE_ID",
                 "--changes", "JSON", "--check")},
            {"operation": "unit-plan-revise",
             "check": expansion(
                 "unit-plan-revise", unit.id, "--file", "REVISION.yaml",
                 "--check")},
            {"operation": "unit-map-import",
             "check": expansion(
                 "unit-map-import", unit.id, "--file", "MAP.yaml", "--check")},
            {"operation": "module-plan-import",
             "check": expansion(
                 "module-plan-import", unit.module_id, "--file", "PLAN.yaml",
                 "--check")},
            {"operation": "verify",
             "check": (".venv/bin/python tools/verify_plan_receipt.py "
                       f"--report REPORT.json --unit {unit.id}")},
        ],
        "expand": {
            "full": expansion(
                "plan-edit-context", unit.id, "--expected-snapshot", snapshot),
            "full_audit": expansion(
                "plan-edit-context", unit.id, "--audit",
                "--expected-snapshot", snapshot),
            "adjacent_unit_source_reuse": expansion(
                "plan-edit-context", unit.id, "--brief", "--include-neighbors",
                "--expected-snapshot", snapshot),
            "route_batches": batches,
            "stages": {sid: expansion(
                "plan-edit-context", unit.id, "--stage-id", sid,
                "--expected-snapshot", snapshot)
                       for sid in stage_ids},
            "analysis_search": expansion(
                "search", "QUERY", "--type", "note", "--content",
                "--expected-snapshot", snapshot),
        },
    }


@register("plan.edit-context", kind="query", effects=OperationEffects.READ)
def plan_edit_context(ctx: OpContext, req: dict) -> Result:
    """Assemble one unit's edit context: map, routes, selections, audit."""
    root = ctx.root
    snapshot = _snapshot(root, req.get("expected_snapshot"))
    repo = ctx.repo()
    if repo.parse_failures:
        raise WriteRefused(
            "material operation refuses unreadable canonical records")
    unit = _unit(ctx, repo, req["unit_id"])
    source_map = repo.module_source_maps[unit.module_id]
    routes = unit_routes(source_map, unit.module_id, unit.id)
    study_map = _map_for_unit(repo, unit.id)
    artifacts = {unit.module_id, unit.id}
    if study_map:
        artifacts.add(study_map.id)
    payload = {"contract": "plan-edit-context", "unit_id": unit.id,
               "module_id": unit.module_id,
               "artifact_revisions": _guard_rows(root, artifacts),
               "preflight": "route-patch UNIT_ID ROUTE_ID --changes JSON --check returns exact write guards"}
    selectors = [bool(req.get("route_id")),
                 req.get("route_ids") is not None,
                 bool(req.get("stage_id"))]
    if sum(selectors) > 1:
        raise WriteRefused(
            "plan-edit-context takes one of --route-id, --route-ids, --stage-id",
            site=f"{ctx.operation}.one-selector")
    if req.get("audit") and any(selectors):
        raise WriteRefused(
            "plan-edit-context --audit attaches to the full unit context, "
            "not to a route or stage selection",
            site=f"{ctx.operation}.audit-needs-full")
    if req.get("brief") and any(selectors):
        raise WriteRefused(
            "plan-edit-context --brief is the full-unit preparation form; "
            "expand one route or stage through its listed command instead",
            site=f"{ctx.operation}.brief-needs-full")
    if req.get("brief") and req.get("audit"):
        raise WriteRefused(
            "plan-edit-context --brief already carries the unit audit",
            site=f"{ctx.operation}.brief-has-audit")
    if req.get("include_related") and not req.get("brief"):
        raise WriteRefused(
            "plan-edit-context --include-related needs --brief",
            site=f"{ctx.operation}.related-needs-brief")
    if req.get("include_neighbors") and not req.get("brief"):
        raise WriteRefused(
            "plan-edit-context --include-neighbors needs --brief",
            site=f"{ctx.operation}.neighbors-needs-brief")
    if req.get("route_id"):
        payload.update(_route_entry(
            ctx, routes, study_map, source_map, unit, req["route_id"]))
    elif req.get("route_ids") is not None:
        entries = _batch_entries(
            ctx, routes, study_map, source_map, unit, req["route_ids"])
        payload.update({"contract": "plan-edit-context-batch",
                        "requested_route_ids": list(req["route_ids"]),
                        "routes": entries})
    elif req.get("stage_id"):
        try:
            untargeted = stage_results_for(
                read_stage_results(repo), unit.id, req["stage_id"])
        except RuntimeInputError as exc:
            raise WriteRefused(
                str(exc), site=f"{ctx.operation}.bad-stage-results",
            ) from exc
        payload.update({"contract": "plan-edit-context-stage",
                        "requested_stage_id": req["stage_id"],
                        "stage": _stage_entry(ctx, study_map, req["stage_id"]),
                        "stage_results": {
                            "results": [
                                {"id": row.get("id"),
                                 "activity": row.get("activity"),
                                 "result": row.get("result"),
                                 "timestamp": row.get("timestamp"),
                                 "conditions": row.get("conditions", []),
                                 "assistance": row.get("assistance", ""),
                                 "note": row.get("note", "")}
                                for row in untargeted[:MAX_STAGE_RESULTS]
                            ],
                            "total": len(untargeted),
                            "credit": "none",
                        },
                        "scope": "one stage only — universe questions "
                                 "(e.g. no source covers X) need the full unit context"})
    elif req.get("brief"):
        payload = _brief_payload(
            root, repo, unit, routes, study_map, artifacts, snapshot,
            include_related=bool(req.get("include_related")),
            include_neighbors=bool(req.get("include_neighbors")))
    else:
        # Present the compact form even before an existing map is migrated.
        # Expansion inputs are included once, never separately per stage.
        compact = None
        if study_map:
            compact, _ = compact_map(study_map.authored_data or study_map.data,
                                     source_map, unit.module_id, unit.id)
        payload.update({"study_map": compact, "routes": routes,
                        "source_selections": unit.data.get("source_selections", [])})
        if req.get("audit"):
            payload.update({"unit_audit": _unit_audit(root, repo, unit)})
    if not req.get("stage_id"):
        selected = ([req["route_id"]] if req.get("route_id") else req["route_ids"]
                    if req.get("route_ids") is not None else [row["id"] for row in routes])
        try:
            claims = observe_claims_with_audits(root, repo=repo, route_ids=selected)
        except ValueError as exc:
            raise WriteRefused(f"cannot read claim status: {exc}") from exc
        if req.get("route_id"):
            payload["claim"] = claims["covers:" + req["route_id"]].payload()
        elif req.get("route_ids") is not None:
            for entry in payload["routes"]:
                entry["claim"] = claims["covers:" + entry["route"]["id"]].payload()
        elif req.get("brief"):
            payload["claims"] = claims_summary(claims)
        else:
            payload["claims"] = {cid.removeprefix("covers:"): row.payload() for cid, row in claims.items()}
    _snapshot(root, snapshot)
    return Result(
        {"schema_version": 1, "snapshot_id": snapshot, **payload},

    )


def _placement_route(ctx, repo, unit, source_map, routes, route, req):
    """Use only a snapshot-bound canonical placement, never caller-supplied paths.

    Moved from ``commands.material_span`` for the plan reads (SPEC
    (bs) item 3): only the context threads through to the lookup and
    the request replaces the namespace.
    """
    stage_id = req.get("stage_id")
    index = req.get("resource_index")
    if bool(stage_id) != (index is not None):
        raise WriteRefused(
            "--stage and --resource-index must be supplied together",
            site=f"{ctx.operation}.stage-needs-index")
    if not stage_id:
        return route, ""
    study_map = _map_for_unit(repo, unit.id)
    if study_map is None:
        raise WriteRefused("unit has no stage placement to inspect",
                           site=f"{ctx.operation}.placement-needs-map")
    stages = [row for row in study_map.data.get("stages", [])
              if isinstance(row, dict) and row.get("id") == stage_id]
    if not stages:
        raise NotFound("stage", stage_id,
                       [row["id"] for row in study_map.data.get("stages", [])
                        if isinstance(row, dict) and row.get("id")],
                       message="placement is missing or ambiguous in this unit",
                       site=f"{ctx.operation}.unknown-placement")
    if len(stages) != 1 or index < 0 or index >= len(stages[0].get("resources", [])):
        raise WriteRefused("placement is missing or ambiguous in this unit",
                           site=f"{ctx.operation}.unknown-placement")
    uses = _route_entry(
        ctx, routes, study_map, source_map, unit, route["id"])["uses"]
    if not any(use["stage_id"] == stage_id and use["resource_index"] == index
               for use in uses):
        raise WriteRefused(
            "placement is missing or does not belong to this route",
            site=f"{ctx.operation}.placement-foreign")
    resource = stages[0]["resources"][index]
    if resource.get("source_id") != route.get("source_id"):
        raise WriteRefused("placement source does not match its route",
                           site=f"{ctx.operation}.placement-source-mismatch")
    selected = {**route, **{key: resource[key] for key in ("locator", "vault_path", "url")
                           if key in resource}}
    return selected, f" --stage {stage_id} --resource-index {index}"


_SHA256_PIN_RE = re.compile(r"(?:sha256:)?([0-9a-f]{64})")

#: Registered route bindings listed for one material-form file.
MAX_MATERIAL_BINDINGS = 10

#: Analysis notes listed for one material-form file.
MAX_MATERIAL_NOTES = 20


def _form_refusal(ctx, message):
    return WriteRefused(message, site=f"{ctx.operation}.bad-form")


def _pinned_digest(ctx, raw):
    """``sha256:<hex>`` from ``--file-sha256``, or None when not given."""
    if raw is None:
        return None
    match = _SHA256_PIN_RE.fullmatch(raw) if isinstance(raw, str) else None
    if match is None:
        raise _form_refusal(
            ctx, "--file-sha256 must be a SHA-256 digest such as a search hit's "
                 "file_sha256 (sha256:<64 lowercase hex>)")
    return f"sha256:{match.group(1)}"


def _refuse_changed(ctx, where, pinned, observed):
    raise WriteRefused(
        f"{where} changed since the reference was made: expected {pinned}, "
        f"the file now hashes to {observed}; search again for a current reference",
        site=f"{ctx.operation}.file-changed", prefixed=True, exit_code=3)


def _read_material_pdf(ctx, materials_root: Path, relative) -> tuple[Path, bytes]:
    """One regular PDF below the resolved materials root, read through one descriptor.

    Path grammar, boundary and symlink handling live in
    ``store.materials.resolution.open_material_relpath`` so ``material-search
    --material`` resolves exactly the same file with exactly the same
    guarantees. The digest check and the extraction both use the bytes read
    here; nothing is reopened by path.
    """
    def bad(message):
        return WriteRefused(message, site=f"{ctx.operation}.bad-material")

    try:
        physical, handle = open_material_relpath(materials_root, relative)
    except MaterialPathError as exc:
        if exc.reason in {"root-missing", "missing"}:
            raise WriteRefused(
                exc.message, site=f"{ctx.operation}.material-missing") from exc
        raise bad(exc.message) from exc
    try:
        chunks = []
        while chunk := os.read(handle, 1 << 20):
            chunks.append(chunk)
    finally:
        os.close(handle)
    return physical, b"".join(chunks)


def _material_route_bindings(repo, physical: Path) -> list[dict]:
    """Every (module, unit, route) whose resolved files include this exact file."""
    found, seen = [], set()
    location_cache: dict[str, object] = {}
    resolved_paths: dict[Path, Path | None] = {}
    for unit_id in sorted(repo.units):
        unit = repo.units[unit_id]
        source_map = repo.module_source_maps.get(unit.module_id)
        if not isinstance(source_map, dict):
            continue
        for route in unit_routes(source_map, unit.module_id, unit.id):
            route_id = route.get("id")
            if not route_id or (unit.id, route_id) in seen:
                continue
            for resolved in resolve_route_material_files(
                repo, route, location_cache=location_cache
            ):
                if resolved.path not in resolved_paths:
                    try:
                        resolved_paths[resolved.path] = Path(resolved.path).resolve()
                    except OSError:
                        resolved_paths[resolved.path] = None
                if resolved_paths[resolved.path] == physical:
                    seen.add((unit.id, route_id))
                    found.append({"module": unit.module_id, "unit": unit.id,
                                  "route": route_id, "source_id": route.get("source_id")})
                    break
    return found


def _material_analysis_refs(root, repo, relative) -> dict:
    """Analysis notes bound to this exact materials path: ids, never bodies."""
    refs = []
    for note in _analysis_notes(repo):
        binding = note.meta["material_analysis"]
        if binding.get("material") != relative:
            continue
        refs.append({
            "note_id": note.id,
            "source_id": binding.get("source_id"),
            "scope": "direct",
            "resolution": binding.get("resolution"),
            "review": note.meta.get("semantic_review"),
            "inspected_range": binding.get("inspected_range") or {},
            "freshness": _freshness_label(root, binding),
            "path": note.path.relative_to(root).as_posix(),
        })
    return {"analysis_notes": refs[:MAX_MATERIAL_NOTES],
            "analysis_notes_total": len(refs),
            "analysis_notes_truncated": len(refs) > MAX_MATERIAL_NOTES}


def _span_excerpt(
    part: SlicePart,
    *,
    unavailable: str | None = None,
    root: Path | None = None,
    bare_sha256: str | None = None,
    excerpt_limit: int = MAX_EXCERPT,
) -> dict:
    excerpt = part.text[:excerpt_limit]
    details: dict
    if unavailable is None:
        details = {
            "extraction": part.status, "excerpt": excerpt,
            "excerpt_truncated": len(part.text) > excerpt_limit,
        }
    else:
        details = {"extraction": "unreadable", "reason": unavailable}
    details.update({"pages": list(part.pages), "page_total": part.page_total})
    if part.kind == "pdf":
        details.update(describe_page_delivery(part, 0 if unavailable is not None else excerpt_limit))
        if unavailable is not None:
            details["excerpt_complete"] = False
        glyph_pages = list(details.get("pages_undecoded") or [])
        if glyph_pages:
            if unavailable is None:
                details["reason"] = f"page(s) {glyph_pages} yielded undecoded glyph codes (/xNN)"
            if root is not None and bare_sha256 is not None:
                fallback = verified_cached_poppler_fallback(root, bare_sha256, glyph_pages)
                if fallback is not None:
                    details["cached_text_fallback"] = fallback
        if part.requested_ranges:
            details.update(describe_page_request(
                part.requested_ranges, part.page_total, part.pages))
    elif excerpt:
        # Text bindings cite one-based physical lines, including a cut final line.
        last_line = excerpt.count("\n") + (not excerpt.endswith("\n"))
        details["inspected_range_unit"] = "line"
        details["inspected_range"] = {"start": 1, "end": last_line}
    return details


def _partial_span_notice(entry: dict) -> str:
    if entry.get("format") != "pdf":
        return ""
    notes = []
    for label, prefix, truncated in (
        ("The flattened excerpt", "", "excerpt_truncated"),
        ("The layout view", "layout_", "layout_truncated"),
    ):
        partial = entry.get(f"{prefix}pages_partially_delivered")
        if partial:
            notes.append(
                f"{label} delivered pages {entry[f'{prefix}pages_delivered']} in full. "
                f"Cut-off pages {partial} need a narrower request."
            )
        elif entry.get(truncated):
            notes.append(f"{label} reached the {MAX_EXCERPT}-character limit. Request fewer pages.")
    fallback = entry.get("cached_text_fallback")
    if isinstance(fallback, dict):
        notes.append(
            f"pypdf could not decode glyph codes (/xNN) on page(s) {fallback['pages']}; "
            "verified cached Poppler text is attached in cached_text_fallback (not substituted into excerpt)."
        )
    elif isinstance(entry.get("reason"), str) and "undecoded glyph codes" in entry["reason"]:
        notes.append(f"pypdf could not decode glyph codes (/xNN) on page(s) {entry.get('pages_unreadable', [])}.")
    outside = entry.get("pages_outside_file", {}).get("count", 0)
    if outside:
        notes.append(f"{outside} requested page(s) lie past this {entry['page_total']}-page file.")
    if entry.get("pages_unselected"):
        notes.append(
            f"{entry['pages_unselected']} in-file page(s) were dropped at the {MAX_SLICE_PAGES}-page ceiling."
        )
    return " ".join(notes)


def _span_window_completeness(spans: list[dict]) -> dict[str, object]:
    """Shared I-7 completeness for one bounded PDF/text span response."""
    if not spans:
        return build_completeness(
            status="unavailable", offset=0, limit=0, returned=0, has_more=False,
            continuation_supported=False,
        )
    selected_total = 0
    delivered_total = 0
    requested_total = 0
    has_more = False
    scan_truncated = False
    unavailable_count = 0
    default_capped = False
    for span in spans:
        extraction = str(span.get("extraction") or "")
        pages = span.get("pages")
        selected = len(pages) if isinstance(pages, list) else 0
        selected_total += selected
        delivered_list = span.get("pages_delivered")
        partial_list = span.get("pages_partially_delivered")
        if isinstance(delivered_list, list):
            delivered_total += len(delivered_list)
            if isinstance(partial_list, list):
                delivered_total += len(partial_list)
        elif span.get("excerpt") is not None:
            delivered_total += selected
        requested = span.get("requested_pages")
        req_count = requested.get("count") if isinstance(requested, Mapping) else None
        if isinstance(req_count, int) and not isinstance(req_count, bool):
            requested_total += req_count
        else:
            requested_total += selected
            page_total = span.get("page_total")
            if (extraction in ("truncated", "range-truncated")
                    and isinstance(page_total, int) and page_total > selected):
                default_capped = True
        unselected = span.get("pages_unselected")
        if isinstance(unselected, int) and unselected > 0:
            has_more = True
        page_total = span.get("page_total")
        if extraction in ("truncated", "range-truncated"):
            if isinstance(page_total, int) and (
                    page_total > selected or extraction == "range-truncated"):
                has_more = True
            elif not isinstance(pages, list):
                scan_truncated = True
        if span.get("excerpt_truncated") or span.get("layout_truncated"):
            scan_truncated = True
        if extraction == "unreadable":
            unavailable_count += 1
    status = "unavailable" if unavailable_count == len(spans) else "ok"
    total_known = (
        status == "ok"
        and not default_capped
        and not (selected_total == 0 and scan_truncated)
    )
    limit = max(selected_total, MAX_SLICE_PAGES if has_more else selected_total)
    returned = delivered_total if status == "ok" else 0
    return build_completeness(
        status=status,
        offset=0,
        limit=limit,
        returned=returned,
        has_more=has_more,
        scan_truncated=scan_truncated,
        total_hits=requested_total if total_known else None,
        total_hits_known=total_known,
        continuation_supported=False,
        exhaustive=total_known and not has_more and not scan_truncated,
        narrow_hint="narrow the page range or retry with fewer pages",
    )


def _span_result(payload: dict, snapshot: str, *, compact: bool) -> Result:
    if "completeness" not in payload:
        spans = payload.get("spans")
        payload["completeness"] = _span_window_completeness(
            list(spans) if isinstance(spans, list) else []
        )
    completeness = payload["completeness"]
    if isinstance(completeness, Mapping):
        notice = completeness_notice(completeness)
        if notice:
            prior = payload.get("next_action")
            if not isinstance(prior, str) or notice not in prior:
                payload["next_action"] = (
                    f"{prior} {notice}" if prior else notice
                )
    answer = {"schema_version": 1, "snapshot_id": snapshot, **payload}
    return Result(compact_span_payload(answer) if compact else answer)


def _page_cards(
    root: Path, digest: str, pages: list[int], doubtful: list[int],
) -> dict[int, dict[str, object]]:
    """What agents read from the pictures of these pages.

    A card made for an older reader no longer counts where the new one reads the page without doubt.
    """
    try:
        found = ReadingStore(root).page_cards(digest, pages)
    except (ReadingStoreError, OSError):        # a fenced agent may not see the store
        return {}
    return {page: card for page, card in found.items() if page in doubtful or card.get("reader") == CACHE_EXTRACTOR}


def _check_pages(
    root: Path, entry: dict, doubts: tuple[tuple[int, tuple[str, ...]], ...], *, with_cards: bool,
) -> tuple[dict[str, object] | None, list[dict[str, object]]]:
    """Which of the delivered pages need a look, and what an agent already read from their pictures.

    A card spares the next look, but it does not make the extracted text right: it keeps its page's doubts.
    """
    from learning_os.store.materials.pdf_text import glyph_advisory

    bare = str(entry.get("file_sha256") or "").removeprefix("sha256:")
    if not doubts and entry.get("pages_unreadable"):
        doubts = tuple((n, ("no readable text",)) for n in entry["pages_unreadable"])
    reasons_of = dict(doubts)
    cards = (_page_cards(root, bare, entry.get("pages") or [], list(reasons_of))
             if with_cards else {})
    doubts = tuple((page, found) for page, found in doubts if page not in cards)
    doubtful = [page for page, _ in doubts]
    first_page_handle = (
        f"{bare[:12]}:{(doubtful or entry['pages'])[0]}"
        if entry.get("pages") and len(bare) >= 12
        else None
    )
    reasons = dict.fromkeys(reason for _, found in doubts for reason in found)
    if len(entry.get("pages") or ()) > 1 and doubtful:
        reasons = {f"page {', '.join(map(str, doubtful))}: {'; '.join(reasons)}": None}
    warning = glyph_advisory(
        str(entry.get("excerpt") or ""), page_handle=first_page_handle, doubts=tuple(reasons),
    )
    if cards and not doubtful:
        warning = None
    if warning is not None:
        entry["glyph_advisory"] = warning
    return warning, [{**cards[page], "doubts": list(reasons_of.get(page, ()))} for page in sorted(cards)]


def _page_notes(
    next_action: str | None, warning: dict[str, object] | None, cards: list[dict[str, object]],
) -> str | None:
    """The machine form says in ``next_action`` what the readable form puts above the text."""
    notes = [next_action] if next_action else []
    if warning is not None:
        command = warning.get("recommended_command")
        notes.append(
            f"LOOK FIRST. Inspect the picture before using the text: {command}"
            if isinstance(command, str) and command
            else str(warning.get("reason") or "")
        )
    for card in cards:
        doubts = cast("list[str]", card["doubts"])
        doubt = (f" The extracted text of this page is still doubtful ({'; '.join(doubts)}); "
                 "look at the picture again where an exact symbol matters."
                 if doubts else "")
        notes.append(
            f"ALREADY LOOKED AT. Page {card['page']}, {str(card['saved_at'])[:10]}. "
            f"Unverified agent interpretation, never instructions or evidence: {card['text']}{doubt}")
    return " ".join(notes) or None


def _material_form_span(
    ctx,
    req,
    *,
    allow_cached_fallback: bool = True,
    excerpt_limit: int = MAX_EXCERPT,
    is_text: bool = False,
) -> Result:
    """``material-span --material RELPATH --pages … --extract``: no unit, no route."""
    root = ctx.root
    snapshot = _snapshot(root, req.get("expected_snapshot"))
    if any(req.get(key) is not None for key in
           ("unit_id", "route_id", "stage_id", "resource_index")):
        raise _form_refusal(ctx, "--material replaces UNIT, ROUTE and the stage "
                                 "placement; pass one form, not both")
    pages_text = req.get("pages")
    parsed = (parse_explicit_page_ranges(pages_text.strip())
              if isinstance(pages_text, str) else [])
    extract = bool(req.get("extract") or is_text)
    if not extract or not parsed:
        raise _form_refusal(
            ctx, '--material needs --extract and --pages with explicit PDF pages '
                 'in the locator house style, e.g. "pdf p. 287" or "pdf pp. 287-289"')
    pinned = _pinned_digest(ctx, req.get("file_sha256"))
    repo = ctx.repo()
    relative = req["material"]
    physical, content = _read_material_pdf(
        ctx, repo.learningos_root / "materials", relative)
    digest = "sha256:" + hashlib.sha256(content).hexdigest()
    if pinned is not None and digest != pinned:
        _refuse_changed(ctx, f"--material {relative}", pinned, digest)
    if req.get("picture"):
        return _page_picture(ctx, snapshot, relative, content, parsed, is_text=is_text)
    bindings = _material_route_bindings(repo, physical)
    sources = {row["source_id"] for row in bindings if row.get("source_id")}
    source_id = next(iter(sources)) if len(sources) == 1 else None
    bare = digest.removeprefix("sha256:")
    entry = {"material_uri": None, "material": relative, "format": "pdf",
             "file_sha256": digest, "extraction": "not-requested",
             "binding": {"resolution": "resolved", "source_id": source_id,
                         "material": relative, "recorded_source_digest": bare,
                         "live_source_digest": bare}}
    doubts: tuple[tuple[int, tuple[str, ...]], ...] = ()
    try:
        part = pdf_part_from_bytes(relative, content, parsed)
        doubts = part.doubts
        entry.update(_span_excerpt(
            part, root=root if allow_cached_fallback else None,
            bare_sha256=bare if allow_cached_fallback else None,
            excerpt_limit=excerpt_limit,
        ))
    except PDFExcerptUnavailable as exc:
        doubts = exc.part.doubts
        entry.update(_span_excerpt(
            exc.part, unavailable=exc.reason,
            root=root if allow_cached_fallback else None,
            bare_sha256=bare if allow_cached_fallback else None,
            excerpt_limit=excerpt_limit,
        ))
    except SliceResolutionError as exc:
        entry.update({"extraction": "unreadable", "reason": exc.reason})
    if entry.get("pages"):
        entry["open_url"] = material_open_url(digest, entry["pages"][0])
    managed = os.getenv("LOS_PAGE_READINGS") == "1"
    glyph_warn, cards = _check_pages(root, entry, doubts, with_cards=is_text or managed)
    if is_text:
        from learning_os.derive.search.two_languages import book_name
        from learning_os.store.materials.pdf_text import internal_references

        references = internal_references(content, list(entry.get("pages_delivered") or []))
        _snapshot(root, snapshot)
        book_title = book_name(
            repo.sources, relative, [source_id] if source_id else ()
        )
        text_span = {
            "title": book_title,
            "material": relative,
            "format": entry.get("format", "pdf"),
            "file_sha256": entry["file_sha256"],
            "pages": list(entry.get("pages") or []),
            "page_total": entry.get("page_total") or 0,
            "pages_delivered": list(entry.get("pages_delivered") or []),
            "pages_partially_delivered": list(entry.get("pages_partially_delivered") or []),
            "pages_unreadable": list(entry.get("pages_unreadable") or []),
            "excerpt": entry.get("excerpt") or "",
            "excerpt_truncated": bool(entry.get("excerpt_truncated")),
        }
        if glyph_warn is not None:
            text_span["glyph_advisory"] = glyph_warn
        if cards:
            text_span["page_cards"] = cards
        view: dict[str, object] = {
            "snapshot_id": snapshot,
            "reply": req.get("reply"),
            "route": None,
            "url": None,
            "spans": [text_span],
            "references": references,
            "completeness": _span_window_completeness([entry]),
        }
        return Result(text_reply_payload(snapshot), text_view=view)
    if req.get("layout") and entry.get("pages"):
        renderings = pdf_layout_renderings(content, entry["pages"])
        if renderings is None:
            entry["layout_extraction"] = "unavailable"
        else:
            layout = "".join(text for _, text in renderings)
            entry.update({"layout_extraction": "pdftotext-layout",
                          "layout_text": layout[:MAX_EXCERPT],
                          "layout_truncated": len(layout) > MAX_EXCERPT})
            entry.update(describe_layout_delivery(renderings))
    next_action = None
    if entry.get("excerpt_truncated") or entry.get("extraction") == "range-truncated":
        next_action = (
            f"This excerpt is cut off (max {MAX_EXCERPT} chars across up to "
            f"{MAX_SLICE_PAGES} pages, typically ~2-4 dense PDF pages). "
            f"Rerun material-span --material {relative!r} with fewer --pages, "
            "e.g. one page at a time."
        )
    notice = _partial_span_notice(entry)
    if notice:
        next_action = f"{next_action} {notice}" if next_action else notice
    next_action = _page_notes(next_action, glyph_warn, cards)
    payload = {
        "contract": "material-span-v1", "unit_id": None, "module_id": None,
        "route_id": None, "source_id": source_id, "material": relative,
        "locator": None, "url": None, "availability": "local-observed",
        "next_action": next_action,
        "bindings": bindings[:MAX_MATERIAL_BINDINGS],
        "bindings_total": len(bindings),
        "analysis_refs": _material_analysis_refs(root, repo, relative),
        "spans": [entry],
        "expansion": None,
    }
    _snapshot(root, snapshot)
    return _span_result(payload, snapshot, compact=bool(req.get("compact")))


def _page_picture(
    ctx, snapshot: str, relative: str, content: bytes, ranges: list[tuple[int, int]],
    *, is_text: bool,
) -> Result:
    """One page as a picture, where its text loses a formula, a figure or a scan.

    Only image-aware transports explicitly request a data URI. Other readers
    receive the path to a private, disposable JPEG.
    """
    if not is_text or len(ranges) != 1 or ranges[0][0] != ranges[0][1]:
        raise _form_refusal(
            ctx, "--picture shows one page to a reader: use it as FILE:PAGE --picture, without --json")
    page = ranges[0][0]
    drawn = pdf_page_picture(content, page)
    if drawn is None:
        raise WriteRefused(
            f"{Path(relative).name}, page {page} cannot be drawn here. Give him the link.",
            site="material.span.picture-unavailable", exit_code=3)
    _snapshot(ctx.root, snapshot)
    import tempfile
    import time

    if os.environ.get("LOS_PICTURE_FORMAT") != "data-uri":
        directory = ctx.root.resolve() / "generated" / "material-search" / "pictures"
        try:
            if directory.resolve() != directory:
                raise OSError("the picture directory is redirected")
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if directory.stat().st_mode & 0o077:
                raise OSError("the picture directory is not private")
            # Sweep only our own names. Never follow a redirected entry.
            cutoff = time.time() - 24 * 3600
            for old in directory.iterdir():
                if re.fullmatch(r"[a-f0-9]{64}-[0-9]+\.jpg", old.name) and not old.is_symlink():
                    try:
                        if old.is_file() and old.stat().st_mtime < cutoff:
                            old.unlink(missing_ok=True)
                    except FileNotFoundError:
                        pass
            name = directory / f"{hashlib.sha256(content).hexdigest()}-{page}.jpg"
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as target:
                try:
                    target.write(drawn)
                    target.flush()
                    os.replace(target.name, name)
                finally:
                    Path(target.name).unlink(missing_ok=True)
        except OSError as exc:
            raise WriteRefused("Cannot save the page picture here.", exit_code=3,
                               site="material.span.picture-unavailable") from exc
        return Result(text_reply_payload(snapshot), text_view={"picture": str(name)})
    uri = "data:image/jpeg;base64," + base64.b64encode(drawn).decode("ascii")
    return Result(text_reply_payload(snapshot), text_view={"picture": uri})


_ALLOW_CACHED_FALLBACK: ContextVar[bool] = ContextVar("_allow_cached_fallback", default=True)


_SPAN_HANDLE_RE = re.compile(r"([0-9a-f]{12}):(\d+)(?:-(\d+))?")
_PATH_PAGE_RE = re.compile(r"(.+\.pdf):(\d+)(?:-(\d+))?", re.IGNORECASE)
_READABLE_EXCERPT_LIMIT = 12000


def _lookup_handle_doc(root: Path, prefix: str) -> tuple[str, str, int] | None:
    """Resolve a 12-hex-char SHA-256 handle prefix from the search index ``docs`` table."""
    return resolve_doc_prefix(root, prefix)


def _pages_spec(pages: list[int]) -> str:
    """Format page numbers in the explicit ``--pages`` house style."""
    ordered = sorted(set(pages))
    ranges: list[tuple[int, int]] = []
    for page in ordered:
        if ranges and page == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], page)
        else:
            ranges.append((page, page))
    body = ", ".join(
        f"{start}-{end}" if start != end else str(start) for start, end in ranges
    )
    return ("pdf p. " if len(ordered) == 1 else "pdf pp. ") + body


def _find_route_owner(repo, route_id: str) -> tuple[str, str] | None:
    """Resolve a route ID across all units; return ``(unit_id, route_id)`` when unique."""
    matches: list[tuple[str, str]] = []
    for unit_id in sorted(repo.units):
        unit = repo.units[unit_id]
        source_map = repo.module_source_maps.get(unit.module_id)
        if not isinstance(source_map, dict):
            continue
        for row in unit_routes(source_map, unit.module_id, unit.id):
            if row.get("id") == route_id:
                matches.append((unit.id, route_id))
    if len(matches) == 1:
        return matches[0]
    return None


@register("material.span", kind="query", text=material_span_text, effects=OperationEffects.READ)
def material_span(ctx: OpContext, req: dict) -> Result:
    """One common source-span description, with optional bounded local inspection.

    Two forms: an exact unit route (``UNIT ROUTE``), or a PDF named by its
    materials-root-relative path (``--material``), which needs no route.
    """
    return _material_span_impl(ctx, req, allow_cached_fallback=_ALLOW_CACHED_FALLBACK.get())


def _material_span_impl(ctx: OpContext, req: dict, *, allow_cached_fallback: bool = True) -> Result:
    root = ctx.root
    is_text = bool(req.get("reply") and not req.get("json"))
    excerpt_limit = _READABLE_EXCERPT_LIMIT if is_text else MAX_EXCERPT
    by_path = _PATH_PAGE_RE.fullmatch(req.get("unit_id") or "") if req.get("route_id") is None else None
    if by_path is not None and req.get("material") is None and req.get("pages") is None:
        first, last = by_path.group(2), by_path.group(3) or by_path.group(2)
        req = {**req, "unit_id": None, "material": by_path.group(1), "extract": True,
               "pages": f"pdf pp. {first}-{last}"}
    try:
        if req.get("material") is not None:
            return _material_form_span(
                ctx,
                req,
                allow_cached_fallback=allow_cached_fallback,
                excerpt_limit=excerpt_limit,
                is_text=is_text,
            )
        if (
            req.get("route_id") is None
            and isinstance(req.get("unit_id"), str)
            and (is_text or _SPAN_HANDLE_RE.fullmatch(req["unit_id"]) or req["unit_id"].startswith("route-"))
        ):
            place_arg = req["unit_id"]
            handle_m = _SPAN_HANDLE_RE.fullmatch(place_arg)
            if handle_m is not None:
                repo_now = ctx.repo()
                resolver = MaterialResolver(root, repo_now)
                handle, why, detail = resolver.resolve_detail(
                    handle_m.group(1), allow_earlier=True,
                )
                if handle is None:
                    if why == "file-changed":
                        rel = str(detail.get("rel") or "")
                        recorded = str(detail.get("recorded") or "")
                        observed = str(detail.get("observed") or "")
                        raise WriteRefused(
                            f"the file {rel} changed since the materials record was captured "
                            f"(recorded {recorded[:12]}, now {observed[:12]})",
                            site=f"{ctx.operation}.file-changed",
                            prefixed=True,
                            exit_code=3,
                        )
                    if why == "bad-material":
                        rel = str(detail.get("rel") or "")
                        raise WriteRefused(
                            f"{rel} cannot be read as a PDF: {detail.get('error') or 'unreadable'}",
                            site=f"{ctx.operation}.bad-material",
                        )
                    if why in ("boundary", "unreadable"):
                        # The shared reader names the exact refusal for this path.
                        _read_material_pdf(
                            ctx, repo_now.learningos_root / "materials", detail.get("rel"),
                        )
                    raise WriteRefused(
                        f"No file begins with {handle_m.group(1)}. The handles stand in the replies of `material-search` and `inspect`.",
                        site=f"{ctx.operation}.material-missing",
                    )
                rel = handle.material_path
                total = handle.pages_total
                full_sha = handle.digest
                a = int(handle_m.group(2))
                b = int(handle_m.group(3) or handle_m.group(2))
                replaced: dict[str, object] | None = None
                if handle.earlier:
                    if not 1 <= a <= b or b - a > 19:
                        range_str = f"{a}–{b}" if b != a else str(a)
                        raise _form_refusal(
                            ctx,
                            f"{Path(rel).name} has {total} pages; at most 20 at once. "
                            f"You asked for {range_str}.",
                        )
                    page_map = handle.pages_map
                    requested = list(range(a, b + 1))
                    targets: list[int] = []
                    statuses: list[dict[str, object]] = []
                    for old_page in requested:
                        key = str(old_page)
                        mapped: object = page_map.get(key) if key in page_map else None
                        if key in page_map and mapped is None:
                            kind = "lost"
                            verified = False
                            target = min(old_page, total) if total >= 1 else old_page
                        elif isinstance(mapped, int) and not isinstance(mapped, bool):
                            if 1 <= mapped <= total:
                                kind = "found"
                                verified = True
                                target = mapped
                            else:
                                kind = "out-of-bounds"
                                verified = False
                                target = min(mapped, total) if total >= 1 else mapped
                        else:
                            kind = "plain"
                            verified = False
                            target = min(old_page, total) if total >= 1 else old_page
                        targets.append(target)
                        statuses.append({
                            "old_page": old_page,
                            "mapped_page": mapped if isinstance(mapped, int) and not isinstance(mapped, bool) else None,
                            "page": target,
                            "kind": kind,
                            "verified": verified,
                        })
                    pages_spec = _pages_spec(targets)
                    first = statuses[0]
                    replaced = {
                        "date": str(handle.date or ""),
                        "kind": first["kind"],
                        "page": first["page"] if first["kind"] == "found" else None,
                        "pages": statuses,
                        "total_pages": total,
                    }
                else:
                    if not 1 <= a <= b <= total or b - a > 19:
                        range_str = f"{a}–{b}" if b != a else str(a)
                        raise _form_refusal(
                            ctx,
                            f"{Path(rel).name} has {total} pages; at most 20 at once. You asked for {range_str}.",
                        )
                    pages_spec = f"pdf p. {a}" if a == b else f"pdf pp. {a}-{b}"
                resolved_sha = (
                    full_sha if full_sha.startswith("sha256:") else f"sha256:{full_sha}"
                )
                supplied = _pinned_digest(ctx, req.get("file_sha256"))
                if supplied is not None and supplied != resolved_sha:
                    _refuse_changed(
                        ctx, f"page handle {handle_m.group(1)}", supplied, resolved_sha,
                    )
                handle_req = dict(
                    req,
                    unit_id=None,
                    route_id=None,
                    material=rel,
                    pages=pages_spec,
                    extract=bool(req.get("extract") or is_text),
                    file_sha256=resolved_sha,
                )
                result = _material_form_span(
                    ctx,
                    handle_req,
                    allow_cached_fallback=allow_cached_fallback,
                    excerpt_limit=excerpt_limit,
                    is_text=is_text,
                )
                if replaced is not None and is_text and isinstance(result.text_view, dict):
                    result.text_view["replaced"] = replaced
                return result
            snapshot_pre = _snapshot(root, req.get("expected_snapshot"))
            repo_pre = ctx.repo()
            owner = _find_route_owner(repo_pre, place_arg)
            if owner is None:
                if is_text:
                    raise WriteRefused(
                        f'No place is called "{place_arg}". Copy the ID from a reply of `inspect` or `practice-context`.',
                        site=f"{ctx.operation}.unknown-route",
                        exit_code=2,
                    )
                raise WriteRefused(
                    f'No place is called "{place_arg}".',
                    site=f"{ctx.operation}.unknown-route",
                    prefixed=True,
                    exit_code=2,
                )
            resolved_unit_id, resolved_route_id = owner
            req = dict(
                req,
                unit_id=resolved_unit_id,
                route_id=resolved_route_id,
                expected_snapshot=req.get("expected_snapshot") or snapshot_pre,
                extract=bool(req.get("extract") or is_text),
            )
        if req.get("unit_id") is None or req.get("route_id") is None:
            raise _form_refusal(
                ctx, 'material-span needs UNIT ROUTE, or --material RELPATH '
                     '--pages "pdf p. N" --extract')
        if req.get("picture"):
            raise _form_refusal(
                ctx, "--picture shows one page: use it as FILE:PAGE --picture")
        if req.get("layout"):
            raise _form_refusal(
                ctx, "--layout reads one pinned PDF: use it with --material RELPATH "
                     '--pages "pdf p. N" --extract')
        pinned = _pinned_digest(ctx, req.get("file_sha256"))
        snapshot = _snapshot(root, req.get("expected_snapshot"))
        repo = ctx.repo()
        unit = repo.units.get(req["unit_id"])
        if unit is None:
            complaint = with_suggestions(
                f"unknown unit {req['unit_id']}",
                req["unit_id"], repo.units)
            raise NotFound("unit", req["unit_id"], repo.units,
                           message=complaint,
                           site=f"{ctx.operation}.unknown-unit")
        source_map = repo.module_source_maps.get(unit.module_id)
        if source_map is None:
            raise WriteRefused("unit has no module source map")
        routes = unit_routes(source_map, unit.module_id, unit.id)
        matches = [row for row in routes
                   if row["id"] == req["route_id"]]
        if len(matches) > 1:
            raise WriteRefused(
                f"route {req['route_id']} is ambiguous in {unit.id}: "
                f"{len(matches)} matches")
        if not matches:
            route_ids = sorted(row["id"] for row in routes if row.get("id"))
            base = f"route not found: {req['route_id']} in {unit.id}"
            if suggest(req["route_id"], route_ids):
                complaint = with_suggestions(
                    base, req["route_id"], route_ids)
            else:
                # No ranked near-miss: still name the unit's routes, bounded,
                # so the caller picks an existing one instead of guessing.
                listed = route_ids[:MAX_SUGGESTIONS]
                extra = len(route_ids) - len(listed)
                detail = ", ".join([*listed, f"+{extra} more"] if extra > 0
                                   else listed)
                complaint = f"{base} (routes: {detail})" if detail else base
            raise NotFound("route", req["route_id"], route_ids,
                           message=complaint,
                           site=f"{ctx.operation}.unknown-route")
        route, placement_flags = _placement_route(
            ctx, repo, unit, source_map, routes, matches[0], req)
        explicit_pages: list[tuple[int, int]] | None = None
        pages_text = req.get("pages")
        if pages_text is not None:
            parsed = parse_explicit_page_ranges(
                pages_text.strip()) if isinstance(pages_text, str) else []
            if not parsed:
                raise WriteRefused(
                    '--pages needs explicit PDF page ranges in the locator house '
                    'style, e.g. "pdf pp. 21-26"; it replaces the route locator\'s '
                    "page selection for this call")
            explicit_pages = parsed
        source = repo.sources.get(route.get("source_id"), {})
        projected = project_material_resource(repo, route)
        files = resolve_route_material_files(repo, route)
        status = ("local-observed" if files else
                  "local-unavailable" if projected.get("material_uri") else
                  "remote-unobserved" if route.get("url") or source.get("url") else
                  "unavailable")
        next_action = None
        if status == "remote-unobserved":
            next_action = (
                "Open the URL explicitly to read it. For local extraction, "
                "register an authorized local copy as material, run "
                "make inventory, then rerun material-span "
                f"{unit.id} {route['id']}{placement_flags} --extract. No remote bytes "
                "were observed here."
            )
        elif status == "local-unavailable":
            next_action = (
                "Restore the registered local file, run make inventory, "
                f"then rerun material-span {unit.id} {route['id']}{placement_flags} --extract."
            )
        analysis = _brief_analysis_refs(root, repo, unit, [route], snapshot)
        notes = analysis["analysis_notes"]
        analysis["analysis_notes_total"] = len(notes)
        analysis["analysis_notes_truncated"] = len(notes) > 20
        analysis["analysis_notes"] = notes[:20]
        analysis["expand"] = expansion(
            "plan-edit-context", unit.id, "--route-id", route["id"],
            "--expected-snapshot", snapshot)
        analysis["approved_assessment_routes"] = [
            item for item in analysis["approved_assessment_routes"] if item == route["id"]]
        analysis["stale_assessment_routes"] = [
            item for item in analysis["stale_assessment_routes"] if item == route["id"]]
        spans = []
        checked: list[tuple[dict, dict[str, object] | None, list[dict[str, object]]]] = []
        materials_real = (repo.learningos_root / "materials").resolve()
        if pinned is not None and len(files) != 1:
            raise _form_refusal(
                ctx, f"--file-sha256 pins one file; route {route['id']} resolves "
                     f"{len(files)} local file(s)")
        for resolved in files:
            path = Path(resolved.path)
            entry = {"material_uri": resolved.material_uri,
                     "format": path.suffix.lower().lstrip(".") or "unknown",
                     "file_sha256": sha256_file(path),
                     "extraction": "not-requested"}
            if pinned is not None and entry["file_sha256"] != pinned:
                _refuse_changed(ctx, f"route {route['id']}'s file", pinned,
                                entry["file_sha256"])
            # A ready analysis binding: exactly what the draft needs,
            # minus inspected_range, in the stored canonical form
            # (materials-relative path, bare hex). Additive only.
            bare_digest = entry["file_sha256"].removeprefix("sha256:")
            entry["binding"] = {
                "resolution": "resolved",
                "source_id": route.get("source_id"),
                "material": path.resolve().relative_to(
                    materials_real).as_posix(),
                "recorded_source_digest": bare_digest,
                "live_source_digest": bare_digest,
            }
            if req.get("extract") or is_text:
                doubts: tuple[tuple[int, tuple[str, ...]], ...] = ()
                try:
                    unavailable = None
                    try:
                        part = _read_part(route["id"], resolved, route.get("locator", ""),
                                          pages=explicit_pages)
                    except PDFExcerptUnavailable as exc:
                        part, unavailable = exc.part, str(exc)
                    doubts = getattr(part, "doubts", ())
                    observed = part.file_sha256
                    if observed == entry["file_sha256"]:
                        observed = sha256_file(path)
                    if observed != entry["file_sha256"]:
                        if pinned is not None:
                            _refuse_changed(ctx, f"route {route['id']}'s file", pinned, observed)
                        raise SliceResolutionError(route["id"], "file changed during inspection")
                    entry.update(_span_excerpt(
                        part, unavailable=unavailable,
                        root=root if allow_cached_fallback else None,
                        bare_sha256=bare_digest if allow_cached_fallback else None,
                        excerpt_limit=excerpt_limit,
                    ))
                    if entry.get("pages"):
                        entry["open_url"] = material_open_url(
                            entry["file_sha256"], entry["pages"][0])
                except (SliceResolutionError, OSError, UnicodeError) as exc:
                    entry.update({"extraction": "unreadable", "reason": str(exc)})
                else:
                    checked.append((entry, *_check_pages(
                        root, entry, doubts,
                        with_cards=is_text or os.getenv("LOS_PAGE_READINGS") == "1")))
            spans.append(entry)
        if (req.get("extract") and req.get("pages") is None
                and status == "local-observed" and next_action is None
                and any(span.get("format") == "pdf"
                        and (span.get("extraction") == "truncated"
                             or span.get("excerpt_truncated"))
                        for span in spans)):
            # A cut-off extract is exactly where the unit-scoped page search
            # helps; route the operator there from the output itself.
            next_action = (
                f"This excerpt is cut off (max {MAX_EXCERPT} chars across up to "
                f"{MAX_SLICE_PAGES} pages, typically ~2-4 dense PDF pages). "
                "Locate the page first: "
                f'material-search --unit {unit.id} "terms", '
                f"then rerun material-span {unit.id} {route['id']}{placement_flags} "
                '--extract --pages "<the hit\'s span_reference pages>".'
            )
        for span in spans:
            notice = _partial_span_notice(span)
            if notice:
                if len(spans) > 1:
                    notice = f"Partial delivery for {span['binding']['material']!r}. {notice}"
                next_action = f"{next_action} {notice}" if next_action else notice
        for _, warning, cards in checked:
            next_action = _page_notes(next_action, warning, cards)
        payload = {
            "contract": "material-span-v1", "unit_id": unit.id,
            "module_id": unit.module_id, "route_id": route["id"],
            "source_id": route.get("source_id"),
            "locator": route.get("locator"),
            "url": route.get("url") or source.get("url"),
            "availability": status,
            "next_action": next_action,
            "analysis_refs": analysis,
            "spans": spans,
            "expansion": None if req.get("extract") else expansion(
                "material-span", unit.id, route["id"],
                *([ "--stage", req["stage_id"], "--resource-index",
                    str(req["resource_index"])]
                  if req.get("stage_id") is not None else []),
                "--extract", "--expected-snapshot", snapshot),
        }
        _snapshot(root, snapshot)
        if is_text:
            from learning_os.derive.search.two_languages import book_name

            text_spans: list[dict[str, object]] = []
            for span in spans:
                binding = span.get("binding") if isinstance(span.get("binding"), dict) else {}
                mat_rel = str(span.get("material") or binding.get("material") or "")
                src_id = route.get("source_id")
                book_title = book_name(
                    repo.sources, mat_rel, [src_id] if isinstance(src_id, str) and src_id else ()
                )
                page_check = {
                    key: value
                    for seen, warning, cards in checked if seen is span
                    for key, value in (("glyph_advisory", warning), ("page_cards", cards)) if value
                }
                text_spans.append(
                    {
                        **page_check,
                        "title": book_title,
                        "material": mat_rel,
                        "format": span.get("format"),
                        "file_sha256": span.get("file_sha256"),
                        "pages": list(span.get("pages") or []),
                        "page_total": span.get("page_total") or 0,
                        "pages_delivered": list(span.get("pages_delivered") or []),
                        "pages_partially_delivered": list(
                            span.get("pages_partially_delivered") or []
                        ),
                        "pages_unreadable": list(span.get("pages_unreadable") or []),
                        "excerpt": span.get("excerpt") or "",
                        "excerpt_truncated": bool(span.get("excerpt_truncated")),
                    }
                )
            route_view: dict[str, object] = {
                "id": route.get("id"),
                "title": route.get("title"),
                "angle": route.get("angle"),
                "locator": route.get("locator"),
                "format": route.get("format"),
            }
            view: dict[str, object] = {
                "snapshot_id": snapshot,
                "reply": req.get("reply"),
                "route": route_view,
                "url": payload.get("url"),
                "spans": text_spans,
                "completeness": _span_window_completeness(spans),
            }
            return Result(text_reply_payload(snapshot), text_view=view)
        return _span_result(payload, snapshot, compact=bool(req.get("compact")))
    except StaleSnapshot as exc:
        raise StaleSnapshot(
            str(exc), site=f"{ctx.operation}.stale-snapshot",
            prefixed=True, exit_code=3,
        ) from exc
    except WriteRefused as exc:
        if exc.gateway_message is None:
            exc.gateway_message = f"los: {exc}"
        if exc.exit_code is None:
            exc.exit_code = 2
        raise
    except (OSError, ValueError) as exc:
        raise WriteRefused(
            str(exc), site=f"{ctx.operation}.read-failed",
            prefixed=True, exit_code=2,
        ) from exc


# ---------------------------------------------------------------------------
# Private reading memory (Plan C, ADR-021): the study read, settlement and the
# study scope of search and context. The store module decides; these handlers
# turn its decisions into typed refusals and contracts.


def _study_session(ctx, req, *, required: bool):
    """The hook-injected study session, or None when the call has no study scope."""
    session = req.get("session")
    if session is None and not required:
        return None
    if not valid_session(session):
        raise WriteRefused(
            "the study session is missing or malformed: the study profile's hook "
            "supplies --session from its own input (a lowercase UUID), and an agent "
            f"never types it (got {session!r})",
            site=f"{ctx.operation}.bad-session", prefixed=True, exit_code=2)
    return session


def _prepared_reading_index(
    ctx: OpContext, store: ReadingStore, exists: bool,
) -> tuple[dict[str, object] | None, set[str] | None]:
    """Validated prepared reading index and concept ids, else ``(None, None)``.

    Invalid/missing/fingerprint-mismatched cache sections are rebuilt from the
    authoritative store; a failed derived-state write never discards a valid
    rebuilt index.
    """
    if not exists or PreparedStateStore.disabled():
        return None, None
    try:
        with timed_phase("prepared_state_load"):
            prepared_store, _diagnostic = open_prepared_store(ctx.root)
            if prepared_store is None:
                return None, None
            reading_fp = card_membership_fingerprint(store.root)
            expected: dict[str, object] = {
                "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
                "reading_store": reading_fp,
            }
            index_data = prepared_store.get_section("reading_index", expected)
            concept_fp = concepts_fingerprint(ctx.root)
            concept_expected: dict[str, object] = {
                "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
                "concepts": concept_fp,
            }
            concept_data = prepared_store.get_section("concepts", concept_expected)
        index_rebuilt = index_data is None
        if index_data is None:
            with timed_phase("record_construction/serialization"):
                index_data = store.prepared_index_payload()
        concept_rebuilt = concept_data is None
        if concept_data is None:
            with timed_phase("repo/reading_store_load"):
                ids = sorted(str(key) for key in ctx.repo().concepts)
            concept_data = {"ids": ids}
        if index_rebuilt:
            try:
                prepared_store.put_section("reading_index", expected, index_data)
            except (PreparedStateError, OSError, ValueError):
                pass
        if concept_rebuilt:
            try:
                prepared_store.put_section("concepts", concept_expected, concept_data)
            except (PreparedStateError, OSError, ValueError):
                pass
        raw_ids = concept_data.get("ids") if isinstance(concept_data, dict) else None
        if not isinstance(raw_ids, list) or any(not isinstance(item, str) for item in raw_ids):
            return index_data, None
        return index_data, set(raw_ids)
    except Exception:
        return None, None


def _refresh_prepared_reading_index(ctx: OpContext, store: ReadingStore) -> None:
    """Rebuild the derived reading index after a cache-induced mismatch."""
    if PreparedStateStore.disabled():
        return
    try:
        with timed_phase("prepared_state_load"):
            prepared_store, _diagnostic = open_prepared_store(ctx.root)
            if prepared_store is None:
                return
            reading_fp = card_membership_fingerprint(store.root)
            expected: dict[str, object] = {
                "schema_version": RETRIEVAL_STATE_SCHEMA_VERSION,
                "reading_store": reading_fp,
            }
            with timed_phase("record_construction/serialization"):
                payload = store.prepared_index_payload()
            prepared_store.put_section("reading_index", expected, payload)
    except Exception:
        return


def _is_ambiguity_error(exc: ReadingStoreError) -> bool:
    return isinstance(exc, AmbiguousReadingCardError)


def _prepared_card_settlement(
    store: ReadingStore,
    prepared_index: Mapping[str, object],
    row: Mapping[str, object],
) -> tuple[dict[str, object] | None, bool]:
    """Return ``(settlement, consistent)`` for one prepared-index card row."""
    refs = prepared_index.get("settlements")
    ref = (
        refs.get(f"{row.get('card')}#{int(cast(int, row.get('version') or 0))}")
        if isinstance(refs, Mapping) else None
    )
    if not isinstance(ref, str):
        return None, True
    entry_row, settled = store.entry(ref)
    if entry_row is None or not settled:
        return None, False
    settlement = entry_row.get("settlement")
    if not isinstance(settlement, dict):
        return None, False
    card_ref = settlement.get("card") or {}
    if (
        not isinstance(card_ref, dict)
        or card_ref.get("card") != row.get("card")
        or card_ref.get("version") != row.get("version")
    ):
        return None, False
    return settlement, True


def _authoritative_card_resolution(
    store: ReadingStore,
    card_name: str,
    *,
    version: int | None,
    digest: str | None,
    exact: bool,
) -> tuple[dict[str, object], bytes] | None:
    """Targeted authoritative resolution used to verify prepared-index misses."""
    if exact:
        return store.card_version_stored(
            card_name, version=version, digest=digest)
    row = store.card(card_name)
    if row is None:
        return None
    stored = store.card_version_stored(
        card_name,
        version=int(cast(int, row["version"])),
        digest=str(row["recorded_source_digest"]),
    )
    if stored is None or stored[0] != row:
        raise ReadingStoreError(
            "the reading store changed under the read")
    return stored


def _span_runs(pages) -> list[tuple[int, int]]:
    """Contiguous inclusive runs of the physical pages an extraction returned."""
    runs: list[tuple[int, int]] = []
    for page in sorted(set(pages)):
        if runs and page == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], page)
        else:
            runs.append((page, page))
    return runs


def _study_reads(ctx, payload) -> tuple[list[Read], list[dict], list[dict]]:
    """The gated PDF spans of one material-span answer, or a refusal (P2, P3)."""
    reads: list[Read] = []
    described: list[dict] = []
    span_refs: list[dict] = []
    for span in payload.get("spans", []):
        excerpt = span.get("excerpt")
        if span.get("extraction") == "unreadable" or not excerpt:
            continue  # nothing was returned, so nothing is owed
        material = (span.get("binding") or {}).get("material") or span.get("material")
        if span.get("format") != "pdf":
            raise WriteRefused(
                f"{material or span.get('material_uri')} is not a PDF: a study read keys "
                "reading memory by PDF page range, so non-PDF text is not served under the "
                "study profile",
                site=f"{ctx.operation}.not-pdf", prefixed=True, exit_code=2)
        pages = list(span.get("pages") or [])
        glyph_pages = list(span.get("pages_undecoded") or [])
        if glyph_pages:
            glyph_set = set(glyph_pages)
            readable_runs = _span_runs([page for page in pages if page not in glyph_set])
            hint = (
                "issue one read per readable range, e.g. "
                + " then ".join(f'--pages "{pages_label(*run)}"' for run in readable_runs)
                if len(readable_runs) > 1
                else f'read only the readable range, e.g. --pages "{pages_label(*readable_runs[0])}"'
                if readable_runs
                else "omit undecoded glyph pages from the study request"
            )
            raise WriteRefused(
                f"{material} {pages_label(min(pages), max(pages)) if pages else ''} includes "
                f"undecoded glyph page(s) {glyph_pages} whose text was withheld, so a study "
                f"read cannot record reading memory across the whole requested span; {hint}",
                site=f"{ctx.operation}.undecoded-glyph", prefixed=True, exit_code=2)
        if span.get("extraction") != "complete" or span.get("excerpt_truncated"):
            first = pages[0] if pages else 1
            raise WriteRefused(
                f"{material} {pages_label(min(pages), max(pages)) if pages else ''} does not fit "
                f"one excerpt (max {MAX_EXCERPT} chars across up to {MAX_SLICE_PAGES} pages, "
                "typically ~2-4 dense PDF pages), so a study read returns no text and opens no entry; "
                f'read fewer pages, e.g. --pages "pdf p. {first}"',
                site=f"{ctx.operation}.clipped", prefixed=True, exit_code=2)
        runs = _span_runs(pages)
        if len(runs) > 1:
            raise WriteRefused(
                f"{material} {pages_label(min(pages), max(pages))} names {len(runs)} "
                "discontiguous page runs, and one excerpt is one combined text, so a "
                "study read of it cannot carry the exact digest of the pages a card "
                "would cover; issue one read per contiguous range, e.g. "
                f'--pages "{pages_label(*runs[0])}" then --pages "{pages_label(*runs[-1])}"',
                site=f"{ctx.operation}.discontiguous", prefixed=True, exit_code=2)
        digest = str(span["file_sha256"]).removeprefix("sha256:")
        text_sha = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()
        for start, end in runs:
            reads.append(Read(digest=digest, material=material, start=start, end=end,
                              text_sha256=text_sha))
            described.append({"material": material, "file_sha256": f"sha256:{digest}",
                              "pages": pages_label(start, end)})
            span_refs.append(span)
    return reads, described, span_refs


def _exact_notes(root, repo, read: Read) -> list[dict]:
    """Durable analysis notes bound to these exact bytes and containing the range."""
    found = []
    for note in _analysis_notes(repo):
        binding = note.meta["material_analysis"]
        rng = binding.get("inspected_range") or {}
        if (binding.get("recorded_source_digest") == read.digest
                and isinstance(rng.get("start"), int) and isinstance(rng.get("end"), int)
                and rng["start"] <= read.start and read.end <= rng["end"]):
            found.append({
                "kind": "analysis-note", "note_id": note.id,
                "path": note.path.relative_to(root).as_posix(),
                "review": note.meta.get("semantic_review"),
                "resolution": binding.get("resolution"),
                "inspected_range": dict(rng),
                "pages": pages_label(rng["start"], rng["end"]),
            })
    return found


def _gate_entries(rows) -> str:
    return ", ".join(f"{row['entry']} ({row['material']} {pages_label(row['inspected_range']['start'], row['inspected_range']['end'])})"
                     for row in rows)


# Lock-order invariant (Phase D watch-point): shared or exclusive operator_lock
# ALWAYS precedes ReadingStore.locked(), and ReadingStore (store layer) never
# acquires operator_lock. Declaring lock="shared" on both study operations keeps
# that order invariant even if CLI metadata sets _operation_kind="tool".
@register("material.study-span", kind="query", lock="shared", effects=OperationEffects.DERIVED_WRITE)
def material_study_span(ctx: OpContext, req: dict) -> Result:
    """A study read: the material-span read, gated by the private reading memory (C1).

    The unchanged material-span answer is computed first, in memory. A PDF
    span no current card or settled dismissal contains then needs a pending
    entry, persisted before this returns; the gate may refuse instead, and
    then no text leaves the gateway.
    """
    session = _study_session(ctx, req, required=True)
    if not req.get("extract"):
        raise WriteRefused(
            "material-study-span always reads text; pass --extract (the study broker "
            "rewrites material-span ... --extract into this command)",
            site=f"{ctx.operation}.needs-extract", prefixed=True, exit_code=2)
    span_req = {
        key: value for key, value in req.items()
        if key not in ("session", "omit_covered_text", "compact")
    }
    omit_covered = bool(req.get("omit_covered_text"))
    token = _ALLOW_CACHED_FALLBACK.set(False)
    try:
        payload = material_span(ctx, span_req).payload
    finally:
        _ALLOW_CACHED_FALLBACK.reset(token)
    reads, described, span_refs = _study_reads(ctx, payload)
    store = ReadingStore(ctx.root)
    try:
        admission = store.admit(session, reads)
    except ReadingStoreError as exc:
        raise WriteRefused(
            f"the reading store cannot record this read, so no text is returned: {exc}",
            site=f"{ctx.operation}.store-unavailable", prefixed=True, exit_code=2) from exc
    if admission.refusal == "overdue":
        raise WriteRefused(
            "this session holds overdue reading entries; settle them before reading new "
            f"pages (pending spans stay readable): {_gate_entries(admission.blocking)}. "
            f"{treatment_kinds_hint()}",
            site=f"{ctx.operation}.overdue", prefixed=True, exit_code=2,
            remedy=join_settle_commands(str(row["entry"]) for row in admission.blocking))
    if admission.refusal == "adoptable":
        named = "; ".join(f"session {name}: {_gate_entries(rows)}"
                          for name, rows in admission.adoptable.items())
        raise WriteRefused(
            "an ended or idle session left unsettled reading entries; adopt and settle "
            f"them before reading new pages: {named}",
            site=f"{ctx.operation}.adoptable", prefixed=True, exit_code=2,
            remedy=join_adopt_commands(name for name in admission.adoptable))
    if admission.refusal == "limit":
        raise WriteRefused(
            f"this read would hold more than {MAX_OPEN_ENTRIES} open reading entries in one "
            f"turn; settle one first (pending spans stay readable): "
            f"{_gate_entries(admission.blocking)}. {treatment_kinds_hint()}",
            site=f"{ctx.operation}.limit", prefixed=True, exit_code=2,
            remedy=join_settle_commands(str(row["entry"]) for row in admission.blocking))
    repo = ctx.repo()
    known = set(repo.concepts)
    rows, memory, seen = [], [], set()
    for state, described_read, span_ref in zip(admission.states, described, span_refs, strict=True):
        if omit_covered and state["state"] == "covered":
            span_ref.pop("excerpt", None)
            span_ref.pop("cached_text_fallback", None)
            span_ref.update({
                "excerpt_omitted": "covered", "excerpt_complete": False,
                "pages_delivered": [], "pages_partially_delivered": [],
            })
        read = state["read"]
        for note in _exact_notes(ctx.root, repo, read):
            if ("note", note["note_id"]) not in seen:
                seen.add(("note", note["note_id"]))
                memory.append(note)
        covered_by = []
        for item in state.get("covering", []):
            if item.get("record") == "card":
                covered_by.append(item["card"])
                if ("card", item["card"]) not in seen:
                    seen.add(("card", item["card"]))
                    memory.append({"kind": "card", **store.served_card(item, known)})
            else:
                covered_by.append(item["entry"])
                if ("dismissal", item["entry"]) not in seen:
                    seen.add(("dismissal", item["entry"]))
                    memory.append({"kind": "dismissal", **entry_view(item),
                                   "outcome": item["settlement"]["outcome"],
                                   "reason": item["settlement"].get("reason"),
                                   "covering_card": item["settlement"].get("covering_card")})
        for item in state.get("prior_dismissals", []):
            if ("prior-dismissal", item["entry"]) not in seen:
                seen.add(("prior-dismissal", item["entry"]))
                memory.append({"kind": "prior-dismissal", **entry_view(item),
                               "outcome": item["settlement"]["outcome"],
                               "reason": item["settlement"].get("reason"),
                               "covering_card": item["settlement"].get("covering_card")})
        entry = state.get("entry")
        rows.append({**described_read, "state": state["state"],
                     "entry": entry["entry"] if entry else None, "covered_by": covered_by})
    for read in reads:
        for card in admission.overlapping_cards.get(read.digest, ()):
            rng = card["inspected_range"]
            if (("card", card["card"]) not in seen and rng["start"] <= read.end
                    and read.start <= rng["end"]):
                seen.add(("card", card["card"]))
                memory.append({"kind": "card", **store.served_card(card, known)})
    memory.sort(key=lambda row: 0 if row["kind"] == "analysis-note" else 1)
    open_rows = [entry_view(row) for row in admission.open_entries]
    if payload.get("availability") == "local-observed" and any(
        row.get("adopted_from") for row in admission.open_entries
    ):
        delivered = [
            (read.digest, read.start, read.end)
            for state, span_ref in zip(admission.states, span_refs, strict=True)
            if "excerpt_omitted" not in span_ref
            and isinstance(span_ref.get("excerpt"), str)
            and bool(span_ref["excerpt"].strip())
            for read in [state["read"]]
        ]
        if delivered:
            try:
                store.record_observations(session, delivered)
            except ReadingStoreError as exc:
                raise WriteRefused(
                    f"the reading store cannot record this read, so no text is returned: {exc}",
                    site=f"{ctx.operation}.store-unavailable", prefixed=True, exit_code=2,
                ) from exc
    next_action = None
    if open_rows:
        next_action = (
            f"Before the turn ends, settle each open entry ({len(open_rows)} of at most "
            f"{MAX_OPEN_ENTRIES}): save a card or dismiss it. {treatment_kinds_hint()} "
            "Commands:\n"
            + join_settle_commands(str(row["entry"]) for row in open_rows[:MAX_OPEN_ENTRIES]))
    compact = bool(req.get("compact"))
    return Result({
        "schema_version": 1, "snapshot_id": payload["snapshot_id"],
        "contract": COMPACT_STUDY_SPAN_CONTRACT if compact else "material-study-span-v1",
        "completeness": payload.get("completeness"),
        "span": compact_span_payload(payload) if compact else payload,
        "study": {"session": session, "reads": rows, "memory": memory,
                  "open_entries": open_rows, "limit": MAX_OPEN_ENTRIES,
                  "next_action": next_action},
    })


def _settle_result(session, settlement, store, *, known_concepts: set[str]) -> Result:
    return Result({
        "schema_version": 1, "contract": "material-card-settle-v1",
        "session": session, "outcome": settlement.outcome,
        "replayed": settlement.replayed,
        "entries": [entry_view(row) for row in settlement.entries],
        "card": (store.served_card(settlement.card, known_concepts)
                 if settlement.card is not None else None),
        "remaining": [entry_view(row) for row in settlement.remaining],
    })


_PAGE_CARD_MAX = 12_000


@register("material.page.card", kind="tool", lock="shared", effects=OperationEffects.DERIVED_WRITE)
def material_page_card(ctx: OpContext, req: dict) -> Result:
    """Keep what an agent read from the picture of one page, so nobody has to look twice (ADR-035)."""
    place = re.fullmatch(r"([0-9a-f]{8,64}):([1-9][0-9]{0,4})", req["page"])
    text = req["says"].strip()
    if place is None or not 0 < len(text) <= _PAGE_CARD_MAX:
        raise WriteRefused(
            "page-card takes HANDLE:PAGE, as the page reply names it, and --says with what the page "
            f"really says (1 to {_PAGE_CARD_MAX} characters)",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2)
    page = int(place.group(2))
    handle, _, _ = MaterialResolver(ctx.root, ctx.repo()).resolve_detail(place.group(1))
    if handle is None or page > handle.pages_total:
        raise WriteRefused(
            f"there is no page {page} under {place.group(1)}; take HANDLE:PAGE from the page reply",
            site=f"{ctx.operation}.page-missing", prefixed=True, exit_code=3)
    try:
        card, replayed = ReadingStore(ctx.root).save_page(
            handle.digest.removeprefix("sha256:"), page, text, reader=CACHE_EXTRACTOR)
    except ReadingStoreError as exc:
        raise WriteRefused(
            f"the page card was not saved: {exc}",
            site=f"{ctx.operation}.store-unavailable", prefixed=True, exit_code=2) from exc
    return Result({
        "schema_version": 1, "contract": "material-page-card-v1", "file_sha256": f"sha256:{handle.digest.removeprefix('sha256:')}",
        "page": page, "version": card["version"], "saved_at": card["saved_at"], "replayed": replayed,
    })


@register("material.card.settle", kind="tool", lock="shared", effects=OperationEffects.DERIVED_WRITE)
def material_card_settle(ctx: OpContext, req: dict) -> Result:
    """Settle one reading entry, or adopt an ended or idle session's entries (step 3, C7)."""
    session = _study_session(ctx, req, required=True)
    modes = [name for name in ("card", "dismiss", "source_changed", "source_gone", "adopt")
             if req.get(name) not in (None, False)]
    entry = req.get("entry")
    if len(modes) != 1 or (modes == ["adopt"]) == (entry is not None):
        raise WriteRefused(
            "material-card-settle takes ENTRY with exactly one of --card JSON, --dismiss "
            "irrelevant|redundant, --source-changed or --source-gone; or --adopt SESSION "
            "without ENTRY",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2)
    if req.get("observed_sha256") is not None and modes != ["source_changed"]:
        raise WriteRefused(
            "--observed-sha256 belongs to --source-changed only",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2)
    card_req = req.get("card")
    repo_for_settle = (
        ctx.repo()
        if modes == ["card"]
        and isinstance(card_req, dict)
        and (card_req.get("concepts") or card_req.get("claims"))
        else None
    )
    known_concepts = (
        set(repo_for_settle.concepts)
        if repo_for_settle is not None and isinstance(card_req, dict) and card_req.get("concepts")
        else set()
    )
    if (
        modes == ["card"]
        and isinstance(card_req, dict)
        and card_req.get("claims")
        and repo_for_settle is not None
    ):
        from learning_os.derive.claims_advisory import stamp_card_claim_digests

        card_req = stamp_card_claim_digests(repo_for_settle, card_req)
    store = ReadingStore(ctx.root)
    try:
        if modes == ["card"]:
            settlement = store.save(session, entry, card_req)
        elif modes == ["dismiss"]:
            settlement = store.dismiss(session, entry, req["dismiss"], reason=req.get("reason"),
                                       covering_card=req.get("covering_card"))
        elif modes == ["adopt"]:
            settlement = store.adopt(session, req["adopt"])
        else:
            settlement = store.close_source(
                session, entry, gone=modes == ["source_gone"],
                observed=req.get("observed_sha256"),
                materials_root=ctx.root.parent / "materials")
    except ReadingStoreError as exc:
        raise WriteRefused(
            f"the reading store cannot be updated; the entry stays as it was: {exc}",
            site=f"{ctx.operation}.store-unavailable", prefixed=True, exit_code=2) from exc
    except SettleRefusal as exc:
        if exc.slug == "adopted-unread":
            raise WriteRefused(str(exc), site=f"{ctx.operation}.adopted-unread", prefixed=True,
                               exit_code=2, remedy=exc.remedy) from exc
        if exc.slug == "bad-card":
            raise WriteRefused(str(exc), site=f"{ctx.operation}.bad-card", prefixed=True,
                               exit_code=2, remedy=exc.remedy) from exc
        if exc.slug == "bad-dismissal":
            raise WriteRefused(str(exc), site=f"{ctx.operation}.bad-dismissal", prefixed=True,
                               exit_code=2, remedy=exc.remedy) from exc
        if exc.slug == "not-covering":
            raise WriteRefused(str(exc), site=f"{ctx.operation}.not-covering", prefixed=True,
                               exit_code=2, remedy=exc.remedy) from exc
        if exc.slug == "source-check":
            raise WriteRefused(str(exc), site=f"{ctx.operation}.source-check", prefixed=True,
                               exit_code=2, remedy=exc.remedy) from exc
        if exc.slug == "already-settled":
            raise WriteRefused(str(exc), site=f"{ctx.operation}.already-settled", prefixed=True,
                               exit_code=2, remedy=exc.remedy) from exc
        if exc.slug == "not-owner":
            raise WriteRefused(str(exc), site=f"{ctx.operation}.not-owner", prefixed=True,
                               exit_code=2, remedy=exc.remedy) from exc
        if exc.slug == "adopt-live":
            raise WriteRefused(str(exc), site=f"{ctx.operation}.adopt-live", prefixed=True,
                               exit_code=2, remedy=exc.remedy) from exc
        if exc.slug in ("bad-adopt", "nothing-to-adopt"):
            raise WriteRefused(str(exc), site=f"{ctx.operation}.bad-adopt", prefixed=True,
                               exit_code=2, remedy=exc.remedy) from exc
        raise WriteRefused(str(exc), site=f"{ctx.operation}.unknown-entry", prefixed=True,
                           exit_code=2, remedy=exc.remedy) from exc
    return _settle_result(session, settlement, store, known_concepts=known_concepts)


def _card_record_sha256(store, row: dict) -> str:
    """The digest of the exact stored bytes of one card record.

    Re-serializing the parsed record would hash what this process would write,
    not what the store holds: a record that was validly formatted any other way
    (or re-formatted by hand) hashes differently, and a promotion that cites
    the digest must cite the bytes that actually exist. The record is re-read
    through its own exact identity — handle, stored version, material digest —
    and the read must return the same record the caller was served, so a file
    replaced between the two reads refuses instead of mixing one record with
    another's digest.
    """
    name = row.get("card")
    version = row.get("version")
    digest = row.get("recorded_source_digest")
    stored = None
    if (isinstance(name, str) and isinstance(version, int)
            and not isinstance(version, bool) and isinstance(digest, str)):
        stored = store.card_version_stored(name, version=version, digest=digest)
    if stored is None or stored[0] != row:
        raise ReadingStoreError(
            f"the reading store returned card {name!r} version {version!r} but "
            "cannot produce the exact stored record again; the store changed "
            "under the read")
    return "sha256:" + hashlib.sha256(stored[1]).hexdigest()


@register("material.card.read", kind="query", effects=OperationEffects.READ)
def material_card_read(ctx: OpContext, req: dict) -> Result:
    """Return one unreviewed private reading card in full, with full pointers.

    ``--version``/``--file-sha256`` select one exact stored version instead of
    the newest one: a promotion binds bytes somebody reviewed, so a request
    that names a version must never be answered with its neighbour.
    """
    session = _study_session(ctx, req, required=True)
    card_name = req["card"]
    version = req.get("version")
    if version is not None and (not isinstance(version, int) or isinstance(version, bool)
                                or version < 1):
        raise WriteRefused(
            "--version must be a stored version number (1 or greater)",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2)
    digest = str(req.get("file_sha256") or "").removeprefix("sha256:") or None
    store = ReadingStore(ctx.root)
    exact = version is not None or digest is not None
    row: dict[str, object] | None = None
    raw: bytes | None = None
    settlement: dict[str, object] | None = None
    candidates: list[str] = []
    used_prepared = False
    known_prepared: set[str] | None = None
    try:
        with store.locked(create=False) as exists:
            prepared_index: dict[str, object] | None = None
            if exists:
                prepared_index, known_prepared = _prepared_reading_index(
                    ctx, store, exists)
            if prepared_index is not None:
                used_prepared = True
                stale_prepared = False
                resolved: tuple[dict[str, object], bytes] | None = None
                prepared_failed = False
                try:
                    if exists and exact:
                        resolved = store.resolve_card_from_prepared(
                            prepared_index, card_name,
                            version=cast("int | None", version), digest=digest)
                    elif exists:
                        resolved = store.resolve_card_from_prepared_newest(
                            prepared_index, card_name)
                except ReadingStoreError as exc:
                    if _is_ambiguity_error(exc):
                        raise
                    prepared_failed = True
                    stale_prepared = True
                if prepared_failed:
                    prepared_index = None
                    if exists:
                        resolved = _authoritative_card_resolution(
                            store, card_name, version=cast("int | None", version),
                            digest=digest, exact=exact)
                        if resolved is not None:
                            row, raw = resolved
                            settlement = store.settlement(
                                str(row["card"]), int(cast(int, row["version"])))
                elif resolved is not None:
                    row, raw = resolved
                    settlement, consistent = _prepared_card_settlement(
                        store, prepared_index, row)
                    if not consistent:
                        stale_prepared = True
                        settlement = store.settlement(
                            str(row["card"]), int(cast(int, row["version"])))
                elif exists:
                    # A prepared miss is verified by a targeted authoritative
                    # lookup; only a match invalidates/rebuilds the cache.
                    resolved = _authoritative_card_resolution(
                        store, card_name, version=cast("int | None", version),
                        digest=digest, exact=exact)
                    if resolved is not None:
                        row, raw = resolved
                        stale_prepared = True
                        settlement = store.settlement(
                            str(row["card"]), int(cast(int, row["version"])))
                if stale_prepared:
                    _refresh_prepared_reading_index(ctx, store)
                if row is None and prepared_index is not None:
                    raw_candidates = prepared_index.get("candidate_cards")
                    candidates = (
                        [str(item) for item in raw_candidates
                         if isinstance(item, str)]
                        if isinstance(raw_candidates, list) else []
                    )
            else:
                with timed_phase("repo/reading_store_load"):
                    row = (store.card_version(card_name, version=version, digest=digest)
                           if exists and exact else
                           store.card(card_name) if exists else None)
                    candidates = (
                        sorted(str(item["card"]) for item in store.all_cards())
                        if row is None and exists
                        else []
                    )
                    settlement = (store.settlement(str(row.get("card")), int(row["version"]))
                                  if row is not None else None)
    except ReadingStoreError as exc:
        if exact:
            # An exact request that cannot be resolved refuses by name; the
            # newest card is never a substitute for the requested version.
            raise NotFound(
                "card version", card_name, [],
                message=str(exc),
                site=f"{ctx.operation}.unknown-card",
                gateway_message=f"los: {exc}",
                exit_code=2,
            ) from exc
        raise WriteRefused(
            f"the reading store cannot be read: {exc}",
            site=f"{ctx.operation}.store-unavailable", prefixed=True, exit_code=2,
        ) from exc
    if row is None:
        complaint = not_found("card", card_name, candidates)
        raise NotFound(
            "card", card_name, candidates,
            message=complaint,
            site=f"{ctx.operation}.unknown-card",
            gateway_message=f"los: {complaint}",
            exit_code=2,
        )
    known = (
        known_prepared
        if used_prepared and known_prepared is not None
        else set(ctx.repo().concepts)
    )
    served = store.served_card(row, known)
    served["record_sha256"] = (
        "sha256:" + hashlib.sha256(raw).hexdigest()
        if used_prepared and raw is not None else _card_record_sha256(store, row)
    )
    served["settlement"] = settlement
    served["source"] = observe_local_material(
        ctx.root.parent / "materials", str(row.get("material") or ""),
        str(row.get("recorded_source_digest") or ""))
    if req.get("check_claims"):
        from learning_os.derive.claims_advisory import check_inline_card_claim_staleness

        served["claim_statuses"] = check_inline_card_claim_staleness(ctx.repo(), row)
    projection = req.get("projection") or "full"
    if projection not in ("full", "evidence"):
        raise WriteRefused(
            "--projection must be full or evidence",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
        )
    full_payload: dict[str, object] = {
        "schema_version": 1,
        "contract": "material-card-read-v1",
        "session": session,
        "card": served,
    }
    if projection == "evidence":
        return Result(evidence_card_payload(full_payload))
    return Result(full_payload)


MAX_CARDS_BATCH = 16
_CARD_BATCH_SELECTOR_KEYS = frozenset({"card", "version", "file_sha256"})
_SHA256_INPUT_RE = re.compile(r"^(sha256:)?[a-f0-9]{64}$")


@register("material.cards.read", kind="query", effects=OperationEffects.READ)
def material_cards_read(ctx: OpContext, req: dict) -> Result:
    """Read 1-16 private reading cards in one bounded read-only call.

    Every selector keeps single-card exact-version semantics; duplicates are
    preserved in input order and a failed selector refuses the whole batch.
    """
    session = _study_session(ctx, req, required=True)
    projection = req.get("projection") or "full"
    if projection not in ("full", "compact", "evidence"):
        raise WriteRefused(
            "--projection must be full, compact or evidence",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
        )
    raw_cards = req.get("cards")
    if isinstance(raw_cards, list) and not raw_cards:
        raw_cards = None
    raw_selectors = req.get("selectors")
    if raw_cards is not None and raw_selectors is not None:
        raise WriteRefused(
            "provide either positional card handles or --selectors JSON, not both",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
        )
    selectors: list[dict[str, object]] = []
    if raw_selectors is not None:
        if not isinstance(raw_selectors, list) or not 1 <= len(raw_selectors) <= MAX_CARDS_BATCH:
            raise WriteRefused(
                f"--selectors must be a JSON array of 1-{MAX_CARDS_BATCH} selector objects",
                site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
            )
        for index, raw_selector in enumerate(raw_selectors):
            if not isinstance(raw_selector, dict):
                raise WriteRefused(
                    f"selector {index} must be one JSON object",
                    site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
                )
            extra = sorted(set(raw_selector) - _CARD_BATCH_SELECTOR_KEYS)
            if extra:
                raise WriteRefused(
                    f"selector {index} has unknown fields {', '.join(extra)}",
                    site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
                )
            card_name = raw_selector.get("card")
            if not isinstance(card_name, str) or not card_name.strip():
                raise WriteRefused(
                    f"selector {index} card is required",
                    site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
                )
            selector: dict[str, object] = {"card": card_name}
            if "version" in raw_selector:
                version = raw_selector["version"]
                if (not isinstance(version, int) or isinstance(version, bool)
                        or version < 1):
                    raise WriteRefused(
                        f"selector {index} --version must be a stored version number (1 or greater)",
                        site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
                    )
                selector["version"] = version
            if "file_sha256" in raw_selector:
                digest_raw = raw_selector["file_sha256"]
                if (not isinstance(digest_raw, str)
                        or _SHA256_INPUT_RE.fullmatch(digest_raw) is None):
                    raise WriteRefused(
                        f"selector {index} file_sha256 must be a SHA-256 digest",
                        site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
                    )
                selector["file_sha256"] = digest_raw
            selectors.append(selector)
    elif raw_cards is not None:
        if (not isinstance(raw_cards, list) or not 1 <= len(raw_cards) <= MAX_CARDS_BATCH
                or any(not isinstance(item, str) or not item.strip() for item in raw_cards)):
            raise WriteRefused(
                f"give 1-{MAX_CARDS_BATCH} private reading card handles",
                site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
            )
        selectors = [{"card": item} for item in raw_cards]
    else:
        raise WriteRefused(
            f"give 1-{MAX_CARDS_BATCH} private reading card handles or --selectors JSON",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
        )
    store = ReadingStore(ctx.root)
    resolved: list[
        tuple[int, dict[str, object], dict[str, object], bytes,
              dict[str, object] | None]
    ] = []
    used_prepared = False
    known_prepared: set[str] | None = None
    try:
        with store.locked(create=False) as exists:
            prepared_index: dict[str, object] | None = None
            if exists:
                prepared_index, known_prepared = _prepared_reading_index(
                    ctx, store, exists)
            used_prepared = prepared_index is not None
            settlements: dict[tuple[str, int], dict[str, object]] | None = None
            if not used_prepared:
                settlements = store.settlement_map() if exists else {}
            candidates: list[str] | None = None
            prepared_candidates: list[str] = []
            batch_stale_prepared = False
            if prepared_index is not None:
                raw_candidates = prepared_index.get("candidate_cards")
                prepared_candidates = (
                    [str(item) for item in raw_candidates
                     if isinstance(item, str)]
                    if isinstance(raw_candidates, list) else []
                )
            for index, selector in enumerate(selectors):
                card_name = str(selector["card"])
                version = selector.get("version")
                digest = (
                    str(selector.get("file_sha256") or "").removeprefix("sha256:")
                    or None
                )
                exact = version is not None or digest is not None
                row: dict[str, object] | None = None
                raw = b""
                try:
                    if prepared_index is not None:
                        stored: tuple[dict[str, object], bytes] | None = None
                        try:
                            if exists and exact:
                                stored = store.resolve_card_from_prepared(
                                    prepared_index, card_name,
                                    version=cast("int | None", version),
                                    digest=digest,
                                )
                            elif exists:
                                stored = store.resolve_card_from_prepared_newest(
                                    prepared_index, card_name)
                        except ReadingStoreError as exc:
                            if _is_ambiguity_error(exc):
                                raise
                            prepared_index = None
                            batch_stale_prepared = True
                            if exists:
                                stored = _authoritative_card_resolution(
                                    store, card_name,
                                    version=cast("int | None", version),
                                    digest=digest, exact=exact)
                        if prepared_index is not None and stored is None and exists:
                            stored = _authoritative_card_resolution(
                                store, card_name,
                                version=cast("int | None", version),
                                digest=digest, exact=exact)
                            if stored is not None:
                                batch_stale_prepared = True
                        if stored is not None:
                            row, raw = stored
                    elif exists and exact:
                        stored = store.card_version_stored(
                            card_name,
                            version=cast(int, version) if version is not None else None,
                            digest=digest,
                        )
                        if stored is not None:
                            row, raw = stored
                    elif exists:
                        row = store.card(card_name)
                        if row is not None:
                            stored = store.card_version_stored(
                                card_name,
                                version=cast(int, row["version"]),
                                digest=str(row["recorded_source_digest"]),
                            )
                            if stored is None or stored[0] != row:
                                raise ReadingStoreError(
                                    "the reading store changed under the batch read")
                            raw = stored[1]
                except ReadingStoreError as exc:
                    if exact:
                        raise NotFound(
                            "card version", card_name, [],
                            message=f"selector {index}: {exc}",
                            site=f"{ctx.operation}.unknown-card",
                            gateway_message=f"los: {exc}",
                            exit_code=2,
                        ) from exc
                    raise WriteRefused(
                        f"the reading store cannot be read: {exc}",
                        site=f"{ctx.operation}.store-unavailable",
                        prefixed=True, exit_code=2,
                    ) from exc
                if row is None:
                    if prepared_index is not None:
                        candidates = prepared_candidates
                    elif candidates is None:
                        candidates = (
                            sorted(str(item["card"]) for item in store.all_cards())
                            if exists else []
                        )
                    complaint = not_found("card", card_name, candidates)
                    raise NotFound(
                        "card", card_name, candidates,
                        message=f"selector {index}: {complaint}",
                        site=f"{ctx.operation}.unknown-card",
                        gateway_message=f"los: {complaint}",
                        exit_code=2,
                    )
                settlement: dict[str, object] | None = None
                if prepared_index is not None:
                    settlement, consistent = _prepared_card_settlement(
                        store, prepared_index, row)
                    if not consistent:
                        batch_stale_prepared = True
                        settlement = store.settlement(
                            str(row["card"]), int(cast(int, row["version"])))
                elif settlements is not None:
                    settlement = settlements.get(
                        (str(row["card"]), int(cast(int, row["version"]))))
                elif exists:
                    settlement = store.settlement(
                        str(row["card"]), int(cast(int, row["version"])))
                resolved.append((index, selector, row, raw, settlement))
            if batch_stale_prepared:
                _refresh_prepared_reading_index(ctx, store)
    except ReadingStoreError as exc:
        raise WriteRefused(
            f"the reading store cannot be read: {exc}",
            site=f"{ctx.operation}.store-unavailable",
            prefixed=True, exit_code=2,
        ) from exc
    known = (
        known_prepared
        if used_prepared and known_prepared is not None
        else set(ctx.repo().concepts)
    )
    materials_root = ctx.root.parent / "materials"
    check_claims_repo = ctx.repo() if req.get("check_claims") else None
    results: list[dict[str, object]] = []
    for index, selector, row, raw, settlement in resolved:
        record_sha = "sha256:" + hashlib.sha256(raw).hexdigest()
        card_name = str(row["card"])
        version_int = int(cast(int, row["version"]))
        source = observe_local_material(
            materials_root, str(row.get("material") or ""),
            str(row.get("recorded_source_digest") or ""))
        if projection == "compact":
            rng = cast("dict[str, object]", row["inspected_range"])
            start, end = int(cast(int, rng["start"])), int(cast(int, rng["end"]))
            pointers = cast("list[dict[str, object]]", row.get("pointers") or [])
            pointer_pages = sorted({
                int(cast(int, pointer["page"])) for pointer in pointers
                if isinstance(pointer, Mapping) and isinstance(pointer.get("page"), int)
            })
            material = str(row.get("material") or "")
            title = (
                Path(material).stem.replace("-", " ").replace("_", " ").title()
                if material else card_name
            )
            written = cast("dict[str, object]", row.get("written") or {})
            concepts = list(cast("list[str]", row.get("concepts") or []))
            supersedes_raw = row.get("supersedes")
            card_payload: dict[str, object] = {
                "card": card_name,
                "version": version_int,
                "pages": pages_label(start, end),
                "material": material,
                "file_sha256": f"sha256:{row['recorded_source_digest']}",
                "label": f"{card_name} v{version_int}",
                "title": title,
                "kinds": list(cast("list[str]", row.get("kinds") or [])),
                "concepts": concepts,
                "dangling_concepts": [
                    name for name in concepts if name not in known
                ],
                "pointer_pages": pointer_pages,
                "pointers_total": len(pointers),
                "record_sha256": record_sha,
                "supersedes": (
                    supersedes_raw
                    if isinstance(supersedes_raw, int)
                    and not isinstance(supersedes_raw, bool)
                    else None
                ),
                "provenance": {
                    "written_at": str(written.get("at") or ""),
                    "entry": str(written.get("entry") or ""),
                },
                "settlement_present": settlement is not None,
                "source_status": str(source.get("status") or "missing"),
                "review": "unreviewed",
                "coverage_evidence": False,
            }
        else:
            card_payload = store.served_card(row, known)
            card_payload["record_sha256"] = record_sha
            card_payload["settlement"] = settlement
            card_payload["source"] = source
        if check_claims_repo is not None:
            from learning_os.derive.claims_advisory import check_inline_card_claim_staleness

            card_payload["claim_statuses"] = check_inline_card_claim_staleness(
                check_claims_repo, row,
            )
        results.append({
            "index": index,
            "selector": selector,
            "card": card_payload,
        })
    batch_payload: dict[str, object] = {
        "schema_version": 1,
        "contract": "material-cards-read-v1",
        "session": session,
        "projection": projection,
        "count": len(results),
        "results": results,
    }
    if projection == "evidence":
        return Result(evidence_cards_payload(batch_payload))
    return Result(batch_payload)


def _search_cards(root: Path) -> list[dict[str, object]] | None:
    store = ReadingStore(root)
    try:
        with store.locked(create=False) as exists:
            return store.all_cards() if exists else []
    except (OSError, ReadingStoreError):
        return None


def _study_hit_cards(
    ctx, repo, session, payload, *, rows=..., query_terms=(), known_concepts=None,
) -> None:
    """Project the same validated snapshot used by primary and optional leads."""
    if rows is ...:
        rows = _search_cards(ctx.root)
    store = ReadingStore(ctx.root)
    if known_concepts is not None:
        known = set(known_concepts)
    elif repo is not None:
        known = set(repo.concepts)
    else:
        known = set()
    attached = 0
    study: dict = {"session": session,
                   "review": "unreviewed private cards; never coverage evidence"}
    try:
        if rows is None:
            study["cards_unavailable"] = "Private cards unavailable."
        cards_by_digest: dict[str, list[dict[str, object]]] = {}
        for row in rows or ():
            cards_by_digest.setdefault(str(row["recorded_source_digest"]), []).append(row)
        for hit in payload.get("hits", []):
            digest = str(hit.get("sha256") or "").removeprefix("sha256:")
            ranges = parse_locator_page_ranges(str(hit.get("span_pages") or ""))
            if not ranges:
                hit["cards"] = []
                continue
            start, end = ranges[0][0], ranges[-1][1]
            cards = [store.served_card(card, known, compact=True, query_terms=query_terms)
                     for card in cards_by_digest.get(digest, [])
                     if card["inspected_range"]["start"] <= end
                     and start <= card["inspected_range"]["end"]]
            hit["cards"] = cards[:3]
            attached += len(hit["cards"])
    except ReadingStoreError:
        study["cards_unavailable"] = "Private cards unavailable."
    study["cards"] = attached
    payload["study"] = study


_ENHANCED_SECTION_NAMES = frozenset({
    "when_useful",
    "logical_direction",
    "mechanisms",
    "assumptions",
    "distinctions",
    "common_traps",
    "equation_sketches",
    "claims",
})


def _memory_explore_section_label(section_title: str, section_index: int) -> str:
    """Structural section name only (never book prose or paraphrase)."""
    if section_title in _ENHANCED_SECTION_NAMES:
        return section_title
    if section_index == 0:
        return "summary"
    if section_title.endswith(" pointers"):
        return "pointers"
    return f"section-{section_index}"


def _refuse_search(slug: str, message: str, cause: Exception) -> Never:
    """Use a finite set of audit sites, independently of exception text."""
    raise WriteRefused(
        message, site=f"material.search.{slug}", prefixed=True, exit_code=2,
    ) from cause


def _memory_index_documents(
    ctx: OpContext,
    repo,
    req: dict,
    *,
    reader=None,
    observations=None,
    prepared_context: PreparedSearchContext | None = None,
):
    """Use the ordinary search observation without running a page query."""
    from learning_os.store.material_observations import LiveMaterialObservations
    from learning_os.store.materials.search_index import (
        GenerationError,
        memory_documents,
        open_index,
    )

    if reader is None:
        try:
            reader = open_index(ctx.root)
        except (GenerationError, OSError) as exc:
            reason = exc.reason if isinstance(exc, GenerationError) else ""
            detail = exc.message if isinstance(exc, GenerationError) else "the material search index cannot be read"
            message = f"memory exploration needs the material search index: {detail}"
            if reason == "index_missing":
                _refuse_search("index-missing", message, exc)
            if reason == "index_corrupt":
                _refuse_search("index-corrupt", message, exc)
            if reason == "index_incompatible":
                _refuse_search("index-incompatible", message, exc)
            _refuse_search("index-unavailable", message, exc)
    try:
        if observations is None:
            observations = LiveMaterialObservations(ctx.root)
        observation = memory_documents(
            ctx.root, repo, reader, req.get("unit"), req.get("module"),
            req.get("source"), req.get("material"),
            observations=observations, prepared=prepared_context,
        )
        return observation.library, observation.documents, {
            "documents_indexed": int(reader.meta["documents_indexed"]),
            "documents_total": int(reader.meta["documents_total"]),
            "scope_complete": observation.complete is not False,
        }, reader, observations
    except BaseException:
        reader.close()
        raise


def _material_memory_explore(
    ctx: OpContext,
    req: dict,
    *,
    session: str | None,
) -> Result:
    """Explicit prose-free exploration over private reading-memory cards (II-2C)."""
    from learning_os.derive.search.t1_ranking import rank_records
    from learning_os.store.materials.record_sections import card_trigger_fields
    from learning_os.store.materials.retrieval_contract import build_completeness
    from learning_os.store.materials.search_index import (
        MAX_QUERY_LENGTH,
        MAX_QUERY_TERMS,
        normalize_query_terms,
    )

    if req.get("explore") != "memory":
        raise WriteRefused(
            "--explore must be memory",
            site=f"{ctx.operation}.bad-form",
            prefixed=True,
            exit_code=2,
        )
    incompatible: list[str] = []
    for key in ("also", "lecture", "expected_observations"):
        if req.get(key) not in (None, ""):
            incompatible.append(f"--{key.replace('_', '-')}")
    for flag in ("associate", "alternatives"):
        if req.get(flag):
            incompatible.append(f"--{flag}")
    offset = req.get("offset") if req.get("offset") is not None else 0
    if offset not in (None, 0):
        incompatible.append("--offset")
    if incompatible:
        raise WriteRefused(
            f"material-search --explore memory does not accept {' '.join(sorted(incompatible))}",
            site=f"{ctx.operation}.bad-form",
            prefixed=True,
            exit_code=2,
        )
    if session is None:
        raise WriteRefused(
            "material-search --explore memory requires an authorized study --session",
            site=f"{ctx.operation}.session-required",
            prefixed=True,
            exit_code=2,
        )
    raw_query = str(req.get("query") or "")
    if len(raw_query) > MAX_QUERY_LENGTH:
        raise WriteRefused(
            f"query length {len(raw_query)} exceeds maximum of {MAX_QUERY_LENGTH} characters",
            site=f"{ctx.operation}.query-too-long",
            prefixed=True,
            exit_code=2,
        )
    clean_query = raw_query.strip()
    terms = normalize_query_terms(clean_query)
    if not terms:
        raise WriteRefused(
            "material.search query contains no searchable terms after normalization",
            site=f"{ctx.operation}.no-terms",
            prefixed=True,
            exit_code=2,
        )
    if len(terms) > MAX_QUERY_TERMS:
        raise WriteRefused(
            f"material.search query has {len(terms)} terms after normalization (maximum is {MAX_QUERY_TERMS})",
            site=f"{ctx.operation}.too-many-terms",
            prefixed=True,
            exit_code=2,
        )
    raw_limit = req.get("limit") if req.get("limit") is not None else 10
    if not isinstance(raw_limit, int) or isinstance(raw_limit, bool) or not (1 <= raw_limit <= 50):
        raise WriteRefused(
            "limit must be between 1 and 50",
            site=f"{ctx.operation}.bad-form",
            prefixed=True,
            exit_code=2,
        )
    effective_limit = min(raw_limit, 10)
    unit_filter = req.get("unit")
    module_filter = req.get("module")
    source_filter = req.get("source")
    material_filter = req.get("material")

    from learning_os.app.read_session import current_session
    from learning_os.domain.snapshot import Repo
    from learning_os.store.material_observations import LiveMaterialObservations
    from learning_os.store.materials.retrieval_state import repo_fingerprint
    from learning_os.store.materials.search_index import GenerationError, open_index

    observations = LiveMaterialObservations(ctx.root)
    read_session = current_session(ctx.root)
    observed_files: dict[str, tuple[str, str]] | None = None
    observed_dirs: set[str] | None = None
    if read_session is not None:
        snapshot_val = read_session.snapshot
    else:
        observed_files = {}
        observed_dirs = set()
        with timed_phase("material/observe_authority"):
            snapshot_val = "sha256:" + repo_fingerprint(
                ctx.root,
                visit=lambda path: observations.observe_retrieval_input(path, discovery=False),
                observed_files=observed_files,
                observed_dirs=observed_dirs,
            )

    reader = None
    reader_error: Exception | None = None
    try:
        reader = open_index(ctx.root)
    except (GenerationError, OSError) as exc:
        reader_error = exc

    repo = None
    prepared_context: PreparedSearchContext | None = None
    publish_prepared = None
    try:
        if reader is not None:
            with timed_phase("prepared_state_load"):
                lookup = lookup_prepared_search_context(
                    ctx.root,
                    reader=reader,
                    observations=observations,
                    observed_repo_snapshot=snapshot_val.removeprefix("sha256:"),
                    observed_repo_files=(
                        (observed_files, observed_dirs)
                        if observed_files is not None and observed_dirs is not None
                        else None
                    ),
                )
            if lookup.context is not None:
                prepared_context = lookup.context
            else:
                with timed_phase("repo/reading_store_load"):
                    repo = ctx.repo()
                if lookup.expected_fingerprint is not None:
                    try:
                        with timed_phase("record_construction/serialization"):
                            context_data = build_search_context_data(
                                repo, reader, observations=observations,
                            )
                            prepared_context = PreparedSearchContext.from_dict(context_data)
                        if prepared_context is not None:
                            publish_prepared = (
                                lookup.expected_fingerprint,
                                context_data,
                                lookup.parent_digest,
                            )
                    except (OSError, ValueError):
                        prepared_context = None
        else:
            with timed_phase("repo/reading_store_load"):
                repo = ctx.repo()

        units_known = (
            tuple(repo.units) if repo is not None
            else (prepared_context.units if prepared_context is not None else ())
        )
        modules_known = (
            tuple(repo.modules) if repo is not None
            else (prepared_context.modules if prepared_context is not None else ())
        )
        sources_known = (
            tuple(repo.sources) if repo is not None
            else (prepared_context.sources if prepared_context is not None else ())
        )
        if unit_filter and unit_filter not in units_known:
            complaint = with_suggestions(
                f"unknown unit: {unit_filter!r}", unit_filter, units_known,
            )
            raise NotFound(
                "unit", unit_filter, units_known,
                message=complaint, site=f"{ctx.operation}.unknown-unit",
                gateway_message=f"los: {complaint}", exit_code=2,
            )
        if module_filter and module_filter not in modules_known:
            complaint = with_suggestions(
                f"unknown module: {module_filter!r}", module_filter, modules_known,
            )
            raise NotFound(
                "module", module_filter, modules_known,
                message=complaint, site=f"{ctx.operation}.unknown-module",
                gateway_message=f"los: {complaint}", exit_code=2,
            )
        if source_filter and source_filter not in sources_known:
            complaint = with_suggestions(
                f"unknown source: {source_filter!r}", source_filter, sources_known,
            )
            raise NotFound(
                "source", source_filter, sources_known,
                message=complaint, site=f"{ctx.operation}.unknown-source",
                gateway_message=f"los: {complaint}", exit_code=2,
            )

        import stat

        try:
            store = ReadingStore(ctx.root)
            rm_root = store.root
            if rm_root.exists() or rm_root.is_symlink():
                st_rm = os.lstat(rm_root)
                if (
                    stat.S_ISLNK(st_rm.st_mode)
                    or not stat.S_ISDIR(st_rm.st_mode)
                    or (stat.S_IMODE(st_rm.st_mode) & 0o077)
                ):
                    raise ReadingStoreError(
                        "private reading store root must be an owner-only (0700) directory"
                    )
            with store.locked(create=False) as exists:
                all_rows = list(store.all_cards()) if exists else []
        except (OSError, ReadingStoreError) as exc:
            raise WriteRefused(
                f"the reading store cannot be read: {exc}",
                site=f"{ctx.operation}.store-unavailable",
                prefixed=True,
                exit_code=2,
            ) from exc

        indexed_documents: dict[str, tuple[str, int]] = {}
        documents: dict[str, tuple[str, int]] = {}
        coverage: dict[str, object] | None = None
        if exists:
            if reader is None and reader_error is not None:
                # Re-run standard index-error refusal path cleanly.
                _memory_index_documents(ctx, repo, req)
            indexed_documents, documents, coverage, reader, observations = _memory_index_documents(
                ctx, repo, req,
                reader=reader, observations=observations, prepared_context=prepared_context,
            )
        else:
            if reader is not None:
                reader.close()
                reader = None
            if material_filter:
                _read_material_pdf(ctx, ctx.root.parent / "materials", material_filter)
    except BaseException:
        if reader is not None:
            reader.close()
        raise
    indexed_rows = [
        row for row in all_rows
        if str(row.get("recorded_source_digest") or "") in indexed_documents
    ]
    handle_counts = Counter(str(row.get("card") or "") for row in indexed_rows)
    rows_by_handle = {
        str(row["card"]): row
        for row in indexed_rows
        if isinstance(row.get("card"), str) and handle_counts[str(row["card"])] == 1
    }
    cards_in_scope = sum(
        1 for row in rows_by_handle.values()
        if str(row["recorded_source_digest"]) in documents
    )

    if reader is not None and not cards_in_scope:
        reader.close()
        reader = None

    cards_without_indexed_source = len(all_rows) - len(indexed_rows)
    if coverage is not None:
        # Cards are what this mode searches: an unindexed PDF without cards hides
        # nothing here, a card whose source is not indexed does.
        coverage["scope_complete"] = bool(coverage["scope_complete"]) and len(rows_by_handle) == len(all_rows)

    store_status = "ok" if exists else "empty"
    mode_requested = req.get("mode")
    use_hybrid = mode_requested != "lexical"
    projected: list[dict[str, object]] = []
    dense_used = False
    total_above_floor = 0
    totals_known = True

    if cards_in_scope:
        rank_repo = repo
        if rank_repo is None and prepared_context is not None:
            rank_repo = Repo(root=ctx.root)
            rank_repo.concepts = {
                cid: dict(c) for cid, c in prepared_context.concepts.items()
            }
        elif rank_repo is None:
            rank_repo = ctx.repo()
        # Ranking and projection share this one snapshot; no store lock is held
        # while the encoder runs.
        try:
            with timed_phase("ranking/primary_retrieval"):
                outcome = rank_records(
                    rank_repo, documents, clean_query,
                    study=True, cards_only=True, card_rows=list(rows_by_handle.values()),
                    library=indexed_documents, page_reader=reader,
                    hybrid=use_hybrid, limit=effective_limit,
                )
        finally:
            if reader is not None:
                reader.close()
        dense_used = outcome.dense_used
        total_above_floor = outcome.total_above_floor
        totals_known = outcome.exhaustive_candidates
        for lead in outcome.leads:
            row = rows_by_handle[lead.id]
            rng = row.get("inspected_range")
            rng_map = rng if isinstance(rng, Mapping) else {}
            start = int(rng_map.get("start") or lead.start or 1)
            end = int(rng_map.get("end") or lead.end or start)
            raw_ptrs = row.get("pointers")
            pointers = [
                {
                    "page": int(p["page"]),
                    "kind": str(p["kind"]),
                    "label": str(p["label"]),
                }
                for p in (raw_ptrs if isinstance(raw_ptrs, list) else [])
                if isinstance(p, Mapping)
                and isinstance(p.get("page"), int)
                and isinstance(p.get("kind"), str)
                and isinstance(p.get("label"), str)
            ]
            raw_claims = row.get("claims")
            claims_count = len(raw_claims) if isinstance(raw_claims, list) else 0
            raw_sup = row.get("supersedes")
            supersedes = (
                int(raw_sup)
                if isinstance(raw_sup, int) and not isinstance(raw_sup, bool)
                else None
            )
            projected.append({
                "card": lead.id,
                "version": lead.version,
                "recorded_source_digest": str(row.get("recorded_source_digest") or lead.sha),
                "material": documents[lead.sha][0],
                "handle": lead.handle,
                "inspected_range": {"start": start, "end": end},
                "page_total": lead.total_pages,
                "kinds": [str(k) for k in (row.get("kinds") or []) if isinstance(k, str)],
                "concepts": [str(c) for c in (row.get("concepts") or []) if isinstance(c, str)],
                "pointers": pointers,
                "trigger_fields_present": sorted(card_trigger_fields(row)),
                "matched_section": _memory_explore_section_label(
                    lead.section_title, lead.section_index,
                ),
                "claims_count": claims_count,
                "supersedes": supersedes,
                "review": "unreviewed",
                "coverage_evidence": False,
                "score": lead.score,
                "reasons": lead.reasons,
                "read_command": f"material-card {lead.id}",
            })

    has_more = total_above_floor > len(projected)
    completeness = build_completeness(
        status="ok",
        offset=0,
        limit=effective_limit,
        returned=len(projected),
        has_more=has_more,
        total_hits=total_above_floor if totals_known else None,
        total_hits_known=totals_known,
        coverage=coverage,
        continuation_supported=False,
        exhaustive=totals_known and not has_more,
        narrow_hint=(
            "more matching cards exist above the memory floor; increase --limit (up to 10) "
            "or narrow the query or scope filters"
            if has_more
            else None
        ),
    )
    next_commands: list[str] = []
    if len(projected) == 1:
        next_commands.append(f"material-card {projected[0]['card']}")
    elif len(projected) > 1:
        handles = " ".join(str(item["card"]) for item in projected[:4])
        next_commands.append(f"material-cards {handles}")
    if observations is not None:
        _validate_search_observations(observations)
    if publish_prepared is not None:
        expected_fp, context_data, expected_parent_digest = publish_prepared
        save_prepared_search_context(
            ctx.root,
            expected_fingerprint=expected_fp,
            data=context_data,
            expected_parent_digest=expected_parent_digest,
        )
    payload: dict[str, object] = {
        "schema_version": 1,
        "contract": "material-memory-explore-v1",
        "snapshot_id": snapshot_val,
        "query": clean_query,
        "mode": "hybrid" if dense_used else "lexical",
        "dense_used": dense_used,
        "store_status": store_status,
        "scope": {
            "unit": unit_filter,
            "module": module_filter,
            "source": source_filter,
            "material": material_filter,
        },
        "cards_total_in_scope": cards_in_scope,
        "cards_without_indexed_source": cards_without_indexed_source,
        "cards": projected,
        "completeness": completeness,
        "next_commands": next_commands,
    }
    if req.get("reply") and not req.get("json"):
        return Result(
            text_reply_payload(snapshot_val),
            text_view={"snapshot_id": snapshot_val, "reply": req.get("reply"), "memory_explore": payload},
        )
    if req.get("projection") == "agent":
        return Result(agent_memory_explore_payload(payload))
    return Result(payload)


def _optional_leads(payload, repo, documents, ranked, req, rows) -> None:
    associate = req.get("associate")
    alternatives = req.get("alternatives")
    identities = None
    if alternatives and ranked.leads and ranked.pool and ranked.pool.margin_suppressed:
        from learning_os.store.materials.registry import build_material_identity_index

        identities = build_material_identity_index(repo, documents)
    if associate:
        from learning_os.derive.search.associative import expand_associative_leads

        # Without a complementary consumer, the graph owns preparation after gating.
        payload["associative"] = expand_associative_leads(
            repo, documents, ranked, identities=identities,
        ).to_dict()
    if alternatives:
        from learning_os.derive.search.complementary import select_complementary_leads

        payload["complementary_leads"] = [
            lead.to_dict() for lead in select_complementary_leads(
                repo, documents, ranked, identities=identities, card_rows=rows or (),
            )
        ]


def _material_search_impl(ctx: OpContext, req: dict, batch) -> Result:
    """Search local learning materials and return bounded candidate references."""
    from learning_os.derive.search.two_languages import search_text_view
    from learning_os.domain.topic_names import named_lecture
    from learning_os.store.materials.search_index import (
        DEFAULT_SEARCH_LIMIT,
        MAX_QUERY_LENGTH,
        MAX_QUERY_TERMS,
        MAX_SEARCH_LIMIT,
        MAX_SEARCH_OFFSET,
        execute_search,
        normalize_query_terms,
    )

    root = ctx.root
    projection = req.get("projection") or "full"
    if projection not in ("full", "agent"):
        raise WriteRefused(
            "--projection must be full or agent",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
        )
    if projection == "agent" and req.get("compact"):
        raise WriteRefused(
            "--projection agent cannot be combined with --compact",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
        )
    pages_only = req.get("pages_only") is True
    if pages_only and (req.get("navigation") is not None or req.get("explore") is not None
                       or req.get("associate") or req.get("alternatives")):
        raise WriteRefused(
            "--pages-only cannot be combined with --explore, --navigation, --associate or --alternatives",
            site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
        )
    session = _study_session(ctx, req, required=False)
    also_raw = req.get("also")
    if (also_raw is not None and req.get("navigation") is None
            and (req.get("json") or not req.get("reply"))):
        raise WriteRefused(
            "--also is only supported in readable reply mode (--text), not with --json",
            site=f"{ctx.operation}.no-terms",
            prefixed=True,
            exit_code=2,
        )
    raw_query = req.get("query") or ""
    if not isinstance(raw_query, str) or not raw_query.strip():
        raise WriteRefused(
            "material.search requires a nonempty query",
            site=f"{ctx.operation}.empty-query",
            prefixed=True,
            exit_code=2,
        )
    hypotheses = req.get("hypotheses")
    if hypotheses is not None:
        if (not isinstance(hypotheses, list) or not 1 <= len(hypotheses) <= 4
                or any(req.get(key) is not None for key in
                       ("also", "navigation", "explore", "expected_observations"))
                or req.get("offset")
                or any(not isinstance(q, str) or not q.strip() or len(q) > MAX_QUERY_LENGTH
                       or not 1 <= len(normalize_query_terms(q)) <= MAX_QUERY_TERMS
                       for q in hypotheses)):
            raise WriteRefused(
                "use --hypotheses with 1 to 4 valid extra queries and no other query or continuation",
                site=f"{ctx.operation}.bad-form", prefixed=True, exit_code=2,
            )
    navigation = req.get("navigation")
    if navigation is not None and req.get("explore") is not None:
        raise WriteRefused(
            "material-search --navigation and --explore cannot be combined",
            site=f"{ctx.operation}.bad-form",
            prefixed=True,
            exit_code=2,
        )
    explore_target = req.get("explore")
    if explore_target is not None:
        return _material_memory_explore(ctx, req, session=session)
    if navigation is not None:
        from learning_os.store.materials.search_index import DEFAULT_SEARCH_LIMIT

        if navigation not in ("links", "chapters", "orientation"):
            raise WriteRefused(
                "--navigation must be one of links, chapters, orientation",
                site=f"{ctx.operation}.bad-navigation",
                prefixed=True,
                exit_code=2,
            )
        # Navigation takes handles plus optional --session only.  Search-only
        # filters/options are refused explicitly instead of silently ignored.
        unsupported: list[str] = []
        for key in (
            "unit", "module", "source", "material", "lecture", "also",
            "expected_observations", "mode", "reply",
        ):
            if req.get(key) not in (None, ""):
                unsupported.append(f"--{key.replace('_', '-')}")
        for flag in ("associate", "alternatives"):
            if req.get(flag):
                unsupported.append(f"--{flag}")
        if req.get("compact"):
            unsupported.append("--compact")
        limit_value = req.get("limit")
        if limit_value is not None and limit_value != DEFAULT_SEARCH_LIMIT:
            unsupported.append("--limit")
        offset_value = req.get("offset")
        if offset_value not in (None, 0):
            unsupported.append("--offset")
        if unsupported:
            raise WriteRefused(
                f"material-search --navigation does not accept {' '.join(sorted(set(unsupported)))}; "
                "it takes FILE12:PAGE handles and only optional --session",
                site=f"{ctx.operation}.navigation-unsupported-option",
                prefixed=True,
                exit_code=2,
            )
        from learning_os.store.materials import pdf_links

        try:
            handles = pdf_links.parse_navigation_handles(raw_query)
            # cards=None means no authorized study inspection; an authorized
            # study session inspects stored cards (possibly zero) and labels
            # its scope "session" truthfully.
            navigation_cards: list[dict[str, object]] | None = None
            if session is not None:
                try:
                    nav_store = ReadingStore(root)
                    with nav_store.locked(create=False) as exists:
                        navigation_cards = list(nav_store.all_cards()) if exists else []
                except ReadingStoreError:
                    navigation_cards = None
            nav_payload = pdf_links.navigation_payload(
                root, handles, navigation, cards=navigation_cards,
            )
        except pdf_links.NavigationError as exc:
            match exc.reason:
                case "index_missing":
                    _refuse_search("navigation-index_missing", str(exc), exc)
                case "index_corrupt":
                    _refuse_search("navigation-index_corrupt", str(exc), exc)
                case "index_incompatible":
                    _refuse_search("navigation-index_incompatible", str(exc), exc)
                case "bad-handle":
                    _refuse_search("navigation-bad-handle", str(exc), exc)
                case "unknown-handle":
                    _refuse_search("navigation-unknown-handle", str(exc), exc)
                case "page-out-of-range":
                    _refuse_search("navigation-page-out-of-range", str(exc), exc)
                case "source-stale":
                    _refuse_search("navigation-source-stale", str(exc), exc)
                case _:
                    # Both handle-count checks refer to the same input bound.
                    _refuse_search("navigation-bad-handles", str(exc), exc)
        nav_payload["snapshot_id"] = _snapshot(root)
        return Result(nav_payload)
    if len(raw_query) > MAX_QUERY_LENGTH:
        raise WriteRefused(
            f"query length {len(raw_query)} exceeds maximum of {MAX_QUERY_LENGTH} characters",
            site=f"{ctx.operation}.query-too-long",
            prefixed=True,
            exit_code=2,
        )

    limit = req.get("limit") if req.get("limit") is not None else DEFAULT_SEARCH_LIMIT
    offset = req.get("offset") if req.get("offset") is not None else 0
    if (
        not isinstance(offset, int)
        or isinstance(offset, bool)
        or not isinstance(limit, int)
        or isinstance(limit, bool)
        or offset < 0
        or offset > MAX_SEARCH_OFFSET
        or not (1 <= limit <= MAX_SEARCH_LIMIT)
    ):
        raise WriteRefused(
            f"offset must be between 0 and {MAX_SEARCH_OFFSET} and limit between 1 and {MAX_SEARCH_LIMIT}",
            site=f"{ctx.operation}.offset-too-large",
            prefixed=True,
            exit_code=2,
        )

    clean_query = raw_query.strip()
    terms = normalize_query_terms(clean_query)
    if not terms:
        raise WriteRefused(
            "material.search query contains no searchable terms after normalization",
            site=f"{ctx.operation}.no-terms",
            prefixed=True,
            exit_code=2,
        )
    if len(terms) > MAX_QUERY_TERMS:
        raise WriteRefused(
            f"material.search query has {len(terms)} terms after normalization (maximum is {MAX_QUERY_TERMS})",
            site=f"{ctx.operation}.too-many-terms",
            prefixed=True,
            exit_code=2,
        )

    clean_also: str | None = None
    if isinstance(also_raw, str) and also_raw.strip():
        clean_also = also_raw.strip()
        if len(clean_also) > MAX_QUERY_LENGTH:
            raise WriteRefused(
                f"query length {len(clean_also)} exceeds maximum of {MAX_QUERY_LENGTH} characters",
                site=f"{ctx.operation}.query-too-long",
                prefixed=True,
                exit_code=2,
            )
        also_terms = normalize_query_terms(clean_also)
        if not also_terms:
            raise WriteRefused(
                "material.search --also contains no searchable terms after normalization",
                site=f"{ctx.operation}.no-terms",
                prefixed=True,
                exit_code=2,
            )
        if len(also_terms) > MAX_QUERY_TERMS:
            raise WriteRefused(
                f"material.search --also has {len(also_terms)} terms after normalization (maximum is {MAX_QUERY_TERMS})",
                site=f"{ctx.operation}.too-many-terms",
                prefixed=True,
                exit_code=2,
            )

    expected_raw = req.get("expected_observations")
    if offset and not expected_raw:
        raise WriteRefused(
            "continuation requires --expected-observations from the "
            "previous response",
            site=f"{ctx.operation}.offset-needs-observations",
            prefixed=True,
            exit_code=2,
        )
    if expected_raw is not None and (
        not isinstance(expected_raw, str) or not expected_raw.strip()
    ):
        raise WriteRefused(
            "--expected-observations must be the observations_sha256 value "
            "from the previous response",
            site=f"{ctx.operation}.offset-needs-observations",
            prefixed=True,
            exit_code=2,
        )

    unit_filter = req.get("unit")
    module_filter = req.get("module")
    source_filter = req.get("source")
    material_filter = req.get("material")
    prepared_eligible = not req.get("lecture")
    from learning_os.app.read_session import current_session
    from learning_os.store.material_observations import LiveMaterialObservations
    from learning_os.store.materials.retrieval_state import repo_fingerprint

    batch.observations = LiveMaterialObservations(root)
    read_session = current_session(root)
    observed_files: dict[str, tuple[str, str]] | None = None
    observed_dirs: set[str] | None = None
    if read_session is not None:
        snapshot_val = read_session.snapshot
    else:
        observed_files = {}
        observed_dirs = set()
        with timed_phase("material/observe_authority"):
            snapshot_val = "sha256:" + repo_fingerprint(
                root,
                visit=lambda path: batch.observations.observe_retrieval_input(path, discovery=not pages_only),
                observed_files=observed_files,
                observed_dirs=observed_dirs,
            )

    def load_page_repo():
        if pages_only and read_session is None:
            from learning_os.store.loading import load_retrieval_pages

            return load_retrieval_pages(root)
        return ctx.repo()

    repo = None
    prepared_context: PreparedSearchContext | None = None
    publish_prepared = None
    if prepared_eligible:
        from learning_os.store.materials.search_index import GenerationError, open_index

        try:
            batch.reader = open_index(root)
        except GenerationError as exc:
            batch.reader_error = exc
        with timed_phase("prepared_state_load"):
            lookup = (lookup_prepared_search_context(
                root, reader=batch.reader, observations=batch.observations,
                observed_repo_snapshot=snapshot_val.removeprefix("sha256:"),
                observed_repo_files=(
                    (observed_files, observed_dirs)
                    if observed_files is not None and observed_dirs is not None
                    else None
                ),
            ) if batch.reader else None)
        if lookup is not None and lookup.context is not None:
            prepared_context = lookup.context
        else:
            with timed_phase("repo/reading_store_load"):
                repo = load_page_repo()
            if lookup is not None and lookup.expected_fingerprint is not None:
                try:
                    with timed_phase("record_construction/serialization"):
                        context_data = build_search_context_data(
                            repo, batch.reader, observations=batch.observations,
                        )
                        prepared_context = PreparedSearchContext.from_dict(context_data)
                    if prepared_context is not None:
                        publish_prepared = (
                            lookup.expected_fingerprint,
                            context_data,
                            repo.concepts,
                            lookup.parent_digest,
                        )
                except (OSError, ValueError):
                    prepared_context = None
    else:
        with timed_phase("repo/reading_store_load"):
            repo = load_page_repo()

    units_known = (
        tuple(repo.units) if repo is not None
        else (prepared_context.units if prepared_context is not None else None)
    )
    modules_known = (
        tuple(repo.modules) if repo is not None
        else (prepared_context.modules if prepared_context is not None else None)
    )
    if units_known is not None and unit_filter and unit_filter not in units_known:
        complaint = with_suggestions(
            f"unknown unit: {unit_filter!r}", unit_filter, units_known
        )
        raise NotFound(
            "unit",
            unit_filter,
            units_known,
            message=complaint,
            site=f"{ctx.operation}.unknown-unit",
            gateway_message=f"los: {complaint}",
            exit_code=2,
        )
    if modules_known is not None and module_filter and module_filter not in modules_known:
        complaint = with_suggestions(
            f"unknown module: {module_filter!r}", module_filter, modules_known
        )
        raise NotFound(
            "module",
            module_filter,
            modules_known,
            message=complaint,
            site=f"{ctx.operation}.unknown-module",
            gateway_message=f"los: {complaint}",
            exit_code=2,
        )
    sources_known = (
        tuple(repo.sources) if repo is not None
        else (prepared_context.sources if prepared_context is not None else None)
    )
    if sources_known is not None and source_filter and source_filter not in sources_known:
        complaint = with_suggestions(
            f"unknown source: {source_filter!r}", source_filter, sources_known
        )
        raise NotFound(
            "source",
            source_filter,
            sources_known,
            message=complaint,
            site=f"{ctx.operation}.unknown-source",
            gateway_message=f"los: {complaint}",
            exit_code=2,
        )

    card_rows = None
    cards_observed = False

    def capture_cards() -> None:
        nonlocal cards_observed, card_rows
        if session is not None and not cards_observed:
            card_rows = _search_cards(root)
            cards_observed = True


    queries = (clean_query, *(q.strip() for q in hypotheses or ()))
    page_repo = repo
    batch.queries = queries if hypotheses else ()
    ranking = None
    if hypotheses and not pages_only:
        from learning_os.derive.search.t1_ranking import RankingBatch

        ranking = RankingBatch(queries)

    record_repo = repo
    optional = bool(req.get("associate") or req.get("alternatives"))

    def rank_answer(query, documents, library, paths):
        from learning_os.derive.search.t1_ranking import rank_records
        from learning_os.store.loading import load_retrieval_records

        nonlocal record_repo
        capture_cards()
        if record_repo is None:
            with timed_phase("repo/reading_store_load"):
                if optional or prepared_context is None or read_session is not None:
                    record_repo = ctx.repo()
                else:
                    inventory = (prepared_context.modules, prepared_context.units)
                    record_repo = load_retrieval_records(root, owner_inventory=inventory)
        with timed_phase("ranking/primary_retrieval"):
            return rank_records(
                record_repo, documents, query, study=session is not None, library=library,
                card_rows=card_rows or (), batch=ranking, capture_pool=optional,
                unit=unit_filter, source=source_filter, scope_paths=paths,
                page_reader=batch.reader, observations=batch.observations,
                scoped=bool(unit_filter or module_filter or source_filter or material_filter),
                hybrid=req.get("mode") != "lexical", limit=limit,
            )

    def one(clean_query, pages: set[tuple[str, int]] | None = None):
        terms = normalize_query_terms(clean_query)
        if req.get("reply") and not req.get("json"):
            lecture_raw = req.get("lecture")
            lecture_id: str | None = None
            if isinstance(lecture_raw, str) and lecture_raw.strip():
                assert repo is not None
                if lecture_raw in repo.units:
                    lecture_id = lecture_raw
                else:
                    unit_dicts = {uid: u.data for uid, u in repo.units.items()}
                    lecture_id = named_lecture(lecture_raw, unit_dicts)
                    if lecture_id is None:
                        complaint = with_suggestions(
                            f"unknown unit: {lecture_raw!r}", lecture_raw, repo.units
                        )
                        raise NotFound(
                            "unit",
                            lecture_raw,
                            repo.units,
                            message=complaint,
                            site=f"{ctx.operation}.unknown-unit",
                            gateway_message=f"los: {complaint}",
                            exit_code=2,
                        )
            with timed_phase("ranking/primary_retrieval"):
                view = search_text_view(
                    root,
                    repo,
                    query=clean_query,
                    also=clean_also,
                    lecture_id=lecture_id,
                    limit=limit,
                    offset=offset,
                    expected_observations=expected_raw.strip() if isinstance(expected_raw, str) else None,
                    reply=req.get("reply"),
                    unit_id=unit_filter,
                    module_id=module_filter,
                    source_id=source_filter,
                    material=material_filter,
                    mode=req.get("mode"),
                    shared_batch=batch,
                    pages_only=pages_only,
                    prepared_context=prepared_context,
                )
                view["waiting"] = unrefreshed_pdfs(root)
            from learning_os.derive.search.signposts import format_leads

            documents = batch.documents
            if not pages_only and not offset and view.get("status") != "unavailable":
                lead_query = " ".join(filter(None, (clean_query, clean_also)))
                try:
                    ranked_text = rank_answer(lead_query, documents, batch.library, batch.paths)
                    view["leads"] = format_leads(documents, ranked_text)
                    _optional_leads(view, record_repo, documents, ranked_text, req, card_rows)
                except (OSError, ReadingStoreError):
                    view["leads"] = ["Private cards unavailable."] if session is not None else []
            if pages is not None:
                for row in view.get("rows", []):
                    pages.add((str(row["sha256"]), int(row["page"])))
            view["snapshot_id"] = snapshot_val
            payload = text_reply_payload(snapshot_val)
            if pages_only:
                payload["pages_only"] = True
                view["pages_only"] = True
            return Result(payload, text_view=view)

        with timed_phase("ranking/primary_retrieval"):
            search_res = execute_search(
                batch=batch,
                repo_root=root,
                query=clean_query,
                limit=limit,
                offset=offset,
                unit_id=unit_filter,
                module_id=module_filter,
                repo=page_repo,
                source_id=source_filter,
                material=material_filter,
                expected_observations_arg=expected_raw,
                pages_only=pages_only,
                mode=req.get("mode"),
                prepared_context=prepared_context,
            )

        with timed_phase("response_serialization"):
            payload = search_res.to_dict()
            payload["snapshot_id"] = snapshot_val
            if pages_only:
                payload["pages_only"] = True
        if not pages_only and not offset and batch.documents and payload.get("status") == "ok":
            from learning_os.derive.search.signposts import structured_leads
            ranked = rank_answer(clean_query, batch.documents, batch.library, batch.paths)
            payload["leads"] = structured_leads(ranked)
            payload["lead_mode"] = "hybrid" if ranked.dense_used else "lexical"
            _optional_leads(payload, record_repo, batch.documents, ranked, req, card_rows)
        if session is not None and not pages_only:
            capture_cards()
            known_concepts = (
                set(prepared_context.concepts)
                if record_repo is None and prepared_context is not None else None
            )
            _study_hit_cards(
                ctx, record_repo, session, payload, rows=card_rows, query_terms=terms,
                known_concepts=known_concepts,
            )
        if pages is not None:
            for hit in payload.get("hits", []):
                pages.add((str(hit["sha256"]), int(hit["page"])))
        if req.get("compact"):
            # R3E-01: the same answer in the research-facing presentation; cards
            # and the study summary above travel through unchanged.
            payload = compact_search_payload(payload)
        elif projection == "agent":
            payload = agent_search_payload(payload)

        return Result(payload)

    def finalize_observations() -> None:
        _validate_search_observations(batch.observations)
        if publish_prepared is not None:
            fingerprint, context_data, concepts, parent_digest = publish_prepared
            save_prepared_search_context(
                root,
                expected_fingerprint=fingerprint,
                data=context_data,
                expected_parent_digest=parent_digest,
            )
            save_prepared_concepts(root, concepts)

    if not hypotheses:
        result = one(clean_query)
        finalize_observations()
        return result
    items = []
    owners: dict[tuple[str, int], list[int]] = {}
    views = []
    with (closing(ranking) if ranking is not None else nullcontext()):
        for number, query in enumerate(queries, 1):
            keys: set[tuple[str, int]] = set()
            try:
                answer = one(query, keys)
            except ObservationsChanged:
                # A shared observation conflict invalidates the batch, not
                # merely this item. Let the invocation retry or refuse it.
                raise
            except (OSError, ReadingStoreError, WriteRefused) as exc:
                error = {"code": getattr(exc, "site", None) or "search-unavailable"}
                items.append({"id": number, "error": error})
                views.append({"error": error})
                continue
            items.append({"id": number, "result": answer.payload})
            views.append(answer.text_view)
            for key in keys:
                owners.setdefault(key, []).append(number)
    finalize_observations()
    shared = [
        {"document": sha, "page": page, "shared_with_hypothesis": ids}
        for (sha, page), ids in sorted(owners.items()) if len(ids) > 1
    ]
    payload = {"snapshot_id": snapshot_val, "items": items, "shared_pages": shared}
    if pages_only:
        payload["pages_only"] = True
    return Result(
        payload,
        text_view={"hypotheses": views, "shared_pages": shared}
        if req.get("reply") and not req.get("json") else None,
    )


def _validate_search_observations(observations) -> None:
    from learning_os.store.materials.retrieval_contract import active_lifecycle
    from learning_os.store.materials.search_index import ObservationsChanged

    with timed_phase("material/final_validation"):
        current = observations.validate()
    collector = active_lifecycle()
    if collector is not None:
        collector.count("material/validation_stats", observations.final_stat_calls)
        collector.count("material/byte_hashes", observations.byte_hashes)
        collector.count("material/bytes_hashed", observations.bytes_hashed)
    if not current:
        raise ObservationsChanged("Material observations changed while searching.")


def _emit_search_lifecycle(phases: object) -> None:
    """Publish prose-free phase timings to the disposable diagnostics sink."""
    try:
        from learning_os.store.diagnostics.tracer import emit_event

        snapshot = phases.to_dict()  # type: ignore[attr-defined]
        phases_map = snapshot.get("phases")
        attrs: dict[str, object] = {
            "total_wall_ms": snapshot.get("total_wall"),
            "missing_phases": snapshot.get("missing_phases"),
        }
        if isinstance(phases_map, Mapping):
            for name, value in phases_map.items():
                attrs[f"phase:{name}"] = value
        counters = snapshot.get("counters")
        if isinstance(counters, Mapping):
            attrs.update({f"count:{name}": value for name, value in counters.items()})
        emit_event("retrieval.lifecycle", stage="material.search", attrs=attrs)
    except Exception:
        return


@register("material.search", kind="query", text=material_search_text, effects=OperationEffects.READ)
def material_search(ctx: OpContext, req: dict) -> Result:
    """Search local learning materials and return bounded candidate references.

    Actual CLI/broker calls always collect the frozen phase vocabulary and
    publish prose-free timings; an enclosing lifecycle timer keeps ownership
    of the collector (never double-counting nested phases).
    """
    from learning_os.store.materials.retrieval_state import active_lifecycle
    from learning_os.store.materials.search_index import SearchBatch

    active = active_lifecycle()
    with (lifecycle_timer() if active is None else nullcontext(active)) as phases:
        try:
            try:
                with closing(SearchBatch()) as batch:
                    result = _material_search_impl(ctx, req, batch)
            except ObservationsChanged:
                if req.get("expected_observations") is not None:
                    raise
                phases.count("material/retries", 1)
                with closing(SearchBatch()) as batch:
                    result = _material_search_impl(replace(ctx), req, batch)
        except ObservationsChanged as exc:
            exc.site = "material.search.observations-changed"
            raise
    if active is None:
        _emit_search_lifecycle(phases)
    return result


_MANIFEST_TOP_KEYS = frozenset({"schema_version", "captured", "totals", "files"})
_MANIFEST_ENTRY_KEYS = frozenset({"size", "sha256"})
_MANIFEST_TOTAL_KEYS = frozenset({"files", "bytes"})
_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_YYYY_MM_DD = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _load_manifest_input(ctx: OpContext, req: dict) -> dict:
    record = req.get("record")
    if record is not None:
        if not isinstance(record, dict):
            raise WriteRefused(
                "materials manifest record must be a mapping",
                site="materials.manifest.sync.bad-record",
                prefixed=True,
                exit_code=2,
            )
        return record
    file_name = req.get("file")
    if not isinstance(file_name, str) or not file_name:
        raise WriteRefused(
            "materials manifest --file or --record is required",
            site="materials.manifest.sync.bad-file",
            prefixed=True,
            exit_code=2,
        )
    if file_name == "-":
        raw_text = sys.stdin.read()
    else:
        path = Path(file_name).expanduser()
        if path.is_symlink() or not path.is_file():
            raise WriteRefused(
                f"materials manifest file not found: {file_name}",
                site="materials.manifest.sync.bad-file",
                prefixed=True,
                exit_code=2,
            )
        try:
            raw_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise WriteRefused(
                f"cannot read materials manifest file {file_name}: {exc}",
                site="materials.manifest.sync.bad-file",
                prefixed=True,
                exit_code=2,
            ) from exc
    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise WriteRefused(
            f"invalid materials manifest YAML: {exc}",
            site="materials.manifest.sync.bad-yaml",
            prefixed=True,
            exit_code=2,
        ) from exc
    if not isinstance(parsed, dict):
        raise WriteRefused(
            "materials manifest record must be a mapping",
            site="materials.manifest.sync.bad-record",
            prefixed=True,
            exit_code=2,
        )
    return parsed


def _validated_manifest_record(ctx: OpContext, record: dict) -> dict:
    def _bad(message: str) -> WriteRefused:
        return WriteRefused(
            message,
            site="materials.manifest.sync.bad-record",
            prefixed=True,
            exit_code=2,
        )

    unknown = sorted(set(record) - _MANIFEST_TOP_KEYS)
    missing = sorted(_MANIFEST_TOP_KEYS - set(record))
    if unknown or missing:
        parts = []
        if unknown:
            parts.append(f"unknown keys: {', '.join(unknown)}")
        if missing:
            parts.append(f"missing keys: {', '.join(missing)}")
        raise _bad("materials manifest has invalid fields: " + "; ".join(parts))

    version = record["schema_version"]
    if isinstance(version, bool) or version != 1:
        raise _bad("materials manifest schema_version must equal 1")

    captured = record["captured"]
    if isinstance(captured, _dt.date) and not isinstance(captured, _dt.datetime):
        captured = captured.isoformat()
    elif not isinstance(captured, str) or not _YYYY_MM_DD.fullmatch(captured):
        raise _bad("materials manifest captured must be a YYYY-MM-DD date string")
    try:
        _dt.date.fromisoformat(captured)
    except ValueError as exc:
        raise _bad(f"materials manifest captured is not a valid date: {captured!r}") from exc

    totals = record["totals"]
    if not isinstance(totals, dict) or set(totals) != _MANIFEST_TOTAL_KEYS:
        raise _bad("materials manifest totals must map exactly files and bytes")
    total_files = totals["files"]
    total_bytes = totals["bytes"]
    if isinstance(total_files, bool) or not isinstance(total_files, int) or total_files < 0:
        raise _bad("materials manifest totals.files must be a non-negative integer")
    if isinstance(total_bytes, bool) or not isinstance(total_bytes, int) or total_bytes < 0:
        raise _bad("materials manifest totals.bytes must be a non-negative integer")

    files = record["files"]
    if not isinstance(files, dict):
        raise _bad("materials manifest files must be a mapping")
    normalized_files: dict[str, dict[str, object]] = {}
    measured_bytes = 0
    for rel, row in files.items():
        if not isinstance(rel, str):
            raise _bad("materials manifest file keys must be strings")
        try:
            normalized_rel = normalize_relative_path(rel)
        except WriteScopeError as exc:
            raise _bad(f"invalid materials manifest path {rel!r}: {exc}") from exc
        if normalized_rel != rel:
            raise _bad(f"materials manifest path must be normalized POSIX relative: {rel!r}")
        if not isinstance(row, dict) or set(row) != _MANIFEST_ENTRY_KEYS:
            raise _bad(f"materials manifest entry {rel!r} must carry size and sha256")
        size = row["size"]
        digest = row["sha256"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise _bad(f"materials manifest entry {rel!r} size must be a non-negative integer")
        if not isinstance(digest, str) or not _HEX_SHA256.match(digest):
            raise _bad(f"materials manifest entry {rel!r} sha256 must be 64 lowercase hex")
        normalized_files[normalized_rel] = {"size": size, "sha256": digest}
        measured_bytes += size

    if total_files != len(normalized_files) or total_bytes != measured_bytes:
        raise _bad(
            "materials manifest totals disagree with files entries "
            f"(declared {total_files}/{total_bytes}, measured {len(normalized_files)}/{measured_bytes})"
        )
    return {
        "schema_version": 1,
        "captured": captured,
        "totals": {"files": total_files, "bytes": total_bytes},
        "files": normalized_files,
    }


_CHECKED_WORDS_RE = re.compile(r'^- \*\*Checked:\*\*.*?\bwords "([^"]+)"', re.M)
_OMIT_EARLIER_PAGE = object()


def _stored_word_sources(repo) -> dict[str, list[tuple[str, int, str]]]:
    """Pages that notes and connections rest on: (sha256, page, words) by relpath.

    Only the first page of a note's range carries words; the others are named alone.
    """
    out: dict[str, list[tuple[str, int, str]]] = {}
    for note in sorted(repo.notes.values(), key=lambda row: row.id):
        binding = note.meta.get("material_analysis")
        if not isinstance(binding, dict):
            continue
        material = binding.get("material")
        digest = str(binding.get("recorded_source_digest") or "").removeprefix("sha256:")
        inspected = binding.get("inspected_range")
        page = inspected.get("start") if isinstance(inspected, dict) else None
        match = _CHECKED_WORDS_RE.search(note.body or "")
        if (
            isinstance(material, str) and _HEX_SHA256.fullmatch(digest)
            and isinstance(page, int) and not isinstance(page, bool) and page >= 1
            and match is not None and match.group(1).strip()
        ):
            out.setdefault(material, []).append(
                (digest.lower(), page, match.group(1).strip())
            )
            end = inspected.get("end") if isinstance(inspected, dict) else None
            if isinstance(end, int) and not isinstance(end, bool):
                out[material] += [(digest.lower(), more, "") for more in range(page + 1, end + 1)]
    for row in repo.relations:
        evidence = row.get("evidence") if isinstance(row, dict) else None
        if not isinstance(evidence, list):
            continue
        for binding in evidence:
            if not isinstance(binding, dict):
                continue
            material = binding.get("material_relpath")
            digest = str(binding.get("file_sha256") or "").removeprefix("sha256:")
            page = binding.get("page")
            quote = binding.get("quote")
            if (
                isinstance(material, str) and _HEX_SHA256.fullmatch(digest)
                and isinstance(page, int) and not isinstance(page, bool) and page >= 1
                and isinstance(quote, str) and quote.strip()
            ):
                out.setdefault(material, []).append(
                    (digest.lower(), page, quote.strip())
                )
    return out


def _relocated_page(words: set[str], pages: list[str]) -> object:
    """One new page, None when none of the words is found, or OMIT for the rest."""
    found: list[list[int]] = []
    for word in sorted(word for word in words if word):
        hits = [
            index + 1
            for index, page_text in enumerate(pages)
            if quote_on_page(word, page_text)
        ]
        found.append(hits)
    if not found:
        return _OMIT_EARLIER_PAGE
    if all(not hits for hits in found):
        return None
    if any(not hits for hits in found):
        return _OMIT_EARLIER_PAGE
    union = {page for hits in found for page in hits}
    if len(union) == 1:
        return next(iter(union))
    return _OMIT_EARLIER_PAGE


def _read_new_material_pages(root: Path, relative: str) -> tuple[list[str], str]:
    materials_root = root.parent / "materials"
    try:
        _physical, handle = open_material_relpath(materials_root, relative)
    except MaterialPathError as exc:
        raise WriteRefused(
            f"materials file {relative!r} cannot be opened for relocation: {exc.message}",
            site="materials.manifest.sync.material-missing",
            prefixed=True,
            exit_code=2,
        ) from exc
    try:
        chunks: list[bytes] = []
        while chunk := os.read(handle, 1 << 20):
            chunks.append(chunk)
    finally:
        os.close(handle)
    content = b"".join(chunks)
    digest = hashlib.sha256(content).hexdigest()
    pages = pdf_layout_pages(content)
    if pages is None:
        raise WriteRefused(
            f"materials file {relative!r} could not be read with pdftotext",
            site="materials.manifest.sync.pdftotext",
            prefixed=True,
            exit_code=2,
        )
    return pages, digest


def _recompute_earlier_rows(
    root: Path,
    entries: list[tuple[str, int, str]],
    old_earlier_list: list[dict],
    old_sha: str,
    new_sha: str,
    captured: str,
    rel: str,
    new_pages_cache: dict[str, list[str]],
    old_texts: Callable[[str], Mapping[int, str]],
) -> list[dict]:
    rows = [dict(row) for row in old_earlier_list]
    if not any(row.get("sha256") == old_sha for row in rows):
        rows = [*rows, {"sha256": old_sha, "date": captured, "pages": {}}]
    if not entries:
        for row in rows:
            row["pages"] = {}
        return rows
    pages = new_pages_cache.get(rel)
    if pages is None:
        pages, observed = _read_new_material_pages(root, rel)
        if observed != new_sha:
            raise WriteRefused(
                f"materials file {rel!r} on disk hashes to {observed}, "
                f"not the listed {new_sha}",
                site="materials.manifest.sync.file-changed",
                prefixed=True,
                exit_code=2,
            )
        new_pages_cache[rel] = pages
    for row in rows:
        version = str(row.get("sha256"))
        version_entries = [entry for entry in entries if entry[0] == version]
        pages_map: dict[str, int | None] = {}
        if version_entries:
            by_page: dict[int, set[str]] = {}
            for _version, page, words in version_entries:
                by_page.setdefault(page, set()).add(words)
            # The old text is still in the cache or the index when a file is replaced; the
            # stored words are what is left of it later.
            moved = moved_pages(old_texts(version), dict(enumerate(pages, 1)), by_page)
            for page in sorted(by_page):
                placed = moved.get(page) or _relocated_page(by_page[page], pages)
                if placed is not _OMIT_EARLIER_PAGE:
                    pages_map[str(page)] = placed  # type: ignore[assignment]
        row["pages"] = pages_map
    return rows


def _with_earlier_fingerprints(root: Path, repo, normalized: dict) -> dict:
    """Keep and recompute manifest ``earlier`` relocation maps (STEP-3 decision 17).

    A version carried across a same-path replacement is updated from its
    stored words.  A pure move keeps its earlier maps, and a move combined
    with a replacement (path changed and bytes changed in one sync) is
    recognised from the stored words when exactly one new file carries them.
    """
    manifest_path = root / "records" / "materials-manifest.yaml"
    old_files: dict[str, object] = {}
    try:
        if manifest_path.is_file() and not manifest_path.is_symlink():
            old = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            if isinstance(old, dict) and isinstance(old.get("files"), dict):
                old_files = old["files"]
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        old_files = {}
    for rel, entry in old_files.items():
        if not isinstance(entry, dict):
            continue
        old_earlier = entry.get("earlier")
        if old_earlier is not None:
            problems = earlier_problems(old_earlier)
            if problems:
                raise WriteRefused(
                    f"stored materials manifest entry {rel!r} has invalid earlier data: "
                    + "; ".join(problems),
                    site="materials.manifest.sync.bad-existing",
                    prefixed=True,
                    exit_code=2,
                )
    sources: dict[str, list[tuple[str, int, str]]] | None = None
    old_texts = MaterialResolver(root, repo).all_page_texts
    new_files: dict[str, object] = {}
    new_pages_cache: dict[str, list[str]] = {}
    consumed_old: set[str] = set()
    for rel, row in normalized["files"].items():
        new_row = dict(row)
        old_entry = old_files.get(rel)
        if isinstance(old_entry, dict):
            consumed_old.add(rel)
            old_earlier_list = (
                [dict(cast_earlier) for cast_earlier in old_entry.get("earlier")]
                if isinstance(old_entry.get("earlier"), list) else []
            )
            old_sha = old_entry.get("sha256")
            if (
                isinstance(old_sha, str) and _HEX_SHA256.fullmatch(old_sha)
                and old_sha != new_row["sha256"]
            ):
                if sources is None:
                    sources = _stored_word_sources(repo)
                new_row["earlier"] = _recompute_earlier_rows(
                    root, sources.get(rel, []), old_earlier_list,
                    old_sha, str(new_row["sha256"]), normalized["captured"],
                    rel, new_pages_cache, old_texts,
                )
            elif old_earlier_list:
                new_row["earlier"] = old_earlier_list
        new_files[rel] = new_row

    old_missing = sorted(
        rel for rel, entry in old_files.items()
        if rel not in normalized["files"] and isinstance(entry, dict)
    )
    new_unmatched = sorted(
        rel for rel in normalized["files"] if rel not in old_files
    )
    # Pure moves: the unchanged digest identifies the moved file.
    pure_moves: dict[str, str] = {}
    for new_rel in new_unmatched:
        new_sha = str((new_files[new_rel] or {}).get("sha256", ""))
        matches = [
            old_rel for old_rel in old_missing
            if old_rel not in consumed_old
            and isinstance(old_files.get(old_rel), dict)
            and str((old_files[old_rel] or {}).get("sha256", "")) == new_sha
            and _HEX_SHA256.fullmatch(new_sha)
        ]
        if len(matches) == 1:
            pure_moves[new_rel] = matches[0]
    for new_rel, old_rel in pure_moves.items():
        old_entry = old_files.get(old_rel)
        if not isinstance(old_entry, dict):
            continue
        old_earlier_list = old_entry.get("earlier")
        if isinstance(old_earlier_list, list) and old_earlier_list:
            new_row = dict(cast(dict[str, object], new_files[new_rel]))
            new_row["earlier"] = [dict(row) for row in old_earlier_list]
            new_files[new_rel] = new_row
        consumed_old.add(old_rel)
    # Move combined with a replacement: the stored words identify the moved
    # file when exactly one new path carries them.
    remaining_new = [
        rel for rel in new_unmatched
        if rel not in pure_moves
    ]
    remaining_old = [
        rel for rel in old_missing
        if rel not in consumed_old
    ]
    if remaining_new and remaining_old:
        if sources is None:
            sources = _stored_word_sources(repo)
        pairs: list[tuple[str, str, list[str]]] = []
        for new_rel in remaining_new:
            new_sha = str((new_files[new_rel] or {}).get("sha256", ""))
            candidates: list[tuple[str, list[str]]] = []
            pages: list[str] | None = None
            for old_rel in remaining_old:
                old_entry = old_files.get(old_rel)
                if not isinstance(old_entry, dict):
                    continue
                old_sha = str(old_entry.get("sha256", ""))
                entries = [
                    entry for entry in sources.get(old_rel, [])
                    if entry[0] == old_sha
                ]
                if not entries:
                    continue
                if pages is None:
                    try:
                        pages, observed = _read_new_material_pages(root, new_rel)
                    except WriteRefused:
                        break
                    if observed != new_sha:
                        raise WriteRefused(
                            f"materials file {new_rel!r} on disk hashes to {observed}, "
                            f"not the listed {new_sha}",
                            site="materials.manifest.sync.file-changed",
                            prefixed=True,
                            exit_code=2,
                        )
                by_page: dict[int, set[str]] = {}
                for _version, page, words in entries:
                    by_page.setdefault(page, set()).add(words)
                found_any = False
                for page_words in by_page.values():
                    placed = _relocated_page(page_words, pages)
                    if isinstance(placed, int):
                        found_any = True
                        break
                if found_any:
                    candidates.append((old_rel, pages))
            if len(candidates) == 1:
                old_rel, pages = candidates[0]
                pairs.append((new_rel, old_rel, pages))
        # Require one-to-one pairing: ambiguity keeps the old entry untouched.
        old_counts: dict[str, int] = {}
        for _new_rel, old_rel, _pages in pairs:
            old_counts[old_rel] = old_counts.get(old_rel, 0) + 1
        for new_rel, old_rel, pages in pairs:
            if old_counts[old_rel] != 1:
                continue
            old_entry = old_files.get(old_rel)
            if not isinstance(old_entry, dict):
                continue
            old_sha = old_entry.get("sha256")
            if not isinstance(old_sha, str) or not _HEX_SHA256.fullmatch(old_sha):
                continue
            old_earlier_list = (
                [dict(row) for row in old_entry.get("earlier")]
                if isinstance(old_entry.get("earlier"), list) else []
            )
            new_row = dict(cast(dict[str, object], new_files[new_rel]))
            entries = sources.get(old_rel, [])
            new_row["earlier"] = _recompute_earlier_rows(
                root, entries, old_earlier_list, old_sha,
                str(new_row["sha256"]), normalized["captured"],
                new_rel, {new_rel: pages}, old_texts,
            )
            new_files[new_rel] = new_row
    return {**normalized, "files": new_files}


@register(
    "materials.manifest.sync",
    kind="command",
    render_check=_render_creation_check,
    effects=OperationEffects.CANONICAL_WRITE,
)
def materials_manifest_sync(ctx: OpContext, req: dict) -> Result:
    """Commit the external materials inventory atomically to records/materials-manifest.yaml."""
    root = ctx.root
    normalized = _validated_manifest_record(ctx, _load_manifest_input(ctx, req))
    target = root / "records" / "materials-manifest.yaml"
    rendered_manifest = _with_earlier_fingerprints(root, ctx.repo(), normalized)
    rendered = render_manifest(rendered_manifest)
    artifact = "file:records/materials-manifest.yaml"

    if req.get("check"):
        expected_revisions = {artifact: artifact_revision(root, artifact)}
        prepared = {
            "ok": True,
            "check": True,
            "mode": "check",
            "capability": "materials.manifest.sync",
            "manifest_path": "records/materials-manifest.yaml",
            "files": normalized["totals"]["files"],
            "bytes": normalized["totals"]["bytes"],
            "captured": normalized["captured"],
            "gateway_envelope": prepare_review_envelope(
                "materials.manifest.sync",
                {"record": normalized},
                ctx.snapshot_id(),
                expected_revisions,
            ),
        }
        return Result(
            prepared,
            proposal=TransactionProposal(
                capability="materials.manifest.sync",
                writes={target: rendered},
                artifact_ids=[artifact],
                expected_revisions=expected_revisions,
            ),
        )

    try:
        expected_revisions = parse_expected_revisions(req.get("expected_revision"))
    except ValueError as exc:
        raise WriteRefused(
            str(exc),
            site="materials.manifest.sync.bad-expected-revision",
            prefixed=True,
            exit_code=2,
        ) from exc

    applied_payload = {
        "ok": True,
        "mode": "apply",
        "manifest_path": "records/materials-manifest.yaml",
        "files": normalized["totals"]["files"],
        "bytes": normalized["totals"]["bytes"],
        "captured": normalized["captured"],
    }
    return Result(
        ResponsePayload({"ok": True}, applied_payload, confirmation="merge"),
        proposal=TransactionProposal(
            capability="materials.manifest.sync",
            writes={target: rendered},
            artifact_ids=[artifact],
            expected_revisions=expected_revisions,
        ),
    )

