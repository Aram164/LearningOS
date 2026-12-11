"""Assemble bounded research context from the independent read owners."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import cast

from learning_os.app.context import OpContext
from learning_os.app.handlers.research import _broker_delegation_scope, _observation_rows
from learning_os.app.proposal import Result
from learning_os.app.registry import OperationEffects, register
from learning_os.derive.claim_epistemics import claim_status, inventory_freshness
from learning_os.derive.concept_graph import Neighbourhood, neighbourhood, seeds_in_text
from learning_os.domain.failures import NotFound, OutOfScope, WriteRefused
from learning_os.domain.note_claims import claim_anchors, note_claims
from learning_os.domain.snapshot import Repo
from learning_os.store import observations
from learning_os.store.contracts.gateway import current_research_broker
from learning_os.store.materials.search_index import (
    MAX_QUERY_TERMS,
    _content_words,
    execute_search,
    material_source_index,
    normalize_query_terms,
)
from learning_os.store.private_journal import canonical_json_bytes

_LIMIT = 8
_BUDGET_DEFAULT = 6000
_DENIED_SITE = "research.context.workspace-not-delegated"
_OBSERVATION_FIELDS = (
    "observation_id", "workspace_id", "source_ids", "claim_support", "semantic_review",
    "lifecycle_state", "canonical_status", "material_freshness", "snippet_locator",
)
_CLAIM_STATUS_FIELDS = (
    "anchor_verification", "material_freshness", "scientific_support", "assessor_kind",
    "semantic_review",
)


def _overlap(terms: set[str], text: str) -> float:
    return len(terms.intersection(normalize_query_terms(text))) / len(terms)


def _passages(
    ctx: OpContext, repo: Repo, query: str, unit: str | None, source: str | None,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    result = execute_search(ctx.root, query, limit=_LIMIT, unit_id=unit, repo=repo, source_id=source)
    answer = result.to_dict()
    items: list[dict[str, object]] = []
    owners = material_source_index(repo) if result.hits else {}
    for hit in result.hits:
        material = str(hit["material"])
        quoted_path = re.sub(r'([\\`"$])', r"\\\1", material)
        section = cast("Mapping[str, object] | None", hit.get("section"))
        items.append({
            "rank": hit["rank"],
            "source_ids": owners.get(material, []),
            "material": material,
            "sha256": hit["sha256"],
            "page": hit["page"],
            "span_pages": hit["span_pages"],
            "section_title": section.get("title") if section else None,
            "snippet": str(hit["snippet"])[:300],
            "blocks": hit["blocks"],
            "block_attribution": hit["block_attribution"],
            "follow_up": (
                f'material-span --material "{quoted_path}" --pages "pdf p. {hit["page"]}"'
                f' --extract --layout --file-sha256 {hit["sha256"]}'
            ),
        })
    return {
        "status": result.status,
        "reason": result.reason,
        "scope": result.scope,
        "structure_coverage": result.structure_coverage,
        "retrieval_mode": answer.get("retrieval_mode", "lexical"),
        "semantic_index_status": answer.get("semantic_index_status", "not-requested"),
        "items": items,
    }, items


def _observations(
    ctx: OpContext,
    repo: Repo,
    terms: set[str],
    allowed_workspaces: set[str] | None,
    workspace: str | None,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    state, rows, _, _ = _observation_rows(
        ctx, repo, allowed_workspaces=allowed_workspaces, ws_filter=workspace,
        include_archived=False,
    )
    ranked: list[tuple[float, str, dict[str, object]]] = []
    for row in rows:
        text = " ".join([
            str(row["statement"]), str(row["_limitations"]),
            *cast("list[str]", row["concepts"]), *cast("list[str]", row["source_ids"]),
        ])
        score = _overlap(terms, text)
        if score:
            ranked.append((-score, str(row["observation_id"]), row))
    ranked.sort(key=lambda hit: hit[:2])
    items = [
        {**{key: row[key] for key in _OBSERVATION_FIELDS}, "statement": str(row["statement"])[:300]}
        for _, _, row in ranked[:_LIMIT]
    ]
    return {
        "store_available": state != "absent",
        "recovery_pending": state == "recovery-required",
        "allowed_workspaces": sorted(allowed_workspaces) if allowed_workspaces is not None else None,
        "workspace": workspace,
        "items": items,
    }, items


def _conflicts(repo: Repo) -> dict[tuple[str, str], list[dict[str, object]]]:
    conflicts: dict[tuple[str, str], list[dict[str, object]]] = {}
    for note_id, note in sorted(repo.notes.items()):
        refs = note.meta.get("claim_refs")
        for ref in refs if isinstance(refs, list) else []:
            if not isinstance(ref, Mapping) or ref.get("relation") != "contradicts":
                continue
            if ref.get("note_id") == note_id:
                continue
            target_note, target_claim = ref.get("note_id"), ref.get("claim_id")
            if not isinstance(target_note, str) or not isinstance(target_claim, str):
                continue
            target = target_note, target_claim
            conflicts.setdefault(target, []).append({**ref, "referring_note_id": note_id})
    return conflicts


def _claims(
    repo: Repo, terms: set[str], workspace: str | None,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    ranked: list[tuple[float, str, str, str, list[str], Mapping[str, object]]] = []
    uncontexted = 0
    for note_id, note in sorted(repo.notes.items()):
        claims = note_claims(note.meta)
        if not claims:
            continue
        raw_contexts = note.meta.get("contexts")
        contexts = [item for item in raw_contexts if isinstance(item, str)] if isinstance(raw_contexts, list) else []
        if not contexts:
            uncontexted += 1
        if workspace is not None and workspace not in contexts:
            continue
        title = str(note.meta.get("title") or note_id)
        for claim in claims:
            claim_id, statement = claim.get("claim_id"), claim.get("statement")
            if not isinstance(claim_id, str) or not isinstance(statement, str):
                continue
            score = _overlap(terms, f"{statement} {title}")
            if score:
                ranked.append((-score, claim_id, note_id, title, contexts, claim))
    ranked.sort(key=lambda hit: hit[:3])
    conflicts = _conflicts(repo) if ranked else {}
    items: list[dict[str, object]] = []
    for _, claim_id, note_id, title, contexts, claim in ranked[:_LIMIT]:
        fresh = [inventory_freshness(repo, anchor) for anchor in claim_anchors(claim)]
        status = claim_status(repo.notes[note_id].meta, claim, freshness=fresh)
        items.append({
            "note_id": note_id,
            "note_title": title,
            "contexts": contexts,
            "claim_id": claim_id,
            "statement": str(claim["statement"])[:300],
            "status": {key: status[key] for key in _CLAIM_STATUS_FIELDS},
            "conflicts": conflicts.get((note_id, claim_id), []),
            "follow_up": f"claim-check --note {note_id}",
        })
    return {"uncontexted_claim_notes": uncontexted, "items": items}, items


def _apply_budget(
    payload: dict[str, object],
    passages: list[dict[str, object]],
    private: list[dict[str, object]],
    claims: list[dict[str, object]],
    graph: Neighbourhood,
    chars: int,
) -> None:
    ordered = {"claims": claims, "observations": private, "passages": passages}
    omitted = {**dict.fromkeys(ordered, 0), "neighbourhood_nodes": 0}
    budget = {"chars": chars, "used": 0, "omitted": omitted}
    payload["budget"] = budget
    while True:
        payload["concept_neighbourhood"] = graph.to_dict()
        payload["next_commands"] = list(dict.fromkeys(
            str(item["follow_up"]) for item in [*passages, *claims]
        ))[:5]
        budget["used"] = 0
        size = len(canonical_json_bytes(payload))
        while size != budget["used"]:
            budget["used"] = size
            size = len(canonical_json_bytes(payload))
        if size <= chars:
            return
        largest = max(ordered, key=lambda bucket: len(ordered[bucket]))
        if ordered[largest]:
            ordered[largest].pop()
            omitted[largest] += 1
        elif graph.paths:
            removed = graph.nodes.pop()["concept_id"]
            graph.paths.pop()
            graph.edges = [edge for edge in graph.edges if removed not in (edge["from"], edge["to"])]
            graph.truncated = True
            omitted["neighbourhood_nodes"] += 1
        else:
            # Mandatory context and explicit seeds can themselves exceed the budget.
            return


@register("research.context", kind="query", lock="shared", effects=OperationEffects.READ)
def research_context(ctx: OpContext, req: dict[str, object]) -> Result:
    query = req.get("query")
    if not isinstance(query, str) or not query.strip():
        raise WriteRefused("query must not be blank", site="research.context.empty-query", exit_code=2)
    normalized = normalize_query_terms(query)
    if len(query) > 500 or len(normalized) > MAX_QUERY_TERMS:
        raise WriteRefused(
            f"query must contain at most 500 characters and {MAX_QUERY_TERMS} terms",
            site="research.context.query-too-long",
            exit_code=2,
        )
    if not normalized:
        raise WriteRefused("query has no searchable terms", site="research.context.empty-query", exit_code=2)
    budget = req.get("budget_chars", _BUDGET_DEFAULT)
    if type(budget) is not int or not 1000 <= budget <= 20000:
        raise WriteRefused(
            "budget_chars must be an integer in 1000..20000",
            site="research.context.bad-budget",
            exit_code=2,
        )

    repo = ctx.repo()
    source = cast("str | None", req.get("source"))
    unit = cast("str | None", req.get("unit"))
    workspace = cast("str | None", req.get("workspace"))
    concept = cast("str | None", req.get("concept"))
    if source is not None and source not in repo.sources:
        raise NotFound("source", source, repo.sources, site="research.context.unknown-source", exit_code=2)
    if unit is not None and unit not in repo.units:
        raise NotFound("unit", unit, repo.units, site="research.context.unknown-unit", exit_code=2)
    if workspace is not None and workspace not in repo.workspaces:
        raise NotFound(
            "workspace", workspace, repo.workspaces, site="research.context.unknown-workspace", exit_code=2,
        )
    if concept is not None and concept not in repo.concepts:
        raise NotFound(
            "concept", concept, repo.concepts, site="research.context.unknown-concept", exit_code=2,
        )
    allowed_workspaces = _broker_delegation_scope(
        ctx.root, current_research_broker(), now=observations.now(), denied_site=_DENIED_SITE,
    )
    if workspace is not None and allowed_workspaces is not None and workspace not in allowed_workspaces:
        raise OutOfScope(
            f"workspace {workspace!r} is outside research broker allowed_workspaces",
            site="research.context.workspace-not-delegated",
            exit_code=2,
        )

    terms = set(_content_words(normalized))
    primary, passages = _passages(ctx, repo, query, unit, source)
    private, observation_items = _observations(ctx, repo, terms, allowed_workspaces, workspace)
    canonical, claims = _claims(repo, terms, workspace)
    seeds = [concept] if concept is not None else []
    seeds.extend(seeds_in_text(repo.concepts, query))
    graph = neighbourhood(repo.relations, seeds)
    payload = {
        "schema_version": 1,
        "contract": "research-context-v1",
        "status": "ok",
        "query": query,
        "snapshot_id": ctx.snapshot_id(),
        "primary_material_passages": primary,
        "private_research_observations": private,
        "canonical_notes_and_claims": canonical,
        "coverage_note": (
            "buckets are separate epistemic sources; similarity and graph neighbours are never "
            "evidence of support"
        ),
    }
    _apply_budget(payload, passages, observation_items, claims, graph, budget)
    return Result(payload)
