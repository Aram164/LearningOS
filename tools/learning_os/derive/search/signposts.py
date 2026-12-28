"""Small, disposable navigation results. Never publish card text or derived claims."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from learning_os.derive.claim_epistemics import check_anchor_live, claim_status
from learning_os.derive.material_synthesis import material_synthesis_freshness
from learning_os.derive.retention import STOPWORDS, comparable_notes
from learning_os.domain.note_claims import claim_anchors, claim_digest
from learning_os.domain.snapshot import Repo
from learning_os.domain.topic_names import cut
from learning_os.store.materials.reading_cards import ReadingStore, ReadingStoreError
from learning_os.store.materials.record_sections import card_record, enhanced_card_sections

Documents = Mapping[str, tuple[str, int]]
_NOISE = (STOPWORDS - {"not", "kein", "nicht", "nur", "ohne", "if", "only", "wenn"}) | {
    "chapter", "section", "pages", "page", "pdf", "definition", "material", "concept", "note",
}
_TEX = {r"\forall": "∀", r"\exists": "∃", r"\sum": "∑", r"\prod": "∏",
        r"\partial": "∂", r"\leq": "≤", r"\geq": "≥", r"\neq": "≠",
        r"\implies": "⇒", r"\iff": "⇔", r"\int": "∫", r"\nabla": "∇"}


def terms(text: str) -> set[str]:
    """Retrieval features only. The original symbols and case remain in every excerpt."""
    text = re.sub(r"\\[a-zA-Z]+", lambda m: _TEX.get(m[0], m[0]), text)
    tokens = set(re.findall(r"[^\W_]{2,}|[∀∃∑∏∂≤≥≠⇒⇔∫∇]", text.casefold())) - _NOISE
    # Retain order and multiplicity of operators as an additional sketch.
    operators = re.findall(r"[∀∃∑∏∂≤≥≠⇒⇔∫∇=<>]", text)
    if 2 <= len(operators) <= 16:
        tokens.add("".join(operators))
    tokens.update(word.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
                  for word in tuple(tokens) if any(c in word for c in "äöü"))
    return tokens


@dataclass(frozen=True)
class Lead:
    origin: str
    sha: str
    start: int
    end: int
    text: str
    concepts: tuple[str, ...] = ()
    label: str = ""
    record_digest: str = ""

    def active(self, documents: Documents) -> bool:
        return self.sha in documents and 1 <= self.start <= self.end <= documents[self.sha][1]


def card_leads(repo: Repo, documents: Documents) -> Iterator[Lead]:
    """Only call at the trusted study boundary. No stored claims or private index."""
    store = ReadingStore(repo.root)
    with store.locked(create=False) as present:
        rows = store.all_cards() if present else []
    for row in rows:
        digest = str(row["recorded_source_digest"])
        if digest not in documents:
            continue
        served = store.served_card(row, repo.concepts)
        span = row.get("inspected_range")
        if not isinstance(span, Mapping):
            continue
        start = span.get("start")
        end = span.get("end")
        if type(start) is not int or type(end) is not int:
            continue
        topics = tuple(key for key in list_of_strings(served.get("concepts")) if key in repo.concepts)
        pointers = " ".join(
            f"p.{p['page']} {p['kind']} {p['label']}" for p in list_of_rows(served.get("pointers"))
        )
        label = f"{row['card']} v{row['version']}"
        # The optional v2 card fields are indexed through the one owned
        # record-section builder (II-2A eight-field triggers).
        enhanced = " ".join(
            section.text for section in enhanced_card_sections(row)
        )
        yield Lead("private card", digest, start, end,
                   f"{row['paraphrase']} {pointers} {enhanced}".strip(),
                   topics, label,
                   record_digest=card_record(row).content_digest)


def list_of_rows(value: object) -> list[dict[str, object]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def list_of_strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _summary_leads(root: Path, documents: Documents) -> Iterator[Lead]:
    parent = root / "knowledge" / "summaries"
    if parent.parent.is_symlink() or parent.is_symlink() or not parent.is_dir():
        return
    for folder in sorted(parent.iterdir()):
        if folder.name not in documents or folder.is_symlink() or not folder.is_dir():
            continue
        for leaf in sorted(folder.glob("pages-*-*")):
            meta, prose = leaf / "meta.json", leaf / "summary.md"
            if leaf.is_symlink() or meta.is_symlink() or prose.is_symlink():
                continue
            try:
                if any(not p.is_file() or p.stat().st_size > 65536 for p in (meta, prose)):
                    continue
                data = json.loads(meta.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or data.get("sha256") != folder.name:
                    continue
                first, last = data["page_range"]
                if type(first) is not int or type(last) is not int or leaf.name != f"pages-{first}-{last}":
                    continue
                text = re.sub(r"<!--.*?-->", "", prose.read_text(encoding="utf-8"), flags=re.S)
                yield Lead("promoted summary", folder.name, first, last, text)
            except (OSError, KeyError, ValueError, TypeError):
                continue


def _canonical(repo: Repo, documents: Documents, wanted: set[str], unit: str | None,
               source: str | None, scoped: bool) -> Iterator[Lead]:
    yield from _summary_leads(repo.root, documents)
    notes = comparable_notes(repo)
    retired = {
        (ref.get("note_id"), ref.get("claim_id"), ref.get("claim_sha256"))
        for note in notes for claim in list_of_rows(note.meta.get("claims"))
        if claim.get("claim_sha256") == claim_digest(claim)
        and isinstance(ref := claim.get("supersedes_claim"), dict)
    }
    for note in notes:
        if note.meta.get("superseded_by"):
            continue
        binding = note.meta.get("material_analysis")
        if isinstance(binding, dict) and not note.meta.get("claims"):
            digest = str(binding.get("recorded_source_digest", "")).removeprefix("sha256:")
            span = binding.get("inspected_range")
            if (digest in documents and isinstance(span, dict) and type(span.get("start")) is int
                    and type(span.get("end")) is int):
                yield Lead("saved note", digest, span["start"], span["end"],
                           str(note.meta.get("title", "")) + " " + note.body[:900], (), note.id)
        for claim in list_of_rows(note.meta.get("claims")):
            if (note.id, claim.get("claim_id"), claim.get("claim_sha256")) in retired:
                continue
            if claim.get("claim_sha256") != claim_digest(claim):
                continue
            anchors = claim_anchors(claim)
            if not anchors or not all(str(a.get("material_sha256")).removeprefix("sha256:")
                                      in documents for a in anchors):
                continue
            status = claim_status(note.meta, claim, [check_anchor_live(repo, a) for a in anchors])
            if (status["material_freshness"] != "current" or status["source_identity"] != "registered-member"
                    or status["anchor_verification"] == "mismatch"):
                continue
            text = " · ".join(str(claim.get(k) or "") for k in ("statement", "conditions", "limitations"))
            for anchor in anchors:
                loc = anchor.get("locator")
                if not isinstance(loc, Mapping):
                    continue
                start = loc.get("page_start", loc.get("page"))
                end = loc.get("page_end") or start
                if type(start) is int and type(end) is int:
                    yield Lead("claim", str(anchor["material_sha256"]).removeprefix("sha256:"), start, end,
                               text, (), f"{note.id} {status['scientific_support']}")
    for dossier in repo.unit_material_syntheses.values():
        uid = dossier.get("unit_id")
        if not isinstance(uid, str) or dossier.get("status") != "approved" or (unit and uid != unit):
            continue
        current = None
        for row in list_of_rows(dossier.get("route_assessments")):
            if row.get("review_status") != "deep-reviewed" or (source and row.get("source_id") != source):
                continue
            for evidence in list_of_rows(row.get("evidence")):
                sha = str(evidence.get("checksum")).removeprefix("sha256:")
                if sha not in documents:
                    continue
                match = re.search(r"\bpdf pp?\.\s*(\d+)(?:[-–](\d+))?\s*$", str(evidence.get("locator")), re.I)
                if not match:
                    continue
                text = str(evidence.get("note", ""))
                if not scoped:
                    text += " · " + " · ".join(str(row.get(k, "")) for k in (
                        "best_for", "assumptions", "limitations", "contribution", "notation"))
                if not terms(text) & wanted:
                    continue
                if current is None:
                    current = material_synthesis_freshness(repo.root, uid, dossier, repo=repo)["status"] == "current"
                if current:
                    yield Lead("approved dossier", sha, int(match[1]), int(match[2] or match[1]),
                               text, (), f"{uid} {row['route_id']}")


def _semantic(
    query: str, leads: list[Lead], *, repo_root: Path | None
) -> list[float]:
    """Hybrid comparison split by authorization boundary.

    Canonical claim leads use the transient public batch cache; private card
    leads use the owner-only persistent private record path with the trusted
    store/profile partition, never the shared public query cache.  The query
    vector itself is always a transient public embedding.
    """
    from learning_os.store.materials.embedding_cache import (
        EmbeddingItem,
        EmbeddingRequestError,
    )
    from learning_os.store.materials.semantic_model import ModelUnavailable, model_dir
    from learning_os.store.materials.semantic_runtime import (
        RuntimeUnavailable,
        embed_batch,
        embed_private_records,
        query_embedder,
    )

    try:
        encoder = query_embedder(model_dir())
        query_vector = embed_batch(
            encoder, ["query: " + query], field="query"
        )[0]
    except (OSError, ModelUnavailable, RuntimeUnavailable, ImportError, EmbeddingRequestError):
        return []
    if not leads:
        return []
    sims = [0.0] * len(leads)
    canonical_idx = [
        index for index, lead in enumerate(leads) if lead.origin != "private card"
    ]
    private_idx = [
        index for index, lead in enumerate(leads) if lead.origin == "private card"
    ]
    try:
        if canonical_idx:
            canonical_vectors = embed_batch(
                encoder,
                ["passage: " + leads[i].text[:480] for i in canonical_idx],
                field="signpost",
            )
            for row, index in zip(canonical_vectors, canonical_idx, strict=True):
                sims[index] = float(row @ query_vector)
    except (OSError, RuntimeUnavailable, ImportError, EmbeddingRequestError):
        pass
    if private_idx and repo_root is not None:
        items: list[EmbeddingItem] = []
        for index in private_idx:
            lead = leads[index]
            digest = lead.record_digest or hashlib.sha256(
                f"{lead.sha}:{lead.start}:{lead.end}:{lead.text}".encode()
            ).hexdigest()
            items.append(EmbeddingItem(
                text=("passage: " + lead.text[:480])[:8192],
                field="card.signpost",
                record_digest=digest,
                chunk=f"{lead.sha[:12]}:{lead.start}-{lead.end}",
            ))
        try:
            outcome = embed_private_records(
                encoder, items, core_root=repo_root
            )
            for row, index in zip(outcome.vectors, private_idx, strict=True):
                sims[index] = float(row @ query_vector)
        except (OSError, RuntimeUnavailable, ImportError, EmbeddingRequestError):
            pass
    return sims


def discover(repo: Repo, documents: Documents, query: str, *, study: bool = False,
             unit: str | None = None, source: str | None = None, scoped: bool = False,
             hybrid: bool = False, limit: int = 3, cards_only: bool = False,
             hit_pages: tuple[str, ...] = ()) -> list[str]:
    """Owned T1 unified ranking (BM25F/bigram + field-split dense S2).

    Replaces the old tiny-pool lexical scorer and lexical-shortlist semantic
    comparison.  The dense channel is used for hybrid requests and authorized
    study traffic; private cards remain study-only and are read from the
    owner-only store with the trusted partition.
    """
    _ = hit_pages
    if not documents:
        return []
    from learning_os.derive.search.t1_ranking import rank_records

    dense = hybrid or study
    try:
        outcome = rank_records(
            repo,
            documents,
            query,
            study=study,
            cards_only=cards_only,
            unit=unit,
            source=source,
            scoped=scoped,
            hybrid=dense,
            limit=limit,
        )
    except (OSError, ReadingStoreError):
        return ["Private cards unavailable."] if study else []
    lines: list[str] = []
    for record in outcome.leads:
        title_source = (
            Path(documents[record.sha][0]).stem
            if record.sha in documents else record.title
        )
        title = cut(title_source, 42)
        if record.handle and record.end >= record.start >= 1:
            lines.append(
                f"{record.display_origin} {cut(record.label, 85)} · {title}"
                f"{' › ' + cut(record.section_title, 60) if record.section_title else ''}"
                f" · only pp. {record.start}–{record.end} of {record.total_pages or '?'}"
                f" · {record.handle} · {cut(record.reasons, 75)}"
                f" · {cut(record.excerpt, 190)}"
            )
        else:
            lines.append(
                f"{record.display_origin} {cut(record.label, 85)} · {title}"
                f"{' › ' + cut(record.section_title, 60) if record.section_title else ''}"
                f" · {cut(record.reasons, 75)} · {cut(record.excerpt, 190)}"
            )
    return lines
