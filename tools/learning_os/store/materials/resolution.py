"""Material identity and exact path resolution, shared by every reader.

One rule decides what a ``material://`` URI names, and every caller — the
manifest projection, the dossier service, and the authoring tools — asks this
module rather than re-deriving it. Two derivations of the same rule is how
``tools/material_toc.py`` came to answer a request for ``source-x/b/chapter.pdf``
with ``source-x/a/chapter.pdf``: it scanned the tree and matched a basename,
so a locator could be "verified" against a file nobody asked for.

The module deliberately depends on nothing but the loader model and the path
boundary. It is imported by ``genout.materials`` (which re-exports it under the
private names its own package already used) and by ``material_synthesis``,
which therefore no longer reaches into projection internals for identity.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, NamedTuple

from learning_os.store.layout import PathBoundaryError, resolve_symlinks_inside

if TYPE_CHECKING:  # pragma: no cover - typing only
    from learning_os.domain.snapshot import Repo


class ResolvedMaterialFile(NamedTuple):
    """One exact local file named by a route: its material URI and path."""

    material_uri: str
    path: Path

MATERIAL_SCHEME = "material://"


def materials_mount(repo: Repo) -> tuple[Path | None, str]:
    """The shared mounted/readable predicate used by validation and admission."""
    physical = repo.learningos_root / "materials"
    try:
        tree = physical.resolve(strict=True) if physical.is_symlink() else physical
    except (OSError, RuntimeError):
        return None, f"materials symlink at {physical} points nowhere"
    if not tree.is_dir():
        return None, f"materials tree not mounted at {physical}"
    if not os.access(tree, os.R_OK | os.X_OK):
        return None, f"materials tree at {physical} is not readable"
    return tree, ""

MATERIAL_RESOURCE_SUFFIXES = frozenset({
    ".ipynb",
    ".md",
    ".pdf",
    ".ppt",
    ".pptx",
})

PAGE_COUNT_SUFFIX = re.compile(
    r"(?:\s+\(\d+\s+(?:pages?|pp\.?|slides?)\)|,\s*\d+\s+(?:pages?|pp\.?|slides?))\s*$",
    re.IGNORECASE,
)

MATERIAL_SUFFIX_TOKEN = re.compile(
    r"\.(?:ipynb|md|pdf|pptx?)(?=$|[\s,;+()])",
    re.IGNORECASE,
)


class MaterialRef(NamedTuple):
    """One ``material://`` URI split the way every reader splits it."""

    authority: str
    #: The file or folder the URI names, as written after the scheme.
    path: str
    #: ``#...`` or ``?...`` from the first such mark on, or "" — a page or
    #: view selector inside the file, never part of its name.
    selector: str


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _has_control(value: str) -> bool:
    return _CONTROL_CHAR_RE.search(value) is not None


def parse_material_uri(ref) -> MaterialRef | None:
    """The one reading of a material URI, or None when it is not safe.

    The path ends at the first ``#`` or ``?``: what follows selects inside
    the file (``#page=2``) and is never part of a filename (RFC 3986). The
    Obsidian UI splits on the same marks (``resource-target.ts``), and no
    material file is named with either, so every reader resolves the bytes
    of ``source-x/foo.pdf`` for ``material://source-x/foo.pdf#page=2`` (#16,
    #18). A control character anywhere is refused: no file is named with
    one, and it could not stay a one-line scalar (#15). Spaces are ordinary
    filename characters and stay.
    """
    if not isinstance(ref, str) or not ref.startswith(MATERIAL_SCHEME):
        return None

    payload = ref[len(MATERIAL_SCHEME):]
    if _has_control(payload):
        return None
    cut = len(payload)
    for mark in ("#", "?"):
        found = payload.find(mark)
        if found != -1:
            cut = min(cut, found)
    path, selector = payload[:cut], payload[cut:]

    if not path or path.startswith("/") or "\\" in path:
        return None

    material_path = PurePosixPath(path)

    if material_path.is_absolute() or any(
            part in {"", ".", ".."}
            for part in material_path.parts):
        return None

    if not material_path.parts:
        return None
    return MaterialRef(material_path.parts[0], path, selector)


def material_uri_authority(ref) -> str | None:
    """Return the safe identity authority of a material URI."""
    parsed = parse_material_uri(ref)
    return parsed.authority if parsed is not None else None


def canonical_material_uri(ref) -> str | None:
    """The canonical spelling of a material URI, or None if it has none.

    Resolution parses the payload with ``PurePosixPath``, which collapses
    ``//`` and drops ``.`` segments before the authority check — so dot and
    double-slash spellings resolve to the same bytes as the clean form.
    This answers "what did the operator mean" the same way, so writers can
    refuse the odd spelling while naming the form to use instead. A selector
    is kept as written: it says where in the file, not which file. Anything
    resolution refuses outright (non-URIs, absolute payloads, backslashes,
    ``..``, control characters) has no canonical form and returns None.
    """
    parsed = parse_material_uri(ref)
    if parsed is None:
        return None

    parts = [part for part in parsed.path.split("/") if part not in {"", "."}]

    return MATERIAL_SCHEME + "/".join(parts) + parsed.selector


def safe_material_locator(value) -> str | None:
    """Accept only one safe, file-shaped POSIX locator."""
    if not isinstance(value, str):
        return None

    locator = PAGE_COUNT_SUFFIX.sub("", value.strip())

    if (
        not locator
        or "\\" in locator
        or ";" in locator
        or _has_control(locator)
        or len(MATERIAL_SUFFIX_TOKEN.findall(locator)) != 1
    ):
        return None

    locator_path = PurePosixPath(locator)

    if locator_path.is_absolute() or any(
            part in {"", ".", ".."}
            for part in locator_path.parts):
        return None

    if locator_path.suffix.lower() not in MATERIAL_RESOURCE_SUFFIXES:
        return None

    return locator_path.as_posix()


def leading_material_locator(value) -> str | None:
    """The file path a prose locator *begins* with, or None.

    ``safe_material_locator`` answers "is this locator exactly one file path".
    The authored house style is a path followed by prose — ``lecture-slides/
    10_testing.pdf, PDF pp. 5-9`` — so that stricter question answers None for
    a row whose target is unambiguous and sitting at the front of the string.
    This answers the weaker question and is tried only after the strict one
    declines.

    Weaker is not loose. Every guard that prevents resolving to a file nobody
    asked for is kept: exactly one material-suffix token in the whole locator
    (so ``a.pdf through b.pdf`` stays ambiguous and is refused), no absolute
    path, no ``.`` or ``..`` component, no backslash or control character
    (a newline, a tab, a NUL: no file is named with one). Nothing is
    scanned or basename-matched — the head either names a real file under the
    source, or the caller's existence check reports it missing, exactly as an
    unresolvable locator does today.
    """
    if not isinstance(value, str):
        return None

    text = PAGE_COUNT_SUFFIX.sub("", value.strip())

    if "\\" in text or _has_control(text):
        return None
    if len(MATERIAL_SUFFIX_TOKEN.findall(text)) != 1:
        return None

    match = MATERIAL_SUFFIX_TOKEN.search(text)
    if match is None:  # pragma: no cover - findall just proved one exists
        return None
    head = text[:match.end()].strip()
    if not head:
        return None

    head_path = PurePosixPath(head)
    if head_path.is_absolute() or any(
            part in {"", ".", ".."} for part in head_path.parts):
        return None
    if head_path.suffix.lower() not in MATERIAL_RESOURCE_SUFFIXES:
        return None

    return head_path.as_posix()


def material_locator_parts(locator: str) -> dict[str, str]:
    """Exact relative file paths and their spans in a strict multi-file locator."""
    parts: dict[str, str] = {}
    for segment in locator.split(";"):
        candidate = leading_material_locator(segment)
        if candidate is None or candidate in parts:
            return {}
        parts[candidate] = segment.strip()
    return parts if len(parts) >= 2 else {}


def locator_for_material(locator: str, material_uri: str) -> str:
    """Select this exact file's locator without borrowing another file's pages."""
    if ";" not in locator or len(MATERIAL_SUFFIX_TOKEN.findall(locator)) < 2:
        return locator
    authority = material_uri_authority(material_uri)
    relative = material_uri.removeprefix(f"{MATERIAL_SCHEME}{authority}/")
    segment = material_locator_parts(locator).get(relative)
    if segment is None:
        raise ValueError("multi-file locator does not identify the file's page span")
    return segment


def single_file_material(source_material) -> str | None:
    """A source's own ``material://`` URI when it names one concrete file.

    A source whose material is a directory (a lecture-slides folder) cannot
    stand in for a row: which file the row meant is exactly what the locator
    carries. A source whose material *is* the file has no such ambiguity, so a
    row that names it without repeating the path resolves to the one thing it
    could mean.
    """
    parsed = parse_material_uri(source_material)
    if parsed is None:
        return None
    if PurePosixPath(parsed.path).suffix.lower() not in MATERIAL_RESOURCE_SUFFIXES:
        return None
    return str(source_material)


def resolve_material_target(
    ref: str,
    *,
    resolution_root: Path,
    boundary_root: Path,
) -> Path:
    """Resolve one ``material://`` URI to the exact file it names.

    ``resolution_root`` is where a URI payload starts (``materials/.flat`` when
    the id alias tree exists, otherwise ``materials/``); ``boundary_root`` is
    the authority every symlink hop must stay inside. The complete relative
    path is used — never only its final component — so two files with the same
    basename under different folders remain two different materials.

    Raises ``PathBoundaryError`` when the URI is unsafe or escapes the
    boundary, and ``FileNotFoundError`` when nothing exists at that exact path.
    A selector (``#page=2``) is not part of the path.
    """
    parsed = parse_material_uri(ref)
    if parsed is None:
        raise PathBoundaryError(f"not a safe material URI: {ref!r}")
    resolved = resolve_symlinks_inside(
        Path(boundary_root), Path(resolution_root) / parsed.path, strict=False
    )
    if not resolved.exists():
        raise FileNotFoundError(
            f"no material at the exact path named by {ref}: {resolved}"
        )
    return resolved


class MaterialPathError(Exception):
    """A materials-root-relative PDF path cannot be lawfully opened.

    ``reason`` is a stable category for the caller to map onto its own refusal
    site: ``bad-form`` (unsafe or unsupported spelling), ``root-missing`` (the
    materials tree is unavailable), ``missing`` (nothing at the path),
    ``symlink`` (a component below the root is a link or not a directory),
    ``not-regular`` (the leaf exists but is not a regular file), ``unreadable``
    (permission denied somewhere on the path) or ``io-error`` (an ordinary I/O
    failure the caller must report, never let surface as an internal fault).
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def parse_material_relpath(relative: object) -> PurePosixPath:
    """Validate the one spelling ``material-span --material`` accepts.

    A canonical materials-root-relative PDF path: no absolute payload, no
    ``.``/``..`` component, no backslash or NUL, and not through the reserved
    ``.flat`` alias directory. Raises :class:`MaterialPathError` with reason
    ``bad-form``. This is grammar only; it performs no I/O and opens nothing.
    """
    if not isinstance(relative, str) or not relative or "\\" in relative or "\x00" in relative:
        raise MaterialPathError(
            "bad-form", f"--material must be a materials-root-relative path: {relative!r}"
        )
    pure = PurePosixPath(relative)
    if (pure.is_absolute() or pure.as_posix() != relative
            or any(part in {"", ".", ".."} for part in pure.parts)):
        raise MaterialPathError(
            "bad-form",
            "--material must be a canonical materials-root-relative path "
            f"without traversal: {relative!r}",
        )
    if ".flat" in pure.parts:
        raise MaterialPathError(
            "bad-form",
            "--material may not pass through the reserved .flat alias "
            "directory; use the physical path a material-search hit names",
        )
    if pure.suffix.lower() != ".pdf":
        raise MaterialPathError("bad-form", f"--material reads PDFs only: {relative!r}")
    return pure


def open_material_relpath(
    materials_root: Path, relative: object,
) -> tuple[Path, int]:
    """Open one canonical PDF below the resolved materials root, read-only.

    The path spelling is :func:`parse_material_relpath`'s. The root is resolved
    first, so a root that is itself a link (a copied trial world) keeps
    working; below it every component is opened relative to its parent's
    descriptor without following links, so a symlink anywhere below the root
    refuses and no component can be swapped between the check and the read.

    Returns ``(physical path, read descriptor)``; the caller closes the
    descriptor. Raises :class:`MaterialPathError` with a stable reason.

    The leaf is opened non-blocking so a FIFO with no writer reports
    ``not-regular`` instead of hanging the whole process on ``open``; the flag
    is cleared once the descriptor is known to be a regular file, so later
    reads block the way every reader expects. Permission failures and ordinary
    I/O failures are typed here: a caller that only knows ``missing`` versus
    everything else would otherwise re-raise a raw ``OSError`` and surface an
    internal fault for a material the operator can simply not read.
    """
    pure = parse_material_relpath(relative)
    try:
        base = materials_root.resolve(strict=True)
    except OSError as exc:
        raise MaterialPathError(
            "root-missing", f"the materials root is unavailable: {materials_root}"
        ) from exc
    directory = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptors: list[int] = []
    try:
        descriptors.append(os.open(base, directory))
        for part in pure.parts[:-1]:
            descriptors.append(os.open(part, directory | os.O_NOFOLLOW,
                                       dir_fd=descriptors[-1]))
        handle = os.open(pure.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=descriptors[-1])
        descriptors.append(handle)
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise MaterialPathError(
                "not-regular", f"--material is not a regular file: {relative!r}"
            )
        # A regular file ignores O_NONBLOCK, but a caller that later wraps the
        # descriptor must not inherit a surprising non-blocking mode.
        flags = fcntl.fcntl(handle, fcntl.F_GETFL)
        if flags & os.O_NONBLOCK:
            fcntl.fcntl(handle, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
    except FileNotFoundError as exc:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        raise MaterialPathError(
            "missing", f"no file at --material {relative!r} below the materials root"
        ) from exc
    except OSError as exc:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise MaterialPathError(
                "symlink",
                f"--material {relative!r} passes through a symlink or a "
                "non-directory below the materials root",
            ) from exc
        if exc.errno in (errno.EACCES, errno.EPERM):
            raise MaterialPathError(
                "unreadable",
                f"--material {relative!r} is not readable (permission denied)",
            ) from exc
        if exc.errno in (errno.ENXIO, errno.ENODEV, errno.EOPNOTSUPP):
            # A Unix socket refuses a read-only open without a read: ENXIO on
            # Linux, EOPNOTSUPP on macOS. The leaf exists and is not a regular
            # file, which is the caller's category to report.
            raise MaterialPathError(
                "not-regular",
                f"--material {relative!r} is not a regular file",
            ) from exc
        raise MaterialPathError(
            "io-error", f"--material {relative!r} could not be opened: {exc}"
        ) from exc
    except MaterialPathError:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        raise
    descriptors.pop()  # the returned handle stays open for the caller
    for descriptor in reversed(descriptors):
        os.close(descriptor)
    return base.joinpath(*pure.parts), handle


def material_location(
    repo: Repo,
    ref,
    *,
    location_cache: dict[str, Any] | None = None,
) -> dict:
    """Resolve a ``material://`` URI to a path relative to the LearningOS root
    (the vault's parent) plus an existence flag. Interfaces get a path they can
    hand to the OS file opener; the resolution rule stays here. A selector
    stays on the URI and out of the path."""
    parsed = parse_material_uri(ref)
    if parsed is None:
        return {"material_path": None, "material_exists": False}
    locations: dict[str, dict[str, Any]] | None = None
    if location_cache is not None:
        locations = location_cache.setdefault("_locations", {})
        if parsed.path in locations:
            return dict(locations[parsed.path])
        materials_root = location_cache.get("_materials_root")
        if materials_root is None:
            materials_root = repo.materials_root
            location_cache["_materials_root"] = materials_root
        learningos_resolved = location_cache.get("_learningos_resolved")
        if learningos_resolved is None:
            learningos_resolved = repo.learningos_root.resolve()
            location_cache["_learningos_resolved"] = learningos_resolved
    else:
        materials_root = repo.materials_root
        learningos_resolved = None
    target = materials_root / parsed.path
    try:
        resolved = resolve_symlinks_inside(
            repo.learningos_root / "materials", target, strict=False
        )
        base_resolved = (
            learningos_resolved
            if learningos_resolved is not None
            else repo.learningos_root.resolve()
        )
        rel = resolved.relative_to(base_resolved)
    except (PathBoundaryError, ValueError, OSError):
        result = {"material_path": None, "material_exists": False}
        if locations is not None:
            locations[parsed.path] = result
        return dict(result)
    result = {"material_path": str(rel), "material_exists": resolved.exists()}
    if locations is not None:
        locations[parsed.path] = result
    return dict(result)


def project_material_resource(
    repo: Repo,
    resource: dict,
    *,
    location_cache: dict[str, Any] | None = None,
) -> dict:
    """Add one core-resolved local target to a stage resource."""
    projected = dict(resource)
    # The review is canonical operator evidence. Interfaces consume the
    # reviewed descriptions, never the attestation's internal payload.
    projected.pop("angle_review", None)

    if projected.get("material_path"):
        return projected

    material_uri = None
    derived = False
    vault_path = projected.get("vault_path")

    if isinstance(vault_path, str) and vault_path:
        if not vault_path.startswith(MATERIAL_SCHEME):
            return projected
        if material_uri_authority(vault_path):
            material_uri = vault_path
    else:
        locator = safe_material_locator(projected.get("locator"))
        source = repo.sources.get(projected.get("source_id"))
        source_material = (
            source.get("material")
            if isinstance(source, dict)
            else None
        )
        authority = material_uri_authority(source_material)

        if locator is None:
            locator = leading_material_locator(projected.get("locator"))
            derived = locator is not None

        if locator and authority:
            material_uri = f"material://{authority}/{locator}"
        elif authority:
            material_uri = single_file_material(source_material)
            derived = material_uri is not None

    if not material_uri:
        return projected

    location = material_location(repo, material_uri, location_cache=location_cache)

    # An authored `vault_path` is an assertion: if it names nothing, that is a
    # defect and the interface must say so. A locator-derived target is a
    # reading of prose — when the path it reads out is not there, the reading
    # was wrong, and offering a target that does not exist is worse than
    # offering none. So a derivation publishes only what it can resolve, which
    # also keeps the projection's standing invariant intact: every exposed
    # `material_path` is a real file whenever the materials tree is mounted.
    if derived and location.get("material_exists") is not True:
        return projected

    projected["material_uri"] = material_uri
    projected.update(location)
    return projected


def _resolve_regular_path(
    repo: Repo,
    relative: str,
    location_cache: dict[str, Any] | None,
) -> Path | None:
    if location_cache is not None:
        reg_cache: dict[str, Path | None] = location_cache.setdefault("_regular_files", {})
        if relative in reg_cache:
            return reg_cache[relative]
        path = repo.learningos_root / relative
        res = path if (path.is_file() and not path.is_symlink()) else None
        reg_cache[relative] = res
        return res
    path = repo.learningos_root / relative
    return path if (path.is_file() and not path.is_symlink()) else None


def route_candidate_material_uris(
    repo: Repo,
    route: dict[str, Any],
) -> list[str]:
    """Return every exact local ``material://`` URI candidate named by ``route``.

    Unlike :func:`resolve_route_material_files`, this does not require every
    candidate file to exist on disk so provenance checks can detect when one
    missing or unresolvable file causes partial route resolution.
    """
    vault_path = route.get("vault_path")
    if isinstance(vault_path, str) and vault_path:
        if vault_path.startswith(MATERIAL_SCHEME) and material_uri_authority(vault_path):
            return [vault_path]
        return []
    locator = route.get("locator")
    source = repo.sources.get(route.get("source_id"))
    source_material = source.get("material") if isinstance(source, dict) else None
    authority = material_uri_authority(source_material)
    if not authority:
        return []
    single = safe_material_locator(locator)
    if single is None and (not isinstance(locator, str) or ";" not in locator):
        single = leading_material_locator(locator)
    if single:
        return [f"material://{authority}/{single}"]
    if isinstance(locator, str) and ";" in locator:
        candidates = material_locator_parts(locator)
        if candidates:
            return [f"material://{authority}/{candidate}" for candidate in candidates]
    sole = single_file_material(source_material)
    return [sole] if sole else []


def resolve_route_material_files(
    repo: Repo,
    route: dict[str, Any],
    *,
    location_cache: dict[str, Any] | None = None,
) -> list[ResolvedMaterialFile]:
    """Resolve every exact local file named by one route, or none.

    Most routes name one file and use the ordinary material projection.  A
    small but important class (including SaD L03's current exercise route)
    deliberately binds two files with a semicolon.  Treating that locator as
    prose made freshness fall back to a route-text hash, so changing either
    reviewed PDF did not stale the dossier.  The multi-file branch is strict:
    every semicolon-delimited part must name exactly one safe existing file,
    otherwise no partial byte-coverage claim is made.
    """
    projected = project_material_resource(repo, {
        "source_id": route.get("source_id"),
        "locator": route.get("locator"),
        "vault_path": route.get("vault_path"),
    }, location_cache=location_cache)
    material_uri = projected.get("material_uri")
    relative = projected.get("material_path")
    if isinstance(material_uri, str) and isinstance(relative, str) \
            and projected.get("material_exists"):
        path = _resolve_regular_path(repo, relative, location_cache)
        if path is not None:
            return [ResolvedMaterialFile(material_uri, path)]

    locator = route.get("locator")
    source = repo.sources.get(route.get("source_id"))
    source_material = source.get("material") if isinstance(source, dict) else None
    authority = material_uri_authority(source_material)
    if not isinstance(locator, str) or ";" not in locator or not authority:
        return []

    candidates = material_locator_parts(locator)
    if not candidates:
        return []

    files: list[ResolvedMaterialFile] = []
    for candidate in candidates:
        uri = f"material://{authority}/{candidate}"
        location = material_location(repo, uri, location_cache=location_cache)
        relative = location.get("material_path")
        if not isinstance(relative, str) or not location.get("material_exists"):
            return []
        path = _resolve_regular_path(repo, relative, location_cache)
        if path is None:
            return []
        files.append(ResolvedMaterialFile(uri, path))
    return files


def sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def sha256_file(path: Path, cache: dict[Path, str] | None = None) -> str:
    """Hash one material file, at most once per build.

    Routes deliberately share files — a lecture deck reached by four routes is
    one deck — and every route hashed it again. The memo is created per build
    and never outlives it, so a file that changes between builds is still
    rehashed and a stale dossier still goes stale (2026-09-05 audit, F13).
    """
    key = Path(path).resolve() if cache is not None else path
    checksum = cache.get(key) if cache is not None else None
    if checksum is None:
        # Materials can be large; hashing never needs a whole-file byte copy.
        with path.open("rb") as stream:
            checksum = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        if cache is not None:
            cache[key] = checksum
    return checksum


def stable_checksum(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256_bytes(payload.encode("utf-8"))


# What a reviewed dossier actually rests on. `route_material_checksum` pins the
# material's bytes; these pin the route's own claims about that material — what
# was read (`locator`), what it is (`format`), what it is said to cover, and
# whether it is in scope at all.
EVIDENTIAL_ROUTE_FIELDS = (
    "id",
    "unit_id",
    "source_id",
    "locator",
    "url",
    "vault_path",
    "format",
    "covers",
    "scope",
    "exposes_solutions_for",
)

# What it does not rest on. Hashing whole route rows meant a prose-only edit —
# correcting a wrong `angle` — staled an entire unit's dossier, so the system
# rewarded recording the correction anywhere except the canonical route. `depth`
# and `requires_assets` classify how to use a material rather than assert what
# it contains, and no assessment cites either.
EXEMPT_ROUTE_FIELDS = (
    "angle",
    "angle_detail",
    "title",
    "depth",
    "requires_assets",
)


def evidential_route_projection(route: dict[str, Any]) -> dict[str, Any]:
    """One route reduced to the fields a reviewed dossier depends on.

    Both lists are exhaustive on purpose. A field belonging to neither raises,
    so a new source-map field has to be classified once — deliberately, in this
    module — instead of silently joining the basis or silently escaping it.
    """
    unknown = sorted(set(route) - set(EVIDENTIAL_ROUTE_FIELDS) - set(EXEMPT_ROUTE_FIELDS))
    if unknown:
        raise ValueError(
            f"route fields are not classified for the material basis: {unknown}. "
            "Add each to EVIDENTIAL_ROUTE_FIELDS or EXEMPT_ROUTE_FIELDS in "
            "learning_os.store.materials.resolution."
        )
    return {key: route[key] for key in EVIDENTIAL_ROUTE_FIELDS if key in route}


# The same classification one level up. A source record's standing in the module
# is evidential — `role` is what "scope authority" is read from. Its `priority`
# ordering and its `why`/`when` prose are not, and `unit_routes` is projected
# separately so a route belonging to some other unit cannot stale this one.
EVIDENTIAL_SOURCE_FIELDS = ("source_id", "role")
EXEMPT_SOURCE_FIELDS = ("priority", "why", "when", "unit_routes")


def evidential_source_map_projection(
    source_map: dict[str, Any],
    unit_id: str,
) -> dict[str, Any]:
    """The module source map reduced to what one unit's dossier rests on.

    Hashing the file's bytes made every dossier in a module depend on every
    word in it: correcting an angle on some other unit's route staled this
    unit too. Only the sources this unit actually routes to are projected, and
    only their standing — never their prose.
    """
    sources: list[dict[str, Any]] = []
    for source in source_map.get("sources", []) or []:
        if not isinstance(source, dict):
            continue
        routes = source.get("unit_routes", []) or []
        if not any(isinstance(route, dict) and route.get("unit_id") == unit_id
                   for route in routes):
            continue
        unknown = sorted(set(source) - set(EVIDENTIAL_SOURCE_FIELDS)
                         - set(EXEMPT_SOURCE_FIELDS))
        if unknown:
            raise ValueError(
                f"source fields are not classified for the material basis: {unknown}. "
                "Add each to EVIDENTIAL_SOURCE_FIELDS or EXEMPT_SOURCE_FIELDS in "
                "learning_os.store.materials.resolution."
            )
        sources.append({key: source[key] for key in EVIDENTIAL_SOURCE_FIELDS
                        if key in source})
    return {
        "module_id": source_map.get("module_id"),
        "sources": sorted(sources, key=lambda row: str(row.get("source_id"))),
    }


def route_material_checksum(repo: Repo, route: dict[str, Any],
                            cache: dict[Path, str] | None = None) -> str:
    """Freshness token for the exact material one route binds.

    Hash local material bytes when resolvable — one file directly, several
    files as a stable aggregate over their URIs and hashes; otherwise hash
    the exact route. Remote and deliberately unavailable resources still need
    a stable token. The route hash is explicitly provenance, not a claim
    that remote bytes were reviewed.
    """
    files = resolve_route_material_files(repo, route)
    if len(files) == 1:
        return sha256_file(files[0].path, cache)
    if files:
        return stable_checksum([
            {"material_uri": row.material_uri, "sha256": sha256_file(row.path, cache)}
            for row in sorted(files, key=lambda row: row.material_uri)
        ])
    return stable_checksum({
        key: route.get(key)
        for key in ("id", "source_id", "unit_id", "locator", "url", "vault_path")
    })
