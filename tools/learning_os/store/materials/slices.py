"""Bounded readable slices of exact route material for AI-action bundles.

``unit.compare-materials`` must judge the material itself, not its metadata:
``contribution``, ``assumptions``, ``notation``, ``exercise_value``,
``best_for`` and ``limitations`` cannot be evidenced from a locator string.
This module resolves every deep-review route to its exact local files (one
shared rule, via ``materials_resolution``) and extracts a bounded,
citable text slice per file — at most ``MAX_SLICE_PAGES`` PDF pages or
``MAX_TEXT_SLICE_BYTES`` of plain text — so the whole bundle stays under
``MAX_SLICE_BYTES_TOTAL``.

Page numbers are PDF page numbers throughout (cover = 1), the convention
``tools/material_toc.py`` enforces; printed page numbers are never used.
Where the authored locator names explicit ranges (``pdf pp. 310-322``,
``slides 20-38``), those pages are preferred; otherwise the slice starts at
page 1. A slice that hits the cap says so in its header — the agent must
report the truncation in ``limitations``, never claim pages it did not see.

Deliberate non-goals: no relevance ranking, no embeddings, no OCR. A file
with no extractable text (image-only scans) or without a bounded text
reader is not silently skipped: for a mandatory route that is a
``SliceResolutionError`` naming the route, and ``prepare()`` must fail
closed instead of producing a seemingly complete dossier.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from learning_os.domain.validation import TEXT_CACHE_TOP_DIR
from learning_os.store.materials.pdf_text import (
    CACHE_EXTRACTOR,
    PDFTextError,
    cache_index,
    cache_page_path,
    pdf_page,
    pdf_reader,
)
from learning_os.store.materials.resolution import (
    MATERIAL_RESOURCE_SUFFIXES,
    MATERIAL_SCHEME,
    MATERIAL_SUFFIX_TOKEN,
    ResolvedMaterialFile,
    leading_material_locator,
    locator_for_material,
    material_location,
    material_locator_parts,
    material_uri_authority,
    resolve_route_material_files,
    route_material_checksum,
    safe_material_locator,
    sha256_bytes,
    sha256_file,
)


#: Scopes whose routes must carry a readable slice into the compare bundle.
#: Anything else stays metadata-only and may honestly be screened.
def _materials_rel_for_uri(repo, uri) -> str | None:
    """The materials-relative file a ``material://`` URI names, or None.

    Identity only: the file need not exist. Anything resolving outside
    the materials tree — or to a directory rather than a material file —
    is not a material path at all, so folder-level URIs prove no file.
    """
    if not isinstance(uri, str) or not uri:
        return None
    path = material_location(repo, uri).get("material_path")
    if not isinstance(path, str) or not path.startswith("materials/"):
        return None
    rel = path[len("materials/"):]
    if PurePosixPath(rel).suffix.lower() not in MATERIAL_RESOURCE_SUFFIXES:
        return None
    return rel

def route_material_files(repo, source_id, route) -> set[str]:
    """Every materials-relative file one route reads, or empty when unproven.

    A route's own ``vault_path`` wins as a single file; otherwise a
    semicolon-separated locator naming two or more files resolves to the
    set it names — the same deliberate two-file binding the dossier basis
    resolves for freshness; otherwise the locator's leading file resolves
    against the route's source; otherwise the route inherits the source
    record's held material. The multi-file branch is strict: every part
    must name exactly one safe distinct file, otherwise the route proves
    no file at all rather than guessing one. String routes, prose-only
    locators, and material-less sources prove no file.
    """
    if not isinstance(route, dict):
        route = {}
    vault = _materials_rel_for_uri(repo, route.get("vault_path"))
    if vault is not None:
        return {vault}
    record = repo.sources.get(source_id) if isinstance(source_id, str) else None
    held = record.get("material") if isinstance(record, dict) else None
    authority = material_uri_authority(held)
    if authority is None and isinstance(source_id, str) and source_id:
        # Legacy routes can name an exact source-id-prefixed file without
        # a source-level material field. A declared shared authority wins.
        authority = source_id
    locator = route.get("locator")
    if (isinstance(locator, str) and ";" in locator
            and len(MATERIAL_SUFFIX_TOKEN.findall(locator)) >= 2):
        if authority is None:
            return set()
        candidates = material_locator_parts(locator)
        if not candidates:
            return set()
        resolved: set[str] = set()
        for candidate in candidates:
            found = _materials_rel_for_uri(
                repo, f"{MATERIAL_SCHEME}{authority}/{candidate}")
            if found is None:
                return set()
            resolved.add(found)
        return resolved
    head = None
    if isinstance(locator, str):
        # Strict first, then the weaker head-of-prose question — the same
        # order the material projection resolves a row.
        head = safe_material_locator(locator) or leading_material_locator(locator)
    if head and authority:
        found = _materials_rel_for_uri(
            repo, f"{MATERIAL_SCHEME}{authority}/{head}")
        if found is not None:
            return {found}
    inherited = _materials_rel_for_uri(repo, held)
    return {inherited} if inherited is not None else set()

def _single_route_range(route) -> tuple[int, int] | None:
    """The one usable page range a route states, or None.

    Zero ranges (a whole-file route) and several ranges (a curated tour)
    both decline the page test: only a single stated range narrows what a
    note about the file must overlap to count as direct evidence.
    """
    locator = route.get("locator") if isinstance(route, dict) else None
    ranges = parse_locator_page_ranges(locator) if isinstance(locator, str) else []
    return ranges[0] if len(ranges) == 1 else None

def _note_pages(binding) -> tuple[int, int] | None:
    """A note's inspected physical page window, or None when unstated."""
    inspected = binding.get("inspected_range") if isinstance(binding, dict) else None
    if not isinstance(inspected, dict):
        return None
    start, end = inspected.get("start"), inspected.get("end")
    if (isinstance(start, bool) or isinstance(end, bool)
            or not isinstance(start, int) or not isinstance(end, int)):
        return None
    return (start, end) if start <= end else None

def unit_note_scope(repo, binding, routes) -> str | None:
    """"direct", "related", or None: one note's standing against unit routes.

    THE shared note-to-route rule: material-context and the plan brief
    both answer from here. Material identity comes from existing
    resolution, never from a shared source id alone, and a route stating
    a single usable page range additionally requires physical overlap with
    the note's inspected window. Same-source-only notes are related, never
    direct; notes touching neither the source nor the file are out.
    ``routes`` is (source_id, route-dict) pairs; string routes arrive as
    (source_id, {}) and prove identity only through inheritance.
    """
    if not isinstance(binding, dict):
        return None
    note_sid = binding.get("source_id")
    note_ref = binding.get("material")
    pages = _note_pages(binding)
    standing = None
    for source_id, route in routes:
        same_source = (isinstance(note_sid, str) and note_sid
                       and note_sid == source_id)
        route_files = route_material_files(repo, source_id, route)
        same_file = (isinstance(note_ref, str) and note_ref
                     and note_ref in route_files)
        if not same_source and not same_file:
            continue
        if same_source and same_file:
            window = _single_route_range(route) if len(route_files) == 1 else None
            if window is None or (
                    pages is not None
                    and window[0] <= pages[1] and pages[0] <= window[1]):
                return "direct"
        standing = "related"
    return standing


def _card_matches_file(
    repo,
    card_material: object,
    card_digest: object,
    rel: str,
    digest_cache: dict[Path, str],
) -> bool:
    """True when a reading card matches ``rel`` by path or live SHA-256 digest."""
    if isinstance(card_material, str) and card_material and card_material == rel:
        return True
    if not isinstance(card_digest, str) or not card_digest:
        return False
    candidate = repo.materials_root / rel
    try:
        if not candidate.is_file():
            return False
        return (
            sha256_file(candidate, cache=digest_cache).removeprefix("sha256:")
            == card_digest.removeprefix("sha256:")
        )
    except OSError:
        return False


def unit_card_scope(
    repo,
    card,
    routes,
    *,
    digest_cache: dict[Path, str] | None = None,
) -> str | None:
    """"direct", "related", or None: one reading card's standing against unit routes.

    Mirrors :func:`unit_note_scope` for private reading cards (which carry
    ``material``, ``recorded_source_digest`` and ``inspected_range``, without
    ``source_id``). A card matches a routed file by materials-relative path
    or by live byte digest (so cards follow moved files), and is ``"direct"``
    when the route has no single page range or the card's range overlaps that
    single page range. A card on another page window of a routed file, or on
    another file of a routed source, is ``"related"``; cards from other
    sources or modules return ``None``.
    """
    if not isinstance(card, dict):
        return None
    card_material = card.get("material")
    card_digest = card.get("recorded_source_digest")
    pages = _note_pages(card)
    cache = {} if digest_cache is None else digest_cache
    standing = None
    for source_id, route in routes:
        route_files = route_material_files(repo, source_id, route)
        same_file = any(
            _card_matches_file(repo, card_material, card_digest, rel, cache)
            for rel in route_files
        )
        if same_file:
            window = _single_route_range(route) if len(route_files) == 1 else None
            if window is None or (
                pages is not None and window[0] <= pages[1] and pages[0] <= window[1]
            ):
                return "direct"
            standing = "related"
            continue
        record = repo.sources.get(source_id) if isinstance(source_id, str) else None
        held = record.get("material") if isinstance(record, dict) else None
        held_rel = _materials_rel_for_uri(repo, held)
        authority = material_uri_authority(held)
        if authority is None and isinstance(source_id, str) and source_id:
            authority = source_id
        same_source = (
            (
                held_rel is not None
                and _card_matches_file(repo, card_material, card_digest, held_rel, cache)
            )
            or (
                isinstance(card_material, str)
                and isinstance(source_id, str)
                and bool(source_id)
                and card_material.startswith(f"{source_id}/")
            )
            or (
                isinstance(card_material, str)
                and isinstance(authority, str)
                and bool(authority)
                and card_material.startswith(f"{authority}/")
            )
        )
        if same_source:
            standing = "related"
    return standing


MANDATORY_SLICE_SCOPES = frozenset({"current", "prerequisite"})

#: Per-file page ceiling for PDF slices. No route-count ceiling exists: every
#: mandatory route appears in the dossier (the synthesis validator rejects
#: coverage gaps), so boundedness comes from pages and bytes, never from
#: dropping routes. Continuation passes reuse this same ceiling.
MAX_SLICE_PAGES = 20

#: Maximum characters returned in one span excerpt across a slice request.
MAX_EXCERPT = 6000

#: Pass ceiling per route inside one comparison request: the initial slice
#: is pass 1, so at most two targeted continuations can follow. The process
#: stops earlier as soon as the evidence suffices; the cap only prevents
#: uncontrolled whole-book traversal.
MAX_SLICE_PASSES = 3

#: Closed vocabulary for what a continuation is still missing. The agent
#: names the gap; the operator requests exact pages for it. No scores,
#: no free-form "read more".
CONTINUATION_KINDS = frozenset({
    "concept-coverage",
    "prerequisite",
    "notation",
    "derivation",
    "example",
    "exercise",
    "limitation",
})

#: Hard ceiling over all rendered slice documents in one bundle. When the
#: mandatory slices do not fit, preparation fails naming the route that
#: tipped the budget over — it never silently drops a route.
MAX_SLICE_BYTES_TOTAL = 1_000_000

#: Byte ceiling for plain-text slices (.md/.txt), which have no pages.
MAX_TEXT_SLICE_BYTES = 100_000

#: Suffixes with a trivial bounded text reader. PDFs go through pypdf;
#: anything else (slides decks, notebooks, videos) has no reader here.
READABLE_TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt"})

SLICE_BUNDLE_PREFIX = "attachments/slices"


class SliceResolutionError(Exception):
    """One mandatory route's exact material cannot be read as a bounded slice."""

    def __init__(self, route_id: str, reason: str):
        self.route_id = route_id
        self.reason = reason
        super().__init__(f"route {route_id} requires deep review but {reason}")


@dataclass(frozen=True)
class SlicePart:
    """The extracted text of one resolved file inside a route's slice."""

    material_uri: str
    kind: str  # "pdf" or "text"
    pages: tuple[int, ...] = ()
    page_total: int | None = None
    status: str = "complete"
    text: str = ""
    file_sha256: str = ""
    #: ``(page, raw text)`` per selected page, in selection order. The joined
    #: ``text`` is these pages' chunks; keeping them lets a caller say which
    #: pages a bounded excerpt actually delivered (R3E-03b).
    page_texts: tuple[tuple[int, str], ...] = ()
    requested_ranges: tuple[tuple[int, int], ...] = ()
    #: ``(page, reasons)`` for every selected page that has to be looked at.
    doubts: tuple[tuple[int, tuple[str, ...]], ...] = ()


class PDFExcerptUnavailable(SliceResolutionError):
    """The PDF and page selection were observed, but no excerpt can be served."""

    def __init__(self, route_id: str, reason: str, part: SlicePart):
        super().__init__(route_id, reason)
        self.part = part


@dataclass(frozen=True)
class MaterialSlice:
    """One route's bounded readable material plus the binding metadata."""

    route_id: str
    source_id: str
    locator: str
    material_checksum: str
    parts: tuple[SlicePart, ...] = ()
    slice_sha256: str = ""
    bundle_path: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "bundle_path", f"{SLICE_BUNDLE_PREFIX}/{self.route_id}.md")


_PRINTED_PAREN = re.compile(r"\([^()]*print[^()]*\)", re.IGNORECASE)
_PDF_RANGE = re.compile(r"(?:pdf\s+)?p{1,2}\.\s*(\d+)\s*[-\u2013]\s*(\d+)",
                        re.IGNORECASE)
_SLIDE_RANGE = re.compile(r"\bslides?\s+(\d+)\s*[-\u2013]\s*(\d+)", re.IGNORECASE)
_AND_PAGES = re.compile(r"\bpp?\.?\s*(\d+)\s+and\s+(\d+)\b", re.IGNORECASE)
_PDF_SINGLE = re.compile(r"(?:physical\s+)?pdf\s+p\.?\s*(\d+)\b", re.IGNORECASE)
_BARE_SINGLE = re.compile(r"(?<!printed )(?<!\w)p\.\s*(\d+)\b", re.IGNORECASE)


_PAIR_PDF = r"(?:physical\s+)?pdf\s+p\.?\s*(\d+)"
_PRINTED_PAIR = re.compile(
    rf"printed\s+p{{1,2}}\.\s*\d+\s*\(\s*{_PAIR_PDF}\s*\)\s*[-\u2013\u2014]\s*printed\s+p{{1,2}}\.\s*\d+\s*\(\s*{_PAIR_PDF}\s*\)",
    re.IGNORECASE,
)
_COMMA_MORE = re.compile(
    r"(?P<head>(?:pdf\s+)?pp\.\s*\d+(?:\s*[-\u2013]\s*\d+)?)"
    r"(?P<tail>(?:\s*,\s*(?:and\s+)?\d+(?:\s*[-\u2013]\s*\d+)?(?!\d|\.\d|\s*(?:min\b|:)))+)",
    re.IGNORECASE,
)


def _base_parse_locator_page_ranges(locator: str) -> list[tuple[int, int]]:
    text = _PRINTED_PAREN.sub("", locator)
    ranges: list[tuple[int, tuple[int, int]]] = []
    consumed: list[tuple[int, int]] = []
    for pattern in (_PDF_RANGE, _SLIDE_RANGE):
        for match in pattern.finditer(text):
            consumed.append(match.span())
            start, end = int(match.group(1)), int(match.group(2))
            if 1 <= start <= end:
                ranges.append((match.start(), (start, end)))
    for match in _AND_PAGES.finditer(text):
        consumed.append(match.span())
        for group in (match.group(1), match.group(2)):
            page = int(group)
            if page >= 1:
                ranges.append((match.start(), (page, page)))
    for pattern in (_PDF_SINGLE, _BARE_SINGLE):
        for match in pattern.finditer(text):
            if any(start < match.end() and match.start() < end for start, end in consumed):
                continue
            page = int(match.group(1))
            if page >= 1:
                ranges.append((match.start(), (page, page)))
    return list(dict.fromkeys(value for _, value in sorted(ranges, key=lambda row: row[0])))


def parse_locator_page_ranges(locator: str) -> list[tuple[int, int]]:
    """Explicit PDF page ranges named by an authored locator, in order.

    Recognises ``pdf pp. X-Y``, ``PDF p. X``, ``slides X-Y``, ``pp. X and Y``,
    paired printed ranges ``printed p. a (PDF p. X)–printed p. b (PDF p. Y)``,
    and comma-separated continuations ``pp. 3-5, 9, 12-14``.
    """
    if not isinstance(locator, str):
        return []
    whole: list[tuple[int, int]] = []
    for match in _PRINTED_PAIR.finditer(locator):
        a, b = int(match.group(1)), int(match.group(2))
        if 1 <= a <= b:
            whole.append((a, b))
    rest = _PRINTED_PAIR.sub(lambda m: " " * len(m.group(0)), locator)
    extra: list[tuple[int, int]] = []
    rest_no_print = _PRINTED_PAREN.sub(lambda m: " " * len(m.group(0)), rest)
    for match in _COMMA_MORE.finditer(rest_no_print):
        for token in re.finditer(r"(\d+)(?:\s*[-\u2013]\s*(\d+))?", match.group("tail")):
            a = int(token.group(1))
            b = int(token.group(2) or a)
            if 1 <= a <= b:
                extra.append((a, b))
    base = _base_parse_locator_page_ranges(rest)
    if not (whole or extra):
        return base
    rows = whole + [
        value for value in base + extra
        if not any(a <= value[0] and value[1] <= b for a, b in whole)
    ]
    return list(dict.fromkeys(rows))


_EXPLICIT_LEAD_PREFIX = re.compile(
    r"^(?:(?:physical\s+)?pdf\s+pp?(?:\.\s*|\s+)|slides?\s+|pp?(?:\.\s*|\s+))",
    re.IGNORECASE,
)
_EXPLICIT_OPT_PREFIX = re.compile(
    r"^(?:(?:physical\s+)?pdf\s+pp?(?:\.\s*|\s+)|slides?\s+|pp?(?:\.\s*|\s+))?",
    re.IGNORECASE,
)
_EXPLICIT_SEP = re.compile(r"\s*(?:,|\band\b)\s*", re.IGNORECASE)
_EXPLICIT_RANGE = re.compile(r"^(\d+)(?:\s*[-\u2013]\s*(\d+))?$")


def parse_explicit_page_ranges(locator: str) -> list[tuple[int, int]]:
    """Strictly parse explicit CLI ``--pages`` specs; return ``[]`` on unconsumed tokens."""
    if not isinstance(locator, str):
        return []
    spec = locator.strip()
    if not spec or _EXPLICIT_LEAD_PREFIX.match(spec) is None:
        return []
    clauses = _EXPLICIT_SEP.split(spec)
    if any(not clause for clause in clauses):
        return []
    ranges: list[tuple[int, int]] = []
    for index, clause in enumerate(clauses):
        prefix_re = _EXPLICIT_LEAD_PREFIX if index == 0 else _EXPLICIT_OPT_PREFIX
        match_prefix = prefix_re.match(clause)
        if match_prefix is None:
            return []
        body = clause[match_prefix.end():].strip()
        range_match = _EXPLICIT_RANGE.fullmatch(body)
        if range_match is None:
            return []
        start = int(range_match.group(1))
        end = int(range_match.group(2)) if range_match.group(2) is not None else start
        if start < 1 or start > end:
            return []
        ranges.append((start, end))
    return list(dict.fromkeys(ranges))


def select_pages(total: int, requested: list[tuple[int, int]]) -> tuple[tuple[int, ...], str]:
    """Clamp requested (or default) pages to ``MAX_SLICE_PAGES`` with a status."""
    if total < 1:
        return (), "out-of-range" if requested else "complete"
    if not requested:
        selected = list(range(1, min(total, MAX_SLICE_PAGES) + 1))
        status = "complete" if total <= MAX_SLICE_PAGES else "truncated"
        return tuple(selected), status
    wanted: list[int] = []
    seen: set[int] = set()
    for start, end in requested:
        for page in range(start, min(end, total) + 1):
            if page in seen:
                continue
            if len(wanted) == MAX_SLICE_PAGES:
                return tuple(wanted), "range-truncated"
            seen.add(page)
            wanted.append(page)
    if not wanted:
        return (), "out-of-range"
    return tuple(wanted), "complete"


def _read_pdf_part(route_id: str, material_uri: str, path: Path, locator: str,
                   pages: list[tuple[int, int]] | None = None) -> SlicePart:
    """Extract one bounded PDF part.

    ``pages`` carries explicit operator-requested ranges (the ``--pages``
    request field, already parsed from the locator house style). When given
    it REPLACES the locator-derived selection for this call; when absent the
    selection comes from the locator exactly as before. Either way
    ``select_pages`` caps the selection at ``MAX_SLICE_PAGES``.
    """
    try:
        content = path.read_bytes()
        reader = pdf_reader(content)
        total = len(reader.pages)
    except Exception as exc:
        raise SliceResolutionError(
            route_id, f"its file cannot be parsed as PDF: {exc}") from exc
    requested = parse_locator_page_ranges(locator) if pages is None else pages
    selected, status = select_pages(total, requested)
    return _pdf_part_for_pages(route_id, material_uri, reader, total, selected, status,
                               sha256_bytes(content), requested_ranges=requested)


#: pypdf emits `/xNN` tokens when a font lacks ToUnicode or cannot be decoded.
#: Across 1,523 scanned pages (first 3 pages of 537 indexed PDFs; 3 docs failed
#: to open, and pages beyond p. 3 were not scanned): 1,430 clean (0 `/xNN`
#: runs), 3 glyph-dominated (S15 pp. 1-3: 86.6%-96.4% non-whitespace `/xNN`,
#: 1 document affected), 89 empty, and 1 page read error (4 errors total).
#: Pages below 30% non-whitespace / 10 tokens pass through without notice.
UNDECODED_GLYPH_RE = re.compile(r"/x[0-9a-fA-F]{2}")
UNDECODED_GLYPH_MIN_TOKENS = 10
UNDECODED_GLYPH_MIN_RATIO = 0.30


def is_undecoded_glyph_text(extracted: str) -> bool:
    """Return True when extracted page content is dominated by ``/xNN`` glyph tokens.

    The argument is PDF page content, never a failure message (PLAN D3).
    """
    non_ws = sum(1 for ch in extracted if not ch.isspace())
    if not non_ws:
        return False
    tokens = UNDECODED_GLYPH_RE.findall(extracted)
    if len(tokens) < UNDECODED_GLYPH_MIN_TOKENS:
        return False
    return (sum(len(tok) for tok in tokens) / non_ws) >= UNDECODED_GLYPH_MIN_RATIO


def verified_cached_poppler_fallback(
    root: Path, bare_sha256: str, pages: Sequence[int],
) -> dict[str, object] | None:
    """Return verified cached Poppler text for undecoded pages when pinned and clean."""
    if not pages or not re.fullmatch(r"[0-9a-f]{64}", bare_sha256):
        return None
    cache_dir = root / "generated" / TEXT_CACHE_TOP_DIR
    record = cache_index(cache_dir, bare_sha256)
    if (
        record is None
        or record.get("sha256") != bare_sha256
        or record.get("extractor") != CACHE_EXTRACTOR
    ):
        return None
    total = record.get("pages")
    hashes = record.get("pages_sha256")
    if (
        type(total) is not int
        or not isinstance(hashes, list)
        or len(hashes) != total
    ):
        return None
    verified_pages: list[int] = []
    chunks: list[str] = []
    for page in pages:
        if not 1 <= page <= total or not isinstance(hashes[page - 1], str):
            continue
        path = cache_page_path(cache_dir, bare_sha256, page)
        try:
            if path.is_symlink() or not path.is_file():
                continue
            raw_bytes = path.read_bytes()
            if hashlib.sha256(raw_bytes).hexdigest() != hashes[page - 1]:
                continue
            cached_text = raw_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not cached_text.strip() or is_undecoded_glyph_text(cached_text):
            continue
        verified_pages.append(page)
        chunks.append(_page_chunk(page, cached_text))
    if not verified_pages:
        return None
    combined = "".join(chunks)
    return {
        "extractor": CACHE_EXTRACTOR,
        "file_sha256": f"sha256:{bare_sha256}",
        "pages": verified_pages,
        "text": combined[:MAX_EXCERPT],
        "truncated": len(combined) > MAX_EXCERPT,
    }


def _page_chunk(page: int, text: str) -> str:
    """One page's contribution to a part's joined text."""
    return f"--- PDF p.{page} ---\n{text.strip()}\n"


def _pdf_part_for_pages(route_id: str, material_uri: str, reader: Any,
                        total: int, pages: tuple[int, ...], status: str,
                        file_sha256: str, *,
                        requested_ranges: Sequence[tuple[int, int]] = ()) -> SlicePart:
    selection = SlicePart(
        material_uri=material_uri, kind="pdf", pages=pages, page_total=total,
        status=status, file_sha256=file_sha256, requested_ranges=tuple(requested_ranges),
    )
    if status == "out-of-range":
        raise PDFExcerptUnavailable(
            route_id, f"requested locator pages are outside this {total}-page file", selection)
    raw: list[tuple[int, str]] = []
    glyph_unreadable: set[int] = set()
    doubts: list[tuple[int, tuple[str, ...]]] = []
    for page in pages:
        try:
            text, reasons = pdf_page(reader, page)
        except PDFTextError as exc:
            observed = replace(selection, page_texts=(*raw, (page, "")))
            raise PDFExcerptUnavailable(route_id, str(exc), observed) from exc
        if is_undecoded_glyph_text(text):
            glyph_unreadable.add(page)
        raw.append((page, text))
        if reasons:
            doubts.append((page, reasons))
    observed = replace(selection, page_texts=tuple(raw), doubts=tuple(doubts))
    if not any(text.strip() and page not in glyph_unreadable for page, text in raw):
        reason = (
            "extracted text is dominated by undecoded glyph codes (/xNN)"
            if glyph_unreadable
            else "its file yields no extractable text"
        )
        raise PDFExcerptUnavailable(route_id, reason, observed)
    return replace(
        observed,
        text="".join(_page_chunk(page, "" if page in glyph_unreadable else text) for page, text in raw),
    )


def pdf_part_from_bytes(label: str, content: bytes,
                        pages: list[tuple[int, int]]) -> SlicePart:
    """One bounded PDF part from bytes the caller already holds.

    For a reader that opened, checked and hashed exactly these bytes (the
    material form of ``material.span``): the selection obeys the same
    ``MAX_SLICE_PAGES`` cap as a route slice, and nothing is reopened by
    path. ``label`` names the material in a ``SliceResolutionError``.
    """
    try:
        reader = pdf_reader(content)
        total = len(reader.pages)
    except Exception as exc:
        raise SliceResolutionError(
            label, f"its file cannot be parsed as PDF: {exc}") from exc
    selected, status = select_pages(total, pages)
    return _pdf_part_for_pages(label, "", reader, total, selected, status,
                               sha256_bytes(content), requested_ranges=pages)


def merge_page_ranges(ranges: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge one-based page ranges into sorted, non-overlapping runs."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted((min(a, b), max(a, b)) for a, b in ranges):
        start = max(1, start)
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def describe_page_request(
    ranges: Sequence[tuple[int, int]], page_total: int | None, selected: Sequence[int]
) -> dict[str, object]:
    """What was asked for, what the file holds, and what the cap dropped.

    R3E-03b: a request clipped to the file's last page, or capped at
    ``MAX_SLICE_PAGES``, is partial fulfilment and must say so. Counts are
    arithmetic over merged ranges; no requested page list is ever expanded,
    so an absurd range costs nothing.
    """
    merged = merge_page_ranges(ranges)
    requested = sum(end - start + 1 for start, end in merged)
    total = 0 if page_total is None else max(0, int(page_total))
    inside = [(start, min(end, total)) for start, end in merged if start <= total]
    outside = [(max(start, total + 1), end) for start, end in merged if end > total]
    inside_count = sum(end - start + 1 for start, end in inside)
    return {
        "requested_pages": {
            "ranges": [[start, end] for start, end in merged],
            "count": requested,
        },
        "pages_outside_file": {
            "ranges": [[start, end] for start, end in outside],
            "count": sum(end - start + 1 for start, end in outside),
        },
        "pages_unselected": max(0, inside_count - len(set(selected))),
    }


def _page_delivery(
    chunks: Iterable[tuple[int, str, int | None]], budget: int
) -> tuple[list[int], list[int], list[int]]:
    """Classify a prefix of rendered chunks using each page's first text offset."""
    delivered: list[int] = []
    partial: list[int] = []
    unreadable: list[int] = []
    offset = 0
    for page, chunk, text_start in chunks:
        start = offset
        offset += len(chunk)
        if text_start is None:
            unreadable.append(page)
        elif offset <= budget:
            delivered.append(page)
        elif start + text_start < budget:
            partial.append(page)
    return delivered, partial, unreadable


def describe_page_delivery(part: SlicePart, budget: int = MAX_EXCERPT) -> dict[str, object]:
    """Report the flattened excerpt's complete, cut, and textless/undecoded pages."""
    chunks = []
    undecoded: list[int] = []
    for page, text in part.page_texts:
        glyph_unreadable = is_undecoded_glyph_text(text)
        if glyph_unreadable:
            undecoded.append(page)
        readable = bool(text.strip()) and not glyph_unreadable
        chunk = _page_chunk(page, text if readable else "")
        chunks.append((page, chunk, chunk.index("\n") + 1 if readable else None))
    delivered, partial, unreadable = _page_delivery(chunks, budget)
    report: dict[str, object] = {
        "pages_delivered": delivered,
        "pages_partially_delivered": partial,
        "pages_unreadable": unreadable,
        "excerpt_complete": len(delivered) + len(unreadable) == len(part.pages),
    }
    if undecoded:
        report["pages_undecoded"] = undecoded
    return report


def describe_layout_delivery(
    renderings: Sequence[tuple[int, str]], budget: int = MAX_EXCERPT
) -> dict[str, object]:
    """Report delivery over raw layout pages, including whitespace and page breaks."""
    chunks = []
    for page, chunk in renderings:
        visible = chunk.lstrip()
        chunks.append((page, chunk, len(chunk) - len(visible) if visible else None))
    delivered, partial, unreadable = _page_delivery(chunks, budget)
    return {
        "layout_pages_delivered": delivered,
        "layout_pages_partially_delivered": partial,
        "layout_pages_unreadable": unreadable,
    }


def _read_text_part(route_id: str, material_uri: str, path: Path) -> SlicePart:
    # One immutable observation: the text, the truncation and the digest all
    # describe the same bytes. Two independent reads could pair one version's
    # text with another version's digest under concurrent modification.
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise SliceResolutionError(route_id, f"its file cannot be read: {exc}") from exc
    text = content.decode("utf-8", errors="replace")
    status = "complete"
    if len(text.encode("utf-8")) > MAX_TEXT_SLICE_BYTES:
        text = text.encode("utf-8")[:MAX_TEXT_SLICE_BYTES].decode("utf-8", errors="ignore")
        status = "truncated"
    return SlicePart(material_uri=material_uri, kind="text", status=status, text=text,
                     file_sha256=sha256_bytes(content))


def read_part(route_id: str, resolved: ResolvedMaterialFile, locator: str,
              *, pages: list[tuple[int, int]] | None = None) -> SlicePart:
    """Read one resolved file as a bounded part.

    ``pages`` is the explicit operator-requested PDF page selection (parsed
    ``--pages`` ranges); it replaces the locator-derived selection for PDF
    parts and is ignored for plain-text parts, which have no pages. Absent
    ``pages`` keeps the locator-only behavior.
    """
    suffix = resolved.path.suffix.lower()
    if suffix == ".pdf":
        try:
            locator = locator_for_material(locator, resolved.material_uri)
        except ValueError as exc:
            raise SliceResolutionError(route_id, str(exc)) from exc
        return _read_pdf_part(route_id, resolved.material_uri, resolved.path, locator,
                              pages=pages)
    if suffix in READABLE_TEXT_SUFFIXES:
        return _read_text_part(route_id, resolved.material_uri, resolved.path)
    raise SliceResolutionError(
        route_id, f"its format {suffix or '(none)'} has no bounded text reader"
    )


def _sha256_text(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def slice_content_digest(slice_: MaterialSlice) -> str:
    """Content hash of one slice: route, material checksum and part texts.

    This deliberately does NOT hash the rendered document (which contains
    the digest itself — a circular definition). It identifies the extracted
    content for transport integrity and, most importantly, is unmistakably
    not the material checksum the synthesis validator demands.
    """
    canonical = json.dumps({
        "route_id": slice_.route_id,
        "source_id": slice_.source_id,
        "locator": slice_.locator,
        "material_checksum": slice_.material_checksum,
        "parts": [
            {
                "material_uri": part.material_uri,
                "kind": part.kind,
                "pages": list(part.pages),
                "page_total": part.page_total,
                "status": part.status,
                "text": part.text,
            }
            for part in slice_.parts
        ],
    }, sort_keys=True, separators=(",", ":"))
    return _sha256_text(canonical)


def render_slice_markdown(slice_: MaterialSlice) -> bytes:
    """Render one slice document to its bundle bytes."""
    lines = [
        f"# Material slice — {slice_.route_id}",
        "",
        f"- source_id: {slice_.source_id}",
        f"- locator: {slice_.locator}",
        "- material_checksum: " + slice_.material_checksum,
        "  (canonical basis; use this as evidence[].checksum)",
        "- slice_sha256: " + (slice_.slice_sha256 or "(pending)"),
        "  (content hash over route, material checksum and extracted texts;",
        "  never use as evidence checksum)",
    ]
    for part in slice_.parts:
        if part.kind == "pdf":
            shown = f"PDF pp. {part.pages[0]}-{part.pages[-1]}" if part.pages else "no pages"
            lines.append(
                f"- part: {part.material_uri}, {shown} of {part.page_total}, "
                f"status {part.status}, {len(part.text)} chars"
            )
        else:
            lines.append(
                f"- part: {part.material_uri}, plain text, "
                f"status {part.status}, {len(part.text)} chars"
            )
    lines += [
        "- extraction: page text with formulas as ^ _ \\frac \\sqrt; where a page is "
        "named as doubtful, look at its picture; cite page numbers, do not invent symbols",
        "",
        "---",
    ]
    for part in slice_.parts:
        lines += ["", f"## {part.material_uri}", "", part.text.rstrip(), ""]
    lines.append("---")
    return ("\n".join(lines) + "\n").encode("utf-8")


def slice_index_entry(slice_: MaterialSlice, *, pass_number: int = 1) -> dict[str, Any]:
    """Machine-readable slice record for ``attachments/slices/index.json``."""
    return {
        "pass": pass_number,
        "route_id": slice_.route_id,
        "source_id": slice_.source_id,
        "locator": slice_.locator,
        "material_checksum": slice_.material_checksum,
        "slice_sha256": slice_.slice_sha256,
        "bundle_path": slice_.bundle_path,
        "parts": [
            {
                "material_uri": part.material_uri,
                "kind": part.kind,
                "pages": list(part.pages),
                "page_total": part.page_total,
                "status": part.status,
                "chars": len(part.text),
                "file_sha256": part.file_sha256,
            }
            for part in slice_.parts
        ],
    }


def build_unit_slices(
    repo: Any,
    routes: list[dict[str, Any]],
    *,
    basis: dict[str, Any],
) -> list[tuple[MaterialSlice, bytes]]:
    """Bounded slices for every mandatory-scope route, or raise naming the route.

    ``basis`` is the unit's current material basis (as computed for the
    request): each slice binds the same ``material_checksums[route_id]`` the
    synthesis validator later demands in ``evidence[].checksum``. Routes
    outside ``MANDATORY_SLICE_SCOPES`` are skipped — they stay metadata-only
    and may honestly be screened. The total rendered budget is enforced
    incrementally: the route that tips it over is named, nothing is dropped.
    """
    checksums = basis.get("material_checksums") or {}
    slices: list[tuple[MaterialSlice, bytes]] = []
    spent = 0
    for route in routes:
        if route.get("scope") not in MANDATORY_SLICE_SCOPES:
            continue
        route_id = str(route.get("id"))
        checksum = checksums.get(route_id)
        if not isinstance(checksum, str):
            raise SliceResolutionError(route_id, "it has no material checksum in the current basis")
        try:
            files = resolve_route_material_files(repo, route)
        except Exception as exc:
            raise SliceResolutionError(
                route_id, f"its material cannot be resolved: {exc}") from exc
        if not files:
            raise SliceResolutionError(
                route_id,
                f"its exact material cannot be resolved from locator {route.get('locator')!r}",
            )
        parts = tuple(
            read_part(route_id, resolved, str(route.get("locator"))) for resolved in files
        )
        if not any(part.text.strip() for part in parts):
            raise SliceResolutionError(route_id, "its file yields no extractable text")
        pending = MaterialSlice(
            route_id=route_id,
            source_id=str(route.get("source_id")),
            locator=str(route.get("locator")),
            material_checksum=checksum,
            parts=parts,
        )
        digest = slice_content_digest(pending)
        body = render_slice_markdown(replace(pending, slice_sha256=digest))
        spent += len(body)
        if spent > MAX_SLICE_BYTES_TOTAL:
            raise SliceResolutionError(
                route_id,
                f"its slice tips the bundle over the {MAX_SLICE_BYTES_TOTAL}-byte ceiling",
            )
        slices.append((replace(pending, slice_sha256=digest), body))
    return slices


class ContinuationError(Exception):
    """A follow-up slice was refused; the request keeps its earlier passes."""

    def __init__(self, route_id: str, reason: str):
        self.route_id = route_id
        super().__init__(f"route {route_id} continuation refused: {reason}")


class UnknownConceptIds(ContinuationError):
    """A follow-up names concept ids the repo does not know.

    Keeps the original complaint and the unknown ids in request order,
    plus the known concept domain the check ran against, so the service
    can type the miss without re-reading the repo."""

    def __init__(self, route_id: str, unknown: list[str],
                 known: set[str]):
        super().__init__(route_id, f"unknown concept ids: {unknown}")
        self.unknown_ids = list(unknown)
        self.known_ids = set(known)


@dataclass(frozen=True)
class ContinuationRecord:
    """One targeted follow-up pass: the gap, the exact new pages, the result.

    The record traces the full chain the implementation standards demand:
    route → previously inspected pages → unresolved question → newly
    inspected pages. It is investigation state inside the request bundle,
    never a canonical record: exactly one synthesis is published per request.
    """

    route_id: str
    source_id: str
    locator: str
    pass_number: int
    kind: str
    concept_ids: tuple[str, ...]
    reason: str
    requested_pages: tuple[int, int]
    prior_pages: tuple[int, ...]
    material_uri: str
    material_checksum: str
    file_sha256: str
    slice_sha256: str
    bundle_path: str
    page_total: int
    status: str


def continuation_record_dict(record: ContinuationRecord) -> dict[str, Any]:
    """YAML-serializable form of one continuation record for the bundle."""
    return {
        "schema_version": 1,
        "route_id": record.route_id,
        "source_id": record.source_id,
        "locator": record.locator,
        "pass_number": record.pass_number,
        "unresolved_claim": {
            "kind": record.kind,
            "concept_ids": list(record.concept_ids),
            "reason": record.reason,
        },
        "requested_pages": {"start": record.requested_pages[0],
                            "end": record.requested_pages[1]},
        "prior_inspected_pages": list(record.prior_pages),
        "material_uri": record.material_uri,
        "material_checksum": record.material_checksum,
        "file_sha256": record.file_sha256,
        "slice_sha256": record.slice_sha256,
        "bundle_path": record.bundle_path,
        "page_total": record.page_total,
        "status": record.status,
    }


def read_bundle_slice_index(bundle_dir: Path) -> list[dict[str, Any]]:
    """Every slice record ever attached to one request bundle, in order.

    Pass 1 records come from preparation; continuation passes append further
    records with higher ``pass`` numbers. A missing index means no slices.
    """
    path = bundle_dir / SLICE_BUNDLE_PREFIX / "index.json"
    if not path.is_file():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return value if isinstance(value, list) else []


def plan_continuation(
    repo: Any,
    route: dict[str, Any],
    *,
    basis: dict[str, Any],
    inspected: list[int] | Mapping[str, list[int]],
    passes_used: int,
    start: int,
    end: int,
    kind: str,
    concept_ids: list[str],
    reason: str,
    material_uri: str | None = None,
) -> tuple[ContinuationRecord, dict[str, Any], bytes]:
    """Validate and extract one targeted follow-up pass, or refuse naming why.

    ``inspected`` maps material URIs to the pages previous passes covered and
    ``passes_used`` their count; both come from the request's slice index.
    A flat page list is accepted only for a single-file route.
    ``start``/``end`` are explicit 1-based PDF pages — there is no
    "read the next window" default. Every refusal raises ContinuationError;
    unreadable material raises it too, since the earlier passes stay valid
    and only the continuation is refused.
    """
    route_id = str(route.get("id"))
    if kind not in CONTINUATION_KINDS:
        raise ContinuationError(
            route_id,
            f"unknown gap kind {kind!r}; expected one of {sorted(CONTINUATION_KINDS)}",
        )
    known = set(getattr(repo, "concepts", {}) or {})
    unknown = [cid for cid in concept_ids if cid not in known]
    if unknown:
        raise UnknownConceptIds(route_id, unknown, known)
    if not reason.strip():
        raise ContinuationError(route_id, "a continuation needs a stated evidence gap")
    if passes_used >= MAX_SLICE_PASSES:
        raise ContinuationError(
            route_id,
            f"already at {MAX_SLICE_PASSES} passes; stop with an honest unresolved result",
        )
    if start < 1 or end < start or end - start + 1 > MAX_SLICE_PAGES:
        raise ContinuationError(
            route_id,
            f"pages {start}-{end} are not an explicit bounded range "
            f"(1-based, at most {MAX_SLICE_PAGES} pages)",
        )
    try:
        files = resolve_route_material_files(repo, route)
    except Exception as exc:
        raise ContinuationError(route_id, f"its material cannot be resolved: {exc}") from exc
    if not files:
        raise ContinuationError(route_id, "its exact material cannot be resolved")
    if material_uri is None:
        if len(files) != 1:
            raise ContinuationError(
                route_id,
                "the route binds several files; name the exact material_uri to continue",
            )
        resolved = files[0]
    else:
        matches = [row for row in files if row.material_uri == material_uri]
        if not matches:
            raise ContinuationError(route_id, f"material_uri is not bound by this route: {material_uri}")
        resolved = matches[0]
    if isinstance(inspected, Mapping):
        prior_pages = inspected.get(resolved.material_uri, [])
    elif len(files) == 1:
        prior_pages = inspected
    else:
        raise ContinuationError(route_id, "multi-file inspection history must identify each material_uri")
    if resolved.path.suffix.lower() != ".pdf":
        raise ContinuationError(
            route_id, "continuations read PDF pages; plain-text routes arrive whole in pass 1")
    checksum = (basis.get("material_checksums") or {}).get(route_id)
    try:
        current = route_material_checksum(repo, route)
    except Exception as exc:
        raise ContinuationError(
            route_id, f"its current material cannot be hashed: {exc}") from exc
    if current != checksum:
        raise ContinuationError(
            route_id,
            "its material changed since pass 1; re-prepare the request instead of continuing",
        )
    try:
        observed_content = resolved.path.read_bytes()
        reader = pdf_reader(observed_content)
        total = len(reader.pages)
    except Exception as exc:
        raise ContinuationError(
            route_id, f"its file cannot be parsed as PDF: {exc}") from exc
    # The observed bytes must still belong to the admitted basis: a
    # modification between the basis check and this read must refuse,
    # never yield text from one version with a digest attesting to another.
    if len(files) == 1:
        if sha256_bytes(observed_content) != checksum:
            raise ContinuationError(
                route_id,
                "its material changed while being read; re-prepare the request "
                "instead of continuing",
            )
    elif route_material_checksum(repo, route) != checksum:
        raise ContinuationError(
            route_id,
            "its material changed while being read; re-prepare the request "
            "instead of continuing",
        )
    if start > total or end > total:
        raise ContinuationError(
            route_id, f"pages {start}-{end} are outside this {total}-page file")
    pages = tuple(range(start, end + 1))
    if not set(pages) - set(prior_pages):
        raise ContinuationError(
            route_id,
            f"pages {start}-{end} were already inspected; "
            "a continuation must name unread pages")
    try:
        part = _pdf_part_for_pages(route_id, resolved.material_uri,
                                   reader, total, pages, "complete", sha256_bytes(observed_content))
    except SliceResolutionError as exc:
        raise ContinuationError(route_id, "its pages yield no extractable text") from exc
    pending = MaterialSlice(
        route_id=route_id,
        source_id=str(route.get("source_id")),
        locator=str(route.get("locator")),
        material_checksum=checksum,
        parts=(part,),
    )
    digest = slice_content_digest(pending)
    final = replace(pending, slice_sha256=digest)
    body = render_slice_markdown(final)
    record = ContinuationRecord(
        route_id=route_id,
        source_id=str(route.get("source_id")),
        locator=str(route.get("locator")),
        pass_number=passes_used + 1,
        kind=kind,
        concept_ids=tuple(concept_ids),
        reason=reason.strip(),
        requested_pages=(start, end),
        prior_pages=tuple(sorted(set(prior_pages))),
        material_uri=resolved.material_uri,
        material_checksum=checksum,
        file_sha256=sha256_bytes(observed_content),
        slice_sha256=digest,
        bundle_path=f"{SLICE_BUNDLE_PREFIX}/{route_id}--pass{passes_used + 1}.md",
        page_total=total,
        status="complete",
    )
    index_entry = slice_index_entry(final, pass_number=passes_used + 1)
    index_entry["bundle_path"] = record.bundle_path
    return record, index_entry, body
