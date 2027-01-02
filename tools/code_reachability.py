#!/usr/bin/env python3
"""Verify static reachability and dependency direction for Core tool modules.

This is a code-only architecture gate.  It parses imports without importing
LearningOS, loading canonical records, reading materials, or executing module
top-level code.  "Reachable" therefore means only "connected to a declared
Python entrypoint by syntax-visible imports or generated CLI handler edges"; it is not a runtime coverage or
lazy-import claim.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

TOOLS_ROOT = Path(__file__).resolve().parent

# Every supported top-level Python command is named here.  A new tools/*.py is
# deliberately a gate failure until its lifecycle is classified in this list
# and in tools/README.md.
ENTRYPOINTS = (
    "affected_tests.py",
    "agent_run.py",
    "assemble_lecture_study_maps.py",
    "build_materials_index.py",
    "build_material_search_index.py",
    "build_material_semantic_index.py",
    "build_materials_tree.py",
    "capture_world.py",
    "check_shard_completeness.py",
    "code_reachability.py",
    "codex_obsidian.py",
    "obsidian_chat_plugin.py",
    "compare_states.py",
    "compare_world.py",
    "contract_bundle.py",
    "diagnostics_prune.py",
    "doc_blocks.py",
    "evaluate_operator_questions.py",
    "export_learnkit.py",
    "generate.py",
    "generate_capability_schemas.py",
    "ingest_transcript.py",
    "legacy_exit_review.py",
    "library_reconciliation.py",
    "link_coverage.py",
    "los.py",
    "manifest_contract.py",
    "migrations/curriculum_v2.py",
    "migrations/private_progress_v76.py",
    "migrations/route_identity_v13.py",
    "material_outline.py",
    "material_text.py",
    "refresh_materials.py",
    "material_toc.py",
    "material_summarize.py",
    "materials_manifest.py",
    "move_map.py",
    "normalise_material_uris.py",
    "plan_write_audit.py",
    "receipt_drift.py",
    "refresh_amls_fixture.py",
    "release_pair_receipt.py",
    "research_confined_server.py",
    "research_tool_server.py",
    "retrieval_benchmark.py",
    "schema_contract.py",
    "seal_envelope.py",
    "stress_check.py",
    "study_hooks.py",
    "study_launch.py",
    "tree_contract.py",
    "system_map.py",
    "validate.py",
    "verify_plan_receipt.py",
    "warning_baseline.py",
)

# These are the code trees whose module reachability this gate owns.  Tests are
# consumers and are intentionally not roots: production code used only by a
# test remains visible as unreachable production code.
PACKAGE_ROOTS: Mapping[str, str] = {
    "learning_os": "learning_os",
    "materials_index": "materials_index",
    "migrations": "migrations",
}

# Completed migrations stay executable as historical evidence, but are not
# standing runtime dependencies.  The two kept migrations
# (curriculum_v2, route_identity_v13) are declared entrypoints above: they
# are executed directly by the operator, and their import keeps
# migration_lifecycle.py reachable.  Nothing else production-retained is
# unreachable, so this allowlist is empty; a new entry needs the same
# lifecycle-bound justification the retired programs once had.
UNREACHABLE_ALLOWLIST: Mapping[str, str] = {}


@dataclass(frozen=True)
class ReachabilityReport:
    scanned_modules: int
    reachable_modules: tuple[str, ...]
    allowed_unreachable: tuple[str, ...]
    unreachable_modules: tuple[str, ...]
    stale_allowlist: tuple[str, ...]
    unclassified_entrypoints: tuple[str, ...]
    configuration_errors: tuple[str, ...]
    syntax_errors: tuple[str, ...]
    dependency_cycles: tuple[tuple[str, ...], ...]
    package_entrypoint_imports: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not (
            self.unreachable_modules
            or self.stale_allowlist
            or self.unclassified_entrypoints
            or self.configuration_errors
            or self.syntax_errors
            or self.dependency_cycles
            or self.package_entrypoint_imports
        )

    def as_dict(self) -> dict:
        return {"ok": self.ok, **asdict(self)}


def _module_name(package: str, package_dir: Path, path: Path) -> str:
    relative = path.relative_to(package_dir)
    parts = list(relative.parts)
    if parts[-1] == "__init__.py":
        parts.pop()
    else:
        parts[-1] = path.stem
    return ".".join((package, *parts))


def _from_base(module: str, path: Path, node: ast.ImportFrom) -> str | None:
    if not node.level:
        return node.module
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    parts = package.split(".") if package else []
    keep = len(parts) - node.level + 1
    if keep < 0:
        return None
    base = parts[:keep]
    if node.module:
        base.extend(node.module.split("."))
    return ".".join(base)


def _existing_with_parents(name: str | None, modules: Mapping[str, Path]) -> set[str]:
    if not name:
        return set()
    parts = name.split(".")
    return {
        candidate
        for end in range(1, len(parts) + 1)
        if (candidate := ".".join(parts[:end])) in modules
    }


def _imports(module: str, path: Path, tree: ast.AST, modules: Mapping[str, Path]) -> set[str]:
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.update(_existing_with_parents(alias.name, modules))
        elif isinstance(node, ast.ImportFrom):
            base = _from_base(module, path, node)
            targets.update(_existing_with_parents(base, modules))
            for alias in node.names:
                if alias.name != "*":
                    targets.update(_existing_with_parents(f"{base}.{alias.name}", modules))
    return targets


def _direct_imports(
    module: str,
    path: Path,
    tree: ast.AST,
    modules: Mapping[str, Path],
) -> set[str]:
    """Resolve the most specific owned module for cycle/layer analysis.

    Reachability intentionally includes package parents. Treating those
    bookkeeping parents as real dependency edges would manufacture a cycle
    between every eager ``__init__`` and each child it exports.
    """
    targets: set[str] = set()

    def deepest(name: str | None) -> str | None:
        candidates = _existing_with_parents(name, modules)
        return max(candidates, key=lambda value: value.count("."), default=None)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if target := deepest(alias.name):
                    targets.add(target)
        elif isinstance(node, ast.ImportFrom):
            base = _from_base(module, path, node)
            base_target = deepest(base)
            resolved_alias = False
            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = f"{base}.{alias.name}" if base else alias.name
                if candidate in modules:
                    targets.add(candidate)
                    resolved_alias = True
            if base_target is not None and not resolved_alias:
                targets.add(base_target)
    return targets


def _dependency_cycles(graph: Mapping[str, set[str]]) -> tuple[tuple[str, ...], ...]:
    """Return strongly connected dependency components with more than one node."""
    next_index = 0
    indexes: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[tuple[str, ...]] = []

    def visit(module: str) -> None:
        nonlocal next_index
        indexes[module] = next_index
        lowlinks[module] = next_index
        next_index += 1
        stack.append(module)
        on_stack.add(module)

        for dependency in sorted(graph.get(module, set())):
            if dependency not in indexes:
                visit(dependency)
                lowlinks[module] = min(lowlinks[module], lowlinks[dependency])
            elif dependency in on_stack:
                lowlinks[module] = min(lowlinks[module], indexes[dependency])

        if lowlinks[module] != indexes[module]:
            return
        component: list[str] = []
        while stack:
            dependency = stack.pop()
            on_stack.remove(dependency)
            component.append(dependency)
            if dependency == module:
                break
        if len(component) > 1:
            components.append(tuple(sorted(component)))

    for module in sorted(graph):
        if module not in indexes:
            visit(module)
    return tuple(sorted(components))


def analyse(
    tools_root: Path = TOOLS_ROOT,
    *,
    entrypoints: Sequence[str] = ENTRYPOINTS,
    package_roots: Mapping[str, str] = PACKAGE_ROOTS,
    allowlist: Mapping[str, str] = UNREACHABLE_ALLOWLIST,
) -> ReachabilityReport:
    """Build the static import graph and classify every owned Python module."""
    tools_root = tools_root.resolve()
    modules: dict[str, Path] = {}
    configuration_errors: list[str] = []

    declared_entrypoints = set(entrypoints)
    actual_entrypoints = {path.name for path in tools_root.glob("*.py")}
    unclassified = sorted(actual_entrypoints - declared_entrypoints)

    root_modules: list[str] = []
    for relative in entrypoints:
        path = tools_root / relative
        if not path.is_file():
            configuration_errors.append(f"declared entrypoint is missing: {relative}")
            continue
        module = ".".join(Path(relative).with_suffix("").parts)
        modules[module] = path
        root_modules.append(module)

    for package, relative in package_roots.items():
        package_dir = tools_root / relative
        if not package_dir.is_dir():
            configuration_errors.append(f"declared package root is missing: {relative}")
            continue
        package_paths: list[Path] = []
        if not package_dir.is_symlink():
            for dirpath, dirnames, filenames in os.walk(package_dir, followlinks=False):
                current = Path(dirpath)
                dirnames[:] = sorted(name for name in dirnames if not (current / name).is_symlink())
                for name in sorted(filenames):
                    candidate = current / name
                    if not candidate.is_symlink() and candidate.is_file() and candidate.suffix == ".py":
                        package_paths.append(candidate)
        for path in sorted(package_paths):
            module = _module_name(package, package_dir, path)
            prior = modules.get(module)
            if prior is not None and prior != path:
                configuration_errors.append(
                    f"module {module} is declared by both {prior} and {path}"
                )
            modules[module] = path

    graph: dict[str, set[str]] = {}
    direct_graph: dict[str, set[str]] = {}
    syntax_errors: list[str] = []
    for module, path in sorted(modules.items()):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as exc:
            syntax_errors.append(f"{path.relative_to(tools_root)}: {exc}")
            graph[module] = set()
            direct_graph[module] = set()
            continue
        graph[module] = _imports(module, path, tree, modules)
        direct_graph[module] = _direct_imports(module, path, tree, modules)

    # Generated handler imports are edges from the parser, never extra roots.
    # Thus metadata cannot make a module reachable when the parser is not.
    parser_module = "learning_os.adapters.cli_parser"
    requests_dir = tools_root.parent / "system/schema/requests"
    if parser_module in modules and requests_dir.is_dir():
        parser_tree = ast.parse(modules[parser_module].read_text(encoding="utf-8"))
        orders = [node for node in parser_tree.body if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == "_SUBCOMMAND_ORDER"
                          for target in node.targets)]
        try:
            order = set(ast.literal_eval(orders[0].value))
        except (IndexError, ValueError, TypeError):
            order = set()
            configuration_errors.append("generated CLI parser has no literal subcommand order")
        seen = set()
        for schema_path in sorted(requests_dir.glob("*.schema.json")):
            try:
                data = json.loads(schema_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("request document is not an object")
                cmd = data.get("x-los-cli-command")
                if cmd is None:
                    continue
                name = cmd["name"]
                if name not in order or name in seen:
                    raise ValueError(f"unknown or duplicate CLI binding: {name}")
                seen.add(name)
                handler = cmd["handler"]
                if handler.startswith("learning_os.adapters.cli.invoke:"):
                    handler = "learning_os.adapters.cli.invoke"
                module_name, _, function = handler.rpartition(".")
                if module_name not in modules:
                    raise ValueError(f"handler module is not owned: {module_name}")
                tree = ast.parse(modules[module_name].read_text(encoding="utf-8"))
                if not any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                           and node.name == function for node in tree.body):
                    raise ValueError(f"handler function does not exist: {handler}")
            except (OSError, ValueError, TypeError, KeyError, AttributeError, SyntaxError) as exc:
                configuration_errors.append(f"{schema_path.name}: {exc}")
                continue
            graph[parser_module].update(_existing_with_parents(module_name, modules))
            direct_graph[parser_module].add(module_name)
        if seen != order:
            configuration_errors.append(f"missing generated CLI bindings: {sorted(order - seen)}")
    # Converted CLI operations resolve their owning handler module through the
    # literal operation map in handlers/__init__.py instead of importing every
    # handler eagerly.  Its edges are still owned by the handler package, so a
    # disconnected package (or an unknown module in the map) fails closed.
    handlers_module = "learning_os.app.handlers"
    handlers_path = modules.get(handlers_module)
    if handlers_path is not None and handlers_path.name == "__init__.py":
        try:
            handlers_tree = ast.parse(handlers_path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError) as exc:
            configuration_errors.append(f"{handlers_path.name}: {exc}")
        else:
            mapping: dict[str, str] | None = None
            modules_literal: tuple[str, ...] | None = None
            for node in handlers_tree.body:
                if isinstance(node, ast.Assign):
                    names = {
                        target.id for target in node.targets if isinstance(target, ast.Name)
                    }
                    value_node = node.value
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    names = {node.target.id}
                    value_node = node.value
                else:
                    continue
                if value_node is None:
                    continue
                if "OPERATION_MODULES" in names:
                    try:
                        value = ast.literal_eval(value_node)
                    except (ValueError, TypeError):
                        value = None
                    if (
                        isinstance(value, dict)
                        and all(
                            isinstance(k, str) and isinstance(v, str)
                            for k, v in value.items()
                        )
                    ):
                        mapping = value
                    else:
                        configuration_errors.append(
                            "handlers OPERATION_MODULES is not a literal operation-to-module map"
                        )
                elif "HANDLER_MODULES" in names:
                    try:
                        value = ast.literal_eval(value_node)
                    except (ValueError, TypeError):
                        value = None
                    if isinstance(value, tuple) and all(
                        isinstance(item, str) for item in value
                    ):
                        modules_literal = value
                    else:
                        configuration_errors.append(
                            "handlers HANDLER_MODULES is not a literal module tuple"
                        )
            if mapping is not None:
                if modules_literal is not None and set(mapping.values()) != set(modules_literal):
                    configuration_errors.append(
                        "handlers HANDLER_MODULES does not cover OPERATION_MODULES"
                    )
                for suffix in sorted(set(mapping.values())):
                    target = f"{handlers_module}.{suffix}"
                    if target not in modules:
                        configuration_errors.append(
                            f"handlers OPERATION_MODULES names unowned module: {target}"
                        )
                        continue
                    graph[handlers_module].update(_existing_with_parents(target, modules))
                    direct_graph[handlers_module].add(target)
    reachable: set[str] = set()
    queue = deque(root_modules)
    while queue:
        module = queue.popleft()
        if module in reachable:
            continue
        reachable.add(module)
        queue.extend(sorted(graph.get(module, set()) - reachable))

    allowlisted = set(allowlist)
    stale_allowlist = sorted(
        module
        for module in allowlisted
        if module not in modules or module in reachable
    )
    allowed_unreachable = sorted((set(modules) - reachable) & allowlisted)
    unreachable = sorted(set(modules) - reachable - allowlisted)
    entrypoint_roots = set(root_modules)
    package_entrypoint_imports = sorted(
        f"{module} -> {dependency}"
        for module, dependencies in direct_graph.items()
        if module not in entrypoint_roots
        for dependency in dependencies
        if dependency in entrypoint_roots
    )

    return ReachabilityReport(
        scanned_modules=len(modules),
        reachable_modules=tuple(sorted(reachable)),
        allowed_unreachable=tuple(allowed_unreachable),
        unreachable_modules=tuple(unreachable),
        stale_allowlist=tuple(stale_allowlist),
        unclassified_entrypoints=tuple(unclassified),
        configuration_errors=tuple(configuration_errors),
        syntax_errors=tuple(syntax_errors),
        dependency_cycles=_dependency_cycles(direct_graph),
        package_entrypoint_imports=tuple(package_entrypoint_imports),
    )


def _print_report(report: ReachabilityReport) -> None:
    classified = len(report.reachable_modules) + len(report.allowed_unreachable)
    print(
        "code reachability: "
        f"{classified}/{report.scanned_modules} modules statically classified; "
        f"{len(report.allowed_unreachable)} historical allowlisted"
    )
    sections = (
        ("unreachable modules", report.unreachable_modules),
        ("stale allowlist entries", report.stale_allowlist),
        ("unclassified tools/*.py", report.unclassified_entrypoints),
        ("configuration errors", report.configuration_errors),
        ("syntax errors", report.syntax_errors),
        (
            "dependency cycles",
            tuple(" <-> ".join(component) for component in report.dependency_cycles),
        ),
        ("package imports executable entrypoints", report.package_entrypoint_imports),
    )
    for label, values in sections:
        if values:
            print(f"{label}:")
            for value in values:
                print(f"  - {value}")
    if report.ok:
        print("code architecture: PASS (static imports and declared CLI handler edges; no runtime coverage claim)")


def build_parser() -> argparse.ArgumentParser:
    """The tool's CLI surface (SPEC §7.4, PLAN D11)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit the complete report as JSON")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    report = analyse()
    if args.json:
        print(json.dumps(report.as_dict(), indent=2, sort_keys=True))
    else:
        _print_report(report)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
