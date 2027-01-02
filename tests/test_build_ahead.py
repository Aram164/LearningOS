"""The overview must be equivalent to full regeneration without forking."""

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
        [sys.executable, "-B", "-c", "import sys\n" + code, *args],
        capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(TOOLS)},
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_commit_does_not_fork() -> None:
    import ast
    tree = ast.parse((TOOLS / "learning_os/app/commit.py").read_text())
    assert not any(isinstance(n, ast.Attribute) and n.attr == "fork" for n in ast.walk(tree))


def test_a_save_publishes_what_building_in_order_would(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    code, out, err = _seal_and_submit(root, {"items": [_explanation_item(prefix)]}, "ahead", tmp_path=tmp_path)
    assert code == 0, out + err
    in_order = generate_all(load_repo(root))
    assert in_order
    for name, text in in_order.items():
        assert (root / "generated" / name).read_text(encoding="utf-8") == text, name


def test_commit_keeps_projection_lookups(mini_repo: Path, tmp_path: Path) -> None:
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
