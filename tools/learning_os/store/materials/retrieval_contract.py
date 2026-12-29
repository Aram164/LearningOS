"""Shared retrieval result contracts: completeness vocabulary and prepared context.

This module owns the dependency-free shapes reused by both the material
search engine and the prepared-state layer, so neither imports the other in a
cycle.  ``retrieval_state`` re-exports these names as its public surface.
"""

from __future__ import annotations

import contextlib
import contextvars
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import cast

#: Frozen V0 phase vocabulary (order is documentary; values are milliseconds).
LIFECYCLE_PHASES: tuple[str, ...] = (
    "service/process_start",
    "model_load",
    "prepared_state_load",
    "repo/reading_store_load",
    "record_construction/serialization",
    "lexical_index_prep",
    "embedding_cache_lookup",
    "embedding_compute",
    "ipc/vector_transfer",
    "associative_graph",
    "ranking/primary_retrieval",
    "response_serialization",
    "total_wall",
)


@dataclass
class PhaseTimes:
    """Owner-only, prose-free phase durations (milliseconds) for one request."""

    phases: dict[str, float] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)

    def observe(self, phase: str, elapsed_ms: float) -> None:
        value = round(max(0.0, float(elapsed_ms)), 3)
        self.phases[phase] = round(self.phases.get(phase, 0.0) + value, 3)

    def count(self, name: str, amount: int) -> None:
        self.counters[name] = self.counters.get(name, 0) + amount

    def to_dict(self) -> dict[str, object]:
        phases = {
            name: value for name, value in sorted(self.phases.items())
            if name != "total_wall"
        }
        missing = [
            name for name in LIFECYCLE_PHASES
            if name != "total_wall" and name not in self.phases
        ]
        return {
            "phases": phases,
            "counters": dict(sorted(self.counters.items())),
            "missing_phases": missing,
            "total_wall": self.phases.get("total_wall", 0.0),
        }


_ACTIVE_LIFECYCLE: contextvars.ContextVar[PhaseTimes | None] = contextvars.ContextVar(
    "learningos_retrieval_lifecycle", default=None,
)


@contextlib.contextmanager
def lifecycle_timer() -> Iterator[PhaseTimes]:
    """Collect phase timings for the enclosed request (tests/diagnostics)."""
    collector = PhaseTimes()
    token = _ACTIVE_LIFECYCLE.set(collector)
    started = time.perf_counter()
    try:
        yield collector
    finally:
        collector.observe("total_wall", (time.perf_counter() - started) * 1000.0)
        _ACTIVE_LIFECYCLE.reset(token)


def active_lifecycle() -> PhaseTimes | None:
    return _ACTIVE_LIFECYCLE.get()


@contextlib.contextmanager
def timed_phase(phase: str) -> Iterator[None]:
    collector = active_lifecycle()
    if collector is None:
        yield
        return
    before = sum(collector.phases.values())
    started = time.perf_counter()
    try:
        yield
    finally:
        nested = sum(collector.phases.values()) - before
        collector.observe(phase, (time.perf_counter() - started) * 1000.0 - nested)


def observe_phase(phase: str, elapsed_ms: float) -> None:
    collector = active_lifecycle()
    if collector is not None:
        collector.observe(phase, elapsed_ms)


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


MAX_CONTINUATION_OFFSET = 200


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
    max_offset: int = MAX_CONTINUATION_OFFSET,
) -> dict[str, object]:
    """One shared evidentiary completeness object for every surface.

    Distinguishes evidence delivered from evidence inspected: a bounded
    channel (``exhaustive=False``) or incomplete index coverage
    (``coverage.scope_complete is False``) never produces an exhaustive
    result even when no more rows are available.  ``total_hits`` is emitted
    only when ``total_hits_known`` is true; otherwise it is null with
    explicit unknown/continuation semantics.  Continuation offsets never
    exceed ``max_offset``, and zero-return/zero-progress windows never
    propose an impossible continuation.
    """
    coverage_summary = summarize_coverage(coverage)
    raw_scope_complete = (
        coverage_summary.get("scope_complete")
        if isinstance(coverage_summary, Mapping) else None
    )
    coverage_complete: bool | None = (
        raw_scope_complete if isinstance(raw_scope_complete, bool) else None
    )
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
            "continuation_reasons": [],
            "continuation": {
                "available": False,
                "next_offset": None,
                "expected_observations_required": False,
                "hint": None,
            },
            "coverage": coverage_summary,
            "coverage_complete": coverage_complete,
            "exhaustive": False,
            "evidence_complete": False,
            "notice": None,
        }
    known_total = int(total_hits) if total_hits_known and total_hits is not None else None
    known_excess = known_total is not None and known_total > offset + returned
    more_results = bool(has_more or known_excess)
    truncated = bool(more_results or scan_truncated)
    bounded = not exhaustive
    coverage_gap = coverage_complete is False
    reasons: list[str] = []
    if more_results:
        reasons.append("more-results")
    if scan_truncated:
        reasons.append("scan-truncated")
    if bounded:
        reasons.append("bounded-window")
    if coverage_gap:
        reasons.append("incomplete-coverage")
    zero_progress = bool(returned <= 0 and more_results)
    if zero_progress:
        reasons.append("zero-progress")
    continuation_required = bool(truncated or bounded or coverage_gap or zero_progress)
    if truncated:
        reason: str | None = "more-results" if more_results else "scan-truncated"
    elif bounded:
        reason = "bounded-window"
    elif coverage_gap:
        reason = "incomplete-coverage"
    elif zero_progress:
        reason = "zero-progress"
    else:
        reason = None
    next_offset: int | None = None
    hint: str | None = None
    continuation_pose = False
    if more_results and not zero_progress:
        candidate = offset + returned
        if candidate <= offset:
            zero_progress = True
            hint = narrow_hint or (
                "no forward progress is possible from this offset; narrow or refine "
                "the query"
            )
        elif continuation_supported and candidate > max_offset:
            hint = narrow_hint or (
                f"continuation offset {candidate} exceeds the maximum offset "
                f"{max_offset}; narrow the query or filters"
            )
        elif continuation_supported:
            next_offset = candidate
            hint = (
                f"continue with --offset {next_offset} "
                "--expected-observations <observations_sha256>"
            )
            continuation_pose = True
        else:
            hint = narrow_hint or "the answer is incomplete; narrow the query or filters"
    elif zero_progress:
        hint = narrow_hint or (
            "no forward progress is possible from this offset; narrow or refine the query"
        )
    elif scan_truncated:
        hint = narrow_hint or (
            "scan truncated; narrow the query or filters for a complete answer"
        )
    elif bounded:
        hint = narrow_hint or (
            "bounded evidence window; not an exhaustive match set—narrow or refine "
            "the query"
        )
    elif coverage_gap:
        hint = narrow_hint or (
            "index coverage is incomplete; not all materials are indexed—treat this "
            "as bounded evidence or narrow the scope"
        )
    elif not exhaustive and continuation_supported:
        hint = narrow_hint or "the answer is incomplete; narrow the query or filters"
    if reasons and zero_progress and "zero-progress" not in reasons:
        reasons.append("zero-progress")
    if scan_truncated:
        scope = "partial-scan"
    elif truncated or bounded or zero_progress:
        scope = "bounded-window"
    elif coverage_gap:
        scope = "incomplete-coverage"
    else:
        scope = "complete-matched-set"
    evidence_complete = bool(
        exhaustive and not truncated and not coverage_gap and not zero_progress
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
        "continuation_reasons": reasons,
        "continuation": {
            "available": bool(continuation_pose and next_offset is not None),
            "next_offset": next_offset,
            "expected_observations_required": next_offset is not None,
            "hint": hint,
        },
        "coverage": coverage_summary,
        "coverage_complete": coverage_complete,
        "exhaustive": evidence_complete,
        "evidence_complete": evidence_complete,
    }
    result["notice"] = _completeness_notice(result)
    return result


def _completeness_notice(completeness: Mapping[str, object]) -> str | None:
    """Derive the one prominent, concise evidentiary notice."""
    if completeness.get("scope") == "unavailable":
        return None
    if (
        not completeness.get("continuation_required")
        and completeness.get("evidence_complete") is True
        and completeness.get("coverage_complete") is not False
    ):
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
    reasons = completeness.get("continuation_reasons")
    reason_set = (
        {str(item) for item in reasons} if isinstance(reasons, list) else set()
    )
    if known and isinstance(total, int):
        head = f"Showing {returned} of {total} matches."
    elif isinstance(returned, int) and isinstance(limit, int) and limit > 0 and returned >= limit:
        head = f"Showing {returned} results (bounded window; total unknown)."
    else:
        head = f"Showing {returned} results."
    tails: list[str] = []
    if "more-results" in reason_set:
        if isinstance(next_offset, int):
            tails.append(
                "More results exist. Continue with `--offset "
                f"{next_offset} --expected-observations <observations_sha256>`."
            )
        elif isinstance(hint, str) and hint:
            tails.append(f"More results exist; {hint}.")
        else:
            tails.append("More results exist; narrow or refine the query.")
    if "scan-truncated" in reason_set:
        if isinstance(hint, str) and hint and not hint.startswith("scan truncated"):
            tails.append(f"The scan was capped; the result is incomplete—{hint}.")
        else:
            tails.append(
                "The scan was capped; the result is incomplete—narrow the query or filters."
            )
    if "bounded-window" in reason_set and "more-results" not in reason_set:
        if isinstance(hint, str) and hint:
            tails.append(f"Bounded evidence window, not an exhaustive match set—{hint}.")
        else:
            tails.append(
                "Bounded evidence window, not an exhaustive match set—narrow or refine "
                "the query."
            )
    if "zero-progress" in reason_set:
        if isinstance(hint, str) and hint:
            tails.append(f"The window cannot continue—{hint}.")
        else:
            tails.append(
                "The window cannot continue—narrow or refine the query."
            )
    if completeness.get("coverage_complete") is False:
        coverage = completeness.get("coverage")
        cov_map = coverage if isinstance(coverage, Mapping) else {}
        indexed = cov_map.get("documents_indexed")
        total_docs = cov_map.get("documents_total")
        detail = (
            f" ({indexed} of {total_docs} documents indexed)"
            if isinstance(indexed, int) and isinstance(total_docs, int)
            else ""
        )
        tails.append(
            f"Index coverage is incomplete{detail}; the result is not "
            "corpus-wide complete."
        )
    if not tails and isinstance(hint, str) and hint:
        tails.append(f"The result is incomplete—{hint}.")
    if not tails:
        return None
    return f"{head} {' '.join(tails)}"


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
    book_sources: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    source_materials: Mapping[str, str | None] = field(default_factory=dict)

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
            "book_sources": {
                sid: dict(data) for sid, data in sorted(self.book_sources.items())
            },
            "source_materials": {
                sid: mat for sid, mat in sorted(self.source_materials.items())
            },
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
        book_sources_raw = value.get("book_sources")
        if not isinstance(book_sources_raw, dict):
            return None
        book_sources: dict[str, Mapping[str, object]] = {}
        for sid, data in book_sources_raw.items():
            if not isinstance(sid, str) or not isinstance(data, Mapping):
                return None
            book_sources[sid] = dict(cast("Mapping[str, object]", data))
        source_materials_raw = value.get("source_materials")
        if not isinstance(source_materials_raw, dict):
            return None
        source_materials: dict[str, str | None] = {}
        for sid, mat in source_materials_raw.items():
            if not isinstance(sid, str) or (mat is not None and not isinstance(mat, str)):
                return None
            source_materials[sid] = mat
        return cls(
            concepts=concepts,
            units=units,
            modules=modules,
            sources=sources,
            source_claims=source_claims,
            bibliography=bibliography,
            bindings_by_sha=bindings,
            route_sha_to_path=routes,
            book_sources=book_sources,
            source_materials=source_materials,
        )


