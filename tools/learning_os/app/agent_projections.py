"""Pure agent-facing projections and deterministic note-section utilities.

All functions in this module are pure over already-loaded payloads or note text:
no filesystem I/O, no clock reads, no canonical writes, and no mutation of input
mappings.  Every selective projection explicitly declares omitted fields and its
1-call expansion command so callers never confuse selective disclosure with
lossless normalization.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from learning_os.store.materials.record_sections import extract_note_beliefs

AGENT_DOSSIER_CONTRACT = "unit-dossier-agent-v1"
AGENT_NOTE_CONTENT_SEARCH_CONTRACT = "note-content-search-agent-v1"
AGENT_RECORD_SEARCH_CONTRACT = "record-search-agent-v1"
NOTE_SECTION_READ_CONTRACT = "note-section-read-v1"
NOTE_TOC_CONTRACT = "note-toc-v1"

_FRONTMATTER_RE = re.compile(r"^---\r?\n.*?\r?\n---\r?\n?", re.S)
_HEADING_RE = re.compile(r"^(#{1,4})[ \t]+(.+?)[ \t]*$", re.M)
_FENCE_RE = re.compile(r"```.*?```", re.S)
_TOKEN_RE = re.compile(r"[A-Za-zÄÖÜäöüß0-9]+(?:-[A-Za-zÄÖÜäöüß0-9]+)?")
_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "by", "can", "do", "does",
    "for", "from", "has", "have", "how", "in", "into", "is", "it", "its", "of",
    "on", "or", "that", "the", "their", "them", "there", "these", "this", "those",
    "to", "was", "we", "were", "what", "when", "where", "which", "who", "why",
    "with", "you", "your", "der", "die", "das", "und", "ein", "eine", "einer",
    "einem", "einen", "von", "zu", "mit", "auf", "für", "ist", "sind", "im",
})


def _summarize_module_sources(
    source_map: Mapping[str, object],
    unit_id: str,
) -> list[dict[str, object]]:
    """Summarize module sources without embedding other units' full route dicts."""
    raw_sources = source_map.get("sources")
    if not isinstance(raw_sources, list):
        return []
    summarized: list[dict[str, object]] = []
    for raw in raw_sources:
        if not isinstance(raw, Mapping):
            continue
        entry: dict[str, object] = {}
        for key in ("source_id", "role", "priority", "when", "why"):
            if key in raw and raw[key] not in (None, ""):
                entry[key] = raw[key]
        unit_routes = raw.get("unit_routes")
        if isinstance(unit_routes, list) and unit_routes:
            if isinstance(unit_routes[0], str):
                entry["applies_to_unit"] = unit_id in unit_routes
                entry["module_units_count"] = len(unit_routes)
            elif isinstance(unit_routes[0], Mapping):
                entry["applies_to_unit"] = any(
                    isinstance(row, Mapping) and row.get("unit_id") == unit_id
                    for row in unit_routes
                )
                entry["module_routes_count"] = len(unit_routes)
        summarized.append(entry)
    return summarized


def agent_dossier_payload(
    payload: Mapping[str, object],
    *,
    include_evidence: bool = False,
    include_source_map: bool = False,
) -> dict[str, object]:
    """Re-shape ``unit-dossier`` into a structured, unit-first agent projection.

    Preserves ``snapshot_id``, ``unit_id``, ``module_id``, ``key``, all six
    dependency ``hashes``, ``claims``, full ``knowledge_map``, and full unit
    ``routes`` (every route attribute intact).  By default strips other units'
    embedded route dicts from ``source-map`` and omits the bulk ``evidence``
    locator-to-digest map while explicitly declaring every omission and its
    exact 1-call expansion command.
    """
    unit_id = str(payload["unit_id"])
    content = cast("Mapping[str, object]", payload.get("content") or {})
    hashes = cast("Mapping[str, str]", payload.get("hashes") or {})
    source_map = content.get("source-map")
    omitted: list[str] = []

    out: dict[str, object] = {
        "schema_version": 1,
        "contract": AGENT_DOSSIER_CONTRACT,
        "snapshot_id": payload["snapshot_id"],
        "unit_id": unit_id,
        "module_id": payload["module_id"],
        "key": payload["key"],
        "hashes": dict(hashes),
        "served_from_cache": payload.get("served_from_cache", False),
        "evidence_files": payload.get("evidence_files", 0),
        "claims": payload.get("claims"),
        "knowledge_map": content.get("knowledge-map", {}),
        "routes": content.get("routes", []),
        "contracts": content.get("contracts", {}),
    }

    if include_source_map:
        out["source_map_mode"] = "full"
        out["source_map"] = source_map if isinstance(source_map, Mapping) else {}
    else:
        omitted.append("source_map.other_unit_routes")
        out["source_map_mode"] = "unit-summary"
        all_mod_sources = (
            _summarize_module_sources(source_map, unit_id)
            if isinstance(source_map, Mapping) else []
        )
        # Keep sources applying to this unit (or all if the module has no unit_routes markers)
        applicable = [s for s in all_mod_sources if s.get("applies_to_unit") is not False]
        other_count = len(all_mod_sources) - len(applicable)
        out["module_sources"] = applicable
        if other_count > 0:
            omitted.append("source_map.other_unit_sources")
            out["other_module_sources_count"] = other_count
        out["expand_source_map"] = f"dossier {unit_id} --projection agent --include-source-map"

    if include_evidence:
        out["evidence_omitted"] = False
        out["evidence"] = content.get("evidence", {})
    else:
        omitted.append("evidence")
        out["evidence_omitted"] = True
        if "evidence" in hashes:
            out["evidence_sha256"] = hashes["evidence"]
        out["expand_evidence"] = f"dossier {unit_id} --projection agent --include-evidence"

    out["representation"] = "lossless-normalized" if not omitted else "selective-dossier"
    out["omitted_fields"] = omitted
    return out


def agent_note_content_search_payload(
    payload: Mapping[str, object],
    *,
    raw_terms: Sequence[str] = (),
    term_hits: Sequence[int] | None = None,
    closest_section_indices: Mapping[tuple[str, str], int] | None = None,
) -> dict[str, object]:
    """Re-shape ``note-content-search`` for agents without changing literal-AND semantics.

    Preserves ``snapshot_id``, ``total``, ``next_offset``, and all matched items.
    When ``total == 0``, surfaces structured per-term hit counts, an explicit
    literal-AND explanation and routing hint, and bounded ``closest`` section
    pointers (with exact ``section_index`` when resolved) so agents can jump
    directly to ``note-read NOTE_ID --section IDX``.
    """
    total = int(cast(int, payload.get("total", 0)))
    out: dict[str, object] = {
        "schema_version": 1,
        "contract": AGENT_NOTE_CONTENT_SEARCH_CONTRACT,
        "representation": "lossless-normalized" if total > 0 else "guided-empty",
        "snapshot_id": payload["snapshot_id"],
        "total": total,
        "next_offset": payload.get("next_offset"),
        "items": payload.get("items", []),
    }
    if "expand" in payload:
        out["expand"] = payload["expand"]
    if total == 0:
        out["reason"] = "literal_and_no_match"
        out["routing_hint"] = (
            "search --content requires every query term literally in one note; "
            "retry with fewer exact terms or use material-search, which finds "
            "notes and PDF pages by words and by meaning"
        )
        if term_hits is not None and len(term_hits) == len(raw_terms):
            out["term_hits"] = {
                term: int(count) for term, count in zip(raw_terms, term_hits, strict=True)
            }
    raw_closest = payload.get("closest")
    if isinstance(raw_closest, list) and raw_closest:
        compact_closest: list[dict[str, object]] = []
        for row in raw_closest:
            if not isinstance(row, Mapping):
                continue
            note_id = str(row.get("id") or "")
            section_name = str(row.get("section") or "")
            item: dict[str, object] = {
                "id": note_id,
                "title": row.get("title"),
                "section": section_name,
                "text": str(row.get("text") or "")[:240],
            }
            if closest_section_indices is not None:
                idx = closest_section_indices.get((note_id, section_name))
                if idx is not None:
                    item["section_index"] = idx
                    item["read_command"] = f"note-read {note_id} --section {idx}"
            compact_closest.append(item)
        out["closest"] = compact_closest
    return out


def agent_record_search_payload(
    payload: object,
    *,
    snapshot_id: str,
) -> dict[str, object]:
    """Wrap metadata record search results in a normalized agent-facing envelope."""
    if isinstance(payload, Mapping):
        items = payload.get("items", [])
        out: dict[str, object] = {
            "schema_version": 1,
            "contract": AGENT_RECORD_SEARCH_CONTRACT,
            "representation": "lossless-normalized",
            "snapshot_id": payload.get("snapshot_id", snapshot_id),
            "total": payload.get("total", len(items) if isinstance(items, list) else 0),
            "next_offset": payload.get("next_offset"),
            "items": items,
        }
        if "expand" in payload:
            out["expand"] = payload["expand"]
        return out
    items_list = list(payload) if isinstance(payload, list) else []
    return {
        "schema_version": 1,
        "contract": AGENT_RECORD_SEARCH_CONTRACT,
        "representation": "lossless-normalized",
        "snapshot_id": snapshot_id,
        "total": len(items_list),
        "next_offset": None,
        "items": items_list,
    }


# ---------------------------------------------------------------------------
# Phase 3: Deterministic Note Heading Sections & Retrieval-Time Selection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoteHeadingSection:
    """One exact heading-delimited section of a canonical note."""

    index: int
    level: int
    heading: str
    heading_path: str
    start_char: int
    end_char: int
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    text: str
    section_sha256: str

    def toc_entry(self) -> dict[str, object]:
        return {
            "index": self.index,
            "level": self.level,
            "heading": self.heading,
            "heading_path": self.heading_path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "start_byte": self.start_byte,
            "end_byte": self.end_byte,
            "bytes": self.end_byte - self.start_byte,
            "section_sha256": self.section_sha256,
        }

    def toc_outline_line(self) -> str:
        """Compact single-line outline entry for inline TOC inside ``note-section-read-v1``."""
        prefix = "#" * max(1, self.level) if self.level > 0 else "§"
        return (
            f"{self.index}:{prefix} {self.heading} "
            f"(L{self.start_line}-{self.end_line}, {self.end_byte - self.start_byte}B)"
        )

    def content_entry(self) -> dict[str, object]:
        return {
            "index": self.index,
            "heading_path": self.heading_path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "start_byte": self.start_byte,
            "end_byte": self.end_byte,
            "section_sha256": self.section_sha256,
            "text": self.text,
        }


def split_note_sections(content: str) -> tuple[str, list[NoteHeadingSection]]:
    """Split a canonical Markdown note into YAML frontmatter and exact heading sections.

    Every section's ``text`` is an exact verbatim substring of ``content``, with
    accurate 1-based line numbers, UTF-8 byte offsets, hierarchical heading path,
    and per-section SHA-256 digest.  Headings inside fenced code blocks are ignored.
    """
    fm_match = _FRONTMATTER_RE.match(content)
    frontmatter = fm_match.group(0) if fm_match else ""
    body_start = fm_match.end() if fm_match else 0
    body = content[body_start:]

    fences = [match.span() for match in _FENCE_RE.finditer(body)]
    heads = [
        (match.start(), len(match.group(1)), match.group(2).strip())
        for match in _HEADING_RE.finditer(body)
        if not any(f_start <= match.start() < f_end for f_start, f_end in fences)
    ]

    spans: list[tuple[int, int, int, str, str]] = []
    path_stack: list[tuple[int, str]] = []

    if not heads:
        if body.strip():
            spans.append((body_start, len(content), 0, "(body)", "(body)"))
    else:
        if heads[0][0] > 0 and body[:heads[0][0]].strip():
            spans.append((body_start, body_start + heads[0][0], 0, "(preamble)", "(preamble)"))
        for i, (h_start, level, title) in enumerate(heads):
            s_char = body_start + h_start
            e_char = body_start + (heads[i + 1][0] if i + 1 < len(heads) else len(body))
            path_stack = [(lvl, name) for lvl, name in path_stack if lvl < level]
            path_stack.append((level, title))
            heading_path = " > ".join(name for _lvl, name in path_stack)
            spans.append((s_char, e_char, level, title, heading_path))

    sections: list[NoteHeadingSection] = []
    for idx, (s_char, e_char, level, title, heading_path) in enumerate(spans):
        sec_text = content[s_char:e_char]
        start_line = content.count("\n", 0, s_char) + 1
        end_line = content.count("\n", 0, max(s_char, e_char - 1)) + 1
        start_byte = len(content[:s_char].encode("utf-8"))
        end_byte = start_byte + len(sec_text.encode("utf-8"))
        sec_sha = "sha256:" + hashlib.sha256(sec_text.encode("utf-8")).hexdigest()
        sections.append(NoteHeadingSection(
            index=idx,
            level=level,
            heading=title,
            heading_path=heading_path,
            start_char=s_char,
            end_char=e_char,
            start_line=start_line,
            end_line=end_line,
            start_byte=start_byte,
            end_byte=end_byte,
            text=sec_text,
            section_sha256=sec_sha,
        ))
    return frontmatter, sections


def resolve_heading_to_section_index(content: str, heading_query: str) -> int | None:
    """Resolve a heading path or title (e.g. from ``closest``) to a section index."""
    if not heading_query.strip():
        return None
    _fm, sections = split_note_sections(content)
    needle = heading_query.strip().casefold()
    for sec in sections:
        if sec.heading_path.casefold() == needle or sec.heading.casefold() == needle:
            return sec.index
    for sec in sections:
        if needle in sec.heading_path.casefold() or needle in sec.heading.casefold():
            return sec.index
    return None


def _tokenize(passage: str) -> list[str]:
    out: list[str] = []
    for raw in _TOKEN_RE.findall(passage.casefold()):
        parts = [raw]
        if "-" in raw:
            parts.extend(part for part in raw.split("-") if len(part) >= 2)
        for tok in parts:
            if len(tok) >= 2 and tok not in _STOPWORDS:
                out.append(tok)
    return out


def rank_note_sections_for_query(
    sections: Sequence[NoteHeadingSection],
    query: str,
    *,
    top_k: int = 2,
) -> list[int]:
    """Retrieval-time BM25 section selector using ONLY the query and note sections.

    Pure, deterministic, zero hindsight.  Heading matches receive a 2.5x boost
    over body matches.  Returns up to ``top_k`` section indices sorted by
    document order; returns ``[0]`` if no section matches any query token.
    """
    q_terms = list(dict.fromkeys(_tokenize(query)))
    if not sections:
        return []
    if not q_terms:
        return [0]

    body_counts = [Counter(_tokenize(sec.text)) for sec in sections]
    head_counts = [Counter(_tokenize(sec.heading_path)) for sec in sections]
    lengths = [max(1, c.total()) for c in body_counts]
    avg_len = sum(lengths) / len(lengths)
    n_docs = len(sections)
    df: Counter[str] = Counter()
    for bc, hc in zip(body_counts, head_counts, strict=True):
        for term in set(bc) | set(hc):
            df[term] += 1

    scored: list[tuple[float, int]] = []
    for idx, (bc, hc, doc_len) in enumerate(
        zip(body_counts, head_counts, lengths, strict=True)
    ):
        sec = sections[idx]
        # Skip short transition/container headings (<300 B) that immediately precede
        # deeper child subsections: their heading text is already inherited via
        # heading_path on every child, so spending a top-k slot on a stub wastes budget.
        is_stub_parent = (
            (sec.end_byte - sec.start_byte) < 300
            and idx + 1 < n_docs
            and sections[idx + 1].level > sec.level
        )
        if is_stub_parent:
            continue
        score = 0.0
        for term in q_terms:
            tf = bc.get(term, 0) + 2.5 * hc.get(term, 0)
            if tf <= 0:
                continue
            idf = math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5))
            denom = tf + 1.2 * (0.25 + 0.75 * (doc_len / avg_len))
            score += idf * (tf * 2.2) / denom
        if score > 0.0:
            scored.append((score, idx))

    if not scored:
        return [0]
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    chosen = sorted(idx for _score, idx in scored[:max(1, top_k)])
    return chosen


def parse_section_spec(
    sections: Sequence[NoteHeadingSection],
    spec: str,
) -> list[int]:
    """Parse ``--section`` spec (integer index, comma-separated indices, or heading match)."""
    clean = spec.strip()
    if not clean:
        raise ValueError("section selector must be nonempty")
    parts = [part.strip() for part in clean.split(",") if part.strip()]
    if parts and all(part.isdigit() for part in parts):
        indices: list[int] = []
        for part in parts:
            idx = int(part)
            if idx < 0 or idx >= len(sections):
                raise ValueError(
                    f"section index {idx} out of range (note has {len(sections)} sections: 0..{max(0, len(sections) - 1)})"
                )
            if idx not in indices:
                indices.append(idx)
        return sorted(indices)
    needle = clean.casefold()
    exact = [
        sec.index for sec in sections
        if sec.heading.casefold() == needle or sec.heading_path.casefold() == needle
    ]
    if exact:
        return exact
    partial = [
        sec.index for sec in sections
        if needle in sec.heading.casefold() or needle in sec.heading_path.casefold()
    ]
    if partial:
        return partial
    available = ", ".join(f"{sec.index}:{sec.heading}" for sec in sections[:10])
    raise ValueError(f"no section matched {spec!r} (available: {available})")


def build_note_toc_payload(
    *,
    snapshot_id: str,
    note_id: str,
    path: str,
    content_sha256: str,
    content: str,
) -> dict[str, object]:
    """Build a prose-light note TOC packet with beliefs preamble and exact section bounds."""
    fm, sections = split_note_sections(content)
    body = content[len(fm):] if fm else content
    shows, needs, leaves_out = extract_note_beliefs(body)
    beliefs: dict[str, str] = {}
    if shows:
        beliefs["shows"] = shows
    if needs:
        beliefs["needs"] = needs
    if leaves_out:
        beliefs["leaves_out"] = leaves_out
    return {
        "schema_version": 1,
        "contract": NOTE_TOC_CONTRACT,
        "snapshot_id": snapshot_id,
        "note_id": note_id,
        "path": path,
        "content_sha256": content_sha256,
        "total_chars": len(content),
        "total_bytes": len(content.encode("utf-8")),
        "frontmatter_bytes": len(fm.encode("utf-8")),
        "beliefs": beliefs,
        "sections_total": len(sections),
        "toc": [sec.toc_entry() for sec in sections],
        "expand": {
            "section": f"note-read {note_id} --section <index> --expected-snapshot {snapshot_id}",
            "full": f"note-read {note_id} --expected-snapshot {snapshot_id}",
        },
    }


def build_note_section_payload(
    *,
    snapshot_id: str,
    note_id: str,
    path: str,
    content_sha256: str,
    content: str,
    selected_indices: Sequence[int],
    context_sections: int = 0,
    include_preamble: bool = True,
    omit_frontmatter: bool = True,
    selection_basis: str = "explicit-section",
    query: str | None = None,
) -> dict[str, object]:
    """Build a compact section-selective note read with exact provenance, TOC, and expansion."""
    fm, sections = split_note_sections(content)
    chosen: set[int] = set()
    for idx in selected_indices:
        if 0 <= idx < len(sections):
            chosen.add(idx)
            for delta in range(1, context_sections + 1):
                if idx - delta >= 0:
                    chosen.add(idx - delta)
                if idx + delta < len(sections):
                    chosen.add(idx + delta)
    # Include a compact top-level preamble (<=600 B) automatically; larger preambles
    # remain directly addressable as section 0 in the inline TOC while `beliefs`
    # always conveys shows/needs/leaves_out framing without duplicating 1.5-2 KB.
    if (
        include_preamble
        and sections
        and sections[0].level <= 1
        and (sections[0].end_byte - sections[0].start_byte) <= 600
    ):
        chosen.add(0)
    ordered_indices = sorted(chosen)
    selected_rows = [sections[idx].content_entry() for idx in ordered_indices]
    body = content[len(fm):] if fm else content
    shows, needs, leaves_out = extract_note_beliefs(body)
    beliefs: dict[str, str] = {}
    if shows:
        beliefs["shows"] = shows
    if needs:
        beliefs["needs"] = needs
    if leaves_out:
        beliefs["leaves_out"] = leaves_out
    out: dict[str, object] = {
        "schema_version": 1,
        "contract": NOTE_SECTION_READ_CONTRACT,
        "representation": "selective-sections",
        "selection_basis": selection_basis,
        "snapshot_id": snapshot_id,
        "note_id": note_id,
        "path": path,
        "content_sha256": content_sha256,
        "total_bytes": len(content.encode("utf-8")),
        "frontmatter_omitted": bool(omit_frontmatter and fm),
        "frontmatter_bytes": len(fm.encode("utf-8")),
        "sections_total": len(sections),
        "sections_returned": ordered_indices,
        "toc": [sec.toc_outline_line() for sec in sections],
        "sections": selected_rows,
        "expand": f"note-read {note_id} --section <idx> [--context-sections N] (omit --section for full)",
    }
    if beliefs:
        out["beliefs"] = beliefs
    if query is not None:
        out["query"] = query
    if not omit_frontmatter and fm:
        out["frontmatter"] = fm
    return out


def strip_note_frontmatter(content: str) -> tuple[str, int]:
    """Return ``(body_without_frontmatter, frontmatter_bytes)``."""
    fm_match = _FRONTMATTER_RE.match(content)
    if fm_match is None:
        return content, 0
    fm = fm_match.group(0)
    return content[fm_match.end():], len(fm.encode("utf-8"))
