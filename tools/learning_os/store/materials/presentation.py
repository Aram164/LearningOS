"""Evidence-reading projections of completed material search and span answers.

Retrieval is unchanged: this module only re-shapes the answer an operation
already computed. ``material-search-v1`` stays the default shape and the one
every existing consumer validates; ``--compact`` selects
``material-search-compact-v1``, which keeps what an agent needs to judge
coverage and open the evidence (scope, coverage, freshness, structure
coverage, the semantic disclosure, continuation digest), and drops navigation
bookkeeping it can re-derive (curriculum bindings, route references,
matched-page lists, block annotations, per-hit digest duplicates).

Nothing here decides relevance, and nothing here may drop contextual content
the caller asked for: study cards and the study summary travel through
unchanged when the session attached them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

COMPACT_CONTRACT = "material-search-compact-v1"
COMPACT_SPAN_CONTRACT = "material-span-compact-v1"
COMPACT_STUDY_SPAN_CONTRACT = "material-study-span-compact-v1"

_SPAN_FIELDS = (
    "schema_version", "snapshot_id", "unit_id", "module_id", "route_id", "source_id",
    "material", "locator", "url", "availability", "next_action",
    "completeness",
)
_SPAN_ITEM_FIELDS = (
    "format", "file_sha256", "extraction", "reason",
    "excerpt", "excerpt_truncated", "excerpt_omitted", "pages", "page_total",
    "pages_delivered", "pages_partially_delivered", "pages_unreadable", "pages_undecoded", "excerpt_complete",
    "cached_text_fallback",
    "glyph_advisory",
    "requested_pages", "pages_outside_file", "pages_unselected",
    "layout_extraction", "layout_text", "layout_truncated",
    "layout_pages_delivered", "layout_pages_partially_delivered", "layout_pages_unreadable",
    "inspected_range", "inspected_range_unit", "open_url",
)


def material_open_url(digest: str, page: int) -> str:
    """Return an Obsidian deep link pinning exact file bytes and 1-based page."""
    return f"obsidian://learningos-material?sha256={digest.removeprefix('sha256:')}&page={page}"

#: List-valued coverage fields the compact form reports as counts.
_COVERAGE_COUNTS = (
    "documents_without_text",
    "excluded_cache_entries",
    "unindexed_route_materials",
)


def compact_coverage(answer: Mapping[str, object]) -> dict[str, object] | None:
    """Coverage totals and ``scope_complete``, with list members counted."""
    coverage = answer.get("coverage")
    if not isinstance(coverage, Mapping) or not coverage:
        return None
    return {
        **{key: coverage[key] for key in (
            "documents_indexed", "documents_total", "pages_indexed", "pages_total",
            "pages_without_text", "scope_complete",
        )},
        **{key: len(cast("list[object]", coverage[key])) for key in _COVERAGE_COUNTS},
    }


def compact_freshness(answer: Mapping[str, object]) -> dict[str, object] | None:
    """Freshness as a verdict plus a count, never a changed-digest list."""
    freshness = answer.get("freshness")
    if not isinstance(freshness, Mapping):
        return None
    return {
        "matches_text_cache": freshness["matches_text_cache"],
        "changed_documents": len(cast("list[str]", freshness["changed_shas"])),
    }


def compact_section(section: object) -> dict[str, object] | None:
    """A section's title and page bounds; never its outline path or level."""
    if not isinstance(section, Mapping):
        return None
    return {
        "title": section["title"],
        "start_page": section["start_page"],
        "end_page": section["end_page"],
    }


def compact_hit(hit: Mapping[str, object]) -> dict[str, object]:
    """One hit as a place to read, with the digest-pinned way to open it."""
    out: dict[str, object] = {
        "rank": hit["rank"],
        "page": hit["page"],
        "material": hit["material"],
        "title": hit["title"],
        "bibliographic": hit.get("bibliographic"),
        "snippet": hit["snippet"],
        "span_pages": hit["span_pages"],
        "section": compact_section(hit.get("section")),
        "unsectioned": hit.get("unsectioned"),
        "channels": hit["channels"],
        "material_reference": hit.get("material_reference"),
    }
    if "cards" in hit:
        # A study session asked for these; dropping them would change the
        # answer, not just its size.
        out["cards"] = hit["cards"]
    return out


def compact_search_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Re-shape one ``material-search-v1`` payload as its compact contract.

    Ordered hits, material identity and physical hit pages are the full
    answer's, in the same order: this is a presentation change, never a
    second search.
    """
    status = str(payload.get("status", ""))
    out: dict[str, object] = {
        "schema_version": 1,
        "contract": COMPACT_CONTRACT,
        "snapshot_id": payload["snapshot_id"],
        "status": status,
        "query": payload["query"],
        "has_more": payload["has_more"],
    }
    hits = cast("list[Mapping[str, object]]", payload.get("hits") or [])
    out["hits"] = [compact_hit(hit) for hit in hits]
    if "study" in payload:
        out["study"] = payload["study"]
    for key in ("pages_only", "leads", "lead_mode", "associative", "complementary_leads"):
        if key in payload:
            out[key] = payload[key]
    completeness = payload.get("completeness")
    if isinstance(completeness, Mapping):
        # The shared builder's object travels verbatim: every property and
        # UI projection must agree on scope/window/truncation/continuation.
        out["completeness"] = dict(completeness)
    semantic = payload.get("semantic")
    if status != "ok":
        out["reason"] = payload.get("reason")
        out["message"] = payload.get("message")
        if semantic is not None:
            out["semantic"] = semantic
        return out
    retrieval_mode = payload.get("retrieval_mode", "lexical")
    # The requested mode is what separates a fallback from a plain lexical
    # answer; ``semantic`` carries it only when a dense mode was asked for.
    requested = (
        semantic.get("requested_mode")
        if isinstance(semantic, Mapping) and semantic.get("requested_mode")
        else retrieval_mode
    )
    out["retrieval_mode"] = retrieval_mode
    out["requested_mode"] = requested
    out["semantic_index_status"] = payload.get("semantic_index_status", "not-requested")
    if semantic is not None:
        out["semantic"] = semantic
    out["freshness"] = compact_freshness(payload)
    out["coverage"] = compact_coverage(payload)
    out["structure_coverage"] = payload.get("structure_coverage")
    if payload.get("scope") is not None:
        # Scope is coverage evidence, not navigation detail.
        out["scope"] = payload["scope"]
    out["expansion"] = payload.get("expansion")
    out["scan_truncated"] = payload.get("scan_truncated", False)
    out["observations_sha256"] = payload.get("observations_sha256")
    return out


def compact_span_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Keep the exact file identity, delivered text, and extraction disclosures."""
    spans = []
    for entry in cast("list[Mapping[str, object]]", payload["spans"]):
        binding = cast("Mapping[str, object]", entry["binding"])
        spans.append({
            "material": binding["material"],
            **{key: entry[key] for key in _SPAN_ITEM_FIELDS if key in entry},
        })
    return {
        "contract": COMPACT_SPAN_CONTRACT,
        **{key: payload[key] for key in _SPAN_FIELDS if key in payload},
        "spans": spans,
    }
