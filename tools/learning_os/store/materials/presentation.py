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
AGENT_SEARCH_CONTRACT = "material-search-agent-v1"
AGENT_MEMORY_EXPLORE_CONTRACT = "material-memory-explore-agent-v1"
EVIDENCE_CARD_CONTRACT = "material-card-evidence-v1"
EVIDENCE_CARDS_CONTRACT = "material-cards-evidence-v1"

_ENHANCED_CARD_FIELDS = (
    "when_useful",
    "mechanisms",
    "assumptions",
    "distinctions",
    "common_traps",
    "logical_direction",
    "equation_sketches",
    "claims",
)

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


def _normalize_digest(raw: object) -> str:
    if not isinstance(raw, str) or not raw:
        return ""
    return raw if raw.startswith("sha256:") else f"sha256:{raw}"


def _compact_completeness(completeness: object) -> dict[str, object] | None:
    """Lossless compact completeness preserving every scope/continuation/coverage verdict.

    Omits default/redundant zero/false flags so a normal bounded window carries
    all non-default verdicts in ~85 bytes while preserving exact continuation
    offsets, known totals, truncation flags, and incomplete-coverage flags.
    """
    if not isinstance(completeness, Mapping):
        return None
    out: dict[str, object] = {}
    if "scope" in completeness:
        out["scope"] = completeness["scope"]
    window = completeness.get("window")
    if isinstance(window, Mapping):
        if window.get("offset"):
            out["offset"] = window["offset"]
        if "returned" in window:
            out["returned"] = window["returned"]
        if "limit" in window:
            out["limit"] = window["limit"]
    if completeness.get("total_hits_known") and completeness.get("total_hits") is not None:
        out["total_hits"] = completeness["total_hits"]
    for flag in ("has_more", "truncated", "scan_truncated", "continuation_required"):
        if completeness.get(flag):
            out[flag] = True
    if completeness.get("continuation_reason"):
        out["continuation_reason"] = completeness["continuation_reason"]
    reasons = completeness.get("continuation_reasons")
    if isinstance(reasons, list) and len(reasons) > 1:
        out["continuation_reasons"] = reasons
    cont = completeness.get("continuation")
    if isinstance(cont, Mapping) and cont.get("next_offset") is not None:
        out["next_offset"] = cont["next_offset"]
    if completeness.get("coverage_complete") is False:
        out["coverage_complete"] = False
    if completeness.get("evidence_complete") is True:
        out["evidence_complete"] = True
    return out


def _compact_coverage_tight(answer: Mapping[str, object]) -> dict[str, object] | None:
    """Lossless compact coverage: ratio strings plus nonzero gap counts only."""
    cov = compact_coverage(answer)
    if cov is None:
        return None
    out: dict[str, object] = {
        "docs": f"{cov['documents_indexed']}/{cov['documents_total']}",
        "pages": f"{cov['pages_indexed']}/{cov['pages_total']}",
        "scope_complete": cov["scope_complete"],
    }
    for key in (
        "pages_without_text", "documents_without_text",
        "excluded_cache_entries", "unindexed_route_materials",
    ):
        val = cov.get(key)
        if isinstance(val, int) and val > 0:
            out[key] = val
    return out


def _compact_freshness_tight(answer: Mapping[str, object]) -> object:
    """Lossless compact freshness: ``True`` when clean, detailed dict when stale."""
    fresh = compact_freshness(answer)
    if fresh is None:
        return None
    if fresh.get("matches_text_cache") is True and fresh.get("changed_documents") == 0:
        return True
    return fresh


def _compact_scope_tight(scope: object) -> dict[str, object] | None:
    """Compact scope summary preserving filter identity and document counts."""
    if not isinstance(scope, Mapping) or not scope:
        return None
    out: dict[str, object] = {}
    for key in ("unit", "module", "source", "material", "documents_in_scope", "documents_indexed", "scope_complete"):
        val = scope.get(key)
        if val not in (None, "", [], {}):
            out[key] = val
    return out or None


def _compact_section_label(section: object) -> str | None:
    """Compact ``"Title (start-end)"`` string preserving title and exact page bounds."""
    if not isinstance(section, Mapping):
        return None
    title = section.get("title")
    if not isinstance(title, str) or not title:
        return None
    start = section.get("start_page")
    end = section.get("end_page")
    if isinstance(start, int) and isinstance(end, int):
        return f"{title} ({start}-{end})"
    return title


def _normalize_attached_card(card: Mapping[str, object]) -> dict[str, object]:
    """Normalize an embedded hit card without repeating source path/digest already on ``src``."""
    out: dict[str, object] = {
        "card": card["card"],
        "v": card["version"],
        "pages": card["pages"],
        "paraphrase": card["paraphrase"],
        "review": card.get("review", "unreviewed"),
    }
    kinds = card.get("kinds")
    if isinstance(kinds, list) and kinds:
        out["kinds"] = kinds
    concepts = card.get("concepts")
    if isinstance(concepts, list) and concepts:
        out["concepts"] = concepts
    dangling = card.get("dangling_concepts")
    if isinstance(dangling, list) and dangling:
        out["dangling_concepts"] = dangling
    if card.get("paraphrase_truncated"):
        out["paraphrase_truncated"] = True
    ptr_labels = card.get("pointer_labels")
    if isinstance(ptr_labels, list) and ptr_labels:
        out["pointer_labels"] = ptr_labels
        ptrs_total = card.get("pointers_total")
        if isinstance(ptrs_total, int) and not isinstance(ptrs_total, bool) and ptrs_total > len(ptr_labels):
            out["pointers_total"] = ptrs_total
    if card.get("supersedes") is not None:
        out["supersedes"] = card["supersedes"]
    for field_name in _ENHANCED_CARD_FIELDS:
        if field_name in card and card[field_name] not in (None, "", [], {}):
            out[field_name] = card[field_name]
    return out


def _intern_lead_source(
    sha_raw: object,
    sources: dict[str, dict[str, object]],
    by_digest: dict[str, str],
) -> str | None:
    """Intern a lead's full SHA-256 digest into the shared ``sources`` map (never truncating)."""
    digest = _normalize_digest(sha_raw)
    if not digest:
        return None
    existing = by_digest.get(digest)
    if existing is not None:
        return existing
    sid = f"S{len(sources) + 1}"
    sources[sid] = {"sha256": digest}
    by_digest[digest] = sid
    return sid


def _normalize_lead(
    lead: Mapping[str, object],
    sources: dict[str, dict[str, object]],
    by_digest: dict[str, str],
    *,
    kind: str,
) -> dict[str, object]:
    """Normalize a T1/associative/complementary lead, interning full source digests."""
    out: dict[str, object] = {
        "id": lead["id"],
        "origin": lead["origin"],
        "review": lead.get("review", "lead"),
    }
    if lead.get("version") is not None:
        out["v"] = lead["version"]
    src_id = _intern_lead_source(lead.get("source_sha256"), sources, by_digest)
    if src_id is not None:
        out["src"] = src_id
    if lead.get("start") is not None:
        out["pages"] = (
            f"{lead['start']}-{lead['end']}"
            if lead.get("end") not in (None, lead["start"])
            else str(lead["start"])
        )
    if lead.get("section") is not None:
        out["section"] = lead["section"]
    if kind == "associative":
        for key in ("edge_families", "connected_via", "via_seed"):
            if lead.get(key) not in (None, [], {}):
                out[key] = lead[key]
    elif kind == "complementary":
        for key in ("label", "basis"):
            if lead.get(key) not in (None, [], {}):
                out[key] = lead[key]
    return out


def agent_search_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Re-shape ``material-search-v1`` into a normalized, source-interned agent projection.

    Strictly separates lossless normalization (shared ``sources`` dictionary
    with full SHA-256 digests, deduplicated bibliographic/unit metadata,
    non-redundant hit keys) from explicitly declared machine-field omissions
    (per-hit route/block annotations, verbose completeness prose notice).
    Preserves ``snapshot_id``, continuation tokens, coverage/freshness verdicts,
    all hits in identical order, all snippets, all attached study cards, and
    full digests for every hit and lead.
    """
    status = str(payload.get("status", ""))
    sources: dict[str, dict[str, object]] = {}
    key_to_sid: dict[tuple[str, str], str] = {}
    digest_to_sid: dict[str, str] = {}

    def intern_hit_source(hit: Mapping[str, object]) -> str:
        mat = str(hit.get("material") or "")
        digest = _normalize_digest(hit.get("sha256") or hit.get("file_sha256"))
        key = (mat, digest)
        existing = key_to_sid.get(key)
        if existing is not None:
            return existing
        sid = f"S{len(sources) + 1}"
        entry: dict[str, object] = {"material": mat, "sha256": digest}
        ref = hit.get("material_reference")
        if isinstance(ref, Mapping) and ref.get("file_sha256") == digest:
            entry["verified_material"] = ref.get("material")
        if hit.get("title"):
            entry["title"] = hit["title"]
        if hit.get("material_binding"):
            entry["material_binding"] = hit["material_binding"]
        bib = hit.get("bibliographic")
        if isinstance(bib, Mapping):
            if bib.get("source_ids"):
                entry["source_ids"] = bib["source_ids"]
            for bib_key in ("authors", "year", "organization"):
                if bib.get(bib_key) not in (None, "", []):
                    entry[bib_key] = bib[bib_key]
        bindings = hit.get("bindings")
        if isinstance(bindings, list) and bindings:
            units = list(dict.fromkeys(
                str(row["unit"]) for row in bindings
                if isinstance(row, Mapping) and isinstance(row.get("unit"), str) and row.get("unit")
            ))
            if units:
                entry["units"] = units
        sources[sid] = entry
        key_to_sid[key] = sid
        if digest and digest not in digest_to_sid:
            digest_to_sid[digest] = sid
        return sid

    raw_hits = cast("list[Mapping[str, object]]", payload.get("hits") or [])
    norm_hits: list[dict[str, object]] = []
    for hit in raw_hits:
        sid = intern_hit_source(hit)
        page = hit.get("page")
        item: dict[str, object] = {
            "rank": hit["rank"],
            "src": sid,
            "page": page,
            "channels": hit["channels"],
            "snippet": hit["snippet"],
        }
        span_pages = hit.get("span_pages")
        if isinstance(span_pages, str) and span_pages and span_pages != f"pdf p. {page}":
            item["span_pages"] = span_pages
        sec_label = _compact_section_label(hit.get("section"))
        if sec_label is not None:
            item["section"] = sec_label
        if hit.get("machine_read"):
            item["machine_read"] = True
        if "cards" in hit:
            raw_cards = hit.get("cards")
            if isinstance(raw_cards, list) and raw_cards:
                item["cards"] = [
                    _normalize_attached_card(card)
                    for card in raw_cards
                    if isinstance(card, Mapping)
                ]
        norm_hits.append(item)

    out: dict[str, object] = {
        "schema_version": 1,
        "contract": AGENT_SEARCH_CONTRACT,
        "snapshot_id": payload["snapshot_id"],
        "status": status,
        "query": payload["query"],
        "has_more": payload["has_more"],
    }
    if payload.get("pages_only") is True:
        out["pages_only"] = True
    completeness = _compact_completeness(payload.get("completeness"))
    if completeness is not None:
        out["completeness"] = completeness
    if status != "ok":
        out["reason"] = payload.get("reason")
        out["message"] = payload.get("message")
        if payload.get("semantic") is not None:
            out["semantic"] = payload["semantic"]
        out["sources"] = sources
        out["hits"] = norm_hits
        return out

    semantic = payload.get("semantic")
    retrieval_mode = payload.get("retrieval_mode", "lexical")
    requested = (
        semantic.get("requested_mode")
        if isinstance(semantic, Mapping) and semantic.get("requested_mode")
        else retrieval_mode
    )
    out["retrieval_mode"] = retrieval_mode
    if requested != retrieval_mode:
        out["requested_mode"] = requested
    sem_status = payload.get("semantic_index_status", "not-requested")
    if sem_status != "not-requested":
        out["semantic_index_status"] = sem_status
    fresh = _compact_freshness_tight(payload)
    if fresh is not None:
        out["fresh"] = fresh
    cov = _compact_coverage_tight(payload)
    if cov is not None:
        out["coverage"] = cov
    tight_scope = _compact_scope_tight(payload.get("scope"))
    if tight_scope is not None:
        out["scope"] = tight_scope
    if payload.get("scan_truncated"):
        out["scan_truncated"] = True
    if payload.get("observations_sha256") is not None:
        out["observations_sha256"] = payload["observations_sha256"]
    study = payload.get("study")
    if isinstance(study, Mapping):
        study_out: dict[str, object] = {
            "cards": study.get("cards", 0),
            "disclosure": "cards_unreviewed;not_coverage_evidence",
        }
        if study.get("cards_unavailable"):
            study_out["cards_unavailable"] = study["cards_unavailable"]
        out["study"] = study_out
    if "lead_mode" in payload:
        out["lead_mode"] = payload["lead_mode"]
    has_any_leads = False
    raw_leads = payload.get("leads")
    if isinstance(raw_leads, list) and raw_leads:
        has_any_leads = True
        out["leads"] = [
            _normalize_lead(row, sources, digest_to_sid, kind="lead")
            for row in raw_leads if isinstance(row, Mapping)
        ]
    raw_assoc = payload.get("associative")
    if isinstance(raw_assoc, Mapping):
        assoc_nodes = raw_assoc.get("nodes")
        assoc_out: dict[str, object] = {"status": raw_assoc.get("status")}
        if raw_assoc.get("link_index_status") not in (None, "current"):
            assoc_out["link_index_status"] = raw_assoc["link_index_status"]
        if raw_assoc.get("reason") is not None:
            assoc_out["reason"] = raw_assoc["reason"]
        if raw_assoc.get("notice"):
            assoc_out["notice"] = raw_assoc["notice"]
        if isinstance(assoc_nodes, list) and assoc_nodes:
            has_any_leads = True
            assoc_out["nodes"] = [
                _normalize_lead(row, sources, digest_to_sid, kind="associative")
                for row in assoc_nodes if isinstance(row, Mapping)
            ]
        out["associative"] = assoc_out
    raw_comp = payload.get("complementary_leads")
    if isinstance(raw_comp, list) and raw_comp:
        has_any_leads = True
        out["complementary_leads"] = [
            _normalize_lead(row, sources, digest_to_sid, kind="complementary")
            for row in raw_comp if isinstance(row, Mapping)
        ]
    if has_any_leads:
        out["lead_disclosure"] = "leads_unverified;not_coverage_evidence"
    out["sources"] = sources
    out["hits"] = norm_hits
    return out


def agent_memory_explore_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Lossless source-interned agent projection of ``material-memory-explore-v1``.

    Preserves every card handle, version, range, concept list, trigger field,
    ALL pointers verbatim (never truncated), full SHA-256 digests in ``sources``,
    completeness, snapshot_id, and unreviewed disclosures.
    """
    sources: dict[str, dict[str, object]] = {}
    key_to_sid: dict[tuple[str, str], str] = {}
    norm_cards: list[dict[str, object]] = []
    for raw_card in cast("list[Mapping[str, object]]", payload.get("cards") or []):
        mat = str(raw_card.get("material") or "")
        digest = _normalize_digest(raw_card.get("recorded_source_digest"))
        key = (mat, digest)
        sid = key_to_sid.get(key)
        if sid is None:
            sid = f"S{len(sources) + 1}"
            entry: dict[str, object] = {"material": mat, "sha256": digest}
            if raw_card.get("page_total") is not None:
                entry["page_total"] = raw_card["page_total"]
            sources[sid] = entry
            key_to_sid[key] = sid
        item: dict[str, object] = {
            "card": raw_card["card"],
            "version": raw_card["version"],
            "src": sid,
            "handle": raw_card.get("handle"),
            "inspected_range": raw_card.get("inspected_range"),
            "kinds": raw_card.get("kinds", []),
            "concepts": raw_card.get("concepts", []),
            "pointers": raw_card.get("pointers", []),
            "matched_section": raw_card.get("matched_section"),
            "review": raw_card.get("review", "unreviewed"),
            "coverage_evidence": raw_card.get("coverage_evidence", False),
            "score": raw_card.get("score"),
            "reasons": raw_card.get("reasons"),
        }
        triggers = raw_card.get("trigger_fields_present")
        if isinstance(triggers, list) and triggers:
            item["trigger_fields_present"] = triggers
        if raw_card.get("claims_count"):
            item["claims_count"] = raw_card["claims_count"]
        if raw_card.get("supersedes") is not None:
            item["supersedes"] = raw_card["supersedes"]
        norm_cards.append(item)
    out: dict[str, object] = {
        "schema_version": 1,
        "contract": AGENT_MEMORY_EXPLORE_CONTRACT,
        "representation": "lossless-normalized",
        "snapshot_id": payload["snapshot_id"],
        "query": payload["query"],
        "mode": payload.get("mode"),
        "dense_used": payload.get("dense_used"),
        "store_status": payload.get("store_status"),
        "scope": payload.get("scope"),
        "cards_total_in_scope": payload.get("cards_total_in_scope"),
        "cards_without_indexed_source": payload.get("cards_without_indexed_source"),
        "completeness": _compact_completeness(payload.get("completeness")),
        "next_commands": payload.get("next_commands", []),
        "sources": sources,
        "cards": norm_cards,
    }
    return out


def _evidence_card_entry(
    card: Mapping[str, object],
    sources: dict[str, dict[str, object]],
    key_to_sid: dict[tuple[str, str, str], str],
) -> dict[str, object]:
    mat = str(card.get("material") or "")
    digest = _normalize_digest(card.get("file_sha256"))
    source_obj = card.get("source")
    src_status = (
        str(source_obj.get("status") or "unknown")
        if isinstance(source_obj, Mapping) else "unknown"
    )
    key = (mat, digest, src_status)
    sid = key_to_sid.get(key)
    if sid is None:
        sid = f"S{len(sources) + 1}"
        src_entry: dict[str, object] = {
            "material": mat,
            "file_sha256": digest,
            "source_status": src_status,
        }
        if isinstance(source_obj, Mapping) and source_obj.get("current_digest") not in (None, ""):
            cur = _normalize_digest(source_obj.get("current_digest"))
            if cur and cur != digest:
                src_entry["current_digest"] = cur
        sources[sid] = src_entry
        key_to_sid[key] = sid

    out: dict[str, object] = {
        "card": card["card"],
        "version": card["version"],
        "src": sid,
        "pages": card["pages"],
        "kinds": card["kinds"],
        "paraphrase": card["paraphrase"],
        "pointers": card.get("pointers", []),
        "concepts": card.get("concepts", []),
        "record_sha256": card["record_sha256"],
        "review": card.get("review", "unreviewed"),
        "coverage_evidence": card.get("coverage_evidence", False),
    }
    dangling = card.get("dangling_concepts")
    if isinstance(dangling, list) and dangling:
        out["dangling_concepts"] = dangling
    if card.get("supersedes") is not None:
        out["supersedes"] = card["supersedes"]
    for field_name in _ENHANCED_CARD_FIELDS:
        if field_name in card and card[field_name] not in (None, "", [], {}):
            out[field_name] = card[field_name]
    if "claim_statuses" in card:
        out["claim_statuses"] = card["claim_statuses"]
    return out


def evidence_card_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Evidence-oriented single-card projection preserving paraphrase and all pointers.

    Explicitly omits internal settlement and written bookkeeping; callers can
    request ``--projection full`` for the complete operational card record.
    """
    sources: dict[str, dict[str, object]] = {}
    key_to_sid: dict[tuple[str, str, str], str] = {}
    card = cast("Mapping[str, object]", payload["card"])
    projected = _evidence_card_entry(card, sources, key_to_sid)
    return {
        "schema_version": 1,
        "contract": EVIDENCE_CARD_CONTRACT,
        "projection": "evidence",
        "omitted_fields": ["settlement", "written"],
        "sources": sources,
        "card": projected,
    }


def evidence_cards_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Evidence-oriented batch card projection preserving paraphrases and all pointers.

    Hoists repeated source path/digest/status into ``sources``, drops redundant
    unpinned ``selector`` echoes, and explicitly declares omitted ``settlement``
    and ``written`` bookkeeping.
    """
    sources: dict[str, dict[str, object]] = {}
    key_to_sid: dict[tuple[str, str, str], str] = {}
    items: list[dict[str, object]] = []
    for row in cast("list[Mapping[str, object]]", payload["results"]):
        card = cast("Mapping[str, object]", row["card"])
        selector = cast("Mapping[str, object]", row["selector"])
        projected = _evidence_card_entry(card, sources, key_to_sid)
        entry: dict[str, object] = {"index": row["index"], "card": projected}
        # Preserve selector whenever exact version or file_sha256 was explicitly pinned.
        if "version" in selector or "file_sha256" in selector or selector.get("card") != card.get("card"):
            entry["selector"] = dict(selector)
        items.append(entry)
    return {
        "schema_version": 1,
        "contract": EVIDENCE_CARDS_CONTRACT,
        "projection": "evidence",
        "omitted_fields": ["settlement", "written"],
        "count": len(items),
        "sources": sources,
        "results": items,
    }
