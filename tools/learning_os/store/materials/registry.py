"""Registered PDF ownership shared by validation and search without index or model imports."""

from __future__ import annotations

from pathlib import Path

from learning_os.domain.material_refs import unit_routes
from learning_os.domain.snapshot import Repo
from learning_os.store.fs import iter_non_symlink_files
from learning_os.store.materials.resolution import (
    resolve_material_target,
    resolve_route_material_files,
)


def relative_materials_path(materials_root: Path, target: Path) -> str | None:
    """The physical materials-root-relative path of one resolved file."""
    try:
        return target.relative_to(materials_root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def registered_pdf_claims(repo: Repo) -> dict[str, list[tuple[str, str]]]:
    """Observe the source registry's exact-file, folder, route, and source-root claims once."""
    boundary = repo.learningos_root / "materials"
    materials_root = boundary.resolve()
    resolution_root = repo.materials_root
    claims: dict[str, list[tuple[str, str]]] = {}
    subfolder_roots: list[tuple[str, Path]] = []
    for source_id, source in sorted(repo.sources.items()):
        material = source.get("material")
        if not isinstance(material, str) or not material.strip():
            continue
        try:
            target = resolve_material_target(
                material, resolution_root=resolution_root, boundary_root=boundary,
            ).resolve(strict=True)
        except (OSError, ValueError):
            continue
        is_folder = target.is_dir()
        binding = "folder" if is_folder else "exact-file"
        files = iter_non_symlink_files(target) if is_folder else [target]
        for path in files:
            if path.suffix.lower() == ".pdf" and path.is_file():
                relative = relative_materials_path(materials_root, path)
                if relative is not None:
                    claims.setdefault(relative, []).append((source_id, binding))
        if is_folder and material.startswith(f"material://{source_id}/"):
            try:
                source_root = resolve_material_target(
                    f"material://{source_id}",
                    resolution_root=resolution_root,
                    boundary_root=boundary,
                ).resolve(strict=True)
            except (OSError, ValueError):
                source_root = None
            if source_root is not None and source_root.is_dir() and source_root != target:
                subfolder_roots.append((source_id, source_root))

    # Pass 2a: PDFs explicitly routed under a registered source (matching verify_source_membership).
    route_claims: dict[str, set[str]] = {}
    location_cache: dict[str, object] = {}
    for unit in repo.units.values():
        source_map = repo.module_source_maps.get(unit.module_id, {})
        for route in unit_routes(source_map, unit.module_id, unit.id):
            route_source = route.get("source_id")
            if not isinstance(route_source, str) or route_source not in repo.sources:
                continue
            for resolved_file in resolve_route_material_files(
                repo, route, location_cache=location_cache,
            ):
                path = resolved_file.path.resolve()
                if path.suffix.lower() != ".pdf" or not path.is_file():
                    continue
                relative = relative_materials_path(materials_root, path)
                if relative is not None and relative not in claims:
                    route_claims.setdefault(relative, set()).add(route_source)
    for relative, owners in route_claims.items():
        claims[relative] = [(sid, "folder") for sid in sorted(owners)]

    # Pass 2b: unclaimed sibling PDFs under a subfolder-registered directory source's own root
    # (e.g. exercise-slides/ and bonus-exercises/ beside lecture-slides/ for the same course).
    fallback_claims: dict[str, set[str]] = {}
    for source_id, source_root in subfolder_roots:
        for path in iter_non_symlink_files(source_root):
            if path.suffix.lower() != ".pdf" or not path.is_file():
                continue
            relative = relative_materials_path(materials_root, path)
            if relative is not None and relative not in claims:
                fallback_claims.setdefault(relative, set()).add(source_id)
    for relative, owners in fallback_claims.items():
        claims[relative] = [(sid, "folder") for sid in sorted(owners)]
    return claims


def material_source_index(repo: Repo) -> dict[str, list[str]]:
    """Return canonical materials-relative PDF paths and their registered owners."""
    return {path: [source_id for source_id, _ in claims]
            for path, claims in registered_pdf_claims(repo).items()}


def material_owners(repo: Repo) -> dict[str, tuple[str, ...]]:
    """Canonical path -> sorted unique registered owners (all ambiguity kept)."""
    return {
        path: tuple(sorted(set(owners)))
        for path, owners in material_source_index(repo).items()
    }
