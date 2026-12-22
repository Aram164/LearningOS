#!/usr/bin/python3
"""Phase 0, step 0C: build the three-tier inventory from the two candidate trees.

Standard library only. It imports nothing from either repository and runs no
repository code. It reads source text and Python syntax trees, and it reads the
nine hosted JUnit files to state whether each witness file ran there.

Depth follows the ticket. Tier 1 lists every definition and every textual use of
each campaign-critical symbol. Tier 2 stays at the level of interfaces: where an
interface is defined and which files use it. Tier 3 is a list of exclusions.
A textual use is evidence that a file names a symbol. It is not a call trace.
"""
from __future__ import annotations

import argparse
import ast
import json
import posixpath
import re
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

WITNESS = "tests/test_concept_topics_revise.py"
ATLAS = "src/features/atlas/"
DESK = "src/designs/study-desk/"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True).stdout.strip()


def read_files(root: Path, area: str, relative: str, suffixes: tuple[str, ...]) -> list[tuple[str, list[str]]]:
    files = []
    for path in sorted((root / relative).rglob("*")):
        parts = path.relative_to(root).parts
        if path.suffix not in suffixes or any(p in (".venv", "node_modules", ".git", "plugin", "dist") for p in parts):
            continue
        if area == "tests" and len(parts) != 2:
            continue
        try:
            files.append((path.relative_to(root).as_posix(), path.read_text(encoding="utf-8").split("\n")))
        except (UnicodeDecodeError, OSError):
            continue
    return files


def text_sites(files: list[tuple[str, list[str]]], pattern: str) -> list[str]:
    rx = re.compile(pattern)
    return [f"{rel}:{number}" for rel, lines in files for number, line in enumerate(lines, 1) if rx.search(line)]


def py_definitions(core: Path) -> dict[str, list[dict]]:
    found = defaultdict(list)
    for path in sorted((core / "tools").rglob("*.py")):
        if ".venv" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        rel = path.relative_to(core).as_posix()
        module = path.relative_to(core / "tools").with_suffix("").as_posix().replace("/", ".")
        site = {"file": rel, "module": module}
        names = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append((node.name, node.lineno, "definition"))
            elif isinstance(node, ast.Assign):
                targets = [t for target in node.targets for t in (target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target])]
                names += [(t.id, node.lineno, "definition") for t in targets if isinstance(t, ast.Name)]
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names.append((node.target.id, node.lineno, "definition"))
            elif isinstance(node, ast.ImportFrom):
                names += [(a.asname or a.name, node.lineno, "re-export") for a in node.names]
        for name, line, kind in names:
            found[name].append({**site, "line": line, "kind": kind})
    return found


def py_imports(core: Path) -> dict[str, set[str]]:
    edges = defaultdict(set)
    for path in sorted((core / "tools").rglob("*.py")):
        if ".venv" in path.parts:
            continue
        module = path.relative_to(core / "tools").with_suffix("").as_posix().replace("/", ".")
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        package = module.split(".")[:-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                edges[module].update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    base = ".".join(package[:len(package) - node.level + 1] + ([node.module] if node.module else []))
                edges[module].add(base)
                edges[module].update(f"{base}.{alias.name}" for alias in node.names)
    return edges


def exports(rel: str, lines: list[str]) -> list[str]:
    rx = re.compile(r"^export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|const|let|class|type|interface)\s+(\w+)")
    return [f"{match.group(1)}:{number}" for number, line in enumerate(lines, 1) if (match := rx.match(line))]


def hosted_status(junit_dir: Path) -> dict[str, dict]:
    status = defaultdict(Counter)
    for path in sorted(junit_dir.glob("junit-*.xml")):
        for case in ET.parse(path).getroot().iter("testcase"):
            parts = (case.get("classname") or "").split(".")
            file = "tests/" + parts[1] + ".py" if len(parts) >= 2 else "?"
            status[file]["testcases"] += 1
            if case.find("skipped") is not None:
                status[file]["skipped"] += 1
            elif case.find("failure") is None and case.find("error") is None:
                status[file]["passed"] += 1
    return {file: dict(counts) for file, counts in status.items()}


def ui_file_record(ui_files: dict[str, list[str]], rel: str) -> dict:
    if rel not in ui_files:
        return {"file": rel, "present": False}
    name = Path(rel).stem
    importers = sorted(other for other, lines in ui_files.items()
                       if other != rel and any(re.search(rf"/{re.escape(name)}['\"]", line) for line in lines))
    return {"file": rel, "present": True, "lines": len(ui_files[rel]), "exports": exports(rel, ui_files[rel]),
            "imported_by": importers}


def excerpt(ui_files: dict[str, list[str]], rel: str, first: int, last: int) -> list[str]:
    return [f"{number}: {ui_files[rel][number - 1].strip()[:150]}" for number in range(first, min(last, len(ui_files[rel])) + 1)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "ui", "junit-dir", "manifest", "witness-nodeids", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    core, ui, out = args.core, args.ui, args.out
    out.mkdir(parents=True, exist_ok=True)

    core_prod = read_files(core, "production", "tools", (".py",))
    core_tests = read_files(core, "tests", "tests", (".py",))
    ui_src = read_files(ui, "production", "src", (".ts",))
    ui_tests = read_files(ui, "tests", "tests", (".js", ".mjs", ".ts"))
    ui_files = dict(ui_src + ui_tests)
    definitions = py_definitions(core)
    status = hosted_status(args.junit_dir)
    trees = {
        "core": {"path": str(core), "head": git(core, "rev-parse", "HEAD"),
                 "content": "86124cfe plus the witness commit, which changes one test file. Production code equals 86124cfe.",
                 "files_read": {"production": len(core_prod), "tests": len(core_tests)}},
        "ui": {"path": str(ui), "head": git(ui, "rev-parse", "HEAD"),
               "files_read": {"production": len(ui_src), "tests": len(ui_tests)}},
    }

    def core_symbol(name: str, pattern: str | None = None) -> dict:
        return {"symbol": name, "pattern": pattern or rf"\b{re.escape(name)}\b",
                "definitions": [d for d in definitions.get(name, []) if d["kind"] == "definition"],
                "re_exports": [f"{d['file']}:{d['line']}" for d in definitions.get(name, []) if d["kind"] == "re-export"],
                "production_uses": text_sites(core_prod, pattern or rf"\b{re.escape(name)}\b"),
                "test_uses": text_sites(core_tests, pattern or rf"\b{re.escape(name)}\b")}

    def witnesses(*files: str) -> list[dict]:
        return [{"file": file, "present": (core / file).is_file() or (ui / file).is_file(),
                 "hosted_run_50737472704": status.get(file, "not a Core test file in the Linux shards")}
                for file in files]

    def ui_uses(pattern: str) -> dict:
        return {"pattern": pattern, "src": text_sites(ui_src, pattern), "tests": text_sites(ui_tests, pattern)}

    domain_hint_files = sorted({rel for rel, _ in core_prod if any("domain_hints" in line for line in _)})
    tier_1 = [
        {"id": "T1-1", "rule": "Prerequisite relation vocabulary and which relation rows are active",
         "invariants": ["KN-04 historical relation evidence"],
         "core": [core_symbol("PREREQUISITE_RELATIONS"), core_symbol("PREREQ_TYPES"), core_symbol("is_active")],
         "ui": ui_uses(r"\bisActive\b|\bis_active\b"),
         "ui_files": [ui_file_record(ui_files, ATLAS + "graph.ts"), ui_file_record(ui_files, ATLAS + "relation-editor.ts")],
         "witnesses": witnesses("tests/test_atlas_boards.py", "tests/test_concept_graph.py", WITNESS),
         "observation": "The vocabulary is declared twice: once in the domain layer and once in the projection layer."},
        {"id": "T1-2", "rule": "A concept's ordered topics and which of them is primary",
         "invariants": ["KN-02 multi-topic", "KN-03 primary order"],
         "core": [core_symbol("concept.topics.revise", r"concept\.topics\.revise"),
                  core_symbol("concept_topics_revise"), core_symbol("_plan_concept_topics_revise"), core_symbol("project_topics")],
         "note": "The governed operation is planned and executed in the Atlas handler module. Core holds no named "
                 "primary-topic symbol; the order of the list is the rule. The UI reads the first entry as primary.",
         "ui": ui_uses(r"topics\[0\]|primaryTopic|primary_topic"),
         "ui_files": [ui_file_record(ui_files, ATLAS + "topics.ts")],
         "witnesses": witnesses(WITNESS, "tests/test_source_topics_revise.py", "tests/test_concept_create.py"),
         "new_witness_node_ids": args.witness_nodeids.read_text(encoding="utf-8").split()},
        {"id": "T1-3", "rule": "domain_hints: optional, authored contextual metadata for board membership",
         "invariants": ["ADR-025 domain-board membership", "UI-03 completeness"],
         "core": [{"pattern": r"domain_hints", "production_uses": text_sites(core_prod, r"domain_hints"),
                   "test_uses": text_sites(core_tests, r"domain_hints"), "production_files": domain_hint_files,
                   "production_files_outside_tests": len(domain_hint_files)}],
         "ui": ui_uses(r"domain_hints|domainHints|domain-hints"),
         "ui_files": [ui_file_record(ui_files, ATLAS + "inspector.ts")],
         "witnesses": witnesses("tests/test_format_fixtures.py", WITNESS),
         "note": "The plan counts 6 Core and 2 UI sites. The lists here are every textual use, tests included."},
        {"id": "T1-4", "rule": "Which domain boards a concept belongs to, and its group on the global board",
         "invariants": ["ADR-025 domain-board membership"],
         "core": [core_symbol("_concept_domains"), core_symbol("_global_layout_domain")],
         "ui": ui_uses(r"_concept_domains|conceptDomains|globalLayoutDomain|global_layout_domain"),
         "witnesses": witnesses("tests/test_atlas_boards.py", WITNESS),
         "note": "The new witness asserts on the baseline that a topic revision leaves both unchanged for every concept."},
        {"id": "T1-5", "rule": "Curriculum membership of a concept and its reverse indexes",
         "invariants": ["CUR-01 evidence only", "CUR-02 reverse indexes"],
         "core": [core_symbol("module_concept_edges"),
                  {"pattern": r"def \w*(reverse|by_concept|concept_to_module|concept_modules)\w*",
                   "production_uses": text_sites(core_prod, r"def \w*(reverse|by_concept|concept_to_module|concept_modules)\w*"),
                   "test_uses": []}],
         "ui": ui_uses(r"module_concept_edges"),
         "ui_files": [ui_file_record(ui_files, ATLAS + "domains.ts")],
         "witnesses": witnesses("tests/test_module_concept_atlas.py", WITNESS)},
        {"id": "T1-6", "rule": "UI Notes and Shelves indexes over domains and notes",
         "invariants": ["NOTE-01 cross-course fragments distinct", "MAT-01 independent placements"],
         "core": [], "ui": ui_uses(r"domainIndex|buildDeskDomainIndex"),
         "ui_files": [ui_file_record(ui_files, ATLAS + "domains.ts"), ui_file_record(ui_files, DESK + "atlas-notes.ts"),
                      ui_file_record(ui_files, ATLAS + "notes-organization.ts")],
         "witnesses": witnesses("tests/dashboard/study-desk-notes-view.js", "tests/dashboard/study-desk-materials.js")},
        {"id": "T1-7", "rule": "UI concept populations: the live population for browsing and the graph population with history",
         "invariants": ["UI-03 completeness"],
         "core": [], "ui": ui_uses(r"liveConcepts|graphConcepts|unassigned|isRetired|retired"),
         "ui_files": [ui_file_record(ui_files, ATLAS + "graph.ts"), ui_file_record(ui_files, ATLAS + "topics.ts"),
                      ui_file_record(ui_files, DESK + "atlas.ts"), ui_file_record(ui_files, ATLAS + "relation-editor.ts")],
         "known_defect_sites_at_this_revision": {
             "src/features/atlas/topics.ts:108": excerpt(ui_files, ATLAS + "topics.ts", 106, 110),
             "src/designs/study-desk/atlas.ts:388-394": excerpt(ui_files, DESK + "atlas.ts", 388, 394),
             "src/designs/study-desk/atlas.ts:602-630": excerpt(ui_files, DESK + "atlas.ts", 602, 630),
             "src/features/atlas/relation-editor.ts:275-280": excerpt(ui_files, ATLAS + "relation-editor.ts", 275, 280)},
         "witnesses": witnesses("tests/dashboard/atlas-browser.js", "tests/dashboard/study-desk-atlas-completeness.js")},
    ]
    board_files = sorted(rel for rel, _ in core_prod if re.search(r"board|settle", Path(rel).name))
    ui_board_files = sorted(rel for rel, _ in ui_src if re.search(r"board", Path(rel).name))
    tier_2 = [
        {"id": "T2-1", "interface": "source_to_modules", "core": [core_symbol("source_to_modules")],
         "note": "Not a function. It is a reverse index that projection/indexes.py builds while projecting and that "
                 "projection/grouping.py reads.",
         "witnesses": witnesses("tests/test_source_discovery.py", "tests/test_atlas_boards.py")},
        {"id": "T2-2", "interface": "build_atlas_boards, and the orchestration that calls it more than once",
         "core": [core_symbol("build_atlas_boards")], "ui_files": [ui_file_record(ui_files, rel) for rel in ui_board_files],
         "witnesses": witnesses("tests/test_atlas_boards.py", "tests/test_atlas_authoring.py")},
        {"id": "T2-3", "interface": "Board merge and controller", "core_files_by_name": board_files,
         "ui_files_by_name": ui_board_files, "witnesses": witnesses("tests/test_atlas_boards.py")},
        {"id": "T2-4", "interface": "Practice digests and verification state",
         "core": [{"pattern": r"practice_digest|practice-index|practice_index",
                   "production_uses": text_sites(core_prod, r"practice_digest|practice-index|practice_index"),
                   "test_uses": text_sites(core_tests, r"practice_digest|practice-index|practice_index")}],
         "ui": ui_uses(r"practiceDigest|practice-index"), "invariants": ["PR-01 changed answer invalidates verification"],
         "witnesses": witnesses("tests/test_practice_verification.py", WITNESS)},
        {"id": "T2-5", "interface": "The governed operations concept.create and concept.topics.revise",
         "core": [core_symbol("concept.create", r"concept\.create"), core_symbol("concept.topics.revise", r"concept\.topics\.revise")],
         "invariants": ["KN-01 identity", "TX-01 stale writes refuse", "TX-02 replay idempotent"],
         "witnesses": witnesses("tests/test_concept_create.py", WITNESS, "tests/test_gateway_v2.py")},
    ]
    tier_3 = [
        {"subsystem": "chat providers", "reason": "not touched by the campaign", "catalog_reference": "tools/learning_os/ai/ (provider adapters)"},
        {"subsystem": "retrieval and mutation operations unrelated to concepts, topics, relations and boards",
         "reason": "not touched by the campaign", "catalog_reference": "tests/architecture/surface.json lists every CLI operation and request schema"},
        {"subsystem": "LearnKit scheduling", "reason": "not touched by the campaign", "catalog_reference": "tests/architecture/surface.json"},
        {"subsystem": "quarantine and the Master's planning", "reason": "not touched by the campaign", "catalog_reference": "tests/architecture/surface.json"},
    ]
    surface = json.loads((core / "tests/architecture/surface.json").read_text(encoding="utf-8"))
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    (out / "semantic-authorities.json").write_text(json.dumps({
        "schema": "architecture-consolidation/semantic-authorities/1",
        "method": "Definitions come from the Python syntax tree of tools/. Every other site is a line of text that names the "
                  "symbol. UI exports come from a regular expression over `export` declarations. Hosted status is per test "
                  "file, from the nine Linux JUnit files of run 50737472704 at 86124cfe. The new witness cases ran on this "
                  "machine only.",
        "trees": trees, "tier_1_campaign_critical": tier_1, "tier_2_adjacent": tier_2, "tier_3_unaffected": tier_3,
        "catalog": {"tests/architecture/surface.json": {key: (len(value) if isinstance(value, (list, dict)) else value)
                                            for key, value in surface.items()}},
    }, indent=1) + "\n", encoding="utf-8")

    keys = list(manifest)
    (out / "manifest-field-consumers.json").write_text(json.dumps({
        "schema": "architecture-consolidation/manifest-field-consumers/1",
        "method": "For each top-level key of the baseline manifest, the files whose text contains the key. This is a "
                  "census of files that name a field, at interface level. It does not say how a file uses the field.",
        "manifest_source": str(args.manifest), "top_level_key_count": len(keys),
        "fields": {key: {"core_production_files": sorted({rel for rel, _ in core_prod if re.search(rf"\b{re.escape(key)}\b", "\n".join(_))}),
                         "core_test_files": sorted({rel for rel, _ in core_tests if key in "\n".join(_)}),
                         "ui_src_files": sorted({rel for rel, _ in ui_src if key in "\n".join(_)}),
                         "ui_test_files": sorted({rel for rel, _ in ui_tests if key in "\n".join(_)})}
                   for key in keys},
    }, indent=1) + "\n", encoding="utf-8")

    imports = py_imports(core)
    critical = sorted({d["module"] for group in tier_1 + tier_2 for item in group.get("core", [])
                       for d in item.get("definitions", []) if "learning_os" in d["module"]})
    exists = set(imports)
    resolve = lambda target: next((m for m in (target, *target.rsplit(".", 1)[:1]) if m in exists), None)
    graph = {module: sorted({m for target in imports.get(module, ()) if (m := resolve(target)) and m != module})
             for module in exists}
    ui_graph = {rel: sorted({posixpath.normpath(posixpath.join(posixpath.dirname(rel), m.group(1))) + ".ts" for line in lines
                             if (m := re.search(r"from\s+['\"](\.{1,2}/[^'\"]+)['\"]", line))})
                for rel, lines in ui_src}
    critical_ui = [ATLAS + name for name in ("domains.ts", "atlas-notes.ts", "notes-organization.ts", "graph.ts",
                                             "topics.ts", "relation-editor.ts", "inspector.ts")] + [DESK + "atlas.ts"]
    (out / "dependency-graph.json").write_text(json.dumps({
        "schema": "architecture-consolidation/dependency-graph/1",
        "method": "Static imports only, read from Python syntax trees (Core) and from relative import statements (UI). "
                  "Not a call trace. One hop around each campaign-critical module is listed.",
        "core": {"modules_with_imports": len(graph), "import_edges": sum(len(v) for v in graph.values()),
                 "critical_modules": {module: {"imports": graph.get(module, []),
                                               "imported_by": sorted(m for m, targets in graph.items() if module in targets)}
                                      for module in critical},
                 "edges_between_critical_modules": sorted(f"{a} -> {b}" for a in critical for b in graph.get(a, []) if b in critical)},
        "ui": {"critical_files": {rel: {"present": rel in ui_graph, "imports": ui_graph.get(rel, []),
                                        "imported_by": sorted(o for o, targets in ui_graph.items() if rel in targets)}
                                   for rel in critical_ui}},
    }, indent=1) + "\n", encoding="utf-8")

    (out / "ui-application-surface.txt").write_text(
        "UI application surface\n"
        "======================\n"
        "NOT EMITTED by scripts/emit-app-surface.mjs. That script needs the typescript package, and the candidate\n"
        "UI worktree has no installed packages. Phase 0 installs nothing. The committed source the script reads is\n"
        "src/app/surface.ts. Its exported names, read with a regular expression at " + trees["ui"]["head"][:12] + ":\n\n"
        + "\n".join("  " + item for item in exports("src/app/surface.ts", ui_files.get("src/app/surface.ts", [])))
        + "\n\nFiles that import it: " + ", ".join(sorted(rel for rel, lines in ui_src
                                                          if rel != "src/app/surface.ts" and re.search(r"/surface['\"]", "\n".join(lines)))) + "\n",
        encoding="utf-8")
    print(json.dumps({"tier_1_groups": len(tier_1), "tier_2_groups": len(tier_2), "tier_3_exclusions": len(tier_3),
                      "manifest_top_level_keys": len(keys), "surface_keys": {k: surface[k] for k in list(surface)[:6]},
                      "critical_core_modules": critical, "core_modules": len(graph),
                      "domain_hint_files": domain_hint_files, "board_files": board_files, "ui_board_files": ui_board_files},
                     indent=1)[:2600])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
