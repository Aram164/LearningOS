"""The overview built in a second process while a commit validates (ADR-037).

Each case runs in a process of its own, as the command line does: a test worker has more
than one thread, and there the commit builds in order.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from test_study_save import _explanation_item, _seal_and_submit, _study_repo

from learning_os.derive.projection import generate_all
from learning_os.store.loader import load_repo

TOOLS = Path(__file__).resolve().parents[1] / "tools"


def _python(code: str, *args: str) -> str:
    done = subprocess.run(
        [sys.executable, "-B", "-c", "import os, sys, threading, time\n"
         "from learning_os.app import build_ahead\n"
         "from learning_os.app.build_ahead import BuildAhead\n"
         "def no_child_left():\n"
         "    try:\n"
         "        os.waitpid(-1, os.WNOHANG)\n"
         "    except ChildProcessError:\n"
         "        return True\n" + code, *args],
        capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(TOOLS)},
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_a_child_hands_back_everything_it_built() -> None:
    # More than a pipe holds at once, while the parent is not reading yet.
    _python("""
ahead = BuildAhead.start(lambda: {"a.md": "ü" * 400_000, "b.json": ""})
time.sleep(0.2)
assert ahead.result() == {"a.md": "ü" * 400_000, "b.json": ""}
ahead.stop()
assert no_child_left()
""")


def test_a_child_that_fails_or_hangs_means_building_in_order() -> None:
    _python("""
assert BuildAhead.start(lambda: 1 / 0).result() is None
assert BuildAhead.start(lambda: os.kill(os.getpid(), 9)).result() is None
build_ahead.PATIENCE = 0.2
assert BuildAhead.start(lambda: time.sleep(60)).result() is None
unwanted = BuildAhead.start(lambda: time.sleep(60))
unwanted.stop()
unwanted.stop()
assert no_child_left()
""")


def test_a_program_with_several_threads_is_never_forked() -> None:
    _python("""
ended = threading.Event()
threading.Thread(target=ended.wait).start()
assert BuildAhead.start(dict) is None
ended.set()
""")


def test_a_save_publishes_what_building_in_order_would(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    code, out, err = _seal_and_submit(root, {"items": [_explanation_item(prefix)]}, "ahead", tmp_path=tmp_path)
    assert code == 0, out + err
    in_order = generate_all(load_repo(root))
    assert in_order
    for name, text in in_order.items():
        assert (root / "generated" / name).read_text(encoding="utf-8") == text, name


def test_the_child_hands_back_what_it_looked_up(mini_repo: Path, tmp_path: Path) -> None:
    """Or ``keep`` would forget it, and every later save would work it out again."""
    root, _sha, prefix = _study_repo(mini_repo)
    code, out, err = _seal_and_submit(root, {"items": [_explanation_item(prefix)]}, "ahead", tmp_path=tmp_path)
    assert code == 0, out + err
    missed = _python("""
from pathlib import Path
from learning_os.derive.projection import generate_all
from learning_os.store.derived.remembered import Remembered
from learning_os.store.loader import load_repo
repo = load_repo(Path(sys.argv[1]))
known = Remembered.knows
def knows(self, key):
    found = known(self, key)
    if not found:
        print(self._name)
    return found
Remembered.knows = knows
generate_all(repo)
""", str(root))
    assert not missed.split()
