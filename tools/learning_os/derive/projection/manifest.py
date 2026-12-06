"""The atomic v2 projection every interface reads.

The per-domain rules live in ``genout/projection``; what remains here is the
assembly — which projectors run, in what order their records appear, and the
exact shape published under the contract. That shape is the interface, so it is
worth being able to read it on one screen.

The assembly itself is decomposed into explicit stages
(``project_manifest_records``, ``derive_manifest_collections``,
``assemble_manifest_semantic_payload``, ``publish_manifest_metadata``) so the
incremental shadow graph can reuse the semantic stages node by node.
``build_manifest()`` stays the production authority and its output is
byte-for-byte identical to the pre-decomposition implementation.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path

from learning_os.derive.garden import project_garden_entries
from learning_os.derive.projection.atlas import build_domain_catalog
from learning_os.derive.projection.common import count_inbox_items as count_inbox_items
from learning_os.derive.projection.common import git_state as _git_state
from learning_os.derive.projection.common import json_header as _json_header
from learning_os.derive.projection.coordination import adoption_counts
from learning_os.derive.projection.modules_view import academic_deadlines as _academic_deadlines
from learning_os.derive.projection.projection import (
    build_counts,
    build_indexes,
    build_module_concept_edges,
    build_progress,
    project_collections,
    project_concepts,
    project_coordination,
    project_module_source_maps,
    project_modules,
    project_notes,
    project_programs,
    project_project_aliases,
    project_sources,
    project_study_maps,
    project_thematic_groups,
    project_topics,
    project_unit_material_syntheses,
    project_units,
    project_workspaces,
)
from learning_os.derive.projection.review import build_review_items
from learning_os.domain.curriculum.stages import resolve_resume_target
from learning_os.domain.failures import TransactionFailure, unreadable_refusal
from learning_os.domain.snapshot import Repo
from learning_os.store.contracts.manifest_contract import (
    declared_closure_sha256,
    declared_schema_sha256,
    declared_version,
    enforce,
)
from learning_os.store.fingerprint import source_fingerprint
from learning_os.store.revisions import load_revisions


def require_publishable_manifest_repo(repo: Repo) -> None:
    """Refuse to publish a manifest when canonical records were unreadable.

    The loader skips malformed records and records them in
    ``repo.parse_failures``; publishing anyway would silently omit them.
    Both the production projector and the incremental shadow call this
    before any evaluation or cache mutation, so the two cannot disagree
    about what "publishable" means (F1).
    """
    if repo.parse_failures:
        raise TransactionFailure(unreadable_refusal(repo.root, repo.parse_failures, "publish the manifest"))


def load_manifest_revisions(root: Path) -> dict[str, int]:
    """Artifact revisions minus gateway quarantine tokens.

    The shared revision ledger also protects deliberately opened quarantine
    transactions. Those tokens are gateway concurrency state, not normal
    LearningOS projection data: exposing their candidate/catalog IDs here
    would leak Future Master's Planning into the ordinary manifest even when
    every authored quarantine file is correctly ignored by the loader.
    """
    all_artifact_revisions = load_revisions(root)
    master_planning_revision_prefixes = (
        "candidate-module-",
        "candidate-source-",
        "candidate-comparison-",
        "master-planning-",
        "master-promotion-",
    )
    return {
        artifact_id: revision
        for artifact_id, revision in all_artifact_revisions.items()
        if not artifact_id.startswith(master_planning_revision_prefixes)
    }


def _projected_revision(
    artifact_revisions: dict[str, int],
    record_id: str,
    data: dict | None = None,
) -> int:
    embedded = (data or {}).get("revision", 0)
    return artifact_revisions.get(
        record_id, embedded if isinstance(embedded, int) else 0
    )


def project_manifest_prerequisites(
    repo: Repo,
    projected_revision: Callable[[str, dict | None], int],
) -> dict:
    """Pre-record projections some projectors consume as inputs.

    The source-map projection both feeds ``project_study_maps`` (expansion
    inputs) and is spliced into ``records``; the material syntheses are
    spliced into ``records`` and reused by ``build_indexes``.
    """
    return {
        "thematic_groups": project_thematic_groups(repo),
        "topics": project_topics(repo),
        "unit_material_syntheses": project_unit_material_syntheses(repo),
        "source_maps": project_module_source_maps(repo, projected_revision),
    }


#: Published record-group sequence. Record order is part of the published
#: file; both the production projector and the derived shadow splice
#: through this order so the two cannot drift.
RECORD_SPLICE_ORDER = (
    "notes",
    "concepts",
    "sources",
    "project_aliases",
    "modules",
    "collections",
    "workspaces",
    "programs",
    "units",
    "study_maps",
    "source_maps",
    "unit_material_syntheses",
    "coordination",
)


def splice_manifest_records(groups: dict[str, list]) -> list[dict]:
    """Concatenate per-domain record groups in published order."""
    records: list[dict] = []
    for name in RECORD_SPLICE_ORDER:
        records.extend(groups[name])
    return records


def project_manifest_records(
    repo: Repo,
    projected_revision: Callable[[str, dict | None], int],
    source_maps: list,
    unit_material_syntheses: list,
) -> list[dict]:
    """Every canonical record in published order.

    Record order is part of the published file. Each projector owns one
    domain's shape; RECORD_SPLICE_ORDER owns the sequence they appear in.
    """
    return splice_manifest_records({
        "notes": project_notes(repo),
        "concepts": project_concepts(repo),
        "sources": project_sources(repo, projected_revision),
        "project_aliases": project_project_aliases(repo),
        "modules": project_modules(repo, projected_revision),
        "collections": project_collections(repo, projected_revision),
        "workspaces": project_workspaces(repo, projected_revision),
        "programs": project_programs(repo, projected_revision),
        "units": project_units(repo, projected_revision),
        "study_maps": project_study_maps(repo, projected_revision, source_maps),
        "source_maps": list(source_maps),
        "unit_material_syntheses": list(unit_material_syntheses),
        "coordination": project_coordination(repo),
    })


def build_manifest_relations(repo: Repo) -> list[dict]:
    """Concept relations in canonical sorted order with a fixed key shape."""
    from learning_os.domain.relations import enriched_relation
    from learning_os.store.practice import relation_evidence_state

    out = []
    for r in sorted(repo.relations,
                    key=lambda r: (str(r.get("from")), str(r.get("type")), str(r.get("to")))):
        row = enriched_relation(r)
        out.append({
            "from": row.get("from"), "type": row.get("type"), "to": row.get("to"),
            "context": row.get("context"), "source": row.get("source"),
            "origin": row["origin"], "status": row["status"],
            "pinned": row["pinned"], "status_reason": row.get("status_reason"),
            "evidence_disputed": row["evidence_disputed"],
            "evidence": row["evidence"],
            "evidence_state": relation_evidence_state(repo, row),
        })
    return out


def derive_manifest_collections(records: list[dict]) -> dict[str, list]:
    """Typed views over the flat record list (filters only, no recompute)."""
    return {
        "programs": [r for r in records if r.get("type") == "program"],
        "modules": [r for r in records if r.get("type") == "module"],
        "units": [r for r in records if r.get("type") == "unit"],
        "study_maps": [r for r in records if r.get("type") == "study-map"],
        "module_source_maps": [
            r for r in records if r.get("type") == "module-source-map"
        ],
        "topic_packs": [r for r in records if r.get("type") == "topic-pack"],
    }


def build_manifest_stages(study_maps: list[dict]) -> list[dict]:
    """Flat by-id stage index; ``study_maps[].stages`` stays the ordering authority."""
    return [
        {**stage, "study_map_id": study_map["id"],
         "unit_id": study_map["unit_id"], "module_id": study_map["module_id"]}
        for study_map in study_maps for stage in study_map.get("stages", [])
    ]


def build_manifest_semesters(programs: list[dict]) -> list[dict]:
    return [
        {**semester, "program_id": program["id"]}
        for program in programs for semester in program.get("semesters", []) or []
    ]


def project_manifest_ai_actions(repo: Repo) -> dict:
    """AI action state remains an optional additive subsystem."""
    from learning_os.derive.ai_actions import project_ai_actions
    return project_ai_actions(repo)


def publish_manifest_metadata(
    repo: Repo,
    generated_at: str,
    git_state: tuple[str | None, bool] | None = None,
) -> dict:
    """Publication/runtime metadata: identity of this build, not its meaning.

    Fingerprint, git state, timestamp, and declared contract version/shape
    are stamped fresh on every publication and never participate in reusable
    semantic state. A snapshot transaction passes the revision+dirty pair it
    admitted for the attempt (G1b); ``None`` reads live, as legacy does.
    """
    generated_meta = _json_header(generated_at)
    revision, dirty = git_state if git_state is not None else _git_state(repo.root)
    fingerprint = source_fingerprint(repo)
    generated_meta.update({
        # Read from system/contracts/manifest-contract.yaml, never hardcoded:
        # the version announced and the shape declared must have one source.
        "closure_sha256": declared_closure_sha256(repo.root),
        "contract_version": declared_version(repo.root),
        "schema_sha256": declared_schema_sha256(repo.root),
        "snapshot_id": f"sha256:{fingerprint}",
        "source_fingerprint": fingerprint,
        "source_revision": revision,
        "source_dirty": dirty,
    })
    return generated_meta


def assemble_manifest_semantic_payload(
    repo: Repo,
    backlinks: dict | None,
    *,
    records: list[dict],
    relations: list[dict],
    thematic_groups: dict,
    topics_v2: list,
    artifact_revisions: dict[str, int],
    collections: dict[str, list],
    stages_v2: list[dict],
    module_concept_edges: list,
    semesters_v2: list[dict],
    unit_material_syntheses_v2: list,
    garden_entries: list,
    review_items: list,
    ai_projection: dict,
    indexes: dict,
    progress: dict,
    counts: dict,
    project_aliases: dict[str, str],
    resume_pointer: dict | None,
    academic_deadlines: list[dict],
) -> dict:
    """The complete semantic body: every payload key except ``_generated``."""
    from learning_os.derive.projection.atlas_boards import build_atlas_boards
    return {
        "records": records,
        # The domain catalog (D5): ordered ids, labels and one-based positions,
        # assembled once here from the published records themselves — every
        # domain id the notes (buckets) and shelves (domains) reference is
        # covered, so interfaces read the catalog instead of re-deriving it.
        "domains": build_domain_catalog(
            (row.get("domain_bucket") or "cross-domain"
             for row in records if row.get("type") == "note"),
            (row.get("domain") or "cross-domain"
             for row in records if row.get("type") in {"collection", "topic-pack"}),
            (hint
             for rec in repo.concepts.values()
             if not rec.get("deprecated")
             for hint in (rec.get("domain_hints") or ())),
        ),
        "relations": relations,
        # Backlinks are part of the SAME atomic manifest snapshot. The legacy
        # backlinks.json remains as a compatibility view, but interfaces never
        # need to race two separately-written files again.
        "backlinks": {k: v for k, v in (backlinks or {}).items() if k != "_generated"},
        # Interface convenience: every academic date an interface can render
        # with no Python running at all — registered attempts, available
        # sittings that have no attempt yet, and grouped registration windows,
        # already ordered. `_academic_deadlines` correlates attempts with
        # `examination.sittings` here so no interface repeats that rule.
        #
        # There is deliberately no separate `exam_spine` key: it was a strict
        # subset of this list (registered attempts only) and a second shape for
        # the same facts. `exam_spine` survives as the helper behind
        # the Markdown views and `los.py status --json` (ADR-006, 2026-08-03).
        "academic_deadlines": academic_deadlines,
        "thematic_groups": thematic_groups,
        "topics": topics_v2,
        "topic_packs": collections["topic_packs"],
        "project_aliases": dict(sorted(project_aliases.items())),
        "artifact_revisions": dict(sorted(artifact_revisions.items())),
        "programs": collections["programs"],
        "semesters": semesters_v2,
        "modules": collections["modules"],
        "units": collections["units"],
        "study_maps": collections["study_maps"],
        "stages": stages_v2,
        "module_concept_edges": module_concept_edges,
        "atlas_boards": build_atlas_boards(repo, indexes)[0],
        "module_source_maps": collections["module_source_maps"],
        "unit_material_syntheses": unit_material_syntheses_v2,
        "resume_pointer": dict(resume_pointer or {}),
        "garden_entries": garden_entries,
        "review_items": review_items,
        "ai_actions": ai_projection["ai_actions"],
        "indexes": indexes,
        "progress": progress,
        "counts": counts,
    }


def build_manifest(repo: Repo, generated_at: str, backlinks: dict | None = None,
                   enforce_contract: bool = True) -> dict:
    """The COMPLETE machine-readable projection of the repository (ADR-001):
    every canonical record (notes incl. attachments/evidence/contexts, concepts,
    sources, modules incl. attempts, workspaces, coordination) plus all
    relations. A consumer needing repository state should read this file, not
    parse the tree.

    ADR-006 addendum (2026-08-03, fourth): this is also the INTERFACE contract.
    Every field an interface would otherwise re-derive by parsing Markdown or
    YAML is projected here — workspace `next_action`/`objective`, source
    `url`/`material`/`evaluations`, note `domain`/`summary`, and structured
    `academic_deadlines`. Usability lives in the interface; deriving meaning
    stays here, once. If a UI needs to regex a canonical file, that is a
    manifest bug.

    One fact, one shape: where a projection could be expressed two ways the
    manifest carries exactly one. `academic_deadlines` replaced the narrower
    `exam_spine` key (2026-08-03), and `stages` is the flat by-id index for
    stage lookup while `study_maps[].stages` stays the ordering authority —
    an index plus an ordered list, never two copies of the same access path."""
    require_publishable_manifest_repo(repo)

    artifact_revisions = load_manifest_revisions(repo.root)
    projected_revision = partial(_projected_revision, artifact_revisions)
    prerequisites = project_manifest_prerequisites(repo, projected_revision)
    records = project_manifest_records(
        repo,
        projected_revision,
        prerequisites["source_maps"],
        prerequisites["unit_material_syntheses"],
    )
    relations = build_manifest_relations(repo)
    generated_meta = publish_manifest_metadata(repo, generated_at)
    collections = derive_manifest_collections(records)
    stages_v2 = build_manifest_stages(collections["study_maps"])
    module_concept_edges = build_module_concept_edges(
        modules=collections["modules"], units=collections["units"],
        stages=stages_v2, concepts=repo.concepts,
    )
    indexes = build_indexes(
        repo, records,
        modules_v2=collections["modules"], units_v2=collections["units"],
        study_maps_v2=collections["study_maps"],
        source_maps_v2=collections["module_source_maps"],
        unit_material_syntheses_v2=prerequisites["unit_material_syntheses"],
        module_concept_edges=module_concept_edges,
    )
    progress = build_progress(
        collections["modules"], collections["units"], collections["study_maps"]
    )
    semesters_v2 = build_manifest_semesters(collections["programs"])
    inbox_items = count_inbox_items(repo.root)
    # Garden existence and basic metadata are Core facts. Optional AI state may
    # enrich these rows, but cannot own or erase them.
    garden_entries = project_garden_entries(repo)

    # Review membership is also a Core decision. Interfaces render these
    # records; they do not reconstruct queues from counts or filesystem walks.
    review_items = build_review_items(
        repo,
        collections["units"],
        collections["study_maps"],
    )

    ai_projection = project_manifest_ai_actions(repo)
    adoption = adoption_counts(repo)
    counts = build_counts(
        repo,
        thematic_groups=prerequisites["thematic_groups"],
        topics_v2=prerequisites["topics"],
        topic_packs_v2=collections["topic_packs"],
        programs_v2=collections["programs"], modules_v2=collections["modules"],
        units_v2=collections["units"], stages_v2=stages_v2,
        inbox_items=inbox_items, garden_entries=garden_entries,
        ai_requests=ai_projection["ai_actions"]["requests"], adoption=adoption,
    )
    payload = {
        "_generated": generated_meta,
        **assemble_manifest_semantic_payload(
            repo,
            backlinks,
            records=records,
            relations=relations,
            thematic_groups=prerequisites["thematic_groups"],
            topics_v2=prerequisites["topics"],
            artifact_revisions=artifact_revisions,
            collections=collections,
            stages_v2=stages_v2,
            module_concept_edges=module_concept_edges,
            semesters_v2=semesters_v2,
            unit_material_syntheses_v2=prerequisites["unit_material_syntheses"],
            garden_entries=garden_entries,
            review_items=review_items,
            ai_projection=ai_projection,
            indexes=indexes,
            progress=progress,
            counts=counts,
            project_aliases=repo.project_aliases,
            resume_pointer=repo.resume_pointer
            if resolve_resume_target(repo) is not None else None,
            academic_deadlines=_academic_deadlines(repo),
        ),
    }
    # The published shape is a versioned interface, so the producer proves it
    # still matches what it announced. Adding a top-level key while continuing
    # to call the projection v2 is what turned UI CI red on 2026-08-08; that
    # class of mistake now fails here, in Core's own test run, instead of in a
    # downstream repository after the push.
    if enforce_contract:
        enforce(payload, repo.root)
    return payload
