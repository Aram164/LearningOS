"""Bounded per-broker evidence references for explicitly context-aware clients.

Only exact JSON fragments from a complete, untruncated response are eligible.
A reference contains an executable read-only broker request for the original
fragment. It cannot run commands or read from disk. Source names remain local
to each response, including in nested leads and citations.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from pathlib import Path

from learning_os.store.strict_json import loads_strict

_MAX_ENTRIES = 256
_MAX_BYTES = 2 * 1024 * 1024

class DetailLevel(IntEnum):
    """Monotonic evidence detail lattice: lower NEVER suppresses higher."""

    DISCOVERY_META = 1
    SNIPPET_COMPACT = 2
    SECTION = 3
    EVIDENCE = 4
    FULL = 5


class DeliveryState(StrEnum):
    """Observed delivery state of an evidence key in the current session."""

    NEVER_DELIVERED = "never_delivered"
    DELIVERED_CURRENT = "delivered_current"
    DELIVERED_CHANGED = "delivered_changed"
    DELIVERED_LOWER_DETAIL = "delivered_lower_detail"
    EXPIRED_REANCHOR = "expired_reanchor"


@dataclass(frozen=True)
class DedupOutcome:
    """Result of applying the two-phase session ledger to one tool response."""

    call_id: str
    payload: object
    displayed_text: str
    was_truncated: bool
    deduped_items: int
    changed_redeliveries: int
    staged_count: int
    committed_count: int
    dropped_by_truncation: int

def _compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _digest(encoded: str) -> str:
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class LedgerEntry:
    key: tuple[str, ...]
    digest: str
    detail: DetailLevel
    call_id: str
    turn: int
    encoded: str
    size: int
    source_slot: str | None


class SessionEvidenceLedger:
    """Store no raw transcripts, only bounded, individually replayable fragments."""

    def __init__(self, *, session_id: str, data_root: Path, reanchor_turns: int = 10) -> None:
        if not session_id.strip() or reanchor_turns < 1:
            raise ValueError("Expected a session and a positive reanchor interval")
        self.session_id = session_id
        self.data_root = data_root.resolve()
        self.reanchor_turns = reanchor_turns
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, ...], LedgerEntry] = {}
        self._turn = 0
        self._compaction_count = 0
        self._bytes = 0

    @property
    def partition_key(self) -> tuple[str, Path]:
        return self.session_id, self.data_root

    @property
    def turn(self) -> int:
        with self._lock:
            return self._turn

    @property
    def compaction_count(self) -> int:
        with self._lock:
            return self._compaction_count

    def entry_count(self) -> int:
        with self._lock:
            return len(self._entries)

    def _clear_locked(self) -> int:
        n = len(self._entries)
        self._entries.clear()
        self._bytes = 0
        return n

    def clear(self) -> int:
        with self._lock:
            return self._clear_locked()

    def on_compaction(self) -> int:
        with self._lock:
            self._compaction_count += 1
            return self._clear_locked()

    def inspect_state(self, key: tuple[str, ...], digest: str, requested_detail: DetailLevel) -> DeliveryState:
        with self._lock:
            old = self._entries.get(key)
            if old is None:
                return DeliveryState.NEVER_DELIVERED
            if old.digest != digest:
                return DeliveryState.DELIVERED_CHANGED
            if self._turn + 1 - old.turn > self.reanchor_turns:
                return DeliveryState.EXPIRED_REANCHOR
            if old.detail < requested_detail:
                return DeliveryState.DELIVERED_LOWER_DETAIL
            return DeliveryState.DELIVERED_CURRENT

    def reopen(self, call_id: str, sha256: str) -> str | None:
        """Return historical JSON, never a new read of a possibly mutated record."""
        with self._lock:
            for entry in self._entries.values():
                if entry.call_id == call_id and _digest(entry.encoded) == sha256:
                    return entry.encoded
        return None

    def apply_to_json_text(
        self, *, call_id: str, command: str, raw_json_text: str,
        max_chars: int | None = None, bypass_dedup: bool = False,
    ) -> DedupOutcome | None:
        try:
            payload = loads_strict(raw_json_text)
        except (ValueError, RecursionError):
            return None
        if not isinstance(payload, dict):
            return None
        return self.apply_to_response(call_id=call_id, command=command, payload=payload,
                                      max_chars=max_chars, bypass_dedup=bypass_dedup)

    def apply_to_response(
        self, *, call_id: str, command: str, payload: object,
        max_chars: int | None = None, bypass_dedup: bool = False,
    ) -> DedupOutcome:
        with self._lock:
            self._turn += 1
            for key, entry in list(self._entries.items()):
                if self._turn - entry.turn > self.reanchor_turns:
                    self._bytes -= self._entries.pop(key).size
            working = copy.deepcopy(payload)
            batch = _Delivery(self._entries, call_id, self._turn, bypass_dedup)
            if isinstance(working, dict):
                batch.transform(working)
            encoded = _compact(working)
            staged = len(batch.staged)
            # If the document is incomplete, no detail or source metadata in it
            # is certified. Never replace a complete original with a longer reply.
            original = _compact(payload)
            if (max_chars is not None and len(encoded) > max_chars) or (
                batch.references and len(encoded.encode()) >= len(original.encode())
            ):
                working, encoded = payload, original
                batch.references = batch.changed = 0
                batch.staged.clear()
            cut = max_chars is not None and len(encoded) > max_chars
            # Never evict a referenced target while constructing its reply, or
            # create a chain of references through another shortened reply.
            committed = 0
            if not cut and not batch.references:
                for item in batch.staged:
                    if item.size > _MAX_BYTES:
                        continue
                    previous = self._entries.pop(item.key, None)
                    if previous:
                        self._bytes -= previous.size
                    while len(self._entries) >= _MAX_ENTRIES or self._bytes + item.size > _MAX_BYTES:
                        self._bytes -= self._entries.pop(next(iter(self._entries))).size
                    self._entries[item.key] = item
                    self._bytes += item.size
                    committed += 1
            return DedupOutcome(call_id, working, encoded[:max_chars], cut, batch.references,
                                batch.changed, staged, committed, staged if cut else 0)


class _Delivery:
    def __init__(self, entries: dict[tuple[str, ...], LedgerEntry], call_id: str,
                 turn: int, bypass: bool) -> None:
        self.entries = entries
        self.call_id = call_id
        self.turn = turn
        self.bypass = bypass
        self.staged: list[LedgerEntry] = []
        self.references = 0
        self.changed = 0

    def offer(
        self, key: tuple[str, ...], value: object, digest: str = "",
        detail: DetailLevel = DetailLevel.FULL, source_slot: str | None = None,
    ) -> dict[str, object] | None:
        encoded = _compact(value)
        pin = _digest(encoded)
        old = self.entries.get(key)
        digest = digest or pin
        if old and not self.bypass and old.digest == digest and old.detail == detail and old.encoded == encoded:
            ref: dict[str, object] = {
                "ref": "previously_delivered", "seen_in": old.call_id,
                "reopen": {"tool": "reopen", "call_id": old.call_id, "sha256": pin},
            }
            if old.source_slot:
                # The current dictionary key stays local. Name the original
                # slot explicitly when the next search ranks sources differently.
                del ref["ref"]
                ref["src"] = old.source_slot
            if digest != pin:
                ref["digest"] = digest
            if len(_compact(ref).encode()) < len(encoded.encode()):
                self.references += 1
                return ref
        size = len(encoded.encode()) + sum(len(k.encode()) for k in key) + len(digest.encode())
        size += len((source_slot or "").encode())
        self.staged.append(LedgerEntry(key, digest, detail, self.call_id, self.turn, encoded, size, source_slot))
        return None

    def transform(self, data: dict[str, object]) -> None:
        contract = str(data.get("contract", ""))
        sources = data.get("sources")
        if isinstance(sources, dict):
            for handle, src in sources.items():
                if not isinstance(src, dict):
                    continue
                sha = src.get("sha256") or src.get("file_sha256")
                path = src.get("material")
                if isinstance(path, str) and path and isinstance(sha, str) and sha:
                    # No global renumbering. References identify the exact same
                    # material, digest and complete metadata.
                    ref = self.offer(("source", path, sha), src, source_slot=str(handle))
                    if ref:
                        sources[handle] = ref

        def card(row: dict[str, object], discovery: bool = False) -> None:
            cid, ver = row.get("card"), row.get("version", row.get("v"))
            if not isinstance(cid, str) or not isinstance(ver, int):
                return
            level = DetailLevel.DISCOVERY_META if discovery or not row.get("paraphrase") else (
                DetailLevel.EVIDENCE if "evidence" in contract else DetailLevel.FULL
            )
            key = ("card", cid, str(ver))
            ref = self.offer(key, row, str(row.get("record_sha256") or ""), level)
            if ref:
                row.clear()
                row.update(ref)

        results = data.get("results")
        if contract.startswith("material-cards-") and isinstance(results, list):
            for record in results:
                if isinstance(record, dict) and isinstance(record.get("card"), dict):
                    card(record["card"])
        single = data.get("card")
        if contract.startswith("material-card-") and isinstance(single, dict):
            card(single)
        cards = data.get("cards")
        if contract.startswith("material-memory-explore-") and isinstance(cards, list):
            for item in cards:
                if isinstance(item, dict):
                    card(item, True)
        hits = data.get("hits")
        if contract.startswith("material-search-") and isinstance(hits, list):
            for hit in hits:
                if not isinstance(hit, dict):
                    continue
                attached = hit.get("cards")
                if isinstance(attached, list):
                    for item in attached:
                        if isinstance(item, dict):
                            card(item, True)
                src = sources.get(hit.get("src")) if isinstance(sources, dict) else hit
                if not isinstance(src, dict) or not src.get("material") or not src.get("sha256"):
                    continue
                snippet = hit.get("snippet")
                if isinstance(snippet, str) and hit.get("page") is not None:
                    key: tuple[str, ...] = ("pdf_hit", str(src["material"]), str(src["sha256"]), str(hit["page"]))
                    ref = self.offer(key, snippet, detail=DetailLevel.SNIPPET_COMPACT)
                    if ref:
                        hit["snippet"] = ref

        if contract.startswith("unit-dossier"):
            module = str(data.get("module_id") or data.get("unit_id"))
            for name in ("module_sources", "knowledge_map", "claims", "source_map"):
                if name in data:
                    ref = self.offer(("dossier", module, name), data[name])
                    if ref:
                        data[name] = ref
            content = data.get("content")
            if isinstance(content, str):
                pieces = []
                for title, block in _split_markdown_h2(content):
                    ref = self.offer(("dossier_section", module, title), block)
                    if ref:
                        pieces.append(f"## {title}\n[previously_delivered in {ref['seen_in']}; "
                                      f"reopen: {_compact(ref['reopen'])}]\n")
                    else:
                        pieces.append(block)
                data["content"] = "".join(pieces)

        nid = data.get("note_id")
        if not isinstance(nid, str) or contract not in ("note-content", "note-toc-v1", "note-section-read-v1"):
            return
        sha = str(data.get("content_sha256") or "")
        if isinstance(data.get("toc"), list):
            ref = self.offer(("note_toc", nid, contract), data["toc"], sha, DetailLevel.DISCOVERY_META)
            if ref:
                del data["toc"]
                data["toc_ref"] = ref
        body = data.get("content")
        if isinstance(body, str):
            offset = str(data.get("offset", 0))
            if offset == "0" and data.get("next_offset") is None and not data.get("frontmatter_omitted"):
                key = ("note", nid)
            else:
                key = ("note_window", nid, offset, str(len(body)), str(bool(data.get("frontmatter_omitted"))))
            old = self.entries.get(key)
            ref = self.offer(key, body, sha)
            if ref:
                data["content"] = ref
            elif old and sha and old.digest != sha:
                data["changed_since"] = old.call_id
                self.changed += 1
        sections = data.get("sections")
        if isinstance(sections, list):
            for i, sec in enumerate(sections):
                if isinstance(sec, dict) and isinstance(sec.get("index"), int):
                    ref = self.offer(("note_section", nid, str(sec["index"]), sha), sec,
                                     str(sec.get("section_sha256") or ""), DetailLevel.SECTION)
                    if ref:
                        sections[i] = ref



def _split_markdown_h2(text: str) -> list[tuple[str, str]]:
    """Split rendered Markdown (e.g. a dossier) into (h2_title, verbatim_block) pairs."""
    lines = text.splitlines(keepends=True)
    sections: list[tuple[str, str]] = []
    cur_title = "(header)"
    cur_buf: list[str] = []
    for line in lines:
        if line.startswith("## "):
            if cur_buf:
                sections.append((cur_title, "".join(cur_buf)))
            cur_title = line[3:].strip()
            cur_buf = [line]
        else:
            cur_buf.append(line)
    if cur_buf:
        sections.append((cur_title, "".join(cur_buf)))
    return sections
