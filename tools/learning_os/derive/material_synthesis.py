"""Validated, evidence-bearing comparative material dossiers for one unit.

This module is deliberately independent from the UI and from provider APIs.
It validates an already reviewed delivery against the *current* unit routes and
returns the one canonical file that a gateway transaction may publish.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from learning_os.derive.semantics.lineage import (
    dump_ledger,
    emit_dossier_freshness,
    load_ledger,
    to_dict,
)
from learning_os.store.contracts.json_schema import validate_contract
from learning_os.store.loader import load_repo
from learning_os.store.material_observations import (
    LiveMaterialObservations,
    MaterialObservations,
)
from learning_os.store.materials.reading_cards import ReadingStore, ReadingStoreError
from learning_os.store.materials.resolution import (
    MATERIAL_SUFFIX_TOKEN,
    evidential_route_projection,
    evidential_source_map_projection,
    material_location,
    parse_material_uri,
    resolve_route_material_files,
    route_candidate_material_uris,
    route_checksum_from_files,
    sha256_file,
    stable_checksum,
)
from learning_os.store.materials.slices import parse_locator_page_ranges

#: Widest cited page span the provenance check expands before refusing.
#: Real evidence cites dozens of pages at most; anything wider cannot be
#: covered by bounded slices and is rejected as uncitable, never sampled.
_MAX_CITED_SPAN = 100_000


def _cited_page_range(start: int, end: int) -> range:
    """Expand an inclusive page range, refusing unbounded spans instead of truncating."""
    if end - start > _MAX_CITED_SPAN:
        raise MaterialSynthesisError(
            f"cited page span pp. {start}-{end} exceeds maximum {_MAX_CITED_SPAN} pages"
        )
    return range(start, end + 1)


class MaterialSynthesisError(ValueError):
    """A dossier is invalid or stale; callers must leave canonical state unchanged."""


class MaterialSynthesisUnitNotFound(MaterialSynthesisError):
    """The dossier's unit is absent from the repository's units (SPEC (cq) 5).

    Raised only at the genuine repository-unit lookup in
    ``validate_unit_material_synthesis``. Carries the missing id and the
    actual unit candidates from the already-loaded repository, so the
    publication helper can type the refusal without another read. A
    ``ValueError`` subclass: every existing caller keeps working.
    """

    def __init__(self, unit_id: str, candidates) -> None:
        super().__init__(f"unit not found: {unit_id}")
        self.unit_id = unit_id
        self.candidates = candidates


def _rich_routes(repo, unit_id: str) -> list[dict[str, Any]]:
    unit = repo.units.get(unit_id)
    if unit is None:
        raise MaterialSynthesisError(f"unit not found: {unit_id}")
    source_map = repo.module_source_maps.get(unit.module_id) or {}
    output: list[dict[str, Any]] = []
    for source in source_map.get("sources", []) or []:
        if not isinstance(source, dict):
            continue
        source_id = source.get("source_id")
        for route in source.get("unit_routes", []) or []:
            if isinstance(route, dict) and route.get("unit_id") == unit_id:
                row = dict(route)
                row["source_id"] = source_id
                output.append(row)
    return output


# `unit_revision` is recorded but deliberately not compared. Publishing a
# dossier guards the unit artifact, so the commit bumps the unit's revision
# after the basis has already been derived: every dossier was born one
# revision behind and reported "stale basis" from the moment it was written
# (L03 recorded 19 against a live 20, L04 recorded 17 against 20). It travels
# as provenance, like a continued file SHA. What the dossier genuinely owes
# the unit — a concept group for every local knowledge node, exactly once —
# is enforced directly by `validate_unit_material_synthesis` at publish.
#
# `source_map_revision` is recorded but deliberately not compared, for the
# same reason at module granularity: it is a logical counter that moves on
# every canonical edit to the module, prose included. Comparing it reimposed
# through the back door the exact punishment the evidential checksums were
# built to remove — a corrected angle staling every dossier in the module,
# including other units'. A prose change moves no evidential checksum, so the
# dossier stays current; an evidential change moves exactly the checksums of
# the units that rest on it. The revision travels as provenance so a reader
# can still tell which module state was live at review time.
COMPARED_BASIS_FIELDS = (
    "source_map_checksum",
    "route_set_checksum",
    "material_checksums",
    "policy",
)


def material_basis_checksum(basis: dict) -> str:
    """The same evidential basis used by freshness, excluding revision counters."""
    return stable_checksum({key: basis.get(key) for key in COMPARED_BASIS_FIELDS})


def publication_lineage(root: Path, unit_id: str, value: dict, content: str, request, *, repo=None) -> str:
    """Prepare the sidecar for the same transaction as a reviewed publication.

    Both the direct publisher and approved-delivery publisher use this owner.
    Only prospective judgments are recorded; prior dossiers are never backfilled.
    """
    records = load_ledger(root)
    claim_id = f"dossier:{value['id']}"
    records[claim_id] = publication_lineage_record(
        root, unit_id, value, content, request, prior=records.get(claim_id), repo=repo)
    return dump_ledger(records, root)


def publication_lineage_record(root: Path, unit_id: str, value: dict,
                               content: str, request, *, prior=None, repo=None):
    """Bind a dossier already validated against its live or staged basis.

    Import and source-attachment writers validate the proposed basis before
    admission. Reading the live basis here would bind their new dossier to the
    old material state and make the claim stale on its own transaction.
    The caller merges this record with any other lineage in that transaction.
    """
    destination = synthesis_destination(root, unit_id, repo=repo)
    return emit_dossier_freshness(
        dossier_key=value["id"],
        hashes={
            f"file:{destination.relative_to(root).as_posix()}":
                "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest(),
            f"material-synthesis-basis:{unit_id}":
                material_basis_checksum(value["basis"]),
        },
        judged_by=request.channel,
        admitted_by={"request_id": request.request_id, "idempotency_key": request.idempotency_key},
        supersedes=to_dict(prior) if prior is not None else None,
    )

def current_unit_material_basis(
    root: Path,
    unit_id: str,
    *,
    repo=None,
    cache: dict[Path, str] | None = None,
    obs: MaterialObservations | None = None,
) -> dict[str, Any]:
    """Derive one unit's current material basis.

    ``repo`` lets a caller that has already loaded the repository — a manifest
    build projecting many dossiers — reuse it instead of paying a full load per
    dossier per derived field. Omitting it keeps the standalone contract.
    """
    repo = load_repo(root) if repo is None else repo
    if cache is None:
        cache = {}
    if obs is None:
        obs = LiveMaterialObservations(root, cache)
    unit = repo.units.get(unit_id)
    if unit is None:
        raise MaterialSynthesisError(f"unit not found: {unit_id}")
    source_map_path = repo.module_source_map_origins.get(unit.module_id)
    if source_map_path is None or not obs.is_file(source_map_path):
        raise MaterialSynthesisError(f"unit has no module source map: {unit_id}")
    routes = _rich_routes(repo, unit_id)
    if not routes:
        raise MaterialSynthesisError(f"unit has no rich material routes: {unit_id}")
    route_ids = [route.get("id") for route in routes]
    if any(not isinstance(route_id, str) or not route_id.startswith("route-")
           for route_id in route_ids):
        raise MaterialSynthesisError(
            "unit routes do not yet have stable route IDs; complete Data Contract v13 migration"
        )
    if len(route_ids) != len(set(route_ids)):
        raise MaterialSynthesisError(f"unit has duplicate route IDs: {unit_id}")
    route_rows = sorted(routes, key=lambda row: str(row["id"]))
    return {
        "unit_revision": obs.revision(unit_id),
        # Module-plan transactions guard the module source map with the owning
        # module artifact revision.  Keep that revision as provenance only:
        # the evidential checksums below are what stale a dossier, so a
        # prose-only edit moves nothing while an evidential edit moves exactly
        # the affected units.  The checksum covers the map's evidential
        # projection for THIS unit, not the file's bytes — hashing the bytes
        # made every dossier in a module depend on every word in it, so a prose
        # fix on an unrelated unit's route staled this one too.
        "source_map_revision": obs.revision(unit.module_id),
        "source_map_checksum": stable_checksum(
            evidential_source_map_projection(
                repo.module_source_maps.get(unit.module_id) or {}, unit_id
            )
        ),
        # Prose is deliberately outside the hash. Hashing whole rows made a
        # typo fix in one `angle` stale a whole unit's dossier, which is the
        # wrong incentive: the canonical route is exactly where a corrected
        # angle belongs.
        "route_set_checksum": stable_checksum(
            [evidential_route_projection(route) for route in route_rows]
        ),
        "material_checksums": (
            obs.route_checksums(repo, route_rows)
            if isinstance(obs, LiveMaterialObservations)
            else {
                str(route["id"]): obs.route_checksum(repo, route, cache)
                for route in route_rows
            }
        ),
        "policy": "tiered-v2",
    }


#: Freshness reason when a referenced analysis note moved past its approval.
ANALYSIS_REFS_STALE = "analysis-refs-stale"


def _analysis_ref_problem(root: Path, repo, ref: dict, *,
                          cache: dict[Path, str] | None = None,
                          obs: MaterialObservations | None = None) -> str | None:
    """Why an analysis ref no longer names its approved evidence, else None.

    The ref pins the note revision the approver saw plus the exact anchor
    and inspected material identity. A later note edit, a retargeted
    anchor, or a changed inspected range all invalidate the ref — the
    dossier keeps its prose but must be re-reviewed before it can claim
    this evidence again. Shape is the schema's job; this checks the live
    binding against the recorded one.
    """
    if obs is None:
        obs = LiveMaterialObservations(root, cache)
    if not isinstance(ref, dict):
        return "ref is not an object"
    note = (repo.notes or {}).get(ref.get("note_id"))
    if note is None:
        return "note is missing"
    binding = note.meta.get("material_analysis")
    if not isinstance(binding, dict):
        return "note carries no material analysis"
    if obs.revision(note.id) != ref.get("note_revision"):
        return "note was revised after approval"
    try:
        live_digest = f"sha256:{hashlib.sha256(obs.read_bytes(note.path)).hexdigest()}"
    except OSError:
        return "note bytes are unreadable"
    if live_digest != ref.get("note_digest"):
        return "note bytes differ from the approved content"
    wanted = ref.get("anchor") or {}
    anchors = binding.get("anchors") or []
    if not any(isinstance(item, dict)
               and item.get("topic") == wanted.get("topic")
               and item.get("purpose") == wanted.get("purpose")
               and item.get("locator") == wanted.get("locator")
               for item in anchors):
        return "anchor is not among the note's recorded anchors"
    if binding.get("material") != ref.get("material"):
        return "material identity differs from the note's binding"
    if binding.get("inspected_range") != ref.get("inspected_range"):
        return "inspected range differs from the note's binding"
    observation = obs.observe_material(
        str(binding.get("material") or ""),
        str(binding.get("recorded_source_digest") or ""))
    if observation["status"] != "current":
        return f"analysis source is not current ({observation['status']})"
    return None


def validate_unit_material_synthesis(
    root: Path,
    unit_id: str,
    value: dict[str, Any],
    *,
    repo=None,
    check_provenance: bool = False,
    live_repo=None,
    extra_inspected: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Validate one dossier against the repository at ``root``.

    ``repo`` accepts an already-loaded repository so a caller validating
    staged post-change state (a shadow copy carrying planned writes) does not
    re-read the live tree and does not validate the wrong state. Omitting it
    keeps the standalone contract against the live repository.
    """
    try:
        validate_contract(root, "unit-material-synthesis.schema.json", value)
    except ValueError as exc:
        raise MaterialSynthesisError(str(exc)) from exc
    if value.get("unit_id") != unit_id:
        raise MaterialSynthesisError("dossier unit_id does not match the requested unit")

    if repo is None:
        repo = load_repo(root)
    unit = repo.units.get(unit_id)
    if unit is None:
        raise MaterialSynthesisUnitNotFound(unit_id, repo.units)
    routes = _rich_routes(repo, unit_id)
    by_route = {str(route.get("id")): route for route in routes if route.get("id")}
    if len(by_route) != len(routes):
        raise MaterialSynthesisError("every current rich route must have one unique stable ID")
    assessments = value["route_assessments"]
    assessed = {str(row["route_id"]): row for row in assessments}
    if len(assessed) != len(assessments):
        raise MaterialSynthesisError("route assessments contain duplicate route IDs")
    missing = sorted(set(by_route) - set(assessed))
    extra = sorted(set(assessed) - set(by_route))
    if missing or extra:
        raise MaterialSynthesisError(
            f"route assessment coverage mismatch (missing={missing}, extra={extra})"
        )
    for route_id, route in by_route.items():
        assessment = assessed[route_id]
        if assessment.get("source_id") != route.get("source_id"):
            raise MaterialSynthesisError(f"{route_id} source_id does not match the current route")
        if assessment.get("locator") != route.get("locator"):
            raise MaterialSynthesisError(f"{route_id} locator does not match the current route")
        if route.get("scope") in {"current", "prerequisite"} \
                and assessment.get("review_status") != "deep-reviewed":
            raise MaterialSynthesisError(
                f"{route_id} is {route.get('scope')} and must be deep-reviewed"
            )

    basis = value["basis"]
    material_cache: dict[Path, str] = {}
    obs = LiveMaterialObservations(root)
    current = current_unit_material_basis(root, unit_id, repo=repo, cache=material_cache, obs=obs)
    stale = [field for field in COMPARED_BASIS_FIELDS
             if basis.get(field) != current[field]]
    if stale:
        expected = {field: current[field] for field in stale}
        raise MaterialSynthesisError(
            "dossier basis is stale; expected values for changed fields: "
            + json.dumps(expected, sort_keys=True, ensure_ascii=False)
        )

    concept_ids = set(repo.concepts)
    note_ids = set(repo.notes)
    unit_ids = set(repo.units)
    local_nodes = {
        str(node.get("id"))
        for node in (unit.data.get("knowledge_map") or {}).get("nodes", []) or []
        if isinstance(node, dict) and node.get("id")
    }
    mapped_nodes: list[str] = []
    for group in value["concept_groups"]:
        if group["concept_id"] not in concept_ids:
            raise MaterialSynthesisError(f"unknown global concept: {group['concept_id']}")
        mapped_nodes.extend(group["local_node_ids"])
        unknown_units = sorted(set(group["related_unit_ids"]) - unit_ids)
        unknown_notes = sorted(set(group["bridge_note_ids"]) - note_ids)
        if unknown_units or unknown_notes:
            raise MaterialSynthesisError(
                f"concept group has unknown references (units={unknown_units}, notes={unknown_notes})"
            )
    if len(mapped_nodes) != len(set(mapped_nodes)):
        raise MaterialSynthesisError("a local knowledge node is mapped more than once")
    if set(mapped_nodes) != local_nodes:
        raise MaterialSynthesisError(
            "every local knowledge node must be mapped exactly once before approval"
        )

    for row in assessments:
        unknown = sorted(set(row["concept_ids"]) - concept_ids)
        if unknown:
            raise MaterialSynthesisError(f"{row['route_id']} names unknown concepts: {unknown}")
        expected_checksum = basis["material_checksums"][row["route_id"]]
        for evidence in row.get("evidence", []) or []:
            if evidence.get("checksum") != expected_checksum:
                raise MaterialSynthesisError(
                    f"{row['route_id']} evidence checksum does not match its material basis"
                )
        for ref in row.get("analysis_refs", []) or []:
            problem = _analysis_ref_problem(root, repo, ref, cache=material_cache, obs=obs)
            if problem is not None:
                raise MaterialSynthesisError(
                    f"{row['route_id']} analysis ref to {ref.get('note_id')} "
                    f"is no longer the approved evidence ({problem}); re-review the dossier"
                )
    seen_comparisons: set[tuple[str, str, str]] = set()
    for comparison in value["comparisons"]:
        left, right = comparison["left_route_id"], comparison["right_route_id"]
        if left == right or left not in by_route or right not in by_route:
            raise MaterialSynthesisError("comparison endpoints must be two current distinct routes")
        if assessed[left]["review_status"] != "deep-reviewed" \
                or assessed[right]["review_status"] != "deep-reviewed":
            raise MaterialSynthesisError(
                "pairwise comparisons require two deep-reviewed sources"
            )
        comparison_key = (*sorted((left, right)), comparison["relation"])
        if comparison_key in seen_comparisons:
            raise MaterialSynthesisError(
                "duplicate pairwise comparison relation"
            )
        seen_comparisons.add(comparison_key)
        unknown = sorted(set(comparison["concept_ids"]) - concept_ids)
        if unknown:
            raise MaterialSynthesisError(f"comparison names unknown concepts: {unknown}")
        for side, route_id in (("left", left), ("right", right)):
            expected_checksum = basis["material_checksums"][route_id]
            if any(
                evidence.get("checksum") != expected_checksum
                for evidence in comparison["evidence"][side]
            ):
                raise MaterialSynthesisError(
                    f"comparison {side} evidence checksum does not match {route_id}"
                )
    if check_provenance:
        inspected = resolve_route_provenance(
            live_repo if live_repo is not None else repo,
            repo,
            unit_id,
            synthesis_route_ids(value),
            extra_inspected=extra_inspected,
        )
        validate_synthesis_page_provenance(inspected, value)
    return value


def inspected_pages_by_route(
    index_records: list[dict[str, Any]],
) -> dict[str, list[int]]:
    """Union of inspected PDF pages per route across every slice pass."""
    inspected: dict[str, set[int]] = {}
    for record in index_records or []:
        if not isinstance(record, dict):
            continue
        route_id = record.get("route_id")
        if not isinstance(route_id, str):
            continue
        pages = inspected.setdefault(route_id, set())
        for part in record.get("parts", []) or []:
            if not isinstance(part, dict):
                continue
            for page in part.get("pages", []) or []:
                if isinstance(page, bool):
                    continue
                if isinstance(page, int) and page >= 1:
                    pages.add(page)
    return {route_id: sorted(pages) for route_id, pages in inspected.items()}


def inspected_material_by_route(
    index_records: list[dict[str, Any]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Inspected pages per route AND material: route -> uri -> record.

    A route-level page union cannot tell part-a p.22 from part-b p.22, so
    provenance keeps file identity: kind, inspected pages and the file hash
    of every sliced part, across all passes.
    """
    inspected: dict[str, dict[str, dict[str, Any]]] = {}
    for record in index_records or []:
        if not isinstance(record, dict):
            continue
        route_id = record.get("route_id")
        if not isinstance(route_id, str):
            continue
        materials = inspected.setdefault(route_id, {})
        for part in record.get("parts", []) or []:
            if not isinstance(part, dict):
                continue
            uri = part.get("material_uri")
            if not isinstance(uri, str):
                continue
            entry = materials.setdefault(uri, {"kind": part.get("kind"),
                                               "pages": set(),
                                               "file_sha256": part.get("file_sha256")})
            for page in part.get("pages", []) or []:
                if isinstance(page, int) and not isinstance(page, bool) and page >= 1:
                    entry["pages"].add(page)
    return {
        route_id: {
            uri: {"kind": entry["kind"], "pages": sorted(entry["pages"]),
                  "file_sha256": entry["file_sha256"]}
            for uri, entry in materials.items()
        }
        for route_id, materials in inspected.items()
    }


def _evidence_filename(locator: Any) -> str | None:
    """The single material file an evidence locator names, if exactly one.

    House-style filenames carry no whitespace, so each suffix-token span is
    recovered by walking left to the previous boundary. Zero or several
    distinct names mean the locator does not identify one file.
    """
    if not isinstance(locator, str):
        return None
    names: list[str] = []
    for match in MATERIAL_SUFFIX_TOKEN.finditer(locator):
        after = locator[match.end():match.end() + 1]
        if after and (after.isalnum() or after == "."):
            continue
        boundary = max(locator.rfind(char, 0, match.start())
                       for char in (" ", "\t", "\n", ",", ";", '"', "'", "(", "["))
        candidate = locator[boundary + 1:match.end()]
        if candidate and candidate not in names:
            names.append(candidate)
    if len(names) != 1:
        return None
    return names[0]


def _evidence_uri_matches_filename(uri: str, filename: str) -> bool:
    parsed = parse_material_uri(uri)
    if parsed is None:
        return False
    relative = parsed.path.removeprefix(parsed.authority + "/")
    return filename == (relative if "/" in filename else relative.rsplit("/", 1)[-1])


def _evidence_material(materials: dict[str, dict[str, Any]], locator: Any,
                       *, where: str) -> str:
    """The one bound material an evidence locator can own pages from.

    A single-material route is unambiguous. Otherwise the locator must name
    exactly one bound file — except when it cites pages and only one bound
    material has a page model, which can only be that PDF.
    """
    if len(materials) == 1:
        return next(iter(materials))
    filename = _evidence_filename(locator)
    if filename is not None:
        hits = [uri for uri in materials if _evidence_uri_matches_filename(uri, filename)]
        if len(hits) == 1:
            return hits[0]
    refs = parse_locator_page_ranges(locator)
    if filename is None and refs:
        pdfs = [uri for uri, info in materials.items() if info.get("kind") == "pdf"]
        if len(pdfs) == 1:
            return pdfs[0]
    bound = ", ".join(sorted(uri.rsplit("/", 1)[-1] for uri in materials))
    raise MaterialSynthesisError(
        f"{where} evidence must name exactly one of the route's files "
        f"({bound}); got {locator!r}")


def _check_material_evidence(materials: dict[str, dict[str, Any]], locator: Any,
                             *, where: str) -> None:
    """One evidence locator against its owning material, or raise."""
    uri = _evidence_material(materials, locator, where=where)
    info = materials[uri]
    name = uri.rsplit("/", 1)[-1]
    ranges = parse_locator_page_ranges(locator)
    if info.get("kind") == "pdf":
        if not ranges:
            raise MaterialSynthesisError(
                f"{where} evidence must cite exact PDF pages in house style "
                f"(e.g. '{name}, PDF pp. 34-41'); got {locator!r}")
        seen = set(info.get("pages", []))
        beyond: list[int] = []
        for start, end in ranges:
            for page in _cited_page_range(start, end):
                if page not in seen:
                    beyond.append(page)
                    if len(beyond) >= 5:
                        break
            if len(beyond) >= 5:
                break
        if beyond:
            raise MaterialSynthesisError(
                f"{where} evidence cites {name} pages never inspected "
                f"(e.g. p.{beyond[0]}); inspected: {sorted(seen)}")
    elif ranges:
        raise MaterialSynthesisError(
            f"{where} evidence cites pages from text material {name}, "
            f"which has no page model; got {locator!r}")


def synthesis_route_ids(synthesis: dict[str, Any]) -> list[str]:
    """Every cited deep-reviewed route id (assessments plus comparison endpoints)."""
    route_ids: set[str] = set()
    for row in synthesis.get("route_assessments", []) or []:
        if isinstance(row, dict) and row.get("review_status") == "deep-reviewed":
            rid = row.get("route_id")
            if isinstance(rid, str) and rid:
                route_ids.add(rid)
    for comparison in synthesis.get("comparisons", []) or []:
        if not isinstance(comparison, dict):
            continue
        for key in ("left_route_id", "right_route_id"):
            rid = comparison.get(key)
            if isinstance(rid, str) and rid:
                route_ids.add(rid)
    return sorted(route_ids)


def resolve_route_provenance(
    live_repo,
    target_repo,
    unit_id: str,
    route_ids: list[str] | tuple[str, ...] | set[str],
    *,
    extra_inspected: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Build per-route/per-material page provenance from live reading memory and slices.

    Reads reading cards exclusively from ``ReadingStore(live_repo.root)`` even
    when ``target_repo`` is a temporary shadow tree during staged plan validation
    — reading cards from a shadow directory would falsely observe empty reading
    memory and apply the legacy exemption to every route.

    Legacy compatibility policy (NEVER grounding proof):
    A cited route is omitted from the returned map ONLY when ZERO reading memory
    exists for any resolved file on that route (neither matching live/stale
    cards in ``reading-memory`` nor attached bundle slices). Whenever ANY reading
    memory exists for a route on disk, every resolved file on that route receives
    an explicit entry (with ``pages: []`` when uncovered), and unreadable/malformed
    cards, stale-digest mismatches, and citations into uncovered files fail closed
    with :class:`MaterialSynthesisError`.
    """
    ordered_route_ids = sorted({rid for rid in route_ids if isinstance(rid, str) and rid})
    if not ordered_route_ids:
        return {}

    extra_map = dict(extra_inspected or {})
    reading_store = ReadingStore(live_repo.root)
    try:
        store_exists = reading_store.exists()
        raw_cards = reading_store.all_cards() if store_exists else []
    except ReadingStoreError as exc:
        raise MaterialSynthesisError(f"reading memory is unreadable: {exc}") from exc

    cards_by_digest: dict[str, list[tuple[int, int]]] = {}
    cards_by_material: dict[str, set[str]] = {}
    for card in raw_cards:
        digest = card.get("recorded_source_digest")
        mat = card.get("material")
        rng = card.get("inspected_range")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
            or not isinstance(mat, str)
            or not mat
            or not isinstance(rng, dict)
        ):
            raise MaterialSynthesisError("reading-memory card has malformed provenance metadata")
        start = rng.get("start")
        end = rng.get("end")
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, int)
            or not isinstance(end, int)
            or start < 1
            or end < start
        ):
            raise MaterialSynthesisError("reading-memory card has an invalid inspected_range")
        cards_by_digest.setdefault(digest, []).append((start, end))
        cards_by_material.setdefault(mat, set()).add(digest)

    materials_bases: list[Path] = []
    for candidate_repo in (live_repo, target_repo):
        try:
            base = (candidate_repo.learningos_root / "materials").resolve()
        except OSError:
            continue
        if base not in materials_bases:
            materials_bases.append(base)

    def _materials_relative(file_path: Path) -> str | None:
        try:
            resolved = file_path.resolve()
        except OSError:
            return None
        for base in materials_bases:
            try:
                return resolved.relative_to(base).as_posix()
            except ValueError:
                continue
        return None

    routes_by_id = {
        str(route.get("id")): route
        for route in _rich_routes(target_repo, unit_id)
        if route.get("id")
    }
    location_cache: dict[str, Any] = {}
    hash_cache: dict[Path, str] = {}

    provenance: dict[str, dict[str, dict[str, Any]]] = {}
    for route_id in ordered_route_ids:
        route = routes_by_id.get(route_id)
        resolved_files = (
            resolve_route_material_files(target_repo, route, location_cache=location_cache)
            if route is not None
            else []
        )
        route_extra = dict(extra_map.get(route_id) or {})
        if not resolved_files:
            candidate_uris = (
                route_candidate_material_uris(target_repo, route)
                if route is not None
                else []
            )
            has_candidate_memory = bool(route_extra)
            for uri in candidate_uris:
                location = material_location(
                    target_repo, uri, location_cache=location_cache,
                )
                mat_path = location.get("material_path")
                if isinstance(mat_path, str) and mat_path.startswith("materials/"):
                    mat_rel_cand = mat_path.removeprefix("materials/")
                    if cards_by_material.get(mat_rel_cand):
                        has_candidate_memory = True
                        break
                    if location.get("material_exists"):
                        for base in (target_repo.learningos_root, live_repo.learningos_root):
                            cand_file = base / mat_path
                            if cand_file.is_file() and not cand_file.is_symlink():
                                try:
                                    cand_hex = sha256_file(cand_file, hash_cache).removeprefix("sha256:")
                                except OSError:
                                    has_candidate_memory = True
                                    break
                                if cards_by_digest.get(cand_hex):
                                    has_candidate_memory = True
                                break
                        if has_candidate_memory:
                            break
                else:
                    parsed_cand = parse_material_uri(uri)
                    if parsed_cand is not None:
                        fallback_key = f"{parsed_cand.authority}/{parsed_cand.path}"
                        if cards_by_material.get(fallback_key) or cards_by_material.get(parsed_cand.path):
                            has_candidate_memory = True
                            break
            if has_candidate_memory:
                names = ", ".join(candidate_uris) if candidate_uris else route_id
                raise MaterialSynthesisError(
                    f"{route_id} has reading memory for unresolved or partially resolved route material(s): {names}"
                )
            continue

        route_entries: dict[str, dict[str, Any]] = {}
        route_has_memory = bool(route_extra)
        for resolved_file in resolved_files:
            try:
                live_checksum = sha256_file(resolved_file.path, hash_cache)
            except OSError as exc:
                raise MaterialSynthesisError(
                    f"{route_id} material file is unreadable: {resolved_file.material_uri}: {exc}"
                ) from exc
            live_hex = live_checksum.removeprefix("sha256:")
            kind = "pdf" if resolved_file.path.suffix.lower() == ".pdf" else "text"
            mat_rel = _materials_relative(resolved_file.path)
            live_ranges = cards_by_digest.get(live_hex, [])
            if not live_ranges and mat_rel is not None and cards_by_material.get(mat_rel):
                raise MaterialSynthesisError(
                    f"{route_id} reading memory for {mat_rel} is stale (recorded digest differs from live bytes)"
                )
            extra_entry = route_extra.get(resolved_file.material_uri)
            if isinstance(extra_entry, dict):
                extra_sha = extra_entry.get("file_sha256")
                if isinstance(extra_sha, str) and extra_sha != live_checksum:
                    raise MaterialSynthesisError(
                        f"{route_id} attached slice for {mat_rel or resolved_file.material_uri} is stale (digest mismatch)"
                    )
            pages: set[int] = set()
            if live_ranges:
                route_has_memory = True
                for start, end in live_ranges:
                    pages.update(_cited_page_range(start, end))
            if isinstance(extra_entry, dict):
                for p in extra_entry.get("pages") or []:
                    if isinstance(p, int) and not isinstance(p, bool) and p >= 1:
                        pages.add(p)
            route_entries[resolved_file.material_uri] = {
                "kind": kind,
                "pages": sorted(pages),
                "file_sha256": live_checksum,
            }

        if route_has_memory:
            # Include any remaining slice URIs recorded on the bundle if not already listed.
            for extra_uri, extra_entry in route_extra.items():
                if extra_uri not in route_entries and isinstance(extra_entry, dict):
                    route_entries[extra_uri] = {
                        "kind": extra_entry.get("kind"),
                        "pages": sorted(
                            p for p in (extra_entry.get("pages") or [])
                            if isinstance(p, int) and not isinstance(p, bool) and p >= 1
                        ),
                        "file_sha256": extra_entry.get("file_sha256"),
                    }
            provenance[route_id] = route_entries
    return provenance


def validate_synthesis_page_provenance(
    inspected: dict[str, dict[str, dict[str, Any]]],
    synthesis: dict[str, Any],
) -> None:
    """Refuse evidence that is not grounded in the resolved route reading memory or slices.

    Provenance is per material, not per route: part-a p.22 and part-b p.22
    are different claims and checked against their own inspected sets.

    Legacy compatibility policy (NEVER grounding proof):
    When a cited route has ZERO reading memory on disk (neither cards in
    ``reading-memory`` nor bundle slices), ``inspected`` omits ``route_id`` and
    that route retains legacy passage without page-grounding proof. Whenever ANY
    reading memory exists for a route, all resolved materials on that route must
    be present in ``inspected[route_id]``, and every cited file/page is strictly
    verified across both assessments and comparison endpoints.
    """
    for row in synthesis.get("route_assessments", []) or []:
        if not isinstance(row, dict) or row.get("review_status") != "deep-reviewed":
            continue
        route_id = str(row.get("route_id"))
        materials = inspected.get(route_id)
        if not materials:
            # Legacy compatibility policy only (zero reading memory on disk for this route).
            continue
        for evidence in row.get("evidence", []) or []:
            if not isinstance(evidence, dict):
                continue
            _check_material_evidence(materials, evidence.get("locator"),
                                     where=route_id)
        # The bound every negative claim in this assessment is limited to. It
        # is checked exactly like evidence, because that is what it is: a claim
        # about which pages were in front of the reviewer. An unbounded "no
        # worked solution here" over a file whose pages nobody opened is the
        # one thing the reading budget cannot detect on its own.
        scope = row.get("scope_of_absence")
        if scope is not None:
            clauses = scope.split(";") if isinstance(scope, str) else [scope]
            for clause in clauses:
                _check_material_evidence(materials, clause,
                                         where=f"{route_id} scope_of_absence")
    for comparison in synthesis.get("comparisons", []) or []:
        if not isinstance(comparison, dict):
            continue
        evidence = comparison.get("evidence")
        if not isinstance(evidence, dict):
            continue
        for side, key in (("left", "left_route_id"), ("right", "right_route_id")):
            route_id = comparison.get(key)
            rows = evidence.get(side)
            if not isinstance(route_id, str) or not isinstance(rows, list):
                continue
            materials = inspected.get(route_id)
            if not materials:
                continue
            for item in rows:
                if not isinstance(item, dict):
                    continue
                _check_material_evidence(materials, item.get("locator"),
                                         where=f"comparison {side} of {route_id}")



@dataclass(frozen=True)
class DossierCitation:
    route_id: str
    locator: str
    inspected_range: tuple[int, int] | None = None


@dataclass(frozen=True)
class DossierMembership:
    assessments: tuple[dict[str, Any], ...]
    citations: tuple[DossierCitation, ...]
    checksums: dict[str, str]


def approved_dossier_membership(root: Path, dossier: dict[str, Any]) -> DossierMembership:
    """Extract obligations from approval alone, preserving order and multiplicity."""
    validate_contract(root, "unit-material-synthesis.schema.json", dossier)
    checksums = dossier["basis"]["material_checksums"]
    by_route = {row["route_id"]: row for row in dossier["route_assessments"]}
    if len(by_route) != len(dossier["route_assessments"]) or by_route.keys() != checksums.keys():
        raise MaterialSynthesisError("approval does not assess its exact route basis")
    deep = {rid: row for rid, row in by_route.items() if row["review_status"] == "deep-reviewed"}
    if not deep:
        raise MaterialSynthesisError("approval has no deep-reviewed routes")
    citations = []

    def cite(route_id: str, items: list[dict[str, Any]]) -> None:
        if route_id not in deep or any(item["checksum"] != checksums[route_id] for item in items):
            raise MaterialSynthesisError(f"invalid approved evidence for {route_id}")
        citations.extend(DossierCitation(route_id, item["locator"]) for item in items)

    for rid, row in by_route.items():
        if rid in deep:
            cite(rid, row["evidence"])
            citations.extend(DossierCitation(rid, locator.strip())
                             for locator in row["scope_of_absence"].split(";"))
        for ref in row.get("analysis_refs", []):
            span = ref["inspected_range"]
            citations.append(DossierCitation(rid, ref["material"], (span["start"], span["end"])))
    comparisons = set()
    for comparison in dossier["comparisons"]:
        left, right = comparison["left_route_id"], comparison["right_route_id"]
        key = (*sorted((left, right)), comparison["relation"])
        if left == right or key in comparisons:
            raise MaterialSynthesisError("invalid or duplicate approved comparison")
        comparisons.add(key)
        cite(left, comparison["evidence"]["left"])
        cite(right, comparison["evidence"]["right"])
    return DossierMembership(tuple(deep.values()), tuple(citations), checksums)


def resolve_dossier_pdf_obligations(
    root: Path, repo, dossier: dict[str, Any], membership: DossierMembership,
    *, obs: LiveMaterialObservations | None = None,
) -> tuple[tuple[str, str, int], ...]:
    """Resolve current approved PDF obligations independently of index and scope."""
    owner = dossier["unit_id"]
    if obs is None:
        obs = LiveMaterialObservations(root)
    basis = current_unit_material_basis(root, owner, repo=repo, obs=obs)
    if material_synthesis_freshness(root, owner, dossier, repo=repo, obs=obs,
                                    current_basis=basis)["status"] != "current":
        raise MaterialSynthesisError("dossier basis or analysis references are stale")
    routes = {route["id"]: route for route in _rich_routes(repo, owner)}
    for row in dossier["route_assessments"]:
        route = routes[row["route_id"]]
        if (row["source_id"] != route["source_id"] or row["locator"] != route.get("locator")
                or (route.get("scope") in {"current", "prerequisite"}
                    and row["review_status"] != "deep-reviewed")):
            raise MaterialSynthesisError("approval differs from the current route")
    files_by_route = {}
    for route_id in dict.fromkeys(cite.route_id for cite in membership.citations):
        files = obs.route_files(repo, routes[route_id])
        if not files:
            raise MaterialSynthesisError("approved citation has no verified local route files")
        checksums = {uri: f"sha256:{file.sha256}" for uri, file in files.items()}
        if route_checksum_from_files(routes[route_id], checksums) != membership.checksums[route_id]:
            raise MaterialSynthesisError("resolved bytes do not prove the approved route token")
        files_by_route[route_id] = {
            uri: {"kind": "pdf" if file.physical.suffix.lower() == ".pdf" else "text",
                  "path": file.relative, "sha": file.sha256}
            for uri, file in files.items()
        }

    required = []
    for cite in membership.citations:
        materials = files_by_route[cite.route_id]
        if not cite.locator:
            raise MaterialSynthesisError("approved evidence locator is empty")
        uri = _evidence_material(materials, cite.locator, where=cite.route_id)
        file = materials[uri]
        filename = _evidence_filename(cite.locator)
        if (filename is not None and not _evidence_uri_matches_filename(uri, filename)
                and filename not in {file["path"], Path(file["path"]).name}):
            raise MaterialSynthesisError("approved evidence names a different file")
        ranges = [cite.inspected_range] if cite.inspected_range else parse_locator_page_ranges(cite.locator)
        if file["kind"] == "pdf":
            if not ranges or any(not 1 <= start <= end for start, end in ranges):
                raise MaterialSynthesisError("approved PDF evidence needs an exact page range")
            required.append((file["path"], file["sha"], max(end for _, end in ranges)))
        elif not cite.inspected_range and ranges:
            raise MaterialSynthesisError("approved text evidence cannot cite PDF pages")
    return tuple(required)

def material_synthesis_freshness(
    root: Path,
    unit_id: str,
    value: dict[str, Any],
    *,
    repo=None,
    cache: dict[Path, str] | None = None,
    current_basis: dict[str, Any] | None = None,
    obs: MaterialObservations | None = None,
) -> dict[str, Any]:
    """Return derived freshness without trusting a stored status flag."""
    if cache is None:
        cache = {}
    if obs is None:
        obs = LiveMaterialObservations(root)
    reasons: list[str] = []
    try:
        current = (current_unit_material_basis(root, unit_id, repo=repo, cache=cache, obs=obs)
                   if current_basis is None else current_basis)
    except Exception:
        # A published historical dossier remains useful evidence even when its
        # current basis can no longer be resolved.  Keep the projection
        # deliberately content-free here: diagnostics can report the detailed
        # local failure, while an ordinary manifest exposes only a stable code.
        return {"status": "stale", "reasons": ["current-basis-unavailable"]}
    basis = value.get("basis") or {}
    for field in COMPARED_BASIS_FIELDS:
        if basis.get(field) != current.get(field):
            reasons.append(field)
    refs = [ref for row in value.get("route_assessments", []) or []
            if isinstance(row, dict)
            for ref in (row.get("analysis_refs", []) or [])]
    if refs:
        notes_repo = repo if repo is not None else load_repo(root)
        # Observe every reference, even after one proves stale: callers bind
        # all observed source bytes into continuation identities.
        problems = [_analysis_ref_problem(root, notes_repo, ref, cache=cache, obs=obs)
                    for ref in refs]
        if any(problem is not None for problem in problems):
            reasons.append(ANALYSIS_REFS_STALE)
    return {"status": "current" if not reasons else "stale", "reasons": reasons}


def material_synthesis_completeness(
    root: Path,
    unit_id: str,
    value: dict[str, Any],
    *,
    repo=None,
) -> dict[str, Any]:
    """Derive current route coverage while retaining every historical row.

    Counts describe assessments whose route IDs still belong to the unit.  A
    removed route remains visible in the raw dossier and is called out as an
    orphan; a new route appears as missing.  No current-basis validation is
    used as a publication filter.
    """
    try:
        repo = load_repo(root) if repo is None else repo
        current_route_ids = sorted(
            str(route["id"])
            for route in _rich_routes(repo, unit_id)
            if isinstance(route.get("id"), str)
        )
    except Exception:
        current_route_ids = []

    assessments = [
        row for row in (value.get("route_assessments") or [])
        if isinstance(row, dict) and isinstance(row.get("route_id"), str)
    ]
    by_route: dict[str, dict[str, Any]] = {}
    duplicate_route_ids = {
        route_id for route_id, count in Counter(current_route_ids).items()
        if count > 1
    }
    for assessment in assessments:
        route_id = str(assessment["route_id"])
        if route_id in by_route:
            duplicate_route_ids.add(route_id)
            continue
        by_route[route_id] = assessment

    current = set(current_route_ids)
    assessed = set(by_route)
    missing_route_ids = sorted(current - assessed)
    orphaned_route_ids = sorted(assessed - current)
    status_counts = {
        "deep_reviewed_count": 0,
        "screened_count": 0,
        "unevaluated_count": 0,
        "unavailable_count": 0,
    }
    status_keys = {
        "deep-reviewed": "deep_reviewed_count",
        "screened": "screened_count",
        "unevaluated": "unevaluated_count",
        "unavailable": "unavailable_count",
    }
    for route_id in sorted(current & assessed):
        key = status_keys.get(by_route[route_id].get("review_status"))
        if key is not None:
            status_counts[key] += 1

    assessed_current_count = len(current & assessed)
    classified_count = sum(status_counts.values())
    complete = (
        bool(current_route_ids)
        and not missing_route_ids
        and not orphaned_route_ids
        and not duplicate_route_ids
        and assessed_current_count == classified_count
    )
    return {
        "complete": complete,
        "current_route_count": len(current_route_ids),
        "assessed_route_count": assessed_current_count,
        **status_counts,
        "missing_route_ids": missing_route_ids,
        "orphaned_route_ids": orphaned_route_ids,
        "duplicate_route_ids": sorted(duplicate_route_ids),
    }


def synthesis_destination(root: Path, unit_id: str, *, repo=None) -> Path:
    repo = load_repo(root) if repo is None else repo
    unit = repo.units.get(unit_id)
    if unit is None:
        raise MaterialSynthesisError(f"unit not found: {unit_id}")
    return unit.path.parent / "material-synthesis.yaml"
