"""One content identity for the authored canonical inputs.

Two implementations of this digest existed until 2026-08-18:
``transactions.canonical_fingerprint`` produced the value a receipt records as
``snapshot_before``/``snapshot_after``, and ``genout.source_fingerprint``
produced the value the projection publishes as ``_generated.snapshot_id`` — the
token the UI hands back to guard its next write. They had the same root list and
the same walk, and nothing held them together. Adding a canonical root to one
and forgetting the other would leave the receipt describing a different state
than the one the write was guarded against, silently, which is exactly the class
of failure the receipt chain exists to prevent.

The root list, walk, and projection memoisation now live here once.
``transactions`` re-exports the path-taking form; projection code calls the
``Repo``-taking form without making validators depend on generation modules.

Every content read goes through the shared per-process digest layer
(``digests``): the second read of unchanged bytes in a process is a stat
plus a dict lookup, and snapshots are byte-identical warm or cold.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import weakref
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from learning_os.domain.failures import StaleSnapshot
from learning_os.store import digests
from learning_os.store.contracts.local_attachments import local_paths
from learning_os.store.fs import iter_files_and_top_symlinks
from learning_os.store.layout import PathBoundaryError, plain_below, read_bytes_inside

_DEFAULT_READ_BYTES_INSIDE = read_bytes_inside


def snapshot(root, expected=None) -> str:
    actual = f"sha256:{canonical_fingerprint(root)}"
    if expected is not None and expected != actual:
        raise StaleSnapshot("snapshot changed; restart this read before continuing")
    return actual


if TYPE_CHECKING:
    from learning_os.domain.snapshot import Repo

CANONICAL_ROOTS = (
    "knowledge",
    "sources",
    "records",
    "work",
    "curriculum",
    "projects",
    "system/schema",
    "system/contracts",
)

#: Fingerprint roots that are code contracts, not authored data. A move
#: confined to these roots still invalidates sealed envelopes (the write
#: guard keeps the full root list); it only lets the causal resolver tell
#: "contracts moved" apart from "data moved without a receipt".
CONTRACT_ROOTS = (
    "system/schema",
    "system/contracts",
)

#: The authored-data half of the canonical roots. Receipts record this
#: digest as ``metadata.data_roots_sha256`` so the resolver can compare
#: the current data state against the newest receipt's without trusting
#: any file the receipt did not describe.
DATA_ROOTS = tuple(
    root for root in CANONICAL_ROOTS if root not in CONTRACT_ROOTS
)

#: What the snapshot hex digests mean. 1 hashed every canonical file,
#: including declared local-only attachments; 2 excludes the declared
#: local-only bytes. The declaration file itself stays inside the walk,
#: so re-pinning still moves the snapshot, and the pin check still hashes
#: every present scan on a full validation. New receipts record this in
#: ``metadata.fingerprint_definition``; the operations resolver compares
#: a pre-exclusion receipt under its own definition.
FINGERPRINT_DEFINITION_VERSION = 2

#: Every definition this code can compute: the current one plus each
#: historical shape the resolver may need for an old receipt.
_KNOWN_DEFINITIONS = frozenset({1, FINGERPRINT_DEFINITION_VERSION})

_SOURCE_FINGERPRINTS: weakref.WeakKeyDictionary[Repo, str] = weakref.WeakKeyDictionary()


def seed_source_fingerprint(repo: Repo, snapshot_id: str) -> None:
    """Reuse a locked read's start snapshot while building its fresh manifest.

    The caller must keep the end-of-read fingerprint check: an external edit
    during the build still invalidates the result. No cache survives this Repo.
    """
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", snapshot_id):
        raise ValueError("source fingerprint seed must be a SHA-256 snapshot ID")
    _SOURCE_FINGERPRINTS[repo] = snapshot_id.removeprefix("sha256:")


def _read(root: Path, path: Path) -> bytes:
    """One boundary-checked content read through the shared digest layer.

    The walk-counting tests patch ``read_bytes_inside`` in this module;
    that stays the disk-read seam, and a layer hit never reaches it.
    """
    return digests.file_content(root, path, lambda: read_bytes_inside(root, path))


def _excluded_local_paths(root: Path, definition: int) -> frozenset[str]:
    """Declared local-only attachments, excluded from definition 2 on.

    An unreadable declaration excludes nothing: hashing bytes that failed
    to declare is the fail-closed direction (the validator reports the
    declaration itself).
    """
    if definition < FINGERPRINT_DEFINITION_VERSION:
        return frozenset()
    return frozenset(local_paths(root))


def _check_definition(definition: int) -> None:
    if type(definition) is not int or definition not in _KNOWN_DEFINITIONS:
        raise ValueError(f"unknown fingerprint definition: {definition!r}")


def _root_entries(base: Path, visit: Callable[[Path], object] | None = None) -> list[Path]:
    """Sorted files and top-level symlinks under ``base`` without following dir symlinks."""
    if base.is_file() or base.is_symlink():
        return [base]
    files, symlinks = iter_files_and_top_symlinks(base, visit_directory=visit)
    return sorted([*files, *symlinks])


def _canonical_files(
    root: Path, rel_roots: Iterable[str], definition: int,
    visit: Callable[[Path], object] | None = None,
) -> Iterator[tuple[str, str, Path]]:
    """``(canonical root, path below the repository, file)``, in digest order.

    The one enumeration behind every digest here, so they cannot disagree
    about which files count.
    """
    _check_definition(definition)
    excluded = _excluded_local_paths(root, definition)
    below = len(os.fspath(root / "x")) - 1
    for rel_root in rel_roots:
        base = root / rel_root
        if visit is not None:
            visit(base)
        if not base.exists():
            continue
        for path in _root_entries(base, visit):
            relative = os.fspath(path)[below:]
            if relative.startswith(".") or "/." in relative or relative in excluded:
                continue
            if visit is not None:
                visit(path)
            yield rel_root, relative, path


def _content(root: Path, path: Path) -> bytes:
    """What one canonical file adds to a digest.

    An inadmissible link is still canonical filesystem state, so it moves the
    guard without the external target being read.
    """
    try:
        return _read(root, path)
    except (OSError, PathBoundaryError):
        target = b""
        if path.is_symlink():
            try:
                target = os.readlink(path).encode("utf-8")
            except OSError:
                target = b"<unreadable>"
        return b"<inadmissible-symlink>\0" + target


def _supports_posix_feature(fn: object, support_set: set[object]) -> bool:
    """True when ``fn`` (or its ``@wraps`` target) is in ``support_set``."""
    cur: object = fn
    while True:
        if cur in support_set:
            return True
        wrapped = getattr(cur, "__wrapped__", None)
        if wrapped is None or wrapped is cur:
            return False
        cur = wrapped


def _open_rel_dir_nofollow(root_fd: int, rel_dir: str) -> int:
    """Walk ``rel_dir`` segment-by-segment from ``root_fd`` with ``O_DIRECTORY | O_NOFOLLOW``.

    Every intermediate directory is opened with ``O_NOFOLLOW`` relative to its
    pinned parent descriptor, so replacing any ancestor directory with a
    symlink raises ``OSError`` (``ELOOP``/``ENOTDIR``) instead of escaping
    ``authority``.  Caller owns closing the returned descriptor (when it differs
    from ``root_fd``).
    """
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = root_fd
    try:
        for segment in rel_dir.split("/"):
            if not segment or segment in (".", ".."):
                raise OSError(f"invalid relative directory segment in {rel_dir!r}")
            nxt = os.open(segment, flags, dir_fd=cur_fd)
            if cur_fd != root_fd:
                os.close(cur_fd)
            cur_fd = nxt
        return cur_fd
    except BaseException:
        if cur_fd != root_fd:
            os.close(cur_fd)
        raise


def _fingerprint_roots(
    root: Path, rel_roots, *, definition: int = FINGERPRINT_DEFINITION_VERSION,
    visit: Callable[[Path], object] | None = None,
    observed_files: dict[str, tuple[str, str]] | None = None,
    observed_dirs: set[str] | None = None,
) -> str:
    """The canonical walk over an explicit root list. One walk, two lists:
    the write guard keeps ``CANONICAL_ROOTS``; the data-roots digest keeps
    ``DATA_ROOTS``. Same bytes per root either way.

    Reads every canonical file's bytes (zero stat-only shortcuts). When
    ``read_bytes_inside`` is unpatched and ``O_DIRECTORY``/``O_NOFOLLOW`` +
    ``os.scandir(dir_fd)`` are supported, walks each plain root in a single
    depth-first ``scandir(dir_fd)`` pass with per-directory
    ``O_DIRECTORY | O_NOFOLLOW`` opens and ``digests.file_content_at_dir_fd``
    reads — preserving exact ``Path``-sorted digest order while eliminating
    ancestor-symlink TOCTOU races at the kernel syscall level.
    """
    _check_definition(definition)
    excluded = _excluded_local_paths(root, definition)
    below = len(os.fspath(root / "x")) - 1
    authority = os.path.realpath(os.fspath(root))
    can_dir_fd = (
        read_bytes_inside is _DEFAULT_READ_BYTES_INSIDE
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and _supports_posix_feature(os.scandir, os.supports_fd)
        and _supports_posix_feature(os.open, os.supports_dir_fd)
        and _supports_posix_feature(os.stat, os.supports_dir_fd)
    )
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    digest = hashlib.sha256()

    def _visit_dir(d: Path) -> None:
        if visit is not None:
            visit(d)
        if observed_dirs is not None:
            rel_d = os.fspath(d)[below:]
            if rel_d:
                observed_dirs.add(rel_d)

    def _record_symlink_entry(relative: str, path: Path) -> None:
        if relative.startswith(".") or "/." in relative or relative in excluded:
            if observed_files is not None and relative not in excluded:
                try:
                    observed_files[relative] = ("symlink", os.readlink(path))
                except OSError:
                    observed_files[relative] = ("symlink", "<unreadable>")
            return
        if visit is not None:
            visit(path)
        data = _content(root, path)
        digest.update(b"%b\0%b\0" % (relative.encode("utf-8"), data))
        if observed_files is not None:
            try:
                observed_files[relative] = ("symlink", os.readlink(path))
            except OSError:
                observed_files[relative] = ("symlink", "<unreadable>")

    def _record_file_at_fd(dir_fd: int, filename: str, relative: str, path: Path) -> None:
        if relative.startswith(".") or "/." in relative or relative in excluded:
            if observed_files is not None and relative not in excluded:
                try:
                    raw_dot = digests.file_content_at_dir_fd(authority, relative, dir_fd, filename)
                    observed_files[relative] = ("file", hashlib.sha256(raw_dot).hexdigest())
                except (OSError, PathBoundaryError):
                    try:
                        raw_dot = _read(root, path)
                        observed_files[relative] = ("file", hashlib.sha256(raw_dot).hexdigest())
                    except (OSError, PathBoundaryError):
                        observed_files[relative] = ("unreadable", "")
            return
        if visit is not None:
            visit(path)
        try:
            data = digests.file_content_at_dir_fd(authority, relative, dir_fd, filename)
        except OSError:
            data = _content(root, path)
        digest.update(b"%b\0%b\0" % (relative.encode("utf-8"), data))
        if observed_files is not None:
            if data.startswith(b"<inadmissible-symlink>\0"):
                observed_files[relative] = ("unreadable", "")
            else:
                observed_files[relative] = ("file", hashlib.sha256(data).hexdigest())

    def _walk_dir_fd(dir_fd: int, dir_path: Path, rel_prefix: str) -> None:
        if visit is not None or observed_dirs is not None:
            _visit_dir(dir_path)
        try:
            with os.scandir(dir_fd) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            entry_path = dir_path / name
            if entry.is_symlink():
                _record_symlink_entry(rel, entry_path)
            elif entry.is_dir(follow_symlinks=False):
                try:
                    sub_fd = os.open(name, dir_flags, dir_fd=dir_fd)
                except OSError:
                    # If the directory was swapped for a symlink mid-walk, hash
                    # it as a top-level symlink without ever following it.
                    try:
                        st_now = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    except OSError:
                        st_now = None
                    if st_now is not None and stat.S_ISLNK(st_now.st_mode):
                        _record_symlink_entry(rel, entry_path)
                    continue
                try:
                    _walk_dir_fd(sub_fd, entry_path, rel)
                finally:
                    os.close(sub_fd)
            elif entry.is_file(follow_symlinks=False):
                _record_file_at_fd(dir_fd, name, rel, entry_path)

    root_fd: int | None = None
    if can_dir_fd:
        try:
            root_fd = os.open(authority, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            root_fd = None

    try:
        for rel_root in rel_roots:
            base = root / rel_root
            if visit is not None:
                visit(base)
            if not base.exists():
                continue
            use_dir_fd = (
                root_fd is not None
                and not base.is_file()
                and not base.is_symlink()
                and plain_below(authority, rel_root) is not None
            )
            if use_dir_fd:
                assert root_fd is not None
                try:
                    base_fd = _open_rel_dir_nofollow(root_fd, rel_root)
                except OSError:
                    use_dir_fd = False
                    base_fd = -1
                if use_dir_fd:
                    try:
                        _walk_dir_fd(base_fd, base, rel_root)
                    finally:
                        if base_fd != root_fd:
                            os.close(base_fd)
                    continue
            if base.is_file() or base.is_symlink():
                ordered = [(base, base.is_symlink())]
            else:
                files, symlinks = iter_files_and_top_symlinks(
                    base, visit_directory=_visit_dir if (visit is not None or observed_dirs is not None) else None,
                )
                symlink_set = set(symlinks)
                ordered = [(p, p in symlink_set) for p in sorted([*files, *symlinks])]
            for path, is_link in ordered:
                relative = os.fspath(path)[below:]
                if relative.startswith(".") or "/." in relative or relative in excluded:
                    if observed_files is not None and relative not in excluded:
                        if is_link:
                            try:
                                observed_files[relative] = ("symlink", os.readlink(path))
                            except OSError:
                                observed_files[relative] = ("symlink", "<unreadable>")
                        else:
                            try:
                                raw_dot = _read(root, path)
                                observed_files[relative] = ("file", hashlib.sha256(raw_dot).hexdigest())
                            except (OSError, PathBoundaryError):
                                observed_files[relative] = ("unreadable", "")
                    continue
                if visit is not None:
                    visit(path)
                data = _content(root, path)
                digest.update(b"%b\0%b\0" % (relative.encode("utf-8"), data))
                if observed_files is not None:
                    if is_link:
                        try:
                            observed_files[relative] = ("symlink", os.readlink(path))
                        except OSError:
                            observed_files[relative] = ("symlink", "<unreadable>")
                    elif data.startswith(b"<inadmissible-symlink>\0"):
                        observed_files[relative] = ("unreadable", "")
                    else:
                        observed_files[relative] = ("file", hashlib.sha256(data).hexdigest())
    finally:
        if root_fd is not None:
            os.close(root_fd)
    return digest.hexdigest()


def _stat_line(path: Path) -> bytes:
    """Stat identity for change detection: size, times, mode, link value.

    No content reads: a second traversal over the same enumeration detects
    any realistic mutation (add, delete, replace, rewrite, retarget,
    permission change) without re-hashing bytes. ctime is included so a
    content change with a preserved mtime still moves the digest.
    """
    try:
        st = path.stat()
        line = f"{st.st_size}\0{st.st_mtime_ns}\0{st.st_ctime_ns}\0{st.st_mode}"
    except OSError:
        line = "<unstatable>"
    try:
        if path.is_symlink():
            try:
                line += f"\0link:{os.readlink(path)}"
            except OSError:
                line += "\0link:<unreadable>"
    except OSError:
        line += "\0link:<unreadable>"
    return line.encode("utf-8", errors="replace")


def canonical_data_and_stat_fingerprints(
    root: Path, *, definition: int = FINGERPRINT_DEFINITION_VERSION,
    stat_lines: dict[str, bytes] | None = None,
) -> tuple[str, str, str]:
    """One walk yielding canonical, data-roots, and stat digests.

    The canonical and data hex digests are byte-identical to calling
    :func:`canonical_fingerprint` and :func:`data_roots_fingerprint`
    separately: the data roots keep their relative order inside the
    canonical walk, and each file's content is read once for both. The
    stat digest covers the same enumeration without content reads, for
    cheap post-publication change detection. An optional ``stat_lines``
    receives the same path identities for diagnostics without another walk.
    """
    if stat_lines is not None:
        stat_lines.clear()
    canonical, data, stat = hashlib.sha256(), hashlib.sha256(), hashlib.sha256()
    for rel_root, relative, path in _canonical_files(root, CANONICAL_ROOTS, definition):
        row = b"%b\0%b\0" % (relative.encode("utf-8"), _content(root, path))
        canonical.update(row)
        if rel_root in DATA_ROOTS:
            data.update(row)
        line = _stat_line(path)
        if stat_lines is not None:
            stat_lines[relative] = line
        stat.update(b"%b\0%b\0" % (relative.encode("utf-8"), line))
    return canonical.hexdigest(), data.hexdigest(), stat.hexdigest()


def canonical_stat_digest(
    root: Path, *, definition: int = FINGERPRINT_DEFINITION_VERSION,
    stat_lines: dict[str, bytes] | None = None,
) -> str:
    """Stat-only digest over the canonical enumeration, for change checks.

    Same file set and order as the content walk, but no content reads.
    Any realistic mutation moves it; identical content with identical
    stat (same size, times, mode, link value) is accepted as unchanged.
    ``stat_lines`` receives the observations used by this exact digest.
    """
    if stat_lines is not None:
        stat_lines.clear()
    digest = hashlib.sha256()
    for _, relative, path in _canonical_files(root, CANONICAL_ROOTS, definition):
        line = _stat_line(path)
        if stat_lines is not None:
            stat_lines[relative] = line
        digest.update(b"%b\0%b\0" % (relative.encode("utf-8"), line))
    return digest.hexdigest()


CHANGED_PATHS_SHOWN = 32


def changed_canonical_paths(
    before: dict[str, bytes], after: dict[str, bytes],
) -> tuple[tuple[str, ...], int]:
    """Bounded, sorted paths with different filesystem observations.

    These are diagnostic stat identities, not a content diff or a write
    guard. A timestamp-only touch can be included; file contents and link
    destinations never leave the maps.
    """
    changed = sorted(path for path in before.keys() | after.keys()
                     if before.get(path) != after.get(path))
    return tuple(changed[:CHANGED_PATHS_SHOWN]), len(changed)


def canonical_fingerprint(
    root: Path, *, definition: int = FINGERPRINT_DEFINITION_VERSION,
    visit: Callable[[Path], object] | None = None,
    observed_files: dict[str, tuple[str, str]] | None = None,
    observed_dirs: set[str] | None = None,
) -> str:
    """Return a stable digest of the authored canonical inputs under ``root``.

    Generated outputs and the revision ledger are excluded by the root list;
    dot-prefixed paths are skipped so editor scratch and VCS metadata cannot
    move the digest. Declared local-only attachments are excluded from
    definition 2 on; definition 1 reproduces the pre-exclusion digest for
    the operations resolver's transition comparison.
    """
    return _fingerprint_roots(
        root,
        CANONICAL_ROOTS,
        definition=definition,
        visit=visit,
        observed_files=observed_files,
        observed_dirs=observed_dirs,
    )


def data_roots_fingerprint(
    root: Path, *, definition: int = FINGERPRINT_DEFINITION_VERSION,
) -> str:
    """Return a stable digest of the authored-data roots under ``root``.

    The same walk as :func:`canonical_fingerprint` over ``DATA_ROOTS``
    only: ``system/schema`` and ``system/contracts`` moves leave this
    digest alone. Read-only diagnostics compare it against the newest
    receipt's recorded value; it never guards a write.
    """
    return _fingerprint_roots(root, DATA_ROOTS, definition=definition)


def source_fingerprint(repo: Repo) -> str:
    """Memoise the digest externally for one loaded repository snapshot.

    A ``Repo`` is a read snapshot and must be reloaded after writes. Keeping the
    cache in a weak identity map makes that lifecycle explicit without silently
    adding mutable, undeclared state to the model object.
    """
    cached = _SOURCE_FINGERPRINTS.get(repo)
    if cached is not None:
        return cached
    result = canonical_fingerprint(repo.root)
    _SOURCE_FINGERPRINTS[repo] = result
    return result
