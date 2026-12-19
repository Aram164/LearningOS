"""Current-turn page evidence from Codex's managed PDF reads, for citation checks.

Codex reports each call of the managed ``material_span`` tool as an
``mcp_tool_call`` item: ``item.started``, then ``item.completed`` with the tool's
text content and a ``status``. One item yields page identities only when both
events pair up by item id after this turn's ``turn.started``, name the
``learningos_research`` server and its ``material_span`` tool with the same
arguments, and report ``status: "completed"`` with no error. Its one text content
must decode strictly to a schema-valid completed ``evidence-v1`` envelope whose
result corresponds to the request. Of its PDF spans, only the pages listed in
``pages_delivered`` (read in full and present in the excerpt) become
``(digest, page)`` identities. Everything else is counted under a fixed reason
and dropped. No tool text is kept.

What a completed item proves was measured on Codex 0.179.0 with a scripted
server. ``isError: true`` turns ``status`` into ``"failed"`` even when the content
looks like a completed envelope. JSON-RPC errors and tool timeouts fail with
``error`` set and no result. An interrupted turn never completes the item. So a
completed item shows that the full page reached Codex's runtime. It does not show
that the model saw the page: an unprinted code-mode result never reached the next
model request. Activation is therefore limited to the versions in
``CODEX_EVIDENCE_VERSIONS``; any other version keeps ordinary links.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from learning_os.adapters.research_executor import (
    RequestRefused,
    parse_material_span_request,
    result_corresponds,
)
from learning_os.store.contracts.json_schema import ContractValidationError, validate_contract
from learning_os.store.strict_json import StrictJSONError, loads_strict

#: Codex builds whose events passed the success and negative controls (managed
#: launcher, scripted failures, an error reply with convincing content, protocol
#: errors, timeouts, interruption). 0.177.4 is admitted for chat but was not probed.
CODEX_EVIDENCE_VERSIONS = frozenset({"0.179.0"})

RESEARCH_SERVER = "learningos_research"
RESEARCH_TOOL = "material_span"
EVIDENCE_SCHEMA = "research-evidence-v1.schema.json"
#: The managed server refuses messages over 1 MiB, so a genuine reply text is shorter.
MAX_TOOL_TEXT_BYTES = 1024 * 1024
#: Items one turn may track; further items are declined, not verified.
MAX_TRACKED_ITEMS = 512
#: Page identities one turn may collect; further pages are declined, not verified.
MAX_PAGE_IDENTITIES = 2048
_MAX_ITEM_ID_CHARS = 128
_CONTRACTS = {True: "material-span-compact-v1", False: "material-span-v1"}
_READ = frozenset({"complete", "truncated", "range-truncated"})
_NOT_FULL = ("pages_partially_delivered", "pages_unreadable", "pages_undecoded")
_CORE_ROOT = Path(__file__).resolve().parents[3]

#: Every counter a snapshot can carry. Counts are the only record of declined items.
REASONS = frozenset({
    "started", "completed", "validated", "pages", "duplicate", "before_turn",
    "repeated_turn", "malformed_item", "other_tool", "unjoined", "conflicting_reuse",
    "item_limit", "page_limit", "not_completed", "result_shape", "oversized",
    "request_refused", "undecodable", "schema", "schema_unavailable", "not_completed_envelope",
    "contract_mismatch", "no_correspondence", "contradictory_delivery",
})

PageIdentity = tuple[str, int]


@dataclass(frozen=True)
class TurnEvidence:
    """What one turn's managed reads established, with sanitized counts only.

    ``reliable`` is False when the turn boundary was missing or repeated or the
    evidence schema is absent. A caller then verifies nothing, rather than
    marking citations as unverified on evidence it cannot trust.
    """

    pages: frozenset[PageIdentity]
    counts: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    reliable: bool = True


def _fingerprint(value: object) -> str | None:
    """A digest of one JSON value's canonical form, or None if it has none."""
    try:
        encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                             allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return None
    return hashlib.sha256(encoded).hexdigest()


def _page_list(span: Mapping[str, object], key: str) -> list[int] | None:
    values = span.get(key, [])
    if not isinstance(values, list) or any(type(page) is not int or page < 1 for page in values):
        return None
    return values


def _readable_chunks(excerpt: str, pages: list[int], delivered: list[int]) -> bool:
    """Check the ordered page headers and complete bodies emitted by slices._page_chunk.

    A clipped excerpt can end partway through a later, undelivered page. Ambiguous
    headers inside the source text cannot establish where a delivered page ends.
    """
    parts = re.split(r"^--- PDF p\.([0-9]+) ---\n", excerpt, flags=re.MULTILINE)
    headers = parts[1::2]
    if parts[0] or headers != [str(page) for page in pages[:len(headers)]]:
        return False
    bodies = dict(zip(headers, parts[2::2], strict=True))
    for page in delivered:
        body = bodies.get(str(page), "")
        if not body.endswith("\n") or not body.strip():
            return False
    return True


def delivered_pages(result: Mapping[str, object]) -> frozenset[PageIdentity] | None:
    """The full pages a corresponding result delivered, or None if it contradicts itself.

    Only ``pages_delivered`` counts. A page also listed as partial, unreadable or
    undecoded, a delivered page whose header is missing from the excerpt, an
    omitted or missing excerpt, or an extraction that read nothing makes the whole
    result contradictory. ``cached_text_fallback`` text is never counted.
    """
    spans = result.get("spans")
    if not isinstance(spans, list):
        return None
    found: set[PageIdentity] = set()
    for span in spans:
        if not isinstance(span, dict):
            return None
        delivered = _page_list(span, "pages_delivered")
        if delivered is None:
            return None
        if not delivered or span.get("format") != "pdf":
            continue
        digest = span.get("file_sha256")
        excerpt = span.get("excerpt")
        if (
            not isinstance(digest, str)
            or span.get("extraction") not in _READ
            or "excerpt_omitted" in span
            or not isinstance(excerpt, str)
            or len(set(delivered)) != len(delivered)
        ):
            return None
        for key in _NOT_FULL:
            others = _page_list(span, key)
            if others is None or set(others) & set(delivered):
                return None
        if span.get("excerpt_complete") is True and span.get("pages_partially_delivered"):
            return None
        pages = _page_list(span, "pages")
        if pages is None or not _readable_chunks(excerpt, pages, delivered):
            return None
        found.update((digest, page) for page in delivered)
    return frozenset(found)


class ManagedReadCollector:
    """Collect one Codex turn's verified page identities from its item events.

    ``observe`` accepts any event content and never raises for it: malformed,
    unpaired, failed or conflicting items are counted and declined.
    """

    def __init__(self, core_root: Path | None = None) -> None:
        self._core_root = _CORE_ROOT if core_root is None else core_root
        self._turn_started = False
        self._counts: Counter[str] = Counter()
        # Without its schema no item can validate; marking every citation unverified
        # would then be wrong, so the whole turn is unreliable instead.
        self._reliable = (self._core_root / "system" / "schema" / EVIDENCE_SCHEMA).is_file()
        if not self._reliable:
            self._counts["schema_unavailable"] += 1
        self._starts: dict[str, tuple[str, str]] = {}
        self._completions: dict[str, str] = {}
        self._pages: dict[str, frozenset[PageIdentity]] = {}
        self._page_count = 0
        self._poisoned: set[str] = set()

    def observe(self, kind: str, item: Mapping[str, object]) -> None:
        """Take one ``turn.started``, ``item.started`` or ``item.completed`` event."""
        if kind == "turn.started":
            if self._turn_started:
                self._reliable = False
                self._counts["repeated_turn"] += 1
            self._turn_started = True
            return
        if kind not in ("item.started", "item.completed"):
            return
        if not self._turn_started:
            self._counts["before_turn"] += 1
            return
        item_id = item.get("id")
        if not isinstance(item_id, str) or not 0 < len(item_id) <= _MAX_ITEM_ID_CHARS:
            self._counts["malformed_item"] += 1
            return
        # Retain rejected IDs too. A later event cannot make an ambiguous ID unique.
        if (item_id not in self._starts and item_id not in self._poisoned
                and len(self._starts) + len(self._poisoned) >= MAX_TRACKED_ITEMS):
            self._counts["item_limit" if kind == "item.started" else "unjoined"] += 1
            return
        if item.get("server") != RESEARCH_SERVER or item.get("tool") != RESEARCH_TOOL:
            self._poison(item_id, "other_tool")
            return
        if item_id in self._poisoned:
            self._counts["conflicting_reuse"] += 1
            return
        call = _fingerprint(item.get("arguments"))
        whole = _fingerprint(dict(item))
        if call is None or whole is None:
            self._poison(item_id, "malformed_item")
            return
        start = self._starts.get(item_id)
        if kind == "item.started":
            if start is None:
                self._starts[item_id] = (call, whole)
                self._counts["started"] += 1
            elif start == (call, whole):
                self._counts["duplicate"] += 1
            else:
                self._poison(item_id)
        elif start is None:
            self._poison(item_id, "unjoined")
        elif start[0] != call:
            self._poison(item_id)
        else:
            self._complete(item_id, whole, item)

    def _complete(self, item_id: str, whole: str, item: Mapping[str, object]) -> None:
        previous = self._completions.get(item_id)
        if previous == whole:
            self._counts["duplicate"] += 1
            return
        if previous is not None:
            self._poison(item_id)
            return
        self._completions[item_id] = whole
        self._counts["completed"] += 1
        pages, reason = self._verify(item)
        if reason is not None:
            self._counts[reason] += 1
            return
        self._counts["validated"] += 1
        if self._page_count + len(pages) > MAX_PAGE_IDENTITIES:
            self._counts["page_limit"] += 1
            return
        self._pages[item_id] = pages
        self._page_count += len(pages)

    def _poison(self, item_id: str, reason: str = "conflicting_reuse") -> None:
        """Conflicting reuse of an item id: drop whatever it established, for good."""
        self._starts.pop(item_id, None)
        self._poisoned.add(item_id)
        self._page_count -= len(self._pages.pop(item_id, frozenset()))
        self._counts[reason] += 1

    def _verify(self, item: Mapping[str, object]) -> tuple[frozenset[PageIdentity], str | None]:
        none: frozenset[PageIdentity] = frozenset()
        if item.get("status") != "completed" or item.get("error") is not None:
            return none, "not_completed"
        result = item.get("result")
        if (
            not isinstance(result, dict)
            or set(result) != {"content", "structured_content"}
            or result["structured_content"] is not None
        ):
            return none, "result_shape"
        content = result["content"]
        if (
            not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or set(content[0]) != {"type", "text"}
            or content[0]["type"] != "text"
            or not isinstance(content[0]["text"], str)
        ):
            return none, "result_shape"
        try:
            raw = content[0]["text"].encode("utf-8")
        except UnicodeEncodeError:
            return none, "undecodable"
        if len(raw) > MAX_TOOL_TEXT_BYTES:
            return none, "oversized"
        try:
            request = parse_material_span_request(item.get("arguments"))
        except RequestRefused:
            return none, "request_refused"
        try:
            envelope = loads_strict(raw)
        except StrictJSONError:
            return none, "undecodable"
        try:
            validate_contract(self._core_root, EVIDENCE_SCHEMA, envelope)
        except (ContractValidationError, RecursionError):
            return none, "schema"
        if (
            not isinstance(envelope, dict)
            or envelope.get("format") != "evidence-v1"
            or envelope.get("state") != "completed"
            or not isinstance(envelope.get("result"), dict)
        ):
            return none, "not_completed_envelope"
        inner = envelope["result"]
        if inner.get("contract") != _CONTRACTS[request.compact]:
            return none, "contract_mismatch"
        try:
            corresponds = result_corresponds(inner, request)
        except (TypeError, ValueError):
            corresponds = False
        if not corresponds:
            return none, "no_correspondence"
        pages = delivered_pages(inner)
        if pages is None:
            return none, "contradictory_delivery"
        return pages, None

    def snapshot(self) -> TurnEvidence:
        """The turn's identities and counts; unreliable without exactly one turn start."""
        pages: set[PageIdentity] = set()
        for found in self._pages.values():
            pages.update(found)
        counts = dict(self._counts)
        if pages:
            counts["pages"] = len(pages)
        return TurnEvidence(
            pages=frozenset(pages),
            counts=MappingProxyType(dict(sorted(counts.items()))),
            reliable=self._reliable and self._turn_started,
        )
