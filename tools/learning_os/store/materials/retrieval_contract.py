"""Shared retrieval result contracts: completeness vocabulary and prepared context.

This module owns the dependency-free shapes reused by both the material
search engine and the prepared-state layer, so neither imports the other in a
cycle.  ``retrieval_state`` re-exports these names as its public surface.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast


def summarize_coverage(coverage: Mapping[str, object] | None) -> dict[str, object] | None:
    """Fixed coverage summary shared by every completeness projection."""
    if not isinstance(coverage, Mapping) or not coverage:
        return None
    summary: dict[str, object] = {}
    for key in (
        "documents_indexed", "documents_total", "pages_indexed", "pages_total",
        "pages_without_text", "scope_complete",
    ):
        if key in coverage:
            summary[key] = coverage[key]
    for key in (
        "documents_without_text", "excluded_cache_entries",
        "unindexed_route_materials",
    ):
        value = coverage.get(key)
        if isinstance(value, list):
            summary[key] = len(value)
        elif isinstance(value, int) and not isinstance(value, bool):
            summary[key] = value
    return summary or None


def build_completeness(
    *,
    status: str = "ok",
    offset: int,
    limit: int,
    returned: int,
    has_more: bool,
    scan_truncated: bool = False,
    total_hits: int | None = None,
    total_hits_known: bool = False,
    coverage: Mapping[str, object] | None = None,
    continuation_supported: bool = True,
    exhaustive: bool = True,
    narrow_hint: str | None = None,
) -> dict[str, object]:
    """One shared evidentiary completeness object for every surface.

    ``exhaustive`` is false for a bounded channel whose matched set cannot be
    claimed complete (for example a ranked semantic top-k window past its
    budget). ``total_hits`` is emitted only when ``total_hits_known`` is true;
    otherwise it is null with explicit unknown/continuation semantics.
    """
    coverage_summary = summarize_coverage(coverage)
    if status != "ok":
        return {
            "scope": "unavailable",
            "window": {"offset": offset, "limit": limit, "returned": returned},
            "has_more": False,
            "truncated": False,
            "scan_truncated": False,
            "total_hits": None,
            "total_hits_known": False,
            "continuation_required": False,
            "continuation_reason": None,
            "continuation": {
                "available": False,
                "next_offset": None,
                "expected_observations_required": False,
                "hint": None,
            },
            "coverage": coverage_summary,
            "notice": None,
        }
    known_total = int(total_hits) if total_hits_known and total_hits is not None else None
    known_excess = known_total is not None and known_total > offset + returned
    truncated = bool(has_more or scan_truncated or known_excess)
    continuation_required = truncated
    reason: str | None = None
    if continuation_required:
        if has_more or known_excess:
            reason = "more-results"
        else:
            reason = "scan-truncated"
    next_offset: int | None = None
    hint: str | None = None
    if continuation_required and continuation_supported:
        if has_more or known_excess:
            next_offset = offset + returned
            hint = (
                f"continue with --offset {next_offset} "
                "--expected-observations <observations_sha256>"
            )
        else:
            hint = narrow_hint or (
                "scan truncated; narrow the query or filters for a complete answer"
            )
    elif continuation_required:
        hint = narrow_hint or "the answer is incomplete; narrow the query or filters"
    scope = (
        "partial-scan" if scan_truncated
        else "bounded-window" if continuation_required or not exhaustive
        else "complete-matched-set"
    )
    result: dict[str, object] = {
        "scope": scope,
        "window": {"offset": offset, "limit": limit, "returned": returned},
        "has_more": bool(has_more),
        "truncated": truncated,
        "scan_truncated": bool(scan_truncated),
        "total_hits": known_total,
        "total_hits_known": known_total is not None,
        "continuation_required": continuation_required,
        "continuation_reason": reason,
        "continuation": {
            "available": bool(continuation_required and continuation_supported),
            "next_offset": next_offset,
            "expected_observations_required": next_offset is not None,
            "hint": hint,
        },
        "coverage": coverage_summary,
    }
    result["notice"] = _completeness_notice(result)
    return result


def _completeness_notice(completeness: Mapping[str, object]) -> str | None:
    """Derive the one prominent, concise continuation notice."""
    if completeness.get("scope") == "unavailable":
        return None
    if not completeness.get("continuation_required"):
        return None
    window = completeness.get("window")
    window_map = window if isinstance(window, Mapping) else {}
    returned = window_map.get("returned")
    limit = window_map.get("limit")
    total = completeness.get("total_hits")
    known = bool(completeness.get("total_hits_known"))
    continuation = completeness.get("continuation")
    c_map = continuation if isinstance(continuation, Mapping) else {}
    next_offset = c_map.get("next_offset")
    hint = c_map.get("hint")
    if known and isinstance(total, int):
        head = f"Showing {returned} of {total} matches."
    elif isinstance(returned, int) and isinstance(limit, int) and returned >= limit:
        head = f"Showing {returned} results (bounded window; total unknown)."
    else:
        head = f"Showing {returned} results."
    if completeness.get("continuation_reason") == "scan-truncated":
        if isinstance(hint, str) and hint and not hint.startswith("scan truncated"):
            tail = f"The scan was capped; the result is incomplete—{hint}."
        else:
            tail = "The scan was capped; the result is incomplete—narrow the query or filters."
    elif isinstance(next_offset, int):
        tail = (
            "More results exist. Continue with `--offset "
            f"{next_offset} --expected-observations <observations_sha256>`."
        )
    elif isinstance(hint, str) and hint:
        tail = f"The result is incomplete—{hint}."
    else:
        tail = "The result is incomplete; narrow the query or filters."
    return f"{head} {tail}"


def completeness_notice(completeness: Mapping[str, object]) -> str | None:
    """One prominent, concise continuation notice for text/UI surfaces."""
    if completeness.get("scope") == "unavailable":
        return None
    cached = completeness.get("notice")
    if isinstance(cached, str):
        return cached
    return _completeness_notice(completeness)



@dataclass(frozen=True)
class PreparedSearchContext:
    """Repo-derived facts for one unscoped material.search, pre-serialized.

    Core still verifies live source bytes and freshness on every request; this
    only removes repeated repository parsing, route binding, registry claim and
    bibliography computation when the authoritative fingerprint still matches.
    """

    concepts: Mapping[str, Mapping[str, object]]
    units: tuple[str, ...]
    modules: tuple[str, ...]
    sources: tuple[str, ...]
    source_claims: Mapping[str, tuple[tuple[str, str], ...]]
    bibliography: Mapping[str, Mapping[str, object]]
    bindings_by_sha: Mapping[str, tuple[Mapping[str, object], ...]]
    route_sha_to_path: Mapping[str, str]

    def to_dict(self) -> dict[str, object]:
        return {
            "concepts": {
                key: dict(value) for key, value in sorted(self.concepts.items())
            },
            "units": list(self.units),
            "modules": list(self.modules),
            "sources": list(self.sources),
            "source_claims": {
                path: [list(pair) for pair in pairs]
                for path, pairs in sorted(self.source_claims.items())
            },
            "bibliography": {
                path: dict(data) for path, data in sorted(self.bibliography.items())
            },
            "bindings_by_sha": {
                sha: [dict(row) for row in rows]
                for sha, rows in sorted(self.bindings_by_sha.items())
            },
            "route_sha_to_path": dict(sorted(self.route_sha_to_path.items())),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> PreparedSearchContext | None:
        concepts_raw = value.get("concepts")
        if not isinstance(concepts_raw, dict):
            return None
        concepts: dict[str, Mapping[str, object]] = {}
        for key, row in concepts_raw.items():
            if not isinstance(key, str) or not isinstance(row, Mapping):
                return None
            concepts[key] = dict(cast("Mapping[str, object]", row))
        for list_key in ("units", "modules", "sources"):
            raw = value.get(list_key)
            if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
                return None
        units = tuple(cast("list[str]", value.get("units")))
        modules = tuple(cast("list[str]", value.get("modules")))
        sources = tuple(cast("list[str]", value.get("sources")))
        claims_raw = value.get("source_claims")
        if not isinstance(claims_raw, dict):
            return None
        source_claims: dict[str, tuple[tuple[str, str], ...]] = {}
        for path, pairs in claims_raw.items():
            if not isinstance(path, str) or not isinstance(pairs, list):
                return None
            converted: list[tuple[str, str]] = []
            for pair in pairs:
                if (not isinstance(pair, list) or len(pair) != 2
                        or not all(isinstance(item, str) for item in pair)):
                    return None
                converted.append((str(pair[0]), str(pair[1])))
            source_claims[path] = tuple(converted)
        bibliography_raw = value.get("bibliography")
        if not isinstance(bibliography_raw, dict):
            return None
        bibliography: dict[str, Mapping[str, object]] = {}
        for path, data in bibliography_raw.items():
            if not isinstance(path, str) or not isinstance(data, Mapping):
                return None
            bibliography[path] = dict(cast("Mapping[str, object]", data))
        bindings_raw = value.get("bindings_by_sha")
        if not isinstance(bindings_raw, dict):
            return None
        bindings: dict[str, tuple[Mapping[str, object], ...]] = {}
        for sha, rows in bindings_raw.items():
            if not isinstance(sha, str) or not isinstance(rows, list):
                return None
            converted_rows: list[Mapping[str, object]] = []
            for row in rows:
                if not isinstance(row, Mapping):
                    return None
                converted_rows.append(dict(cast("Mapping[str, object]", row)))
            bindings[sha] = tuple(converted_rows)
        routes_raw = value.get("route_sha_to_path")
        if not isinstance(routes_raw, dict) or any(
            not isinstance(k, str) or not isinstance(v, str)
            for k, v in routes_raw.items()
        ):
            return None
        routes = {str(k): str(v) for k, v in routes_raw.items()}
        return cls(
            concepts=concepts,
            units=units,
            modules=modules,
            sources=sources,
            source_claims=source_claims,
            bibliography=bibliography,
            bindings_by_sha=bindings,
            route_sha_to_path=routes,
        )


