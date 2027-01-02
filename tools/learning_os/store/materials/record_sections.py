"""Owned unified record sections, upstream search hygiene and card trigger fields.

One deterministic representation of a material/PDF/note/card derivative:
record kind and identity, optional version/page, content digest, and ordered
sections with stable identities.  The one order rule for found places (printed
lists after the pages they point to, three places per document first, a page
that repeats another one last) lives here too, so no search path keeps its own.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from itertools import islice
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

#: What a printed list calls itself. The whole title or heading has to be one of these
#: names: "Index" is a list, "Index structures" is a chapter.
_LIST_NAMES = (
    r"(?:(?:subject|author|name|general) )?index(?: of (?:terms|names|symbols|notation))?"
    r"|(?:stichwort|sachwort|sach|namen?s?|personen)(?:verzeichnis|register)|register"
    r"|(?:table of |brief |short |detailed )?contents?(?: in (?:brief|detail)| at a glance)?"
    r"|inhalt(?:sverzeichnis|sübersicht)?|glossar(?:y)?"
    r"|list of (?:figures|tables|symbols|algorithms)"
    r"|(?:abbildungs|tabellen|symbol|abkürzungs)verzeichnis"
)
_SOURCE_NAMES = r"bibliography|references|literature|literatur(?:verzeichnis)?"
_LIST_HEADING_RE = re.compile(
    r"^[\W\d]*(?:(?:appendix|anhang|chapter)\b[\W\d]*(?:[a-z]\b)?[\W\d]*)?(?:[ivxlc]+\b[\W\d]*)?"
    rf"(?:{_LIST_NAMES}|(?P<sources>{_SOURCE_NAMES}))"
    r"[\W\d]*(?:[ivxlc]+|\((?:continued|cont\.?|fortsetzung)\))?[\W\d]*$",
    re.I,
)
_YEAR_RE = re.compile(r"\b(?:1[89]\d\d|20[0-4]\d)\b")
#: Asking for the list itself. Inside a question about the subject ("B-tree index",
#: "contents of a file") the bare words "index" and "contents" mean something else.
_LIST_REQUEST_RE = re.compile(
    r"\b(?:table of contents|inhaltsverzeichnis|stichwortverzeichnis|sachverzeichnis|"
    r"literaturverzeichnis|bibliography|glossary|glossar|(?:subject|author) index|"
    r"stupo|pr(?:ü|ue)fungsordnung|modulhandbuch|modulkatalog|module (?:catalogue?|handbook))\b"
    r"|^\W*(?:(?:show|open|give|find|zeig\w*|öffne)\s+)?(?:(?:me|mir)\s+)?(?:(?:the|das|den|die)\s+)?"
    r"(?:book\s+)?(?:index|contents|references|literatur)\W*$",
    re.I,
)
_CATALOG_FILE_RE = re.compile(
    r"(stupo|pruefungsordnung|modulhandbuch|vorlesungsverzeichnis|syllabus|curriculum)",
    re.I,
)
_INDEX_LINE_RE = re.compile(r"(?:,\s*\d+(?:[–-]\d+)?){2,}|\.{4,}\s*\d+")
#: A line that ends like an entry: a word, then one page or several.
_ENTRY_LINE_RE = re.compile(
    r"[^\W\d]\W*\s\d{1,4}(?:\s?[–-]\s?\d{1,4})?(?:,\s*\d{1,4}(?:\s?[–-]\s?\d{1,4})?)*[,;.]?$"
)
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*?)\s*$")
_PIECE_CHARS = 1800
_SHORT_PIECE = 200
_PIECE_HEADING_RE = re.compile(r"^(#{1,4})[ \t]+(.*)$", re.M)
_FENCE_RE = re.compile(r"```.*?```", re.S)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_LIST_HEADINGS = ("contents", "table of contents", "inhalt", "sources", "quellen")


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


def asks_for_a_list(question: str) -> bool:
    """Whether the question wants the printed index, contents, sources or module catalogue itself."""
    return bool(_LIST_REQUEST_RE.search(question or ""))


def _names_a_list(line: str, body: str) -> bool:
    """A title or heading that is nothing but the name of a list.

    "References" is also a chapter of every C++ book. It counts as the list of sources
    only on a page that holds several years.
    """
    found = _LIST_HEADING_RE.match(line.strip())
    if found is None:
        return False
    return found["sources"] is None or len(_YEAR_RE.findall(body)) >= 3


def is_index_or_catalog_page(
    material_path: str,
    body: str,
    outline_title: str,
) -> tuple[bool, str]:
    """The one detector for printed lists: index, contents, sources, module catalogue."""
    if _CATALOG_FILE_RE.search(material_path):
        return True, "admin_catalog"
    body = body or ""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    # The page number often stands above the heading, so the first two lines with text count.
    with_text = (line for line in lines if re.search(r"\w", line))
    if any(_names_a_list(line, body) for line in islice(with_text, 2)):
        return True, "heading_index_toc"
    if outline_title and _names_a_list(outline_title, body):
        return True, "outline_index_toc"
    idx_lines = sum(1 for line in lines if _INDEX_LINE_RE.search(line))
    if len(lines) >= 12 and (idx_lines / len(lines) >= 0.30 or idx_lines >= 12):
        return True, "dense_index_lines"
    if len(lines) >= 12 and sum(1 for line in lines if _ENTRY_LINE_RE.search(line)) >= 0.7 * len(lines):
        return True, "dense_index_lines"
    toc_lines = sum(1 for line in lines if re.search(r"\.\s*\.\s*\.\s*\d+\s*$", line))
    if len(lines) >= 8 and toc_lines / len(lines) >= 0.25:
        return True, "dotted_toc"
    return False, ""


#: So many places of one document stand in front before other documents had their turn.
PLACES_PER_DOCUMENT = 3
#: Two pages are copies when they share this part of their words (a slide and its reprint).
_COPY_SHARE = 0.9
_COPY_MIN_WORDS = 8
_COPY_WORD_RE = re.compile(r"\w+")


@dataclass(frozen=True)
class FoundPlace[Key]:
    """One place a search found, with what the order rule has to know about it."""

    key: Key
    document: str
    material: str
    title: str
    #: Read only when the rule needs it, and only once per place.
    body: Callable[[], str]


def arrange[Key](
    places: Iterable[FoundPlace[Key]],
    *,
    lead: Sequence[FoundPlace[Key]] = (),
    asks_for_list: bool = False,
) -> Iterator[Key]:
    """The one order rule for found places, lazily: best first, with three corrections.

    Every document has its best three places in front before one gets a fourth. Printed
    lists come after the pages they point to, unless the question asks for one. A page
    that repeats one already given comes last. *lead* stands in front whatever its score.
    Nothing is ever left out, so an answer continued with an offset stays complete.
    """
    given: Counter[str] = Counter()
    shown: list[tuple[int, Counter[str]]] = []
    further: list[FoundPlace[Key]] = []
    lists: list[FoundPlace[Key]] = []
    copies: list[FoundPlace[Key]] = []

    def repeats(place: FoundPlace[Key]) -> bool:
        words = Counter(_COPY_WORD_RE.findall(place.body().casefold()))
        size = words.total()
        if size >= _COPY_MIN_WORDS and any(
            min(size, other_size) >= _COPY_SHARE * max(size, other_size)
            and (words & other).total() >= _COPY_SHARE * max(size, other_size)
            for other_size, other in shown
        ):
            copies.append(place)
            return True
        shown.append((size, words))
        return False

    for place in lead:
        if not repeats(place):
            given[place.document] += 1
            yield place.key
    for place in places:
        if not asks_for_list and is_index_or_catalog_page(
            place.material, place.body(), place.title
        )[0]:
            lists.append(place)
        elif given[place.document] >= PLACES_PER_DOCUMENT:
            further.append(place)
        elif not repeats(place):
            given[place.document] += 1
            yield place.key
    for place in further:
        if not repeats(place):
            yield place.key
    yield from (place.key for place in lists)
    yield from (place.key for place in copies)


__all__ = [
    "ENHANCED_CARD_FIELDS",
    "FoundPlace",
    "PLACES_PER_DOCUMENT",
    "RECORD_REPRESENTATION_VERSION",
    "RecordDocument",
    "RecordKind",
    "RecordSection",
    "arrange",
    "asks_for_a_list",
    "card_record",
    "card_trigger_fields",
    "content_digest_bytes",
    "content_digest_value",
    "enhanced_card_sections",
    "extract_note_beliefs",
    "extract_note_pieces",
    "is_index_or_catalog_page",
    "markdown_sections",
    "material_page_record",
    "natural_field_value",
    "normalize_record_text",
    "note_record",
    "records_digest",
]
