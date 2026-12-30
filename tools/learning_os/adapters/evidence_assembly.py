"""Deterministic, fail-closed host assembly of evidence ledgers and call audits.

Phase 2 (Cognitive I/O Efficiency): separates genuine semantic model judgments
(claim statements, limitations, source selection) from deterministic host-owned
provenance (file paths, full SHA-256 digests, review status, primary-vs-snippet
classification, verbatim excerpts, exit codes, and command timing) already
recorded in study broker receipts.

Strict invariants:
1. Unambiguous typed selectors: every binding names exact call ID(s) AND a
   typed object/passage selector (``pdf_span``, ``pdf_hit``, ``note``, ``card``,
   ``dossier``, or ``record``).  Zero matches or >1 ambiguous matches fail closed.
2. Anti-false-attribution: only objects explicitly bound by the model appear in
   the assembled evidence ledger; unreferenced retrieved receipts are never
   marked consumed or supported.
3. Optional ``quote_anchor`` verification: when supplied, the anchor must appear
   in the resolved receipt's delivered text (after whitespace normalization),
   or assembly fails closed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from learning_os.store.strict_json import loads_strict

SelectorKind = Literal["pdf_span", "pdf_hit", "note", "card", "dossier", "record"]
VALID_SELECTOR_KINDS: frozenset[str] = frozenset({
    "pdf_span", "pdf_hit", "note", "card", "dossier", "record",
})
_CALL_ID_RE = re.compile(r"^C(\d{2,})$")
_WS_RE = re.compile(r"\s+")
_FTS_MARK_RE = re.compile(r"\[([^\[\]\n]{1,64})\]")
_PDF_PAGE_HDR_RE = re.compile(r"^--- PDF p\.(\d+) ---\n", re.M)


class EvidenceAssemblyError(ValueError):
    """Fail-closed refusal when a semantic binding cannot be unambiguously verified."""

    def __init__(self, code: str, message: str, *, key: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.key = key


@dataclass(frozen=True)
class CallReceipt:
    """One recorded tool invocation and its decoded authoritative JSON payload."""

    call_id: str
    number: int
    command: str
    requested: tuple[str, ...]
    exit_code: int
    wall_ms: float
    stdout_bytes: int
    shown_bytes: int
    payload: object


@dataclass(frozen=True)
class ResolvedObject:
    """One unambiguously resolved object from a call receipt."""

    kind: SelectorKind
    call_id: str
    object_id: str
    title: str
    locator: str
    digest: str
    source_status: str
    delivered_text: str
    pages: tuple[int, ...] = ()
    version: int | None = None
    section: str | None = None


@dataclass(frozen=True)
class VerifiedEvidenceEntry:
    """Host-verified evidence ledger entry built from one model binding."""

    key: str
    calls: tuple[str, ...]
    resolved: ResolvedObject
    excerpt: str
    claim: str
    limitation: str


@dataclass(frozen=True)
class AssemblyResult:
    """Complete deterministic output of host evidence & utilization assembly."""

    entries: tuple[VerifiedEvidenceEntry, ...]
    evidence_markdown: str
    utilization_markdown: str
    unreferenced_receipt_calls: tuple[str, ...]


def _norm_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _norm_sha(raw: object) -> str:
    if not isinstance(raw, str) or not raw:
        return ""
    clean = raw.strip()
    return clean if clean.startswith("sha256:") else f"sha256:{clean}"


def _parse_pages_spec(raw: object) -> tuple[int, ...]:
    """Parse ``[126, 127]``, ``126``, or ``"126-127"`` / ``"pdf pp. 126-127"`` into sorted pages."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return (raw,)
    if isinstance(raw, list) and raw and all(
        isinstance(x, int) and not isinstance(x, bool) and x >= 1 for x in raw
    ):
        return tuple(sorted(set(cast("list[int]", raw))))
    if isinstance(raw, str):
        cleaned = re.sub(r"^pdf\s+pp?\.\s*", "", raw.strip(), flags=re.I)
        pages: set[int] = set()
        for part in cleaned.split(","):
            token = part.strip()
            if not token:
                continue
            if "-" in token:
                lo_s, hi_s = token.split("-", 1)
                if lo_s.strip().isdigit() and hi_s.strip().isdigit():
                    lo, hi = int(lo_s.strip()), int(hi_s.strip())
                    if 1 <= lo <= hi and hi - lo <= 100:
                        pages.update(range(lo, hi + 1))
                        continue
                return ()
            if token.isdigit() and int(token) >= 1:
                pages.add(int(token))
            else:
                return ()
        return tuple(sorted(pages))
    return ()


def _extract_pdf_pages_text(excerpt: str, wanted_pages: Sequence[int]) -> str:
    """Extract only requested pages from a ``--- PDF p.N ---`` formatted span excerpt."""
    if not wanted_pages:
        return excerpt
    parts = _PDF_PAGE_HDR_RE.split(excerpt)
    if len(parts) < 3:
        return excerpt
    by_page: dict[int, str] = {}
    for i in range(1, len(parts), 2):
        by_page[int(parts[i])] = parts[i + 1]
    chosen = [by_page[p] for p in wanted_pages if p in by_page]
    return "\n".join(chosen) if len(chosen) == len(wanted_pages) else ""


def _extract_objects_from_receipt(receipt: CallReceipt) -> list[ResolvedObject]:
    """Extract all addressable evidence objects delivered by one successful call receipt.

    Supports both full machine contracts (``material-search-v1``,
    ``material-cards-read-v1``, ``unit-dossier``, ``note-content``,
    ``material-span``) and Milestone 1/3 normalized agent projections.
    """
    if receipt.exit_code != 0 or not isinstance(receipt.payload, Mapping):
        return []
    payload = receipt.payload
    if _has_reference(payload):
        return []  # Cite the original call instead of crediting a reference.
    cid = receipt.call_id
    out: list[ResolvedObject] = []

    # 1. material-span / material-study-span (full or compact)
    span_root = payload.get("span") if isinstance(payload.get("span"), Mapping) else payload
    if isinstance(span_root, Mapping) and isinstance(span_root.get("spans"), list):
        mat_top = str(span_root.get("material") or "")
        for sp in span_root["spans"]:
            if not isinstance(sp, Mapping):
                continue
            mat = str(sp.get("material") or mat_top)
            digest = _norm_sha(sp.get("file_sha256"))
            delivered = _parse_pages_spec(sp.get("pages_delivered") or sp.get("pages"))
            excerpt = str(sp.get("excerpt") or "")
            if not excerpt:
                continue
            status = (
                "primary material; full exact span read"
                if sp.get("excerpt_complete")
                else "primary material; partial/truncated span read"
            )
            page_str = (
                f"pdf p. {delivered[0]}" if len(delivered) == 1
                else f"pdf pp. {delivered[0]}-{delivered[-1]}" if delivered
                else str(span_root.get("locator") or "")
            )
            out.append(ResolvedObject(
                kind="pdf_span",
                call_id=cid,
                object_id=mat or digest,
                title=Path(mat).stem if mat else digest[:19],
                locator=f"{mat}, {page_str}" if mat else page_str,
                digest=digest,
                source_status=status,
                delivered_text=excerpt,
                pages=delivered,
            ))
        return out

    # 2. material-search (v1, compact-v1, or agent-v1)
    if isinstance(payload.get("hits"), list):
        raw_hit_sources = payload.get("sources")
        hit_sources_map: Mapping[str, object] = (
            cast("Mapping[str, object]", raw_hit_sources)
            if isinstance(raw_hit_sources, Mapping) else {}
        )
        for hit in payload["hits"]:
            if not isinstance(hit, Mapping):
                continue
            src_key = hit.get("src")
            src_entry = (
                hit_sources_map.get(src_key)
                if isinstance(src_key, str) else None
            )
            mat = str(
                hit.get("material")
                or (src_entry.get("material") if isinstance(src_entry, Mapping) else "")
                or ""
            )
            digest = _norm_sha(
                hit.get("sha256")
                or hit.get("file_sha256")
                or (src_entry.get("sha256") if isinstance(src_entry, Mapping) else "")
            )
            title = str(
                hit.get("title")
                or (src_entry.get("title") if isinstance(src_entry, Mapping) else "")
                or (Path(mat).stem if mat else "")
            )
            page_raw = hit.get("page")
            pages = (int(page_raw),) if isinstance(page_raw, int) and not isinstance(page_raw, bool) else ()
            snippet = str(hit.get("snippet") or "")
            out.append(ResolvedObject(
                kind="pdf_hit",
                call_id=cid,
                object_id=mat or digest,
                title=title,
                locator=f"{mat}, pdf p. {pages[0]}" if mat and pages else mat,
                digest=digest,
                source_status="primary material; discovery snippet only (not a full read)",
                delivered_text=snippet,
                pages=pages,
            ))
            # Embedded compact reading cards attached to search hits
            raw_cards = hit.get("cards")
            if isinstance(raw_cards, list):
                for card in raw_cards:
                    if not isinstance(card, Mapping) or not isinstance(card.get("card"), str):
                        continue
                    ver = card.get("version") if "version" in card else card.get("v")
                    ver_int = int(ver) if isinstance(ver, int) and not isinstance(ver, bool) else None
                    out.append(ResolvedObject(
                        kind="card",
                        call_id=cid,
                        object_id=card["card"],
                        title=f"{card['card']} (hit-embedded)",
                        locator=f"{mat}, {card.get('pages', '')}".strip(", "),
                        digest=digest,
                        source_status="private unreviewed reading card (compact hit attachment; coverage_evidence: false)",
                        delivered_text=str(card.get("paraphrase") or ""),
                        version=ver_int,
                    ))
        return out

    # 3. material-cards / material-card (full or evidence projection)
    if isinstance(payload.get("results"), list) and str(payload.get("contract") or "").startswith("material-cards-"):
        raw_sources = payload.get("sources")
        cards_sources: Mapping[str, object] = (
            cast("Mapping[str, object]", raw_sources)
            if isinstance(raw_sources, Mapping) else {}
        )
        for row in payload["results"]:
            if not isinstance(row, Mapping) or not isinstance(row.get("card"), Mapping):
                continue
            out.append(_card_mapping_to_object(cid, row["card"], cards_sources))
        return out
    if isinstance(payload.get("card"), Mapping) and str(payload.get("contract") or "").startswith("material-card-"):
        raw_sources = payload.get("sources")
        card_sources: Mapping[str, object] = (
            cast("Mapping[str, object]", raw_sources)
            if isinstance(raw_sources, Mapping) else {}
        )
        out.append(_card_mapping_to_object(cid, payload["card"], card_sources))
        return out

    # 4. note-read (full note-content or Phase 3 note-section-read-v1)
    if isinstance(payload.get("note_id"), str) and (
        isinstance(payload.get("content"), str) or isinstance(payload.get("sections"), list)
    ):
        nid = payload["note_id"]
        path = str(payload.get("path") or "")
        digest = _norm_sha(payload.get("content_sha256"))
        if isinstance(payload.get("sections"), list):
            for sec in payload["sections"]:
                if not isinstance(sec, Mapping):
                    continue
                sec_idx = sec.get("index")
                sec_head = str(sec.get("heading_path") or sec.get("heading") or "")
                out.append(ResolvedObject(
                    kind="note",
                    call_id=cid,
                    object_id=nid,
                    title=f"{nid} ({sec_head})" if sec_head else nid,
                    locator=f"{path} [section {sec_idx}: {sec_head}]" if path else f"{nid}#section-{sec_idx}",
                    digest=str(sec.get("section_sha256") or digest),
                    source_status="canonical note; section-selective read",
                    delivered_text=str(sec.get("text") or ""),
                    section=str(sec_idx) if sec_idx is not None else sec_head,
                ))
        else:
            out.append(ResolvedObject(
                kind="note",
                call_id=cid,
                object_id=nid,
                title=nid,
                locator=path or nid,
                digest=digest,
                source_status="canonical note; full read",
                delivered_text=str(payload.get("content") or ""),
            ))
        return out

    # 5. dossier (unit-dossier or unit-dossier-agent-v1)
    if isinstance(payload.get("unit_id"), str) and str(payload.get("contract") or "").startswith("unit-dossier"):
        uid = payload["unit_id"]
        raw_hashes = payload.get("hashes")
        hashes: Mapping[str, object] = (
            cast("Mapping[str, object]", raw_hashes)
            if isinstance(raw_hashes, Mapping) else {}
        )
        km_hash = _norm_sha(hashes.get("knowledge-map") or hashes.get("source-map"))
        content_blob = json.dumps(
            payload.get("content") or {
                "knowledge_map": payload.get("knowledge_map"),
                "routes": payload.get("routes"),
                "module_sources": payload.get("module_sources"),
            },
            ensure_ascii=False,
        )
        out.append(ResolvedObject(
            kind="dossier",
            call_id=cid,
            object_id=uid,
            title=f"Dossier {uid}",
            locator=f"{uid} ({payload.get('module_id', '')})",
            digest=km_hash or str(payload.get("key") or ""),
            source_status="derived unit dossier (navigation/routes map; claims summary attached)",
            delivered_text=content_blob,
        ))
        return out

    # 6. Generic record (atlas-context, related, note-content-search items/closest, search items)
    if isinstance(payload.get("relations"), list) and "relation_revision" in payload:
        rec_id = str(payload.get("concept_id") or "")
        if not rec_id:
            for arg in receipt.requested[1:]:
                if not arg.startswith("-"):
                    rec_id = arg
                    break
        rel_parts: list[str] = []
        for rel in payload["relations"]:
            if not isinstance(rel, Mapping):
                continue
            rel_parts.append(
                f"{rel.get('from', '')} --[{rel.get('type', '')}]--> {rel.get('to', '')}: "
                f"{rel.get('context', '')} (source: {rel.get('source', '')})"
            )
            ev_list = rel.get("evidence")
            if isinstance(ev_list, list):
                for ev in ev_list:
                    if isinstance(ev, Mapping) and ev.get("quote"):
                        rel_parts.append(str(ev["quote"]))
        if rec_id:
            out.append(ResolvedObject(
                kind="record",
                call_id=cid,
                object_id=rec_id,
                title=rec_id,
                locator=f"atlas-context {rec_id} (relation_revision={payload.get('relation_revision')})",
                digest=_norm_sha(payload.get("snapshot_id")),
                source_status="canonical concept atlas context",
                delivered_text="\n".join(rel_parts) if rel_parts else json.dumps(payload, ensure_ascii=False),
            ))
        return out

    if str(payload.get("contract") or "") == "related-records" and isinstance(payload.get("id"), str):
        anchor_id = payload["id"]
        out.append(ResolvedObject(
            kind="record",
            call_id=cid,
            object_id=anchor_id,
            title=anchor_id,
            locator=f"related {anchor_id}",
            digest=_norm_sha(payload.get("snapshot_id")),
            source_status="canonical related-records graph neighborhood",
            delivered_text=json.dumps(payload, ensure_ascii=False),
        ))

    if isinstance(payload.get("items"), list) or isinstance(payload.get("closest"), list):
        is_note_search = str(payload.get("contract") or "").startswith("note-content-search")
        for bucket, status_label in (
            ("items", "canonical note; discovery snippet only (not a full read)" if is_note_search else "canonical search record"),
            ("closest", "canonical note; closest-section discovery snippet only (not a full read)"),
        ):
            rows = payload.get(bucket)
            if not isinstance(rows, list):
                continue
            for item in rows:
                if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
                    continue
                sec_raw = item.get("section")
                sec_str = str(sec_raw) if isinstance(sec_raw, str) and sec_raw else None
                raw_text = item.get("text") or item.get("snippet")
                if isinstance(raw_text, str) and raw_text:
                    delivered_txt = raw_text
                elif isinstance(item.get("matches"), list):
                    delivered_txt = "\n".join(
                        str(m.get("snippet") or m.get("text") or "")
                        for m in item["matches"] if isinstance(m, Mapping)
                    )
                else:
                    delivered_txt = json.dumps(item, ensure_ascii=False)
                loc = str(item.get("path") or item["id"])
                if sec_str:
                    loc = f"{loc} [section: {sec_str}]"
                out.append(ResolvedObject(
                    kind="record",
                    call_id=cid,
                    object_id=item["id"],
                    title=str(item.get("title") or item["id"]),
                    locator=loc,
                    digest=_norm_sha(item.get("content_sha256") or payload.get("snapshot_id")),
                    source_status=status_label,
                    delivered_text=delivered_txt,
                    section=sec_str,
                ))
    return out


def _card_mapping_to_object(
    call_id: str,
    card: Mapping[str, object],
    sources_map: Mapping[str, object],
) -> ResolvedObject:
    cid = str(card.get("card") or "")
    ver = card.get("version")
    ver_int = int(ver) if isinstance(ver, int) and not isinstance(ver, bool) else None
    src_key = card.get("src")
    src_entry = sources_map.get(src_key) if isinstance(src_key, str) else None
    mat = str(
        card.get("material")
        or (src_entry.get("material") if isinstance(src_entry, Mapping) else "")
        or ""
    )
    file_sha = _norm_sha(
        card.get("file_sha256")
        or (src_entry.get("file_sha256") if isinstance(src_entry, Mapping) else "")
    )
    rec_sha = _norm_sha(card.get("record_sha256"))
    pages_str = str(card.get("pages") or "")
    pointers = card.get("pointers")
    ptr_text = " ".join(
        str(p.get("label") or "") for p in pointers if isinstance(p, Mapping)
    ) if isinstance(pointers, list) else ""
    body = (str(card.get("paraphrase") or "") + "\n" + ptr_text).strip()
    return ResolvedObject(
        kind="card",
        call_id=call_id,
        object_id=cid,
        title=f"{cid} v{ver_int}" if ver_int is not None else cid,
        locator=f"{cid} ({mat}, {pages_str})" if mat else f"{cid} ({pages_str})",
        digest=rec_sha or file_sha,
        source_status="private unreviewed reading card (full read; coverage_evidence: false)",
        delivered_text=body,
        pages=_parse_pages_spec(pages_str),
        version=ver_int,
    )


def _has_reference(value: object) -> bool:
    if isinstance(value, dict):
        return ("reopen" in value or "toc_ref" in value or value.get("ref") == "previously_delivered"
                or any(_has_reference(v) for v in value.values()))
    if isinstance(value, list):
        return any(_has_reference(v) for v in value)
    return isinstance(value, str) and "[previously_delivered in " in value


def _visible_payload(root: Path, row: dict[str, object], cid: str) -> object:
    """Only decode complete, attributable displays. Never fall back to raw stdout."""
    name = row.get("shown")
    if not isinstance(name, str) or Path(name).is_absolute():
        return None
    try:
        path = (root / name).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            return None
        raw = path.read_bytes()
        if not raw or len(raw) != row.get("shown_bytes"):
            return None
        body = raw.decode("utf-8")
        header, _, rest = body.partition("\n")
        if header.startswith(f"{cid} | ") and header.endswith(" | exit 0 | bounded view"):
            body = rest
            if body.endswith("[tool display limit, partial output]"):
                return None
            first, _, tail = body.partition("\n")
            meta = loads_strict(first)
            if isinstance(meta, dict) and tail and str(meta.get("contract", "")).startswith("material-span"):
                # Legacy single-span display ends in a separate memory list.
                # Never attribute that list or a second span to the first PDF.
                fields, _, remainder = tail.partition("\n")
                excerpt, sep, memory = remainder.rpartition("\n")
                span = loads_strict(fields)
                if not isinstance(span, dict) or not sep or not excerpt:
                    return None
                if memory and not isinstance(loads_strict(memory), list):
                    return None
                if any(line.startswith("{") for line in excerpt.splitlines()):
                    return None
                pages = tuple(int(page) for page in _PDF_PAGE_HDR_RE.findall(excerpt))
                if not pages or pages != _parse_pages_spec(span.get("pages_delivered")):
                    return None
                return {**meta, "spans": [{**span, "excerpt": excerpt}]}
            if isinstance(meta, dict) and tail and "note_id" in meta and "content" not in meta:
                return {**meta, "content": tail}
            if isinstance(meta, dict) and tail and "query" in meta and "hits" not in meta:
                return {**meta, "hits": [loads_strict(line) for line in tail.splitlines()]}
        data = loads_strict(body)
        if isinstance(data, dict) and data.get("format") == "evidence-v1":
            return data.get("result") if data.get("state") == "completed" else None
        return data
    except (OSError, ValueError, RecursionError):
        return None


def load_receipts_from_trial_dir(trial_dir: Path) -> list[CallReceipt]:
    """Load recorded ``TRACE.jsonl`` and model-visible receipts from one session directory."""
    trace_path = trial_dir / "TRACE.jsonl"
    if not trace_path.is_file():
        raise EvidenceAssemblyError("missing_trace", f"TRACE.jsonl not found under {trial_dir}")
    receipts: list[CallReceipt] = []
    for raw_line in trace_path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        row = loads_strict(raw_line)
        if not isinstance(row, dict):
            raise EvidenceAssemblyError("invalid_trace", "expected a trace object")
        num = int(row["n"])
        req = tuple(str(x) for x in (row.get("requested") or ()))
        cmd = req[0] if req else ""
        payload = _visible_payload(trial_dir, row, f"C{num:02d}")
        receipts.append(CallReceipt(
            call_id=f"C{num:02d}",
            number=num,
            command=cmd,
            requested=req,
            exit_code=int(row.get("exit_code", 0)),
            wall_ms=float(row.get("wall_ms", 0.0)),
            stdout_bytes=int(row.get("stdout_bytes", 0)),
            shown_bytes=int(row.get("shown_bytes", 0)),
            payload=payload,
        ))
    return receipts


def _selector_matches(obj: ResolvedObject, selector: Mapping[str, object]) -> bool:
    kind = selector.get("kind")
    if obj.kind != kind:
        return False
    if kind in ("pdf_span", "pdf_hit"):
        sel_mat = selector.get("material")
        sel_sha = _norm_sha(selector.get("sha256"))
        if isinstance(sel_mat, str) and sel_mat:
            if obj.object_id != sel_mat:
                return False
        if "sha256" in selector and not sel_sha:
            return False
        if sel_sha:
            if obj.digest != sel_sha:
                return False
        elif not isinstance(sel_mat, str) or not sel_mat:
            return False
        wanted_pages = _parse_pages_spec(
            selector.get("pages") if "pages" in selector else selector.get("page")
        )
        if not wanted_pages:
            return False
        return all(p in obj.pages for p in wanted_pages)
    if kind == "note":
        if obj.object_id != selector.get("note_id"):
            return False
        if "section" in selector and selector["section"] is not None:
            return obj.section == str(selector["section"])
        return True
    if kind == "card":
        if obj.object_id != selector.get("card"):
            return False
        if "version" in selector and selector["version"] is not None:
            return obj.version == selector["version"]
        return True
    if kind == "dossier":
        return obj.object_id == selector.get("unit_id")
    if kind == "record":
        if obj.object_id != selector.get("id"):
            return False
        if "section" in selector and selector["section"] is not None:
            return obj.section == str(selector["section"])
        return True
    return False


def _verify_quote_anchor(resolved: ResolvedObject, selector: Mapping[str, object], anchor: str) -> str:
    """Verify ``quote_anchor`` appears verbatim (whitespace-normalized) and return a bounded excerpt."""
    haystack = resolved.delivered_text
    if resolved.kind == "pdf_span":
        wanted = _parse_pages_spec(selector.get("pages", selector.get("page")))
        if len(resolved.pages) > 1 and not _PDF_PAGE_HDR_RE.search(haystack):
            raise EvidenceAssemblyError("ambiguous_page", "multiple pages without page boundaries")
        haystack = _extract_pdf_pages_text(haystack, wanted)
    norm_hay = _norm_ws(haystack)
    norm_anc = _norm_ws(anchor)
    if not norm_anc:
        raise EvidenceAssemblyError("empty_quote_anchor", "quote_anchor must not be blank")
    pos = norm_hay.find(norm_anc)
    if pos < 0 and resolved.kind == "pdf_hit":
        # FTS discovery snippets wrap matched terms in [brackets]; strip markers for snippet anchors only.
        clean_hay = _FTS_MARK_RE.sub(r"\1", norm_hay)
        pos = clean_hay.find(norm_anc)
        if pos >= 0:
            norm_hay = clean_hay
    if pos < 0:
        raise EvidenceAssemblyError(
            "unverified_quote_anchor",
            f"quote_anchor {anchor!r} not found in delivered text of {resolved.call_id} ({resolved.object_id})",
        )
    start = max(0, pos - 40)
    end = min(len(norm_hay), pos + len(norm_anc) + 120)
    snippet = norm_hay[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(norm_hay):
        snippet = snippet + "…"
    return snippet


def assemble_evidence_and_utilization(
    receipts: Sequence[CallReceipt],
    bindings: Sequence[Mapping[str, object]],
    *,
    call_notes: Mapping[str, str] | None = None,
) -> AssemblyResult:
    """Resolve semantic bindings fail-closed against receipts and render Markdown artifacts.

    Every binding MUST include:
    - ``key`` (e.g. ``"E01"``)
    - ``calls`` (nonempty list of ``C01``..``C99`` IDs)
    - ``selector`` (typed unambiguous object/passage selector)
    - ``claim`` (nonempty semantic claim statement)
    - ``limitation`` (optional scope/deduction limitation string)
    - ``quote_anchor`` (optional verbatim anchor verified against delivered text)
    """
    by_call: dict[str, CallReceipt] = {r.call_id: r for r in receipts}
    if len(by_call) != len(receipts):
        raise EvidenceAssemblyError("duplicate_call", "duplicate call ID in trace")
    objects_by_call: dict[str, list[ResolvedObject]] = {
        r.call_id: _extract_objects_from_receipt(r) for r in receipts
    }

    verified: list[VerifiedEvidenceEntry] = []
    seen_keys: set[str] = set()
    referenced_calls: set[str] = set()

    for raw_binding in bindings:
        key = raw_binding.get("key")
        if not isinstance(key, str) or not key.strip():
            raise EvidenceAssemblyError("invalid_binding", "binding missing nonempty key")
        if key in seen_keys:
            raise EvidenceAssemblyError("duplicate_key", f"duplicate evidence key {key!r}", key=key)
        seen_keys.add(key)

        calls_raw = raw_binding.get("calls")
        if not isinstance(calls_raw, list) or not calls_raw or not all(
            isinstance(c, str) and _CALL_ID_RE.fullmatch(c) is not None for c in calls_raw
        ):
            raise EvidenceAssemblyError(
                "invalid_calls", f"{key}: calls must be a nonempty list of call IDs (C01..)", key=key,
            )
        calls = tuple(dict.fromkeys(cast("list[str]", calls_raw)))

        selector = raw_binding.get("selector")
        if not isinstance(selector, Mapping) or selector.get("kind") not in VALID_SELECTOR_KINDS:
            raise EvidenceAssemblyError(
                "invalid_selector",
                f"{key}: selector must be a typed mapping with kind in {sorted(VALID_SELECTOR_KINDS)}",
                key=key,
            )
        claim = raw_binding.get("claim")
        if not isinstance(claim, str) or not claim.strip():
            raise EvidenceAssemblyError("missing_claim", f"{key}: claim is required", key=key)
        limitation = str(raw_binding.get("limitation") or "").strip()

        matched: list[ResolvedObject] = []
        for cid in calls:
            receipt = by_call.get(cid)
            if receipt is None:
                raise EvidenceAssemblyError(
                    "unknown_call", f"{key}: call {cid} not found in receipts", key=key,
                )
            if receipt.exit_code != 0:
                raise EvidenceAssemblyError(
                    "failed_call", f"{key}: call {cid} exited with {receipt.exit_code}", key=key,
                )
            support = [obj for obj in objects_by_call[cid] if _selector_matches(obj, selector)]
            if not support:
                raise EvidenceAssemblyError("unresolved_selector", f"{key}: no matching delivery in {cid}", key=key)
            matched.extend(support)

        # Deduplicate identical object resolutions across multiple supporting calls
        # (e.g. a search call + a full span read on the same PDF), preferring full reads.
        unique_identities = {(m.kind, m.object_id, m.digest, m.pages, m.version, m.section) for m in matched}
        if not unique_identities:
            raise EvidenceAssemblyError(
                "unresolved_selector",
                f"{key}: selector {dict(selector)} matched 0 delivered objects in calls {calls}",
                key=key,
            )
        if len(unique_identities) > 1:
            # Allow distinct call kinds only if selector explicitly matched a single kind;
            # multiple distinct identities for the same selector kind is ambiguous -> fail closed!
            raise EvidenceAssemblyError(
                "ambiguous_selector",
                f"{key}: selector {dict(selector)} ambiguously matched {len(unique_identities)} objects in calls {calls}",
                key=key,
            )
        resolved = matched[-1]

        anchor_raw = raw_binding.get("quote_anchor")
        if anchor_raw is not None:
            if not isinstance(anchor_raw, str):
                raise EvidenceAssemblyError("invalid_quote_anchor", f"{key}: quote_anchor must be a string", key=key)
            try:
                for support_obj in matched:
                    excerpt = _verify_quote_anchor(support_obj, selector, anchor_raw)
            except EvidenceAssemblyError as exc:
                raise EvidenceAssemblyError(exc.code, str(exc), key=key) from exc
        else:
            excerpt = _norm_ws(resolved.delivered_text)[:220]

        referenced_calls.update(calls)
        verified.append(VerifiedEvidenceEntry(
            key=key,
            calls=calls,
            resolved=resolved,
            excerpt=excerpt,
            claim=claim.strip(),
            limitation=limitation,
        ))

    ev_lines: list[str] = []
    for entry in verified:
        r = entry.resolved
        ev_lines.append(f"### {entry.key}")
        ev_lines.append(f"- **Calls:** {', '.join(entry.calls)}")
        ev_lines.append(f"- **Source & Locator:** `{r.locator}`")
        if r.digest:
            ev_lines.append(f"- **Digest:** `{r.digest}`")
        ev_lines.append(f"- **Source Status:** {r.source_status}")
        if entry.excerpt:
            ev_lines.append(f'- **Excerpt:** "{entry.excerpt}"')
        ev_lines.append(f"- **Claim Supported:** {entry.claim}")
        if entry.limitation:
            ev_lines.append(f"- **Limitations:** {entry.limitation}")
        ev_lines.append("")

    util_lines: list[str] = [
        "| Call | Status | Command | Wall (ms) | Raw / Shown (B) | Note |",
        "|---|---|---|---:|---:|---|",
    ]
    notes = call_notes or {}
    for receipt in receipts:
        status = _classify_receipt_status(receipt, receipt.call_id in referenced_calls)
        note = notes.get(receipt.call_id, "")
        args_preview = " ".join(receipt.requested[:4])
        if len(receipt.requested) > 4:
            args_preview += " …"
        util_lines.append(
            f"| {receipt.call_id} | {status} | `{args_preview}` | "
            f"{receipt.wall_ms:.1f} | {receipt.stdout_bytes} / {receipt.shown_bytes} | {note} |"
        )

    unreferenced = tuple(
        r.call_id for r in receipts
        if r.exit_code == 0 and r.call_id not in referenced_calls
    )
    return AssemblyResult(
        entries=tuple(verified),
        evidence_markdown="\n".join(ev_lines).rstrip() + "\n",
        utilization_markdown="\n".join(util_lines) + "\n",
        unreferenced_receipt_calls=unreferenced,
    )


def _classify_receipt_status(receipt: CallReceipt, referenced: bool) -> str:
    if receipt.exit_code != 0:
        return f"failed (exit {receipt.exit_code})"
    payload = receipt.payload
    if isinstance(payload, Mapping):
        for list_key in ("hits", "items", "cards"):
            val = payload.get(list_key)
            if isinstance(val, list) and len(val) == 0:
                return "empty"
    return "cited" if referenced else "retrieved-uncited"


def render_study_tool_guidance(*, include_bindings_contract: bool = False) -> str:
    """Concise, accurate tool guidance eliminating common agent retries and bloat.

    Explicitly documents:
    - ``--projection agent`` / ``--projection evidence`` normalized forms,
    - strict literal-AND behavior of ``search --content`` vs. hybrid discovery,
    - ``material-span --extract`` 6,000-char (~2 dense textbook pages) limit,
    - section-selective ``note-read --toc`` / ``--section`` / ``--query``.
    """
    lines = [
        "Run one native read-only LearningOS request via argv (no shell; --json and session are automatic).",
        "Prefer --projection agent on material-search, dossier and search, and --projection evidence on material-cards/material-card (preserves full paraphrase & pointers without settlement bookkeeping).",
        "material-search QUERY --mode hybrid|lexical|semantic --limit N --projection agent [--associate --alternatives] [--material RELPATH | --unit UNIT | --module MODULE | --source SOURCE]. Use --explore memory --projection agent for private cards; --pages-only for pages alone.",
        "material-cards CARD_ID [CARD_ID ...] --projection evidence reads 1-16 private unreviewed cards in one call (never coverage evidence).",
        "material-span --material RELPATH --pages \"pdf pp. N-M\" --file-sha256 HEX64 --extract --compact reads exact PDF text. Keep ranges <= 6,000 chars (~2 dense textbook pages or ~6-8 sparse slides) to avoid exit-2 refusal.",
        "search QUERY --content --projection agent uses STRICT LITERAL-AND (every word must appear in one note). Use fewer exact keywords, or use material-search --mode hybrid for multi-word concept/note discovery.",
        "note-read NOTE_ID [--toc | --section SPEC | --query TERMS] [--context-sections N] reads a note's TOC or targeted sections with full expansion on demand.",
        "dossier UNIT_ID --projection agent returns full unit routes, knowledge map, claims and hashes without other units' route bloat; add --include-evidence or --include-source-map when needed.",
    ]
    if include_bindings_contract:
        lines.append(
            "Evidence bindings: emit compact JSON objects {key, calls, selector, quote_anchor, claim, limitation} "
            "using typed selectors (pdf_span, pdf_hit, note, card, dossier, record); host assembles full paths, SHA-256 digests and utilization tables from receipts."
        )
    return "\n".join(lines)
