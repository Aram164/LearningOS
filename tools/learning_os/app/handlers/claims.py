"""Canonical note claims (R2): ``claim.check`` reads, ``claim.review.record`` judges.

``claim.check`` is strictly read-only (R2-F04): it re-verifies stored anchors
against live material bytes, reports the claim's epistemic dimensions one at a
time, and checks a claim draft before it is written. It writes nothing, not
even to the private research store.

``claim.review.record`` is the one place a human scientific judgment enters a
note: one reviewed gesture from the application, bound to the claim's digest
and evidence digests as they were shown. It rewrites frontmatter only, so a
reference note's frozen body bytes are never touched (R2-F01).
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

import yaml

from learning_os.app.context import OpContext
from learning_os.app.gateway import read_content_bound_file
from learning_os.app.handlers._shared import rewrite_frontmatter as _rewrite_frontmatter
from learning_os.app.note_claim_admission import (
    claim_origin_problems,
    origin_problems,
    resolve_claim_drafts,
)
from learning_os.app.proposal import Result, TransactionProposal
from learning_os.app.registry import OperationEffects, register
from learning_os.derive.claim_epistemics import (
    AnchorStatus,
    ClaimLifecycle,
    check_anchor_live,
    claim_lifecycle,
    claim_status,
    iso_utc,
)
from learning_os.domain import note_claims as claim_rules
from learning_os.domain.failures import NotFound, WriteRefused
from learning_os.domain.snapshot import Note, Repo
from learning_os.domain.suggest import with_suggestions
from learning_os.store import observations
from learning_os.store.contracts.gateway import current_gateway_request
from learning_os.store.contracts.json_schema import load_standalone_validator
from learning_os.store.loading.yamlio import UniqueKeySafeLoader
from learning_os.store.revisions import artifact_revision
from learning_os.store.transactions import parse_expected_revisions

CHECK_CONTRACT = "claim-check-v1"
RECORDABLE_VERDICTS = tuple(v for v in claim_rules.SUPPORT_VERDICTS if v != "unchecked")
DRAFT_FILE_FIELDS = frozenset({"claims", "research_origins", "role", "source_id"})
SEARCH_SCOPE = "canonical-notes"
COVERAGE_NOTE = (
    "claim-check compares canonical notes only; it never concludes that no evidence "
    "exists elsewhere. Unindexed materials and private research memory are not searched.")


# ---------------------------------------------------------------------------
# claim.check (READ)
# ---------------------------------------------------------------------------


def ref_status(repo: Repo, ref: Mapping[str, object]) -> dict[str, object]:
    note = repo.notes.get(str(ref.get("note_id")))
    cited = None
    if note is not None:
        cited = next((c for c in claim_rules.note_claims(note.meta)
                      if c.get("claim_id") == ref.get("claim_id")), None)
    if cited is None:
        status = "missing"
    elif cited.get("claim_sha256") == ref.get("claim_sha256"):
        status = "current"
    else:
        status = "changed"
    return {"note_id": ref.get("note_id"), "claim_id": ref.get("claim_id"),
            "relation": ref.get("relation"), "status": status}


def _anchor_page_key(anchor: Mapping[str, object]) -> tuple[str, str, object]:
    locator = anchor.get("locator")
    page = locator.get("page", locator.get("page_start")) if isinstance(locator, Mapping) else None
    return str(anchor.get("source_id")), str(anchor.get("material_sha256")), page


def _related(repo: Repo, note_id: str, claim: Mapping[str, object],
             life: ClaimLifecycle | None = None) -> list[dict[str, object]]:
    """Other canonical claims that cite the same anchor or the same page, or this claim."""
    life = life or claim_lifecycle(repo)
    anchors = claim_rules.claim_anchors(claim)
    digests = {str(a.get("anchor_sha256")) for a in anchors}
    pages = {_anchor_page_key(anchor) for anchor in anchors}
    out: list[dict[str, object]] = []
    for other_id in sorted(repo.notes):
        other = repo.notes[other_id]
        for ref in other.meta.get("claim_refs") or []:
            if (isinstance(ref, Mapping) and ref.get("note_id") == note_id
                    and ref.get("claim_id") == claim.get("claim_id")):
                out.append({"note_id": other_id, "claim_id": None,
                            "match": "claim-ref", "relation": ref.get("relation"),
                            "lifecycle": life.owners[other_id],
                            "applicability": ref_status(repo, ref)["status"],
                            "target_claim_sha256": ref.get("claim_sha256")})
        for candidate in claim_rules.note_claims(other.meta):
            if other_id == note_id and candidate.get("claim_id") == claim.get("claim_id"):
                continue
            theirs = claim_rules.claim_anchors(candidate)
            if digests & {str(a.get("anchor_sha256")) for a in theirs}:
                match = "same-anchor"
            elif pages & {_anchor_page_key(anchor) for anchor in theirs}:
                match = "same-page"
            else:
                continue
            verdict, assessor = claim_rules.scientific_support(candidate)
            out.append({"note_id": other_id, "claim_id": candidate.get("claim_id"),
                        "match": match, "relation": None,
                        "claim_sha256": candidate.get("claim_sha256"),
                        "lifecycle": life.status((other_id, str(candidate.get("claim_id")))),
                        "scientific_support": verdict, "assessor_kind": assessor})
    return out


def _anchor_rows(statuses: Sequence[AnchorStatus],
                 anchors: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    rows = []
    for status, anchor in zip(statuses, anchors, strict=True):
        rows.append({
            "anchor_id": status.anchor_id,
            "source_id": anchor.get("source_id"),
            "material_relpath": anchor.get("material_relpath"),
            "material_sha256": anchor.get("material_sha256"),
            "evidence_type": anchor.get("evidence_type"),
            "locator": copy.deepcopy(anchor.get("locator")),
            "source_identity": status.source_identity,
            "material_freshness": status.material_freshness,
            "anchor_verification": status.anchor_verification,
            "detail": status.detail,
        })
    return rows


def _check_note(repo: Repo, note: Note, life: ClaimLifecycle) -> list[dict[str, object]]:
    rows = []
    for claim in claim_rules.note_claims(note.meta):
        anchors = claim_rules.claim_anchors(claim)
        statuses = [check_anchor_live(repo, anchor) for anchor in anchors]
        rows.append({
            "note_id": note.id,
            "claim_id": claim.get("claim_id"),
            "claim_sha256": claim.get("claim_sha256"),
            "evidence_digests": claim_rules.evidence_digests(claim),
            "statement": claim.get("statement"),
            "conditions": claim.get("conditions") or {},
            "limitations": claim.get("limitations") or "",
            "lifecycle": life.status((note.id, str(claim.get("claim_id")))),
            "status": claim_status(note.meta, claim, statuses),
            "anchors": _anchor_rows(statuses, anchors),
            "related_claims": _related(repo, note.id, claim, life),
        })
    return rows


def _load_draft_file(path: str, digest: object) -> dict[str, object]:
    source, content = read_content_bound_file(
        path, cast(str | None, digest), label="claim draft file")
    try:
        text = content.decode("utf-8")
        data = (json.loads(text) if source.suffix == ".json"
                else yaml.load(text, Loader=UniqueKeySafeLoader))
    except (UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
        raise WriteRefused(f"cannot read claim draft file: {exc}",
                           site="claim.check.bad-draft") from exc
    if not isinstance(data, dict) or set(data) - DRAFT_FILE_FIELDS or "claims" not in data:
        raise WriteRefused(
            "a claim draft file is an object with claims and optionally research_origins, "
            "role and source_id", site="claim.check.bad-draft")
    return data


def _claim_schema_problems(root: Path, claims: Sequence[Mapping[str, object]]) -> list[str]:
    """Validate resolved claims against the note schema's own claim definition."""
    from learning_os.store.contracts.json_schema import load_definition_validator

    try:
        validator = load_definition_validator(
            root / "system/schema/note.schema.json", "claim", format_checker=True)
    except KeyError:
        return ["the note schema no longer defines a claim"]
    problems: list[str] = []
    for index, claim in enumerate(claims):
        for error in sorted(validator.iter_errors(claim), key=str):
            problems.append(f"claims[{index}]: {error.message}")
    return problems


def _check_draft(root: Path, repo: Repo, data: Mapping[str, object]) -> dict[str, object]:
    role = str(data.get("role") or "reference")
    # D-F2: the writers' role/origin rule, asked for the writer this role
    # implies (reference notes come only from note.analysis.*, editable ones
    # from note.create/note.revise), with the reason those writers refuse.
    writer = "note.analysis.save_batch" if role == "reference" else "note.create"
    drafts = data["claims"]
    role_problems = origin_problems(drafts if isinstance(drafts, list) else [],
                                    role=role, writer=writer)
    binding: dict[str, object] | None = None
    if data.get("research_origins") is not None:
        binding = {"research_origins": copy.deepcopy(data["research_origins"])}
    try:
        claims = resolve_claim_drafts(root, repo, binding, copy.deepcopy(drafts))
    except WriteRefused as exc:
        return {"admissible": False, "problems": [*role_problems, str(exc)], "claims": [],
                "rendered_markdown": None, "canonical_claims": []}
    # The same pure predicates admission runs: field shape and digests,
    # relation semantics against the private observation, and the note
    # schema's own claim definition. The binding was just completed by
    # resolve_claim_drafts, so the origin declaration check sees the same
    # record digests the written note will carry. A draft that fails here
    # would fail at write time; passing here is not a promise about later
    # source changes.
    draft_meta: dict[str, object] = {"role": role, "claims": claims}
    if binding is not None:
        draft_meta["material_analysis"] = binding
    problems: list[str] = [*role_problems, *claim_rules.claim_field_problems(
        draft_meta, binding_required=False)]
    problems.extend(claim_origin_problems(root, binding, claims))
    problems.extend(_claim_schema_problems(root, claims))
    source_id = data.get("source_id")
    if role == "reference" and source_id is not None:
        for claim in claims:
            for anchor in claim_rules.claim_anchors(claim):
                if anchor.get("source_id") != source_id:
                    problems.append(f"claim {claim.get('claim_id')}: a reference note's "
                                    f"claims cite its own source {source_id}")
    rendered = (claim_rules.render_claims_markdown(claims) if role == "reference"
                else "\n\n".join(claim_rules.render_claim_block(c) for c in claims))
    rows = []
    for claim in claims:
        anchors = claim_rules.claim_anchors(claim)
        statuses = [check_anchor_live(repo, anchor) for anchor in anchors]
        rows.append({
            "note_id": None,
            "claim_id": claim.get("claim_id"),
            "claim_sha256": claim.get("claim_sha256"),
            "evidence_digests": claim_rules.evidence_digests(claim),
            "statement": claim.get("statement"),
            "status": claim_status({"semantic_review": "unreviewed"}, claim, statuses),
            "anchors": _anchor_rows(statuses, anchors),
            "related_claims": _related(repo, "", claim),
        })
    return {"admissible": not problems, "problems": problems, "claims": rows,
            "rendered_markdown": rendered, "canonical_claims": claims}


@register("claim.check", kind="query", lock="shared", effects=OperationEffects.READ)
def claim_check(ctx: OpContext, req: dict[str, object]) -> Result:
    """Check note claims (or a claim draft / private card claims) against live primary evidence."""
    chosen = [key for key in ("note", "draft", "workspace", "cards") if req.get(key)]
    if len(chosen) != 1:
        raise WriteRefused(
            "claim-check takes exactly one of --note, --draft, --workspace or --cards",
            site="claim.check.bad-scope", exit_code=2,
        )
    repo = ctx.repo()
    scope = chosen[0]
    draft: dict[str, object] | None = None
    claims: list[dict[str, object]] = []
    refs: list[dict[str, object]] = []
    card_claim_statuses: list[dict[str, object]] | None = None
    private_claim_statuses: list[dict[str, object]] | None = None
    advisory_stances: list[dict[str, object]] | None = None
    edition_conflicts: dict[str, object] | None = None
    scoped_note_ids: list[str] = []

    if scope == "cards":
        if req.get("advisory_stance") or req.get("editions"):
            raise WriteRefused(
                "--advisory-stance and --editions belong to --note or --workspace, not --cards",
                site="claim.check.bad-scope", exit_code=2,
            )
        import os
        import stat

        from learning_os.derive.claims_advisory import (
            check_inline_card_claim_staleness,
            check_separate_private_claim_staleness,
        )
        from learning_os.store.materials.reading_cards import (
            ReadingStore,
            ReadingStoreError,
            valid_session,
        )

        raw_session = req.get("session")
        if not isinstance(raw_session, str) or not valid_session(raw_session):
            raise WriteRefused(
                "claim-check --cards requires a valid study --session UUID (operator CLI read)",
                site="claim.check.session-required", exit_code=2,
            )
        try:
            store = ReadingStore(ctx.root)
            rm_root = store.root
            if rm_root.exists() or rm_root.is_symlink():
                st_rm = os.lstat(rm_root)
                if (
                    stat.S_ISLNK(st_rm.st_mode)
                    or not stat.S_ISDIR(st_rm.st_mode)
                    or (stat.S_IMODE(st_rm.st_mode) & 0o077)
                ):
                    raise ReadingStoreError(
                        "private reading store root must be an owner-only (0700) directory"
                    )
            with store.locked(create=False) as exists:
                card_rows = list(store.all_cards()) if exists else []
                separate_rows = (
                    check_separate_private_claim_staleness(repo, store) if exists else []
                )
        except (OSError, ReadingStoreError) as exc:
            raise WriteRefused(
                f"the reading store cannot be read: {exc}",
                site="claim.check.store-unavailable", exit_code=2,
            ) from exc
        inline_rows: list[dict[str, object]] = []
        for card_row in card_rows:
            inline_rows.extend(check_inline_card_claim_staleness(repo, card_row))
        card_claim_statuses = inline_rows
        private_claim_statuses = separate_rows
    elif scope == "note":
        note_id = str(req["note"])
        note = repo.notes.get(note_id)
        if note is None:
            raise NotFound("note", note_id, tuple(sorted(repo.notes))[:50],
                           site="claim.check.unknown-note")
        scoped_note_ids = [note_id]
        claims = _check_note(repo, note, claim_lifecycle(repo))
        refs = [ref_status(repo, ref) for ref in note.meta.get("claim_refs") or []
                if isinstance(ref, Mapping)]
    elif scope == "workspace":
        workspace_id = str(req["workspace"])
        if workspace_id not in repo.workspaces:
            raise NotFound("workspace", workspace_id, tuple(sorted(repo.workspaces))[:50],
                           site="claim.check.unknown-workspace")
        life = claim_lifecycle(repo)
        for note_id in sorted(repo.notes):
            note = repo.notes[note_id]
            if workspace_id in (note.meta.get("contexts") or []):
                scoped_note_ids.append(note_id)
                claims.extend(_check_note(repo, note, life))
                refs.extend(ref_status(repo, ref) for ref in note.meta.get("claim_refs") or []
                            if isinstance(ref, Mapping))
    else:
        if req.get("advisory_stance") or req.get("editions"):
            raise WriteRefused(
                "--advisory-stance and --editions belong to --note or --workspace, not --draft",
                site="claim.check.bad-scope", exit_code=2,
            )
        data = _load_draft_file(str(req["draft"]), req.get("draft_sha256"))
        draft = _check_draft(ctx.root, repo, data)
        claims = cast(list[dict[str, object]], draft.pop("claims"))

    if req.get("advisory_stance") and scope in ("note", "workspace"):
        from learning_os.derive.claims_advisory import advisory_stance

        advisory_stances = []
        for row in claims:
            statement = str(row.get("statement") or "")
            if not statement:
                continue
            raw_assumptions = row.get("assumptions")
            claim_obj: dict[str, object] = {
                "claim_id": str(row.get("claim_id") or ""),
                "note_id": str(row.get("note_id") or ""),
                "logical_direction": str(row.get("logical_direction") or ""),
                "conclusion": statement,
                "assumptions": list(raw_assumptions) if isinstance(raw_assumptions, list) else [],
                "quantifiers": row.get("quantifiers"),
                "equation_sketch": str(row.get("equation_sketch") or ""),
            }
            advisory_stances.append(advisory_stance(statement, claim_obj, private_source=False))

    if req.get("editions") and scope in ("note", "workspace"):
        from learning_os.derive.claims_advisory import detect_two_edition_conflicts

        edition_conflicts = detect_two_edition_conflicts(
            repo,
            note_ids=scoped_note_ids if scope == "note" else None,
            workspace_id=str(req["workspace"]) if scope == "workspace" else None,
        )

    attention = sorted({
        str(row["claim_id"]) for row in claims
        if row["status"]["material_freshness"] != "current"  # type: ignore[index]
        or row["status"]["anchor_verification"] in {"mismatch", "unverified"}  # type: ignore[index]
        or row["status"]["source_identity"] != "registered-member"  # type: ignore[index]
        or row["status"]["stale_assessment_ids"]  # type: ignore[index]
    } | {f"{ref['note_id']}#{ref['claim_id']}" for ref in refs if ref["status"] != "current"} | {
        f"{row['card']}#{row['claim_id']}"
        for row in (card_claim_statuses or [])
        if row.get("status") != "current"
    } | {
        f"private-claim#{row['claim_id']}"
        for row in (private_claim_statuses or [])
        if row.get("status") != "current"
    })
    next_commands: list[str] = []
    if scope == "note" and claims:
        next_commands.append(
            "review each claim in the application (claim.review.record); "
            "the agent cannot record a human judgment")
    if draft is not None and draft["admissible"]:
        next_commands.append(
            "promote a reference note with note-analysis-prepare (claims in the drafts file), "
            "or create an editable note with note-create carrying the rendered claim blocks; "
            "the write re-verifies every anchor and origin, so a source change, concurrency "
            "or missing approval can still refuse it")
    payload: dict[str, object] = {
        "schema_version": 1,
        "contract": CHECK_CONTRACT,
        "scope": scope,
        "claims": claims,
        "claim_refs": refs,
        "draft": draft,
        "attention": attention,
        "search_scope": SEARCH_SCOPE,
        "coverage_note": COVERAGE_NOTE,
        "next_commands": next_commands,
    }
    if card_claim_statuses is not None:
        payload["card_claim_statuses"] = card_claim_statuses
    if private_claim_statuses is not None:
        payload["private_claim_statuses"] = private_claim_statuses
    if advisory_stances is not None:
        payload["advisory_stances"] = advisory_stances
    if edition_conflicts is not None:
        payload["edition_conflicts"] = edition_conflicts
    return Result(payload)


# ---------------------------------------------------------------------------
# claim.review.record (CANONICAL_WRITE, one reviewed UI gesture)
# ---------------------------------------------------------------------------


@register("claim.review.record", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def claim_review_record(ctx: OpContext, req: dict[str, object]) -> Result:
    """Record one human scientific judgment on one claim, bound to what was shown."""
    request = current_gateway_request()
    if request is None:
        raise WriteRefused("claim review requires GatewayEnvelopeV2",
                           site="claim.review.record.gateway-required",
                           prefixed=True, exit_code=2)
    if request.channel != "ui" or request.approval_kind != "direct-user-gesture":
        # The operator path admits every capability; a human scientific
        # judgment is the one thing it may not carry. An agent relaying
        # "Aram agrees" in conversation records nothing here (R2 W12).
        raise WriteRefused(
            "a human scientific judgment is recorded only by Aram's reviewed gesture in "
            "the LearningOS app; an agent can check claims (claim-check) but not judge them",
            site="claim.review.record.channel-forbidden")
    root = ctx.root
    repo = ctx.repo()
    note_id = str(req["note_id"])
    note = repo.notes.get(note_id)
    if note is None:
        raise NotFound("note", note_id, repo.notes,
                       message=with_suggestions(f"unknown note {note_id}", note_id, repo.notes),
                       site="claim.review.record.unknown-note")
    expected_revision = req["expected_note_revision"]
    current_revision = artifact_revision(root, note_id)
    if expected_revision != current_revision:
        raise WriteRefused(f"note {note_id} is at revision {current_revision}, not "
                           f"{expected_revision}; reload and review again",
                           site="claim.review.record.revision-conflict")
    # The snapshot the gateway verified is the one judged; its file bytes are
    # rewritten in frontmatter only.
    original = note.path.read_bytes()
    meta = copy.deepcopy(dict(note.meta))
    body = note.body
    claims = meta.get("claims")
    claim = next((c for c in claims if isinstance(c, dict)
                  and c.get("claim_id") == req["claim_id"]), None) if isinstance(claims, list) else None
    if claim is None:
        raise WriteRefused(f"note {note_id} owns no claim {req['claim_id']}",
                           site="claim.review.record.unknown-claim")
    if f"sha256:{claim.get('claim_sha256')}" != req["expected_claim_sha256"]:
        raise WriteRefused("the claim changed since it was shown; reload and review again",
                           site="claim.review.record.claim-digest-mismatch")
    digests = claim_rules.evidence_digests(claim)
    statuses = [check_anchor_live(repo, a) for a in claim_rules.claim_anchors(claim)]
    broken = [s for s in statuses if s.source_identity != "registered-member"
              or s.anchor_verification == "mismatch"]
    if sorted(cast(list[str], req["expected_evidence_digests"])) != digests or broken:
        detail = (f"anchor {broken[0].anchor_id} no longer verifies: {broken[0].detail}"
                  if broken else "the claim's evidence changed since it was shown")
        raise WriteRefused(f"{detail}; reload and review again",
                           site="claim.review.record.evidence-changed")
    acknowledged = bool(req.get("acknowledge_stale_material"))
    rationale = req.get("rationale")
    if any(s.material_freshness != "current" for s in statuses):
        if not acknowledged or not (isinstance(rationale, str) and rationale.strip()):
            raise WriteRefused(
                "the cited material is not current in the inventory; reviewing it anyway "
                "needs acknowledge_stale_material and a rationale",
                site="claim.review.record.material-stale-unacknowledged")
    else:
        acknowledged = False
    verdict = req["support_verdict"]
    if verdict not in RECORDABLE_VERDICTS:
        raise WriteRefused(f"support_verdict is one of {', '.join(RECORDABLE_VERDICTS)}")
    assessment: dict[str, object] = {
        "claim_sha256": claim["claim_sha256"],
        "evidence_digests": digests,
        "recorded_at_note_revision": current_revision,
        "support_verdict": verdict,
        "method": claim_rules.HUMAN_METHOD,
        "reviewer_kind": "human",
        "reviewer_id": claim_rules.HUMAN_REVIEWER_ID,
        "assessed_at": iso_utc(observations.now()),
    }
    if isinstance(rationale, str) and rationale.strip():
        assessment["rationale"] = claim_rules.normalize_text(rationale)
    if acknowledged:
        assessment["acknowledged_stale_material"] = True
    assessment = {"assessment_id": claim_rules.assessment_id_for(assessment), **assessment}
    claim["assessments"] = [*claim_rules.assessments(claim), assessment]
    if req.get("note_semantic_review") is not None:
        if req["note_semantic_review"] != "user-reviewed":
            raise WriteRefused("note_semantic_review can only be user-reviewed")
        unreviewed = [str(c.get("claim_id")) for c in claim_rules.note_claims(meta)
                      if claim_rules.latest_applicable(c, "human") is None]
        if unreviewed:
            raise WriteRefused(
                "the note is user-reviewed only when every claim has an applicable human "
                "review; still open: " + ", ".join(unreviewed),
                site="claim.review.record.review-incomplete")
        meta["semantic_review"] = "user-reviewed"
    validator = load_standalone_validator(root / "system/schema/note.schema.json",
                                          format_checker=True)
    errors = sorted(validator.iter_errors(meta), key=str)
    problems = [error.message for error in errors] + claim_rules.claim_problems(meta, body)
    if problems:
        # Unreachable through a valid request: the schema bounds every field.
        raise WriteRefused("the recorded judgment would not be admissible: "
                           + "; ".join(problems[:4]))
    try:
        expected_revisions = parse_expected_revisions(
            cast(list[str] | None, req.get("expected_revision")))
    except ValueError as exc:
        raise WriteRefused(str(exc),
                           site="claim.review.record.bad-expected-revision") from exc
    expected_revisions.setdefault(note_id, current_revision)
    return Result(
        {"ok": True, "note_id": note_id, "claim_id": claim["claim_id"],
         "assessment_id": assessment["assessment_id"], "support_verdict": verdict,
         "semantic_review": claim_rules.semantic_review_display(meta)},
        proposal=TransactionProposal(
            capability="claim.review.record",
            writes={note.path: _rewrite_frontmatter(meta, original)},
            artifact_ids=(note_id,),
            expected_revisions=expected_revisions,
        ),
    )
