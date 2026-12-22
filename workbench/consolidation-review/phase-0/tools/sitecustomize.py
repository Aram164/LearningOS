"""Records, at interpreter exit, which ``learning_os`` package a process actually imported.

Campaign-local audit shim for the architecture-consolidation campaign (Phase 0).
Put this directory on PYTHONPATH and set LOS_SIDE_AUDIT_DIR. Every Python process
then writes one small JSON file when it exits. The directory holds only this file,
and PYTHONPATH entries come after the script directory, so import resolution does
not change. A process that exits through os._exit or is killed writes nothing.
"""
import atexit
import json
import os
import sys
import time


def _record() -> None:
    directory = os.environ.get("LOS_SIDE_AUDIT_DIR")
    if not directory:
        return
    package = sys.modules.get("learning_os")
    record = {
        "expected_revision": os.environ.get("LOS_SIDE_EXPECTED_REVISION"),
        "learning_os_file": getattr(package, "__file__", None),
        "imported_learning_os": package is not None,
        "cwd": os.getcwd(),
        "executable": sys.executable,
        "argv0": sys.argv[0] if sys.argv else None,
    }
    try:
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, f"{time.time_ns()}-{os.getpid()}.json"), "w", encoding="utf-8") as handle:
            json.dump(record, handle, indent=1, sort_keys=True)
    except OSError:
        pass


atexit.register(_record)
