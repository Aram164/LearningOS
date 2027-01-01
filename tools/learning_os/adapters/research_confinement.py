"""macOS confinement for the Managed Research Executor (MRE) stdio server.

Codex launches stdio MCP servers on the host, outside its own shell sandbox
(verified against Codex 0.177.4 source and effect tests). The research server
therefore applies its own Seatbelt profile before any model-callable code runs:
all writes are denied except the server's private scratch directory and
``/dev/null``; all network access is denied; only the Python interpreter that
runs this server may be executed; and reads are an explicit allowlist: the
checkout, the authorized data root, the private scratch directory, the Python
runtime (interpreter and linked libraries), the macOS system runtime and
explicitly supplied dependency roots. Everything else, including user homes,
temporary directories, mounted volumes, sibling workspaces, credentials and
network state, is unreadable by default.

The profile is deliberately narrower than a general study launch: no shell, no
workspace writes, no network exceptions, no keychain or agent sockets. The
existing study/phase-a permission profiles are not touched or weakened; this is
an independent confinement for the read-only research tool server.
"""

from __future__ import annotations

import argparse
import functools
import os
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from learning_os.domain.failures import WriteRefused
from learning_os.store.session_ledger import research_checkout_env

SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
# Never a PATH lookup: otool output decides which directories the child may read.
OTOOL = "/usr/bin/otool"
DEFAULT_PYTHON_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"
RESPONSE_FORMATS = ("legacy", "evidence-v1")

#: macOS runtime trees a Python process needs to load the loader and system
#: libraries. They contain no learner or user data; every other read is either
#: one of the explicit roots or denied.
_SYSTEM_READ_ROOTS = (
    Path("/usr/lib"),
    Path("/usr/share"),
    Path("/System/Library"),
    Path("/Library/Apple"),
)

#: Device nodes Python needs; never the whole ``/dev`` tree.
_DEVICE_READ_LITERALS = (
    Path("/dev/null"),
    Path("/dev/urandom"),
    Path("/dev/random"),
)

#: Roots that are too broad to grant as a caller-supplied runtime read root or
#: as a scratch directory: user homes, temp roots, volumes with other users'
#: data, system trees and package-manager roots that contain unrelated state.
_BROAD_ROOTS = (
    Path("/"),
    Path("/Users"),
    Path("/private"),
    Path("/private/tmp"),
    Path("/private/var"),
    Path("/private/var/tmp"),
    Path("/private/var/folders"),
    Path("/tmp"),
    Path("/var"),
    Path("/var/tmp"),
    Path("/Volumes"),
    Path("/etc"),
    Path("/private/etc"),
    Path("/System"),
    Path("/Library"),
    Path("/usr"),
    Path("/usr/local"),
    Path("/bin"),
    Path("/sbin"),
    Path("/opt"),
    Path("/opt/homebrew"),
    Path("/opt/homebrew/Cellar"),
    Path("/opt/homebrew/opt"),
    Path("/dev"),
)


class ConfinementConfigError(ValueError):
    """A confinement path is unsafe, too broad or overlaps a protected root."""


def _sbpl_quote(value: str) -> str:
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ConfinementConfigError("path contains a control character")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _unique_paths(paths: Sequence[Path]) -> tuple[Path, ...]:
    seen: set[str] = set()
    unique: list[Path] = []
    for path in paths:
        text = str(path)
        if text not in seen:
            seen.add(text)
            unique.append(path)
    return tuple(unique)


def _resolved_forms(path: Path) -> tuple[Path, ...]:
    """Lexical and resolved forms, because Seatbelt matches the real path."""
    lexical = Path(os.path.abspath(path))
    resolved = Path(os.path.realpath(path))
    return _unique_paths((lexical, resolved))


def _within_or_equal(child: Path, parent: Path) -> bool:
    return child == parent or child.is_relative_to(parent)


def _path_lookup_forms(path: Path) -> tuple[Path, ...]:
    """Every lexical, parent-resolved or target form of ``path``'s symlink chain.

    A symlink chain can include paths under a symlinked parent directory (for
    example ``/opt/homebrew/opt/python@3.14/bin/python3.14`` traversing
    ``Cellar/python@3.14/.../bin/python3.14``); both intermediate and final
    forms are needed because the OS and Seatbelt match them separately.
    """
    forms: list[Path] = []
    seen: set[str] = set()
    queue = [Path(os.path.abspath(path))]
    while queue:
        current = queue.pop(0)
        text = str(current)
        if text in seen:
            continue
        seen.add(text)
        forms.append(current)
        resolved = Path(os.path.realpath(current))
        if str(resolved) not in seen:
            queue.append(resolved)
        parent_resolved = Path(os.path.realpath(current.parent))
        parent_form = parent_resolved / current.name
        if str(parent_form) not in seen:
            queue.append(parent_form)
        if current.is_symlink():
            target = os.readlink(current)
            target_path = Path(os.path.normpath(
                target
                if os.path.isabs(target)
                else os.path.join(str(parent_resolved), target)
            ))
            if str(target_path) not in seen:
                queue.append(target_path)
    return _unique_paths(tuple(sorted(forms, key=str)))


def python_exec_paths(python: Path) -> tuple[Path, ...]:
    """Every file path the OS may exec for ``python``: symlink chain, target and app."""
    candidates = [path for path in _path_lookup_forms(python) if path.is_file()]
    resolved = Path(os.path.realpath(python))
    for parent in resolved.parents:
        app_binary = parent / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
        if app_binary.is_file():
            candidates.extend(_resolved_forms(app_binary))
            break
    return _unique_paths(candidates)


def _python_framework_root(python: Path) -> Path | None:
    """Return the ``Python.framework/Versions/X.Y`` root for a framework Python."""
    resolved = Path(os.path.realpath(python))
    for candidate in (resolved, *resolved.parents):
        if (
            candidate.parent.name == "Versions"
            and candidate.parent.parent.name == "Python.framework"
        ):
            return candidate
    return None


@functools.lru_cache(maxsize=32)
def _dependency_lib_roots(framework_root_text: str) -> tuple[Path, ...]:
    """Read roots for non-system dylibs linked by the Python runtime itself.

    Homebrew Python's ``lib-dynload`` modules link absolute paths such as
    ``/opt/homebrew/opt/sqlite/lib/libsqlite3.dylib``. Seatbelt matches the
    resolved Cellar path, so both lexical and resolved forms of each linked
    library directory are allowed. This keeps the allowlist narrow: only the
    directories of libraries the interpreter actually links are added.
    """
    framework_root = Path(framework_root_text)
    if not Path(OTOOL).is_file():
        return ()
    targets: list[Path] = []
    for name in ("Python",):
        candidate = framework_root / name
        if candidate.is_file():
            targets.append(candidate)
    bin_dir = framework_root / "bin"
    if bin_dir.is_dir():
        targets.extend(sorted(path for path in bin_dir.iterdir() if path.is_file()))
    lib_dir = framework_root / "lib"
    if lib_dir.is_dir():
        targets.extend(sorted(path for path in lib_dir.rglob("lib-dynload/*.so") if path.is_file()))
    roots: list[Path] = []
    system_prefixes = tuple(Path(os.path.realpath(root)) for root in _SYSTEM_READ_ROOTS)
    for target in _unique_paths(targets):
        try:
            completed = subprocess.run(
                [OTOOL, "-L", str(target)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        for line in completed.stdout.splitlines()[1:]:
            dependency = line.strip().split(" (", 1)[0].strip()
            if not dependency.startswith("/"):
                continue
            dependency_path = Path(dependency)
            resolved_dependency = Path(os.path.realpath(dependency_path))
            if _within_or_equal(resolved_dependency, framework_root):
                continue
            if any(_within_or_equal(resolved_dependency, root) for root in system_prefixes):
                continue
            if not resolved_dependency.exists():
                continue
            roots.extend(_resolved_forms(dependency_path.parent))
    return _unique_paths(roots)


def _python_read_roots(python: Path) -> tuple[Path, ...]:
    """Read roots for the interpreter's framework/stdlib and linked libraries."""
    framework_root = _python_framework_root(python)
    if framework_root is None:
        return ()
    return _unique_paths(
        (framework_root, *_dependency_lib_roots(str(framework_root)))
    )


def _reject_broad_path(
    path: Path,
    *,
    label: str,
    protected: Sequence[Path] = (),
    reject_inside_protected: bool = False,
) -> None:
    """Refuse a root that is too broad or overlaps a protected tree."""
    forms = _resolved_forms(path)
    home = Path(os.path.realpath(Path.home()))
    broad = (*_BROAD_ROOTS, home)
    for form in forms:
        if form == Path("/"):
            raise ConfinementConfigError(f"{label} must not be the filesystem root")
        for forbidden in broad:
            if form == forbidden or forbidden.is_relative_to(form):
                raise ConfinementConfigError(
                    f"{label} is too broad for confinement: {path}"
                )
        for protected_form in protected:
            for protected_candidate in _resolved_forms(protected_form):
                if _within_or_equal(protected_candidate, form):
                    raise ConfinementConfigError(
                        f"{label} overlaps protected root {protected_form}: {path}"
                    )
                if reject_inside_protected and _within_or_equal(form, protected_candidate):
                    raise ConfinementConfigError(
                        f"{label} overlaps protected root {protected_form}: {path}"
                    )


def _validate_scratch_dir(
    scratch_dir: Path,
    *,
    core_root: Path,
    data_root: Path,
    materials_root: Path,
    runtime_read_roots: Sequence[Path],
    extra_protected: Sequence[Path],
) -> None:
    if not scratch_dir.exists() or not scratch_dir.is_dir():
        raise ConfinementConfigError(f"scratch_dir must be an existing directory: {scratch_dir}")
    _reject_broad_path(
        scratch_dir,
        label="scratch_dir",
        protected=(
            core_root,
            data_root,
            materials_root,
            *runtime_read_roots,
            *extra_protected,
        ),
        reject_inside_protected=True,
    )
    # Seatbelt matches paths, not inodes. A pre-existing hard link inside the
    # writable scratch directory could therefore write through to a protected
    # data file; refuse that state before any model-callable code starts.
    for dirpath, _dirnames, filenames in os.walk(scratch_dir, followlinks=False):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                status = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(status.st_mode) and status.st_nlink > 1:
                raise ConfinementConfigError(
                    f"scratch_dir contains a hard-linked file: {path}"
                )


def _validate_runtime_read_roots(
    runtime_read_roots: Sequence[Path],
    *,
    core_root: Path,
    data_root: Path,
    materials_root: Path,
    scratch_dir: Path,
    extra_protected: Sequence[Path],
) -> None:
    protected = (core_root, data_root, materials_root, scratch_dir, *extra_protected)
    for root in runtime_read_roots:
        if not root.exists() or not root.is_dir():
            raise ConfinementConfigError(
                f"runtime_read_roots must be existing directories: {root}"
            )
        _reject_broad_path(root, label="runtime_read_roots", protected=protected)


def build_research_sandbox_profile(
    *,
    core_root: Path,
    data_root: Path,
    scratch_dir: Path,
    python: Path,
    page_cards: bool = False,
    runtime_read_roots: Sequence[Path] = (),
) -> str:
    """Return a macOS Seatbelt profile for one read-only MRE server instance.

    ``scratch_dir`` is the single writable directory (it holds the shared
    operator lock file the existing ``los`` CLI creates); ``TMPDIR`` and
    ``HOME`` for the confined process point there. ``runtime_read_roots`` are
    existing dependency trees outside the checkout and data root, such as a
    shared virtualenv site-packages. Reads are an explicit allowlist: the
    profile denies ``file-read*`` under ``/`` first and then allows only the
    concrete roots named here, the Python runtime and the macOS system runtime.
    Excessively broad runtime roots and any scratch directory overlapping the
    checkout, data root, materials or runtime dependencies are refused.
    """
    python_runtime_roots = _python_read_roots(python)
    materials_root = Path(os.path.realpath(data_root)).parent / "materials"
    extra_protected = (
        *python_runtime_roots,
        *(_SYSTEM_READ_ROOTS),
    )
    _validate_scratch_dir(
        scratch_dir,
        core_root=core_root,
        data_root=data_root,
        materials_root=materials_root,
        runtime_read_roots=runtime_read_roots,
        extra_protected=extra_protected,
    )
    _validate_runtime_read_roots(
        runtime_read_roots,
        core_root=core_root,
        data_root=data_root,
        materials_root=materials_root,
        scratch_dir=scratch_dir,
        extra_protected=extra_protected,
    )

    allowed_read_paths: list[Path] = []
    for root in (core_root, data_root, materials_root):
        allowed_read_paths.extend(_resolved_forms(root))
    allowed_read_paths.extend(_resolved_forms(scratch_dir))
    for root in runtime_read_roots:
        allowed_read_paths.extend(_resolved_forms(root))
    for root in (*python_runtime_roots, *_SYSTEM_READ_ROOTS):
        if root.exists():
            allowed_read_paths.extend(_resolved_forms(root))
    allowed_read_paths = list(_unique_paths(allowed_read_paths))

    allowed_read_literals: list[Path] = [Path("/"), *_DEVICE_READ_LITERALS]
    for path in python_exec_paths(python):
        allowed_read_literals.extend(_resolved_forms(path))
    allowed_read_literals = list(_unique_paths(allowed_read_literals))

    allowed_writes = list(_unique_paths(list(_resolved_forms(scratch_dir))))
    if page_cards:
        from learning_os.adapters.obsidian_chat_provider import page_card_paths

        # No authority over notes, user history or other reading records.
        card_paths = [Path(p) for p in page_card_paths(data_root.resolve())]
        allowed_read_paths.extend(card_paths)
        allowed_writes.extend(card_paths)
    exec_literals = list(python_exec_paths(python))

    ancestor_metadata: set[Path] = set()
    for root in (
        *allowed_read_paths,
        *allowed_read_literals,
        *allowed_writes,
        *exec_literals,
    ):
        ancestor_metadata.add(root)
        for parent in root.parents:
            ancestor_metadata.add(parent)

    lines = [
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        "(deny file-write*)",
        '(allow file-write* (literal "/dev/null") '
        + " ".join(f'(subpath "{_sbpl_quote(str(path))}")' for path in allowed_writes)
        + ")",
        "(deny process-exec*)",
        "(allow process-exec "
        + " ".join(
            f'(literal "{_sbpl_quote(str(path))}")'
            for path in exec_literals
        )
        + ")",
        '(deny file-read* (subpath "/"))',
        "(allow file-read-metadata "
        + " ".join(
            f'(literal "{_sbpl_quote(str(path))}")'
            for path in sorted(ancestor_metadata, key=str)
        )
        + ")",
        "(allow file-read* "
        + " ".join(
            f'(literal "{_sbpl_quote(str(path))}")' for path in allowed_read_literals
        )
        + " "
        + " ".join(
            f'(subpath "{_sbpl_quote(str(path))}")' for path in allowed_read_paths
        )
        + ")",
    ]
    return "\n".join(lines) + "\n"


def confined_server_env(
    *,
    scratch_dir: Path,
    data_root: Path,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Minimal clean environment for a confined MRE server; no host capabilities."""
    source = os.environ if base is None else base
    env = {
        "PATH": DEFAULT_PYTHON_PATH,
        "HOME": str(scratch_dir),
        "TMPDIR": str(scratch_dir),
        "LANG": source.get("LANG", "en_US.UTF-8"),
        "LC_ALL": source.get("LC_ALL", "en_US.UTF-8"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LOS_TRACE_STORE_DENY": str(Path(os.path.realpath(data_root))),
    }
    if "TZ" in source:
        env["TZ"] = source["TZ"]
    return env


def confined_server_argv(
    *,
    python: Path,
    server_script: Path,
    core_root: Path,
    data_root: Path,
    scratch_dir: Path,
    runtime_read_roots: Sequence[Path] = (),
    server_args: Sequence[str] = (),
) -> list[str]:
    """Full argv launching the MRE server under Seatbelt (no shell involved)."""
    profile = build_research_sandbox_profile(
        core_root=core_root,
        data_root=data_root,
        scratch_dir=scratch_dir,
        python=python,
        runtime_read_roots=runtime_read_roots,
        page_cards="--page-cards" in server_args,
    )
    return [
        str(SANDBOX_EXEC),
        "-p",
        profile,
        str(python),
        "-I",
        "-B",
        str(server_script),
        "--core-root",
        str(core_root),
        "--root",
        str(data_root),
        *server_args,
    ]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="research_confined_server",
        description=(
            "Launch the LearningOS managed research stdio MCP server inside an "
            "independent macOS Seatbelt sandbox (explicit read allowlist, "
            "scratch-only writes, no network, no shell)."
        ),
    )
    parser.add_argument(
        "--core-root",
        type=Path,
        default=None,
        help="Checkout whose tools/los.py and schemas are used (default: this checkout).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="LearningOS repository root to read (default: --core-root).",
    )
    parser.add_argument(
        "--scratch-dir",
        type=Path,
        required=True,
        help="Existing private directory; the only writable path inside the sandbox.",
    )
    parser.add_argument(
        "--python",
        type=Path,
        default=None,
        help="Python interpreter to run (default: --core-root/.venv/bin/python or this Python).",
    )
    parser.add_argument(
        "--runtime-read-root",
        type=Path,
        action="append",
        default=[],
        help="Extra read-only dependency root (repeatable), e.g. shared site-packages.",
    )
    parser.add_argument("--max-concurrent", type=int, default=None)
    parser.add_argument("--max-pending", type=int, default=None)
    parser.add_argument("--timeout-s", type=float, default=None)
    parser.add_argument("--max-stdout", type=int, default=None)
    parser.add_argument("--max-stderr", type=int, default=None)
    parser.add_argument(
        "--response-format",
        choices=RESPONSE_FORMATS,
        default=None,
        help="Model-visible tool response format forwarded to the server at startup.",
    )
    parser.add_argument("--page-cards", action="store_true", help="Enable private page cards for a study chat.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    core_root = (
        args.core_root
        if args.core_root is not None
        else Path(__file__).resolve().parents[3]
    )
    data_root = args.root if args.root is not None else core_root
    if args.python is not None:
        python = args.python
    else:
        candidate = core_root / ".venv" / "bin" / "python"
        python = candidate if candidate.exists() else Path(sys.executable)
    server_args: list[str] = ["--page-cards"] if args.page_cards else []
    for flag, value in (
        ("--response-format", args.response_format),
        ("--max-concurrent", args.max_concurrent),
        ("--max-pending", args.max_pending),
        ("--timeout-s", args.timeout_s),
        ("--max-stdout", args.max_stdout),
        ("--max-stderr", args.max_stderr),
    ):
        if value is not None:
            server_args.extend((flag, str(value)))
    try:
        confined_argv = confined_server_argv(
            python=python,
            server_script=core_root / "tools" / "research_tool_server.py",
            core_root=core_root,
            data_root=data_root,
            scratch_dir=args.scratch_dir,
            runtime_read_roots=args.runtime_read_root,
            server_args=server_args,
        )
        checkout = research_checkout_env(data_root)
    except (ConfinementConfigError, WriteRefused, OSError) as exc:
        parser.error(str(exc))
    env = confined_server_env(
        scratch_dir=args.scratch_dir,
        data_root=data_root,
        base=os.environ,
    )
    env.update(checkout)
    os.execve(str(SANDBOX_EXEC), confined_argv, env)
    return 0
