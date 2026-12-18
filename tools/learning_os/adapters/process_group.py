"""Shared process-group termination for study broker and launcher children.

Both the broker's Core subprocesses and the launcher's sandboxed child run
in their own session (``start_new_session=True``), so descendants share the
leader's process group. Termination must not stop at the leader: a leader
can exit on SIGTERM while a grandchild that ignores it keeps running.
Escalation therefore checks whether the *group* is still alive after the
leader exits, and only then returns.

This module is the one supervision primitive for every LearningOS child that
runs in its own session (#122, #124, #116): ``terminate_process_group`` ends a
group whether or not its leader has already exited, ``communicate_bounded``
collects a child's pipes under byte budgets, and ``read_tail`` reads only the
end of a log a child wrote. A descendant that leaves the group itself
(``setsid``/``setpgid``) is outside what a process-group signal can reach; the
chat and study confinement boundaries document that residual (#127 H-03).
"""

from __future__ import annotations

import contextlib
import os
import selectors
import signal
import subprocess
import time
from pathlib import Path

from learning_os.store.contracts.write_scopes import guard_tool_output_path


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # EPERM and other probe failures do not establish that the group is gone.
        return True
    return True


def terminate_process_group(
    proc: subprocess.Popen,  # type: ignore[type-arg]
    *,
    pgid: int | None = None,
    grace_s: float = 1.0,
    kill_wait_s: float = 2.0,
) -> bool:
    """SIGTERM the whole owned group, then SIGKILL survivors — leader or not.

    Returns True when no member of the owned group can still be signalled,
    False when termination could not be established. ``pgid`` is the group
    captured at spawn (a session leader's pid is its pgid); without it the
    group is read from the still-unreaped leader only — never from an
    already reaped pid, whose number the OS may have recycled for an
    unrelated process.
    """
    if pgid is None:
        if proc.returncode is not None:
            # Reaped: the pid may already name an unrelated process, so its
            # group is unknowable. Refuse to guess; report the uncertainty.
            return False
        try:
            pgid = os.getpgid(proc.pid)
        except (ProcessLookupError, OSError):
            return True
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pgid, signal.SIGTERM)
    # The grace period belongs to the whole group, not only the leader: after a
    # leader that already exited, descendants still get ``grace_s`` to stop.
    # The leader is reaped as soon as it exits, since an unreaped zombie would
    # keep the group signalable and hold the loop until the deadline.
    deadline = time.monotonic() + grace_s
    while True:
        if proc.returncode is None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=0.02)
        if proc.returncode is not None and not _group_alive(pgid):
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pgid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=kill_wait_s)
    deadline = time.monotonic() + kill_wait_s
    while _group_alive(pgid) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not _group_alive(pgid)


class OutputLimitExceeded(Exception):
    """A child wrote more than its byte budget to one stream."""

    def __init__(self, stream: str, limit: int) -> None:
        super().__init__(f"{stream} exceeded {limit} bytes")
        self.stream = stream
        self.limit = limit


def communicate_bounded(
    proc: subprocess.Popen[bytes],
    stdin_data: bytes | None,
    *,
    timeout_s: float,
    max_stdout: int,
    max_stderr: int,
) -> tuple[bytes, bytes]:
    """``Popen.communicate`` with a byte budget per stream (#122 RT-02).

    Pipes are drained as data arrives, so host memory never holds more than
    ``max_stdout + max_stderr`` plus one read. Crossing a budget raises
    ``OutputLimitExceeded`` at once and the deadline raises
    ``subprocess.TimeoutExpired``; in both cases the caller owns termination
    (``terminate_process_group``), exactly as after ``communicate`` timing out.
    The child must have been started with binary pipes for stdout and stderr,
    and with ``stdin=PIPE`` when ``stdin_data`` is given.
    """
    deadline = time.monotonic() + timeout_s
    limits = {"stdout": max_stdout, "stderr": max_stderr}
    chunks: dict[str, list[bytes]] = {"stdout": [], "stderr": []}
    sizes = {"stdout": 0, "stderr": 0}
    pending = memoryview(stdin_data) if stdin_data else memoryview(b"")
    with selectors.DefaultSelector() as selector:
        for name in ("stdout", "stderr"):
            stream = getattr(proc, name)
            if stream is not None:
                selector.register(stream, selectors.EVENT_READ, name)
        if proc.stdin is not None:
            if pending:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                proc.stdin.close()
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(proc.args, timeout_s)
            for key, _events in selector.select(remaining):
                name = key.data
                if name == "stdin":
                    assert proc.stdin is not None
                    try:
                        written = os.write(key.fd, pending[:65_536])
                    except BrokenPipeError:
                        written = len(pending)
                    pending = pending[written:]
                    if not pending:
                        selector.unregister(key.fileobj)
                        proc.stdin.close()
                    continue
                data = os.read(key.fd, 65_536)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                sizes[name] += len(data)
                if sizes[name] > limits[name]:
                    raise OutputLimitExceeded(name, limits[name])
                chunks[name].append(data)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(proc.args, timeout_s)
    proc.wait(timeout=remaining)
    return b"".join(chunks["stdout"]), b"".join(chunks["stderr"])


def read_tail(path: Path, max_bytes: int) -> bytes:
    """The last ``max_bytes`` of a file, without reading the rest (#116)."""
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        stream.seek(max(0, size - max_bytes))
        return stream.read(max_bytes)


def truncate_to_tail(path: Path, max_bytes: int) -> None:
    """Keep only the last ``max_bytes`` of a log a finished child wrote (#116)."""
    target = guard_tool_output_path(path)
    with target.open("r+b") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size <= max_bytes:
            return
        stream.seek(size - max_bytes)
        tail = stream.read(max_bytes)
        stream.seek(0)
        stream.write(tail)
        stream.truncate(len(tail))
