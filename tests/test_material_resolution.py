"""The shared materials opener: grammar, no-follow boundary, typed failures.

Every reader that opens one materials-root-relative PDF goes through
``store.materials.resolution.open_material_relpath`` — ``material-search
--material``, ``material-span --material``, and the reading store's source
verification. Its refusal *reasons* are part of the contract callers map onto
their own sites, so each one is exercised here, including the failure modes a
regular file never produces: a FIFO with no writer, a Unix socket, a
permission-denied leaf, and a directory wearing a ``.pdf`` name.

The FIFO case runs in a subprocess with a timeout on purpose: a blocking
``open`` hangs the whole process, so a test that merely called the opener would
hang the suite instead of failing it.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
TOOLS_DIR = REPO_ROOT / "tools"
for _path in (str(TESTS_DIR), str(TOOLS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from repo_builders import write_minimal_pdf  # noqa: E402

from learning_os.store.materials.resolution import (  # noqa: E402
    MaterialPathError,
    open_material_relpath,
)


def _materials(tmp_path: Path) -> Path:
    root = tmp_path / "LearningOS" / "materials"
    root.mkdir(parents=True)
    write_minimal_pdf(root / "source-demo-book" / "lecture.pdf", ["One page of text"])
    return root


def _reason(materials: Path, relative: str) -> str:
    with pytest.raises(MaterialPathError) as refused:
        open_material_relpath(materials, relative)
    return refused.value.reason


def test_regular_file_opens_blocking_and_stays_inside_the_root(tmp_path: Path) -> None:
    """The happy path, and the descriptor is left in blocking mode."""
    materials = _materials(tmp_path)
    physical, handle = open_material_relpath(materials, "source-demo-book/lecture.pdf")
    try:
        assert physical == materials.resolve() / "source-demo-book" / "lecture.pdf"
        assert os.read(handle, 1) == b"%"
        flags = fcntl.fcntl(handle, fcntl.F_GETFL)
        assert flags & os.O_NONBLOCK == 0
    finally:
        os.close(handle)


def test_a_symlinked_materials_root_keeps_working(tmp_path: Path) -> None:
    """A copied trial world may mount materials through a link at the root."""
    real = tmp_path / "real-materials"
    real.mkdir()
    write_minimal_pdf(real / "lecture.pdf", ["One page of text"])
    mounted = tmp_path / "LearningOS" / "materials"
    mounted.parent.mkdir()
    mounted.symlink_to(real, target_is_directory=True)

    physical, handle = open_material_relpath(mounted, "lecture.pdf")
    os.close(handle)
    assert physical == real.resolve() / "lecture.pdf"


def test_a_fifo_leaf_refuses_instead_of_blocking(tmp_path: Path) -> None:
    """A FIFO with no writer cannot hold the opener open."""
    materials = _materials(tmp_path)
    fifo = materials / "source-demo-book" / "pipe.pdf"
    os.mkfifo(fifo)

    script = textwrap.dedent(
        f"""
        import sys
        from pathlib import Path
        sys.path.insert(0, {str(TOOLS_DIR)!r})
        from learning_os.store.materials.resolution import (
            MaterialPathError, open_material_relpath,
        )
        try:
            open_material_relpath(Path({str(materials)!r}), "source-demo-book/pipe.pdf")
        except MaterialPathError as exc:
            print(exc.reason)
        else:
            print("opened")
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "not-regular"


def test_a_unix_socket_leaf_is_not_a_regular_file() -> None:
    """AF_UNIX paths are short, so this root lives in the system temp dir."""
    base = Path(tempfile.mkdtemp(prefix="los-", dir=tempfile.gettempdir()))
    try:
        materials = base / "m"
        (materials / "d").mkdir(parents=True)
        socket_path = materials / "d" / "s.pdf"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(socket_path))
            assert _reason(materials, "d/s.pdf") == "not-regular"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_a_directory_named_like_a_pdf_is_not_a_regular_file(tmp_path: Path) -> None:
    materials = _materials(tmp_path)
    (materials / "source-demo-book" / "folder.pdf").mkdir()
    assert _reason(materials, "source-demo-book/folder.pdf") == "not-regular"


def test_a_symlink_leaf_or_component_is_refused(tmp_path: Path) -> None:
    materials = _materials(tmp_path)
    (materials / "source-demo-book" / "link.pdf").symlink_to(
        materials / "source-demo-book" / "lecture.pdf")
    assert _reason(materials, "source-demo-book/link.pdf") == "symlink"

    (materials / "elsewhere").symlink_to(materials / "source-demo-book",
                                         target_is_directory=True)
    assert _reason(materials, "elsewhere/lecture.pdf") == "symlink"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a 000 file")
def test_permission_denied_is_a_typed_unreadable_reason(tmp_path: Path) -> None:
    materials = _materials(tmp_path)
    leaf = materials / "source-demo-book" / "lecture.pdf"
    leaf.chmod(0o000)
    try:
        assert _reason(materials, "source-demo-book/lecture.pdf") == "unreadable"
    finally:
        leaf.chmod(0o644)


@pytest.mark.skipif(os.geteuid() == 0, reason="root enters a 000 directory")
def test_a_permission_denied_component_is_unreadable(tmp_path: Path) -> None:
    materials = _materials(tmp_path)
    folder = materials / "source-demo-book"
    folder.chmod(0o000)
    try:
        assert _reason(materials, "source-demo-book/lecture.pdf") == "unreadable"
    finally:
        folder.chmod(0o755)


def test_missing_root_and_bad_form_keep_their_reasons(tmp_path: Path) -> None:
    materials = _materials(tmp_path)
    assert _reason(materials, "source-demo-book/absent.pdf") == "missing"
    assert _reason(tmp_path / "nowhere", "lecture.pdf") == "root-missing"
    assert _reason(materials, "../lecture.pdf") == "bad-form"
    assert _reason(materials, "source-demo-book/notes.txt") == "bad-form"
