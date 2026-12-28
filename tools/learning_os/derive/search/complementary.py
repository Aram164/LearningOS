"""Opt-in, bounded, structured-evidence-only complementary leads (I-5).

Post-primary selector operating solely over ``RankOutcome.pool.margin_suppressed``
from the single T1 ranking pass (zero rerunning of ranking or embeddings):
- Never loosens primary abstention (returns ``()`` whenever primary leads are empty).
- Strictly refuses score/similarity-only extras: every admitted item MUST carry a
  machine-checkable structured linkage to a primary lead (card supersedes / active
  canonical relation, shared claim evidence, II-3 authoritative registered work or
  explicitly typed source collection, or shared canonical concept across distinct
  record origins).
- Hard-bounded to at most ``MAX_COMPLEMENTARY_LEADS = 2`` deterministic prose-free
  items with exact enum labels ``complementary | prior_reasoning | perspective``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from learning_os.derive.search.t1_ranking import RankedRecord, RankOutcome, UnifiedRecord
from learning_os.domain.snapshot import Repo
from learning_os.store.materials.reading_cards import ReadingStore, ReadingStoreError
from learning_os.store.materials.registry import (
    MaterialIdentity,
    build_material_identity_index,
    same_intellectual_work,
    same_source_collection,
)

MAX_COMPLEMENTARY_LEADS = 2

ComplementaryLabel = Literal["complementary", "prior_reasoning", "perspective"]

_PERSPECTIVE_REL_TYPES = frozenset({
    "contrasts_with",
    "alternative_proof",
    "counterexample",
    "contradicts",
    "distinguishes",
})

_LINK_PRIORITY: Mapping[str, int] = {
    "card_supersedes": 0,
    "shared_claim_evidence": 1,
    "canonical_relation": 2,
    "shared_registered_work": 3,
    "shared_concept_distinct_origin": 4,
    "shared_source_collection": 5,
}


@dataclass(frozen=True)
class ComplementaryBasis:
    relation: str
    via_lead_id: str
    shared_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "relation": self.relation,
            "via_lead_id": self.via_lead_id,
            "shared_ids": list(self.shared_ids),
        }


@dataclass(frozen=True)
class ComplementaryLead:
    id: str
    origin: str
    version: int | None
    source_sha256: str | None
    handle: str | None
    start: int | None
    end: int | None
    section: int
    label: ComplementaryLabel
    basis: ComplementaryBasis
    review: str
    coverage_evidence: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "origin": self.origin,
            "version": self.version,
            "source_sha256": self.source_sha256,
            "handle": self.handle,
            "start": self.start,
            "end": self.end,
            "section": self.section,
            "label": self.label,
            "basis": self.basis.to_dict(),
            "review": self.review,
            "coverage_evidence": False,
        }


def _active_concept_relations(repo: Repo) -> dict[tuple[str, str], set[str]]:
    rel_map: dict[tuple[str, str], set[str]] = {}
    for row in repo.relations:
        if not isinstance(row, Mapping):
            continue
        if row.get("status", "active") in ("retracted", "vetoed"):
            continue
        u, v = row.get("from"), row.get("to")
        if not isinstance(u, str) or not isinstance(v, str) or u == v:
            continue
        rtype = str(row.get("type") or row.get("kind") or "related").strip().lower()
        pair = (u, v) if u < v else (v, u)
        rel_map.setdefault(pair, set()).add(rtype)
    return rel_map


def _load_card_claim_links(
    repo: Repo,
    card_ids: set[str],
) -> tuple[dict[str, set[str]], dict[str, int | None]]:
    """Return ``(card_id -> referenced note_ids, card_id -> supersedes_version)``."""
    if not card_ids:
        return {}, {}
    claim_notes: dict[str, set[str]] = {}
    supersedes_map: dict[str, int | None] = {}
    try:
        store = ReadingStore(repo.root)
        with store.locked(create=False) as exists:
            rows = store.all_cards() if exists else []
    except (OSError, ReadingStoreError):
        return {}, {}
    for row in rows:
        cid = str(row.get("card") or "")
        if cid not in card_ids:
            continue
        raw_sup = row.get("supersedes")
        supersedes_map[cid] = (
            int(raw_sup) if isinstance(raw_sup, int) and not isinstance(raw_sup, bool) else None
        )
        raw_claims = row.get("claims")
        if isinstance(raw_claims, list):
            targets = {
                str(item["note_id"])
                for item in raw_claims
                if isinstance(item, Mapping) and isinstance(item.get("note_id"), str) and item["note_id"]
            }
            if targets:
                claim_notes[cid] = targets
    return claim_notes, supersedes_map


def _note_claim_anchor_sources(repo: Repo, note_id: str) -> set[str]:
    note = repo.notes.get(note_id)
    if note is None:
        return set()
    sources: set[str] = set()
    raw_claims = note.meta.get("claims")
    if isinstance(raw_claims, list):
        for cl in raw_claims:
            if not isinstance(cl, Mapping):
                continue
            anchors = cl.get("evidence_anchors")
            if isinstance(anchors, list):
                for anc in anchors:
                    if isinstance(anc, Mapping) and isinstance(anc.get("source_id"), str):
                        sources.add(str(anc["source_id"]))
    raw_refs = note.meta.get("claim_refs")
    if isinstance(raw_refs, list):
        for ref in raw_refs:
            if isinstance(ref, Mapping) and isinstance(ref.get("note_id"), str):
                sources.add(f"ref:{ref['note_id']}")
    return sources


def _match_structured_linkage(
    cand: RankedRecord,
    cand_rec: UnifiedRecord,
    lead: RankedRecord,
    lead_rec: UnifiedRecord,
    *,
    repo: Repo,
    identities: Mapping[str, MaterialIdentity],
    rel_map: Mapping[tuple[str, str], set[str]],
    card_claim_notes: Mapping[str, set[str]],
    card_supersedes: Mapping[str, int | None],
) -> tuple[ComplementaryLabel, ComplementaryBasis] | None:
    """Evaluate machine-checkable structured linkage between one candidate and one primary lead."""
    # 1. Card supersedes / prior revision lineage
    if (
        cand.origin == "private_card"
        and lead.origin == "private_card"
        and cand.sha
        and cand.sha == lead.sha
        and (card_supersedes.get(cand.id) is not None or card_supersedes.get(lead.id) is not None)
    ):
        return (
            "prior_reasoning",
            ComplementaryBasis(
                relation="card_supersedes",
                via_lead_id=lead.id,
                shared_ids=(cand.sha[:12],),
            ),
        )

    # 2. Shared claim evidence (inline card claim -> canonical note, or shared canonical claim source)
    if lead.id in card_claim_notes.get(cand.id, set()):
        return (
            "prior_reasoning",
            ComplementaryBasis(
                relation="shared_claim_evidence",
                via_lead_id=lead.id,
                shared_ids=(lead.id,),
            ),
        )
    if cand.id in card_claim_notes.get(lead.id, set()):
        return (
            "complementary",
            ComplementaryBasis(
                relation="shared_claim_evidence",
                via_lead_id=lead.id,
                shared_ids=(cand.id,),
            ),
        )
    cand_claim_srcs = _note_claim_anchor_sources(repo, cand.id)
    lead_claim_srcs = _note_claim_anchor_sources(repo, lead.id)
    shared_claim_srcs = sorted(cand_claim_srcs & lead_claim_srcs)
    if shared_claim_srcs:
        return (
            "complementary",
            ComplementaryBasis(
                relation="shared_claim_evidence",
                via_lead_id=lead.id,
                shared_ids=tuple(shared_claim_srcs[:4]),
            ),
        )

    # 3. Active canonical relation connecting concepts of cand and lead
    matched_rel_ids: list[str] = []
    has_perspective = False
    for ca in sorted(set(cand_rec.concepts)):
        for cb in sorted(set(lead_rec.concepts)):
            if ca == cb:
                continue
            pair = (ca, cb) if ca < cb else (cb, ca)
            rtypes = rel_map.get(pair)
            if rtypes:
                matched_rel_ids.append(f"{ca}->{cb}")
                if rtypes & _PERSPECTIVE_REL_TYPES:
                    has_perspective = True
    if matched_rel_ids:
        return (
            "perspective" if has_perspective else "complementary",
            ComplementaryBasis(
                relation="canonical_relation",
                via_lead_id=lead.id,
                shared_ids=tuple(matched_rel_ids[:4]),
            ),
        )

    # 4. II-3 Authoritative registered work (distinct non-overlapping page range or section)
    id_cand = identities.get(cand.sha) if cand.sha else None
    id_lead = identities.get(lead.sha) if lead.sha else None
    if id_cand is not None and id_lead is not None:
        non_overlapping = (
            cand.end < lead.start
            or cand.start > lead.end
            or cand.sha != lead.sha
            or cand.section_index != lead.section_index
        )
        if same_intellectual_work(id_cand, id_lead) and non_overlapping:
            work_ref = id_cand.work_key or id_lead.work_key or cand.sha[:12]
            return (
                "complementary",
                ComplementaryBasis(
                    relation="shared_registered_work",
                    via_lead_id=lead.id,
                    shared_ids=(work_ref,),
                ),
            )

    # 5. Shared canonical concept across distinct record origins
    shared_concepts = sorted(set(cand_rec.concepts) & set(lead_rec.concepts))
    if shared_concepts and cand.origin != lead.origin:
        return (
            "perspective",
            ComplementaryBasis(
                relation="shared_concept_distinct_origin",
                via_lead_id=lead.id,
                shared_ids=tuple(shared_concepts[:4]),
            ),
        )

    # 6. Typed folder source collection (explicitly typed; never misrepresented as work equivalence!)
    if (
        id_cand is not None
        and id_lead is not None
        and same_source_collection(id_cand, id_lead)
        and cand.sha != lead.sha
    ):
        shared_cols = sorted(set(id_cand.collection_ids) & set(id_lead.collection_ids))
        return (
            "complementary",
            ComplementaryBasis(
                relation="shared_source_collection",
                via_lead_id=lead.id,
                shared_ids=tuple(shared_cols[:2]),
            ),
        )

    return None


def select_complementary_leads(
    repo: Repo,
    documents: Mapping[str, tuple[str, int]],
    outcome: RankOutcome,
    *,
    limit: int = MAX_COMPLEMENTARY_LEADS,
    identities: Mapping[str, MaterialIdentity] | None = None,
) -> tuple[ComplementaryLead, ...]:
    """Select at most ``2`` structured-evidence complementary leads from ``margin_suppressed``."""
    if not outcome.leads or outcome.pool is None or not outcome.pool.margin_suppressed:
        return ()
    capped = max(1, min(MAX_COMPLEMENTARY_LEADS, limit))
    ident_map = (
        identities
        if identities is not None
        else build_material_identity_index(repo, documents)
    )
    rel_map = _active_concept_relations(repo)
    relevant_card_ids = {
        r.id for r in (*outcome.leads, *outcome.pool.margin_suppressed)
        if r.origin == "private_card"
    }
    card_claim_notes, card_supersedes = _load_card_claim_links(repo, relevant_card_ids)

    admitted: list[tuple[float, int, str, ComplementaryLead]] = []
    for cand in outcome.pool.margin_suppressed:
        cand_entry = outcome.pool.by_id.get(cand.id)
        if cand_entry is None:
            continue
        best_match: tuple[int, ComplementaryLabel, ComplementaryBasis] | None = None
        for lead in outcome.leads:
            lead_entry = outcome.pool.by_id.get(lead.id)
            if lead_entry is None:
                continue
            matched = _match_structured_linkage(
                cand,
                cand_entry.record,
                lead,
                lead_entry.record,
                repo=repo,
                identities=ident_map,
                rel_map=rel_map,
                card_claim_notes=card_claim_notes,
                card_supersedes=card_supersedes,
            )
            if matched is None:
                continue
            label, basis = matched
            prio = _LINK_PRIORITY.get(basis.relation, 99)
            if best_match is None or prio < best_match[0]:
                best_match = (prio, label, basis)
        if best_match is None:
            continue
        prio, label, basis = best_match
        item = ComplementaryLead(
            id=cand.id,
            origin=cand.origin,
            version=cand.version,
            source_sha256=cand.sha or None,
            handle=cand.handle or None,
            start=cand.start or None,
            end=cand.end or None,
            section=cand.section_index,
            label=label,
            basis=basis,
            review="unreviewed" if cand.origin == "private_card" else "lead",
            coverage_evidence=False,
        )
        admitted.append((-cand.score, prio, cand.id, item))

    admitted.sort(key=lambda row: (row[0], row[1], row[2]))
    return tuple(row[3] for row in admitted[:capped])


__all__ = [
    "ComplementaryBasis",
    "ComplementaryLabel",
    "ComplementaryLead",
    "MAX_COMPLEMENTARY_LEADS",
    "select_complementary_leads",
]
