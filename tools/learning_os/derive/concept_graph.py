"""Bounded concept-graph neighbourhood over curated, active relations (R3.4).

A breadth-first walk from a few seed concepts along the active edges of
``knowledge/concept-relations.yaml``. It names candidates for scoping and
reranking a search; it never asserts that a source supports anything, and a
vetoed or otherwise inactive edge is never walked.

Edges are walked in both directions, since a neighbour is context whichever
end it sits at, but every path keeps the edge's stored direction:
``a --[builds-on]--> b`` read forward, ``b <--[builds-on]-- a`` read
backward, and ``a --[contrasts-with]-- b`` for the two symmetric types.
Every step is ordered (relation type, neighbour id), so one registry gives
one answer.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from learning_os.domain.relations import is_active
from learning_os.domain.vocabulary import SYMMETRIC_RELATIONS

MAX_SEEDS = 5
MAX_HOPS = 2
MAX_NODES = 20
MAX_EDGES = 30


@dataclass(frozen=True)
class GraphCaps:
    max_seeds: int = MAX_SEEDS
    max_hops: int = MAX_HOPS
    max_nodes: int = MAX_NODES
    max_edges: int = MAX_EDGES

    def to_dict(self) -> dict[str, int]:
        return {"max_seeds": self.max_seeds, "max_hops": self.max_hops,
                "max_nodes": self.max_nodes, "max_edges": self.max_edges}


@dataclass
class Neighbourhood:
    seeds: list[str]
    nodes: list[dict[str, object]] = field(default_factory=list)
    edges: list[dict[str, str]] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    truncated: bool = False
    caps: GraphCaps = field(default_factory=GraphCaps)

    def neighbour_ids(self) -> list[str]:
        """Every reached concept that is not a seed, in walk order."""
        return [str(node["concept_id"]) for node in self.nodes if node["hop"] != 0]

    def to_dict(self) -> dict[str, object]:
        return {"seeds": list(self.seeds), "nodes": [dict(n) for n in self.nodes],
                "edges": [dict(e) for e in self.edges], "paths": list(self.paths),
                "truncated": self.truncated, "caps": self.caps.to_dict(),
                "use": "candidate scoping and reranking only; never evidence of support"}


def _names(concept_id: str, row: Mapping[str, object]) -> list[str]:
    names = [concept_id]
    label = row.get("label")
    if isinstance(label, str) and label.strip():
        names.append(label)
    aliases = row.get("aliases")
    if isinstance(aliases, list):
        names.extend(str(alias) for alias in aliases if str(alias).strip())
    return names


def concept_names(concepts: Mapping[str, Mapping[str, object]], concept_id: str) -> list[str]:
    """The concept's label and aliases (not its id), for a text search."""
    row = concepts.get(concept_id) or {}
    return _names(concept_id, row)[1:]


def resolve_seeds(
    concepts: Mapping[str, Mapping[str, object]], names: Iterable[str]
) -> tuple[list[str], list[str]]:
    """``(concept_ids, unresolved)``: exact ids, labels or aliases, casefolded.

    A name that two concepts claim is unresolved rather than guessed.
    """
    index: dict[str, set[str]] = {}
    for concept_id, row in concepts.items():
        for name in _names(concept_id, row):
            index.setdefault(" ".join(name.split()).casefold(), set()).add(concept_id)
    resolved: list[str] = []
    unresolved: list[str] = []
    for name in names:
        owners = index.get(" ".join(str(name).split()).casefold(), set())
        if len(owners) == 1:
            [concept_id] = owners
            if concept_id not in resolved:
                resolved.append(concept_id)
        else:
            unresolved.append(str(name))
    return resolved, unresolved


def seeds_in_text(concepts: Mapping[str, Mapping[str, object]], text: str) -> list[str]:
    """Concepts whose id, label or alias occurs in ``text`` as whole words.

    Longest names first, so "conditional probability" seeds that concept
    and not also "probability".
    """
    words = "".join(ch if ch.isalnum() else " " for ch in text.casefold())
    padded = f" {' '.join(words.split())} "
    owners: dict[str, set[str]] = {}
    for concept_id, row in concepts.items():
        for name in _names(concept_id, row):
            norm = " ".join("".join(ch if ch.isalnum() else " " for ch in name.casefold()).split())
            if len(norm) >= 3:
                owners.setdefault(norm, set()).add(concept_id)
    found: list[str] = []
    for norm in sorted(owners, key=lambda name: (-len(name), name)):
        token = f" {norm} "
        if token not in padded:
            continue
        if len(owners[norm]) != 1:
            # A shorter name inside an ambiguous alias is ambiguous in this occurrence too.
            padded = padded.replace(token, " | ")
            continue
        [concept_id] = owners[norm]
        if concept_id not in found:
            found.append(concept_id)
            padded = padded.replace(token, " | ")
    return found


_Step = tuple[str, str, str, str, str]  # type, neighbour, rendered step, stored from, to


def _adjacency(relations: Sequence[Mapping[str, object]]) -> dict[str, list[_Step]]:
    """concept -> steps along active edges only, sorted by (type, neighbour)."""
    adjacency: dict[str, list[_Step]] = {}
    for row in relations:
        if not is_active(row):
            continue
        source, target, kind = str(row.get("from")), str(row.get("to")), str(row.get("type"))
        if kind in SYMMETRIC_RELATIONS:
            forward = backward = f"--[{kind}]--"
        else:
            forward, backward = f"--[{kind}]-->", f"<--[{kind}]--"
        adjacency.setdefault(source, []).append((kind, target, forward, source, target))
        adjacency.setdefault(target, []).append((kind, source, backward, source, target))
    for steps in adjacency.values():
        steps.sort()
    return adjacency


def neighbourhood(
    relations: Sequence[Mapping[str, object]],
    seeds: Sequence[str],
    caps: GraphCaps | None = None,
) -> Neighbourhood:
    """Breadth-first neighbourhood of ``seeds`` within the caps."""
    caps = caps or GraphCaps()
    chosen = list(dict.fromkeys(seeds))
    result = Neighbourhood(seeds=chosen[: caps.max_seeds], caps=caps,
                           truncated=len(chosen) > caps.max_seeds)
    adjacency = _adjacency(relations)
    hop_of: dict[str, int] = {}
    path_of: dict[str, str] = {}
    queue: deque[str] = deque()
    for seed in result.seeds:
        if len(hop_of) >= caps.max_nodes:
            result.truncated = True
            break
        hop_of[seed] = 0
        path_of[seed] = seed
        result.nodes.append({"concept_id": seed, "hop": 0, "via": None})
        queue.append(seed)
    seen_edges: set[tuple[str, str, str]] = set()
    while queue:
        current = queue.popleft()
        if hop_of[current] >= caps.max_hops:
            if any(neighbour not in hop_of for _, neighbour, _, _, _ in adjacency.get(current, [])):
                result.truncated = True
            continue
        for kind, neighbour, step, stored_from, stored_to in adjacency.get(current, []):
            key = (kind, stored_from, stored_to)
            if key in seen_edges:
                continue
            if len(result.edges) >= caps.max_edges:
                result.truncated = True
                break
            if neighbour not in hop_of and len(hop_of) >= caps.max_nodes:
                result.truncated = True
                continue
            seen_edges.add(key)
            result.edges.append({"from": stored_from, "type": kind, "to": stored_to})
            if neighbour in hop_of:
                continue
            hop_of[neighbour] = hop_of[current] + 1
            path_of[neighbour] = f"{path_of[current]} {step} {neighbour}"
            result.nodes.append({"concept_id": neighbour, "hop": hop_of[neighbour],
                                 "via": kind})
            result.paths.append(path_of[neighbour])
            queue.append(neighbour)
    return result
