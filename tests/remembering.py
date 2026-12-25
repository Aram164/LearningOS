"""What the tests need to know about ``store/derived/remembered.py``.

One process answers from its own memory, so "warm" and "cold" only mean
something across commands: ``later_command`` ends one and starts the next.
"""

from __future__ import annotations

from pathlib import Path

from learning_os.store import digests
from learning_os.store.derived import remembered


def forget() -> None:
    """Start a process that remembers nothing yet."""
    remembered._OPEN.clear()
    digests.clear()


def later_command(root: Path) -> None:
    """Finish this command as a writing one does, and start the next."""
    remembered.keep(root)
    forget()


def memory_file(root: Path, name: str) -> Path:
    return root / "generated" / "derived-state" / f"{name}.memory"


def kept(root: Path, name: str) -> int:
    """How many answers of one kind the last command left behind."""
    path = memory_file(root, name)
    return len(path.read_bytes().split(b"\n")) - 1 if path.is_file() else 0
