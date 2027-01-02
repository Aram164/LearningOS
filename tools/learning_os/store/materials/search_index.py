"""Material search index lifecycle, freshness verification, and query execution.

Architecture (ADR-020):
- Single self-describing read-only SQLite FTS5 file per text-cache identity:
  `generated/material-search/index-<F[:16]>.sqlite3`
- Pure text index: `material_fts(body, sha256 UNINDEXED, page_no UNINDEXED)`
  with `unicode61 remove_diacritics 2` tokenization
- Per-call route bindings and live file freshness checks (stat first, hash on mismatch)
- Coverage and text-cache freshness disclosure on every response
- Bounded input validation, deferred snippet computation, and VM-step budget backstop
- Hits grouped by PDF outline section (digest-keyed outline cache under
  `generated/material-outlines/`, harvested by `tools/material_outline.py`), with
  an explicit unsectioned group per document; limit and offset count groups over
  one fixed candidate scan so paging is stable
- A query equal to a registered concept label or alias also searches that
  concept's other registered names, and says so in `expansion`
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import time
import unicodedata
from bisect import bisect_right
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache
from itertools import islice
from pathlib import Path
from typing import Literal, TypedDict, cast

from learning_os.domain.failures import NotFound, StaleSnapshot, WriteRefused
from learning_os.domain.material_refs import unit_routes
from learning_os.domain.snapshot import Repo
from learning_os.domain.suggest import with_suggestions
from learning_os.domain.validation import (
    OUTLINE_TOP_DIR,
    SEARCH_TOP_DIR,
    TEXT_CACHE_TOP_DIR,
)
from learning_os.store.contracts.write_scopes import (
    WriteScopeError,
    path_segment,
    scoped_write_target,
)
from learning_os.store.fs import atomic_write_bytes_exclusive, iter_non_symlink_files
from learning_os.store.layout import PathBoundaryError
from learning_os.store.loading import load_repo
from learning_os.store.material_observations import LiveMaterialObservations, ProofStrength
from learning_os.store.materials.document_blocks import (
    BLOCK_ATTRIBUTION,
    Block,
    hit_blocks,
)
from learning_os.store.materials.embedding_cache import EmbeddingRequestError
from learning_os.store.materials.pdf_text import CACHE_EXTRACTOR
from learning_os.store.materials.record_sections import (
    FoundPlace,
    arrange,
    asks_for_a_list,
    is_index_or_catalog_page,
)
from learning_os.store.materials.registry import (
    material_source_index as material_source_index,
)
from learning_os.store.materials.registry import (
    registered_pdf_claims as _registered_pdf_claims,
)
from learning_os.store.materials.registry import (
    relative_materials_path as _relative_materials_path,
)
from learning_os.store.materials.resolution import (
    MaterialPathError,
    open_material_relpath,
    resolve_material_target,
    resolve_route_material_files,
    sha256_file,
)
from learning_os.store.materials.retrieval_contract import (
    PreparedSearchContext,
    build_completeness,
)
from learning_os.store.materials.semantic_index import (
    DensePage,
    GenerationStat,
    SemanticIndex,
    SemanticStatus,
    offline_verification,
    open_semantic_index,
    verify_dense_pages,
)
from learning_os.store.materials.semantic_model import (
    DIM,
    QUERY_PREFIX,
    ModelUnavailable,
    model_dir,
)
from learning_os.store.materials.semantic_runtime import (
    RuntimeUnavailable,
    embed_batch,
    query_embedder,
)

RetrievalMode = Literal["lexical", "semantic", "hybrid"]
#: Words and meaning together are the normal case. Without a model or a meaning index
#: the search falls back to the words and says so.
DEFAULT_RETRIEVAL_MODE: RetrievalMode = "hybrid"
#: How much of a page's score comes from the meaning (ADR-034, step B). Every value
#: between 0.3 and 0.5 measured the same.
MEANING_SHARE = 0.3
#: Best pages by meaning that enter the joined ranking, per phrasing.
_MEANING_PAGES = 50
#: FTS5 computes BM25 with k1 = 1.2: a word adds at most its rarity times k1 + 1.
_BM25_CEILING = 2.2
LEXICAL_BUILDER = "lexical-1"
#: At most so many pages of the learner's own slides stand in front.
_OWN_PLACES = 3

__all__ = [
    "DEFAULT_SEARCH_LIMIT",
    "DEFAULT_VM_STEP_BUDGET",
    "DocRecord",
    "ExcludedRecord",
    "FileStatSnapshot",
    "GenerationError",
    "INDEX_TOKENIZER",
    "IndexReader",
    "LAYOUT_PARSED",
    "MAX_BINDINGS_RETURNED",
    "MAX_QUERY_LENGTH",
    "MAX_QUERY_TERMS",
    "MAX_SEARCH_LIMIT",
    "MAX_SEARCH_OFFSET",
    "MaterialBinding",
    "OUTLINE_NORMALIZER",
    "OUTLINE_SCHEMA_VERSION",
    "OUTLINE_TOP_DIR",
    "OutlineRecord",
    "OutlineSection",
    "RESPONSE_SCHEMA_VERSION",
    "SCAN_PAGE_CAP",
    "SCHEMA_VERSION",
    "SEARCH_TOP_DIR",
    "STOPWORDS",
    "SearchHit",
    "SearchResult",
    "TEXT_CACHE_TOP_DIR",
    "UNSECTIONED_REASONS",
    "build_expression",
    "check_index_integrity",
    "compute_text_cache_fingerprint",
    "content_words",
    "derive_title_from_material",
    "execute_search",
    "expand_query_names",
    "get_outline_base_dir",
    "get_search_base_dir",
    "get_text_cache_dir",
    "load_outline",
    "material_bindings",
    "material_bindings_with_paths",
    "norm_token",
    "normalize_outline",
    "normalize_query_terms",
    "open_index",
    "outline_payload",
    "parse_outline_payload",
    "resolve_file_sha256",
    "sanitize_fts5_term",
]

# 2 (R3.1): layout blocks (page_blocks, doc_layout) and structure coverage.
SCHEMA_VERSION = 2
INDEX_TOKENIZER = "unicode61 remove_diacritics 2"
DEFAULT_SEARCH_LIMIT = 10
MAX_SEARCH_LIMIT = 50
MAX_SEARCH_OFFSET = 200
MAX_QUERY_LENGTH = 500
MAX_QUERY_TERMS = 32
MAX_BINDINGS_RETURNED = 10
VM_STEP_CALLBACK_INTERVAL = 1000
DEFAULT_VM_STEP_BUDGET = 20_000_000

#: Candidate pages scanned per query, whatever the requested window. Groups are
#: built over this one fixed scan, so a section never moves between result
#: pages and `has_more` means the same thing at every offset.
SCAN_PAGE_CAP = 1000
#: Matched pages listed per group (best-ranked first, then sorted); the exact
#: count within the scan is `pages_total`.
MAX_GROUP_PAGES = 50
#: Widest `span_pages` range, equal to `material-span`'s 20-page cap
#: (`learning_os.store.materials.slices.MAX_SLICE_PAGES`, pinned by a test).
MAX_SPAN_PAGES = 20
#: At most this many names are searched for one query: the query itself plus
#: the other registered names of the concepts it names exactly.
MAX_EXPANSION_NAMES = 8

#: The outline-section cache contract shared with tools/material_outline.py.
OUTLINE_SCHEMA_VERSION = 1
OUTLINE_NORMALIZER = "material-outline-1"
OUTLINE_STATUSES = frozenset({"present", "absent", "unreadable", "unusable"})
MAX_OUTLINE_SECTIONS = 5000
MAX_SECTION_TITLE = 200
MAX_SECTION_PATH = 8
#: Why a page belongs to its document's explicit unsectioned group.
UNSECTIONED_REASONS = (
    "before-first-heading",  # the outline starts after this page
    "no-outline",            # the PDF has no usable bookmarks
    "not-harvested",         # no outline cache entry for this digest
    "cache-invalid",         # the cache entry failed validation
)
_OUTLINE_FILE_RE = re.compile(r"^([0-9a-f]{64})\.json$")

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_INDEX_FILE_RE = re.compile(r"^index-([0-9a-f]{16})\.sqlite3$")

REQUIRED_META_KEYS = frozenset(
    {
        "schema_version",
        "tokenizer",
        "fingerprint",
        "extractor",
        "built_at",
        "documents_indexed",
        "documents_total",
        "documents_without_text",
        "pages_indexed",
        "pages_without_text",
        "pages_total",
        "block_parser",
        "structured_pages",
        "fallback_pages",
    }
)
LAYOUT_PARSED = "parsed"
# The response contract's own version. It was SCHEMA_VERSION until R3.1, whose
# storage bump changed the response only additively (blocks, structure_coverage).
RESPONSE_SCHEMA_VERSION = 1

#: Words a question is built with, German and English. They never say what it is about,
#: so they are not searched one by one. They still count inside an exact phrase.
STOPWORDS = frozenset("""
what how why when where which while who whose whom does do did can could should would will shall may might must
is are was were be been being am has have had i me my we our us you your it its he she they them their this that these
those there here a an the of in on at to from for with without by as and or not no nor if then than so but into
out up down over under about between through during after before only just still even also any each every all
some such same other another more most less least few many much very too need get give make use uses used
using want find show tell explain know see say look like
wie warum wann wo wer was welche welcher welches welchem welchen wieso weshalb woran wozu wofür womit wohin
kann kannst können könnte könnten soll sollte sollen muss müssen darf dürfen will wollen ist sind war waren wird
werden wurde wurden sein bin hat haben hatte habe ich du er sie es wir ihr mir mich dir dich uns euch man sich
mein meine dein sein seine ihre der die das den dem des ein eine einer eines einem einen kein keine keiner keinen
und oder aber nicht auch nur noch schon so dann als ob dass weil wenn da damit denn doch mal eigentlich einfach
in im an am auf aus bei beim mit nach von vom vor zu zum zur über unter um für durch gegen ohne zwischen bis seit
dabei daraus davon dafür dagegen darauf darin hier dort dieser diese dieses diesem diesen jede jeder jedes jedem
jeden alle alles etwas nichts mehr viel viele wenig sehr trotzdem stattdessen macht mache machen gibt geben nennt
heißt heisst bedeutet kommt kommen nimmt nehmen brauche braucht zeigt zeigen sehe sieht tue tun tut
uber fur wofur konnen konnte konnten mussen durfen dafur
""".split())


def norm_token(text: str) -> str:
    """Normalize text using Unicode NFC, casefold, and collapsed whitespace."""
    n = unicodedata.normalize("NFC", text)
    return " ".join(n.split()).casefold()


def sanitize_fts5_term(term: str) -> str:
    """Escape special FTS5 characters to ensure term is safe inside double quotes."""
    return term.replace('"', '""').strip()


def normalize_query_terms(raw_query: str) -> list[str]:
    """Apply Unicode NFC and casefold before stripping punctuation (D12)."""
    normalized = unicodedata.normalize("NFC", raw_query).casefold()
    clean = re.sub(r"[^\w\s]", " ", normalized).strip()
    return [w for w in clean.split() if len(w) > 0]


def content_words(words: Sequence[str]) -> list[str]:
    """Stopword-filtered words, or all words when every one is a stopword."""
    content = [w for w in words if w not in STOPWORDS]
    return content if content else list(words)


def _term(words: str) -> str:
    return f'"{sanitize_fts5_term(words)}"'


_ENDING_RE = re.compile(r"(?<=\w{4})(?:e[nrsm]|[ens])$")


def _any_form(words: str) -> str:
    """A full-text term for the word in any form: "gradients" also finds "Gradienten"."""
    return f"{_term(_ENDING_RE.sub('', words))} *"


def build_expression(raw_query: str, extra_names: Sequence[str] = ()) -> str:
    """One full-text expression: the phrase, other registered names, all words together, any word.

    BM25 adds up every part that a page holds. The phrase and another name of the same
    concept (``expand_query_names``) bring their own rarity, and a page with all words
    counts them twice. So one query puts all pages on one scale, where three queries
    before each had their own.
    """
    typed = normalize_query_terms(raw_query)
    words = list(dict.fromkeys(content_words(typed)))
    if not words:
        return ""
    # The phrase as typed ("in-order traversal") and from the first to the last word with
    # content, so that "what is the expected value" also looks for "expected value".
    places = [place for place, word in enumerate(typed) if word in words]
    phrases = (typed, typed[places[0]:places[-1] + 1])
    parts = [_term(" ".join(phrase)) for phrase in phrases if len(phrase) > 1]
    parts.extend(
        _term(" ".join(name)) for name in map(normalize_query_terms, extra_names) if name
    )
    if len(words) > 1:
        parts.append(f"({' AND '.join(map(_term, words))})")
    parts.extend(map(_term, words))
    return " OR ".join(dict.fromkeys(parts))


def expand_query_names(
    raw_query: str, concepts: Mapping[str, object] | None
) -> tuple[list[str], list[str]]:
    """The query plus every other registered name of the concepts it names.

    A concept is named when the normalized query equals its normalized label
    or one of its normalized aliases (``knowledge/concepts.yaml``). Partial
    matches never expand: a word that happens to be an alias inside a longer
    question is not a request for that concept. Returns ``(names, concept
    ids)``: the normalized query first, then the matched concepts' other names
    in registry order (concepts by id), at most ``MAX_EXPANSION_NAMES`` names.
    No match returns ``([query], [])``.
    """
    query = " ".join(normalize_query_terms(raw_query))
    names = [query] if query else []
    if not query or not concepts:
        return names, []
    matched: list[str] = []
    for concept_id in sorted(concepts):
        concept = concepts[concept_id]
        if not isinstance(concept, Mapping):
            continue
        raw_names: list[object] = [concept.get("label")]
        aliases = concept.get("aliases")
        if isinstance(aliases, list):
            raw_names.extend(aliases)
        normalized = [
            " ".join(normalize_query_terms(name))
            for name in raw_names
            if isinstance(name, str)
        ]
        normalized = [name for name in normalized if name]
        if query not in normalized:
            continue
        matched.append(concept_id)
        for name in normalized:
            if name not in names and len(name.split()) <= MAX_QUERY_TERMS:
                names.append(name)
    return names[:MAX_EXPANSION_NAMES], matched


def derive_title_from_material(material: str, sha256: str) -> str:
    """Derive a human-readable document title from a material relative path."""
    if material:
        return Path(material).stem.replace("-", " ").replace("_", " ").title()
    return sha256[:12]


@dataclass(frozen=True)
class OutlineSection:
    """One PDF outline heading and the physical pages it owns.

    Pages are PDF page numbers (the viewer's page box, cover = 1). A section
    owns its start page up to the page before the next heading starts; the
    last section ends at the document's last page.
    """

    title: str
    level: int
    path: tuple[str, ...]
    start_page: int
    end_page: int

    def to_dict(self) -> dict[str, object]:
        return {
            "title": self.title,
            "level": self.level,
            "path": list(self.path),
            "start_page": self.start_page,
            "end_page": self.end_page,
        }


@dataclass(frozen=True)
class OutlineRecord:
    """One document's outline sections, or why a page has none."""

    status: str
    page_total: int = 0
    sections: tuple[OutlineSection, ...] = ()

    @cached_property
    def _starts(self) -> list[int]:
        return [row.start_page for row in self.sections]

    def locate(self, page: int) -> tuple[int | None, str | None]:
        """``(section index, None)``, or ``(None, unsectioned reason)``."""
        if self.status in ("not-harvested", "cache-invalid"):
            return None, self.status
        if not self.sections:
            return None, "no-outline"
        index = bisect_right(self._starts, page) - 1
        if index < 0:
            return None, "before-first-heading"
        if page > self.sections[index].end_page:
            # The index pages came from a different page count than the
            # outline: the cache entry does not describe these bytes.
            return None, "cache-invalid"
        return index, None


def _clean_heading(title: str) -> str:
    text = unicodedata.normalize("NFC", title)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return " ".join(text.split())[:MAX_SECTION_TITLE]


def normalize_outline(
    rows: Sequence[tuple[int, str, int | None]], page_total: int
) -> tuple[str, list[OutlineSection]]:
    """Turn raw outline rows into page-owning sections (``status, sections``).

    ``rows`` are ``(level, title, page or None)`` in outline order, as
    ``tools/material_toc.outline_rows`` reads them. Rows without a page inside
    the document, or without a title, are dropped. Ancestor paths come from
    outline order; ownership comes from page order: when several headings start
    on one page, the last one in outline order owns it (the deepest heading of
    that page). Status is ``absent`` with no rows and ``unusable`` when no row
    survives; otherwise ``present``.
    """
    if not rows:
        return "absent", []
    stack: list[str] = []
    usable: list[tuple[int, int, str, int, tuple[str, ...]]] = []
    for order, (raw_level, raw_title, page) in enumerate(rows):
        level = max(0, int(raw_level))
        title = _clean_heading(str(raw_title))
        del stack[level:]
        path = tuple(stack[-MAX_SECTION_PATH:])
        stack.append(title)
        if not title or not isinstance(page, int) or isinstance(page, bool):
            continue
        if not 1 <= page <= page_total:
            continue
        usable.append((page, order, title, level, path))
    if not usable:
        return "unusable", []
    usable.sort(key=lambda row: (row[0], row[1]))
    owners = [row for i, row in enumerate(usable)
              if i + 1 == len(usable) or usable[i + 1][0] != row[0]]
    sections: list[OutlineSection] = []
    for i, (page, _order, title, level, path) in enumerate(owners[:MAX_OUTLINE_SECTIONS]):
        end = owners[i + 1][0] - 1 if i + 1 < len(owners) else page_total
        sections.append(OutlineSection(title, level, path, page, end))
    if len(owners) > MAX_OUTLINE_SECTIONS:
        last = sections[-1]
        sections[-1] = OutlineSection(last.title, last.level, last.path,
                                      last.start_page, page_total)
    return "present", sections


def outline_payload(
    sha256: str, material: str, page_total: int, status: str,
    sections: Sequence[OutlineSection], generator: str,
) -> dict[str, object]:
    """The one cache-file shape for ``generated/material-outlines/<sha256>.json``."""
    return {
        "_generated": {
            "generator": generator,
            "warning": f"GENERATED file - do not edit; rebuilt by python {generator} --refresh",
        },
        "schema_version": OUTLINE_SCHEMA_VERSION,
        "normalizer": OUTLINE_NORMALIZER,
        "sha256": sha256,
        "material": material,
        "page_total": page_total,
        "status": status,
        "sections": [section.to_dict() for section in sections],
    }


def _strict_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_outline_payload(data: object, sha256: str) -> OutlineRecord | None:
    """A validated outline record, or None when the payload is not one.

    Fails closed on any deviation from ``outline_payload``: wrong digest,
    schema or normalizer, unknown status, sections out of order, overlapping,
    or outside the page count.
    """
    if not isinstance(data, dict):
        return None
    if _strict_int(data.get("schema_version")) != OUTLINE_SCHEMA_VERSION:
        return None
    if data.get("normalizer") != OUTLINE_NORMALIZER or data.get("sha256") != sha256:
        return None
    status = data.get("status")
    page_total = _strict_int(data.get("page_total"))
    raw_sections = data.get("sections")
    if (status not in OUTLINE_STATUSES or page_total is None or page_total < 0
            or not isinstance(raw_sections, list)
            or len(raw_sections) > MAX_OUTLINE_SECTIONS
            or (status == "present") != bool(raw_sections)):
        return None
    sections: list[OutlineSection] = []
    previous_end = 0
    for row in raw_sections:
        if not isinstance(row, dict):
            return None
        title = row.get("title")
        level = _strict_int(row.get("level"))
        start = _strict_int(row.get("start_page"))
        end = _strict_int(row.get("end_page"))
        path = row.get("path")
        if (not isinstance(title, str) or not title or len(title) > MAX_SECTION_TITLE
                or level is None or level < 0 or start is None or end is None
                or not isinstance(path, list) or len(path) > MAX_SECTION_PATH
                or not all(isinstance(part, str) for part in path)
                or start <= previous_end or end < start or end > page_total):
            return None
        sections.append(OutlineSection(title, level, tuple(path), start, end))
        previous_end = end
    return OutlineRecord(str(status), page_total, tuple(sections))


def get_outline_base_dir(repo_root: Path) -> Path:
    return repo_root / "generated" / OUTLINE_TOP_DIR


def load_outline(
    repo_root: Path, sha256: str, *, observations: LiveMaterialObservations | None = None,
) -> OutlineRecord:
    """The cached outline for one digest; never raises for a bad cache entry."""
    if _HEX64_RE.match(sha256) is None:
        return OutlineRecord("cache-invalid")
    path = get_outline_base_dir(repo_root) / f"{sha256}.json"
    try:
        raw = path.read_bytes() if observations is None else observations.read_bytes(path)
    except FileNotFoundError:
        return OutlineRecord("not-harvested")
    except OSError:
        return OutlineRecord("cache-invalid")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return OutlineRecord("cache-invalid")
    record = parse_outline_payload(data, sha256)
    return record if record is not None else OutlineRecord("cache-invalid")


def span_pages_for(best: int, pages: Sequence[int]) -> str:
    """The house-style page range around the best page, at most 20 pages.

    Grows from ``best`` through neighbouring matched pages at most two pages
    apart, so a section's adjacent hits read as one range and a distant hit
    in the same group does not widen it.
    """
    ordered = sorted(set(pages) | {best})
    i = ordered.index(best)
    lo = hi = i
    while (lo > 0 and ordered[lo] - ordered[lo - 1] <= 2
           and ordered[hi] - ordered[lo - 1] < MAX_SPAN_PAGES):
        lo -= 1
    while (hi + 1 < len(ordered) and ordered[hi + 1] - ordered[hi] <= 2
           and ordered[hi + 1] - ordered[lo] < MAX_SPAN_PAGES):
        hi += 1
    start, end = ordered[lo], ordered[hi]
    return f"pdf p. {start}" if start == end else f"pdf pp. {start}-{end}"


@dataclass(frozen=True)
class MaterialBinding:
    """One route's claim on one physical material file.

    ``path`` is the materials-root-relative file the route's locator resolved
    to. Two bindings of one digest may name different files with identical
    bytes; the digest says the bytes are equivalent, the path says which file
    a route actually names, and a scoped request must pick a binding whose
    path it asked for.
    """

    module: str
    unit: str
    route: str
    single_file: bool
    path: str

    def to_dict(self) -> dict[str, object]:
        return {
            "module": self.module,
            "unit": self.unit,
            "route": self.route,
            "single_file": self.single_file,
            "path": self.path,
        }


@dataclass(frozen=True)
class FileStatSnapshot:
    path: str
    size: int
    mtime_ns: int
    ctime_ns: int
    sha256: str


@dataclass(frozen=True)
class DocRecord:
    sha256: str
    material: str
    pages_total: int
    pages_indexed: int
    pages_without_text: int


@dataclass(frozen=True)
class ExcludedRecord:
    sha256: str
    material: str
    reason: str


@dataclass(frozen=True)
class SearchHit:
    rank: int
    sha256: str
    page: int
    snippet: str
    score: float
    material: str
    title: str
    is_mapped: bool
    bindings: list[dict[str, object]]
    bindings_total: int
    #: Registered source identity for this exact file, or ``None`` when no
    #: source claims it and when only a folder owns it (R3E-02).
    bibliographic: dict[str, object] | None = None
    span_reference: dict[str, object] | None = None
    material_reference: dict[str, object] | None = None
    section: dict[str, object] | None = None
    unsectioned: str | None = None
    pages: list[int] = field(default_factory=list)
    pages_total: int = 0
    span_pages: str = ""
    blocks: list[dict[str, object]] = field(default_factory=list)
    channels: list[str] = field(default_factory=lambda: ["lexical"])
    machine_read: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "rank": self.rank,
            "sha256": self.sha256,
            "page": self.page,
            "snippet": self.snippet,
            "score": self.score,
            "material": self.material,
            "title": self.title,
            "bibliographic": self.bibliographic,
            "is_mapped": self.is_mapped,
            "bindings": self.bindings,
            "bindings_total": self.bindings_total,
            "span_reference": self.span_reference,
            "material_reference": self.material_reference,
            "section": self.section,
            "unsectioned": self.unsectioned,
            "pages": self.pages,
            "pages_total": self.pages_total,
            "span_pages": self.span_pages,
            # R3.1 / D-R3-5: where a label is printed, never which values
            # belong to it; never input to claim admission.
            "channels": self.channels,
            "blocks": self.blocks,
            "block_attribution": BLOCK_ATTRIBUTION if self.blocks else None,
            **({"machine_read": True} if self.machine_read else {}),
        }


class PageGuide(TypedDict):
    """Additional pages of one ranked group, sharing its verified path and digest."""

    rank: int
    alternatives: list[dict[str, object]]
    omitted: int


@dataclass
class SearchResult:
    status: str  # "ok" or "unavailable"
    query: str = ""
    has_more: bool = False
    hits: list[dict[str, object]] = field(default_factory=list)
    fingerprint: str | None = None
    freshness: dict[str, object] | None = None
    coverage: dict[str, object] | None = None
    reason: str | None = None
    message: str | None = None
    expansion: dict[str, object] | None = None
    scan_truncated: bool = False
    scope: dict[str, object] | None = None
    observations_sha256: str | None = None
    structure_coverage: dict[str, object] | None = None
    completeness: dict[str, object] | None = None
    total_hits: int | None = None
    total_hits_known: bool = False
    retrieval_mode: RetrievalMode | Literal["lexical-fallback"] = "lexical"
    semantic_index_status: SemanticStatus | Literal["not-requested"] = "not-requested"
    semantic: dict[str, object] | None = None
    # Internal to the request. Research context needs all registry owners of
    # each hit path, even when one exact-file owner supplies its bibliography.
    source_owners: dict[str, list[str]] = field(default_factory=dict)
    # Internal: what the readable reply says beside the hits.
    others: list[list[int]] = field(default_factory=list)
    own_count: int = 0
    words: WordsHeld | None = None
    documents_searched: int | None = None  # None: the whole library
    # Research-only projection. Never changes the material-search wire format.
    page_guide: list[PageGuide] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "schema_version": RESPONSE_SCHEMA_VERSION,
            "contract": "material-search-v1",
            "status": self.status,
            "query": self.query,
            "has_more": self.has_more,
            "hits": self.hits,
        }
        if self.status == "ok":
            out["retrieval_mode"] = self.retrieval_mode
            out["semantic_index_status"] = self.semantic_index_status
            out["fingerprint"] = self.fingerprint or ""
            out["freshness"] = self.freshness or {
                "matches_text_cache": True,
                "changed_shas": [],
            }
            out["coverage"] = self.coverage or {}
            if self.scope is not None:
                out["scope"] = self.scope
            out["expansion"] = self.expansion
            out["scan_truncated"] = self.scan_truncated
            if self.structure_coverage is not None:
                out["structure_coverage"] = self.structure_coverage
            if self.observations_sha256 is not None:
                out["observations_sha256"] = self.observations_sha256
            if self.completeness is not None:
                out["completeness"] = self.completeness
        else:
            out["reason"] = self.reason
            out["message"] = self.message
            if self.completeness is not None:
                out["completeness"] = self.completeness
        if self.semantic is not None:
            out["semantic"] = self.semantic
        return out


@dataclass(frozen=True)
class ScopedMaterial:
    """One PDF the requested source or material scope contains.

    ``reason`` is ``None`` when the live bytes are indexed with text and can
    match; otherwise it names why this member is not searchable.
    """

    material: str
    sha256: str | None
    reason: str | None = None


@dataclass(frozen=True)
class RequestedScope:
    """The source/material scope before the unit/module intersection."""

    source_id: str | None
    material: str | None
    members: tuple[ScopedMaterial, ...] = ()
    unavailable_reason: str | None = None
    incompatible: bool = False

    @property
    def shas(self) -> set[str]:
        """Every live digest the scope observed, searchable or not."""
        return {member.sha256 for member in self.members if member.sha256}

    @property
    def searchable_shas(self) -> set[str]:
        """The digests this scope can actually match in the index.

        SQL can only match digests, so eligibility is a digest-level fact; a
        member carrying a reason must not contribute candidates, and a member
        without one must not be absent from the candidate set.
        """
        return {member.sha256 for member in self.members
                if member.reason is None and member.sha256}

    @property
    def searchable(self) -> int:
        return sum(1 for member in self.members if member.reason is None)

    def preferred_paths(self) -> dict[str, str]:
        """One deterministic searchable path per digest.

        Only members this request can search name a result's physical file; a
        path whose bytes are not in the index must never become the identity
        of a hit that came from an equivalent file.
        """
        preferred: dict[str, str] = {}
        for member in sorted(self.members, key=lambda member: member.material):
            if member.reason is None and member.sha256:
                preferred.setdefault(member.sha256, member.material)
        return preferred


@dataclass
class _LiveState:
    """Live material facts resolved once per search call."""

    bindings_by_sha: dict[str, list[MaterialBinding]]
    route_sha_to_path: dict[str, str]
    dead_shas: set[str]
    allowed_shas: set[str] | None
    live_paths: dict[str, str]
    verified: dict[str, str]
    materials_root: Path
    observations: LiveMaterialObservations


_SCOPE_UNINDEXED_LIMIT = 20


class GenerationError(Exception):
    """Raised when an index file cannot be opened or validated."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class ObservationsChanged(StaleSnapshot):
    """The live state a paged continuation was bound to moved between pages.

    A ``StaleSnapshot`` so it carries exit 3 and the retryable gateway code:
    nothing was changed, and re-running from offset 0 is the whole remedy. The
    handler names the operation's own refusal site, as it does for every other
    refusal this store module raises.
    """


def get_search_base_dir(repo_root: Path) -> Path:
    return repo_root / "generated" / SEARCH_TOP_DIR


def get_text_cache_dir(repo_root: Path) -> Path:
    """The page-text cache this index is built from (``tools/material_text.py``)."""
    return repo_root / "generated" / TEXT_CACHE_TOP_DIR


def compute_text_cache_fingerprint(
    valid_records: Sequence[tuple[str, int, str, Sequence[str]]],
    excluded_records: Sequence[tuple[str, str]] = (),
) -> str:
    """Compute deterministic fingerprint F of the text cache (D3).

    F = sha256(schema_version, tokenizer, sorted (sha256, pages, extractor, pages_sha256)
    of every valid cache index.json, plus sorted excluded entries).
    """
    hasher = hashlib.sha256()
    hasher.update(f"schema_v{SCHEMA_VERSION}\0{INDEX_TOKENIZER}\n".encode())
    for sha, pages, extractor, pages_sha256 in sorted(valid_records, key=lambda r: r[0]):
        joined_hashes = ",".join(pages_sha256)
        hasher.update(f"V:{sha}:{pages}:{extractor}:{joined_hashes}\n".encode())
    for sha, reason in sorted(excluded_records, key=lambda r: r[0]):
        hasher.update(f"E:{sha}:{reason}\n".encode())
    return hasher.hexdigest()


def _has_no_symlink_parents(
    file_path: Path,
    materials_root: Path,
    dir_cache: dict[Path, bool],
) -> bool:
    """Verify every directory between materials_root and file_path.parent is a real directory."""
    cur = file_path.parent
    chain: list[Path] = []
    while cur != materials_root:
        known = dir_cache.get(cur)
        if known is not None:
            if not known:
                for p in chain:
                    dir_cache[p] = False
                return False
            break
        if cur.parent == cur:
            return False
        chain.append(cur)
        cur = cur.parent
    for d in reversed(chain):
        try:
            st = d.lstat()
            ok = stat.S_ISDIR(st.st_mode)
        except OSError:
            ok = False
        dir_cache[d] = ok
        if not ok:
            for rem in chain:
                if rem not in dir_cache:
                    dir_cache[rem] = False
            return False
    return True


def resolve_file_sha256(
    file_path: Path,
    materials_root: Path,
    files: Mapping[str, FileStatSnapshot] | None,
    memo: dict[Path, str],
    *,
    dir_cache: dict[Path, bool] | None = None,
) -> str:
    """Resolve a material file's SHA-256: stat first against the index table, hash on mismatch (D7)."""
    cached = memo.get(file_path)
    if cached is not None:
        return cached.removeprefix("sha256:")

    resolved: Path | None = None
    if files:
        rel_key: str | None = None
        local_dirs = dir_cache if dir_cache is not None else {}
        try:
            candidate_rel = file_path.relative_to(materials_root).as_posix()
        except ValueError:
            candidate_rel = None
        if candidate_rel is not None and _has_no_symlink_parents(
            file_path, materials_root, local_dirs
        ):
            try:
                st = file_path.lstat()
            except OSError:
                st = None
            if st is not None and stat.S_ISREG(st.st_mode):
                snap = files.get(candidate_rel)
                if (
                    snap is not None
                    and st.st_size == snap.size
                    and st.st_mtime_ns == snap.mtime_ns
                    and st.st_ctime_ns == snap.ctime_ns
                ):
                    val = f"sha256:{snap.sha256}"
                    memo[file_path] = val
                    return snap.sha256
        else:
            resolved = file_path.resolve()
            cached = memo.get(resolved)
            if cached is not None:
                memo[file_path] = cached
                return cached.removeprefix("sha256:")
            try:
                rel_key = resolved.relative_to(materials_root.resolve()).as_posix()
            except ValueError:
                rel_key = None
            if rel_key is not None:
                snap = files.get(rel_key)
                if snap is not None:
                    try:
                        st = file_path.stat()
                        if (
                            st.st_size == snap.size
                            and st.st_mtime_ns == snap.mtime_ns
                            and st.st_ctime_ns == snap.ctime_ns
                        ):
                            val = f"sha256:{snap.sha256}"
                            memo[file_path] = val
                            memo[resolved] = val
                            return snap.sha256
                    except OSError:
                        pass

    if resolved is None:
        resolved = file_path.resolve()
        cached = memo.get(resolved)
        if cached is not None:
            memo[file_path] = cached
            return cached.removeprefix("sha256:")
    digest = sha256_file(file_path, memo).removeprefix("sha256:")
    memo[file_path] = f"sha256:{digest}"
    return digest


def material_bindings_with_paths(
    repo: Repo,
    files: Mapping[str, FileStatSnapshot] | None = None,
    memo: dict[Path, str] | None = None,
    *,
    observations: LiveMaterialObservations | None = None,
) -> tuple[dict[str, list[MaterialBinding]], dict[str, str]]:
    """Map each material SHA-256 to all of its (module, unit, route, single_file) bindings
    and its relative path under materials/ (D7, D8, Step 5.1).
    """
    hash_memo: dict[Path, str] = memo if memo is not None else {}
    dir_cache: dict[Path, bool] = {}
    location_cache: dict[str, object] = {}
    materials_root = repo.learningos_root / "materials"
    bindings_by_sha: dict[str, list[MaterialBinding]] = {}
    seen_per_sha: dict[str, set[MaterialBinding]] = {}
    sha_to_rel_path: dict[str, str] = {}

    for _unit_id, unit in sorted(repo.units.items()):
        sm = repo.module_source_maps.get(unit.module_id)
        if not isinstance(sm, dict):
            continue
        for route in unit_routes(sm, unit.module_id, unit.id):
            if not isinstance(route, dict):
                continue
            route_id = str(route.get("id") or "")
            if not route_id:
                continue
            resolved_files = resolve_route_material_files(
                repo, route, location_cache=location_cache,
                observe_link=observations.observe_binding if observations is not None else None,
            )
            if not resolved_files:
                continue
            single_file = len(resolved_files) == 1
            for rf in resolved_files:
                fpath = Path(rf.path)
                try:
                    relative_path = fpath.relative_to(materials_root).as_posix()
                except ValueError:
                    relative_path = fpath.name
                try:
                    if observations is None:
                        sha = resolve_file_sha256(
                            fpath, materials_root, files, hash_memo, dir_cache=dir_cache
                        )
                    else:
                        sha = observations.observe_file(
                            relative_path, minimum=ProofStrength.INDEX_MATCH,
                            indexed=(files or {}).get(relative_path), materials_root=materials_root,
                            pdf_only=False,
                        ).sha256
                except (MaterialPathError, OSError):
                    continue
                if sha not in sha_to_rel_path:
                    sha_to_rel_path[sha] = relative_path
                binding = MaterialBinding(
                    module=unit.module_id,
                    unit=unit.id,
                    route=route_id,
                    single_file=single_file,
                    path=relative_path,
                )
                seen = seen_per_sha.setdefault(sha, set())
                if binding not in seen:
                    seen.add(binding)
                    bindings_by_sha.setdefault(sha, []).append(binding)

    return bindings_by_sha, sha_to_rel_path


def material_bindings(
    repo: Repo,
    files: Mapping[str, FileStatSnapshot] | None = None,
    memo: dict[Path, str] | None = None,
) -> dict[str, list[MaterialBinding]]:
    """Map each material SHA-256 to all of its (module, unit, route, single_file) bindings (Step 5.1)."""
    bindings_by_sha, _paths = material_bindings_with_paths(repo, files=files, memo=memo)
    return bindings_by_sha


def _index_stat_key(path: Path) -> tuple[int, int, int, int, int]:
    st = os.stat(path)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


class IndexReader:
    """Pins a single immutable self-describing index file in read-only mode (D4, D6, D14)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._con: sqlite3.Connection | None = None
        self._opened_stat: tuple[int, int, int, int, int] | None = None
        self.meta: dict[str, str] = {}
        self.docs: dict[str, DocRecord] = {}
        self.files: dict[str, FileStatSnapshot] = {}
        self.cache_records: dict[str, tuple[int, int]] = {}
        self.excluded: list[ExcludedRecord] = []
        self.layout: dict[str, str] = {}
        #: Pages whose words the Mac's recogniser read (`store/materials/machine_read.py`).
        self.machine_read: dict[str, list[int]] = {}

    def connect(self) -> sqlite3.Connection:
        if self._con is not None:
            return self._con
        if not self.db_path.is_file():
            raise GenerationError("index_missing", f"Database file missing: {self.db_path}")

        try:
            opened_stat = _index_stat_key(self.db_path)
        except OSError as exc:
            raise GenerationError(
                "index_missing", f"Database file missing: {self.db_path}"
            ) from exc
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(uri, uri=True, timeout=5.0)
            con.execute("BEGIN")
            try:
                if _index_stat_key(self.db_path) != opened_stat:
                    raise GenerationError(
                        "index_changed",
                        "Material search index generation changed while opening.",
                    )
            except OSError as exc:
                raise GenerationError(
                    "index_changed",
                    f"Material search index became unavailable while opening: {exc}",
                ) from exc
            cur = con.cursor()
            cur.execute("SELECT key, value FROM meta;")
            meta_rows = cur.fetchall()
            meta: dict[str, str] = {}
            for k, v in meta_rows:
                if not isinstance(k, str) or not isinstance(v, str):
                    raise GenerationError(
                        "index_corrupt", "Index meta table contains non-text values."
                    )
                meta[k] = v

            # Version and tokenizer first: an index another schema built lacks
            # this schema's keys, and that is "rebuild", not "corrupt".
            if "schema_version" not in meta or "tokenizer" not in meta:
                raise GenerationError(
                    "index_corrupt",
                    "Index metadata table is missing schema_version or tokenizer.",
                )
            try:
                schema_ver = int(meta["schema_version"])
            except ValueError as exc:
                raise GenerationError(
                    "index_corrupt", "Index metadata contains invalid numeric values."
                ) from exc

            if schema_ver != SCHEMA_VERSION:
                raise GenerationError(
                    "index_incompatible",
                    f"Search index schema version mismatch: expected {SCHEMA_VERSION}, got {schema_ver}. "
                    "Rebuild with `python tools/build_material_search_index.py`.",
                )

            if meta["tokenizer"] != INDEX_TOKENIZER:
                raise GenerationError(
                    "index_incompatible",
                    f"Search index tokenizer mismatch: expected {INDEX_TOKENIZER!r}, got {meta['tokenizer']!r}. "
                    "Rebuild with `python tools/build_material_search_index.py`.",
                )

            if not REQUIRED_META_KEYS.issubset(meta.keys()):
                missing = sorted(REQUIRED_META_KEYS - meta.keys())
                raise GenerationError(
                    "index_corrupt",
                    f"Index metadata table is missing required keys: {', '.join(missing)}",
                )

            try:
                for int_key in (
                    "documents_indexed",
                    "documents_total",
                    "documents_without_text",
                    "pages_indexed",
                    "pages_without_text",
                    "pages_total",
                    "structured_pages",
                    "fallback_pages",
                ):
                    int(meta[int_key])
            except ValueError as exc:
                raise GenerationError(
                    "index_corrupt", "Index metadata contains invalid numeric values."
                ) from exc

            docs: dict[str, DocRecord] = {}
            cur.execute(
                "SELECT sha256, material, pages_total, pages_indexed, pages_without_text FROM docs;"
            )
            for row in cur.fetchall():
                sha = str(row[0])
                docs[sha] = DocRecord(
                    sha256=sha,
                    material=str(row[1]),
                    pages_total=int(row[2]),
                    pages_indexed=int(row[3]),
                    pages_without_text=int(row[4]),
                )

            files: dict[str, FileStatSnapshot] = {}
            cur.execute("SELECT path, size, mtime_ns, ctime_ns, sha256 FROM files;")
            for row in cur.fetchall():
                rel_p = str(row[0])
                files[rel_p] = FileStatSnapshot(
                    path=rel_p,
                    size=int(row[1]),
                    mtime_ns=int(row[2]),
                    ctime_ns=int(row[3]),
                    sha256=str(row[4]),
                )

            cache_records: dict[str, tuple[int, int]] = {}
            cur.execute("SELECT sha256, size, mtime_ns FROM cache_records;")
            for row in cur.fetchall():
                cache_records[str(row[0])] = (int(row[1]), int(row[2]))

            excluded: list[ExcludedRecord] = []
            cur.execute("SELECT sha256, material, reason FROM excluded ORDER BY sha256;")
            for row in cur.fetchall():
                excluded.append(
                    ExcludedRecord(
                        sha256=str(row[0]),
                        material=str(row[1]),
                        reason=str(row[2]),
                    )
                )

            layout: dict[str, str] = {}
            cur.execute("SELECT sha256, status FROM doc_layout;")
            for row in cur.fetchall():
                layout[str(row[0])] = str(row[1])
            cur.execute("SELECT 1 FROM page_blocks LIMIT 0;")
            cur.execute("SELECT 1 FROM material_fts LIMIT 0;")

            self.meta = meta
            self.layout = layout
            self.machine_read = json.loads(meta.get("machine_read", "{}"))
            self.docs = docs
            self.files = files
            self.cache_records = cache_records
            self.excluded = excluded
            self._opened_stat = opened_stat
            self._con = con
            return con
        except GenerationError:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
            raise
        except (sqlite3.DatabaseError, ValueError, TypeError) as exc:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
            raise GenerationError(
                "index_corrupt", f"Cannot open or validate search index: {exc}"
            ) from exc

    def page_blocks(self, sha: str, page_no: int) -> list[Block]:
        """The layout blocks the index holds for one physical page (R3.1)."""
        con = self.connect()
        rows = con.execute(
            "SELECT block_id, block_kind, label, text_snippet FROM page_blocks "
            "WHERE sha256 = ? AND page_no = ? ORDER BY block_id;", (sha, page_no)
        ).fetchall()
        return [Block(page_no, str(r[0]), str(r[1]), str(r[2]), str(r[3])) for r in rows]

    def pages_naming(self, names: Iterable[str]) -> frozenset[int]:
        """Row numbers of the pages on which one of the names stands as a phrase."""
        phrases = [
            f'"{" ".join(words)}"' + ("" if name.isupper() else "*")
            for name in names if (words := normalize_query_terms(name))
        ]
        if not phrases:
            return frozenset()
        rows = self.connect().execute(
            "SELECT rowid FROM material_fts WHERE material_fts MATCH ?;", (" OR ".join(phrases),)
        )
        return frozenset(int(row[0]) for row in rows)

    def structure_coverage(self, shas: Iterable[str] | None) -> dict[str, object]:
        """Pages whose document was layout-parsed vs pages searched as plain prose.

        ``shas`` is the searched set (``None``: every indexed document). Only
        documents the index holds count; labels stay layout heuristics.
        """
        chosen = self.docs if shas is None else {
            sha: self.docs[sha] for sha in shas if sha in self.docs}
        structured = sum(doc.pages_total for sha, doc in chosen.items()
                         if self.layout.get(sha) == LAYOUT_PARSED)
        total = sum(doc.pages_total for doc in chosen.values())
        return {"structured_pages": structured, "fallback_pages": total - structured,
                "parser": self.meta.get("block_parser", ""),
                "attribution": BLOCK_ATTRIBUTION}

    def close(self) -> None:
        if self._con is not None:
            try:
                self._con.close()
            except sqlite3.Error:
                pass
            self._con = None

    def __enter__(self) -> IndexReader:
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()


def _find_newest_index_file(base_dir: Path) -> Path | None:
    if not base_dir.is_dir():
        return None
    candidates: list[tuple[int, str, Path]] = []
    for entry in base_dir.iterdir():
        if not entry.is_file() or not _INDEX_FILE_RE.match(entry.name):
            continue
        try:
            st = entry.stat()
            candidates.append((st.st_mtime_ns, entry.name, entry))
        except OSError:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def open_index(repo_root: Path, index_path: Path | None = None) -> IndexReader:
    """Open the newest published self-describing index file in read-only mode (Step 4.5)."""
    target = index_path
    if target is None:
        base_dir = get_search_base_dir(repo_root)
        target = _find_newest_index_file(base_dir)
        if target is None:
            raise GenerationError(
                "index_missing",
                "Search index has not been built. Run `python tools/build_material_search_index.py`.",
            )
    elif not target.is_file():
        raise GenerationError(
            "index_missing",
            f"Search index file does not exist: {target}",
        )

    reader = IndexReader(target)
    reader.connect()
    return reader


def resolve_doc_prefix(repo_root: Path, prefix: str) -> tuple[str, str, int] | None:
    """Resolve a 12-hex-char SHA-256 handle prefix from the search index docs."""
    try:
        reader = open_index(repo_root)
    except GenerationError:
        return None
    try:
        matches = [
            (sha, doc.material, doc.pages_total)
            for sha, doc in reader.docs.items()
            if sha.startswith(prefix)
        ]
    finally:
        reader.close()
    if len(matches) != 1:
        return None
    return matches[0]


def check_index_integrity(
    repo_root: Path, index_path: Path | None = None
) -> tuple[str, Path, dict[str, str]]:
    """Run full SQLite and FTS5 integrity checks on the active index (D14, --check)."""
    reader = open_index(repo_root, index_path=index_path)
    db_path = reader.db_path
    meta = dict(reader.meta)
    try:
        con = reader.connect()
        cur = con.cursor()
        rows = cur.execute("PRAGMA integrity_check;").fetchall()
        if rows != [("ok",)]:
            raise GenerationError("index_corrupt", f"PRAGMA integrity_check failed: {rows}")
        row_count_row = cur.execute("SELECT count(*) FROM material_fts;").fetchone()
        row_count = int(row_count_row[0]) if row_count_row else -1
        expected_pages = int(meta["pages_indexed"])
        if row_count != expected_pages:
            raise GenerationError(
                "index_corrupt",
                f"FTS row count {row_count} does not match recorded pages_indexed {expected_pages}.",
            )
    except sqlite3.DatabaseError as exc:
        raise GenerationError("index_corrupt", f"Integrity check failed: {exc}") from exc
    finally:
        reader.close()

    # Run FTS5's internal virtual-table integrity-check command
    con_fts: sqlite3.Connection | None = None
    try:
        checked_path = scoped_write_target(
            repo_root, db_path.absolute(), ("generated/material-search/**",),
        )
        con_fts = sqlite3.connect(checked_path.as_uri() + "?mode=rw", uri=True, timeout=5.0)
        con_fts.execute(
            "INSERT INTO material_fts(material_fts, rank) VALUES('integrity-check', 1);"
        )
    except (sqlite3.DatabaseError, WriteScopeError) as exc:
        raise GenerationError("index_corrupt", f"FTS5 integrity-check failed: {exc}") from exc
    finally:
        if con_fts is not None:
            try:
                con_fts.close()
            except sqlite3.Error:
                pass

    return meta["fingerprint"], db_path, meta


def save_page_picture(repo_root: Path, digest: str, page: int, drawn: bytes) -> Path:
    """Keep one drawn page as a private, disposable JPEG and drop the ones older than a day."""
    directory = get_search_base_dir(repo_root) / "pictures"
    if directory.resolve() != directory:
        raise OSError("the picture directory is redirected")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise OSError("the picture directory is not private")
    # Sweep only our own names. Never follow a redirected entry.
    cutoff = time.time() - 24 * 3600
    for old in directory.iterdir():
        if re.fullmatch(r"[a-f0-9]{64}-[0-9]+\.jpg", old.name) and not old.is_symlink():
            try:
                if old.is_file() and old.stat().st_mtime < cutoff:
                    old.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
    name = directory / path_segment(f"{digest}-{page}.jpg")
    atomic_write_bytes_exclusive(name, drawn, boundary=directory, durable=False, mode=0o600, error_factory=OSError)
    return name


def unrefreshed_pdfs(repo_root: Path) -> list[str]:
    """PDFs added, changed or removed since the last refresh, by size and time alone."""
    try:
        stamp = json.loads((get_search_base_dir(repo_root) / "refresh.json").read_text(encoding="utf-8"))
        seen = {rel: row["stat"][2:4] for rel, row in stamp["files"].items() if rel.lower().endswith(".pdf")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []  # never refreshed: there is nothing to compare with
    base = repo_root.parent / "materials"
    if base.is_symlink() or not base.is_dir():
        return []
    now = {}
    for directory, dirnames, names in os.walk(base, followlinks=False):
        dirnames[:] = [d for d in dirnames if not Path(directory, d).is_symlink()]
        for name in names:
            path = Path(directory, name)
            if name.lower().endswith(".pdf"):
                try:
                    st = path.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    now[path.relative_to(base).as_posix()] = [st.st_size, st.st_mtime_ns]
    return sorted(rel for rel in seen.keys() | now.keys() if seen.get(rel) != now.get(rel))


def _compute_text_cache_freshness(
    repo_root: Path, recorded_cache: Mapping[str, tuple[int, int]]
) -> dict[str, object]:
    """Compare recorded cache index.json stats with current text-cache directory (D6, D7, Step 4.5)."""
    cache_dir = get_text_cache_dir(repo_root)
    live_stats: dict[str, tuple[int, int]] = {}
    if cache_dir.is_dir():
        try:
            for entry in sorted(cache_dir.iterdir()):
                if entry.is_dir() and _HEX64_RE.match(entry.name) is not None:
                    idx_file = entry / "index.json"
                    try:
                        st = idx_file.stat()
                        live_stats[entry.name] = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        live_stats[entry.name] = (-1, -1)
        except OSError:
            pass

    all_shas = sorted(set(recorded_cache.keys()) | set(live_stats.keys()))
    changed_shas: list[str] = []
    for sha in all_shas:
        rec = recorded_cache.get(sha)
        live = live_stats.get(sha)
        if rec is None or live is None or rec != live:
            changed_shas.append(sha)

    return {
        "matches_text_cache": len(changed_shas) == 0,
        "changed_shas": changed_shas,
    }


def _build_coverage_block(
    reader: IndexReader,
    bindings_by_sha: Mapping[str, Sequence[MaterialBinding]],
    route_sha_to_path: Mapping[str, str],
    dead_shas: set[str],
    unit_id: str | None,
    module_id: str | None,
    *,
    scope_complete: bool | None = None,
    live_paths: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Build the response coverage block (D9, Step 5.4).

    Global corpus statistics are always the index's own totals. When a
    source/material scope was requested, the caller supplies
    ``scope_complete``: completeness is then a statement about that scope
    (every requested PDF indexed with text), never about route coverage.
    """
    docs_without_text: list[dict[str, object]] = []
    for sha in sorted(reader.docs.keys()):
        doc = reader.docs[sha]
        if doc.pages_indexed == 0:
            docs_without_text.append(
                {
                    "sha256": doc.sha256,
                    "material": (live_paths or {}).get(sha, ""),
                    "pages_total": doc.pages_total,
                    "pages_without_text": doc.pages_without_text,
                }
            )

    excluded_entries: list[dict[str, object]] = [
        {
            "sha256": ex.sha256,
            "material": ex.material,
            "reason": ex.reason,
        }
        for ex in reader.excluded
    ]
    excluded_by_sha = {ex.sha256: ex for ex in reader.excluded}

    unindexed_route_materials: list[dict[str, object]] = []
    unindexed_route_shas: set[str] = set()

    for sha in sorted(bindings_by_sha.keys()):
        mat_path = route_sha_to_path.get(sha, "")
        # Non-PDF materials are out of scope for PDF text-cache indexing (§8 Q2)
        if mat_path and not mat_path.lower().endswith(".pdf"):
            continue
        doc_rec = reader.docs.get(sha)
        reason: str | None = None
        if sha in excluded_by_sha:
            ex_reason = excluded_by_sha[sha].reason
            reason = (
                "legacy — run --refresh"
                if ex_reason == "legacy — run --refresh"
                else "cache-entry-invalid"
            )
        elif doc_rec is None:
            reason = "not-in-text-cache"
        elif sha in dead_shas:
            reason = "not-in-text-cache"
        elif doc_rec.pages_indexed == 0:
            reason = "no-text"

        if reason is not None:
            unindexed_route_shas.add(sha)
            b_list = bindings_by_sha[sha]
            unindexed_route_materials.append(
                {
                    "sha256": sha,
                    "material": mat_path,
                    "reason": reason,
                    "bindings": [b.to_dict() for b in b_list[:MAX_BINDINGS_RETURNED]],
                    "bindings_total": len(b_list),
                }
            )

    if scope_complete is not None:
        pass
    elif unit_id is not None or module_id is not None:
        scope_complete = True
        for sha, b_list in bindings_by_sha.items():
            mat_path = route_sha_to_path.get(sha, "")
            if mat_path and not mat_path.lower().endswith(".pdf"):
                continue
            in_scope = any(
                (unit_id is None or b.unit == unit_id)
                and (module_id is None or b.module == module_id)
                for b in b_list
            )
            if in_scope and (sha in unindexed_route_shas or sha in dead_shas):
                scope_complete = False
                break
    else:
        scope_complete = not unindexed_route_materials and not dead_shas

    return {
        "documents_indexed": int(reader.meta["documents_indexed"]),
        "documents_total": int(reader.meta["documents_total"]),
        "pages_indexed": int(reader.meta["pages_indexed"]),
        "pages_without_text": int(reader.meta["pages_without_text"]),
        "pages_total": int(reader.meta["pages_total"]),
        "documents_without_text": docs_without_text,
        "excluded_cache_entries": excluded_entries,
        "unindexed_route_materials": unindexed_route_materials,
        "scope_complete": scope_complete,
    }


def _select_span_reference(
    sha: str,
    page: int,
    bindings: Sequence[MaterialBinding],
    unit_id: str | None,
    module_id: str | None,
    *,
    scope_paths: set[str] | None = None,
) -> dict[str, object] | None:
    """Build span_reference from a single-file binding (D17, L5).

    With a requested scope, only a binding whose physical file belongs to that
    scope may be recommended: a route reading a different file with identical
    bytes is a true statement about the digest and a false one about the
    request. Without a scope the historical choice is preserved.
    """
    single_bindings = [
        b for b in bindings if b.single_file
        and (unit_id is None or b.unit == unit_id)
        and (module_id is None or b.module == module_id)
        and (scope_paths is None or b.path in scope_paths)
    ]
    if not single_bindings:
        return None

    chosen = single_bindings[0]

    return {
        "unit": chosen.unit,
        "route": chosen.route,
        "pages": f"pdf p. {page}",
        "extract": True,
        "file_sha256": f"sha256:{sha}",
    }


def _validate_search_request(query: str, limit: int, offset: int) -> str:
    """Validate bounded search arguments and return the stripped query string."""
    if not isinstance(query, str) or not query.strip():
        raise WriteRefused(
            "material.search requires a nonempty query",
            site="material.search.empty-query",
            prefixed=True,
            exit_code=2,
        )
    if len(query) > MAX_QUERY_LENGTH:
        raise WriteRefused(
            f"query length {len(query)} exceeds maximum of {MAX_QUERY_LENGTH} characters",
            site="material.search.query-too-long",
            prefixed=True,
            exit_code=2,
        )
    if (
        not isinstance(offset, int)
        or isinstance(offset, bool)
        or not isinstance(limit, int)
        or isinstance(limit, bool)
        or offset < 0
        or offset > MAX_SEARCH_OFFSET
        or not (1 <= limit <= MAX_SEARCH_LIMIT)
    ):
        raise WriteRefused(
            f"offset must be between 0 and {MAX_SEARCH_OFFSET} and limit between 1 and {MAX_SEARCH_LIMIT}",
            site="material.search.offset-too-large",
            prefixed=True,
            exit_code=2,
        )

    clean_query = query.strip()
    terms = normalize_query_terms(clean_query)
    if not terms:
        raise WriteRefused(
            "material.search query contains no searchable terms after normalization",
            site="material.search.no-terms",
            prefixed=True,
            exit_code=2,
        )
    if len(terms) > MAX_QUERY_TERMS:
        raise WriteRefused(
            f"material.search query has {len(terms)} terms after normalization (maximum is {MAX_QUERY_TERMS})",
            site="material.search.too-many-terms",
            prefixed=True,
            exit_code=2,
        )
    return clean_query


def _load_and_validate_repo(
    repo_root: Path,
    repo: Repo | None,
    unit_id: str | None,
    module_id: str | None,
    *,
    source_id: str | None = None,
    prepared: PreparedSearchContext | None = None,
) -> Repo | None:
    """Load the Repo if needed and refuse unknown unit/module/source filters."""
    loaded_repo = repo
    if loaded_repo is None and prepared is None and (repo_root / "curriculum").is_dir():
        try:
            loaded_repo = load_repo(repo_root)
        except Exception:
            loaded_repo = None

    if loaded_repo is None and prepared is not None:
        if unit_id is not None and unit_id not in prepared.units:
            complaint = with_suggestions(
                f"unknown unit: {unit_id!r}", unit_id, prepared.units)
            raise NotFound(
                "unit", unit_id, prepared.units, message=complaint,
                site="material.search.unknown-unit",
                gateway_message=f"los: {complaint}", exit_code=2)
        if module_id is not None and module_id not in prepared.modules:
            complaint = with_suggestions(
                f"unknown module: {module_id!r}", module_id, prepared.modules)
            raise NotFound(
                "module", module_id, prepared.modules, message=complaint,
                site="material.search.unknown-module",
                gateway_message=f"los: {complaint}", exit_code=2)
        if source_id is not None and source_id not in prepared.sources:
            complaint = with_suggestions(
                f"unknown source: {source_id!r}", source_id, prepared.sources)
            raise NotFound(
                "source", source_id, prepared.sources, message=complaint,
                site="material.search.unknown-source",
                gateway_message=f"los: {complaint}", exit_code=2)
        return None

    if loaded_repo is not None:
        if unit_id is not None and unit_id not in loaded_repo.units:
            complaint = with_suggestions(f"unknown unit: {unit_id!r}", unit_id, loaded_repo.units)
            raise NotFound(
                "unit",
                unit_id,
                loaded_repo.units,
                message=complaint,
                site="material.search.unknown-unit",
                gateway_message=f"los: {complaint}",
                exit_code=2,
            )
        if module_id is not None and module_id not in loaded_repo.modules:
            complaint = with_suggestions(
                f"unknown module: {module_id!r}", module_id, loaded_repo.modules
            )
            raise NotFound(
                "module",
                module_id,
                loaded_repo.modules,
                message=complaint,
                site="material.search.unknown-module",
                gateway_message=f"los: {complaint}",
                exit_code=2,
            )
        if source_id is not None and source_id not in loaded_repo.sources:
            complaint = with_suggestions(
                f"unknown source: {source_id!r}", source_id, loaded_repo.sources
            )
            raise NotFound(
                "source",
                source_id,
                loaded_repo.sources,
                message=complaint,
                site="material.search.unknown-source",
                gateway_message=f"los: {complaint}",
                exit_code=2,
            )
    return loaded_repo


def _filter_allowed_shas(
    bindings_by_sha: Mapping[str, Sequence[MaterialBinding]],
    dead_shas: set[str],
    unit_id: str | None,
    module_id: str | None,
) -> set[str] | None:
    """The digests a unit/module filter admits, or None when unfiltered.

    One function so the live-state pass and the post-scope recomputation cannot
    disagree about which digests the filter admits; they differ only in the
    dead set they are given, never in the rule.
    """
    if unit_id is None and module_id is None:
        return None
    return {
        sha
        for sha, b_list in bindings_by_sha.items()
        if sha not in dead_shas
        and any(
            (unit_id is None or b.unit == unit_id)
            and (module_id is None or b.module == module_id)
            for b in b_list
        )
    }


def _resolve_live_state(
    repo_root: Path,
    loaded_repo: Repo | None,
    reader: IndexReader,
    unit_id: str | None,
    module_id: str | None,
    *,
    prepared: PreparedSearchContext | None = None,
    observations: LiveMaterialObservations | None = None,
) -> _LiveState:
    """Compute live route bindings, dead SHAs, optional scope filter SHAs, and
    the physical materials path whose bytes this call verified for each SHA."""
    if observations is None:
        observations = LiveMaterialObservations(repo_root)
    materials_root = observations.materials_root
    observed_root = observations.observe_directory(materials_root)
    materials_mounted = observed_root is not None and materials_root.is_dir()
    verified: dict[str, str] = {}
    if materials_mounted:
        for path, snapshot in sorted(reader.files.items()):
            try:
                verified[path] = observations.observe_file(
                    path, minimum=ProofStrength.INDEX_MATCH, indexed=snapshot,
                ).sha256
            except (MaterialPathError, OSError):
                continue

    bindings_by_sha: dict[str, list[MaterialBinding]] = {}
    if loaded_repo is not None:
        bindings_by_sha, _ = material_bindings_with_paths(
            loaded_repo, files=reader.files, observations=observations
        )
    elif prepared is not None:
        for sha, rows in prepared.bindings_by_sha.items():
            bindings_by_sha[sha] = [
                MaterialBinding(
                    module=str(row.get("module") or ""),
                    unit=str(row.get("unit") or ""),
                    route=str(row.get("route") or ""),
                    single_file=bool(row.get("single_file")),
                    path=str(row.get("path") or ""),
                )
                for row in rows
            ]

    # An older index or a prepared route can name a location that was
    # never in its file inventory. Check the exact path before using it.
    candidates = {binding.path for rows in bindings_by_sha.values() for binding in rows}
    candidates.update(doc.material for doc in reader.docs.values() if doc.material)
    if materials_mounted:
        for path in sorted(candidates - reader.files.keys()):
            try:
                verified[path] = observations.observe_file(path, pdf_only=False).sha256
            except (MaterialPathError, OSError):
                continue
    bindings_by_sha = {
        sha: valid for sha, rows in bindings_by_sha.items()
        if (valid := [binding for binding in rows if verified.get(binding.path) == sha])
    }
    route_sha_to_path = {sha: rows[0].path for sha, rows in bindings_by_sha.items()}
    # A moved PDF may still have indexed text. Only look for new locations
    # when an indexed digest has lost every known path. Do this before the
    # request filter so every ranking sees the same library and alias.
    missing = reader.docs.keys() - set(verified.values())
    if missing and materials_mounted:
        sizes = {snap.size for snap in reader.files.values() if snap.sha256 in missing}
        unknown_size = missing - {snap.sha256 for snap in reader.files.values()}
        base = materials_root.resolve()
        for pdf in iter_non_symlink_files(base, visit_directory=observations.observe_directory):
            path_in_tree = pdf.relative_to(base)
            relative = path_in_tree.as_posix()
            if pdf.suffix.lower() != ".pdf" or relative in verified or ".flat" in path_in_tree.parts:
                continue
            # A different size rules out a copy without reading the whole file.
            instance = observations.observe_directory(pdf)
            if instance is None or (not unknown_size and instance.size not in sizes):
                continue
            try:
                digest = observations.observe_file(relative).sha256
            except (MaterialPathError, OSError):
                continue
            if digest in missing:
                verified[relative] = digest
    dead_shas = reader.docs.keys() - set(verified.values())
    live_paths: dict[str, str] = {}
    for rel_path, sha in sorted(verified.items()):
        live_paths.setdefault(sha, rel_path)
    for sha, doc in reader.docs.items():
        if doc.material and verified.get(doc.material) == sha:
            live_paths[sha] = doc.material

    allowed_shas = _filter_allowed_shas(
        bindings_by_sha, dead_shas, unit_id, module_id
    )
    return _LiveState(
        bindings_by_sha=bindings_by_sha,
        route_sha_to_path=route_sha_to_path,
        dead_shas=dead_shas,
        allowed_shas=allowed_shas,
        live_paths=live_paths,
        verified=verified,
        materials_root=materials_root,
        observations=observations,
    )


@dataclass(frozen=True)
class BibliographicIdentity:
    """Registered bibliographic metadata projected onto one physical PDF.

    ``material_binding`` says how the owning source's ``material`` names this
    file: ``exact-file`` (the source names this exact PDF), ``folder`` (the
    source names the folder the file sits in) or ``multiple-sources`` (several
    sources claim it and none is the exact file). Only ``exact-file`` projects
    title, authors, year and organization: a lecture slide does not inherit a
    textbook's identity because they share a registered folder, and registered
    metadata is not independently verified publication metadata
    (``metadata_basis`` says so).
    """

    source_ids: tuple[str, ...]
    material_binding: str
    title: str | None = None
    authors: tuple[str, ...] = ()
    year: int | None = None
    organization: str | None = None
    metadata_basis: str = "registered-source"

    def to_dict(self) -> dict[str, object]:
        return {
            "source_ids": list(self.source_ids),
            "material_binding": self.material_binding,
            "metadata_basis": self.metadata_basis,
            "title": self.title,
            "authors": list(self.authors),
            "year": self.year,
            "organization": self.organization,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> BibliographicIdentity:
        raw_sources = value.get("source_ids")
        raw_authors = value.get("authors")
        raw_year = value.get("year")
        raw_title = value.get("title")
        raw_org = value.get("organization")
        return cls(
            source_ids=tuple(
                str(item) for item in (raw_sources if isinstance(raw_sources, list) else [])
                if isinstance(item, str)
            ),
            material_binding=str(value.get("material_binding") or "folder"),
            title=str(raw_title) if isinstance(raw_title, str) else None,
            authors=tuple(
                str(item) for item in (raw_authors if isinstance(raw_authors, list) else [])
                if isinstance(item, str)
            ),
            year=(
                raw_year if isinstance(raw_year, int) and not isinstance(raw_year, bool)
                else None
            ),
            organization=str(raw_org) if isinstance(raw_org, str) else None,
            metadata_basis=str(value.get("metadata_basis") or "registered-source"),
        )


def _source_identity(
    source_id: str, source: Mapping[str, object], binding: str
) -> BibliographicIdentity:
    """One source's registered metadata, projected only when it names the file."""
    exact = binding == "exact-file"
    raw_authors = source.get("authors")
    authors = tuple(
        str(author) for author in raw_authors
        if isinstance(author, str) and author.strip()
    ) if isinstance(raw_authors, list) else ()
    raw_year = source.get("year")
    title = source.get("title")
    organization = source.get("organization")
    return BibliographicIdentity(
        source_ids=(source_id,),
        material_binding=binding,
        title=str(title) if exact and isinstance(title, str) and title else None,
        authors=authors if exact else (),
        year=raw_year if exact and isinstance(raw_year, int) else None,
        organization=(
            str(organization) if exact and isinstance(organization, str) else None
        ),
    )


def bibliography_index(
    repo: Repo, *, claims: Mapping[str, Sequence[tuple[str, str]]] | None = None
) -> dict[str, BibliographicIdentity]:
    """Project registered PDF identities independently of curriculum routes."""
    if claims is None:
        claims = _registered_pdf_claims(repo)
    index: dict[str, BibliographicIdentity] = {}
    for relative, owners in claims.items():
        exact = [source_id for source_id, binding in owners if binding == "exact-file"]
        if len(exact) == 1:
            index[relative] = _source_identity(
                exact[0], repo.sources[exact[0]], "exact-file"
            )
        elif len(exact) > 1:
            index[relative] = BibliographicIdentity(
                source_ids=tuple(sorted(exact)), material_binding="multiple-sources",
            )
        else:
            folder_ids = tuple(sorted({source_id for source_id, _ in owners}))
            index[relative] = BibliographicIdentity(
                source_ids=folder_ids,
                material_binding="folder" if len(folder_ids) == 1 else "multiple-sources",
                metadata_basis="registered-source",
            )
    return index


def _canonical_material_key(repo_root: Path, relative: str) -> str:
    """Resolve a route path to the physical path the registry claims."""
    materials_root = (repo_root.parent / "materials").resolve()
    try:
        target = (materials_root / relative).resolve(strict=True)
        return target.relative_to(materials_root).as_posix()
    except (OSError, ValueError):
        return relative


def _digest_reason(
    reader: IndexReader,
    sha: str,
    excluded_by_sha: Mapping[str, ExcludedRecord],
) -> str | None:
    """Why a digest cannot be matched by SQL, or None when it can.

    Eligibility is a property of the bytes: the index either has text for this
    digest or it does not. Two physical files holding the same bytes therefore
    share one answer, which is what the SQL filter can actually honour.
    """
    doc = reader.docs.get(sha)
    if doc is not None:
        return None if doc.pages_indexed > 0 else "no-text"
    excluded = excluded_by_sha.get(sha)
    if excluded is not None:
        return (
            "legacy — run --refresh"
            if excluded.reason == "legacy — run --refresh"
            else "cache-entry-invalid"
        )
    return "not-in-text-cache"


def _member_reason(
    reader: IndexReader,
    relative: str,
    sha: str,
    excluded_by_sha: Mapping[str, ExcludedRecord],
) -> str | None:
    """Why one live member cannot be searched, or None when it can.

    The digest decides. The one path-level refinement explains the case where
    this exact file's indexed bytes are gone and its live bytes were never
    indexed at all: saying ``not-in-text-cache`` would hide that the index once
    held a different version of this same file.
    """
    reason = _digest_reason(reader, sha, excluded_by_sha)
    if reason != "not-in-text-cache":
        return reason
    snap = reader.files.get(relative)
    if snap is not None and snap.sha256 != sha and snap.sha256 in reader.docs:
        return "changed-since-index"
    return reason


def _scoped_member(
    reader: IndexReader,
    live: _LiveState,
    relative: str,
    excluded_by_sha: Mapping[str, ExcludedRecord],
    *,
    strict: bool = False,
) -> ScopedMaterial:
    """Resolve one physical member into a scoped material record.

    ``strict`` re-raises a path error so the ``--material`` form can refuse
    with the shared opener's own message; the source form reports the member
    instead, because one missing folder member does not invalidate the scope.
    """
    snap = reader.files.get(relative)
    try:
        sha = live.observations.observe_file(
            relative, minimum=ProofStrength.INDEX_MATCH, indexed=snap,
        ).sha256
    except MaterialPathError as exc:
        if strict:
            raise
        reason = "missing-local-file" if exc.reason == "missing" else "unreadable"
        return ScopedMaterial(material=relative, sha256=None, reason=reason)
    return ScopedMaterial(
        material=relative,
        sha256=sha,
        reason=_member_reason(reader, relative, sha, excluded_by_sha),
    )


def _resolve_source_scope(
    repo: Repo | None,
    reader: IndexReader,
    live: _LiveState,
    source_id: str,
    excluded_by_sha: Mapping[str, ExcludedRecord],
    *,
    prepared: PreparedSearchContext | None = None,
) -> RequestedScope:
    """Resolve a registered source's declared local material, without routes."""
    if repo is not None:
        source = repo.sources.get(source_id) or {}
        material = source.get("material")
        boundary = repo.learningos_root / "materials"
        resolution_root = repo.materials_root
    elif prepared is not None:
        material = prepared.source_materials.get(source_id)
        boundary = live.materials_root
        flat = boundary / ".flat"
        resolution_root = flat if not flat.is_symlink() and flat.is_dir() else boundary
    else:
        return RequestedScope(
            source_id, None, unavailable_reason="no-local-material"
        )
    if not isinstance(material, str) or not material.strip():
        return RequestedScope(
            source_id, None, unavailable_reason="no-local-material"
        )
    live.observations.observe_directory(boundary / ".flat")
    try:
        target = resolve_material_target(
            material, resolution_root=resolution_root, boundary_root=boundary,
            observe_link=live.observations.observe_directory,
        )
    except FileNotFoundError:
        # Well-formed, inside the boundary, and simply not there.
        return RequestedScope(
            source_id, None, unavailable_reason="material-missing"
        )
    except (PathBoundaryError, OSError):
        return RequestedScope(
            source_id, None, unavailable_reason="material-unresolved"
        )
    try:
        target = target.resolve(strict=True)
    except OSError:
        return RequestedScope(
            source_id, None, unavailable_reason="material-unresolved"
        )
    if target.is_dir():
        relatives: set[str] = set()
        for path in iter_non_symlink_files(target, visit_directory=live.observations.observe_directory):
            if path.suffix.lower() != ".pdf":
                continue
            relative = _relative_materials_path(live.materials_root, path)
            if relative is not None:
                relatives.add(relative)
        if not relatives:
            return RequestedScope(
                source_id, None, unavailable_reason="no-searchable-material"
            )
        members = tuple(
            _scoped_member(reader, live, relative, excluded_by_sha)
            for relative in sorted(relatives)
        )
        return RequestedScope(source_id, None, members)
    if target.is_file():
        relative = _relative_materials_path(live.materials_root, target)
        if relative is None:
            return RequestedScope(
                source_id, None, unavailable_reason="material-unresolved"
            )
        return RequestedScope(
            source_id,
            None,
            (_scoped_member(reader, live, relative, excluded_by_sha),),
        )
    return RequestedScope(source_id, None, unavailable_reason="material-unresolved")


def _refuse_material_path(exc: MaterialPathError) -> WriteRefused:
    """The one mapping from an opener reason to a material.search refusal."""
    site = (
        "material.search.material-missing"
        if exc.reason in {"root-missing", "missing"}
        else "material.search.bad-material"
    )
    return WriteRefused(exc.message, site=site, exit_code=2)


def _verify_material_present(materials_root: Path, material: str) -> None:
    """Refuse an unsafe or absent ``--material`` before the index is consulted.

    The opened descriptor is closed at once; the digest is still taken later
    through the index's stat snapshot, so this probe adds one open and no read.
    """
    try:
        _physical, handle = open_material_relpath(materials_root, material)
    except MaterialPathError as exc:
        raise _refuse_material_path(exc) from exc
    os.close(handle)


def _material_member(
    reader: IndexReader,
    live: _LiveState,
    material: str,
    excluded_by_sha: Mapping[str, ExcludedRecord],
) -> ScopedMaterial:
    """Resolve ``--material``; unsafe, missing or unreadable bytes refuse."""
    try:
        return _scoped_member(
            reader, live, material, excluded_by_sha, strict=True
        )
    except MaterialPathError as exc:
        raise _refuse_material_path(exc) from exc


def _resolve_requested_scope(
    repo: Repo | None,
    reader: IndexReader,
    live: _LiveState,
    source_id: str | None,
    material: str | None,
    *,
    prepared: PreparedSearchContext | None = None,
) -> RequestedScope | None:
    """Resolve ``--source``/``--material`` into the exact PDF members asked for.

    The two compose by physical identity: a material belongs to a source when
    it is one of the source's own members, not when some file with identical
    bytes is. Content equivalence is a fact about digests and stays visible in
    a hit's bindings; it is not a substitute for the file the caller named.
    Incompatibility is reported as an empty intersection, never widened.
    """
    if source_id is None and material is None:
        return None
    if source_id is not None:
        assert repo is not None or prepared is not None, (
            "a requested scope needs the loaded repository or prepared context"
        )
    excluded_by_sha = {ex.sha256: ex for ex in reader.excluded}
    if source_id is not None:
        scope = _resolve_source_scope(
            repo, reader, live, source_id, excluded_by_sha, prepared=prepared,
        )
    else:
        scope = None
    if material is not None:
        member = _material_member(reader, live, material, excluded_by_sha)
        if scope is None:
            return RequestedScope(None, material, (member,))
        if scope.unavailable_reason is not None:
            return RequestedScope(
                source_id,
                material,
                (member,),
                unavailable_reason=scope.unavailable_reason,
                incompatible=True,
            )
        if member.material in {row.material for row in scope.members}:
            return RequestedScope(source_id, material, (member,))
        return RequestedScope(source_id, material, (member,), incompatible=True)
    return scope


def _scope_under_filter(
    scope: RequestedScope, effective_paths: Mapping[str, str]
) -> RequestedScope:
    """Mark scope members the unit/module filter removes from this answer.

    A member that is indexed but shares no route binding with the requested
    unit or module is not searched by this request; saying so keeps
    ``indexed_documents`` a statement about what was actually searched.
    """
    members = tuple(
        ScopedMaterial(
            material=member.material, sha256=member.sha256, reason="outside-filter"
        )
        if member.reason is None and effective_paths.get(member.material) != member.sha256
        else member
        for member in scope.members
    )
    return RequestedScope(
        scope.source_id,
        scope.material,
        members,
        scope.unavailable_reason,
        scope.incompatible,
    )


def _scope_state(scope: RequestedScope, *, empty_intersection: bool) -> str:
    if scope.incompatible or empty_intersection:
        return "empty-intersection"
    if scope.unavailable_reason is not None:
        return "unavailable"
    searchable = scope.searchable
    if searchable == len(scope.members) and scope.members:
        return "indexed"
    if searchable:
        return "partial"
    return "not-indexed"


_UNAVAILABLE_EXPLANATIONS = {
    "no-local-material": (
        "the registered source names no local material (metadata-only); "
        "there is nothing to search"
    ),
    "material-unresolved": (
        "the registered source's material URI does not resolve to a readable "
        "local file"
    ),
    "material-missing": (
        "the registered source's local material is missing from the materials tree"
    ),
    "no-searchable-material": (
        "the registered source's folder contains no PDF material to search"
    ),
}


def _scope_explanation(
    scope: RequestedScope,
    state: str,
    *,
    unit_id: str | None,
    module_id: str | None,
) -> str:
    if state == "unavailable":
        return _UNAVAILABLE_EXPLANATIONS.get(
            scope.unavailable_reason or "", "the requested source is unavailable"
        )
    if state == "empty-intersection":
        if scope.incompatible and scope.unavailable_reason is not None:
            return (
                f"source {scope.source_id!r} has no searchable local material "
                f"({scope.unavailable_reason}); the material scope intersects to nothing"
            )
        if scope.incompatible:
            return (
                f"the requested material is not part of source {scope.source_id!r}; "
                "the intersection is empty, not an unrestricted search"
            )
        filters = " and ".join(
            name for name, value in (("unit", unit_id), ("module", module_id))
            if value is not None
        )
        return (
            f"the requested scope and the {filters} filter share no indexed "
            "material; the intersection is empty, not an unrestricted search"
        )
    count = len(scope.members)
    filters = " and ".join(
        name
        for name, value in (("unit", unit_id), ("module", module_id))
        if value is not None
    )
    narrowed = (
        f" after the {filters} filter"
        if filters and any(member.reason == "outside-filter" for member in scope.members)
        else ""
    )
    if state == "indexed":
        if count == 1:
            return (
                "the one requested PDF is indexed with text and covered by this "
                "request; an empty result is a no-match, not a coverage gap"
            )
        return (
            f"all {count} requested PDFs are indexed with text and covered by "
            "this request; an empty result is a no-match, not a coverage gap"
        )
    if state == "partial":
        return (
            f"{scope.searchable} of {count} requested PDFs are searchable"
            f"{narrowed}; the others are listed in unindexed"
        )
    if count == 1:
        return (
            f"the one requested PDF is not searchable{narrowed}; its reason is "
            "listed in unindexed"
        )
    return (
        f"none of the {count} requested PDFs is searchable{narrowed}; each "
        "reason is listed in unindexed"
    )


def _build_scope_block(scope: RequestedScope, *, state: str, explanation: str) -> dict[str, object]:
    """The bounded, additive description of what the request scoped to."""
    unindexed = [
        {"material": member.material, "reason": member.reason}
        for member in scope.members
        if member.reason is not None
    ]
    return {
        "source_id": scope.source_id,
        "material": scope.material,
        "state": state,
        "requested_documents": len(scope.members),
        "indexed_documents": scope.searchable,
        "unindexed_total": len(unindexed),
        "unindexed": unindexed[:_SCOPE_UNINDEXED_LIMIT],
        "unavailable_reason": scope.unavailable_reason,
        "explanation": explanation,
    }


def _material_reference(
    sha: str, page: int, live_paths: Mapping[str, str]
) -> dict[str, object] | None:
    """A route-free reference to a page whose file bytes this call verified.

    Opened with ``material-span --material … --pages … --extract
    --file-sha256 …``; None when no physical PDF path holding these bytes was
    observed (for example without a materials tree).
    """
    rel = live_paths.get(sha)
    if not rel or not rel.lower().endswith(".pdf") or ".flat" in Path(rel).parts:
        return None
    return {
        "material": rel,
        "pages": f"pdf p. {page}",
        "extract": True,
        "file_sha256": f"sha256:{sha}",
    }


def _observations_digest(observations: Mapping[str, object]) -> str:
    """The one digest a paged continuation is bound to."""
    encoded = json.dumps(
        {key: observations[key] for key in sorted(observations)},
        ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


@dataclass(frozen=True)
class _PageCandidate:
    sha256: str
    page_no: int
    #: The lexical component is bounded by the sum of all FTS5 phrase ceilings.
    score: float
    rowid: int | None = None
    fts_expression: str | None = None
    dense: DensePage | None = None

    @property
    def key(self) -> tuple[str, int]:
        return self.sha256, self.page_no

    @property
    def channels(self) -> list[str]:
        channels = ["lexical"] if self.rowid is not None else []
        if self.dense is not None:
            channels.append("semantic")
        return channels


@dataclass(frozen=True)
class _WordRanking:
    """What the words of one phrasing find."""

    pages: list[_PageCandidate]
    truncated: bool
    #: Every word with content and how rare it is: log of (pages without it / pages with it).
    rarity: dict[str, float]
    #: Words of the question that stand on no page of the index, in no form.
    nowhere: list[str]


def _page_filter(
    allowed_shas: set[str] | None, dead_shas: set[str],
) -> tuple[str, list[str]]:
    """The SQL condition that keeps a query inside the eligible documents."""
    sql, params = "material_fts MATCH ?", []
    for word, shas in (("IN", allowed_shas), ("NOT IN", dead_shas or None)):
        if shas is not None:
            sql += f" AND sha256 {word} ({', '.join('?' for _ in shas)})"
            params.extend(sorted(shas))
    return sql, params


def _rank_by_words(
    cur: sqlite3.Cursor,
    clean_query: str,
    extra_names: Sequence[str],
    allowed_shas: set[str] | None,
    dead_shas: set[str],
    indexed: int,
) -> _WordRanking:
    """One scan over the eligible pages. A page's score is its share of the best possible BM25."""
    frequency: dict[str, float] = {}

    def weight(term: str) -> float:
        if term not in frequency:
            cur.execute("SELECT count(*) FROM material_fts WHERE material_fts MATCH ?;", (term,))
            count = int(cur.fetchone()[0])
            frequency[term] = (max(1e-6, math.log((indexed - count + 0.5) / (count + 0.5)))
                               if count else 0.0)
        return frequency[term]

    rarity: dict[str, float] = {}
    nowhere: list[str] = []
    for word in dict.fromkeys(content_words(normalize_query_terms(clean_query))):
        found_weight = weight(_term(word))
        rarity[word] = found_weight or math.log(2 * indexed + 1)
        if not found_weight:
            cur.execute("SELECT 1 FROM material_fts WHERE material_fts MATCH ? LIMIT 1;", (_any_form(word),))
            if cur.fetchone() is None:
                nowhere.append(word)
    expression = build_expression(clean_query, extra_names)
    where, params = _page_filter(allowed_shas, dead_shas)
    cur.execute(
        "SELECT rowid, sha256, page_no, bm25(material_fts) FROM material_fts "
        f"WHERE {where} ORDER BY rank, sha256, page_no LIMIT ?;",
        (expression, *params, SCAN_PAGE_CAP + 1),
    )
    rows = cur.fetchall()
    # FTS5 scores every quoted phrase occurrence, including aliases and
    # repeated terms in the AND arm. Absent phrases cannot contribute.
    best = _BM25_CEILING * sum(weight(term) for term in re.findall(r'"[^"]+"', expression)) or 1.0
    return _WordRanking(
        [
            _PageCandidate(str(sha), int(page), -float(score) / best, int(rowid), expression)
            for rowid, sha, page, score in rows[:SCAN_PAGE_CAP]
        ],
        len(rows) > SCAN_PAGE_CAP, rarity, nowhere,
    )


def _joined(
    words: Sequence[_PageCandidate], meaning: Sequence[DensePage], share: float,
) -> list[_PageCandidate]:
    """One score per page: *share* of it comes from the meaning, the rest from the words.

    By meaning the best page counts 1 and the last of the fetched pages 0: the raw
    cosine is used for relative ranking only. Even a weak or tied pool gives
    its best match the full share. This score is not a confidence estimate.
    """
    if not meaning:
        return list(words)
    high, low = max(page.score for page in meaning), min(page.score for page in meaning)
    span = high - low
    by_key = {page.key: replace(page, score=(1 - share) * page.score) for page in words}
    for dense in meaning:
        key = (dense.sha256, dense.page_no)
        near = share * ((dense.score - low) / span if span else 1.0)
        page = by_key.get(key) or _PageCandidate(*key, 0.0)
        by_key[key] = replace(page, score=page.score + near, dense=dense)
    return list(by_key.values())


def _best_phrasing(rankings: Sequence[Sequence[_PageCandidate]]) -> list[_PageCandidate]:
    """All pages in one order. A page counts with the phrasing that fits it best."""
    best: dict[tuple[str, int], _PageCandidate] = {}
    for ranking in rankings:
        for page in ranking:
            known = best.get(page.key)
            if known is None or page.score > known.score:
                best[page.key] = page
    return sorted(best.values(), key=lambda page: (-page.score, page.rowid is None, *page.key))


def _words_on(
    cur: sqlite3.Cursor, words: Iterable[str], rowids: Sequence[int],
) -> dict[int, set[str]]:
    """Which of the words each page holds, in any form."""
    held: dict[int, set[str]] = {rowid: set() for rowid in rowids}
    marks = ", ".join("?" for _ in held)
    for word in words if held else ():
        cur.execute(
            f"SELECT rowid FROM material_fts WHERE material_fts MATCH ? AND rowid IN ({marks});",
            (_any_form(word), *held),
        )
        for (rowid,) in cur.fetchall():
            held[int(rowid)].add(word)
    return held


def _dense_candidates(
    repo_root: Path, query: str, allowed: set[str], dead: set[str],
    lexical_docs: Mapping[str, DocRecord],
    batch: SearchBatch | None = None,
    together: Sequence[str] = (),
    rejected: set[str] | None = None,
) -> tuple[SemanticStatus, list[DensePage], str | None, dict[str, object]]:
    if batch is None:
        status, index = open_semantic_index(repo_root)
    else:
        # Remember negative observations too. A publication in the middle of
        # a request belongs to the next request, never just the later items.
        if batch.semantic_generation is None:
            batch.semantic_generation = open_semantic_index(repo_root)
        status, index = batch.semantic_generation
    if index is None:
        return status, [], None, {}
    offline = offline_verification(index.path, index.identity, index.generation_stat)
    fallback_reason = "verification-failed" if offline == "failed" else None
    try:
        # Check before encoding as well as around SQLite reads. Even a
        # same-name replacement must not supply a matrix to this batch.
        if batch is not None and GenerationStat.read(index.path) != index.generation_stat:
            return "stale", [], None, {}
        eligible = allowed - dead
        candidates: list[DensePage] = []
        if fallback_reason is None:
            if eligible & index.docs.keys():
                import numpy as np

                try:
                    queries = list(dict.fromkeys(
                        [query, *together, *(batch.queries if batch is not None else ())]
                    ))
                    if batch is not None and len(queries) > 1 and not batch.vector_batch_attempted:
                        batch.vector_batch_attempted = True
                        try:
                            vectors = embed_batch(
                                query_embedder(model_dir()),
                                [QUERY_PREFIX + q for q in queries], field="query",
                            )
                        except (EmbeddingRequestError, RuntimeUnavailable, ValueError):
                            # One rejected input must not downgrade its siblings.
                            vectors = None
                        if (isinstance(vectors, np.ndarray) and vectors.shape == (len(queries), DIM)
                                and np.issubdtype(vectors.dtype, np.floating)):
                            batch.query_vectors.update(
                                (q, v) for q, v in zip(queries, vectors, strict=True)
                                if np.isfinite(v).all()
                            )
                    if batch is not None and query in batch.query_vectors:
                        encoded = np.asarray([batch.query_vectors[query]])
                    else:
                        encoded = embed_batch(query_embedder(model_dir()), [QUERY_PREFIX + query], field="query")
                except EmbeddingRequestError:
                    encoded = None
                if (encoded is None or not isinstance(encoded, np.ndarray)
                        or encoded.shape != (1, DIM)
                        or not np.issubdtype(encoded.dtype, np.floating)
                        or not np.isfinite(encoded).all()):
                    fallback_reason = "invalid-query-embedding"
                elif GenerationStat.read(index.path) != index.generation_stat:
                    return "stale", [], None, {}
                else:
                    candidates = index.dense_pages(allowed, dead, encoded[0], k=_MEANING_PAGES)
        dense, documents_rejected = verify_dense_pages(get_text_cache_dir(repo_root), candidates, index.docs)
        if rejected is not None:
            rejected.update({c.sha256 for c in candidates} - {c.sha256 for c in dense})
            documents_rejected = len(rejected)
        scoped_docs = eligible & lexical_docs.keys()
        embedded_pages = index.embedded_pages()
        if GenerationStat.read(index.path) != index.generation_stat:
            return "stale", [], None, {}
        embedded_counts = [embedded_pages.get(sha, 0) for sha in scoped_docs]
        return "current", dense, index.identity, {
            **({"fallback_reason": fallback_reason} if fallback_reason else {}),
            "coverage": {
                "documents_in_scope": len(scoped_docs),
                "documents_embedded": sum(count > 0 for count in embedded_counts),
                "pages_in_scope": sum(lexical_docs[sha].pages_indexed for sha in scoped_docs),
                "pages_embedded": sum(embedded_counts),
            },
            "integrity": {
                "candidates_checked": len(candidates),
                "candidates_rejected": len(candidates) - len(dense),
                "documents_rejected": documents_rejected,
                "offline": offline,
            },
        }
    except ModelUnavailable:
        return "model-missing", [], None, {}
    except (RuntimeUnavailable, ImportError):
        return "runtime-missing", [], None, {}
    except (OSError, sqlite3.Error, ValueError):
        return "stale", [], None, {"fallback_reason": fallback_reason} if fallback_reason else {}


@dataclass(frozen=True)
class _Phrasing:
    """One way the question is put: as typed, or in the other language."""

    text: str
    #: Other registered names of the concept the text names.
    names: list[str]
    meaning: list[DensePage]


@dataclass(frozen=True)
class WordsHeld:
    """What the answer can say about the words of the question."""

    #: Words that stand on no page of the library.
    nowhere: list[str] = field(default_factory=list)
    #: The phrasing the shown pages hold best: its words on the best of them, and the others.
    held: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    #: How much of the question that is, weighed by the rarity of the words.
    share: float = 1.0


@dataclass(frozen=True)
class _Found:
    has_more: bool = False
    scan_truncated: bool = False
    hits: list[dict[str, object]] = field(default_factory=list)
    grouping_digest: str = ""
    #: Exact only for a complete scan by words. Meaning finds a distance, not a match.
    total_hits: int | None = 0
    #: Per hit the next best pages of the same section, best first.
    others: list[list[int]] = field(default_factory=list)
    #: So many hits at the front come from the learner's own slides.
    own_count: int = 0
    words: WordsHeld = field(default_factory=WordsHeld)


def _query_hits(
    reader: IndexReader,
    repo_root: Path,
    phrasings: Sequence[_Phrasing],
    limit: int,
    offset: int,
    unit_id: str | None,
    module_id: str | None,
    bindings_by_sha: Mapping[str, Sequence[MaterialBinding]],
    dead_shas: set[str],
    allowed_shas: set[str] | None,
    vm_step_budget: int,
    live_paths: Mapping[str, str],
    *,
    observations: LiveMaterialObservations,
    outlines: dict[str, OutlineRecord],
    retrieval_mode: RetrievalMode | Literal["lexical-fallback"],
    meaning_share: float,
    own_shas: Collection[str] = (),
    bibliography: Mapping[str, BibliographicIdentity] | None = None,
    page_guide: list[PageGuide] | None = None,
) -> _Found:
    """Rank eligible pages, group them by outline section, and page over the groups.

    One scan of at most ``SCAN_PAGE_CAP`` candidate pages per phrasing, whatever the
    window, so groups and their order are identical at every offset. A group is one
    document's section, or one page outside every section. It ranks at its best page,
    and ``record_sections.arrange`` decides which group stands where.

    The grouping digest is the one part of the continuation state that is known only
    after the scan: which sections own which candidate pages. Re-harvesting a document's
    outline changes that without touching a single FTS row, so a caller that continues
    past offset 0 is bound to it.
    """
    con = reader.connect()
    steps_taken = 0
    budget_exceeded = False
    step_interval = min(VM_STEP_CALLBACK_INTERVAL, max(1, vm_step_budget))

    def _progress_handler() -> int:
        nonlocal steps_taken, budget_exceeded
        steps_taken += step_interval
        if steps_taken > vm_step_budget:
            budget_exceeded = True
            return 1
        return 0

    con.set_progress_handler(_progress_handler, step_interval)
    cur = con.cursor()

    def snippet(candidate: _PageCandidate, *, plain: bool = False) -> str:
        if candidate.rowid is None:
            return candidate.dense.snippet if candidate.dense is not None else ""
        marks = "'', '', ''" if plain else "'[', ']', ' … '"
        cur.execute(
            f"SELECT snippet(material_fts, 0, {marks}, 20) "
            "FROM material_fts WHERE material_fts MATCH ? AND rowid = ?;",
            (candidate.fts_expression, candidate.rowid),
        )
        row = cur.fetchone()
        return str(row[0]) if row and row[0] is not None else ""

    def body(candidate: _PageCandidate) -> str:
        # Never reopen the disposable text cache during ordering. Row IDs belong to
        # this reader, pages found by meaning alone carry their verified text.
        if candidate.rowid is None:
            assert candidate.dense is not None
            return candidate.dense.verified_text
        cur.execute("SELECT body FROM material_fts WHERE rowid = ?", (candidate.rowid,))
        row = cur.fetchone()
        if row is None:
            raise GenerationError("index_corrupt", "Missing indexed page body.")
        return str(row[0])

    block_terms = list(dict.fromkeys(
        word for phrasing in phrasings
        for word in content_words(normalize_query_terms(phrasing.text))
    ))
    try:
        by_words: list[_WordRanking] = []
        rankings: list[list[_PageCandidate]] = []
        for phrasing in phrasings:
            if retrieval_mode == "semantic":
                rankings.append(_joined([], phrasing.meaning, 1.0))
                continue
            ranking = _rank_by_words(
                cur, phrasing.text, phrasing.names, allowed_shas, dead_shas,
                int(reader.meta["pages_indexed"]),
            )
            by_words.append(ranking)
            rankings.append(_joined(ranking.pages, phrasing.meaning, meaning_share))
        ranked = _best_phrasing(rankings)
        candidates = ranked[:SCAN_PAGE_CAP]
        scan_truncated = len(ranked) > SCAN_PAGE_CAP or any(row.truncated for row in by_words)

        groups: dict[tuple[str, int], list[_PageCandidate]] = {}
        located: dict[tuple[str, int], tuple[int | None, str | None]] = {}
        for candidate in candidates:
            sha, page_no = candidate.key
            outline = outlines.get(sha)
            if outline is None:
                outline = load_outline(repo_root, sha, observations=observations)
                outlines[sha] = outline
            index, reason = outline.locate(page_no)
            # A page outside every section stands for itself: one group for a
            # whole document without bookmarks would hide all its pages but one.
            # A page guide names the other pages of the group, so there it is one.
            alone = -1 if page_guide is not None else -page_no
            group_key = (sha, alone if index is None else index)
            if group_key not in groups:
                groups[group_key] = []
                located[group_key] = (index, reason)
            groups[group_key].append(candidate)

        def place(group_key: tuple[str, int]) -> FoundPlace[tuple[str, int]]:
            sha = group_key[0]
            index, _ = located[group_key]
            best = groups[group_key][0]
            return FoundPlace(
                key=group_key, document=sha, material=live_paths[sha],
                title=outlines[sha].sections[index].title if index is not None else "",
                body=lru_cache(maxsize=1)(lambda: body(best)),
            )

        lead: list[FoundPlace[tuple[str, int]]] = []
        if own_shas and by_words:
            # The learner's own slides come first where they hold the whole question, in
            # one of its phrasings or under another registered name.
            mine = [key for key in groups if key[0] in own_shas and groups[key][0].rowid is not None]
            rowids = [cast(int, groups[key][0].rowid) for key in mine]
            whole: set[int] = set()
            for phrasing, ranking in zip(phrasings, by_words, strict=True):
                held = _words_on(cur, [*ranking.rarity, *phrasing.names], rowids)
                whole.update(
                    rowid for rowid, words in held.items()
                    if words >= ranking.rarity.keys() or words.intersection(phrasing.names)
                )
            for key, rowid in zip(mine, rowids, strict=True):
                found = place(key)
                if rowid in whole and not is_index_or_catalog_page(
                    found.material, found.body(), found.title
                )[0]:
                    lead.append(found)
                if len(lead) == _OWN_PLACES:
                    break
        in_front = {found.key for found in lead}
        # What the continuation is bound to: every group the scan produced, in its order,
        # named by the section that owns it (title and page bounds included, so a
        # re-harvest that keeps the index but moves a heading still changes the binding)
        # or by its unsectioned reason. The order rule adds nothing of its own to it.
        grouping_digest = _observations_digest({
            "groups": [
                [
                    sha,
                    [located[sha, order][1] or "", -order] if located[sha, order][0] is None else [
                        outlines[sha].sections[order].title,
                        outlines[sha].sections[order].start_page,
                        outlines[sha].sections[order].end_page,
                    ],
                    [member.page_no for member in members],
                ]
                for (sha, order), members in groups.items()
            ],
            "own": sorted(in_front),
        })
        window = list(islice(
            arrange(
                (place(key) for key in groups if key not in in_front), lead=lead,
                asks_for_list=any(asks_for_a_list(phrasing.text) for phrasing in phrasings),
            ),
            offset, offset + limit + 1,
        ))
        shown = window[:limit]

        hits: list[dict[str, object]] = []
        for rank, group_key in enumerate(shown, start=offset + 1):
            members = groups[group_key]
            best = members[0]
            sha, page_no = best.key
            material_rel = live_paths[sha]
            sha_bindings = bindings_by_sha.get(sha, [])
            index, reason = located[group_key]
            listed = sorted(member.page_no for member in members[:MAX_GROUP_PAGES])
            reference = _material_reference(sha, page_no, live_paths)
            identity = None
            if bibliography:
                identity = bibliography.get(material_rel) or bibliography.get(
                    _canonical_material_key(repo_root, material_rel)
                )
            hits.append(SearchHit(
                rank=rank,
                sha256=sha,
                page=page_no,
                snippet=snippet(best, plain=page_guide is not None),
                score=round(best.score, 4),
                material=material_rel,
                title=(
                    identity.title
                    if identity is not None and identity.title
                    else derive_title_from_material(material_rel, sha)
                ),
                bibliographic=identity.to_dict() if identity is not None else None,
                is_mapped=len(sha_bindings) > 0,
                bindings=[b.to_dict() for b in sha_bindings[:MAX_BINDINGS_RETURNED]],
                bindings_total=len(sha_bindings),
                span_reference=_select_span_reference(
                    sha=sha,
                    page=page_no,
                    bindings=sha_bindings,
                    unit_id=unit_id,
                    module_id=module_id,
                    scope_paths={material_rel},
                ),
                material_reference=reference,
                section=(
                    outlines[sha].sections[index].to_dict() if index is not None else None
                ),
                unsectioned=reason,
                pages=listed,
                pages_total=len(members),
                span_pages=span_pages_for(page_no, listed),
                blocks=hit_blocks(reader.page_blocks(sha, page_no), block_terms),
                channels=best.channels,
                machine_read=page_no in reader.machine_read.get(sha, ()),
            ).to_dict())
            if page_guide is not None:
                # The public matched-page list is sorted by page number. Only the
                # group members here still preserve the original retrieval rank.
                alternatives: list[dict[str, object]] = [
                    {
                        "page": other.page_no,
                        "pages": f"pdf p. {other.page_no}" if reference else None,
                        "snippet": snippet(other, plain=True)[:300],
                        "blocks": hit_blocks(reader.page_blocks(sha, other.page_no), block_terms),
                    }
                    for other in members[1:4]
                ]
                page_guide.append(PageGuide(
                    rank=rank, alternatives=alternatives,
                    omitted=len(members) - 1 - len(alternatives),
                ))
        return _Found(
            has_more=len(window) > limit,
            scan_truncated=scan_truncated,
            hits=hits,
            grouping_digest=grouping_digest,
            total_hits=(
                len(groups) if not scan_truncated and not any(row.meaning for row in phrasings)
                and retrieval_mode != "semantic" else None
            ),
            others=[[member.page_no for member in groups[key][1:4]] for key in shown],
            own_count=sum(key in in_front for key in shown),
            words=_held_by_shown(cur, by_words, [groups[key][0] for key in shown]),
        )
    except sqlite3.DatabaseError as exc:
        if budget_exceeded:
            raise WriteRefused(
                "material.search query exceeded the VM-step budget; narrow the query terms",
                site="material.search.query-too-expensive",
                prefixed=True,
                exit_code=2,
            ) from exc
        raise GenerationError(
            "index_corrupt", f"Database error during search query: {exc}"
        ) from exc


def _held_by_shown(
    cur: sqlite3.Cursor, by_words: Sequence[_WordRanking], shown: Sequence[_PageCandidate],
) -> WordsHeld:
    """How much of the question the shown pages hold, in the phrasing they hold best."""
    rowids = [page.rowid for page in shown if page.rowid is not None]
    nowhere = [word for ranking in by_words for word in ranking.nowhere]
    best = WordsHeld(nowhere, [], list(by_words[0].rarity) if by_words else [], 0.0)
    for ranking in by_words:
        total = sum(ranking.rarity.values())
        for words in _words_on(cur, ranking.rarity, rowids).values():
            share = sum(ranking.rarity[word] for word in words) / total
            if share > best.share:
                held = [word for word in ranking.rarity if word in words]
                best = WordsHeld(
                    nowhere, held, [word for word in ranking.rarity if word not in words], share,
                )
    return best


@dataclass(frozen=True)
class DocumentObservation:
    library: dict[str, tuple[str, int]]
    documents: dict[str, tuple[str, int]]
    scope: RequestedScope | None
    dead: set[str]
    allowed: set[str] | None
    paths: set[str] | None
    preferred: dict[str, str] | None
    block: dict[str, object] | None
    complete: bool | None


def observe_documents(
    reader: IndexReader, live: _LiveState, loaded_repo: Repo | None,
    unit_id: str | None, module_id: str | None, source_id: str | None, material: str | None,
    *, prepared: PreparedSearchContext | None = None,
) -> DocumentObservation:
    """Resolve scope and verified aliases once, independently of query and ranking."""
    scope = _resolve_requested_scope(
        loaded_repo, reader, live, source_id, material, prepared=prepared,
    )
    verified = dict(live.verified)
    if scope is not None:
        verified.update({m.material: m.sha256 for m in scope.members if m.sha256 is not None})
        if any(m.sha256 in live.dead_shas for m in scope.members):
            raise ObservationsChanged("A previously missing document appeared during scope resolution.")
    physical_paths = verified
    if unit_id is not None or module_id is not None:
        physical_paths = {
            binding.path: sha for sha, rows in live.bindings_by_sha.items() for binding in rows
            if (unit_id is None or binding.unit == unit_id)
            and (module_id is None or binding.module == module_id)
            and verified.get(binding.path) == sha
        }
    scope_block: dict[str, object] | None = None
    scope_complete: bool | None = None
    scope_paths: set[str] | None = None
    scope_preferred: dict[str, str] = {}
    if scope is not None:
        had_searchable = bool(scope.searchable_shas)
        scope = _scope_under_filter(scope, {} if scope.incompatible else physical_paths)
        physical_paths = {
            m.material: m.sha256 for m in scope.members
            if m.reason is None and m.sha256 is not None
            and not scope.incompatible and scope.unavailable_reason is None
        }
        state = _scope_state(scope, empty_intersection=(
            had_searchable and not scope.searchable_shas and not scope.unavailable_reason
        ))
        scope_block = _build_scope_block(
            scope, state=state,
            explanation=_scope_explanation(scope, state, unit_id=unit_id, module_id=module_id),
        )
        scope_complete = state == "indexed"
        scope_preferred = scope.preferred_paths()
        scope_paths = set(physical_paths)
    elif unit_id is not None or module_id is not None:
        scope_paths = set(physical_paths)

    def preferred(paths: Mapping[str, str]) -> dict[str, str]:
        chosen: dict[str, str] = {}
        for path, sha in sorted(paths.items()):
            if sha in reader.docs:
                chosen.setdefault(sha, path)
        for sha in chosen:
            for candidate in (reader.docs[sha].material, scope_preferred.get(sha)):
                if candidate is not None and paths.get(candidate) == sha:
                    chosen[sha] = candidate
        return chosen

    library = {sha: (path, reader.docs[sha].pages_total) for sha, path in live.live_paths.items()
               if sha in reader.docs and sha not in live.dead_shas}
    chosen = preferred(physical_paths)
    documents = {sha: (path, library[sha][1]) for sha, path in chosen.items() if sha in library}
    return DocumentObservation(
        library, documents, scope, live.dead_shas,
        set(documents) if scope_paths is not None else None, scope_paths,
        chosen, scope_block, scope_complete,
    )


def memory_documents(
    root: Path, repo: Repo | None, reader: IndexReader, unit: str | None, module: str | None,
    source: str | None, material: str | None, *,
    observations: LiveMaterialObservations | None = None,
    prepared: PreparedSearchContext | None = None,
) -> DocumentObservation:
    if material is not None:
        _verify_material_present(root.parent / "materials", material)
    live = _resolve_live_state(
        root, repo, reader, unit, module, prepared=prepared, observations=observations,
    )
    return observe_documents(
        reader, live, repo, unit, module, source, material, prepared=prepared,
    )


@dataclass
class SearchBatch:
    """One immutable index and material observation for one merged request only."""

    queries: tuple[str, ...] = ()
    loaded_repo: Repo | None = None
    query_vectors: dict[str, object] = field(default_factory=dict)
    vector_batch_attempted: bool = False
    semantic_generation: tuple[SemanticStatus, SemanticIndex | None] | None = None
    reader: IndexReader | None = None
    reader_error: GenerationError | None = None
    key: tuple[object, ...] | None = None
    live: _LiveState | None = None
    claims: dict[str, list[tuple[str, str]]] | None = None
    bibliography: dict[str, BibliographicIdentity] | None = None
    freshness: dict[str, object] | None = None
    documents: dict[str, tuple[str, int]] = field(default_factory=dict)
    library: dict[str, tuple[str, int]] = field(default_factory=dict)
    paths: set[str] | None = None
    observations: LiveMaterialObservations | None = None
    outlines: dict[str, OutlineRecord] = field(default_factory=dict)

    def close(self) -> None:
        if self.reader is not None:
            self.reader.close()
        self.reader = None
        self.semantic_generation = None
        self.query_vectors.clear()
        self.key = ("closed",)


def execute_search(
    repo_root: Path,
    query: str,
    limit: int = DEFAULT_SEARCH_LIMIT,
    offset: int = 0,
    unit_id: str | None = None,
    module_id: str | None = None,
    repo: Repo | None = None,
    index_path: Path | None = None,
    vm_step_budget: int = DEFAULT_VM_STEP_BUDGET,
    source_id: str | None = None,
    material: str | None = None,
    expected_observations_arg: str | None = None,
    pages_only: bool = False,
    *,
    also: str | None = None,
    own_paths: Collection[str] = (),
    mode: RetrievalMode | None = None,
    meaning_share: float = MEANING_SHARE,
    page_guide: bool = False,
    batch: SearchBatch | None = None,
    prepared_context: PreparedSearchContext | None = None,
) -> SearchResult:
    """Execute a bounded search query over the self-describing FTS5 index.

    ``also`` is the same question in the other language. Both are searched and every page
    counts with the phrasing that fits it best. Pages of ``own_paths`` (the slides of the
    open lecture) stand in front where they hold the whole question, at most three.

    ``source_id`` and ``material`` narrow the candidate SHA set exactly as
    ``unit_id``/``module_id`` do — inside the FTS query, before ranking. A
    requested scope that resolves to no searchable bytes returns an explained
    empty answer, never an unrestricted one.

    Every ok answer carries ``observations_sha256``: the digest of the live
    state this answer was computed over. A caller continuing past offset 0
    must present the previous page's digest and gets a ``StaleSnapshot``
    refusal instead of a shifted window when the material, the filters, the
    scope, or the grouping outlines moved in between.
    """
    clean_query = _validate_search_request(query, limit, offset)
    questions = list(dict.fromkeys(
        [clean_query, *([_validate_search_request(also, limit, offset)] if also else [])]
    ))
    requested_mode = mode or DEFAULT_RETRIEVAL_MODE
    semantic: dict[str, object] = {"requested_mode": requested_mode}
    expected_observations = None
    if offset or (pages_only and expected_observations_arg is not None):
        raw_expected = expected_observations_arg
        if raw_expected is None:
            raise WriteRefused(
                "continuation requires --expected-observations from the "
                "previous response",
                site="material.search.offset-needs-observations",
                prefixed=True,
                exit_code=2,
            )
        if not isinstance(raw_expected, str) or not raw_expected.strip():
            raise WriteRefused(
                "--expected-observations must be the observations_sha256 "
                "value from the previous response",
                site="material.search.offset-needs-observations",
                prefixed=True,
                exit_code=2,
            )
        expected_observations = raw_expected.strip()
    prepared = prepared_context
    key = (repo_root, id(repo), id(prepared), index_path, unit_id, module_id, source_id)
    if batch is not None and batch.key is not None:
        if batch.key != key:
            raise ValueError("search batch crossed a request boundary")
        loaded_repo = batch.loaded_repo
    else:
        loaded_repo = _load_and_validate_repo(
            repo_root, repo, unit_id, module_id, source_id=source_id, prepared=prepared
        )
        if batch is not None:
            batch.key = key
            batch.loaded_repo = loaded_repo
    if batch is not None and batch.claims is not None and batch.bibliography is not None:
        source_claims, bibliography = batch.claims, batch.bibliography
    elif prepared is not None and loaded_repo is None:
        source_claims = {
            path: list(pairs) for path, pairs in prepared.source_claims.items()
        }
        bibliography = {
            path: BibliographicIdentity.from_dict(data)
            for path, data in prepared.bibliography.items()
        }
        if batch is not None:
            batch.claims, batch.bibliography = source_claims, bibliography
    else:
        pins = batch.observations if batch is not None else None
        source_claims = _registered_pdf_claims(
            loaded_repo, observe_path=pins.observe_binding if pins is not None else None,
        ) if loaded_repo is not None else {}
        bibliography = (
            bibliography_index(loaded_repo, claims=source_claims) if loaded_repo is not None else {}
        )
        if batch is not None:
            batch.claims, batch.bibliography = source_claims, bibliography
    if material is not None:
        _verify_material_present(repo_root.parent / "materials", material)
    expansion_concepts: Mapping[str, object] | None = None
    if prepared is not None and loaded_repo is None:
        expansion_concepts = prepared.concepts
    elif loaded_repo is not None:
        expansion_concepts = loaded_repo.concepts
    named = [expand_query_names(question, expansion_concepts) for question in questions]
    names, expanded_concepts = named[0]
    expansion: dict[str, object] | None = (
        {"concepts": expanded_concepts, "names": names} if expanded_concepts else None
    )

    try:
        if batch is not None and batch.reader_error is not None:
            raise batch.reader_error
        if batch is not None and batch.reader is not None:
            reader = batch.reader
        else:
            reader = open_index(repo_root, index_path=index_path)
            if batch is not None:
                batch.reader = reader
    except GenerationError as err:
        if batch is not None:
            batch.reader_error = err
        if expected_observations is not None:
            raise ObservationsChanged("The page generation is unavailable. Restart this lookup.") from err
        return SearchResult(
            status="unavailable",
            reason=err.reason,
            message=err.message,
            query=clean_query,
            semantic=semantic if requested_mode != "lexical" else None,
            completeness=build_completeness(
                status="unavailable", offset=offset, limit=limit,
                returned=0, has_more=False,
            ),
        )

    try:
        if batch is not None and batch.live is not None:
            live = batch.live
        else:
            live = _resolve_live_state(
                repo_root, loaded_repo, reader, unit_id, module_id,
                prepared=prepared, observations=batch.observations if batch is not None else None,
            )
            if batch is not None:
                batch.live = live
                batch.observations = live.observations
        observed = observe_documents(
            reader, live, loaded_repo, unit_id, module_id, source_id, material,
            prepared=prepared,
        )
        scope, effective_dead, allowed_shas = observed.scope, observed.dead, observed.allowed
        preferred_paths = observed.preferred
        scope_block, scope_complete = observed.block, observed.complete

        retrieval_mode: RetrievalMode | Literal["lexical-fallback"] = requested_mode
        semantic_status: SemanticStatus | Literal["not-requested"] = "not-requested"
        dense: list[list[DensePage]] = [[] for _ in questions]
        semantic_identity = None
        if requested_mode != "lexical":
            rejected: set[str] = set()
            for number, question in enumerate(questions):
                previous_identity = semantic_identity
                semantic_status, dense[number], semantic_identity, detail = _dense_candidates(
                    repo_root, question, set(reader.docs) if allowed_shas is None else allowed_shas,
                    effective_dead, reader.docs, batch=batch, together=questions, rejected=rejected,
                )
                # Coverage belongs to one generation. Count checks per phrasing,
                # but a document rejected by both languages only once.
                prior, current = semantic.get("integrity"), detail.get("integrity")
                if isinstance(prior, dict) and isinstance(current, dict):
                    for metric in ("candidates_checked", "candidates_rejected"):
                        current[metric] += prior[metric]
                    if prior["offline"] == "unverified" and current["offline"] == "verified":
                        current["offline"] = "unverified"
                if previous_identity is not None and semantic_status == "current" and (
                    previous_identity != semantic_identity or semantic.get("coverage") != detail.get("coverage")
                ):
                    semantic_status = "stale"
                semantic.update(detail)
                if semantic_status != "current" or "fallback_reason" in detail:
                    # Half an answer by meaning would favour one phrasing over the other.
                    retrieval_mode = "lexical-fallback"
                    dense = [[] for _ in questions]
                    break
            # A failed page invalidates the document for the whole answer,
            # including matches already verified under a different phrasing.
            integrity = semantic.get("integrity")
            if rejected and len(questions) > 1 and isinstance(integrity, dict):
                for number, matches in enumerate(dense):
                    dense[number] = [page for page in matches if page.sha256 not in rejected]
                    integrity["candidates_rejected"] += len(matches) - len(dense[number])

        scope_preferences = scope.preferred_paths() if scope is not None else {}
        observations: dict[str, object] = {
            "requested_mode": requested_mode,
            "retrieval_mode": retrieval_mode,
            "meaning_share": meaning_share if requested_mode == "hybrid" else None,
            "semantic_identity": semantic_identity,
            "fingerprint": reader.meta["fingerprint"],
            "queries": questions,
            "own": sorted(own_paths),
            "unit": unit_id or "",
            "module": module_id or "",
            "source": (scope.source_id if scope is not None else "") or "",
            "material": (scope.material if scope is not None else "") or "",
            "scope": [
                [member.material, member.sha256 or "", member.reason or ""]
                for member in (scope.members if scope is not None else ())
            ],
            "scope_unavailable": (
                scope.unavailable_reason if scope is not None else None
            ),
            "scope_incompatible": bool(scope.incompatible) if scope is not None else False,
            "allowed": sorted(allowed_shas) if allowed_shas is not None else "*",
            "dead": sorted(effective_dead),
            "preferred": sorted(scope_preferences.items()),
            # The alias expansion changes the FTS expression itself, so a
            # registry edit between pages would re-rank rows without any
            # material moving; the route map changes the ``material`` label a
            # hit reports. Both belong to what the caller observed.
            "expansion": [[list(also_known), list(ids)] for also_known, ids in named],
            "routes": sorted(live.route_sha_to_path.items()),
            # A registry edit rewrites the label a hit reports without moving
            # a byte, exactly as a route rename does; a page continued past
            # offset 0 must be bound to the identity the first page used.
            "bibliography": _observations_digest(
                {path: record.to_dict() for path, record in bibliography.items()}
            ),
        }
        alternate_paths = {
            sha: path for sha, path in (preferred_paths or {}).items()
            if path != reader.docs[sha].material
            and path != scope_preferences.get(sha)
        }
        if alternate_paths:
            observations["bibliographic_paths"] = sorted(alternate_paths.items())
        if requested_mode != "lexical":
            observations["dense_candidates"] = [
                # Float32 padding can change the last bits between batch and
                # single inference. Pin the ordered chunks and the actual
                # fused order below, never the transient raw cosine.
                [(page.sha256, page.page_no, page.char_start, page.char_end) for page in pages]
                for pages in dense
            ]

        if batch is not None and batch.freshness is not None:
            freshness = batch.freshness
        else:
            freshness = _compute_text_cache_freshness(repo_root, reader.cache_records)
            if (reader.meta.get("extractor") != CACHE_EXTRACTOR
                    or reader.meta.get("builder") != LEXICAL_BUILDER):
                freshness = {"matches_text_cache": False, "changed_shas": sorted(reader.cache_records)}
            if batch is not None:
                batch.freshness = freshness
        if batch is not None:
            batch.library = observed.library
            batch.documents = observed.documents
            batch.paths = observed.paths
        coverage = _build_coverage_block(
            reader=reader,
            bindings_by_sha=live.bindings_by_sha,
            route_sha_to_path=live.route_sha_to_path,
            dead_shas=effective_dead,
            unit_id=unit_id,
            module_id=module_id,
            scope_complete=scope_complete,
            live_paths=preferred_paths,
        )

        guide: list[PageGuide] = []
        if allowed_shas is not None and not allowed_shas:
            found = _Found(grouping_digest=_observations_digest({"groups": []}))
        else:
            try:
                found = _query_hits(
                    reader=reader,
                    repo_root=repo_root,
                    phrasings=[
                        _Phrasing(question, also_known[1:], pages)
                        for question, (also_known, _), pages in zip(questions, named, dense, strict=True)
                    ],
                    limit=limit,
                    offset=offset,
                    unit_id=unit_id,
                    module_id=module_id,
                    bindings_by_sha=live.bindings_by_sha,
                    dead_shas=effective_dead,
                    allowed_shas=allowed_shas,
                    vm_step_budget=vm_step_budget,
                    live_paths=preferred_paths or {},
                    observations=live.observations,
                    outlines=batch.outlines if batch is not None else {},
                    retrieval_mode=retrieval_mode,
                    meaning_share=meaning_share,
                    own_shas={sha for sha, path in live.live_paths.items() if path in own_paths},
                    bibliography=bibliography,
                    page_guide=guide if page_guide else None,
                )
            except GenerationError as err:
                if expected_observations is not None:
                    raise ObservationsChanged("The page generation is unavailable. Restart this lookup.") from err
                return SearchResult(
                    status="unavailable",
                    reason=err.reason,
                    message=err.message,
                    query=clean_query,
                    semantic={"requested_mode": requested_mode} if requested_mode != "lexical" else None,
                    completeness=build_completeness(
                        status="unavailable", offset=offset, limit=limit,
                        returned=0, has_more=False,
                    ),
                )

        observations["grouping"] = found.grouping_digest
        if preferred_paths:
            observations["locations"] = sorted(preferred_paths.items())
        if pages_only:
            observations["intent"] = "material.search/pages-only/v1"
        observed_digest = _observations_digest(observations)
        # The readable reply prints the first 16 characters only.
        known = (observed_digest, observed_digest.removeprefix("sha256:")[:16])
        if expected_observations is not None and expected_observations not in known:
            raise ObservationsChanged(
                "material, filters or sections changed since that answer; "
                "search again without --offset")
        completeness = build_completeness(
            status="ok",
            offset=offset,
            limit=limit,
            returned=len(found.hits),
            has_more=found.has_more,
            scan_truncated=found.scan_truncated,
            total_hits=found.total_hits,
            total_hits_known=found.total_hits is not None,
            coverage=coverage,
            continuation_supported=True,
            exhaustive=found.total_hits is not None,
        )
        if batch is None and not live.observations.validate():
            raise ObservationsChanged("Material observations changed while searching.")
        return SearchResult(
            status="ok",
            query=clean_query,
            has_more=found.has_more,
            hits=found.hits,
            others=found.others,
            own_count=found.own_count,
            words=found.words,
            documents_searched=(
                None if allowed_shas is None else len(set(allowed_shas) - set(effective_dead))
            ),
            fingerprint=reader.meta["fingerprint"],
            freshness=freshness,
            coverage=coverage,
            expansion=expansion,
            scan_truncated=found.scan_truncated,
            scope=scope_block,
            observations_sha256=observed_digest,
            completeness=completeness,
            total_hits=found.total_hits,
            total_hits_known=found.total_hits is not None,
            retrieval_mode=retrieval_mode,
            semantic_index_status=semantic_status,
            semantic=semantic if requested_mode != "lexical" else None,
            page_guide=guide,
            source_owners={
                path: [source_id for source_id, _ in source_claims[path]]
                for path in {str(hit["material"]) for hit in found.hits}
                if path in source_claims
            },
            # Over the documents this answer searched, not the whole index.
            structure_coverage=reader.structure_coverage(
                allowed_shas
                if allowed_shas is not None
                else (sha for sha in reader.docs if sha not in effective_dead)
            ),
        )
    finally:
        if batch is None:
            reader.close()
