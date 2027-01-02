"""Build the overview in a second process while the commit still validates (ADR-037).

The child is forked from the committing command once the new content is on disk and
loaded, so it works on exactly the snapshot the validator reads. It writes nothing. What
it built comes back through a pipe, and the parent exposes it only after the validation
passed and the snapshot and every other input proved unchanged. A child that could not
start, failed or was cut off means only that the parent builds it itself, as before.
"""

from __future__ import annotations

import _thread
import marshal
import os
import select
import signal
from collections.abc import Callable
from typing import cast

#: Every generated file by path, and the remembered answers that took, by kind.
Overview = tuple[dict[str, str], dict[str, dict[str, str]]]

#: Seconds a child may still need once the validation is done. It started first and has
#: less to do, so one that keeps the parent waiting longer is stuck.
PATIENCE = 20.0


class BuildAhead:
    """One running child. ``result`` collects its work, ``stop`` ends it unused."""

    def __init__(self, pid: int, pipe: int) -> None:
        self._pid = pid
        self._pipe = os.fdopen(pipe, "rb")

    @classmethod
    def start(cls, build: Callable[[], Overview]) -> BuildAhead | None:
        """Fork, or None where the parent must build in order."""
        # A fork copies one thread. A program that runs more, such as the chat host,
        # could leave a lock held for ever in the copy.
        if _thread._count():
            return None
        reading, writing = os.pipe()
        try:
            pid = os.fork()
        except OSError:
            os.close(reading)
            os.close(writing)
            return None
        if pid == 0:
            status = 1
            try:
                os.close(reading)
                built = memoryview(marshal.dumps(build()))
                while built:
                    built = built[os.write(writing, built):]
                status = 0
            finally:
                # Never back into the parent's code: no lock is released and no buffer
                # written a second time.
                os._exit(status)
        os.close(writing)
        return cls(pid, reading)

    def result(self) -> Overview | None:
        """What ``build`` returned, or None when the child did not finish."""
        # It writes only once everything is built, so a first byte means the rest follows.
        if not select.select([self._pipe], [], [], PATIENCE)[0]:
            self.stop()
            return None
        with self._pipe:
            built = self._pipe.read()
        status = os.waitpid(self._pid, 0)[1]
        self._pid = 0
        return cast(Overview, marshal.loads(built)) if status == 0 else None

    def stop(self) -> None:
        """End a child whose work is not wanted. Safe after ``result``."""
        if self._pid:
            self._pipe.close()
            os.kill(self._pid, signal.SIGKILL)
            os.waitpid(self._pid, 0)
            self._pid = 0
