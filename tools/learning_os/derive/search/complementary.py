"""Opt-in, bounded, structured-evidence-only complementary leads (I-5).

Post-primary selector operating solely over ``RankOutcome.pool.margin_suppressed``
from the single T1 ranking pass (zero rerunning of ranking or embeddings):
- Never loosens primary abstention (returns ``()`` whenever primary leads are empty).
- Strictly refuses score/similarity-only extras: every admitted item MUST carry a
  machine-checkable structured linkage to a primary lead (shared claim evidence, an
  active canonical relation, II-3 authoritative registered work, or a shared canonical
  concept across distinct record origins). Sitting in the same source folder is not
  linkage, and neither is a crosswalk note that indexes a whole course.
- Hard-bounded to at most ``MAX_COMPLEMENTARY_LEADS = 2`` deterministic prose-free
  items with exact enum labels ``complementary | prior_reasoning | perspective``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from learning_os.derive.search.associative import CROSSWALK_WIRING_IDS
from learning_os.derive.search.t1_ranking import RankedRecord, RankOutcome, UnifiedRecord
from learning_os.domain.note_claims import anchor_digest, claim_digest
from learning_os.domain.snapshot import Repo
from learning_os.store.materials.reading_cards import ReadingStore, ReadingStoreError
from learning_os.store.materials.registry import (
    MaterialIdentity,
    build_material_identity_index,
    same_intellectual_work,
)

MAX_COMPLEMENTARY_LEADS = 2

ComplementaryLabel = Literal["complementary", "prior_reasoning", "perspective"]

# ``type`` as spelled in ``system/schema/concept-relations.schema.json``.
_PERSPECTIVE_REL_TYPE = "contrasts-with"

_LINK_PRIORITY: Mapping[str, int] = {
    "shared_claim_evidence": 0,
    "canonical_relation": 1,
    "shared_registered_work": 2,
    "shared_concept_distinct_origin": 3,
}

ConceptRelation = tuple[str, str, str]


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


def _active_concept_relations(repo: Repo) -> dict[tuple[str, str], set[ConceptRelation]]:
    """Active relations as stored ``(from, type, to)``, keyed by unordered concept pair."""
    rel_map: dict[tuple[str, str], set[ConceptRelation]] = {}
    for row in repo.relations:
        if not isinstance(row, Mapping):
            continue
        if row.get("status", "active") in ("retracted", "vetoed"):
            continue
        u, v = row.get("from"), row.get("to")
        if not isinstance(u, str) or not isinstance(v, str) or u == v:
            continue
        pair = (u, v) if u < v else (v, u)
        rel_map.setdefault(pair, set()).add((u, str(row.get("type")), v))
    return rel_map


def _load_card_claim_links(
    repo: Repo, card_ids: set[str], rows: Sequence[Mapping[str, object]] | None,
) -> dict[str, set[str]]:
    """Only explicit references pinned to the current note revision are usable."""
    from learning_os.derive.claims_advisory import note_content_sha256

    if not card_ids:
        return {}
    if rows is None:
        try:
            store = ReadingStore(repo.root)
            with store.locked(create=False) as exists:
                rows = store.all_cards() if exists else []
        except (OSError, ReadingStoreError):
            return {}
    result: dict[str, set[str]] = {}
    seen: set[str] = set()
    for row in rows:
        cid = str(row.get("card") or "")
        if cid not in card_ids:
            continue
        if cid in seen:
            result.pop(cid, None)
            continue
        seen.add(cid)
        claims = row.get("claims")
        if not isinstance(claims, list):
            continue
        for claim in claims:
            if not isinstance(claim, Mapping):
                continue
            target = str(claim.get("note_id") or "")
            note = repo.notes.get(target)
            pin = str(claim.get("source_sha256") or "").removeprefix("sha256:")
            if (note and not note.meta.get("superseded_by") and pin
                    and note_content_sha256(repo, target) == "sha256:" + pin):
                result.setdefault(cid, set()).add(target)
    return result


def _note_claim_anchors(repo: Repo, note_id: str) -> set[str]:
    from learning_os.derive.claim_epistemics import ClaimEvidenceError, reverify_anchor

    note = repo.notes.get(note_id)
    if note is None or note.meta.get("superseded_by"):
        return set()
    claims = note.meta.get("claims")
    if not isinstance(claims, list):
        return set()
    anchors: set[str] = set()
    seen: set[str] = set()
    for claim in claims:
        if not isinstance(claim, Mapping):
            return set()
        key = str(claim.get("claim_id") or "")
        if not key or key in seen:
            return set()
        seen.add(key)
        evidence = claim.get("evidence_anchors")
        if not isinstance(evidence, list) or not evidence:
            continue
        try:
            if claim.get("claim_sha256") != claim_digest(claim):
                continue
            verified: set[str] = set()
            for item in evidence:
                if not isinstance(item, Mapping) or item.get("anchor_sha256") != anchor_digest(item):
                    break
                reverify_anchor(repo, item)
                verified.add(str(item["anchor_sha256"]))
            else:
                anchors.update(verified)
        except (ClaimEvidenceError, KeyError, TypeError, ValueError, OSError):
            continue
    return anchors


def _match_structured_linkage(
    cand: RankedRecord,
    cand_rec: UnifiedRecord,
    lead: RankedRecord,
    lead_rec: UnifiedRecord,
    *,
    repo: Repo,
    identities: Mapping[str, MaterialIdentity],
    rel_map: Mapping[tuple[str, str], set[ConceptRelation]],
    card_claim_notes: Mapping[str, set[str]],
) -> tuple[ComplementaryLabel, ComplementaryBasis] | None:
    """Evaluate machine-checkable structured linkage between one candidate and one primary lead."""
    # 1. Shared claim evidence (inline card claim -> canonical note, or shared verified evidence anchor)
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
    cand_claim_srcs = _note_claim_anchors(repo, cand.id)
    lead_claim_srcs = _note_claim_anchors(repo, lead.id)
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

    # 2. Active canonical relation connecting concepts of cand and lead; a contrast is
    # listed first because it decides the label
    relations = sorted(
        {
            rel
            for ca in cand_rec.concepts
            for cb in lead_rec.concepts
            for rel in rel_map.get((ca, cb) if ca < cb else (cb, ca), ())
        },
        key=lambda rel: (rel[1] != _PERSPECTIVE_REL_TYPE, rel),
    )
    if relations:
        return (
            "perspective" if relations[0][1] == _PERSPECTIVE_REL_TYPE else "complementary",
            ComplementaryBasis(
                relation="canonical_relation",
                via_lead_id=lead.id,
                shared_ids=tuple(f"{u} --[{rtype}]--> {v}" for u, rtype, v in relations[:4]),
            ),
        )

    # 3. II-3 Authoritative registered work (distinct non-overlapping page range or section)
    id_cand = identities.get(cand.sha) if cand.sha else None
    id_lead = identities.get(lead.sha) if lead.sha else None
    if id_cand is not None and id_lead is not None:
        non_overlapping = (
            cand.end < lead.start
            or cand.start > lead.end
            or cand.sha != lead.sha
            or cand.section_index != lead.section_index
        )
        if (same_intellectual_work(id_cand, id_lead) and non_overlapping
                and set(cand_rec.concepts).intersection(lead_rec.concepts)):
            work_ref = id_cand.work_key or id_lead.work_key or cand.sha[:12]
            return (
                "complementary",
                ComplementaryBasis(
                    relation="shared_registered_work",
                    via_lead_id=lead.id,
                    shared_ids=(work_ref,),
                ),
            )

    # 4. Shared canonical concept across distinct record origins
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

    return None


def select_complementary_leads(
    repo: Repo,
    documents: Mapping[str, tuple[str, int]],
    outcome: RankOutcome,
    *,
    limit: int = MAX_COMPLEMENTARY_LEADS,
    card_rows: Sequence[Mapping[str, object]] | None = None,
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
    card_claim_notes = _load_card_claim_links(repo, relevant_card_ids, card_rows)

    admitted: list[tuple[float, int, str, ComplementaryLead]] = []
    for cand in outcome.pool.margin_suppressed:
        cand_entry = outcome.pool.by_id.get(cand.id)
        if cand_entry is None or cand.id in CROSSWALK_WIRING_IDS:
            continue
        best_match: tuple[int, ComplementaryLabel, ComplementaryBasis] | None = None
        for lead in outcome.leads:
            lead_entry = outcome.pool.by_id.get(lead.id)
            if lead_entry is None or lead.id in CROSSWALK_WIRING_IDS:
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
