#!/usr/bin/env python3
"""Check or regenerate the developer map and the fact ownership table from this checkout's source.

This development gate reads code and documentation only. It never loads learner
records or joins canonical validation. Static edges are imports, not call traces.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import os
import re
import subprocess
import sys
import tomllib
from collections import deque
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import yaml
from code_reachability import _direct_imports, _module_name

from learning_os.store.contracts.write_scopes import (
    WriteScopeError,
    scope_matches,
    scoped_write_target,
)

HEADINGS = ("Purpose", "Owned paths", "Entry points", "Depends on and used by",
            "Invariants", "Pinning tests", "Binding ADRs")
BLOCK = re.compile(r"<!-- system-map:begin name=([\w-]+) -->\n(.*?)"
                   r"<!-- system-map:end -->", re.S)
FACTS_RELATIVE = "system/developer/facts.yaml"
OPERATIONS_RELATIVE = "system/OPERATIONS.md"
STORED_PREFIXES = ("knowledge/", "sources/", "curriculum/", "work/", "projects/", "records/")
WIDE_LIMIT = 8


@dataclass
class Component:
    identifier: str
    path: Path
    text: str
    sections: dict[str, str]


def sections(text: str) -> dict[str, str]:
    return {match[0]: match[1].strip() for match in re.findall(
        r"^## ([^\n]+)\n(.*?)(?=^## |\Z)", text, re.M | re.S)}


def spans(text: str) -> list[str]:
    return re.findall(r"`([^`\n]+)`", text)


def symbol_exists(root: Path, reference: str) -> bool:
    relative, _, symbol = reference.partition("::")
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()) or not path.is_file() or not symbol:
        return False
    try:
        nodes = ast.parse(path.read_text(encoding="utf-8")).body
        for name in symbol.split("."):
            node = next((n for n in nodes if isinstance(
                n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name), None)
            if node is None:
                return False
            nodes = node.body
        return True
    except (SyntaxError, UnicodeError):
        return False


def _page(root: Path, path: Path, errors: list[str]) -> Component:
    text = path.read_text(encoding="utf-8")
    parts = sections(text)
    if tuple(parts) != HEADINGS:
        errors.append(f"{path.relative_to(root)}: expected headings {HEADINGS}")
    if len(text.splitlines()) > 80:
        errors.append(f"{path.relative_to(root)}: exceeds 80 lines")
    for heading in HEADINGS:
        if not parts.get(heading):
            errors.append(f"{path.name}: empty {heading}")
    for reference in spans(parts.get("Entry points", "")):
        if not symbol_exists(root, reference):
            errors.append(f"{path.name}: missing entry point {reference}")
    for reference in spans(parts.get("Pinning tests", "")):
        relative = reference.partition("::")[0]
        if not relative.startswith("tests/") or not (root / relative).is_file() \
                or ("::" in reference and not symbol_exists(root, reference)):
            errors.append(f"{path.name}: missing pinning test {reference}")
    for reference in spans(parts.get("Binding ADRs", "")):
        if not reference.startswith("system/adr/ADR-") or not (root / reference).is_file():
            errors.append(f"{path.name}: missing ADR {reference}")
    for line in parts.get("Invariants", "").splitlines():
        if line.startswith("- ") and "unpinned" not in line \
                and not any(ref.startswith("tests/") for ref in spans(line)):
            errors.append(f"{path.name}: invariant needs a pinning test or explicit unpinned label")
    return Component(path.stem, path, text, parts)


def _rewrite(base: Path, path: Path, expected: dict[str, str], *, write: bool,
             errors: list[str]) -> None:
    text = path.read_text(encoding="utf-8")
    blocks = list(BLOCK.finditer(text))
    names = [m[1] for m in blocks]
    if sorted(names) != sorted(expected):
        errors.append(f"{path.name}: generated block names {names}, expected {sorted(expected)}")
        return
    for match in reversed(blocks):
        body = expected[match[1]].rstrip() + "\n"
        if body != match[2]:
            if not write:
                errors.append(f"{path.name}: stale {match[1]}; run tools/system_map.py --write")
            text = text[:match.start(2)] + body + text[match.end(2):]
    if write and text != path.read_text(encoding="utf-8"):
        try:
            target = scoped_write_target(base, path.absolute(), ("**",))
        except WriteScopeError as exc:
            errors.append(str(exc))
            return
        target.write_text(text, encoding="utf-8")


def _fact_owners(row: dict) -> list[str]:
    owner = row.get("owner")
    return [str(owner)] if isinstance(owner, str) else [str(item) for item in owner or []]


def _fact_rx(pattern: str) -> re.Pattern[str]:
    return re.compile("^" + re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*") + "$")


def _fact_example(pattern: str) -> str:
    return pattern.replace("**", "x").replace("*", "x")


def _fact_tokens(pattern: str) -> tuple[tuple[str, str], ...]:
    """Tokens of the facts.yaml path vocabulary: ``*`` (not /) and ``**`` (any)."""
    tokens: list[tuple[str, str]] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**", index):
            tokens.append(("any", ""))
            index += 2
        elif pattern[index] == "*":
            tokens.append(("seg", ""))
            index += 1
        else:
            tokens.append(("lit", pattern[index]))
            index += 1
    return tuple(tokens)


def _fact_closure(tokens: tuple[tuple[str, str], ...], state: int) -> frozenset[int]:
    out = {state}
    index = state
    while index < len(tokens) and tokens[index][0] in {"any", "seg"}:
        index += 1
        out.add(index)
    return frozenset(out)


def _fact_moves(
    tokens: tuple[tuple[str, str], ...], states: frozenset[int],
) -> list[tuple[tuple[str, str], frozenset[int]]]:
    moves: list[tuple[tuple[str, str], frozenset[int]]] = []
    for index in states:
        if index >= len(tokens):
            continue
        kind, value = tokens[index]
        if kind == "any":
            moves.append((("any", ""), _fact_closure(tokens, index)))
        elif kind == "seg":
            moves.append((("nonslash", ""), _fact_closure(tokens, index)))
        else:
            moves.append((("lit", value), _fact_closure(tokens, index + 1)))
    return moves


def _fact_classes_overlap(left: tuple[str, str], right: tuple[str, str]) -> bool:
    lk, lv = left
    rk, rv = right
    if lk == "any" or rk == "any":
        return True
    if lk == "nonslash":
        return rk != "lit" or rv != "/"
    if rk == "nonslash":
        return lk != "lit" or lv != "/"
    return lv == rv


@cache
def _fact_overlaps(left: str, right: str) -> bool:
    """Whether the two supported path patterns share at least one path.

    Complete intersection for ``*`` (any run without ``/``) and ``**`` (any
    run including ``/``), not a sample filename: ``knowledge/*/a.yaml`` and
    ``knowledge/notes/*.yaml`` intersect at ``knowledge/notes/a.yaml`` even
    though neither pattern's wildcard example matches the other pattern.
    """
    left_tokens = _fact_tokens(left)
    right_tokens = _fact_tokens(right)
    start = (_fact_closure(left_tokens, 0), _fact_closure(right_tokens, 0))
    queue: deque[tuple[frozenset[int], frozenset[int]]] = deque([start])
    seen = {start}
    while queue:
        left_states, right_states = queue.popleft()
        if len(left_tokens) in left_states and len(right_tokens) in right_states:
            return True
        left_moves = _fact_moves(left_tokens, left_states)
        right_moves = _fact_moves(right_tokens, right_states)
        for left_class, left_next in left_moves:
            for right_class, right_next in right_moves:
                if not _fact_classes_overlap(left_class, right_class):
                    continue
                pair = (left_next, right_next)
                if pair not in seen:
                    seen.add(pair)
                    queue.append(pair)
    return False


def _fact_path_allowed(path: str, patterns: list[str]) -> bool:
    """Whether a concrete stored path is allowed by a capability's write list.

    Uses the shared write-scope matcher when the declared pattern is in its
    vocabulary (all in-repository capability scopes), falling back to the
    facts.yaml wildcard for the one external ``../`` scope that cannot carry
    a concrete stored path anyway.
    """
    for pattern in patterns:
        try:
            if scope_matches(path, pattern):
                return True
        except WriteScopeError:
            if _fact_rx(pattern).match(path):
                return True
    return False


def _fact_operations(catalog: dict) -> dict[str, dict]:
    return {
        key: value
        for part in ("commands", "internal_commands", "private_commands")
        for key, value in (catalog.get(part) or {}).items()
        if isinstance(value, dict)
    }


def _fact_writes(operation: str, operations: dict[str, dict]) -> list[str]:
    raw = operations[operation].get("writes") or []
    return [raw] if isinstance(raw, str) else [str(item) for item in raw]


def _fact_may(operation: str, table: dict, operations: dict[str, dict]) -> list[str]:
    allowed = _fact_writes(operation, operations)
    borrowed = (table.get("borrows") or {}).get(operation)
    if isinstance(borrowed, str) and borrowed in operations:
        allowed = [*allowed, *_fact_writes(borrowed, operations)]
    return allowed


def _facts_table(root: Path) -> dict | None:
    path = root / FACTS_RELATIVE
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot read {FACTS_RELATIVE}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{FACTS_RELATIVE}: expected a mapping")
    return data


def facts_check(root: Path) -> list[str]:
    """Compare the fact table with the operations and every stored receipt."""
    table = _facts_table(root)
    capabilities_path = root / "system/contracts/capabilities.yaml"
    if table is None:
        return [f"{FACTS_RELATIVE}: missing fact table"] if capabilities_path.is_file() else []
    if not capabilities_path.is_file():
        return [f"{FACTS_RELATIVE}: missing system/contracts/capabilities.yaml"]
    try:
        catalog = yaml.safe_load(capabilities_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return [f"cannot read system/contracts/capabilities.yaml: {exc}"]
    if not isinstance(catalog, dict):
        return ["system/contracts/capabilities.yaml: expected a mapping"]
    operations = _fact_operations(catalog)
    rows = table.get("facts")
    drags = table.get("drags")
    if not isinstance(rows, list) or not isinstance(drags, list):
        return [f"{FACTS_RELATIVE}: expected facts and drags lists"]
    wide = table.get("wide") or {}
    borrows = table.get("borrows") or {}
    if not isinstance(wide, dict) or not isinstance(borrows, dict):
        return [f"{FACTS_RELATIVE}: wide and borrows must be mappings"]
    errors: list[str] = []
    claimed: list[tuple[str, str]] = []
    needed_wide: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            errors.append(f"{FACTS_RELATIVE}: every fact row must be a mapping")
            continue
        fact = str(row.get("fact") or "<unnamed>")
        owners = _fact_owners(row)
        if not owners:
            errors.append(f"{fact}: no owner named")
            continue
        doors = row.get("doors") or []
        also = row.get("also") or {}
        if not isinstance(doors, list) or not isinstance(also, dict):
            errors.append(f"{fact}: doors must be a list and also a mapping")
            continue
        named = set(doors) | set(also)
        file = owners[0]
        found = {
            operation
            for operation in operations
            for pattern in _fact_may(operation, table, operations)
            for owner in owners
            if _fact_overlaps(pattern, owner)
        }
        for operation in sorted(found - named - set(wide)):
            errors.append(f"{fact}: {operation} may write {file}, and the table does not name it")
        for operation in sorted(named - found):
            errors.append(f"{fact}: {operation} is named but may not write {file}")
        needed_wide |= found - named
        form = row.get("form")
        if form and not (root / str(form)).is_file():
            errors.append(f"{fact}: form {form} does not exist")
        for owner in owners:
            for other_fact, other_owner in claimed:
                if not _fact_overlaps(owner, other_owner):
                    continue
                if owner == other_owner:
                    errors.append(f"two kinds of fact claim {owner}")
                else:
                    errors.append(
                        f"two kinds of fact claim overlapping {owner} and {other_owner} "
                        f"({fact}, {other_fact})"
                    )
            claimed.append((fact, owner))
    for operation in sorted(set(wide) - set(operations)):
        errors.append(f"wide: {operation} is not an operation")
    if len(wide) > WIDE_LIMIT:
        errors.append(
            f"wide: {len(wide)} operations, at most {WIDE_LIMIT}; the list may get shorter, never longer"
        )
    for operation in sorted((set(wide) & set(operations)) - needed_wide):
        errors.append(f"wide: {operation} is not needed by any fact row; remove it")
    for operation, borrowed in sorted(borrows.items()):
        if operation not in operations:
            errors.append(f"borrows: {operation} is not an operation")
        if borrowed not in operations:
            errors.append(f"borrows: {operation} borrows from unknown operation {borrowed}")
    all_owners = [
        owner
        for row in rows
        if isinstance(row, dict)
        for owner in _fact_owners(row)
    ]
    for operation in sorted(operations):
        for pattern in _fact_may(operation, table, operations):
            if pattern.startswith(STORED_PREFIXES) and not any(
                _fact_overlaps(pattern, owner) for owner in all_owners
            ):
                errors.append(f"nobody owns {pattern}, written by {operation}")
    did: set[tuple[str, str]] = set()
    transactions = root / "operations/transactions"
    if transactions.is_dir():
        for receipt_path in sorted(transactions.glob("transaction-*")):
            try:
                receipt = yaml.load(
                    receipt_path.read_text(encoding="utf-8"),
                    Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader),
                )
            except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
                errors.append(f"cannot read receipt {receipt_path.name}: {exc}")
                continue
            if not isinstance(receipt, dict):
                continue
            operation = receipt.get("capability")
            for write in receipt.get("writes") or []:
                if (
                    isinstance(write, dict)
                    and operation in operations
                    and isinstance(write.get("path"), str)
                    and write["path"].startswith(STORED_PREFIXES)
                ):
                    did.add((operation, write["path"]))
                    if not any(_fact_rx(owner).match(write["path"]) for owner in all_owners):
                        errors.append(
                            f"receipts: {operation} wrote {write['path']}, and no fact row owns it"
                        )
    former = table.get("former_writes") or {}
    for operation, path in sorted(did):
        historical = former.get(operation) or []
        if not _fact_path_allowed(path, [*_fact_may(operation, table, operations), *historical]):
            errors.append(f"receipts: {operation} wrote {path}, and its list does not allow it")
    return errors


def operations_page_check(root: Path) -> list[str]:
    """Every operation stands once under "Open" on the page of all operations, and no other."""
    catalog_path = root / "system/contracts/capabilities.yaml"
    if not catalog_path.is_file():
        return []
    page = root / OPERATIONS_RELATIVE
    if not page.is_file():
        return [f"{OPERATIONS_RELATIVE}: missing page of all operations"]
    catalog = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    real = {name for part in ("queries", "private_queries", "commands", "internal_commands", "private_commands")
            for name in (catalog.get(part) or {})}
    rows = [line for line in sections(page.read_text(encoding="utf-8")).get("Open", "").splitlines()
            if line.startswith("| ")]
    named = [name for row in rows for name in re.findall(r"`([^`]+)`", row)]
    return [
        *(f"{OPERATIONS_RELATIVE}: {name} is not on the page" for name in sorted(real - set(named))),
        *(f"{OPERATIONS_RELATIVE}: {name} is on the page, but no operation" for name in sorted(set(named) - real)),
        *(f"{OPERATIONS_RELATIVE}: {name} stands there twice" for name in sorted(set(named)) if named.count(name) > 1),
    ]


def facts_summary(root: Path) -> str | None:
    """One-line count for a clean fact-table check, matching the table program."""
    table = _facts_table(root)
    capabilities_path = root / "system/contracts/capabilities.yaml"
    if table is None or not capabilities_path.is_file():
        return None
    try:
        catalog = yaml.safe_load(capabilities_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(catalog, dict):
        return None
    rows = table.get("facts") if isinstance(table.get("facts"), list) else []
    wide = table.get("wide") if isinstance(table.get("wide"), dict) else {}
    errors = facts_check(root)
    return (
        f"facts: {len(rows)} kinds of fact, {len(_fact_operations(catalog))} operations, "
        f"{len(errors)} differences, {len(wide)} permissions wider than their job"
    )


def facts_tell(root: Path, ask: str) -> str:
    """One fact row: its owner, doors, followers, copies and programs that read it."""
    table = _facts_table(root)
    if table is None:
        raise ValueError(f"{FACTS_RELATIVE}: missing fact table")
    rows = table.get("facts") if isinstance(table.get("facts"), list) else []
    row = next(
        (
            item
            for item in rows
            if isinstance(item, dict)
            and (
                item.get("fact") == ask
                or any(_fact_rx(owner).match(ask) for owner in _fact_owners(item))
            )
        ),
        None,
    )
    if row is None:
        names = ", ".join(str(item.get("fact")) for item in rows if isinstance(item, dict))
        raise ValueError(f"No such fact. There are: {names}")
    owners = _fact_owners(row)
    doors = [str(door) for door in row.get("doors") or []]
    lines = [
        f"{row['fact']} · {row['says']}",
        f"Stored in: {owners[0]} (only there)",
        f"Change it with: {doors[0]}" + (f"; also {', '.join(doors[1:])}" if doors[1:] else ""),
        "Follows by itself, never edit: " + ", ".join(str(item) for item in row.get("follows") or []),
    ]
    for copy in row.get("copies") or []:
        lines.append(f"Must say the same: {copy}")
    if row.get("also"):
        lines.append(
            "Same file, another job: "
            + ", ".join(f"{key} ({value})" for key, value in row["also"].items())
        )
    word = {
        "topic": r"\.concepts\b",
        "connection": r"\.relations\b",
        "place": r"module_source_maps|unit_routes",
        "note": r"\.notes\b",
        "source": r"\.sources\b",
    }.get(row.get("fact"), re.escape(Path(owners[0]).name.replace("*", "")))
    word_re = re.compile(str(word))
    files = []
    for path in sorted((root / "tools/learning_os").rglob("*.py")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if word_re.search(path.read_text(encoding="utf-8")):
                files.append(path.relative_to(root).as_posix())
        except (OSError, UnicodeDecodeError):
            continue
    parts = sorted({"/".join(item.split("/")[2:4]).removesuffix(".py") for item in files})
    lines.append(
        f"Read by {len(files)} program files in: {', '.join(parts[:14])}"
        + (" …" if len(parts) > 14 else "")
    )
    if row.get("form"):
        lines.append(f"Changing its form is code work: {row['form']}, then system/developer/changing-contracts.md")
    return "\n".join(lines)


def _fact_diff_named(text: str) -> dict[str, str]:
    return {
        line.split("\t")[-1]: line[0]
        for line in text.splitlines()
        if "\t" in line
    }


def _fact_git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ValueError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout


def facts_after(root: Path, base: str) -> list[str]:
    """What an open change still drags along; a reminder, never a refusal."""
    table = _facts_table(root)
    if table is None:
        raise ValueError(f"{FACTS_RELATIVE}: missing fact table")
    drags = table.get("drags")
    if not isinstance(drags, list):
        raise ValueError(f"{FACTS_RELATIVE}: expected a drags list")
    files = _fact_diff_named(_fact_git(root, "diff", "--name-status", base))
    files |= {
        path: "A"
        for path in _fact_git(root, "ls-files", "--others", "--exclude-standard").splitlines()
        if path
    }
    lines: list[str] = []
    reminders = 0
    for row in drags:
        if not isinstance(row, dict) or not isinstance(row.get("when"), str):
            continue
        when = row["when"]
        pattern, is_new = when.removeprefix("new:"), when.startswith("new:")
        rx = _fact_rx(pattern)
        hits = [
            path
            for path, status in files.items()
            if rx.match(path) and (status == "A" or not is_new)
        ]
        if not hits:
            continue
        also = [str(item) for item in row.get("also") or []]
        gone = [item for item in also if not any(_fact_rx(item).match(path) for path in files)]
        reminders += bool(gone)
        lines.append(f"{hits[0]}{f' (+{len(hits) - 1})' if len(hits) > 1 else ''}")
        lines.append(
            "  "
            + (
                f"usually also, not touched yet: {', '.join(gone)}"
                if gone
                else "all that usually follows is there"
            )
        )
        if row.get("run"):
            lines.append(f"  make it with: {row['run']}")
        prove = " ".join(str(item) for item in row.get("prove") or []) or "make check"
        lines.append(f"  prove it with: {prove}")
    lines.append(f"{len(files)} files changed, {reminders} reminders")
    return lines


def check(root: Path, *, write: bool = False) -> list[str]:
    errors: list[str] = []
    base = root / "system/developer"
    pages = [_page(root, p, errors) for p in sorted((base / "components").glob("*.md"))]
    if not pages:
        return ["no component pages"]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    contracts = config["tool"]["importlinter"]["contracts"]
    layer_contract = next(c for c in contracts if c["type"] == "layers"
                          and c.get("containers") == ["learning_os"])
    layers = layer_contract["layers"]
    pkg = root / "tools/learning_os"
    modules: dict[str, Path] = {}
    if pkg.is_dir() and not pkg.is_symlink():
        for dirpath, dirnames, filenames in os.walk(pkg, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = sorted(name for name in dirnames if not (current / name).is_symlink())
            for name in sorted(filenames):
                candidate = current / name
                if not candidate.is_symlink() and candidate.is_file() and candidate.suffix == ".py":
                    modules[_module_name("learning_os", pkg, candidate)] = candidate
    owners: dict[str, str] = {}
    component_layers: dict[str, str] = {}
    for name, path in sorted(modules.items()):
        relative = path.relative_to(root).as_posix()
        matches = [p for p in pages if any(
            fnmatch.fnmatchcase(relative, pattern)
            and relative.count("/") == pattern.count("/")
            for pattern in spans(p.sections.get("Owned paths", "")))]
        if len(matches) != 1:
            errors.append(f"{relative}: expected one owner, found {[p.identifier for p in matches]}")
            continue
        identifier = matches[0].identifier
        owners[name] = identifier
        layer = name.split(".")[1] if "." in name else "package-root"
        if layer not in layers and layer != "package-root":
            errors.append(f"{relative}: unclassified layer {layer}")
        if identifier in component_layers and component_layers[identifier] != layer:
            errors.append(f"{identifier}: spans layers")
        component_layers[identifier] = layer
    for page in pages:
        for pattern in spans(page.sections.get("Owned paths", "")):
            if not any(fnmatch.fnmatchcase(p.relative_to(root).as_posix(), pattern)
                       and p.relative_to(root).as_posix().count("/") == pattern.count("/")
                       for p in modules.values()):
                errors.append(f"{page.identifier}: owned path matches nothing: {pattern}")
    if errors:
        return errors
    edges: dict[str, set[str]] = {p.identifier: set() for p in pages}
    for name, path in sorted(modules.items()):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for dependency in _direct_imports(name, path, tree, modules):
            source, target = owners[name], owners[dependency]
            a, b = component_layers[source], component_layers[target]
            if a in layers and b in layers and layers.index(a) > layers.index(b):
                errors.append(f"layer violation: {name} -> {dependency}")
            if source != target:
                edges[source].add(target)
    for page in pages:
        dependencies = ", ".join(f"`{x}`" for x in sorted(edges[page.identifier])) or "none"
        users = ", ".join(f"`{x}`" for x in sorted(edges) if page.identifier in edges[x]) or "none"
        _rewrite(base, page.path, {"edges": f"Depends on: {dependencies}.\n\nUsed by: {users}."},
                 write=write, errors=errors)
    index = "\n".join(f"- `{p.identifier}` — {p.sections['Purpose']}" for p in pages)
    _rewrite(base, base / "CODEMAP.md", {"index": index}, write=write, errors=errors)
    diagrams = ["Layer order (from pyproject.toml): " + " → ".join(layers) + "."]
    for layer in layers:
        ids = sorted(p for p, value in component_layers.items() if value == layer)
        diagrams += [f"\n### {layer}\n", "```mermaid", "flowchart LR"]
        def node(value):
            return value.replace("-", "_")
        diagrams += [f'  {node(i)}["{i}"]' for i in ids]
        layer_edges = [(i, j) for i in ids for j in sorted(edges[i]) if j in ids]
        if len(layer_edges) <= 12:
            diagrams += [f"  {node(i)} --> {node(j)}" for i, j in layer_edges]
        diagrams += ["```"]
        if len(layer_edges) > 12:
            diagrams += [f"\nComponent roster: {len(layer_edges)} intra-layer imports omitted here "
                         "for readability. Each component page lists its complete dependencies."]
    _rewrite(base, base / "C4.md", {"components": "\n".join(diagrams)}, write=write, errors=errors)
    flows = (base / "FLOWS.md").read_text(encoding="utf-8")
    for reference in re.findall(r"<!-- system-map:symbol (\S+) -->", flows):
        if not symbol_exists(root, reference):
            errors.append(f"FLOWS.md: missing flow symbol {reference}")
    externals = set(re.findall(r"<!-- system-map:external (\S+) -->", flows))
    for heading, text in sections(flows).items():
        participants = set(re.findall(r"^\s*participant (\w+) as ", text, re.M))
        if not participants:
            continue
        declared = re.findall(r"<!-- system-map:participant (\w+) (\S+) -->", text)
        if len(declared) != len(participants) or {p for p, _ in declared} != participants:
            errors.append(f"FLOWS.md {heading}: each participant needs exactly one reference")
        for participant, reference in declared:
            if reference.startswith("component:"):
                valid = reference.removeprefix("component:") in edges
            elif reference.startswith("external:"):
                valid = reference.removeprefix("external:") in externals
            else:
                valid = symbol_exists(root, reference)
            if not valid:
                errors.append(f"FLOWS.md {heading}: invalid participant {participant}: {reference}")
    for path in [base / "CODEMAP.md", base / "C4.md", base / "FLOWS.md"]:
        for relative in spans(path.read_text(encoding="utf-8")):
            if relative.startswith(("tools/", "tests/", "system/", "pyproject.toml")) \
                    and not any(char in relative for char in " *<>:") \
                    and not (root / relative).exists():
                errors.append(f"{path.name}: missing named path {relative}")
    errors.extend(facts_check(root))
    errors.extend(operations_page_check(root))
    return errors


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="regenerate code-derived blocks")
    mode.add_argument("--check", action="store_true", help="compare without writing (default)")
    mode.add_argument("--fact", metavar="NAME_OR_FILE",
                      help="print the one row of the fact table for a kind of fact or file")
    mode.add_argument("--after", nargs="?", const="origin/main", metavar="BASE",
                      help="print what an open change against BASE still drags along (default origin/main)")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    root = args.root.resolve()
    if args.fact is not None:
        try:
            print(facts_tell(root, args.fact))
        except (OSError, ValueError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    if args.after is not None:
        try:
            for line in facts_after(root, args.after):
                print(line)
        except (OSError, ValueError, KeyError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    try:
        errors = check(root, write=args.write)
    except (OSError, ValueError, KeyError, StopIteration, SyntaxError) as exc:
        errors = [f"cannot read system map: {exc}"]
    for error in errors:
        print(error)
    if not errors:
        print("system map: ownership, references, layers and generated blocks agree")
        summary = facts_summary(root)
        if summary:
            print(summary)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
