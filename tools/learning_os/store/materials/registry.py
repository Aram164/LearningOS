"""Registered PDF ownership and four-layer material identity without index or model imports."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from learning_os.domain.material_inventory import manifest_handle_lookup
from learning_os.domain.material_refs import unit_routes
from learning_os.domain.snapshot import Repo
from learning_os.store.fs import iter_non_symlink_files
from learning_os.store.materials.resolution import (
    resolve_material_target,
    resolve_route_material_files,
)

OwnershipKind = Literal[
    "exact-file",
    "folder-collection",
    "ambiguous-sources",
    "unregistered",
]

WorkBasis = Literal[
    "registered-exact-source",
    "registered-identifier",
    "manifest-replacement",
    "unregistered-document",
]

_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_AUTHORITATIVE_ID_KEYS = frozenset({"doi", "arxiv", "pmcid", "isbn", "eisbn"})
_WORK_EQUIVALENCE_ID_KEYS = frozenset({"doi", "arxiv", "pmcid"})


@dataclass(frozen=True)
class MaterialIdentity:
    """Four-layer identity separating document bytes, ownership, collections, and works.

    1. ``document_key`` / ``sha256``: exact file bytes (never conflated across digests).
    2. ``ownership_kind`` / ``source_ids`` / ``exact_source_id``: registered registry claims.
    3. ``collection_ids``: typed folder-source collection membership (never work equivalence).
    4. ``work_key`` / ``work_basis`` / ``earlier_of_sha256``: authoritative work identity,
       failing closed (``work_key=None``) whenever equivalence is unregistered.
    """

    document_key: str
    sha256: str | None
    material_relpath: str | None
    ownership_kind: OwnershipKind
    source_ids: tuple[str, ...]
    exact_source_id: str | None
    ambiguous: bool
    collection_ids: tuple[str, ...]
    work_key: str | None
    work_basis: WorkBasis
    authoritative_identifiers: tuple[tuple[str, str], ...] = ()
    earlier_of_sha256: str | None = None
    source_title: str | None = None
    source_year: int | None = None


def relative_materials_path(materials_root: Path, target: Path) -> str | None:
    """The physical materials-root-relative path of one resolved file."""
    try:
        return target.relative_to(materials_root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def registered_pdf_claims(
    repo: Repo, *, observe_path: Callable[[Path], object] | None = None,
) -> dict[str, list[tuple[str, str]]]:
    """Observe the source registry's exact-file, folder, route, and source-root claims once."""
    boundary = repo.learningos_root / "materials"
    if observe_path is not None:
        observe_path(boundary / ".flat")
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
                material, resolution_root=resolution_root, boundary_root=boundary, observe_link=observe_path,
            ).resolve(strict=True)
        except (OSError, ValueError):
            continue
        is_folder = target.is_dir()
        binding = "folder" if is_folder else "exact-file"
        files = iter_non_symlink_files(target, visit_directory=observe_path) if is_folder else [target]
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
                    boundary_root=boundary, observe_link=observe_path,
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
                repo, route, location_cache=location_cache, observe_link=observe_path,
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
        for path in iter_non_symlink_files(source_root, visit_directory=observe_path):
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


def _normalize_sha256(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    bare = value.strip().removeprefix("sha256:").lower()
    return bare if _HEX_SHA256_RE.fullmatch(bare) else None


def _normalize_relpath(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or cleaned.startswith("materials/"):
        return None
    parts = [part for part in cleaned.split("/") if part and part != "."]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _extract_authoritative_identifiers(source: Mapping[str, object]) -> tuple[tuple[str, str], ...]:
    raw = source.get("identifiers")
    if not isinstance(raw, Mapping):
        return ()
    found: list[tuple[str, str]] = []
    for key, val in raw.items():
        if not isinstance(key, str) or not isinstance(val, str):
            continue
        k = key.strip().lower()
        v = " ".join(val.strip().lower().split())
        if k in _AUTHORITATIVE_ID_KEYS and v:
            found.append((k, v))
    return tuple(sorted(set(found)))


def _manifest_replacement_map(root: Path) -> dict[str, tuple[str, str]]:
    """Read ``records/materials-manifest.yaml`` once: ``old_sha256 -> (current_sha256, rel)``."""
    path = Path(root) / "records" / "materials-manifest.yaml"
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    mapping: dict[str, tuple[str, str]] = {}
    for rel in sorted(str(key) for key in files):
        entry = files.get(rel)
        if not isinstance(entry, dict):
            continue
        current_sha = _normalize_sha256(
            entry.get("sha256") if isinstance(entry.get("sha256"), str) else None
        )
        if current_sha is None:
            continue
        earlier_rows = entry.get("earlier")
        if not isinstance(earlier_rows, list):
            continue
        for row in earlier_rows:
            if not isinstance(row, dict):
                continue
            old_sha = _normalize_sha256(
                row.get("sha256") if isinstance(row.get("sha256"), str) else None
            )
            if old_sha is not None and old_sha != current_sha and old_sha not in mapping:
                mapping[old_sha] = (current_sha, rel)
    return mapping


def resolve_material_identity(
    repo: Repo,
    *,
    sha256: str | None = None,
    material_path: str | None = None,
    claims: Mapping[str, Sequence[tuple[str, str]]] | None = None,
    documents: Mapping[str, tuple[str, int]] | None = None,
    replacements: Mapping[str, tuple[str, str]] | None = None,
) -> MaterialIdentity:
    """Resolve one PDF's four-layer identity strictly from authoritative Core records.

    Zero filename/stem heuristics and zero title-matching inference: folder
    ownership yields typed ``collection_ids`` with ``work_key=None`` (fail closed).
    """
    norm_sha = _normalize_sha256(sha256)
    relpath = _normalize_relpath(material_path)
    if relpath is None and norm_sha is not None and documents is not None:
        doc_row = documents.get(norm_sha)
        if doc_row is not None:
            relpath = _normalize_relpath(doc_row[0])

    earlier_of: str | None = None
    replacement_rel: str | None = None
    if norm_sha is not None:
        if replacements is not None:
            hit = replacements.get(norm_sha)
            if hit is not None:
                earlier_of, replacement_rel = hit
        else:
            found = manifest_handle_lookup(repo.root, norm_sha[:12])
            if (
                isinstance(found, dict)
                and found.get("earlier") is True
                and found.get("old_sha256") == norm_sha
            ):
                raw_cur = found.get("current_sha256")
                cur_sha = _normalize_sha256(raw_cur) if isinstance(raw_cur, str) else None
                if cur_sha is not None and cur_sha != norm_sha:
                    earlier_of = cur_sha
                    raw_rel = found.get("rel")
                    if isinstance(raw_rel, str):
                        replacement_rel = _normalize_relpath(raw_rel)

    observed = claims if claims is not None else registered_pdf_claims(repo)
    claim_path = relpath or replacement_rel
    entries = tuple(observed.get(claim_path, ())) if claim_path is not None else ()
    exact_ids = sorted({sid for sid, kind in entries if kind == "exact-file"})
    folder_ids = sorted({sid for sid, kind in entries if kind == "folder"})
    all_ids = tuple(sorted({*exact_ids, *folder_ids}))

    document_key = (
        f"sha256:{norm_sha}"
        if norm_sha is not None
        else f"path:{claim_path or 'unknown'}"
    )

    if len(exact_ids) == 1:
        primary = exact_ids[0]
        src = repo.sources.get(primary)
        src_map: Mapping[str, object] = src if isinstance(src, Mapping) else {}
        raw_title = src_map.get("title")
        raw_year = src_map.get("year")
        title = raw_title if isinstance(raw_title, str) and raw_title.strip() else None
        year = raw_year if isinstance(raw_year, int) and not isinstance(raw_year, bool) else None
        auth_ids = _extract_authoritative_identifiers(src_map)
        work_basis: WorkBasis = (
            "manifest-replacement" if earlier_of is not None else "registered-exact-source"
        )
        return MaterialIdentity(
            document_key=document_key,
            sha256=norm_sha,
            material_relpath=relpath or replacement_rel,
            ownership_kind="exact-file",
            source_ids=all_ids,
            exact_source_id=primary,
            ambiguous=False,
            collection_ids=tuple(folder_ids),
            work_key=f"source:{primary}",
            work_basis=work_basis,
            authoritative_identifiers=auth_ids,
            earlier_of_sha256=earlier_of,
            source_title=title,
            source_year=year,
        )

    if len(exact_ids) > 1 or (not exact_ids and len(folder_ids) > 1):
        return MaterialIdentity(
            document_key=document_key,
            sha256=norm_sha,
            material_relpath=relpath or replacement_rel,
            ownership_kind="ambiguous-sources",
            source_ids=all_ids,
            exact_source_id=None,
            ambiguous=True,
            collection_ids=(),
            work_key=None,
            work_basis="unregistered-document",
            authoritative_identifiers=(),
            earlier_of_sha256=earlier_of,
            source_title=None,
            source_year=None,
        )

    if len(folder_ids) == 1:
        work_key = f"replacement:{earlier_of}" if earlier_of is not None else None
        work_basis = (
            "manifest-replacement" if earlier_of is not None else "unregistered-document"
        )
        return MaterialIdentity(
            document_key=document_key,
            sha256=norm_sha,
            material_relpath=relpath or replacement_rel,
            ownership_kind="folder-collection",
            source_ids=all_ids,
            exact_source_id=None,
            ambiguous=False,
            collection_ids=(folder_ids[0],),
            work_key=work_key,
            work_basis=work_basis,
            authoritative_identifiers=(),
            earlier_of_sha256=earlier_of,
            source_title=None,
            source_year=None,
        )

    work_key = f"replacement:{earlier_of}" if earlier_of is not None else None
    work_basis = (
        "manifest-replacement" if earlier_of is not None else "unregistered-document"
    )
    return MaterialIdentity(
        document_key=document_key,
        sha256=norm_sha,
        material_relpath=relpath or replacement_rel,
        ownership_kind="unregistered",
        source_ids=(),
        exact_source_id=None,
        ambiguous=False,
        collection_ids=(),
        work_key=work_key,
        work_basis=work_basis,
        authoritative_identifiers=(),
        earlier_of_sha256=earlier_of,
        source_title=None,
        source_year=None,
    )


def build_material_identity_index(
    repo: Repo,
    documents: Mapping[str, tuple[str, int]] | None = None,
) -> dict[str, MaterialIdentity]:
    """Build ``sha256 -> MaterialIdentity`` with one registry scan and one manifest read."""
    claims = registered_pdf_claims(repo)
    replacements = _manifest_replacement_map(repo.root)
    index: dict[str, MaterialIdentity] = {}
    if documents is not None:
        for sha, (rel, _pages) in sorted(documents.items()):
            norm_sha = _normalize_sha256(sha)
            if norm_sha is None:
                continue
            index[norm_sha] = resolve_material_identity(
                repo,
                sha256=norm_sha,
                material_path=rel,
                claims=claims,
                documents=documents,
                replacements=replacements,
            )
    for old_sha, (cur_sha, rel) in sorted(replacements.items()):
        if old_sha not in index:
            index[old_sha] = resolve_material_identity(
                repo,
                sha256=old_sha,
                material_path=rel,
                claims=claims,
                documents=documents,
                replacements=replacements,
            )
        if cur_sha not in index and documents is not None and cur_sha in documents:
            index[cur_sha] = resolve_material_identity(
                repo,
                sha256=cur_sha,
                material_path=documents[cur_sha][0],
                claims=claims,
                documents=documents,
                replacements=replacements,
            )
    return index


def same_document(left: MaterialIdentity, right: MaterialIdentity) -> bool:
    """True iff both identities pin the exact same verified PDF byte digest."""
    return left.sha256 is not None and left.sha256 == right.sha256


def same_source_collection(left: MaterialIdentity, right: MaterialIdentity) -> bool:
    """True iff both belong to a shared non-ambiguous folder collection (NOT work equivalence)."""
    if left.ambiguous or right.ambiguous:
        return False
    return bool(set(left.collection_ids) & set(right.collection_ids))


def same_intellectual_work(left: MaterialIdentity, right: MaterialIdentity) -> bool:
    """True ONLY when authoritative Core records establish work equivalence; fails closed."""
    if left.ambiguous or right.ambiguous:
        return False
    if left.work_key is not None and left.work_key == right.work_key:
        return True
    if left.sha256 is not None and right.earlier_of_sha256 == left.sha256:
        return True
    if right.sha256 is not None and left.earlier_of_sha256 == right.sha256:
        return True
    if (
        left.earlier_of_sha256 is not None
        and left.earlier_of_sha256 == right.earlier_of_sha256
    ):
        return True
    if left.ownership_kind == "exact-file" and right.ownership_kind == "exact-file":
        left_ids = {
            pair for pair in left.authoritative_identifiers
            if pair[0] in _WORK_EQUIVALENCE_ID_KEYS
        }
        right_ids = {
            pair for pair in right.authoritative_identifiers
            if pair[0] in _WORK_EQUIVALENCE_ID_KEYS
        }
        if left_ids & right_ids:
            return True
    return False


def same_work_distinct_edition(left: MaterialIdentity, right: MaterialIdentity) -> bool:
    """True iff authoritative work equivalence holds across two distinct PDF byte digests."""
    return (
        same_intellectual_work(left, right)
        and left.sha256 is not None
        and right.sha256 is not None
        and left.sha256 != right.sha256
    )
