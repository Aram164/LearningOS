"""Executing-code and runtime digests for derived-state caches.

Leaf module of ``store.derived``: depends only on file/layout primitives,
never on ``githistory`` or YAML loaders, so low-level readers such as
``yamlio`` can reach ``remembered`` without creating an import cycle.
"""

from __future__ import annotations

import ast
import hashlib
import os
import sys
from collections.abc import Iterable, Sequence
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import learning_os
from learning_os.store.derived.model import DerivedError
from learning_os.store.digests import file_content
from learning_os.store.fs import iter_files_and_top_symlinks
from learning_os.store.layout import PathBoundaryError, read_bytes_inside


def digest_bytes(data: bytes) -> str:
    """Hex SHA-256 of in-memory bytes."""
    return hashlib.sha256(data).hexdigest()


def digest_file(root: Path, path: Path) -> str:
    """Digest one file's bytes under ``root``.

    Three states digest distinctly: readable content, an inadmissible or
    unreadable link (its link value, never its target), and absence.
    The content read goes through the shared digest layer; the three
    states and their contributions are unchanged.
    """
    digest = hashlib.sha256()
    try:
        digest.update(file_content(root, path, lambda: read_bytes_inside(root, path)))
    except (OSError, PathBoundaryError):
        if not path.is_symlink() and not path.exists():
            digest.update(b"<missing>\0")
        else:
            # Same contribution as canonical_fingerprint: the link moves the
            # guard without the external target being read.
            digest.update(b"<inadmissible-symlink>\0")
            if path.is_symlink():
                try:
                    digest.update(os.readlink(path).encode("utf-8"))
                except OSError:
                    digest.update(b"<unreadable>")
    digest.update(b"\0")
    return digest.hexdigest()


def _executing_package() -> Path:
    anchor = getattr(learning_os, "__file__", None)
    base = Path(anchor).resolve().parent if anchor else None
    if base is None or not base.is_dir() or base.is_symlink():
        raise DerivedError("derived executing code tree is not resolvable")
    return base


@lru_cache(maxsize=1)
def digest_executing_code_tree() -> str:
    """Digest the Core tree this process actually executes (G2).

    ``digest_code_tree(root)`` pins the TARGET tree (``--root`` may point
    anywhere); this pins the EXECUTING one, derived from the imported
    package's own ``__file__``. Paths hash package-relative, so identical
    code digests identically across clones. Pinned once per process: the
    executing bytes are fixed between import and first use, and must not
    be re-read mid-run. An unresolvable executing tree fails closed —
    unknown code identity never equals a known one.
    """
    base = _executing_package()
    digest = hashlib.sha256()
    files, symlinks = iter_files_and_top_symlinks(base)
    members = sorted(path for path in (*files, *symlinks) if path.suffix == ".py")
    for path in members:
        rel = path.relative_to(base)
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            continue
        digest.update(rel.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(digest_file(base, path).encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def digest_code_behind(entries: Iterable[str]) -> str:
    """Digest the program files whose code can run when ``entries`` do.

    A change anywhere else leaves it alone. The whole program is the answer when
    one of the files imports something its text does not name, or is not there.
    """
    files = files_behind(entries)
    if files is None:
        return digest_executing_code_tree()
    base = _executing_package()
    return digest_bytes(
        "".join(f"{name}\0{digest_file(base, base / name)}\0" for name in sorted(files)).encode()
    )


def files_behind(entries: Iterable[str]) -> set[str] | None:
    """``entries`` and every file Python loads for them, by path in the executing package.

    Every import in their text counts, wherever it stands. None: unknowable.
    """
    base = _executing_package()
    behind: set[str] = set()
    ahead = [
        found
        for entry in entries
        for found in (entry, *_loaded_for(base, entry.removesuffix(".py").split("/")))
    ]
    while ahead:
        name = ahead.pop()
        if name in behind:
            continue
        behind.add(name)
        try:
            modules = _modules_imported_by((base / name).read_bytes())
        except OSError:
            modules = None
        if modules is None:
            return None
        for module in modules:
            ahead += _loaded_for(base, module.split(".")[1:])
    return behind


def _loaded_for(base: Path, steps: Sequence[str]) -> list[str]:
    """The files one dotted name loads: each package on the way, then the module."""
    stems = ["/".join(steps[:depth]) for depth in range(len(steps) + 1)]
    return [
        found
        for stem in stems
        for found in (f"{stem}/__init__.py".lstrip("/"), f"{stem}.py")
        if (base / found).is_file()
    ]


@lru_cache(maxsize=1024)
def _modules_imported_by(source: bytes) -> frozenset[str] | None:
    """Every ``learning_os`` module one text may import; None when it does not say."""
    modules: set[str] = set()
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names = {alias.name for alias in node.names}
            if node.level or "*" in names:
                return None
            modules |= {str(node.module), *(f"{node.module}.{name}" for name in names)}
        elif (
            isinstance(node, (ast.Name, ast.Attribute))
            and (node.id if isinstance(node, ast.Name) else node.attr) in _UNFOLLOWED
        ):
            return None
    return frozenset(
        module for module in modules if module.split(".")[0] == learning_os.__name__
    )


#: Ways to import a module that its text need not name.
_UNFOLLOWED = frozenset({"import_module", "__import__", "exec", "eval", "run_module", "run_path"})


#: Distributions whose behavior a derived value can depend on: YAML and
#: contract parsing plus the installed Core itself (an installed-package
#: run has no Core tree under the root, so the distribution version is
#: what invalidates it across upgrades).
_RUNTIME_DISTRIBUTIONS = ("PyYAML", "jsonschema", "referencing", "learningos-core")


def _runtime_components() -> tuple[tuple[str, str], ...]:
    """Version facts the runtime digest is built from (seam for tests)."""
    components: list[tuple[str, str]] = [("python", sys.version)]
    for name in _RUNTIME_DISTRIBUTIONS:
        try:
            components.append((name, version(name)))
        except PackageNotFoundError:
            components.append((name, "not-installed"))
    return tuple(components)


def runtime_digest() -> str:
    """Digest the execution environment derived values depend on (F4).

    A cached validation proof is only sound under the validator that
    produced it: a ``jsonschema`` upgrade changing validation behavior
    must not reuse proofs from the old semantics. Same for YAML parsing
    and the interpreter itself. One process computes this once per
    evaluation session; it is constant within a run.
    """
    digest = hashlib.sha256()
    for name, fact in _runtime_components():
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(fact.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


#: Optional distributions backing jsonschema's FormatChecker: the union of
#: the ``format`` and ``format-nongpl`` extras. A format whose provider is
#: absent is silently unchecked (validates True), so provider presence and
#: version are part of what "valid" means — and of the proof key (G3).
_VALIDATOR_FORMAT_DISTRIBUTIONS = (
    "fqdn",
    "idna",
    "isoduration",
    "jsonpointer",
    "rfc3339-validator",
    "rfc3986-validator",
    "rfc3987",
    "rfc3987-syntax",
    "uri-template",
    "webcolors",
)


def _validator_runtime_components() -> tuple[tuple[str, str], ...]:
    """Version facts the validator digest is built from (seam for tests).

    The registered-format set is enumerated from jsonschema itself at
    runtime, so a provider this list never named still moves the digest
    when it registers (or unregisters) a checker; the curated versions
    pin behavior swaps behind one registered name (rfc3987 vs the
    rfc3986-validator/rfc3987-syntax pair both register "uri").
    """
    from jsonschema import FormatChecker  # type: ignore[import-untyped]

    components: list[tuple[str, str]] = [
        ("format-checkers", ",".join(sorted(FormatChecker.checkers)))
    ]
    for name in _VALIDATOR_FORMAT_DISTRIBUTIONS:
        try:
            components.append((name, version(name)))
        except PackageNotFoundError:
            components.append((name, "not-installed"))
    return tuple(components)


def validator_runtime_digest() -> str:
    """Digest the FormatChecker provider closure (G3).

    Keyed into the validation-proof node ONLY: installing, removing, or
    upgrading a format provider changes validation behavior, so it must
    rerun enforce() — without invalidating unrelated semantic nodes.
    """
    digest = hashlib.sha256()
    for name, fact in _validator_runtime_components():
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(fact.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()
