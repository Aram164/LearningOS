"""A1 layers point down (PLAN D17): the import-linter contracts hold."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"

FIX = "Move the import below the importer's layer, or split the module (PLAN D17)."


def _missing_declared_helpers(modules, tools_root: Path) -> list[str]:
    """Declared protected modules with no source file: a guard on them proves nothing."""
    return [module for module in modules
            if not (tools_root / (module.replace(".", "/") + ".py")).is_file()]


def test_declared_mechanical_helpers_exist():
    import arch_audit_hook
    owners = yaml.safe_load((ROOT / "tests/architecture/operational-owners.yaml").read_text())
    declared = [row["module"] for row in owners["io_helpers"]] + list(arch_audit_hook.MECHANICAL_HELPERS)
    assert _missing_declared_helpers(declared, ROOT / "tools") == []


def test_missing_declared_helper_is_detected():
    tools = ROOT / "tools"
    assert _missing_declared_helpers(["learning_os.store.transactions"], tools) == []
    assert _missing_declared_helpers(["learning_os.store.durable_fs"], tools) == ["learning_os.store.durable_fs"]


def _impure_derivation(source: str) -> list[str]:
    pure = {"collections", "dataclasses", "datetime", "enum", "functools", "hashlib",
            "json", "math", "re", "statistics", "string", "typing", "unicodedata", "__future__"}
    problems = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                       else [node.module or ""])
            for module in modules:
                if module.split(".")[0] not in pure and not module.startswith("learning_os.domain"):
                    problems.append(module)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in {"open", "eval", "exec", "__import__"}:
                problems.append(node.func.id)
    return problems


def test_migrated_material_derivation_has_no_observation_access():
    for relative in ("tools/learning_os/derive/material_context.py", "tools/learning_os/domain/verbatim.py"):
        path = ROOT / relative
        if path.exists():
            assert not _impure_derivation(path.read_text()), relative


def test_impure_derivation_negative_controls():
    for source in ("import os", "from pathlib import Path", "import subprocess",
                   "import socket", "open('material.pdf')", "__import__('os')"):
        assert _impure_derivation(source), source


EXPERIMENTAL_MARKERS = (
    "live_build",
    "treatment_patch",
    "los-live-resume-37lmUcOK",
    "los-eval-readiness-2026-12-27",
    "2026-12-28-intelligence-experiments",
)
PROTOTYPE_GENERATED_PATHS = (
    "tools/learning_os/derive/intellectual.py",
    "tools/build_links.py",
    "tools/resident.py",
)


def _function_rewrites_owned_sources(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    calls = [child for child in ast.walk(node) if isinstance(child, ast.Call)]
    attrs = [call.func.attr for call in calls if isinstance(call.func, ast.Attribute)]
    has_write = any(attr in ("write_text", "write_bytes") for attr in attrs)
    has_transform = any(attr in ("replace", "sub") for attr in attrs)
    if not (has_write and has_transform):
        return False
    literals = [child.value for child in ast.walk(node)
                if isinstance(child, ast.Constant) and isinstance(child.value, str)]
    return any(any(marker in text for marker in
                   ("tools/learning_os", "system/schema", "system/contracts", "handlers/"))
               for text in literals)


def _patch_machinery_findings(root: Path) -> list[str]:
    """II-2E guard: no experimental build/patch rewriting or injected markers."""
    findings: list[str] = []
    scanned = list((root / "tools").rglob("*.py"))
    scanned += list((root / "system/schema").rglob("*.json"))
    scanned += list((root / "system/contracts").rglob("*.yaml"))
    for path in scanned:
        if "__pycache__" in path.parts or not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        for marker in EXPERIMENTAL_MARKERS:
            if marker in text or marker in relative:
                findings.append(f"{relative}: experimental marker {marker!r}")
        if path.suffix == ".py":
            try:
                tree = ast.parse(text)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if _function_rewrites_owned_sources(node):
                        findings.append(
                            f"{relative}:{node.lineno}: rewrites owned source/schema files at build/run time"
                        )
    for relative in PROTOTYPE_GENERATED_PATHS:
        if (root / relative).exists():
            findings.append(f"{relative}: prototype-generated module exists in owned tree")
    return findings


def test_experimental_patch_machinery_is_absent():
    assert _patch_machinery_findings(ROOT) == []


def test_patch_machinery_guard_detects_source_rewriting_fixture(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    fixture = tools / "fake_live_build.py"
    fixture.write_text(
        "from pathlib import Path\n"
        "def build(root):\n"
        "    target = root / 'tools/learning_os/app/handlers/materials.py'\n"
        "    target.write_text(target.read_text().replace('old', 'new'))\n",
        encoding="utf-8",
    )
    findings = _patch_machinery_findings(tmp_path)
    assert any("experimental marker" in item for item in findings)
    assert any("rewrites owned source/schema files" in item for item in findings)
    (tmp_path / "tools/resident.py").write_text("", encoding="utf-8")
    assert any("prototype-generated module" in item for item in _patch_machinery_findings(tmp_path))


def test_study_save_delegation_remains_suspended():
    import datetime as dt

    from learning_os.store.contracts.study_delegation import parse_study_delegation

    raw = (ROOT / "system/contracts/delegations/study-agent.yaml").read_bytes()
    status = parse_study_delegation(raw, dt.date(2026, 12, 27))
    assert status.state == "suspended"
    assert status.active is False
    assert status.reason == "its status is suspended"


def test_layer_contracts_hold():
    lint_imports = Path(sys.executable).parent / "lint-imports"
    # --no-cache: the graph cache would otherwise land in the tree as
    # .import_linter_cache/, which the tree contract forbids. The check
    # result is identical; only the speed differs.
    proc = subprocess.run(
        [str(lint_imports), "--no-cache"],
        cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, (
        f"A1: import-linter contracts broken "
        f"(baseline: {PYPROJECT.relative_to(ROOT).as_posix()}) — {FIX}\n"
        f"{proc.stdout}\n{proc.stderr}")
