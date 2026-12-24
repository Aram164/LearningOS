"""The fact ownership table agrees with operations, receipts, and open changes."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import system_map as sm
import yaml

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"


def _put(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _facts_fixture(tmp_path: Path) -> Path:
    """A minimal mapped repository whose fact table agrees with its one operation."""

    def put(relative, text):
        _put(tmp_path, relative, text)

    put("pyproject.toml", '''[[tool.importlinter.contracts]]
name = "layers"
type = "layers"
containers = ["learning_os"]
layers = ["app", "domain"]
''')
    put("tools/learning_os/app/main.py", "from learning_os.domain import rules\ndef run(): pass\n")
    put("tools/learning_os/domain/rules.py", "def evaluate(): pass\n")
    put("tests/test_rule.py", "def test_rule(): pass\n")
    put("system/adr/ADR-001-demo.md", "# decision\n")
    for identifier, path, symbol in (("app", "app/main.py", "run"),
                                      ("domain", "domain/rules.py", "evaluate")):
        put(f"system/developer/components/{identifier}.md", f'''# {identifier}

## Purpose
Own {identifier}.
## Owned paths
- `tools/learning_os/{path}`
## Entry points
- `tools/learning_os/{path}::{symbol}`
## Depends on and used by
<!-- system-map:begin name=edges -->
<!-- system-map:end -->
## Invariants
- Preserve the owning boundary. Pinning: `tests/test_rule.py::test_rule`.
## Pinning tests
- `tests/test_rule.py::test_rule`
## Binding ADRs
- `system/adr/ADR-001-demo.md`
''')
    for name, block in (("CODEMAP", "index"), ("C4", "components")):
        put(f"system/developer/{name}.md", f"# {name}\n<!-- system-map:begin name={block} -->\n<!-- system-map:end -->\n")
    put("system/developer/FLOWS.md", "<!-- system-map:symbol tools/learning_os/app/main.py::run -->\n")
    put("system/developer/facts.yaml", """facts:
- fact: widget
  says: one widget and its value
  owner: knowledge/widgets.yaml
  doors: [widget.change]
  follows: [widget views]
wide: {}
borrows: {}
drags:
- {when: system/contracts/capabilities.yaml, also: [system/schema/capabilities/*, tests/scenarios/recorded/**], run: tools/generate_capability_schemas.py, prove: [tests/test_scenarios_effects.py]}
""")
    put("system/contracts/capabilities.yaml", """commands:
  widget.change:
    handler: widget_change
    writes:
    - knowledge/widgets.yaml
""")
    put("operations/transactions/transaction-0001.yaml", """capability: widget.change
writes:
- path: knowledge/widgets.yaml
""")
    assert sm.check(tmp_path, write=True) == []
    return tmp_path


def test_live_fact_table_agrees_with_operations_and_receipts():
    assert sm.facts_check(ROOT) == []
    summary = sm.facts_summary(ROOT)
    assert summary is not None
    assert "22 kinds of fact" in summary
    assert "0 differences" in summary
    assert "8 permissions wider than their job" in summary


def test_planted_faults_are_each_named_and_stop_the_check(tmp_path):
    root = _facts_fixture(tmp_path)

    # 1. An operation writes a stored file no row names.
    caps = yaml.safe_load((root / "system/contracts/capabilities.yaml").read_text(encoding="utf-8"))
    caps["commands"]["rogue.write"] = {"handler": "rogue", "writes": ["knowledge/orphan.yaml"]}
    (root / "system/contracts/capabilities.yaml").write_text(yaml.safe_dump(caps), encoding="utf-8")
    errors = sm.facts_check(root)
    assert any("nobody owns knowledge/orphan.yaml, written by rogue.write" in error for error in errors)
    proc = subprocess.run(
        [sys.executable, "-B", str(TOOLS / "system_map.py"), "--root", str(root)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 1
    assert "nobody owns knowledge/orphan.yaml, written by rogue.write" in proc.stdout

    # 2. A row names an operation that is gone.
    del caps["commands"]["widget.change"]
    (root / "system/contracts/capabilities.yaml").write_text(yaml.safe_dump(caps), encoding="utf-8")
    errors = sm.facts_check(root)
    assert any("widget: widget.change is named but may not write knowledge/widgets.yaml" in error for error in errors)

    # 3. Two rows claim the same file.
    caps["commands"]["widget.change"] = {"handler": "widget_change", "writes": ["knowledge/widgets.yaml"]}
    (root / "system/contracts/capabilities.yaml").write_text(yaml.safe_dump(caps), encoding="utf-8")
    facts = yaml.safe_load((root / "system/developer/facts.yaml").read_text(encoding="utf-8"))
    facts["facts"].append({"fact": "other-widget", "says": "another", "owner": "knowledge/widgets.yaml",
                           "doors": ["widget.change"], "follows": ["other views"]})
    (root / "system/developer/facts.yaml").write_text(yaml.safe_dump(facts), encoding="utf-8")
    errors = sm.facts_check(root)
    assert any("two kinds of fact claim knowledge/widgets.yaml" in error for error in errors)

    # Undo the duplicate, then let a receipt show a write its operation is not allowed.
    facts["facts"].pop()
    (root / "system/developer/facts.yaml").write_text(yaml.safe_dump(facts), encoding="utf-8")
    (root / "operations/transactions/transaction-0002.yaml").write_text(
        "capability: widget.change\nwrites:\n- path: knowledge/elsewhere.yaml\n", encoding="utf-8",
    )
    errors = sm.facts_check(root)
    assert any(
        "receipts: widget.change wrote knowledge/elsewhere.yaml, and its list does not allow it" in error
        for error in errors
    )


def test_fact_lookup_finds_the_same_row_by_name_and_file_path():
    by_name = sm.facts_tell(ROOT, "topic")
    by_path = sm.facts_tell(ROOT, "knowledge/concepts.yaml")
    assert by_name == by_path
    assert by_name.startswith("topic · name, other names, meaning, areas\n")
    proc = subprocess.run(
        [sys.executable, "-B", str(TOOLS / "system_map.py"), "--root", str(ROOT), "--fact", "topic"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == by_name


def test_open_capability_change_reminds_of_the_schema_and_recordings(tmp_path):
    facts = ROOT / "system/developer/facts.yaml"
    _put(tmp_path, "system/developer/facts.yaml", facts.read_text(encoding="utf-8"))
    _put(tmp_path, "system/contracts/capabilities.yaml", "contract: demo\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-qm", "base"],
        cwd=tmp_path, check=True,
    )
    _put(tmp_path, "system/contracts/capabilities.yaml", "contract: demo\n# changed\n")
    proc = subprocess.run(
        [sys.executable, "-B", str(TOOLS / "system_map.py"), "--root", str(tmp_path), "--after", "HEAD"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "system/contracts/capabilities.yaml" in proc.stdout
    assert "usually also, not touched yet: system/schema/capabilities/*, tests/scenarios/recorded/**" in proc.stdout
    assert "make it with: tools/generate_capability_schemas.py" in proc.stdout
    assert "prove it with: tests/test_capability_catalog.py tests/test_scenarios_effects.py" in proc.stdout
