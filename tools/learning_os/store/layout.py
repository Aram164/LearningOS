"""Filesystem admission helpers shared by readers, projectors, and writers."""

from __future__ import annotations

import os
import stat
from collections import deque
from collections.abc import Callable
from pathlib import Path

#: Real path per absolute root. A relative one means something else after chdir.
_REAL_ROOTS: dict[str, str] = {}


def _real_root(root: Path) -> str:
    raw = os.fspath(root)
    if not os.path.isabs(raw):
        return os.path.realpath(raw)
    if raw not in _REAL_ROOTS:
        if len(_REAL_ROOTS) >= 256:
            _REAL_ROOTS.clear()
        _REAL_ROOTS[raw] = os.path.realpath(raw)
    return _REAL_ROOTS[raw]


def plain_below(authority: str, relative: str) -> os.stat_result | None:
    """The target's own lstat when no step below ``authority`` is a link.

    None means "not proven here": a link, a step that climbs, or nothing
    there. Only a full resolution can then decide.
    """
    parts = relative.split(os.sep)
    if "" in parts or "." in parts or ".." in parts:
        return None
    cursor, seen = authority.rstrip(os.sep), None
    try:
        for part in parts:
            cursor = f"{cursor}{os.sep}{part}"
            seen = os.lstat(cursor)
            if stat.S_ISLNK(seen.st_mode):
                return None
    except OSError:
        return None
    return seen


class PathBoundaryError(ValueError):
    """A path did not resolve inside the authority root that admitted it."""


def resolved_inside(root: Path, path: Path, *, strict: bool = True) -> Path:
    """Resolve *path* and require its final target to remain below *root*."""
    authority = _real_root(root)
    prefix = authority.rstrip(os.sep) + os.sep
    text = os.fspath(path)
    # Resolving walks every folder above the authority again, for every file.
    # Below it, a path without a link is its own real path.
    if text.startswith(prefix) and plain_below(authority, text[len(prefix):]) is not None:
        return Path(text)
    try:
        resolved = os.path.realpath(text, strict=strict)
    except OSError as exc:
        raise PathBoundaryError(f"cannot resolve {path}: {exc.strerror or exc}") from exc
    if resolved != authority and not resolved.startswith(prefix):
        raise PathBoundaryError(f"resolved path escapes {authority}: {path} -> {resolved}")
    return Path(resolved)


# These operating-system aliases are trusted independently of any requested
# material path. Resolving an arbitrary candidate ancestor to discover aliases
# would inspect an escaping sibling before deciding whether to admit it.
_TRUSTED_PREFIX_ALIASES = (Path("/var"), Path("/tmp"), Path("/etc"))


def _authority_parts(path: Path, authority: Path) -> tuple[str, ...] | None:
    """Return parts below an admitted authority spelling, without probing path.

    The caller admits the authority and its resolved spelling. Standard macOS
    aliases can spell that same authority in reverse (``/var`` for
    ``/private/var``), but their roots come from an explicit trusted list,
    never from the candidate or a symlink target.
    """
    text, prefix = os.fspath(path), os.fspath(authority) + os.sep
    if text.startswith(prefix):
        return tuple(text[len(prefix):].split(os.sep))
    if path == authority:
        return ()
    real = Path(os.path.realpath(authority))
    try:
        return path.relative_to(real).parts
    except ValueError:
        pass
    for alias in _TRUSTED_PREFIX_ALIASES:
        resolved_alias = Path(os.path.realpath(alias))
        if resolved_alias == alias:
            continue
        try:
            alias_authority = alias / real.relative_to(resolved_alias)
            return path.relative_to(alias_authority).parts
        except ValueError:
            continue
    return None


def resolve_symlinks_inside(
    root: Path, path: Path, *, strict: bool = True,
    observe_link: Callable[[Path], object] | None = None,
) -> Path:
    """Resolve links only after proving each lexical target stays in *root*.

    ``Path.resolve`` discovers an escape only after walking the target. That is
    too late for privacy boundaries. Reading the link value first lets the
    materials subsystem support its in-tree ``.flat`` aliases without ever
    touching a sibling target.

    One directory can have two spellings: macOS reaches the same tree as
    ``/var/...`` and ``/private/var/...``. A path or absolute link target
    spelled the other way is still inside (#17); see ``_authority_parts``.
    """
    authority = Path(os.path.abspath(os.fspath(root)))
    candidate = Path(path)
    lexical = candidate if candidate.is_absolute() else authority / candidate
    lexical = Path(os.path.abspath(os.fspath(lexical)))
    relative_parts = _authority_parts(lexical, authority)
    if relative_parts is None:
        raise PathBoundaryError(f"path escapes {authority}: {path}")
    if any(part in {"", ".", ".."} for part in relative_parts):
        raise PathBoundaryError(f"path is not normalized under {authority}: {path}")

    pending = deque(relative_parts)
    cursor = authority
    hops = 0
    while pending:
        if cursor is authority and plain_below(
                os.fspath(authority), os.sep.join(pending)) is not None:
            return authority.joinpath(*pending)
        cursor = cursor / pending.popleft()
        try:
            is_link = cursor.is_symlink()
        except OSError as exc:
            raise PathBoundaryError(
                f"cannot inspect path component {cursor}: {exc.strerror or exc}"
            ) from exc
        if not is_link:
            continue
        hops += 1
        if hops > 64:
            raise PathBoundaryError(f"too many symlink hops under {authority}: {path}")
        if observe_link is not None:
            observe_link(cursor)
        try:
            link_value = Path(os.readlink(cursor))
        except OSError as exc:
            raise PathBoundaryError(
                f"cannot read symlink {cursor}: {exc.strerror or exc}"
            ) from exc
        target = link_value if link_value.is_absolute() else cursor.parent / link_value
        normalized = Path(os.path.abspath(os.fspath(target)))
        target_parts = _authority_parts(normalized, authority)
        if target_parts is None:
            raise PathBoundaryError(f"symlink target escapes {authority}: {cursor}")
        pending = deque((*target_parts, *pending))
        cursor = authority

    if strict and not cursor.exists():
        raise PathBoundaryError(f"path does not exist under {authority}: {path}")
    return cursor


def read_text_inside(
    root: Path,
    path: Path,
    *,
    encoding: str = "utf-8",
    errors: str = "strict",
) -> str:
    return resolved_inside(root, path).read_text(encoding=encoding, errors=errors)


def read_bytes_inside(root: Path, path: Path) -> bytes:
    return resolved_inside(root, path).read_bytes()
