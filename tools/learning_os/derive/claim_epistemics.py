"""Claim evidence checks and the seven independent epistemic dimensions (R2).

The dimensions never collapse into one ``verified`` flag:

1. ``source_identity``      registered source membership of the pinned file
2. ``material_freshness``   live bytes and inventory against the pinned digest
3. ``anchor_verification``  mechanical token matching on the pinned page
4. ``scientific_support``   the latest applicable judgment, and who made it
5. ``semantic_review``      the note's human review state
6. ``authorship``           who wrote the note body
7. ``learner_competence``   deliberately absent: claim review never awards mastery

Live checks read materials through the shared single-read verifier
(``store/materials/evidence_verify.py``); nothing here writes.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from learning_os.derive.retention import comparable_notes
from learning_os.domain import note_claims as claim_rules
from learning_os.domain.practice import PRACTICE_ROLES
from learning_os.domain.snapshot import Repo
from learning_os.store.materials.evidence_verify import (
    EvidenceVerifyError,
    manifest_freshness_status,
    read_pinned_material,
    verify_pdf_evidence,
)

#: Severity order per dimension, best first, for aggregating several anchors.
_IDENTITY_ORDER = ("registered-member", "unregistered", "mismatch")
_FRESHNESS_ORDER = ("current", "unavailable", "stale", "missing")
_ANCHOR_ORDER = ("text-matched", "page-token-matched", "table-tokens-matched",
                 "unverified", "mismatch")


class ClaimEvidenceError(Exception):
    """A canonical anchor that cannot be admitted, with the verifier's reason."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def iso_utc(moment: dt.datetime) -> str:
    utc = moment.astimezone(dt.UTC) if moment.tzinfo else moment.replace(tzinfo=dt.UTC)
    return utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def anchor_spec(anchor: Mapping[str, object]) -> dict[str, object]:
    """The verifier input that reproduces a stored anchor's locator and evidence."""
    locator = anchor.get("locator")
    evidence = anchor.get("evidence")
    locator = locator if isinstance(locator, Mapping) else {}
    evidence = evidence if isinstance(evidence, Mapping) else {}
    kind = anchor.get("evidence_type")
    if kind == "text-quote":
        return {"page_start": locator.get("page_start"), "page_end": locator.get("page_end"),
                "exact_quote": evidence.get("exact_quote")}
    spec: dict[str, object] = {"page": locator.get("page")}
    spec.update({key: value for key, value in evidence.items()})
    return spec


def build_anchor(
    repo: Repo,
    *,
    source_id: str,
    material_relpath: str,
    evidence_type: str,
    spec: Mapping[str, object],
    checked_at: str,
    expected_sha256: str | None = None,
    require_current: bool = True,
) -> dict[str, object]:
    """Verify one piece of primary evidence and return its canonical anchor.

    Reads the material once, checks source membership, the digest, the
    inventory and the mechanical match on the pinned page. ``current``
    inventory freshness is required for admission: a promotion never pins
    bytes the materials inventory does not vouch for.
    """
    if evidence_type not in claim_rules.EVIDENCE_STATUS:
        raise ClaimEvidenceError(
            "evidence-type", f"evidence_type {evidence_type!r} is not a canonical evidence type "
            f"({', '.join(claim_rules.EVIDENCE_STATUS)})")
    try:
        pinned = read_pinned_material(
            repo, source_id=source_id, material_relpath=material_relpath,
            expected_sha256=expected_sha256)
        status, locator, evidence, extractor = verify_pdf_evidence(
            pinned.content, evidence_type=evidence_type, spec=spec)
    except EvidenceVerifyError as exc:
        raise ClaimEvidenceError(exc.reason, exc.message) from exc
    if require_current and pinned.manifest_status != "current":
        raise ClaimEvidenceError(
            "material-not-current",
            f"{pinned.canonical_relpath} is {pinned.manifest_status} against "
            "records/materials-manifest.yaml; a claim pins only inventoried current bytes "
            "(sync the inventory with materials-manifest-sync first)")
    digest = claim_rules.anchor_identity_digest(
        source_id=source_id, material_sha256=pinned.sha256,
        evidence_type=evidence_type,
        normalization_version=claim_rules.NORMALIZATION_VERSION,
        locator=locator, evidence=evidence)
    return {
        "anchor_id": claim_rules.anchor_id_for(digest),
        "anchor_sha256": digest,
        "source_id": source_id,
        "material_relpath": pinned.canonical_relpath,
        "material_sha256": pinned.sha256,
        "evidence_type": evidence_type,
        "normalization_version": claim_rules.NORMALIZATION_VERSION,
        "locator": locator,
        "evidence": evidence,
        "admission_verification": {"status": status, "extractor": extractor,
                                   "checked_at": checked_at},
    }


def reverify_anchor(repo: Repo, anchor: Mapping[str, object]) -> dict[str, object]:
    """Refuse unless the pinned evidence still holds byte for byte right now.

    Used at every canonical write that carries an anchor: what was approved
    at prepare must still be true at commit. Returns the verifier's own
    ``{status, extractor}`` for this anchor, so a writer can store the
    server's admission record instead of the caller's.
    """
    rebuilt = build_anchor(
        repo, source_id=str(anchor.get("source_id")),
        material_relpath=str(anchor.get("material_relpath")),
        evidence_type=str(anchor.get("evidence_type")),
        spec=anchor_spec(anchor), checked_at="",
        expected_sha256=str(anchor.get("material_sha256")))
    for field in ("anchor_sha256", "material_relpath", "locator", "evidence"):
        if rebuilt[field] != anchor.get(field):
            raise ClaimEvidenceError(
                "anchor-mismatch",
                f"anchor {anchor.get('anchor_id')}: live verification yields a different "
                f"{field}; the pinned evidence no longer matches the material")
    stored = anchor.get("admission_verification")
    status = stored.get("status") if isinstance(stored, Mapping) else None
    record = rebuilt["admission_verification"]
    assert isinstance(record, dict)
    if status != record["status"]:
        raise ClaimEvidenceError(
            "anchor-mismatch", f"anchor {anchor.get('anchor_id')}: admission status differs")
    return {"status": record["status"], "extractor": record["extractor"]}


@dataclass(frozen=True)
class AnchorStatus:
    anchor_id: str
    source_identity: str
    material_freshness: str
    anchor_verification: str
    detail: str


def check_anchor_live(repo: Repo, anchor: Mapping[str, object]) -> AnchorStatus:
    """Read-only live status of one stored anchor, one dimension at a time."""
    anchor_id = str(anchor.get("anchor_id"))
    source_id = str(anchor.get("source_id"))
    if source_id not in repo.sources:
        return AnchorStatus(anchor_id, "unregistered", "unavailable", "unverified",
                            f"source {source_id} is not registered")
    try:
        pinned = read_pinned_material(
            repo, source_id=source_id,
            material_relpath=str(anchor.get("material_relpath")))
    except EvidenceVerifyError as exc:
        if exc.reason in {"source-membership-mismatch", "source-unknown"}:
            return AnchorStatus(anchor_id, "mismatch", "unavailable", "unverified", exc.message)
        freshness = "missing" if exc.reason == "material-missing" else "unavailable"
        return AnchorStatus(anchor_id, "registered-member", freshness, "unverified", exc.message)
    if pinned.sha256 != anchor.get("material_sha256"):
        return AnchorStatus(anchor_id, "registered-member", "stale", "unverified",
                            f"live bytes hash to {pinned.sha256}, not the pinned digest")
    freshness = "current" if pinned.manifest_status == "current" else (
        "stale" if pinned.manifest_status == "stale" else "unavailable")
    try:
        status, locator, evidence, _ = verify_pdf_evidence(
            pinned.content, evidence_type=str(anchor.get("evidence_type")),
            spec=anchor_spec(anchor))
    except EvidenceVerifyError as exc:
        return AnchorStatus(anchor_id, "registered-member", freshness, "mismatch", exc.message)
    if locator != anchor.get("locator") or evidence != anchor.get("evidence"):
        return AnchorStatus(anchor_id, "registered-member", freshness, "mismatch",
                            "live verification normalizes the evidence differently")
    detail = ("token presence only: the value appears on the page; its table, row "
              "and column are not established mechanically") if status == "table-tokens-matched" else ""
    return AnchorStatus(anchor_id, "registered-member", freshness, status, detail)


def inventory_freshness(repo: Repo, anchor: Mapping[str, object]) -> str:
    """Freshness from the canonical materials inventory alone (no material read).

    The manifest projection uses this so a publication stays a function of
    Core's own records; live byte checks belong to claim-check and review.
    """
    status = manifest_freshness_status(
        repo, str(anchor.get("material_relpath")), str(anchor.get("material_sha256")))
    return {"current": "current", "stale": "stale"}.get(status, "unavailable")


def _worst(values: Sequence[str], order: Sequence[str]) -> str:
    ranked = [order.index(value) for value in values if value in order]
    return order[max(ranked)] if ranked else order[-1]


def claim_status(
    meta: Mapping[str, object],
    claim: Mapping[str, object],
    anchor_statuses: Sequence[AnchorStatus] | None = None,
    *,
    freshness: Sequence[str] | None = None,
) -> dict[str, object]:
    """The seven dimensions for one claim (learner competence is never derived).

    With ``anchor_statuses`` the first three dimensions are live; without
    them they come from the admission record and the given inventory
    ``freshness`` values.
    """
    anchors = claim_rules.claim_anchors(claim)
    if anchor_statuses is not None:
        identity = _worst([s.source_identity for s in anchor_statuses], _IDENTITY_ORDER)
        fresh = _worst([s.material_freshness for s in anchor_statuses], _FRESHNESS_ORDER)
        verification = _worst([s.anchor_verification for s in anchor_statuses], _ANCHOR_ORDER)
    else:
        identity = "registered-member"
        fresh = _worst(list(freshness or []), _FRESHNESS_ORDER)
        admission = [anchor.get("admission_verification") for anchor in anchors]
        verification = _worst([
            str(item.get("status")) if isinstance(item, Mapping) else "unverified"
            for item in admission], _ANCHOR_ORDER)
    verdict, assessor = claim_rules.scientific_support(claim)
    stale = [item.get("assessment_id") for item in claim_rules.assessments(claim)
             if not claim_rules.assessment_applicable(item, claim)]
    human = claim_rules.latest_applicable(claim, "human")
    agent = claim_rules.latest_applicable(claim, "agent")
    return {
        "source_identity": identity,
        "material_freshness": fresh,
        "anchor_verification": verification,
        "scientific_support": verdict,
        "assessor_kind": assessor,
        "semantic_review": claim_rules.semantic_review_display(meta),
        "authorship": meta.get("authorship"),
        "stale_assessment_ids": stale,
        "latest_human_assessment": dict(human) if human else None,
        "latest_agent_assessment": dict(agent) if agent else None,
    }


ClaimKey = tuple[str, str]


@dataclass(frozen=True)
class ClaimLifecycle:
    owners: dict[str, str]
    superseded: set[ClaimKey]
    pins: dict[ClaimKey, str]

    def status(self, key: ClaimKey) -> str:
        owner = self.owners.get(key[0], "unknown")
        if owner != "current":
            return owner
        if key in self.superseded:
            return "superseded-claim"
        return "ambiguous" if self.pins.get(key) == "cyclic" else "current"


def claim_lifecycle(repo: Repo) -> ClaimLifecycle:
    """Only current owners retire knowledge. Keep all applicable links in a chain.

    Pins are immutable at admission and target pre-existing claims. Defensively
    detect cycles in imported history without guessing a winner or recursing.
    """
    eligible = {note.id for note in comparable_notes(repo)}
    owners = {
        nid: ("current" if nid in eligible else
              "deprecated" if note.meta.get("state") == "deprecated" else
              "practice" if note.meta.get("role") in PRACTICE_ROLES else "superseded")
        for nid, note in repo.notes.items()
    }
    records = {(nid, str(row["claim_id"])): row for nid, note in repo.notes.items()
               for row in claim_rules.note_claims(note.meta) if isinstance(row.get("claim_id"), str)}
    links: dict[ClaimKey, ClaimKey] = {}
    pins: dict[ClaimKey, str] = {}
    for key, row in records.items():
        pin = row.get("supersedes_claim")
        if not isinstance(pin, Mapping):
            continue
        target = (str(pin.get("note_id")), str(pin.get("claim_id")))
        digest = records.get(target, {}).get("claim_sha256")
        if not digest:
            pins[key] = "unknown"
        elif digest != pin.get("claim_sha256"):
            pins[key] = "stale"
        elif key[0] not in eligible:
            pins[key] = "historical"
        else:
            pins[key] = "applicable"
            links[key] = target
    seen: set[ClaimKey] = set()
    for start in links:
        path: dict[ClaimKey, int] = {}
        node = start
        while node in links and node not in seen and node not in path:
            path[node] = len(path)
            node = links[node]
        if node in path:
            for member in list(path)[path[node]:]:
                pins[member] = "cyclic"
        seen.update(path)
    return ClaimLifecycle(owners, {v for k, v in links.items() if pins[k] == "applicable"}, pins)
