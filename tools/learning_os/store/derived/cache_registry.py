"""Process-local cache reset registry and coherent code-tree generation identity.

Pure stdlib leaf module in the ``store`` layer so every cache owner across
``store``, ``derive``, ``app`` and ``adapters`` can register a deterministic
reset hook without introducing upward or cyclic imports.
"""

from __future__ import annotations

import hashlib
import os
import stat
import threading
from collections.abc import Callable
from pathlib import Path

_LOCK = threading.Lock()
_CLEAR_CALLBACKS: dict[str, Callable[[], None]] = {}


def register_cache_clear(name: str, callback: Callable[[], None]) -> None:
    """Register one named process-local cache reset hook."""
    with _LOCK:
        _CLEAR_CALLBACKS[name] = callback


def registered_cache_names() -> tuple[str, ...]:
    """Return sorted registered cache names (for diagnostics and tests)."""
    with _LOCK:
        return tuple(sorted(_CLEAR_CALLBACKS))


def clear_all_caches() -> None:
    """Invoke every registered process-local cache reset hook."""
    with _LOCK:
        callbacks = list(_CLEAR_CALLBACKS.items())
    for _name, callback in callbacks:
        callback()


def code_tree_generation(core_root: Path) -> str:
    """Coherent stat fingerprint of the Core Python package and CLI entrypoints.

    Walks ``tools/learning_os/**/*.py`` plus ``tools/los.py`` and
    ``tools/seal_envelope.py`` using ``os.scandir`` (no symlink following),
    recording missing-directory, symlink, and file stat tuples
    ``(dev, ino, size, mtime_ns, ctime_ns)`` in sorted relative order.
    Any edit, file addition, deletion, or symlink swap moves this digest.
    """
    resolved_core = Path(os.path.realpath(core_root))
    tools_dir = resolved_core / "tools"
    pkg_dir = tools_dir / "learning_os"
    entries: list[str] = []

    for script_name in ("los.py", "seal_envelope.py"):
        script_path = tools_dir / script_name
        try:
            st = os.lstat(script_path)
        except FileNotFoundError:
            entries.append(f"tools/{script_name}\0absent")
        except OSError:
            entries.append(f"tools/{script_name}\0unreadable")
        else:
            if stat.S_ISLNK(st.st_mode):
                try:
                    target = os.readlink(script_path)
                except OSError:
                    target = "<unreadable>"
                entries.append(
                    f"tools/{script_name}\0L\0{st.st_dev}\0{st.st_ino}\0"
                    f"{st.st_mtime_ns}\0{st.st_ctime_ns}\0{target}"
                )
            elif stat.S_ISREG(st.st_mode):
                entries.append(
                    f"tools/{script_name}\0F\0{st.st_dev}\0{st.st_ino}\0"
                    f"{st.st_size}\0{st.st_mtime_ns}\0{st.st_ctime_ns}"
                )
            else:
                entries.append(f"tools/{script_name}\0other\0{st.st_mode}")

    try:
        pkg_st = os.lstat(pkg_dir)
    except FileNotFoundError:
        entries.append("tools/learning_os\0absent")
    except OSError:
        entries.append("tools/learning_os\0unreadable")
    else:
        if stat.S_ISLNK(pkg_st.st_mode):
            try:
                target = os.readlink(pkg_dir)
            except OSError:
                target = "<unreadable>"
            entries.append(
                f"tools/learning_os\0L\0{pkg_st.st_dev}\0{pkg_st.st_ino}\0"
                f"{pkg_st.st_mtime_ns}\0{pkg_st.st_ctime_ns}\0{target}"
            )
        elif not stat.S_ISDIR(pkg_st.st_mode):
            entries.append(f"tools/learning_os\0other\0{pkg_st.st_mode}")
        else:
            stack: list[tuple[str, str]] = [(str(pkg_dir), "tools/learning_os")]
            while stack:
                dir_path, rel_prefix = stack.pop()
                try:
                    with os.scandir(dir_path) as it:
                        children = list(it)
                except OSError:
                    entries.append(f"{rel_prefix}\0unreadable")
                    continue
                for child in children:
                    if child.name == "__pycache__":
                        continue
                    rel = f"{rel_prefix}/{child.name}"
                    try:
                        st = child.stat(follow_symlinks=False)
                    except OSError:
                        entries.append(f"{rel}\0unreadable")
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        try:
                            target = os.readlink(child.path)
                        except OSError:
                            target = "<unreadable>"
                        entries.append(
                            f"{rel}\0L\0{st.st_dev}\0{st.st_ino}\0"
                            f"{st.st_mtime_ns}\0{st.st_ctime_ns}\0{target}"
                        )
                    elif stat.S_ISDIR(st.st_mode):
                        stack.append((child.path, rel))
                    elif child.name.endswith(".py") and stat.S_ISREG(st.st_mode):
                        entries.append(
                            f"{rel}\0F\0{st.st_dev}\0{st.st_ino}\0"
                            f"{st.st_size}\0{st.st_mtime_ns}\0{st.st_ctime_ns}"
                        )

    entries.sort()
    hasher = hashlib.sha256()
    hasher.update(b"learningos-code-gen-v1\0")
    for row in entries:
        hasher.update(row.encode("utf-8", errors="surrogateescape"))
        hasher.update(b"\n")
    return hasher.hexdigest()
