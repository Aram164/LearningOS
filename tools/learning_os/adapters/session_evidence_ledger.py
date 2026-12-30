"""In-memory session-scoped evidence delivery ledger (Phase 4).

Eliminates redundant cross-call transmission of already-delivered evidence
structures (module source maps, repeated dossiers, repeated source dictionary
entries, duplicate reading cards, repeated search snippets, repeated note
bodies and inline note TOCs) while strictly preserving correctness, provenance,
session isolation, and recoverability.

Formal invariants enforced on every call:
1. Partitioning & ephemerality: bound to one ``(session_id, resolved_data_root)``
   tuple, stored strictly in RAM, cleared on ``close()``, never persisted.
2. Monotonic ``DetailLevel`` lattice:
   ``DISCOVERY_META (1) < SNIPPET_COMPACT (2) < SECTION (3) < FULL (4)``.
   A lower-detail delivery NEVER suppresses a higher-detail request (e.g. a
   hit-embedded or ``--explore memory`` card at ``DISCOVERY_META`` never
   suppresses a subsequent ``material-card``/``material-cards`` ``FULL`` read).
3. Two-phase commit AFTER final display serialization & truncation:
   entries are staged before display truncation and committed ONLY if their
   required serialized survival markers appear inside the final bounded text
   actually delivered to the model.  Truncated items are never marked delivered.
4. Version/digest binding & mutation detection:
   every reference carries exact ``seen_in``, full content ``digest``
   (``sha256:...``), and an explicit ``reopen`` CLI command.  If a previously
   delivered object's digest changes, it is redelivered in full with a
   ``changed_since`` notice (``DELIVERED_CHANGED``).
5. Context-retention safeguards:
   entries older than ``reanchor_turns`` (default 10) expire automatically and
   are re-delivered in full; ``on_compaction()`` invalidates all active entries;
   per-call ``bypass_dedup=True`` forces full redelivery and refreshes state.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import cast


class DetailLevel(IntEnum):
    """Monotonic evidence detail lattice: lower NEVER suppresses higher."""

    DISCOVERY_META = 1
    SNIPPET_COMPACT = 2
    SECTION = 3
    FULL = 4


class DeliveryState(StrEnum):
    """Observed delivery state of an evidence key in the current session."""

    NEVER_DELIVERED = "never_delivered"
    DELIVERED_CURRENT = "delivered_current"
    DELIVERED_CHANGED = "delivered_changed"
    DELIVERED_LOWER_DETAIL = "delivered_lower_detail"
    EXPIRED_REANCHOR = "expired_reanchor"


@dataclass(frozen=True)
class LedgerEntry:
    """One committed evidence delivery record in the active session."""

    key: tuple[str, ...]
    digest: str
    detail: DetailLevel
    first_call_id: str
    last_call_id: str
    last_delivered_turn: int
    handle: str | None = None


@dataclass(frozen=True)
class _StagedEntry:
    """Candidate delivery record staged in phase 1, awaiting phase-2 survival check."""

    key: tuple[str, ...]
    digest: str
    detail: DetailLevel
    call_id: str
    turn: int
    markers: tuple[str, ...]
    handle: str | None = None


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


def _sha256_json(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _norm_sha(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    clean = raw.strip()
    return clean if clean.startswith("sha256:") else f"sha256:{clean}"


def _json_compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _encoded_needle(text: str) -> str:
    """JSON-escaped substring (without outer quotes) for exact survival checking."""
    return json.dumps(text, ensure_ascii=False)[1:-1]


class SessionEvidenceLedger:
    """Thread-safe, strictly in-memory session-scoped evidence delivery ledger."""

    def __init__(
        self,
        *,
        session_id: str,
        data_root: Path,
        reanchor_turns: int = 10,
    ) -> None:
        if not session_id.strip():
            raise ValueError("session_id must be nonempty")
        if reanchor_turns < 1:
            raise ValueError(f"reanchor_turns must be >= 1, got {reanchor_turns}")
        self.session_id = session_id
        self.data_root = Path(os.path.realpath(Path(data_root).resolve()))
        self.reanchor_turns = int(reanchor_turns)
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, ...], LedgerEntry] = {}
        self._source_handles: dict[str, str] = {}  # sha256 -> "S1", "S2", ...
        self._turn = 0
        self._compaction_count = 0

    @property
    def partition_key(self) -> tuple[str, Path]:
        return (self.session_id, self.data_root)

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

    def clear(self) -> int:
        """Destroy all in-memory session state (called on broker close)."""
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            self._source_handles.clear()
            return count

    def on_compaction(self) -> int:
        """Invalidate all delivered references after client context compaction."""
        with self._lock:
            count = len(self._entries)
            self._entries.clear()
            self._source_handles.clear()
            self._compaction_count += 1
            return count

    def _classify_locked(
        self,
        key: tuple[str, ...],
        digest: str,
        requested_detail: DetailLevel,
        current_turn: int,
    ) -> tuple[DeliveryState, LedgerEntry | None]:
        existing = self._entries.get(key)
        if existing is None:
            return DeliveryState.NEVER_DELIVERED, None
        if digest and existing.digest and existing.digest != digest:
            return DeliveryState.DELIVERED_CHANGED, existing
        if (current_turn - existing.last_delivered_turn) > self.reanchor_turns:
            return DeliveryState.EXPIRED_REANCHOR, existing
        if existing.detail < requested_detail:
            return DeliveryState.DELIVERED_LOWER_DETAIL, existing
        return DeliveryState.DELIVERED_CURRENT, existing

    def inspect_state(
        self,
        key: tuple[str, ...],
        digest: str,
        requested_detail: DetailLevel,
    ) -> DeliveryState:
        """Inspect delivery state for testing/diagnostics without mutating state."""
        with self._lock:
            state, _entry = self._classify_locked(key, digest, requested_detail, self._turn + 1)
            return state

    def apply_to_json_text(
        self,
        *,
        call_id: str,
        command: str,
        raw_json_text: str,
        max_chars: int | None = None,
        bypass_dedup: bool = False,
    ) -> DedupOutcome | None:
        """Parse JSON text, apply two-phase ledger dedup, or return ``None`` if non-JSON."""
        stripped = raw_json_text.strip()
        if not stripped.startswith("{"):
            return None
        try:
            parsed: object = json.loads(stripped)
        except ValueError:
            return None
        if not isinstance(parsed, dict):
            return None
        return self.apply_to_response(
            call_id=call_id,
            command=command,
            payload=parsed,
            max_chars=max_chars,
            bypass_dedup=bypass_dedup,
        )

    def apply_to_response(
        self,
        *,
        call_id: str,
        command: str,
        payload: object,
        max_chars: int | None = None,
        bypass_dedup: bool = False,
    ) -> DedupOutcome:
        """Apply phase-1 transform, serialize + bound to ``max_chars``, then phase-2 commit."""
        with self._lock:
            self._turn += 1
            current_turn = self._turn
            staged: list[_StagedEntry] = []
            counters = {"deduped": 0, "changed": 0}
            working = copy.deepcopy(payload)
            if isinstance(working, dict):
                self._transform_mapping_locked(
                    working=working,
                    call_id=call_id,
                    command=command,
                    current_turn=current_turn,
                    bypass_dedup=bypass_dedup,
                    staged=staged,
                    counters=counters,
                )

            serialized = _json_compact(working)
            was_truncated = False
            if max_chars is not None and len(serialized) > max_chars:
                displayed = serialized[:max_chars]
                was_truncated = True
            else:
                displayed = serialized

            committed = 0
            dropped = 0
            for cand in staged:
                if was_truncated and not all(marker in displayed for marker in cand.markers):
                    dropped += 1
                    continue
                self._commit_staged_locked(cand)
                committed += 1

            return DedupOutcome(
                call_id=call_id,
                payload=working,
                displayed_text=displayed,
                was_truncated=was_truncated,
                deduped_items=counters["deduped"],
                changed_redeliveries=counters["changed"],
                staged_count=len(staged),
                committed_count=committed,
                dropped_by_truncation=dropped,
            )

    def _commit_staged_locked(self, cand: _StagedEntry) -> None:
        prev = self._entries.get(cand.key)
        if prev is not None and prev.digest == cand.digest:
            # Preserve monotonic highest detail and earliest delivery call for unchanged digest.
            merged_detail = max(prev.detail, cand.detail)
            first_cid = prev.first_call_id if prev.detail >= cand.detail else cand.call_id
            handle = prev.handle or cand.handle
        else:
            merged_detail = cand.detail
            first_cid = cand.call_id
            handle = cand.handle
        self._entries[cand.key] = LedgerEntry(
            key=cand.key,
            digest=cand.digest,
            detail=merged_detail,
            first_call_id=first_cid,
            last_call_id=cand.call_id,
            last_delivered_turn=cand.turn,
            handle=handle,
        )
        if cand.key[0] == "source" and handle is not None:
            self._source_handles[cand.key[1]] = handle

    def _stable_source_handle_locked(self, sha: str, local_fallback: str) -> str:
        existing = self._source_handles.get(sha)
        if existing is not None:
            return existing
        # Reserve the next deterministic session handle without mutating until commit.
        used = set(self._source_handles.values())
        idx = 1
        while f"S{idx}" in used:
            idx += 1
        return f"S{idx}" if sha else local_fallback

    def _transform_mapping_locked(
        self,
        *,
        working: dict[str, object],
        call_id: str,
        command: str,
        current_turn: int,
        bypass_dedup: bool,
        staged: list[_StagedEntry],
        counters: dict[str, int],
    ) -> None:
        contract = str(working.get("contract") or "")

        # 1. Shared `sources` dictionary across agent projections (search, memory, cards)
        if isinstance(working.get("sources"), dict):
            self._dedup_sources_dict_locked(
                working=working,
                call_id=call_id,
                command=command,
                current_turn=current_turn,
                bypass_dedup=bypass_dedup,
                staged=staged,
                counters=counters,
            )

        # 2. Dossiers (`unit-dossier` or `unit-dossier-agent-v1`)
        if contract.startswith("unit-dossier") and isinstance(working.get("unit_id"), str):
            self._dedup_dossier_locked(
                working=working,
                call_id=call_id,
                current_turn=current_turn,
                bypass_dedup=bypass_dedup,
                staged=staged,
                counters=counters,
            )
            return

        # 3. Reading cards (`material-cards-*`, `material-card-*`) -> DetailLevel.FULL
        if contract.startswith("material-cards-") and isinstance(working.get("results"), list):
            self._dedup_cards_batch_locked(
                working=working,
                call_id=call_id,
                current_turn=current_turn,
                bypass_dedup=bypass_dedup,
                staged=staged,
                counters=counters,
            )
            return
        if contract.startswith("material-card-") and isinstance(working.get("card"), dict):
            self._dedup_single_card_locked(
                working=working,
                call_id=call_id,
                current_turn=current_turn,
                bypass_dedup=bypass_dedup,
                staged=staged,
                counters=counters,
            )
            return

        # 4. Memory explore (`material-memory-explore-*`) -> DetailLevel.DISCOVERY_META
        if contract.startswith("material-memory-explore-") and isinstance(working.get("cards"), list):
            self._dedup_memory_explore_locked(
                working=working,
                call_id=call_id,
                current_turn=current_turn,
                bypass_dedup=bypass_dedup,
                staged=staged,
                counters=counters,
            )
            return

        # 5. Material search (`material-search-*`) -> hits at SNIPPET_COMPACT, attached cards at DISCOVERY_META
        if contract.startswith("material-search-") and isinstance(working.get("hits"), list):
            self._dedup_material_search_locked(
                working=working,
                call_id=call_id,
                current_turn=current_turn,
                bypass_dedup=bypass_dedup,
                staged=staged,
                counters=counters,
            )
            return

        # 6. Note reads (`note-content`, `note-section-read-v1`, `note-toc-v1`)
        if isinstance(working.get("note_id"), str) and (
            contract in ("note-content", "note-section-read-v1", "note-toc-v1")
        ):
            self._dedup_note_read_locked(
                working=working,
                contract=contract,
                call_id=call_id,
                current_turn=current_turn,
                bypass_dedup=bypass_dedup,
                staged=staged,
                counters=counters,
            )

    def _dedup_sources_dict_locked(
        self,
        *,
        working: dict[str, object],
        call_id: str,
        command: str,
        current_turn: int,
        bypass_dedup: bool,
        staged: list[_StagedEntry],
        counters: dict[str, int],
    ) -> None:
        raw_sources = cast("dict[str, object]", working["sources"])
        new_sources: dict[str, object] = {}
        local_to_session: dict[str, str] = {}
        provisional_used = set(self._source_handles.values())

        for local_key, raw_entry in raw_sources.items():
            if not isinstance(raw_entry, dict):
                new_sources[local_key] = raw_entry
                continue
            sha = _norm_sha(raw_entry.get("sha256") or raw_entry.get("file_sha256"))
            mat = str(raw_entry.get("material") or "")
            if not sha:
                new_sources[local_key] = raw_entry
                continue
            existing_handle = self._source_handles.get(sha)
            if existing_handle is not None:
                handle = existing_handle
            else:
                idx = 1
                while f"S{idx}" in provisional_used:
                    idx += 1
                handle = f"S{idx}"
                provisional_used.add(handle)
            local_to_session[local_key] = handle

            key = ("source", sha)
            # Digest on immutable (material, sha256) identity so different command shapes
            # (material-search title/source_ids vs material-cards source_status) share handles
            # cleanly without false `changed_since` triggers.
            entry_digest = _sha256_json({"material": mat, "sha256": sha})
            state, prev = self._classify_locked(key, entry_digest, DetailLevel.FULL, current_turn)
            if not bypass_dedup and state == DeliveryState.DELIVERED_CURRENT and prev is not None:
                ref_obj: dict[str, object] = {
                    "seen_in": prev.first_call_id,
                    "sha256": sha,
                    "reopen": f"{command} --no-dedup",
                }
                src_status = raw_entry.get("source_status")
                if isinstance(src_status, str) and src_status not in ("", "ok", "current"):
                    ref_obj["source_status"] = src_status
                if len(_json_compact(ref_obj)) < len(_json_compact(raw_entry)):
                    new_sources[handle] = ref_obj
                    counters["deduped"] += 1
                    continue
            if state == DeliveryState.DELIVERED_CHANGED and prev is not None:
                raw_entry = {**raw_entry, "changed_since": prev.first_call_id}
                counters["changed"] += 1
            new_sources[handle] = raw_entry
            markers = tuple(m for m in (_encoded_needle(sha), _encoded_needle(mat)) if m)
            staged.append(_StagedEntry(
                key=key,
                digest=entry_digest,
                detail=DetailLevel.FULL,
                call_id=call_id,
                turn=current_turn,
                markers=markers,
                handle=handle,
            ))

        working["sources"] = new_sources
        # Remap local `src` pointers on hits/cards/results to stable session handles
        for list_key in ("hits", "cards", "results"):
            rows = working.get(list_key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                target = row.get("card") if isinstance(row.get("card"), dict) else row
                if isinstance(target, dict):
                    src_val = target.get("src")
                    if isinstance(src_val, str):
                        mapped = local_to_session.get(src_val)
                        if mapped is not None:
                            target["src"] = mapped
        if isinstance(working.get("card"), dict):
            card_obj = cast("dict[str, object]", working["card"])
            card_src = card_obj.get("src")
            if isinstance(card_src, str):
                mapped = local_to_session.get(card_src)
                if mapped is not None:
                    card_obj["src"] = mapped

    def _dedup_dossier_locked(
        self,
        *,
        working: dict[str, object],
        call_id: str,
        current_turn: int,
        bypass_dedup: bool,
        staged: list[_StagedEntry],
        counters: dict[str, int],
    ) -> None:
        uid = str(working.get("unit_id") or "")
        mod = str(working.get("module_id") or uid)
        raw_hashes = working.get("hashes")
        hashes: Mapping[str, object] = (
            cast("Mapping[str, object]", raw_hashes)
            if isinstance(raw_hashes, Mapping) else {}
        )

        # Deduplicate module-shared sections across sibling units in the same module
        # (e.g. `dossier unit-amls-l03` followed by `dossier unit-amls-l04`).
        # 1. Full `unit-dossier`: `content` string carries the entire rendered Markdown dossier,
        #    where module-level blocks (source map, shared preamble) repeat verbatim line-for-line.
        raw_content = working.get("content")
        if isinstance(raw_content, str):
            content_str = raw_content
            sm_hash = _norm_sha(hashes.get("source-map"))
            key_full = ("dossier_content", mod)
            content_lines = content_str.splitlines()
            # Split by top-level `## ` sections so unit-specific sections stay verbatim
            # while identical module-shared sections (e.g., source map / module routes) dedup!
            sections = _split_markdown_h2(content_str)
            if len(sections) >= 2:
                rebuilt_parts: list[str] = []
                for sec_title, sec_body in sections:
                    sec_sha = _sha256_text(sec_body)
                    sec_key = ("dossier_section", mod, sec_title)
                    state, prev = self._classify_locked(
                        sec_key, sec_sha, DetailLevel.FULL, current_turn,
                    )
                    if (
                        not bypass_dedup
                        and state == DeliveryState.DELIVERED_CURRENT
                        and prev is not None
                        and len(sec_body) > 180
                    ):
                        rebuilt_parts.append(
                            f"## {sec_title}\n[previously_delivered in {prev.first_call_id}; "
                            f"digest={sec_sha}; reopen: dossier {uid} --no-dedup]\n"
                        )
                        counters["deduped"] += 1
                    else:
                        if state == DeliveryState.DELIVERED_CHANGED and prev is not None:
                            counters["changed"] += 1
                        rebuilt_parts.append(sec_body)
                        marker_body = sec_body.strip()
                        sample = _encoded_needle(marker_body[:60]) if marker_body else ""
                        staged.append(_StagedEntry(
                            key=sec_key,
                            digest=sec_sha,
                            detail=DetailLevel.FULL,
                            call_id=call_id,
                            turn=current_turn,
                            markers=(sample,) if sample else (),
                        ))
                working["content"] = "".join(rebuilt_parts)
            elif sm_hash and content_lines:
                full_sha = _sha256_text(content_str)
                state, prev = self._classify_locked(key_full, full_sha, DetailLevel.FULL, current_turn)
                if not bypass_dedup and state == DeliveryState.DELIVERED_CURRENT and prev is not None:
                    working["content"] = {
                        "ref": "previously_delivered",
                        "seen_in": prev.first_call_id,
                        "digest": full_sha,
                        "reopen": f"dossier {uid} --no-dedup",
                    }
                    counters["deduped"] += 1
                else:
                    staged.append(_StagedEntry(
                        key=key_full,
                        digest=full_sha,
                        detail=DetailLevel.FULL,
                        call_id=call_id,
                        turn=current_turn,
                        markers=(_encoded_needle(content_str[:60]),),
                    ))

        # 2. Structured fields on both `unit-dossier` and `unit-dossier-agent-v1`:
        #    `evidence_files`, `module_sources`, `source_map`, `knowledge_map`, `claims`.
        for field, reopen_flags in (
            ("evidence_files", "--include-evidence"),
            ("source_map", "--include-source-map"),
            ("module_sources", "--include-source-map"),
            ("knowledge_map", "--no-dedup"),
            ("claims", "--no-dedup"),
        ):
            val = working.get(field)
            if val is None or val == [] or val == {}:
                continue
            serialized_val = _json_compact(val)
            if len(serialized_val) < 160:
                continue
            field_sha = _sha256_json(val)
            field_key = ("dossier_field", mod, field)
            state, prev = self._classify_locked(field_key, field_sha, DetailLevel.FULL, current_turn)
            if not bypass_dedup and state == DeliveryState.DELIVERED_CURRENT and prev is not None:
                working[field] = {
                    "ref": "previously_delivered",
                    "seen_in": prev.first_call_id,
                    "digest": field_sha,
                    "reopen": f"dossier {uid} {reopen_flags}",
                }
                counters["deduped"] += 1
            else:
                if state == DeliveryState.DELIVERED_CHANGED and prev is not None:
                    counters["changed"] += 1
                    working[f"{field}_changed_since"] = prev.first_call_id
                staged.append(_StagedEntry(
                    key=field_key,
                    digest=field_sha,
                    detail=DetailLevel.FULL,
                    call_id=call_id,
                    turn=current_turn,
                    markers=(serialized_val[:60],),
                ))

    def _dedup_card_dict_locked(
        self,
        *,
        card_obj: dict[str, object],
        detail: DetailLevel,
        call_id: str,
        current_turn: int,
        bypass_dedup: bool,
        staged: list[_StagedEntry],
        counters: dict[str, int],
    ) -> dict[str, object]:
        cid = str(card_obj.get("card") or "")
        if not cid:
            return card_obj
        ver_raw = card_obj.get("version") if "version" in card_obj else card_obj.get("v")
        ver = str(ver_raw) if ver_raw is not None else "1"
        digest = _norm_sha(card_obj.get("record_sha256")) or _sha256_json(card_obj)
        key = ("card", cid, ver)
        state, prev = self._classify_locked(key, digest, detail, current_turn)
        if not bypass_dedup and state == DeliveryState.DELIVERED_CURRENT and prev is not None:
            ref_card: dict[str, object] = {
                "card": cid,
                "version": int(ver) if ver.isdigit() else ver,
                "ref": "previously_delivered",
                "seen_in": prev.first_call_id,
                "digest": digest,
                "reopen": f"material-card {cid} --projection evidence",
            }
            if len(_json_compact(ref_card)) < len(_json_compact(card_obj)):
                counters["deduped"] += 1
                return ref_card
        if state == DeliveryState.DELIVERED_CHANGED and prev is not None:
            card_obj = {**card_obj, "changed_since": prev.first_call_id}
            counters["changed"] += 1
        para = str(card_obj.get("paraphrase") or "")
        markers: list[str] = [_encoded_needle(cid)]
        if detail == DetailLevel.FULL and para:
            markers.append(_encoded_needle(para[:40]))
        staged.append(_StagedEntry(
            key=key,
            digest=digest,
            detail=detail,
            call_id=call_id,
            turn=current_turn,
            markers=tuple(m for m in markers if m),
        ))
        return card_obj

    def _dedup_cards_batch_locked(
        self,
        *,
        working: dict[str, object],
        call_id: str,
        current_turn: int,
        bypass_dedup: bool,
        staged: list[_StagedEntry],
        counters: dict[str, int],
    ) -> None:
        results = cast("list[object]", working["results"])
        for row in results:
            if not isinstance(row, dict) or not isinstance(row.get("card"), dict):
                continue
            card_dict = cast("dict[str, object]", row["card"])
            # Compact card projection omits paraphrase -> DISCOVERY_META; full/evidence -> FULL
            detail = DetailLevel.FULL if isinstance(card_dict.get("paraphrase"), str) and card_dict["paraphrase"] else DetailLevel.DISCOVERY_META
            row["card"] = self._dedup_card_dict_locked(
                card_obj=card_dict,
                detail=detail,
                call_id=call_id,
                current_turn=current_turn,
                bypass_dedup=bypass_dedup,
                staged=staged,
                counters=counters,
            )

    def _dedup_single_card_locked(
        self,
        *,
        working: dict[str, object],
        call_id: str,
        current_turn: int,
        bypass_dedup: bool,
        staged: list[_StagedEntry],
        counters: dict[str, int],
    ) -> None:
        card_dict = cast("dict[str, object]", working["card"])
        detail = DetailLevel.FULL if isinstance(card_dict.get("paraphrase"), str) and card_dict["paraphrase"] else DetailLevel.DISCOVERY_META
        working["card"] = self._dedup_card_dict_locked(
            card_obj=card_dict,
            detail=detail,
            call_id=call_id,
            current_turn=current_turn,
            bypass_dedup=bypass_dedup,
            staged=staged,
            counters=counters,
        )

    def _dedup_memory_explore_locked(
        self,
        *,
        working: dict[str, object],
        call_id: str,
        current_turn: int,
        bypass_dedup: bool,
        staged: list[_StagedEntry],
        counters: dict[str, int],
    ) -> None:
        cards = cast("list[object]", working["cards"])
        new_cards: list[object] = []
        for item in cards:
            if not isinstance(item, dict):
                new_cards.append(item)
                continue
            new_cards.append(self._dedup_card_dict_locked(
                card_obj=item,
                detail=DetailLevel.DISCOVERY_META,
                call_id=call_id,
                current_turn=current_turn,
                bypass_dedup=bypass_dedup,
                staged=staged,
                counters=counters,
            ))
        working["cards"] = new_cards

    def _dedup_material_search_locked(
        self,
        *,
        working: dict[str, object],
        call_id: str,
        current_turn: int,
        bypass_dedup: bool,
        staged: list[_StagedEntry],
        counters: dict[str, int],
    ) -> None:
        raw_sources_val = working.get("sources")
        sources: dict[str, object] = (
            cast("dict[str, object]", raw_sources_val)
            if isinstance(raw_sources_val, dict) else {}
        )
        hits = cast("list[object]", working["hits"])
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            # Attached reading cards on search hits are DISCOVERY_META (never suppress FULL reads)
            if isinstance(hit.get("cards"), list):
                hit["cards"] = [
                    self._dedup_card_dict_locked(
                        card_obj=c,
                        detail=DetailLevel.DISCOVERY_META,
                        call_id=call_id,
                        current_turn=current_turn,
                        bypass_dedup=bypass_dedup,
                        staged=staged,
                        counters=counters,
                    )
                    if isinstance(c, dict) else c
                    for c in hit["cards"]
                ]
            snippet = hit.get("snippet")
            page = hit.get("page")
            if not isinstance(snippet, str) or len(snippet) < 140 or not isinstance(page, int):
                continue
            src_key = hit.get("src")
            src_entry = sources.get(src_key) if isinstance(src_key, str) else None
            sha = _norm_sha(
                hit.get("sha256")
                or (src_entry.get("sha256") if isinstance(src_entry, dict) else "")
            )
            mat = str(
                hit.get("material")
                or (src_entry.get("material") if isinstance(src_entry, dict) else "")
            )
            if not sha:
                continue
            snip_sha = _sha256_text(snippet)
            key = ("pdf_hit", sha, str(page))
            state, prev = self._classify_locked(key, snip_sha, DetailLevel.SNIPPET_COMPACT, current_turn)
            if not bypass_dedup and state == DeliveryState.DELIVERED_CURRENT and prev is not None:
                reopen_target = f'--material "{mat}"' if mat else f"--file-sha256 {sha.removeprefix('sha256:')}"
                ref_obj: dict[str, object] = {
                    "ref": "previously_delivered",
                    "seen_in": prev.first_call_id,
                    "digest": snip_sha,
                    "reopen": f'material-span {reopen_target} --pages "pdf p. {page}" --extract --compact',
                }
                if len(_json_compact(ref_obj)) < len(_json_compact(snippet)):
                    hit["snippet"] = ref_obj
                    counters["deduped"] += 1
                    continue
            if state == DeliveryState.DELIVERED_CHANGED and prev is not None:
                hit["snippet_changed_since"] = prev.first_call_id
                counters["changed"] += 1
            staged.append(_StagedEntry(
                key=key,
                digest=snip_sha,
                detail=DetailLevel.SNIPPET_COMPACT,
                call_id=call_id,
                turn=current_turn,
                markers=(_encoded_needle(snippet[:40]),),
            ))

    def _dedup_note_read_locked(
        self,
        *,
        working: dict[str, object],
        contract: str,
        call_id: str,
        current_turn: int,
        bypass_dedup: bool,
        staged: list[_StagedEntry],
        counters: dict[str, int],
    ) -> None:
        nid = str(working.get("note_id") or "")
        content_sha = _norm_sha(working.get("content_sha256"))
        if not nid or not content_sha:
            return

        # Inline TOC deduplication on repeated section/TOC reads of the same unchanged note
        raw_toc = working.get("toc")
        if isinstance(raw_toc, list) and len(_json_compact(raw_toc)) >= 180:
            toc_key = ("note_toc", nid)
            state, prev = self._classify_locked(toc_key, content_sha, DetailLevel.DISCOVERY_META, current_turn)
            if not bypass_dedup and state == DeliveryState.DELIVERED_CURRENT and prev is not None:
                working.pop("toc", None)
                working["toc_ref"] = {
                    "ref": "previously_delivered",
                    "seen_in": prev.first_call_id,
                    "digest": content_sha,
                    "reopen": f"note-read {nid} --toc",
                }
                counters["deduped"] += 1
            else:
                if state == DeliveryState.DELIVERED_CHANGED and prev is not None:
                    counters["changed"] += 1
                toc_sample = _json_compact(raw_toc[-1])[:40] if raw_toc else ""
                staged.append(_StagedEntry(
                    key=toc_key,
                    digest=content_sha,
                    detail=DetailLevel.DISCOVERY_META,
                    call_id=call_id,
                    turn=current_turn,
                    markers=(toc_sample,) if toc_sample else (),
                ))

        # Full note content read (`note-content`) -> DetailLevel.FULL (when offset==0 and complete)
        raw_note_body = working.get("content")
        if contract == "note-content" and isinstance(raw_note_body, str):
            raw_off = working.get("offset")
            offset = raw_off if isinstance(raw_off, int) and not isinstance(raw_off, bool) else 0
            next_off = working.get("next_offset")
            detail = DetailLevel.FULL if offset == 0 and next_off is None else DetailLevel.SECTION
            note_key = ("note", nid) if detail == DetailLevel.FULL else ("note_window", nid, str(offset))
            body_text = raw_note_body
            state, prev = self._classify_locked(note_key, content_sha, detail, current_turn)
            if not bypass_dedup and state == DeliveryState.DELIVERED_CURRENT and prev is not None and len(body_text) > 180:
                working["content"] = {
                    "ref": "previously_delivered",
                    "seen_in": prev.first_call_id,
                    "digest": content_sha,
                    "reopen": f"note-read {nid}",
                }
                counters["deduped"] += 1
            else:
                if state == DeliveryState.DELIVERED_CHANGED and prev is not None:
                    working["changed_since"] = prev.first_call_id
                    counters["changed"] += 1
                staged.append(_StagedEntry(
                    key=note_key,
                    digest=content_sha,
                    detail=detail,
                    call_id=call_id,
                    turn=current_turn,
                    markers=(_encoded_needle(body_text[:40]), _encoded_needle(body_text[-40:])) if len(body_text) >= 40 else (_encoded_needle(body_text),),
                ))
            return

        # Section-selective read (`note-section-read-v1`) -> DetailLevel.SECTION per section
        raw_sections = working.get("sections")
        if contract == "note-section-read-v1" and isinstance(raw_sections, list):
            # If the full note was already delivered at this exact content_sha, sections can reference it!
            full_state, full_prev = self._classify_locked(("note", nid), content_sha, DetailLevel.FULL, current_turn)
            new_sections: list[object] = []
            for sec in raw_sections:
                if not isinstance(sec, dict):
                    new_sections.append(sec)
                    continue
                sec_idx = sec.get("index")
                sec_sha = _norm_sha(sec.get("section_sha256"))
                sec_text = str(sec.get("text") or "")
                if sec_idx is None or not sec_sha:
                    new_sections.append(sec)
                    continue
                if not bypass_dedup and full_state == DeliveryState.DELIVERED_CURRENT and full_prev is not None and len(sec_text) > 180:
                    new_sections.append({
                        "index": sec_idx,
                        "heading_path": sec.get("heading_path"),
                        "ref": "previously_delivered_in_full_note",
                        "seen_in": full_prev.first_call_id,
                        "digest": sec_sha,
                        "reopen": f"note-read {nid} --section {sec_idx}",
                    })
                    counters["deduped"] += 1
                    continue
                sec_key = ("note_section", nid, str(sec_idx))
                state, prev = self._classify_locked(sec_key, sec_sha, DetailLevel.SECTION, current_turn)
                if not bypass_dedup and state == DeliveryState.DELIVERED_CURRENT and prev is not None and len(sec_text) > 180:
                    new_sections.append({
                        "index": sec_idx,
                        "heading_path": sec.get("heading_path"),
                        "ref": "previously_delivered",
                        "seen_in": prev.first_call_id,
                        "digest": sec_sha,
                        "reopen": f"note-read {nid} --section {sec_idx}",
                    })
                    counters["deduped"] += 1
                else:
                    if state == DeliveryState.DELIVERED_CHANGED and prev is not None:
                        sec = {**sec, "changed_since": prev.first_call_id}
                        counters["changed"] += 1
                    new_sections.append(sec)
                    staged.append(_StagedEntry(
                        key=sec_key,
                        digest=sec_sha,
                        detail=DetailLevel.SECTION,
                        call_id=call_id,
                        turn=current_turn,
                        markers=(_encoded_needle(sec_sha), _encoded_needle(sec_text[:40])) if sec_text else (_encoded_needle(sec_sha),),
                    ))
            working["sections"] = new_sections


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
