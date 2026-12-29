"""Owned unified record sections, upstream search hygiene and card trigger fields.

One deterministic representation of a material/PDF/note/card derivative:
record kind and identity, optional version/page, content digest, and ordered
sections with stable identities.  The small deterministic hygiene pass that
T1 validated (index/TOC/catalog suppression, per-document diversity cap and
overflow backfill) lives here once, so the material, note and readable search
paths no longer keep handler-specific copies.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Literal

from learning_os.domain import note_form
from learning_os.store.private_journal import canonical_json_bytes

RECORD_REPRESENTATION_VERSION = 1

#: The eight optional v2 reading-card fields whose presence triggers its own
#: indexed section.  Order is stable and part of the representation contract.
ENHANCED_CARD_FIELDS: tuple[str, ...] = (
    "when_useful",
    "mechanisms",
    "assumptions",
    "distinctions",
    "common_traps",
    "logical_direction",
    "equation_sketches",
    "claims",
)

RecordKind = Literal["material-page", "note", "card"]

_INDEX_REQUEST_RE = re.compile(
    r"\b(index|bibliography|table of contents|inhaltsverzeichnis|"
    r"stichwortverzeichnis|stupo)\b",
    re.I,
)
_INDEX_TITLE_RE = re.compile(
    r"\b(index|stichwortverzeichnis|sachverzeichnis|table of contents|"
    r"inhaltsverzeichnis|contents|bibliography|references|"
    r"literaturverzeichnis|glossary|abbildungsverzeichnis)\b",
    re.I,
)
_CATALOG_FILE_RE = re.compile(
    r"(stupo|pruefungsordnung|modulhandbuch|vorlesungsverzeichnis|syllabus|curriculum)",
    re.I,
)
_INDEX_LINE_RE = re.compile(r"(?:,\s*\d+(?:[–-]\d+)?){2,}|\.{4,}\s*\d+")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*?)\s*$")
_PIECE_CHARS = 1800
_SHORT_PIECE = 200
_PIECE_HEADING_RE = re.compile(r"^(#{1,4})[ \t]+(.*)$", re.M)
_FENCE_RE = re.compile(r"```.*?```", re.S)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_LIST_HEADINGS = ("contents", "inhalt", "sources", "quellen")


def extract_note_beliefs(body: str) -> tuple[str, str, str]:
    """Extract a note's ``Shows`` / ``Needs`` / ``Leaves out`` summary lines."""
    shows = needs = leaves_out = ""
    for line in (body or "").splitlines():
        if line.startswith("- **Shows:**"):
            shows = line.split(":**", 1)[1].strip()
        elif line.startswith("- **Needs:**"):
            needs = line.split(":**", 1)[1].strip()
        elif line.startswith("- **Leaves out:**"):
            leaves_out = line.split(":**", 1)[1].strip()
    if not shows:
        shows = note_form.lead(body) or ""
    return shows, needs, leaves_out


def extract_note_pieces(body: str) -> list[tuple[str, str]]:
    """Cut one note body at its headings into ``(heading, text)`` pieces (<= 1,800 chars)."""
    cleaned = _COMMENT_RE.sub("", body or "")
    fences = [match.span() for match in _FENCE_RE.finditer(cleaned)]
    heads = [
        (match.start(), match.end(), len(match.group(1)), match.group(2).strip())
        for match in _PIECE_HEADING_RE.finditer(cleaned)
        if not any(start <= match.start() < end for start, end in fences)
    ]
    if not heads or heads[0][0] > 0:
        heads.insert(0, (0, 0, 0, ""))
    out: list[list[str]] = []
    path: list[tuple[int, str]] = []
    for index, (_start, text_from, level, title) in enumerate(heads):
        text_to = heads[index + 1][0] if index + 1 < len(heads) else len(cleaned)
        path = [(depth, name) for depth, name in path if depth < level]
        if level:
            path.append((level, title))
        if title.casefold().startswith(_LIST_HEADINGS):
            continue
        text = cleaned[text_from:text_to].strip()
        for at in range(0, len(text), _PIECE_CHARS):
            part = text[at:at + _PIECE_CHARS]
            if len(part) >= _SHORT_PIECE or not out or len(out[-1][1]) + len(part) > _PIECE_CHARS:
                out.append([" > ".join(name for _d, name in path), part])
            else:
                out[-1][1] += part if at else f"\n\n{title}: {part}"
    if not out and cleaned.strip():
        text = (
            _PIECE_HEADING_RE.sub("", cleaned, count=1).strip()
            if heads[0][2]
            else cleaned.strip()
        )
        out.append([heads[0][3], (text or cleaned.strip())[:_PIECE_CHARS]])
    return [(heading, text) for heading, text in out]


def normalize_record_text(text: str) -> str:
    """Unicode NFC-normalize record text while preserving original wording/case."""
    return unicodedata.normalize("NFC", text)


def content_digest_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def content_digest_value(value: object) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("boolean is not an integer field")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value)
    raise ValueError(f"not an integer field: {type(value).__name__}")


def natural_field_value(value: object) -> str:
    """Render one enhanced card field deterministically for its record section."""
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, Mapping):
                rendered = ", ".join(
                    f"{key}: {natural_field_value(item[key])}"
                    for key in sorted(item)
                    if item[key] not in (None, "", [])
                )
                parts.append(rendered)
            else:
                parts.append(str(item))
        return "; ".join(parts)
    if isinstance(value, Mapping):
        return ", ".join(
            f"{key}: {natural_field_value(value[key])}"
            for key in sorted(value)
            if value[key] not in (None, "", [])
        )
    return str(value)


@dataclass(frozen=True)
class RecordSection:
    """One ordered section of a record, with its stable identity."""

    section_id: str
    heading: str
    text: str
    kind: str = "body"
    trigger: str | None = None
    page: int | None = None

    @cached_property
    def section_digest(self) -> str:
        """Content-addressed digest of one section, independent of position or parent record."""
        return content_digest_value({
            "kind": self.kind,
            "heading": self.heading,
            "text": self.text,
        })

    def to_dict(self) -> dict[str, object]:
        return {
            "section_id": self.section_id,
            "heading": self.heading,
            "text": self.text,
            "kind": self.kind,
            "trigger": self.trigger,
            "page": self.page,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> RecordSection:
        return cls(
            section_id=str(value["section_id"]),
            heading=str(value["heading"]),
            text=str(value["text"]),
            kind=str(value.get("kind") or "body"),
            trigger=str(value["trigger"]) if value.get("trigger") is not None else None,
            page=_optional_int(value.get("page")),
        )


@dataclass(frozen=True)
class RecordDocument:
    """Canonical record representation with content digest and trigger metadata."""

    record_kind: RecordKind
    record_id: str
    version: int | None
    content_digest: str
    sections: tuple[RecordSection, ...] = field(default_factory=tuple)
    fields: tuple[str, ...] = field(default_factory=tuple)
    material: str | None = None
    page: int | None = None
    source_digest: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "record_kind": self.record_kind,
            "record_id": self.record_id,
            "version": self.version,
            "content_digest": self.content_digest,
            "sections": [section.to_dict() for section in self.sections],
            "fields": list(self.fields),
            "material": self.material,
            "page": self.page,
            "source_digest": self.source_digest,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> RecordDocument:
        raw_sections = value.get("sections")
        sections = tuple(
            RecordSection.from_dict(item)
            for item in (raw_sections if isinstance(raw_sections, list) else [])
            if isinstance(item, Mapping)
        )
        raw_fields = value.get("fields")
        fields = tuple(
            str(item) for item in (raw_fields if isinstance(raw_fields, list) else [])
        )
        raw_metadata = value.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, Mapping) else {}
        return cls(
            record_kind=_record_kind(str(value["record_kind"])),
            record_id=str(value["record_id"]),
            version=_optional_int(value.get("version")),
            content_digest=str(value["content_digest"]),
            sections=sections,
            fields=fields,
            material=str(value["material"]) if value.get("material") is not None else None,
            page=_optional_int(value.get("page")),
            source_digest=(
                str(value["source_digest"])
                if value.get("source_digest") is not None else None
            ),
            metadata=metadata,
        )


def _record_kind(value: str) -> RecordKind:
    if value == "material-page":
        return "material-page"
    if value == "note":
        return "note"
    if value == "card":
        return "card"
    raise ValueError(f"unknown record kind: {value!r}")


def card_trigger_fields(card: Mapping[str, object]) -> tuple[str, ...]:
    """The present enhanced card fields, in stable trigger order."""
    present = []
    for name in ENHANCED_CARD_FIELDS:
        value = card.get(name)
        if value not in (None, "", [], {}):
            present.append(name)
    return tuple(present)


def enhanced_card_sections(card: Mapping[str, object]) -> list[RecordSection]:
    """One section per present enhanced card field, matching the T1 prototype."""
    material = str(card.get("material") or "")
    stem = Path(material).stem if material else "card"
    sections: list[RecordSection] = []
    for name in ENHANCED_CARD_FIELDS:
        value = card.get(name)
        if value in (None, "", [], {}):
            continue
        rendered = natural_field_value(value)
        text = f"{stem} {name.replace('_', ' ')}: {rendered}"[:1200]
        sections.append(RecordSection(
            section_id=f"field:{name}",
            heading=name,
            text=normalize_record_text(text),
            kind="field",
            trigger=name,
        ))
    return sections


def card_record(card: Mapping[str, object]) -> RecordDocument:
    """Record document for one stored card version (paraphrase, pointers, 8 fields)."""
    handle = str(card.get("card") or "")
    version_value = card.get("version")
    version = int(version_value) if isinstance(version_value, int) and not isinstance(
        version_value, bool
    ) else None
    material = str(card.get("material") or "") or None
    source_digest = str(card.get("recorded_source_digest") or "") or None
    sections: list[RecordSection] = []
    paraphrase = card.get("paraphrase")
    if isinstance(paraphrase, str):
        sections.append(RecordSection(
            section_id="paraphrase",
            heading="paraphrase",
            text=normalize_record_text(paraphrase),
            kind="body",
        ))
    raw_pointers = card.get("pointers")
    if isinstance(raw_pointers, list) and raw_pointers:
        pointer_texts = []
        for pointer in raw_pointers:
            if not isinstance(pointer, Mapping):
                continue
            pointer_texts.append(
                f"p.{pointer.get('page')} {pointer.get('kind')} {pointer.get('label')}"
            )
        if pointer_texts:
            sections.append(RecordSection(
                section_id="pointers",
                heading="pointers",
                text=normalize_record_text(" ".join(pointer_texts)),
                kind="pointers",
            ))
    sections.extend(enhanced_card_sections(card))
    return RecordDocument(
        record_kind="card",
        record_id=handle,
        version=version,
        content_digest=content_digest_value(dict(card)),
        sections=tuple(sections),
        fields=card_trigger_fields(card),
        material=material,
        source_digest=source_digest,
        metadata={"record_digest": content_digest_value(dict(card))},
    )


def markdown_sections(body: str) -> list[RecordSection]:
    """Deterministic heading sections for one note body (preamble included)."""
    text = normalize_record_text(body)
    sections: list[RecordSection] = []
    heading = "body"
    buffer: list[str] = []
    counter = 0

    def flush() -> None:
        nonlocal counter, buffer
        content = "\n".join(buffer).strip("\n")
        if content.strip():
            counter += 1
            section_id = "body" if counter == 1 and heading == "body" else f"section-{counter}"
            sections.append(RecordSection(
                section_id=section_id,
                heading=heading,
                text=content,
                kind="body",
            ))
        buffer = []

    for line in text.splitlines():
        match = _HEADING_RE.match(line)
        if match:
            flush()
            heading = match.group(1).strip() or "body"
        else:
            buffer.append(line)
    flush()
    if not sections and text.strip():
        sections.append(RecordSection(
            section_id="body", heading="body", text=text.strip(), kind="body"))
    return sections


def note_record(
    note_id: str,
    *,
    title: str,
    body: str,
    content_digest: str | None = None,
    metadata: Mapping[str, object] | None = None,
) -> RecordDocument:
    """Record document for one durable note computed from its authoritative bytes."""
    normalized = normalize_record_text(body)
    digest = content_digest or content_digest_value({"note_id": note_id, "body": normalized})
    return RecordDocument(
        record_kind="note",
        record_id=note_id,
        version=None,
        content_digest=digest,
        sections=tuple(markdown_sections(normalized)),
        fields=(),
        metadata={"title": title, **dict(metadata or {})},
    )


def material_page_record(
    sha256: str,
    page: int,
    *,
    material: str,
    body: str,
    title: str = "",
    section_title: str = "",
    metadata: Mapping[str, object] | None = None,
) -> RecordDocument:
    """Record document for one indexed PDF page."""
    normalized = normalize_record_text(body)
    digest = content_digest_value({
        "sha256": sha256,
        "page": page,
        "material": material,
        "body": normalized,
    })
    section = RecordSection(
        section_id=f"p.{page}",
        heading=section_title or title or material,
        text=normalized,
        kind="body",
        page=page,
    )
    return RecordDocument(
        record_kind="material-page",
        record_id=f"{sha256}:{page}",
        version=None,
        content_digest=digest,
        sections=(section,),
        fields=(),
        material=material,
        page=page,
        source_digest=sha256,
        metadata={"title": title, "section_title": section_title, **dict(metadata or {})},
    )


def records_digest(records: Sequence[RecordDocument]) -> str:
    """Order-independent digest over a set of record documents."""
    rows = sorted(
        (record.record_kind, record.record_id, record.version, record.content_digest)
        for record in records
    )
    return content_digest_value([list(row) for row in rows])


# --------------------------------------------------------------------- hygiene


def is_index_or_catalog_page(
    material_path: str,
    body: str,
    outline_title: str,
) -> tuple[bool, str]:
    """Deterministic detector for back-of-book index, TOC, bibliography and catalogs."""
    if _CATALOG_FILE_RE.search(material_path):
        return True, "admin_catalog"
    if outline_title and _INDEX_TITLE_RE.search(outline_title):
        return True, "outline_index_toc"
    head_lines = " ".join((body or "").splitlines()[:5])
    if re.search(
        r"^\s*(index|stichwortverzeichnis|contents|table of contents|inhaltsverzeichnis)\b",
        head_lines,
        re.I,
    ):
        return True, "heading_index_toc"
    lines = [line.strip() for line in (body or "").splitlines() if line.strip()]
    idx_lines = sum(1 for line in lines if _INDEX_LINE_RE.search(line))
    if len(lines) >= 12 and (idx_lines / len(lines) >= 0.30 or idx_lines >= 12):
        return True, "dense_index_lines"
    toc_lines = sum(1 for line in lines if re.search(r"\.\s*\.\s*\.\s*\d+\s*$", line))
    if len(lines) >= 8 and toc_lines / len(lines) >= 0.25:
        return True, "dotted_toc"
    return False, ""


def _hit_page_text(
    repo_root: Path,
    digest: str,
    page: int,
    fallback: str,
    text_cache_dir: Path | None,
) -> str:
    if digest and page > 0:
        cache = (
            text_cache_dir
            if text_cache_dir is not None
            else repo_root / "generated" / ".text-cache"
        )
        path = cache / digest / f"pp-{page:04d}.txt"
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            pass
    return fallback


def apply_hygiene(
    repo_root: Path,
    query: str,
    hits: Sequence[Mapping[str, object]],
    *,
    limit: int | None = None,
    cap: int | None = 2,
    text_cache_dir: Path | None = None,
    index_headings: Mapping[tuple[str, int], bool] | None = None,
) -> list[Mapping[str, object]]:
    """Shared upstream hygiene with explicit eligibility tiers.

    Substantive pages (including their capped overflow) fill the window before
    flagged index/TOC/catalog fallback is used; document diversity applies
    within each tier.  A flagged page is therefore never preferred over a
    substantive page from the same or another document, while genuinely
    insufficient substantive candidates still fall back to flagged pages
    rather than underfilling the window.  Explicitly asking for the index maps
    every tier to substantive, preserving the existing behavior.

    Input hits are returned unchanged (same mappings) in their new deterministic
    order.  A hit without sha256/page is kept unflagged and never triggers a
    document cap.
    """
    ask = bool(_INDEX_REQUEST_RE.search(query or ""))
    annotated: list[tuple[int, int, str, Mapping[str, object]]] = []
    text_memo: dict[tuple[str, int], str] = {}
    for original_index, hit in enumerate(hits):
        digest = str(hit.get("sha256") or "")
        if not digest:
            handle = hit.get("handle")
            if isinstance(handle, str) and ":" in handle:
                prefix = handle.split(":", 1)[0]
                digest = prefix
        page_value = hit.get("page")
        page = int(page_value) if isinstance(page_value, int) and not isinstance(
            page_value, bool
        ) else 0
        material = str(hit.get("material") or "")
        section = hit.get("section")
        title = ""
        if isinstance(section, Mapping):
            raw_title = section.get("title")
            title = str(raw_title) if isinstance(raw_title, str) else ""
        elif isinstance(hit.get("section_title"), str):
            title = str(hit["section_title"])
        # Cheap checks (catalog filename / outline title) run before reading
        # any page text; only borderline hits read the cached page body once.
        flagged, _reason = is_index_or_catalog_page(material, "", title)
        if not flagged and index_headings is not None:
            # Search already classified the body from its pinned reader.
            flagged = index_headings.get((digest, page), False)
        elif not flagged:
            memo_key = (digest, page)
            body = text_memo.get(memo_key)
            if body is None:
                body = _hit_page_text(
                    repo_root, digest, page, str(hit.get("snippet") or ""),
                    text_cache_dir,
                )
                if digest and page > 0:
                    text_memo[memo_key] = body
            flagged, _reason = is_index_or_catalog_page(material, body, title)
        rank_flag = 1 if (flagged and not ask) else 0
        annotated.append((rank_flag, original_index, digest or material, hit))
    annotated.sort(key=lambda row: (row[0], row[1]))
    target = len(annotated) if limit is None else max(0, min(limit, len(annotated)))
    if target == 0:
        return []
    picked: list[Mapping[str, object]] = []
    counts: Counter[str] = Counter()
    tiers = [
        [row for row in annotated if row[0] == flag]
        for flag in (0, 1)
    ]
    for tier in tiers:
        if len(picked) >= target:
            break
        if not tier:
            continue
        overflow: list[tuple[str, Mapping[str, object]]] = []
        for _rank_flag, _original_index, doc_key, hit in tier:
            if cap is None or not doc_key or counts[doc_key] < cap:
                picked.append(hit)
                if doc_key:
                    counts[doc_key] += 1
            else:
                overflow.append((doc_key, hit))
            if len(picked) >= target:
                break
        if len(picked) < target:
            for doc_key, hit in overflow:
                picked.append(hit)
                if doc_key:
                    counts[doc_key] += 1
                if len(picked) >= target:
                    break
    return picked[:target]


def hit_hygiene_reasons(
    repo_root: Path,
    hits: Sequence[Mapping[str, object]],
    *,
    text_cache_dir: Path | None = None,
) -> list[str]:
    """Diagnostic reasons for flagged hits (tests and audit helpers only)."""
    reasons: list[str] = []
    for hit in hits:
        digest = str(hit.get("sha256") or "")
        page_value = hit.get("page")
        page = int(page_value) if isinstance(page_value, int) and not isinstance(
            page_value, bool
        ) else 0
        material = str(hit.get("material") or "")
        body = _hit_page_text(
            repo_root, digest, page, str(hit.get("snippet") or ""), text_cache_dir,
        )
        section = hit.get("section")
        title = ""
        if isinstance(section, Mapping) and isinstance(section.get("title"), str):
            title = str(section["title"])
        flagged, reason = is_index_or_catalog_page(material, body, title)
        reasons.append(reason if flagged else "")
    return reasons


__all__ = [
    "ENHANCED_CARD_FIELDS",
    "RECORD_REPRESENTATION_VERSION",
    "RecordDocument",
    "RecordKind",
    "RecordSection",
    "apply_hygiene",
    "card_record",
    "card_trigger_fields",
    "content_digest_bytes",
    "content_digest_value",
    "enhanced_card_sections",
    "extract_note_beliefs",
    "extract_note_pieces",
    "hit_hygiene_reasons",
    "is_index_or_catalog_page",
    "markdown_sections",
    "material_page_record",
    "natural_field_value",
    "normalize_record_text",
    "note_record",
    "records_digest",
]
