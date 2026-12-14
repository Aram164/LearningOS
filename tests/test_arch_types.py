"""Strict coverage cannot silently omit a newly introduced production module."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_new_production_modules_have_strict_coverage():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mypy"]
    assert config["strict"] is True
    assert config["follow_imports"] != "skip", "typed imports must keep their actual types"
    legacy_data = json.loads((ROOT / "tests/architecture/typecheck-legacy.json").read_text())
    legacy = set(legacy_data["modules"])
    legacy_scripts = set(legacy_data["scripts"])
    current = {path.relative_to(ROOT).as_posix()
               for path in (ROOT / "tools/learning_os").rglob("*.py")}
    checked = set(config["files"])
    # Top-level tools/*.py scripts (the hook entrypoint study_hooks.py, like
    # seal_envelope.py) sit outside the learning_os package the walk below
    # covers. The files list may also name such existing scripts so a new
    # production entrypoint is strict-checked instead of silently untyped; a
    # listed path that does not exist still fails the check above.
    tools_scripts = {path.relative_to(ROOT).as_posix()
                     for path in (ROOT / "tools").glob("*.py")}
    assert not checked - current - tools_scripts, (
        f"stale strict modules: {sorted(checked - current - tools_scripts)}")
    assert not current - legacy - checked, f"new modules missing strict coverage: {sorted(current - legacy - checked)}"
    # #120: a new top-level script must join the strict files list. The frozen
    # inventory keeps today's unchecked scripts visible instead of implicit.
    assert not tools_scripts - legacy_scripts - checked, (
        "new scripts missing strict coverage: "
        f"{sorted(tools_scripts - legacy_scripts - checked)}")
    assert not legacy_scripts - tools_scripts, (
        f"stale legacy scripts: {sorted(legacy_scripts - tools_scripts)}")


def test_strict_gate_rejects_incorrect_boundary_alternatives(tmp_path):
    source = tmp_path / "bad_boundary.py"
    source.write_text(
        "from learning_os.app.proposal import TransactionProposal\n"
        "from learning_os.domain.transaction import TransactionResult\n"
        "def boundary() -> TransactionResult:\n"
        "    return {'transaction_id': 'looks-similar'}\n"
        "TransactionProposal('capability', {}, (), touched=lambda: None)\n"
        "TransactionProposal('capability', {}, (), validate_state=lambda repo: [])\n"
        "TransactionProposal('capability', {}, (), publish=lambda seed: None)\n"
        "TransactionProposal('capability', {}, (), rollback_publish=lambda path: None)\n")
    proc = subprocess.run([sys.executable, "-m", "mypy", "--no-incremental", str(source)],
                          cwd=ROOT, text=True, capture_output=True)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "return-value" in proc.stdout, proc.stdout
    assert 'Argument "touched" to "TransactionProposal"' in proc.stdout, proc.stdout
    assert 'Argument "validate_state" to "TransactionProposal"' in proc.stdout, proc.stdout
    assert 'Argument "publish" to "TransactionProposal"' in proc.stdout, proc.stdout
    assert 'Argument "rollback_publish" to "TransactionProposal"' in proc.stdout, proc.stdout


def test_system_gate_runs_maintained_types():
    source = (ROOT / "Makefile").read_text()
    assert "typecheck:\n\t$(PY) -m mypy" in source
    assert "$(MAKE) typecheck" in source.split("system-check:", 1)[1].split("\n#", 1)[0]
