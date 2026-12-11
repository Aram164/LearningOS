"""Admission of canonical note claims (R2): one checker for every note writer.

Not to be confused with ``app/claim_admission.py``, which admits curriculum
plan claims. Every canonical writer that can carry note ``claims`` —
``note.analysis.prepare`` / ``save`` / ``save_batch``, ``note.create`` and
``note.revise`` — admits them here, so the ownership rules hold for all of
them (R2-F02), not only for the review capability:

* the statement exists once (``domain/note_claims.claim_problems``),
* every newly pinned anchor is re-verified against live, inventoried bytes,
* no general writer adds a human judgment, rewrites or deletes a recorded
  judgment, or raises ``semantic_review`` on a note that owns claims;
  ``claim.review.record`` owns those transitions,
* only the analysis writers may declare a research origin, and it must match
  the private observation exactly (``preserves``) or cite one of its anchors
  (``derived-from``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from learning_os.derive.claim_epistemics import (
    ClaimEvidenceError,
    anchor_spec,
    build_anchor,
    iso_utc,
    reverify_anchor,
)
from learning_os.domain import note_claims as claim_rules
from learning_os.domain.failures import WriteRefused
from learning_os.domain.snapshot import Repo
from learning_os.store import observations
from learning_os.store.materials.research_store import (
    OBS_ID_RE,
    ResearchStore,
    ResearchStoreError,
)
from learning_os.store.revisions import artifact_revision

CLAIM_DRAFT_FIELDS = frozenset({
    "claim_id", "statement", "conditions", "limitations", "origin", "evidence",
    "supersedes_claim",
})
ORIGIN_DRAFT_FIELDS = frozenset({"observation_id", "relation"})
RESEARCH_ORIGIN_DRAFT_FIELDS = frozenset({
    "observation_id", "observation_record_sha256", "anchor_ids",
})
ANCHOR_DRAFT_FIELDS = frozenset({
    "source_id", "material_relpath", "evidence_type", "expected_material_sha256",
    "page_start", "page_end", "exact_quote", "page", "metric", "value_text", "unit",
    "condition", "table_label", "caption", "row_key", "column_key", "dataset",
})

Loaded = dict[str, tuple[dict[str, object], dict[str, dict[str, object]]]]


def _refuse(message: str, site: str | None = None) -> WriteRefused:
    return WriteRefused(message, site=site) if site else WriteRefused(message)


# ---------------------------------------------------------------------------
# Private research origins (read-only, shared lock, never recovers)
# ---------------------------------------------------------------------------


def load_observations(root: Path, observation_ids: Sequence[str]) -> Loaded:
    """``{obs_id: (observation, {anchor_id: anchor})}`` read under a shared lock.

    Refuses honestly when the private store is absent or holds an unresolved
    journal: a promotion cites records that exist exactly as committed.
    """
    for obs_id in observation_ids:
        if not isinstance(obs_id, str) or not OBS_ID_RE.fullmatch(obs_id):
            raise _refuse(f"research origin {obs_id!r} is not an observation id (obs-<24 hex>)")
    store = ResearchStore(root)
    out: Loaded = {}
    try:
        with store.locked(create=False, shared=True) as present:
            if not present:
                raise _refuse(
                    "the research origin cannot be verified: the private research store "
                    "is not present (research-origin-missing)")
            if store.has_pending_journal():
                raise _refuse(
                    "the private research store has an unresolved journal; run "
                    "`los research-recover` before promoting from it")
            for obs_id in observation_ids:
                observation = store.read_observation(obs_id)
                anchor_ids = observation.get("anchor_ids")
                anchors = {
                    str(anchor_id): store.read_anchor(str(anchor_id))
                    for anchor_id in (anchor_ids if isinstance(anchor_ids, list) else [])
                }
                out[obs_id] = (observation, anchors)
    except ResearchStoreError as exc:
        raise _refuse(f"the research origin does not resolve: {exc}") from exc
    return out


def complete_research_origins(root: Path, drafts: object) -> tuple[list[dict[str, object]], Loaded]:
    """Prepare-time: fill each origin's record digest and anchors from the store."""
    if not isinstance(drafts, list) or not drafts:
        raise _refuse("binding research_origins must be a non-empty list of {observation_id}")
    ids: list[str] = []
    for index, item in enumerate(drafts):
        if not isinstance(item, dict) or set(item) - RESEARCH_ORIGIN_DRAFT_FIELDS:
            raise _refuse(f"research_origins[{index}] accepts only "
                          + ", ".join(sorted(RESEARCH_ORIGIN_DRAFT_FIELDS)))
        ids.append(str(item.get("observation_id")))
    if len(set(ids)) != len(ids):
        raise _refuse("research_origins names one observation twice")
    loaded = load_observations(root, ids)
    completed: list[dict[str, object]] = []
    for item in drafts:
        obs_id = str(item["observation_id"])
        observation, anchors = loaded[obs_id]
        digest = str(observation.get("record_sha256"))
        given = item.get("observation_record_sha256")
        if given is not None and given != digest:
            raise _refuse(f"research origin {obs_id}: record digest is {digest}, not {given}")
        anchor_ids = item.get("anchor_ids") or sorted(anchors)
        if not isinstance(anchor_ids, list) or not set(anchor_ids) <= set(anchors):
            raise _refuse(f"research origin {obs_id}: anchor_ids must be anchors of that observation")
        completed.append({"observation_id": obs_id, "observation_record_sha256": digest,
                          "anchor_ids": sorted(set(anchor_ids))})
    return completed, loaded


def origin_workspaces(root: Path, binding: Mapping[str, object]) -> list[str]:
    """The one workspace every declared origin belongs to, if there is one.

    Server-derived, never supplied by the writer: a promoted analysis joins
    the workspace its observation was captured in, so a workspace-scoped
    reader can find the note without already knowing its id. A note whose
    origins span several workspaces gets no automatic membership: joining
    any one of them, or all of them, would make workspace membership an
    incidental consequence of the origins chosen. The writer retags
    deliberately through ``note.revise`` instead.
    """
    origins = binding.get("research_origins")
    if not isinstance(origins, list) or not origins:
        return []
    loaded = load_observations(
        root, [str(o.get("observation_id")) for o in origins if isinstance(o, Mapping)])
    workspaces = {str(observation.get("workspace_id"))
                  for observation, _ in loaded.values()
                  if observation.get("workspace_id")}
    return sorted(workspaces) if len(workspaces) == 1 else []


def verify_research_origins(
    root: Path, binding: Mapping[str, object], claims: Sequence[Mapping[str, object]]
) -> None:
    """Commit-time: the binding's origins and every claim origin are true now."""
    origins = binding.get("research_origins")
    claimed = [claim for claim in claims if isinstance(claim.get("origin"), Mapping)]
    if not origins:
        if claimed:
            raise _refuse("a claim names a research origin the binding does not declare")
        return
    if binding.get("resolution") != "resolved":
        raise _refuse("research origins need a resolved binding: they claim the "
                      "observation's material still is this source's registered bytes")
    if not isinstance(origins, list):
        raise _refuse("binding research_origins must be a list")
    loaded = load_observations(root, [str(o.get("observation_id")) for o in origins
                                      if isinstance(o, Mapping)])
    for origin in origins:
        if not isinstance(origin, Mapping):
            raise _refuse("binding research_origins items are objects")
        obs_id = str(origin.get("observation_id"))
        observation, anchors = loaded[obs_id]
        if observation.get("record_sha256") != origin.get("observation_record_sha256"):
            raise _refuse(f"research origin {obs_id}: the stored observation's record digest "
                          f"is {observation.get('record_sha256')}, not the one this note cites")
        cited = origin.get("anchor_ids")
        if not isinstance(cited, list) or not set(cited) <= set(anchors):
            raise _refuse(f"research origin {obs_id}: anchor_ids are not that observation's anchors")
    for claim in claimed:
        _check_claim_origin(claim, loaded)


def _r1_digest(record: Mapping[str, object]) -> str:
    locator = record.get("locator")
    evidence = record.get("evidence")
    return claim_rules.anchor_identity_digest(
        source_id=str(record.get("source_id")),
        material_sha256=str(record.get("material_sha256")),
        evidence_type=str(record.get("evidence_type")),
        normalization_version=str(record.get("normalization_version")),
        locator=locator if isinstance(locator, Mapping) else {},
        evidence=evidence if isinstance(evidence, Mapping) else {})


def _claim_origin_problem(claim: Mapping[str, object], loaded: Loaded) -> str | None:
    """One claim's origin against its private observation, or ``None``.

    Pure over the loaded store: admission raises this message, and the draft
    preflight reports it, so both answer with the same rule.
    """
    origin = claim.get("origin")
    if not isinstance(origin, Mapping):
        return None
    obs_id = str(origin.get("observation_id"))
    label = f"claim {claim.get('claim_id')}"
    if obs_id not in loaded:
        return f"{label}: origin {obs_id} is not a research origin of this note"
    observation, r1_anchors = loaded[obs_id]
    if origin.get("observation_record_sha256") != observation.get("record_sha256"):
        return f"{label}: origin names a record digest the observation does not have"
    cited = {str(a.get("anchor_id")): a for a in claim_rules.claim_anchors(claim)}
    for anchor_id, anchor in cited.items():
        record = r1_anchors.get(anchor_id)
        if record is not None and anchor.get("anchor_sha256") != _r1_digest(record):
            return (f"{label}: anchor {anchor_id} does not carry the observation's "
                    "anchor identity")
    if origin.get("relation") == "preserves":
        conditions = claim.get("conditions") or {}
        same = (
            claim.get("statement") == observation.get("statement")
            and conditions == (observation.get("conditions") or {})
            and (claim.get("limitations") or "") == (observation.get("limitations") or "")
            and set(cited) == set(r1_anchors)
        )
        if not same:
            return (f"{label}: a 'preserves' origin keeps the observation's statement, "
                    "conditions, limitations and anchors exactly; use relation "
                    "'derived-from' for a new interpretation")
    elif not set(cited) & set(r1_anchors):
        return f"{label}: a 'derived-from' claim cites at least one anchor of {obs_id}"
    return None


def _check_claim_origin(claim: Mapping[str, object], loaded: Loaded) -> None:
    problem = _claim_origin_problem(claim, loaded)
    if problem is not None:
        raise _refuse(problem)


def claim_origin_problems(
    root: Path, binding: Mapping[str, object] | None,
    claims: Sequence[Mapping[str, object]],
) -> list[str]:
    """Pure origin problems shared by commit admission and draft preflight.

    A binding may reference observations no claim uses; that is a valid
    declaration, not an error. Every claim that names an origin must keep
    the meaning of its relation: ``preserves`` the observation exactly, or
    ``derived-from`` it with at least one shared anchor.
    """
    claimed = [claim for claim in claims if isinstance(claim.get("origin"), Mapping)]
    if not claimed:
        return []
    origins = binding.get("research_origins") if isinstance(binding, Mapping) else None
    if not origins:
        return ["a claim names a research origin the binding does not declare"]
    if not isinstance(origins, list):
        return ["binding research_origins must be a list"]
    loaded = load_observations(
        root, [str(o.get("observation_id")) for o in origins if isinstance(o, Mapping)])
    return [problem for claim in claimed
            if (problem := _claim_origin_problem(claim, loaded)) is not None]


# ---------------------------------------------------------------------------
# Prepare: claim drafts into canonical claims
# ---------------------------------------------------------------------------


def _anchor_from_draft(repo: Repo, item: object, label: str, checked_at: str,
                       r1_anchors: Mapping[str, Mapping[str, object]]) -> dict[str, object]:
    if isinstance(item, dict) and set(item) == {"anchor_id"}:
        record = r1_anchors.get(str(item["anchor_id"]))
        if record is None:
            raise _refuse(f"{label}: anchor {item['anchor_id']} is not an anchor of this "
                          "draft's research origins")
        return build_anchor(
            repo, source_id=str(record["source_id"]),
            material_relpath=str(record["material_relpath"]),
            evidence_type=str(record["evidence_type"]), spec=anchor_spec(record),
            checked_at=checked_at, expected_sha256=str(record["material_sha256"]))
    if not isinstance(item, dict):
        raise _refuse(f"{label}: evidence items are objects")
    unknown = set(item) - ANCHOR_DRAFT_FIELDS
    if unknown:
        raise _refuse(f"{label}: evidence has unknown fields: {', '.join(sorted(unknown))}")
    expected = item.get("expected_material_sha256")
    return build_anchor(
        repo, source_id=str(item.get("source_id")),
        material_relpath=str(item.get("material_relpath")),
        evidence_type=str(item.get("evidence_type")),
        spec={k: v for k, v in item.items()
              if k not in {"source_id", "material_relpath", "evidence_type",
                           "expected_material_sha256"}},
        checked_at=checked_at,
        expected_sha256=str(expected) if expected is not None else None)


def _pin_superseded(repo: Repo, label: str, item: object) -> dict[str, object]:
    """``{note_id, claim_id[, reason]}`` pinned to the superseded claim as it is now."""
    if not isinstance(item, dict) or not {"note_id", "claim_id"} <= set(item) or (
            set(item) - {"note_id", "claim_id", "reason"}):
        raise _refuse(f"{label}: supersedes_claim is {{note_id, claim_id[, reason]}}")
    note = repo.notes.get(str(item["note_id"]))
    old = next((c for c in claim_rules.note_claims(note.meta)
                if c.get("claim_id") == item["claim_id"]), None) if note else None
    if old is None:
        raise _refuse(f"{label}: {item['note_id']} owns no claim {item['claim_id']} to supersede")
    pinned: dict[str, object] = {"note_id": item["note_id"], "claim_id": item["claim_id"],
                                 "claim_sha256": old.get("claim_sha256")}
    if item.get("reason"):
        pinned["reason"] = claim_rules.normalize_text(str(item["reason"]))
    return pinned


def _draft_text(draft: Mapping[str, object], field: str, fallback: object) -> object:
    value = draft.get(field)
    return fallback if value is None else value


def resolve_claim_drafts(
    root: Path, repo: Repo, binding: dict[str, object] | None, drafts: object
) -> list[dict[str, object]]:
    """Turn reviewed claim drafts into canonical claims; completes the binding's origins.

    Reads the private store (shared lock) and live materials; writes nothing.
    A claim that preserves an observation may omit its statement, conditions,
    limitations and evidence: they are taken from the observation, exactly.
    """
    if not isinstance(drafts, list) or not drafts:
        raise _refuse("claims must be a non-empty list of claim drafts")
    loaded: Loaded = {}
    if binding is not None and binding.get("research_origins") is not None:
        completed, loaded = complete_research_origins(root, binding["research_origins"])
        binding["research_origins"] = completed
    r1_anchors: dict[str, dict[str, object]] = {}
    for _, anchors in loaded.values():
        r1_anchors.update(anchors)
    checked_at = iso_utc(observations.now())
    out: list[dict[str, object]] = []
    for index, draft in enumerate(drafts):
        if not isinstance(draft, dict):
            raise _refuse(f"claim draft {index} must be an object")
        unknown = set(draft) - CLAIM_DRAFT_FIELDS
        if unknown:
            raise _refuse(f"claim draft {index} has unknown fields: {', '.join(sorted(unknown))} "
                          f"(accepted: {', '.join(sorted(CLAIM_DRAFT_FIELDS))}; judgments "
                          "are recorded after review, never drafted)")
        claim_id = draft.get("claim_id")
        if not isinstance(claim_id, str) or not claim_rules.CLAIM_ID_RE.match(claim_id):
            raise _refuse(f"claim draft {index}: claim_id must look like claim-<words>")
        label = f"claim {claim_id}"
        observation: Mapping[str, object] = {}
        origin_out: dict[str, object] | None = None
        origin = draft.get("origin")
        if origin is not None:
            if not isinstance(origin, dict) or set(origin) != ORIGIN_DRAFT_FIELDS:
                raise _refuse(f"{label}: origin is {{observation_id, relation}}")
            obs_id = str(origin["observation_id"])
            if obs_id not in loaded:
                raise _refuse(f"{label}: origin {obs_id} is not one of the binding's research_origins")
            if origin["relation"] not in ("preserves", "derived-from"):
                raise _refuse(f"{label}: origin relation is 'preserves' or 'derived-from'")
            observation = loaded[obs_id][0]
            origin_out = {"observation_id": obs_id,
                          "observation_record_sha256": observation["record_sha256"],
                          "relation": origin["relation"]}
        preserving = origin_out is not None and origin_out["relation"] == "preserves"
        fallback = observation if preserving else {}
        statement = _draft_text(draft, "statement", fallback.get("statement"))
        if not isinstance(statement, str) or not claim_rules.normalize_text(statement):
            raise _refuse(f"{label} needs a statement")
        claim: dict[str, object] = {"claim_id": claim_id,
                                    "statement": claim_rules.normalize_text(statement)}
        conditions_raw = _draft_text(draft, "conditions", fallback.get("conditions"))
        if conditions_raw is not None and not isinstance(conditions_raw, dict):
            raise _refuse(f"{label}: conditions must be an object")
        conditions = claim_rules.canonical_conditions(conditions_raw)
        if conditions_raw and set(conditions_raw) - set(conditions):
            raise _refuse(f"{label}: conditions accept only "
                          + ", ".join((*claim_rules.CONDITION_TEXT_FIELDS, "assumptions"))
                          + " with non-empty text")
        if conditions:
            claim["conditions"] = conditions
        limitations = _draft_text(draft, "limitations", fallback.get("limitations"))
        if limitations is not None and not isinstance(limitations, str):
            raise _refuse(f"{label}: limitations must be text")
        if isinstance(limitations, str) and claim_rules.normalize_text(limitations):
            claim["limitations"] = claim_rules.normalize_text(limitations)
        if draft.get("supersedes_claim") is not None:
            claim["supersedes_claim"] = _pin_superseded(repo, label, draft["supersedes_claim"])
        if origin_out is not None:
            claim["origin"] = origin_out
        evidence = draft.get("evidence")
        if evidence is None and origin_out is not None:
            evidence = [{"anchor_id": anchor_id}
                        for anchor_id in sorted(loaded[str(origin_out["observation_id"])][1])]
        if not isinstance(evidence, list) or not evidence:
            raise _refuse(f"{label} needs at least one evidence item")
        resolved_anchors = []
        for position, item in enumerate(evidence):
            try:
                resolved_anchors.append(_anchor_from_draft(
                    repo, item, f"{label} evidence {position}", checked_at, r1_anchors))
            except ClaimEvidenceError as exc:
                raise _refuse(f"{label} evidence {position}: {exc.reason}: {exc.message}") from exc
        claim["evidence_anchors"] = resolved_anchors
        claim["assessments"] = []
        claim["claim_sha256"] = claim_rules.claim_digest(claim)
        out.append(claim)
    return out


# ---------------------------------------------------------------------------
# Commit-time admission for each writer
# ---------------------------------------------------------------------------


def _reverify(repo: Repo, claims: Sequence[Mapping[str, object]],
              unchanged: set[bytes] | None = None,
              historical: Mapping[str, set[bytes]] | None = None) -> bool:
    """Re-verify live bytes unless this exact binding was already admitted.

    The exemption is keyed on the whole stored binding (:func:`anchor_binding`),
    not on ``anchor_sha256``: the scientific identity deliberately excludes
    the material path and admission metadata, so only a byte-identical
    binding proves nothing changed about the physical evidence.

    With ``historical`` (``{anchor_sha256: {admission record bytes}}``), the
    admission record of every anchor whose record is not historical for its
    identity is replaced by the server's own, stamped now (D-F1): the caller
    never authors ``extractor`` or ``checked_at``. Returns whether any record
    was replaced; the claims must then be mutable mappings.
    """
    stamped = False
    checked_at = iso_utc(observations.now())
    for claim in claims:
        for anchor in claim_rules.claim_anchors(claim):
            if unchanged is not None and claim_rules.anchor_binding_bytes(anchor) in unchanged:
                continue
            try:
                record = reverify_anchor(repo, anchor)
            except ClaimEvidenceError as exc:
                raise _refuse(f"claim {claim.get('claim_id')}: {exc.reason}: {exc.message}") from exc
            if historical is None:
                continue
            current = claim_rules.canonical_json_bytes(
                _as_mapping(anchor.get("admission_verification")))
            if current in historical.get(str(anchor.get("anchor_sha256")), set()):
                continue
            if not isinstance(anchor, dict):
                raise TypeError("server-owned admission records need mutable anchors")
            anchor["admission_verification"] = {**record, "checked_at": checked_at}
            stamped = True
    return stamped


def _structural(meta: Mapping[str, object], body: str, site: str | None) -> None:
    problems = claim_rules.claim_problems(meta, body)
    if problems:
        raise _refuse("claims are not admissible: " + "; ".join(problems[:6]), site)


def _no_human_judgment(claims: Sequence[Mapping[str, object]], site: str | None) -> None:
    for claim in claims:
        for item in claim_rules.assessments(claim):
            if item.get("reviewer_kind") == "human" or item.get("method") == claim_rules.HUMAN_METHOD:
                raise _refuse(
                    f"claim {claim.get('claim_id')}: a general note writer cannot record a "
                    "human scientific judgment; claim.review.record from the application "
                    "owns that transition", site)


def admit_analysis_claims(root: Path, repo: Repo, meta: Mapping[str, object],
                          body: str) -> None:
    """A new reference note from note.analysis.*: everything checked, nothing judged."""
    binding = meta.get("material_analysis")
    if not isinstance(binding, Mapping):
        return
    if "claims" not in meta and not binding.get("research_origins"):
        return
    if binding.get("resolution") != "resolved":
        raise _refuse("claims and research origins need a resolved binding")
    claims = claim_rules.note_claims(meta)
    _structural(meta, body, None)
    for claim in claims:
        if claim_rules.assessments(claim):
            raise _refuse(f"claim {claim.get('claim_id')}: a promotion records no judgment; "
                          "judgments are recorded after review")
        for anchor in claim_rules.claim_anchors(claim):
            if anchor.get("source_id") != binding.get("source_id"):
                raise _refuse(
                    f"claim {claim.get('claim_id')}: a reference note's claims cite its own "
                    f"source {binding.get('source_id')}; cite another source from a synthesis note")
    _reverify(repo, claims)
    verify_research_origins(root, binding, claims)


def origin_permitted(role: object, *, writer: str) -> bool:
    """Whether ``writer`` may store a claim ``origin`` in a note of ``role``.

    The one role/origin rule (D-F2). Only the note.analysis.* writers promote
    a research observation, and they write only reference notes; note.create
    and note.revise never accept an origin, whatever the role. The draft
    preflight asks on behalf of the writer the draft's role implies.
    """
    return writer.startswith("note.analysis.") and role == "reference"


def origin_problems(items: Sequence[object], *, role: object, writer: str) -> list[str]:
    """One refusal reason per claim (or claim draft) carrying a forbidden origin."""
    if origin_permitted(role, writer=writer):
        return []
    return [f"claim {item.get('claim_id')}: only note.analysis.* may promote a research "
            "observation (origin)"
            for item in items if isinstance(item, Mapping) and item.get("origin") is not None]


def refuse_forbidden_origins(items: Sequence[object], *, role: object, operation: str) -> None:
    """Refuse the first claim (or claim draft) whose origin ``operation`` may not write."""
    problems = origin_problems(items, role=role, writer=operation)
    if problems:
        raise _refuse(problems[0], f"{operation}.origin-tamper")


def admit_created_claims(repo: Repo, meta: Mapping[str, object], body: str,
                         *, operation: str, verified: bool = False) -> None:
    """A new editable note from note.create (``verified``: anchors were just built)."""
    if "claims" not in meta:
        return
    claims = claim_rules.note_claims(meta)
    _no_human_judgment(claims, f"{operation}.review-escalation")
    refuse_forbidden_origins(claims, role=meta.get("role"), operation=operation)
    _structural(meta, body, f"{operation}.claims-invalid")
    if not verified:
        _reverify(repo, claims)


def _origins(meta: Mapping[str, object]) -> object:
    binding = meta.get("material_analysis")
    return binding.get("research_origins") if isinstance(binding, Mapping) else None


def _supersession_problem(repo: Repo, claim: Mapping[str, object]) -> str | None:
    """A new claim's ``supersedes_claim`` must pin the superseded claim as it is now."""
    pinned = claim.get("supersedes_claim")
    if pinned is None:
        return None
    label = f"claim {claim.get('claim_id')}"
    if not isinstance(pinned, Mapping) or not {"note_id", "claim_id", "claim_sha256"} <= set(pinned):
        return f"{label}: supersedes_claim is {{note_id, claim_id, claim_sha256[, reason]}}"
    old = _cited_claim(repo, str(pinned.get("note_id")), str(pinned.get("claim_id")))
    if old is None:
        return (f"{label}: supersedes_claim names "
                f"{pinned.get('note_id')}#{pinned.get('claim_id')}, which no note owns")
    if old.get("claim_sha256") != pinned.get("claim_sha256"):
        return (f"{label}: supersedes_claim must pin the superseded claim's current "
                "claim_sha256")
    reason = pinned.get("reason")
    if reason is not None and (
            not isinstance(reason, str) or reason != claim_rules.normalize_text(reason)):
        return f"{label}: supersedes_claim reason must be normalized text"
    return None


def _as_mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _old_admission_records(
    claims: Sequence[Mapping[str, object]],
) -> dict[str, set[bytes]]:
    """``{anchor_sha256: {canonical admission_verification, ...}}``, historical.

    The scientific identity is the key: ``admission_verification`` is the
    verifier's record for that identity and is server-owned. A genuine
    record (for example the same evidence admitted through another alias)
    is allowed; an invented one is not. Keying on the identity, not the
    full binding, also refuses a rewritten record in the same revision that
    changes the physical path.
    """
    out: dict[str, set[bytes]] = {}
    for claim in claims:
        for anchor in claim_rules.claim_anchors(claim):
            out.setdefault(str(anchor.get("anchor_sha256")), set()).add(
                claim_rules.canonical_json_bytes(
                    _as_mapping(anchor.get("admission_verification"))))
    return out


def admit_revised_claims(repo: Repo, before: Mapping[str, object],
                         after: Mapping[str, object], body: str, *, operation: str) -> bool:
    """note.revise on a note that owns (or gains) claims: judgments are append-only.

    Returns whether a new anchor's admission record in ``after`` was replaced
    by the server's own (D-F1); the caller then re-renders the frontmatter.
    """
    if _origins(before) != _origins(after):
        raise _refuse("research origins are fixed at promotion (note.analysis.* owns them)",
                      f"{operation}.origin-tamper")
    if "claims" not in before and "claims" not in after:
        return False
    if (after.get("semantic_review") == "user-reviewed"
            and before.get("semantic_review") != "user-reviewed"):
        raise _refuse(
            "note-revise cannot mark a note that owns claims user-reviewed; "
            "claim.review.record sets it when every claim has an applicable human review",
            f"{operation}.review-escalation")
    old = {str(c.get("claim_id")): c for c in claim_rules.note_claims(before)}
    new = {str(c.get("claim_id")): c for c in claim_rules.note_claims(after)}
    historical_admissions = _old_admission_records(list(old.values()))
    for claim_id, claim in old.items():
        recorded = list(claim_rules.assessments(claim))
        if claim_id not in new:
            if recorded:
                raise _refuse(f"claim {claim_id} has recorded judgments and cannot be removed",
                              f"{operation}.assessment-tamper")
            continue
        kept = list(claim_rules.assessments(new[claim_id]))
        if kept[:len(recorded)] != recorded:
            raise _refuse(f"claim {claim_id}: recorded judgments are append-only; this "
                          "revision alters or removes one", f"{operation}.assessment-tamper")
        if new[claim_id].get("origin") != claim.get("origin"):
            raise _refuse(f"claim {claim_id}: its research origin is fixed at promotion",
                          f"{operation}.origin-tamper")
        if new[claim_id].get("supersedes_claim") != claim.get("supersedes_claim"):
            raise _refuse(f"claim {claim_id}: its supersession record is fixed at creation",
                          f"{operation}.supersession-tamper")
        for anchor in claim_rules.claim_anchors(new[claim_id]):
            historical = historical_admissions.get(str(anchor.get("anchor_sha256")))
            current = claim_rules.canonical_json_bytes(
                _as_mapping(anchor.get("admission_verification")))
            if historical is not None and current not in historical:
                raise _refuse(
                    f"claim {claim_id}: admission metadata is server-owned; a note revision "
                    "cannot rewrite the verifier's record of an admitted anchor",
                    f"{operation}.anchor-tamper")
        _no_human_judgment([{"claim_id": claim_id, "assessments": kept[len(recorded):]}],
                           f"{operation}.review-escalation")
    for claim_id, claim in new.items():
        if claim_id in old:
            continue
        refuse_forbidden_origins([claim], role=after.get("role"), operation=operation)
        problem = _supersession_problem(repo, claim)
        if problem is not None:
            raise _refuse(problem, f"{operation}.supersession-tamper")
        _no_human_judgment([claim], f"{operation}.review-escalation")
    _structural(after, body, f"{operation}.claims-invalid")
    unchanged = claim_rules.claim_anchor_bindings(list(old.values()))
    return _reverify(repo, list(new.values()), unchanged=unchanged,
                     historical=historical_admissions)


# ---------------------------------------------------------------------------
# Cross-note claim references
# ---------------------------------------------------------------------------

CLAIM_REF_DRAFT_FIELDS = frozenset({"note_id", "claim_id", "relation"})
CLAIM_REF_RELATIONS = frozenset({
    "cites", "synthesizes", "supports", "contradicts", "refines", "supersedes",
})


def _cited_claim(repo: Repo, note_id: str, claim_id: str) -> Mapping[str, object] | None:
    note = repo.notes.get(note_id)
    if note is None:
        return None
    for claim in claim_rules.note_claims(note.meta):
        if claim.get("claim_id") == claim_id:
            return claim
    return None


def resolve_claim_refs(root: Path, repo: Repo, drafts: object, *, operation: str,
                       revision_of: Callable[[str], int]) -> list[dict[str, object]]:
    """``{note_id, claim_id, relation}`` drafts pinned to the cited claim as it is now."""
    if not isinstance(drafts, list) or not drafts:
        raise _refuse("claim_refs must be a non-empty list", f"{operation}.claims-invalid")
    out: list[dict[str, object]] = []
    for index, item in enumerate(drafts):
        if not isinstance(item, dict) or set(item) != CLAIM_REF_DRAFT_FIELDS:
            raise _refuse(f"claim_refs[{index}] is {{note_id, claim_id, relation}}",
                          f"{operation}.claims-invalid")
        if item["relation"] not in CLAIM_REF_RELATIONS:
            raise _refuse(f"claim_refs[{index}]: relation is one of "
                          + ", ".join(sorted(CLAIM_REF_RELATIONS)), f"{operation}.claims-invalid")
        cited = _cited_claim(repo, str(item["note_id"]), str(item["claim_id"]))
        if cited is None:
            raise _refuse(f"claim_refs[{index}]: {item['note_id']} owns no claim "
                          f"{item['claim_id']}", f"{operation}.claims-invalid")
        out.append({"note_id": item["note_id"],
                    "source_note_revision": revision_of(str(item["note_id"])),
                    "claim_id": item["claim_id"],
                    "claim_sha256": cited.get("claim_sha256"),
                    "relation": item["relation"]})
    return out


def check_new_claim_refs(repo: Repo, before: Mapping[str, object],
                         after: Mapping[str, object], *, operation: str) -> None:
    """A reference a revision adds must name a claim exactly as it is now.

    Old references are historical records: once admitted they are not
    re-validated, even when the cited claim later moves. A new one supplies
    the cited note's current revision, and that must be true of the artifact
    on disk, not just an integer the writer chose.
    """
    old = before.get("claim_refs")
    refs = after.get("claim_refs")
    if not isinstance(refs, list):
        return
    for ref in refs:
        if not isinstance(ref, Mapping) or (isinstance(old, list) and ref in old):
            continue
        note_id = str(ref.get("note_id"))
        cited = _cited_claim(repo, note_id, str(ref.get("claim_id")))
        if cited is None or cited.get("claim_sha256") != ref.get("claim_sha256"):
            raise _refuse(f"claim_ref {ref.get('note_id')}#{ref.get('claim_id')} does not name "
                          "a current claim at that claim_sha256", f"{operation}.claims-invalid")
        current_revision = artifact_revision(repo.root, note_id)
        if ref.get("source_note_revision") != current_revision:
            raise _refuse(
                f"claim_ref {note_id}#{ref.get('claim_id')} names revision "
                f"{ref.get('source_note_revision')}, but the cited note is at "
                f"{current_revision}; resolve the reference again",
                f"{operation}.claim-ref-revision")
