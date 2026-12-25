"""Stage projection for study maps.

A study map carries an ordered list of stages with resolvable resources and one
working note. The rule lives here once, so a resource resolution cannot be fixed
for one reader and not another.
"""

from __future__ import annotations

from collections.abc import Iterable

from learning_os.derive.projection.common import git_last_commit as _git_last_commit
from learning_os.domain.curriculum.stages import entry_resource, stage_concepts, stage_is_open
from learning_os.domain.snapshot import Repo
from learning_os.store.layout import PathBoundaryError, read_text_inside, resolved_inside
from learning_os.store.materials.resolution import (
    project_material_resource as _project_material_resource,
)

_OPEN_TARGET_KEYS = (
    "material_uri",
    "material_path",
    "material_exists",
    "url",
    "vault_path",
)

# Runtime V0 fields live on canonical stages for the loader only. The v9
# manifest pair has no consumer for them, so the projection strips them to
# keep the strict v9 contract valid until a real UI need reintroduces them.
# runtime_review joins them: review accountability is validator state, and no
# interface reads it yet (an Open Learner Model UI would be the v10 case).
_RUNTIME_ONLY_STAGE_KEYS = ("runtime_target", "runtime_review")
_RUNTIME_ONLY_RESOURCE_KEYS = ("affordance", "independent_evidence")
# Canonical-only resource state with no manifest consumer: the validator
# reads the scaffolding record straight from the study map, and no
# interface needs it yet. Same strip-until-needed treatment as above.
_CORE_ONLY_RESOURCE_KEYS = ("node_scaffold_note",)
# Canonical-only stage state with no manifest consumer: the validator links a
# stage to its knowledge node through this key, and no interface reads it
# yet. Projecting it would change the published shape (an interface change
# under manifest-contract rules), so it stays Core-side until a UI need names
# it — the same strip-until-needed treatment as the runtime keys above.
# Structured stage progress joins the list: resume reads it from the study
# map, and no interface needs it projected yet.
_CORE_ONLY_STAGE_KEYS = ("knowledge_node_id", "ability_ids", "progress")


def _has_direct_open_target(resource: dict) -> bool:
    """Whether a projected row names one usable file or website.

    A missing material path is not a target, even when its descriptive locator
    happened to end in ``.pdf``.  Treating that path as openable is how range
    locators such as "lecture 01 through lecture 11.pdf" reached the system
    file browser instead of a lecture.
    """
    if resource.get("url"):
        return True
    vault_path = resource.get("vault_path")
    if isinstance(vault_path, str) and vault_path \
            and not vault_path.startswith("material://"):
        return True
    return bool(
        resource.get("material_path")
        and resource.get("material_exists") is True
    )


def _route_target(resource: dict, routes: Iterable[dict]) -> dict | None:
    """Find the one lecture route that owns this stage-resource label.

    Study maps intentionally keep pedagogical prose in ``locator``; generated
    maps append the route angle there, so it is not a stable file identity.
    The source id plus the route title is stable and preserves meaning.  A
    unique match can therefore supply the already-resolved route target.  An
    ambiguous or non-openable match fails closed rather than opening the
    source's collection directory.
    """
    route_id = resource.get("route_id")
    if route_id:
        matches = [
            route for route in routes
            if route.get("id") == route_id and _has_direct_open_target(route)
        ]
        return matches[0] if len(matches) == 1 else None

    source_id = resource.get("source_id")
    label = resource.get("label")
    if not source_id or not label:
        return None
    matches = [
        route for route in routes
        if route.get("source_id") == source_id
        and route.get("title") == label
        and _has_direct_open_target(route)
    ]
    return matches[0] if len(matches) == 1 else None


def _project_stage_resource(repo: Repo, resource: dict,
                            routes: Iterable[dict],
                            location_cache: dict[str, object] | None = None) -> dict:
    projected = _without_runtime_keys(
        _project_material_resource(repo, resource, location_cache=location_cache),
        _RUNTIME_ONLY_RESOURCE_KEYS + _CORE_ONLY_RESOURCE_KEYS)
    if _has_direct_open_target(projected):
        return projected
    route = _route_target(projected, routes)
    if route is None:
        return projected
    return {
        **projected,
        "route_id": route.get("id"),
        **{
            key: route[key]
            for key in _OPEN_TARGET_KEYS
            if route.get(key) is not None
        },
    }


def _without_runtime_keys(record: dict, keys: tuple[str, ...]) -> dict:
    if not isinstance(record, dict) or not any(key in record for key in keys):
        return record
    return {k: v for k, v in record.items() if k not in keys}


def project_stages(repo: Repo, data: dict,
                   resource_routes: Iterable[dict] = (),
                   git_table: dict[str, str] | None = None,
                   location_cache: dict[str, object] | None = None) -> list[dict]:
    """Project ``data['stages']`` with resources resolved and notes inlined.

    Each stage names its working note in ``working_note``. A snapshot
    transaction passes its attempt table; ``None`` reads live.
    """
    projected_stages: list[dict] = []
    unit = repo.units.get(str(data.get("unit_id")))
    for stage in data.get("stages", []) or []:
        projected = _without_runtime_keys(
            dict(stage), _RUNTIME_ONLY_STAGE_KEYS + _CORE_ONLY_STAGE_KEYS
        )
        if isinstance(stage, dict):
            projected["is_open"] = stage_is_open(stage)
            if (concepts := stage_concepts(stage, unit.data if unit else None)) is not None:
                projected["concepts"] = concepts
        if isinstance(stage, dict) and isinstance(stage.get("resources"), list):
            projected_resources = [
                _project_stage_resource(repo, resource, resource_routes, location_cache)
                if isinstance(resource, dict) else resource
                for resource in stage["resources"]
            ]
            projected["resources"] = projected_resources
            entry = entry_resource(projected)
            for resource in projected_resources:
                if isinstance(resource, dict):
                    resource["is_entry"] = resource is entry
        elif isinstance(stage, dict) and "resources" not in stage:
            # The manifest contract publishes a stable collection even when a
            # stage has no resource rows.  Preserve malformed authored values
            # so schema validation still fails closed.
            projected["resources"] = []
        note_ref = stage.get("working_note") if isinstance(stage, dict) else None
        note_file = repo.root / str(note_ref) if note_ref else None
        try:
            if note_file:
                resolved_inside(repo.root, note_file)
                projected["notes_text"] = read_text_inside(
                    repo.root, note_file, errors="replace")
            else:
                raise FileNotFoundError
            projected["notes_updated"] = _git_last_commit(
                repo.root, note_file.relative_to(repo.root).as_posix(), git_table)
        except (OSError, PathBoundaryError, ValueError):
            projected["notes_text"] = ""
            projected["notes_updated"] = None
        projected_stages.append(projected)
    return projected_stages
