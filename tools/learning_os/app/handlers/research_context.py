"""Assemble bounded research context from the independent read owners."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from typing import TypedDict, cast

from learning_os.app.context import OpContext
from learning_os.app.handlers.claims import ref_status
from learning_os.app.handlers.research import (
    broker_delegation_scope,
    observation_rows_with_status,
    qualified_statement,
)
from learning_os.app.proposal import Result
from learning_os.app.registry import OperationEffects, register
from learning_os.derive.claim_epistemics import claim_status, inventory_freshness
from learning_os.derive.concept_graph import Neighbourhood, neighbourhood, seeds_in_text
from learning_os.derive.retention import comparable_notes
from learning_os.domain.failures import NotFound, OutOfScope, WriteRefused
from learning_os.domain.note_claims import claim_anchors, note_claims
from learning_os.domain.snapshot import Repo
from learning_os.store import observations
from learning_os.store.contracts.gateway import current_research_broker
from learning_os.store.materials.presentation import compact_coverage, compact_freshness
from learning_os.store.materials.research_store import (
    ResearchCorruptRecordError,
    ResearchStoreError,
)
from learning_os.store.materials.search_index import (
    MAX_QUERY_TERMS,
    PageGuide,
    RetrievalMode,
    content_words,
    execute_search,
    normalize_query_terms,
)
from learning_os.store.private_journal import canonical_json_bytes

_LIMIT = 8
_BUDGET_DEFAULT = 6000
_TEXT_CHARS = 300
_MODES: tuple[RetrievalMode, ...] = ("lexical", "semantic", "hybrid")
_CONDITIONS_BYTES = 600
# RECE 2c policy B: a v2 statement unit is delivered whole up to this many serialized bytes
# (real observations measured 1,570-2,168 B on 2026-12-15; v1's 300/600/300 caps cut all of them).
QUALIFIED_UNIT_BYTES = 2500
CONTRACT_V1 = "research-context-v1"
CONTRACT_V2 = "research-context-v2"
CONTRACT_V3 = "research-context-v3"
# RECE 2a: the retrieval owners a v2 request may select; an unselected owner never runs.
CATEGORIES = ("passages", "observations", "claims", "concepts")
_DENIED_SITE = "research.context.workspace-not-delegated"
_OBSERVATION_FIELDS = (
    "observation_id", "workspace_id", "source_ids", "claim_support", "semantic_review",
    "lifecycle_state", "canonical_status", "material_freshness", "snippet_locator",
)
_CLAIM_STATUS_FIELDS = (
    "anchor_verification", "material_freshness", "scientific_support", "assessor_kind",
    "semantic_review",
)
# F02: context never re-reads PDFs; claim-check --note does.
VERIFICATION_BASIS = "stored-admission-records-and-inventory-freshness"
COVERAGE_NOTE = (
    "buckets are separate epistemic sources; similarity and graph neighbours are never "
    "evidence of support. Claim status comes from stored admission records and inventory "
    "freshness, not from re-reading PDFs; run a claim's follow_up for live verification. "
    "An item with inspect_required lost statement or qualification text to the preview "
    "limits; read it in full before relying on it."
)
COVERAGE_NOTE_V2 = (
    "buckets are separate epistemic sources; similarity and graph neighbours are never "
    "evidence of support. Claim status comes from stored admission records and inventory "
    "freshness, not from re-reading PDFs; run a claim's follow_up for live verification. "
    "Each statement object carries its conditions and limitations; keep them with its text. "
    "A field named in statement.truncated is null, never cut: run the item's follow_up before "
    "relying on it."
)


class ResearchContextRequest(TypedDict):
    """The handler's request after validation: every field is typed, not cast."""

    query: str
    budget_chars: int
    source: str | None
    unit: str | None
    workspace: str | None
    concept: str | None
    mode: RetrievalMode | None
    qualified: bool
    page_guide: bool
    include: frozenset[str]


def _optional_str(req: dict[str, object], name: str) -> str | None:
    value = req.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise WriteRefused(
            f"{name} must be a string",
            site=f"research.context.bad-{name}",
            exit_code=2,
        )
    return value


def _parse_include(raw: object) -> frozenset[str] | None:
    """--include values, repeatable and comma-separated; ``None`` when not supplied."""
    if raw is None or raw == []:
        return None
    if not isinstance(raw, list) or not all(isinstance(value, str) for value in raw):
        raise WriteRefused("include must be a list of category names", site="research.context.bad-include", exit_code=2)
    parts = [part.strip() for value in raw for part in value.split(",")]
    unknown = sorted({part for part in parts if part not in CATEGORIES})
    if unknown or not parts:
        raise WriteRefused(
            f"include takes {', '.join(CATEGORIES)}; got {unknown or ['']}",
            site="research.context.bad-include",
            exit_code=2,
        )
    return frozenset(parts)


def _parse_request(req: dict[str, object]) -> ResearchContextRequest:
    """Validate the request once; the handler reads only typed fields afterwards."""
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
            "budget_chars must be an integer byte count in 1000..20000",
            site="research.context.bad-budget",
            exit_code=2,
        )
    raw_mode = req.get("mode")
    if raw_mode is None:
        mode: RetrievalMode | None = None
    elif isinstance(raw_mode, str) and raw_mode in _MODES:
        mode = raw_mode
    else:
        raise WriteRefused(
            "mode must be one of lexical, semantic, hybrid",
            site="research.context.bad-mode",
            exit_code=2,
        )
    include = _parse_include(req.get("include"))
    page_guide = req.get("page_guide", False) is True
    return ResearchContextRequest(
        query=query,
        budget_chars=budget,
        source=_optional_str(req, "source"),
        unit=_optional_str(req, "unit"),
        workspace=_optional_str(req, "workspace"),
        concept=_optional_str(req, "concept"),
        mode=mode,
        qualified=bool(req.get("qualified", False)) or include is not None or page_guide,
        page_guide=page_guide,
        include=include if include is not None else frozenset(CATEGORIES),
    )


def _overlap(terms: set[str], text: str) -> float:
    return len(terms.intersection(normalize_query_terms(text))) / len(terms)


def _preview(text: str, field: str, truncated: list[str]) -> str:
    if len(text) <= _TEXT_CHARS:
        return text
    truncated.append(field)
    return text[:_TEXT_CHARS]


def _qualified(statement: str, conditions: object, limitations: object) -> dict[str, object]:
    """F05: a statement preview with its qualifications, and what the preview cut."""
    truncated: list[str] = []
    preview = _preview(statement, "statement", truncated)
    kept: dict[str, object] | None = None
    if isinstance(conditions, Mapping) and conditions:
        kept = dict(conditions)
        if len(canonical_json_bytes(kept)) > _CONDITIONS_BYTES:
            kept = None
            truncated.append("conditions")
    limits = None
    if isinstance(limitations, str) and limitations:
        limits = _preview(limitations, "limitations", truncated)
    return {
        "statement": preview,
        "qualifications": {"conditions": kept, "limitations": limits},
        "truncated": truncated,
        "inspect_required": bool(truncated),
    }


def _passage_follow_up(reference: Mapping[str, object]) -> str:
    """F03: open the page through the path this search verified, pinned to its bytes."""
    quoted_path = re.sub(r'([\\`"$])', r"\\\1", str(reference["material"]))
    return (
        f'material-span --material "{quoted_path}" --pages "{reference["pages"]}"'
        f' --extract --compact --file-sha256 {reference["file_sha256"]}'
    )


def _passages(
    ctx: OpContext, repo: Repo, query: str, unit: str | None, source: str | None,
    mode: RetrievalMode | None, guide: list[PageGuide] | None = None,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    result = execute_search(
        ctx.root, query, limit=_LIMIT, unit_id=unit, repo=repo, source_id=source, mode=mode,
        page_guide=guide is not None,
    )
    if guide is not None:
        guide.extend(result.page_guide)
    answer = result.to_dict()
    items: list[dict[str, object]] = []
    for hit in result.hits:
        material = str(hit["material"])
        section = cast("Mapping[str, object] | None", hit.get("section"))
        reference = cast("Mapping[str, object] | None", hit.get("material_reference"))
        # Words of a scan help to find the page; they are never quoted as its text.
        origin = "[read by machine] " if hit.get("machine_read") else ""
        items.append({
            "rank": hit["rank"],
            "source_ids": result.source_owners.get(material, []),
            "material": material,
            "verified_material": str(reference["material"]) if reference else None,
            "navigation": "verified-path" if reference else "no-verified-path",
            "sha256": hit["sha256"],
            "page": hit["page"],
            "span_pages": hit["span_pages"],
            "section_title": section.get("title") if section else None,
            "snippet": (origin + str(hit["snippet"]))[:_TEXT_CHARS],
            "blocks": hit["blocks"],
            "block_attribution": hit["block_attribution"],
            "follow_up": _passage_follow_up(reference) if reference else None,
        })
    return {
        "status": result.status,
        "reason": result.reason,
        "scope": result.scope,
        "structure_coverage": result.structure_coverage,
        "retrieval_mode": answer.get("retrieval_mode", "lexical"),
        "semantic_index_status": answer.get("semantic_index_status", "not-requested"),
        **({"requested_mode": result.semantic["requested_mode"], "semantic": result.semantic}
           if result.semantic is not None else {}),
        "freshness": compact_freshness(answer),
        "coverage": compact_coverage(answer),
        "scan_truncated": answer.get("scan_truncated"),
        "items": items,
    }, items


def _observations(
    ctx: OpContext,
    repo: Repo,
    terms: set[str],
    allowed_workspaces: set[str] | None,
    workspace: str | None,
    qualified: bool = False,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    try:
        state, reason, rows, _, unreadable = observation_rows_with_status(
            ctx, repo, allowed_workspaces=allowed_workspaces, ws_filter=workspace,
            include_archived=False,
        )
    except ResearchCorruptRecordError as exc:
        state, reason, rows, unreadable = "corrupt", str(exc), [], 0
    except ResearchStoreError as exc:
        state, reason, rows, unreadable = "unavailable", str(exc), [], 0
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
    items = [_qualified_observation(row) for _, _, row in ranked[:_LIMIT]] if qualified else [
        {
            # RECE D5: the statement and its qualifications lead, so an agent that slices
            # or prints a prefix keeps them; locators and status follow.
            "observation_id": row["observation_id"],
            **_qualified(str(row["statement"]), row["_conditions"], row["_limitations"]),
            **{key: row[key] for key in _OBSERVATION_FIELDS if key != "observation_id"},
            "follow_up": f"research-inspect {row['observation_id']}",
        }
        for _, _, row in ranked[:_LIMIT]
    ]
    return {
        "store_available": state in {"available", "empty", "recovery-required"},
        "store_state": state,
        "store_reason": reason,
        "recovery_pending": state == "recovery-required",
        "unreadable_records": unreadable,
        "allowed_workspaces": sorted(allowed_workspaces) if allowed_workspaces is not None else None,
        "workspace": workspace,
        "items": items,
    }, items


def _qualified_observation(row: Mapping[str, object]) -> dict[str, object]:
    """research-context-v2 observation item: one D5 statement unit, compact follow-up."""
    unit = qualified_statement(
        str(row["statement"]), row["_conditions"], row["_limitations"], max_bytes=QUALIFIED_UNIT_BYTES,
    )
    return {
        "observation_id": row["observation_id"],
        "statement": unit,
        **{key: row[key] for key in _OBSERVATION_FIELDS if key != "observation_id"},
        "inspect_required": bool(unit["truncated"]),
        "follow_up": f"research-inspect {row['observation_id']} --compact",
    }


def _contradictions(
    repo: Repo, eligible: set[str] | None = None,
) -> dict[tuple[str, str], list[dict[str, object]]]:
    """Every cross-note contradicts reference, with R2's digest applicability (F01).

    A reference from a note that is no longer current (deprecated or superseded)
    is history even when its digest still matches: its ``status`` becomes
    ``historical`` instead of ``current`` so it never reads as a current conflict.
    """
    found: dict[tuple[str, str], list[dict[str, object]]] = {}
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
            status = ref_status(repo, ref)["status"]
            if status == "current" and eligible is not None and note_id not in eligible:
                status = "historical"
            row = {**ref, "referring_note_id": note_id, "status": status}
            found.setdefault((target_note, target_claim), []).append(row)
    return found


def _note_lifecycle(repo: Repo) -> tuple[set[str], set[str], set[str]]:
    """``(eligible, deprecated, retired)`` note ids at this snapshot.

    ``eligible`` is the canonical-note policy (``comparable_notes``): not
    deprecated, not named in another active note's ``supersedes``, not a
    practice note. The two excluded sets exist only to attribute exclusions.
    """
    retired: set[str] = set()
    for note in repo.notes.values():
        if note.meta.get("state") == "deprecated":
            continue
        for nid in note.meta.get("supersedes") or []:
            if isinstance(nid, str):
                retired.add(nid)
    deprecated = {nid for nid, note in repo.notes.items() if note.meta.get("state") == "deprecated"}
    eligible = {note.id for note in comparable_notes(repo)}
    return eligible, deprecated, retired


def _superseded_claims(repo: Repo) -> set[tuple[str, str]]:
    """``(note_id, claim_id)`` pairs that another note's claim pins by ``supersedes_claim``.

    The pin must match the superseded claim's current ``claim_sha256``; a stale
    pin (the claim changed afterwards) no longer applies, mirroring how
    ``claim_refs`` digest applicability is read.
    """
    pinned: set[tuple[str, str]] = set()
    for note in repo.notes.values():
        for claim in note_claims(note.meta):
            pin = claim.get("supersedes_claim")
            if not isinstance(pin, Mapping):
                continue
            target_note, target_claim = pin.get("note_id"), pin.get("claim_id")
            if not isinstance(target_note, str) or not isinstance(target_claim, str):
                continue
            target = repo.notes.get(target_note)
            if target is None:
                continue
            for old in note_claims(target.meta):
                if (old.get("claim_id") == target_claim
                        and old.get("claim_sha256") == pin.get("claim_sha256")):
                    pinned.add((target_note, target_claim))
                    break
    return pinned


#: Ranking fields of one claim with their weights. Headline fields dominate;
#: a qualification-only match is a real but weaker signal (never stronger than
#: a headline match covering the same fraction of query terms).
_CLAIM_FIELD_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("statement", 1.0), ("title", 0.75), ("conditions", 0.5), ("limitations", 0.5),
)


def _claim_field_text(claim: Mapping[str, object], title: str) -> dict[str, str]:
    """The claim text each ranking field reads (values only, never keys or digests)."""
    conditions = claim.get("conditions")
    parts: list[str] = []
    if isinstance(conditions, Mapping):
        for key in sorted(conditions):
            value = conditions.get(key)
            if isinstance(value, str):
                parts.append(value)
            elif isinstance(value, list):
                parts.extend(str(item) for item in value if isinstance(item, str))
    return {
        "statement": str(claim.get("statement") or ""),
        "title": title,
        "conditions": " ".join(parts),
        "limitations": str(claim.get("limitations") or ""),
    }


def _claim_match(terms: set[str], claim: Mapping[str, object], title: str) -> tuple[float, list[str]]:
    """Field-aware relevance and the fields that matched (headline over qualification)."""
    fields = _claim_field_text(claim, title)
    matched: list[str] = []
    best = 0.0
    for name, weight in _CLAIM_FIELD_WEIGHTS:
        overlap = _overlap(terms, fields[name])
        if overlap:
            matched.append(name)
            best = max(best, weight * overlap)
    return best, matched


def _claims(
    repo: Repo, terms: set[str], workspace: str | None, qualified: bool = False,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    eligible, deprecated, retired = _note_lifecycle(repo)
    superseded = _superseded_claims(repo)
    ranked: list[tuple[float, str, str, str, list[str], list[str], Mapping[str, object]]] = []
    uncontexted = 0
    excluded = {"deprecated_notes": 0, "superseded_notes": 0, "superseded_claims": 0}
    for note_id, note in sorted(repo.notes.items()):
        claims = note_claims(note.meta)
        if not claims:
            continue
        raw_contexts = note.meta.get("contexts")
        contexts = [item for item in raw_contexts if isinstance(item, str)] if isinstance(raw_contexts, list) else []
        if not contexts:
            uncontexted += 1
        title = str(note.meta.get("title") or note_id)
        for claim in claims:
            claim_id, statement = claim.get("claim_id"), claim.get("statement")
            if not isinstance(claim_id, str) or not isinstance(statement, str):
                continue
            if note_id in deprecated:
                excluded["deprecated_notes"] += 1
                continue
            if note_id in retired or note_id not in eligible:
                excluded["superseded_notes"] += 1
                continue
            if (note_id, claim_id) in superseded:
                excluded["superseded_claims"] += 1
                continue
            if workspace is not None and workspace not in contexts:
                continue
            score, matched_in = _claim_match(terms, claim, title)
            if score:
                ranked.append((-score, claim_id, note_id, title, contexts, matched_in, claim))
    ranked.sort(key=lambda hit: hit[:3])
    contradictions = _contradictions(repo, eligible) if ranked else {}
    items: list[dict[str, object]] = []
    for _, claim_id, note_id, title, contexts, matched_in, claim in ranked[:_LIMIT]:
        fresh = [inventory_freshness(repo, anchor) for anchor in claim_anchors(claim)]
        status = claim_status(repo.notes[note_id].meta, claim, freshness=fresh)
        refs = contradictions.get((note_id, claim_id), [])
        items.append({
            "note_id": note_id,
            "note_title": title,
            "contexts": contexts,
            "claim_id": claim_id,
            **(_qualified_claim(claim) if qualified else
               _qualified(str(claim["statement"]), claim.get("conditions"), claim.get("limitations"))),
            "matched_in": matched_in,
            "status": {key: status[key] for key in _CLAIM_STATUS_FIELDS},
            "conflicts": [ref for ref in refs if ref["status"] == "current"],
            "historical_conflicts": [ref for ref in refs if ref["status"] != "current"],
            "follow_up": f"claim-check --note {note_id}",
        })
    return {
        "verification_basis": VERIFICATION_BASIS,
        "uncontexted_claim_notes": uncontexted,
        "historical_excluded": excluded,
        "items": items,
    }, items


def _qualified_claim(claim: Mapping[str, object]) -> dict[str, object]:
    unit = qualified_statement(
        str(claim["statement"]), claim.get("conditions"), claim.get("limitations"),
        max_bytes=QUALIFIED_UNIT_BYTES,
    )
    return {"statement": unit, "inspect_required": bool(unit["truncated"])}


def _measure(payload: dict[str, object], budget: dict[str, object]) -> int:
    """Serialized UTF-8 bytes of the payload, including its own used_bytes field."""
    budget["used_bytes"] = 0
    size = len(canonical_json_bytes(payload))
    while size != budget["used_bytes"]:
        budget["used_bytes"] = size
        size = len(canonical_json_bytes(payload))
    return size


_BUDGET_ITEM_KEYS = {
    "passages": "primary_material_passages",
    "observations": "private_research_observations",
    "claims": "canonical_notes_and_claims",
}
#: Fixed category cycle: claims first so a budget squeeze never silently drops
#: the category that carries qualified knowledge; passages keep a fair share.
_BUDGET_CATEGORY_ORDER = ("claims", "observations", "passages")
_BUDGET_STATE_NAMES = ("passages", "observations", "claims", "concepts")


def _recovery_command(request: ResearchContextRequest, category: str) -> str:
    """One executable follow-up that re-runs this request for a single category.

    Only options this request itself carried are echoed, so a client that could
    issue the original call can issue the recovery call too; the query text is
    shell-quoted. No --budget-chars is added: a category-only call is smaller
    than the mixed answer that omitted the category.
    """
    parts = ["research-context", shlex.quote(request["query"]), "--include", category]
    for flag, name in (("--source", "source"), ("--unit", "unit"),
                       ("--workspace", "workspace"), ("--concept", "concept")):
        value = request[name]
        if value is not None:
            parts.extend([flag, shlex.quote(value)])
    if request["mode"] is not None:
        parts.extend(["--mode", request["mode"]])
    return " ".join(parts)


def _shrink_graph(graph: Neighbourhood, omitted: dict[str, int]) -> bool:
    """Drop the last node (and its edges and path) of the bounded neighbourhood."""
    if not graph.paths:
        return False
    removed = graph.nodes.pop()["concept_id"]
    graph.paths.pop()
    graph.edges = [edge for edge in graph.edges if removed not in (edge["from"], edge["to"])]
    graph.truncated = True
    omitted["neighbourhood_nodes"] += 1
    return True


def _finish_commands(
    payload: dict[str, object],
    budget: dict[str, object],
    qualified: bool,
    recovery: Mapping[str, str],
    buckets: Mapping[str, Mapping[str, object]],
    states: Mapping[str, str],
) -> None:
    """Recovery map and next_commands from the items that actually survived."""
    delivered = {
        name: cast("list[dict[str, object]]", buckets[name]["items"]) for name in buckets
    }
    required = [str(item["follow_up"]) for item in delivered.get("observations", [])
                if item.get("inspect_required")]
    navigation = (
        [str(item["follow_up"]) for item in delivered.get("passages", [])
         if item.get("follow_up") is not None]
        + [str(item["follow_up"]) for item in delivered.get("claims", [])]
    )
    chosen: dict[str, str] = {}
    recovery_commands: list[str] = []
    for name in _BUDGET_STATE_NAMES:
        command = recovery.get(name)
        if command and states.get(name) in ("partial", "omitted"):
            chosen[name] = command
            recovery_commands.append(command)
    budget["recovery"] = chosen
    # v2 puts required scientific inspections first; v1 keeps recovery and
    # navigation first. Recovery commands enter before any item follow-up so an
    # omitted category is never hidden behind the five-command cap.
    commands = (required + recovery_commands + navigation if qualified
                else recovery_commands + navigation + required)
    payload["next_commands"] = list(dict.fromkeys(commands))[:5]


def _apply_budget(
    payload: dict[str, object],
    passages: list[dict[str, object]],
    private: list[dict[str, object]],
    claims: list[dict[str, object]],
    graph: Neighbourhood | None,
    limit: int,
    qualified: bool = False,
    guide: list[PageGuide] | None = None,
    requested: frozenset[str] = frozenset(CATEGORIES),
    recovery: Mapping[str, str] | None = None,
) -> None:
    """Allocate one bounded answer across the requested epistemic categories.

    Every delivered bucket is a ranking prefix (a later item is never chosen
    before an earlier one) and non-empty requested categories take turns, so a
    large category cannot starve another of its best representative. Items are
    whole units; omissions are counted in ``budget.omitted``, classified in
    ``budget.states`` and named by an executable command in ``budget.recovery``.
    """
    if guide is not None:
        payload["page_guide"] = guide
    groups: dict[str, list[dict[str, object]]] = {
        "claims": claims, "observations": private, "passages": passages,
    }
    omitted: dict[str, int] = {"passages": 0, "observations": 0, "claims": 0, "neighbourhood_nodes": 0}
    states: dict[str, str] = {name: "not-requested" for name in _BUDGET_STATE_NAMES}
    budget: dict[str, object] = {
        "limit_bytes": limit,
        "used_bytes": 0,
        "overflow": False,
        "omitted": omitted,
        "states": states,
        "recovery": {},
    }
    payload["budget"] = budget

    buckets: dict[str, dict[str, object]] = {}
    available: dict[str, bool] = {}
    for name in _BUDGET_CATEGORY_ORDER:
        if name not in requested:
            available[name] = False
            continue
        bucket = cast("dict[str, object]", payload[_BUDGET_ITEM_KEYS[name]])
        buckets[name] = bucket
        if name == "passages":
            ok = bucket.get("status") == "ok"
        elif name == "observations":
            ok = str(bucket.get("store_state")) in {"available", "empty"}
        else:
            ok = True
        available[name] = ok
        states[name] = "unavailable" if not ok else ("empty" if not groups[name] else "pending")

    initial_nodes = len(graph.nodes) if graph is not None else 0
    if graph is not None and initial_nodes == 0:
        states["concepts"] = "empty"

    def sync_graph() -> None:
        payload["concept_neighbourhood"] = (
            graph.to_dict() if graph is not None else {"requested": False}
        )

    sync_graph()

    # Phase A: the whole answer as ranked. next_commands and the (empty)
    # recovery map are part of the measured payload before any size decision.
    for name in _BUDGET_CATEGORY_ORDER:
        if name in buckets and available[name] and groups[name]:
            states[name] = "delivered"
    if graph is not None and initial_nodes:
        states["concepts"] = "delivered"
    while True:
        _finish_commands(payload, budget, qualified, recovery or {}, buckets, states)
        if _measure(payload, budget) <= limit:
            return
        group = max(
            (row for row in guide or [] if row["alternatives"]),
            key=lambda row: len(row["alternatives"]), default=None,
        )
        if group is None:
            break
        group["alternatives"].pop()
        group["omitted"] += 1

    # Phase B: rebuild from empty under the strict limit. The bucket list may be
    # the same object as the candidate list the handler returned, so rebind it
    # rather than clearing it in place.
    for name in buckets:
        buckets[name]["items"] = []
    for name in _BUDGET_STATE_NAMES:
        if states[name] == "delivered":
            states[name] = "pending"
    _finish_commands(payload, budget, qualified, {}, buckets, states)
    while (_measure(payload, budget) > limit and graph is not None
           and _shrink_graph(graph, omitted)):
        sync_graph()
    if _measure(payload, budget) > limit:
        # Mandatory context alone exceeds the limit: nothing can be delivered.
        for name in _BUDGET_CATEGORY_ORDER:
            if name in buckets and available[name] and groups[name]:
                omitted[name] = len(groups[name])
                states[name] = "omitted"
        if graph is not None and initial_nodes:
            states["concepts"] = "omitted"
        if guide is not None:
            guide.clear()
        budget["overflow"] = True
        _finish_commands(payload, budget, qualified, recovery or {}, buckets, states)
        _measure(payload, budget)
        return

    counts: dict[str, int] = {name: 0 for name in _BUDGET_CATEGORY_ORDER}
    active = [name for name in _BUDGET_CATEGORY_ORDER
              if name in buckets and available[name] and groups[name]]
    while active:
        progressed = False
        for name in list(active):
            idx = counts[name]
            if idx >= len(groups[name]):
                active.remove(name)
                continue
            items = cast("list[dict[str, object]]", buckets[name]["items"])
            items.append(groups[name][idx])
            _finish_commands(payload, budget, qualified, {}, buckets, states)
            if _measure(payload, budget) <= limit:
                counts[name] = idx + 1
                progressed = True
            else:
                items.pop()
                _finish_commands(payload, budget, qualified, {}, buckets, states)
                active.remove(name)
        if not progressed:
            break

    # Final states, recovery commands and follow-ups share the same limit; each
    # iteration removes exactly one delivered item, so the loop always ends.
    while True:
        if guide is not None:
            # One guide row per delivered passage, in rank order: a passage the
            # budget dropped has no page guide either (F05).
            del guide[counts.get("passages", 0):]
        for name in _BUDGET_CATEGORY_ORDER:
            if name not in buckets or not available[name]:
                continue
            kept = counts.get(name, 0)
            omitted[name] = len(groups[name]) - kept
            states[name] = ("empty" if not groups[name] else
                            "delivered" if kept == len(groups[name]) else
                            "omitted" if kept == 0 else "partial")
        if graph is not None and initial_nodes:
            states["concepts"] = ("delivered" if omitted["neighbourhood_nodes"] == 0 else
                                  "omitted" if not graph.nodes else "partial")
        _finish_commands(payload, budget, qualified, recovery or {}, buckets, states)
        if _measure(payload, budget) <= limit:
            return
        donors = [name for name in _BUDGET_CATEGORY_ORDER if counts.get(name, 0) > 0]
        if not donors:
            budget["overflow"] = True
            _measure(payload, budget)
            return
        donor = max(donors, key=lambda name: (counts[name], -_BUDGET_CATEGORY_ORDER.index(name)))
        counts[donor] -= 1
        cast("list[dict[str, object]]", buckets[donor]["items"]).pop()


@register("research.context", kind="query", lock="shared", effects=OperationEffects.READ)
def research_context(ctx: OpContext, req: dict[str, object]) -> Result:
    request = _parse_request(req)
    query = request["query"]
    budget = request["budget_chars"]

    repo = ctx.repo()
    source = request["source"]
    unit = request["unit"]
    workspace = request["workspace"]
    concept = request["concept"]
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
    allowed_workspaces = broker_delegation_scope(
        ctx.root, current_research_broker(), now=observations.now(), denied_site=_DENIED_SITE,
    )
    if workspace is not None and allowed_workspaces is not None and workspace not in allowed_workspaces:
        raise OutOfScope(
            f"workspace {workspace!r} is outside research broker allowed_workspaces",
            site="research.context.workspace-not-delegated",
            exit_code=2,
        )

    terms = set(content_words(normalize_query_terms(query)))
    qualified = request["qualified"]
    include = request["include"]
    unrequested: dict[str, object] = {"requested": False, "items": []}
    guide: list[PageGuide] | None = [] if request["page_guide"] else None
    primary, passages = (
        _passages(ctx, repo, query, unit, source, request["mode"], guide) if "passages" in include
        else (dict(unrequested), []))
    private, observation_items = (
        _observations(ctx, repo, terms, allowed_workspaces, workspace, qualified) if "observations" in include
        else (dict(unrequested), []))
    canonical, claims = (
        _claims(repo, terms, workspace, qualified) if "claims" in include else (dict(unrequested), []))
    graph: Neighbourhood | None = None
    if "concepts" in include:
        seeds = [concept] if concept is not None else []
        seeds.extend(seeds_in_text(repo.concepts, query))
        graph = neighbourhood(repo.relations, seeds)
    payload = {
        "schema_version": 1,
        "contract": CONTRACT_V3 if guide is not None else CONTRACT_V2 if qualified else CONTRACT_V1,
        "status": "ok",
        "query": query,
        "snapshot_id": ctx.snapshot_id(),
        "primary_material_passages": primary,
        "private_research_observations": private,
        "canonical_notes_and_claims": canonical,
        "coverage_note": COVERAGE_NOTE_V2 if qualified else COVERAGE_NOTE,
    }
    _apply_budget(
        payload, passages, observation_items, claims, graph, budget, qualified, guide,
        requested=include,
        recovery={name: _recovery_command(request, name) for name in CATEGORIES},
    )
    return Result(payload)
