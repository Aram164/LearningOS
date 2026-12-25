"""Concept-relation lifecycle and evidence defaults (P1, IMPLEMENTATION-PLAN §P1).

Stored rows stay byte-identical by default: missing optional fields are
projected with these defaults, never bulk-migrated into the registry.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import NotRequired, TypedDict

from learning_os.domain.verbatim import matches as _quote_matches
from learning_os.domain.verbatim import normalise as _verbatim_normalise

_EVIDENCE_PART_RE = re.compile(r"[0-9a-f]{12}-p[1-9][0-9]*")
#: The stored form holds at most this many pages under one connection.
MAX_EVIDENCE = 8
#: The stored form holds at most this many characters of a quote.
MAX_QUOTE_CHARS = 240


class EvidenceBinding(TypedDict):
    source_id: str
    material_relpath: str
    file_sha256: str
    page: int
    quote: NotRequired[str]


RelationRow = TypedDict("RelationRow", {
    "from": str,
    "to": str,
    "type": str,
    "context": NotRequired[str],
    "source": NotRequired[str],
    "status_reason": NotRequired[str],
    "origin": NotRequired[str],
    "status": NotRequired[str],
    "pinned": NotRequired[bool],
    "evidence_disputed": NotRequired[bool],
    "evidence": NotRequired[list[EvidenceBinding]],
})


def enriched_relation(row: RelationRow) -> RelationRow:
    """A copy of ``row`` with every optional P1 field present."""
    out = row.copy()
    out.setdefault("origin", "pilot")
    out.setdefault("status", "active")
    out.setdefault("pinned", False)
    out.setdefault("evidence_disputed", False)
    out.setdefault("evidence", [])
    return out


def is_active(row: Mapping[str, object]) -> bool:
    return row.get("status", "active") == "active"


def is_decorated(row: Mapping[str, object]) -> bool:
    """Whether a row carries P1 decoration that forbids hard deletion.

    Decided by value, not by key presence, so it matches the UI's
    ``isDecorated`` exactly: a row that was pinned and then unpinned stores
    ``pinned: false`` and is as removable as one that was never pinned.
    """
    return (row.get("status", "active") != "active"
            or row.get("pinned") is True
            or bool(row.get("evidence"))
            or row.get("evidence_disputed") is True
            or bool(str(row.get("status_reason") or "").strip())
            or row.get("origin") == "aram")


def normalize_quote(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def quote_on_page(quote: str, page_text: str) -> bool:
    """Whether a page carries these words, using the shared quotation engine.

    PDF extraction artifacts are tolerated: loose umlaut dots ("f\u00a8ur"),
    ligatures, soft hyphens, line-break hyphenation and irregular whitespace.
    Punctuation and mathematical symbols stay significant: ``x + y`` does not
    match ``x − y``, ``x = 0`` does not match ``x ≠ 0`` and ``a / b`` does not
    match ``ab``.
    """
    wanted = _verbatim_normalise(quote)
    return any(ch.isalnum() for ch in wanted) and _quote_matches(quote, page_text)


def evidence_state(row: Mapping[str, object], binding_states: list[str] | None = None) -> str:
    """Precedence: disputed > stale > missing > verified (§P1 step 6)."""
    if row.get("evidence_disputed"):
        return "disputed"
    evidence = row.get("evidence") or []
    if not evidence:
        return "missing"
    if binding_states and any(state != "ok" for state in binding_states):
        return "stale"
    return "verified"


def connection_row(
    from_id: str, kind: str, to_id: str, reason: str, source: str,
    evidence: list[EvidenceBinding],
) -> RelationRow:
    return {
        "from": from_id, "type": kind, "to": to_id, "context": reason,
        "source": source, "origin": "pilot", "evidence": evidence,
    }


def guess_row(from_id: str, kind: str, to_id: str, reason: str) -> RelationRow:
    return {
        "from": from_id, "type": kind, "to": to_id,
        "context": "Guess: " + reason, "origin": "aram",
    }


def stands_on(row: Mapping[str, object]) -> str:
    """The page a connection stands on as FILE:PAGE; several are counted, books by their source."""
    found = evidence_rows(row)
    pages = list(dict.fromkeys(f"{str(e.get('file_sha256') or '')[:12]}:{e.get('page')}" for e in found))
    if len(pages) < 2:
        return "".join(pages)
    books = len({e.get("source_id") for e in found})
    return f"{len(pages)} pages, {books} book{'s' if books > 1 else ''}, first {pages[0]}"


def evidence_item_id(name: str, binding: Mapping[str, object]) -> str:
    """The identity of one page under a connection: ``A.kind.B.<file>-p<page>``."""
    return f"{name}.{str(binding.get('file_sha256') or '')[:12]}-p{binding.get('page')}"


def connection_of_evidence_item(item_id: str) -> str | None:
    """The connection an evidence identity belongs to, or None for any other ID."""
    name, _dot, last = item_id.rpartition(".")
    return name if _EVIDENCE_PART_RE.fullmatch(last) and name.count(".") == 2 else None


def evidence_rows(row: Mapping[str, object]) -> list[dict[str, object]]:
    raw = row.get("evidence")
    return [dict(item) for item in raw if isinstance(item, Mapping)] if isinstance(raw, list) else []


def same_page(one: Mapping[str, object], other: Mapping[str, object]) -> bool:
    """One page of one file. A replaced file under the same path is the same place."""
    return one.get("page") == other.get("page") and (
        one.get("file_sha256") == other.get("file_sha256")
        or (one.get("source_id"), one.get("material_relpath"))
        == (other.get("source_id"), other.get("material_relpath"))
    )


def strengthened_row(row: Mapping[str, object], binding: Mapping[str, object]) -> dict[str, object]:
    """The same connection with one more page; its reason and first source stay."""
    return {**row, "evidence": [*evidence_rows(row), dict(binding)]}


def without_page(row: Mapping[str, object], name: str, item_id: str) -> dict[str, object]:
    """The connection without the one page ``item_id`` names; everything else stays."""
    left = [item for item in evidence_rows(row) if evidence_item_id(name, item) != item_id]
    out = {key: value for key, value in row.items() if key != "evidence"}
    return {**out, "evidence": left} if left else out


def withdrawn_row(row: Mapping[str, object], action: str) -> dict[str, object]:
    new_row = dict(row)
    if action == "reject":
        new_row["status"] = "vetoed"
        new_row["status_reason"] = "rejected by Aram"
    else:
        new_row["status"] = "retracted"
        new_row["status_reason"] = "taken back"
    return new_row


def restored_row(row: Mapping[str, object]) -> dict[str, object]:
    return {
        key: value for key, value in row.items()
        if key not in ("status", "status_reason")
    }
