"""Canonical scientific claims owned by notes (R2): identity, rendering, applicability.

A claim lives inside one canonical note (``claims[]`` in its frontmatter); no
second claims database exists. This module is the single definition of:

* the evidence-anchor identity shared with R1's private research memory (an
  anchor promoted from ``reading-memory/research/`` keeps its ``anchor_id``),
* ``claim_sha256``: the claim's scientific content (statement, conditions,
  limitations, pinned evidence) and nothing that changes when a review is
  recorded,
* ``evidence_digests``: the anchors and material bytes a judgment was made
  against,
* assessment applicability (R2-F01): a judgment applies while the claim's
  content and evidence are unchanged, whatever the note revision is now,
* the Markdown claim block and its parser, so the statement exists once.

Everything here is pure: no filesystem, no repository, no clock.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence

from learning_os.domain.relations import normalize_quote

NORMALIZATION_VERSION = "nfc-ws-v1"

CLAIM_ID_RE = re.compile(r"^claim-[a-z0-9]+(?:-[a-z0-9]+)*$")
ANCHOR_ID_RE = re.compile(r"^anchor-[0-9a-f]{24}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")

#: Evidence kinds a canonical anchor may carry, with the mechanical status the
#: shared verifier (``store/materials/evidence_verify.py``) grants each. The
#: status is about token presence on a pinned page, never about support.
EVIDENCE_STATUS = {
    "text-quote": "text-matched",
    "numerical-observation": "page-token-matched",
    "table-observation": "table-tokens-matched",
}

#: Note roles that may own claims. A reference note's claims are rendered into
#: its frozen body; the others carry author-written claim blocks.
CLAIM_ROLES = frozenset({"reference", "synthesis", "derivation", "crosswalk"})
EDITABLE_CLAIM_ROLES = CLAIM_ROLES - {"reference"}

SUPPORT_VERDICTS = (
    "unchecked",
    "supports",
    "partially-supports",
    "contradicts",
    "insufficient-evidence",
    "contested",
)
AGENT_METHODS = frozenset({"mechanical", "agent-check"})
HUMAN_METHOD = "human-review"
HUMAN_REVIEWER_ID = "aram"

CONDITION_TEXT_FIELDS = ("dataset", "split", "model", "budget", "notes")

_BEGIN_RE = re.compile(r"^<!-- los-claim:begin id=(\S+) -->$")
_END_RE = re.compile(r"^<!-- los-claim:end id=(\S+) -->$")
STATEMENT_PREFIX = "> **Statement:** "


def canonical_json_bytes(value: object) -> bytes:
    """Deterministic compact JSON: the byte form every digest here covers."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def normalize_text(text: str) -> str:
    """NFC plus collapsed whitespace: the one normal form of claim text."""
    return normalize_quote(text)


def canonical_conditions(raw: Mapping[str, object] | None) -> dict[str, object]:
    """Normalize experimental conditions into their canonical sorted shape.

    Shared with R1 observations, so a claim that preserves an observation
    carries byte-identical conditions.
    """
    if not raw:
        return {}
    out: dict[str, object] = {}
    for field_name in CONDITION_TEXT_FIELDS:
        value = raw.get(field_name)
        if isinstance(value, str):
            cleaned = normalize_text(value)
            if cleaned:
                out[field_name] = cleaned
    assumptions_raw = raw.get("assumptions")
    if isinstance(assumptions_raw, Sequence) and not isinstance(
        assumptions_raw, (str, bytes)
    ):
        cleaned_list = [
            normalize_text(item)
            for item in assumptions_raw
            if isinstance(item, str) and normalize_text(item)
        ]
        if cleaned_list:
            out["assumptions"] = cleaned_list
    return out


def anchor_identity_dict(
    *,
    source_id: str,
    material_sha256: str,
    evidence_type: str,
    normalization_version: str,
    locator: Mapping[str, object],
    evidence: Mapping[str, object],
) -> dict[str, object]:
    """The fields that make two evidence anchors the same anchor."""
    return {
        "schema_version": 1,
        "source_id": source_id,
        "material_sha256": material_sha256,
        "evidence_type": evidence_type,
        "normalization_version": normalization_version,
        "locator": dict(locator),
        "evidence": dict(evidence),
    }


def anchor_identity_digest(
    *,
    source_id: str,
    material_sha256: str,
    evidence_type: str,
    normalization_version: str,
    locator: Mapping[str, object],
    evidence: Mapping[str, object],
) -> str:
    """Full sha256 of the anchor identity; ``anchor_id`` is its first 24 hex."""
    payload = anchor_identity_dict(
        source_id=source_id,
        material_sha256=material_sha256,
        evidence_type=evidence_type,
        normalization_version=normalization_version,
        locator=locator,
        evidence=evidence,
    )
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def anchor_digest(anchor: Mapping[str, object]) -> str:
    """``anchor_sha256`` of a stored canonical anchor, recomputed from its fields."""
    return anchor_identity_digest(
        source_id=str(anchor.get("source_id")),
        material_sha256=str(anchor.get("material_sha256")),
        evidence_type=str(anchor.get("evidence_type")),
        normalization_version=str(anchor.get("normalization_version")),
        locator=_mapping(anchor.get("locator")),
        evidence=_mapping(anchor.get("evidence")),
    )


def anchor_binding(anchor: Mapping[str, object]) -> dict[str, object]:
    """Every stored field of an anchor, including the physical path and verifier record.

    ``anchor_sha256`` is the scientific identity and, by R1/R2's accepted
    decision, excludes ``material_relpath`` and ``admission_verification``.
    Exempting previously admitted evidence from live re-verification needs
    more than that identity: it needs the whole binding to be byte-identical,
    so a changed path or a rewritten verifier record always re-verifies.
    """
    return {
        "anchor_id": anchor.get("anchor_id"),
        "anchor_sha256": anchor.get("anchor_sha256"),
        "source_id": anchor.get("source_id"),
        "material_relpath": anchor.get("material_relpath"),
        "material_sha256": anchor.get("material_sha256"),
        "evidence_type": anchor.get("evidence_type"),
        "normalization_version": anchor.get("normalization_version"),
        "locator": dict(_mapping(anchor.get("locator"))),
        "evidence": dict(_mapping(anchor.get("evidence"))),
        "admission_verification": dict(_mapping(anchor.get("admission_verification"))),
    }


def anchor_binding_bytes(anchor: Mapping[str, object]) -> bytes:
    """The canonical byte form of :func:`anchor_binding`, for set membership."""
    return canonical_json_bytes(anchor_binding(anchor))


def claim_anchor_bindings(claims: Sequence[Mapping[str, object]]) -> set[bytes]:
    """Every anchor binding a note's claims carry, in canonical bytes."""
    return {anchor_binding_bytes(anchor)
            for claim in claims for anchor in claim_anchors(claim)}


def anchor_id_for(digest: str) -> str:
    return "anchor-" + digest[:24]


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def claim_anchors(claim: Mapping[str, object]) -> list[Mapping[str, object]]:
    raw = claim.get("evidence_anchors")
    if not isinstance(raw, list):
        return []
    return [anchor for anchor in raw if isinstance(anchor, Mapping)]


def claim_identity_dict(claim: Mapping[str, object]) -> dict[str, object]:
    """What a scientific judgment is about: content and pinned evidence only.

    Assessments, origin and supersession links are excluded, so recording a
    review never changes the identity it reviewed (R2-F01).
    """
    return {
        "schema_version": 1,
        "claim_id": claim.get("claim_id"),
        "statement": claim.get("statement"),
        "conditions": dict(_mapping(claim.get("conditions"))),
        "limitations": claim.get("limitations") or "",
        "evidence_anchor_digests": sorted({anchor_digest(a) for a in claim_anchors(claim)}),
    }


def claim_digest(claim: Mapping[str, object]) -> str:
    """``claim_sha256`` recomputed from the claim's own content."""
    return hashlib.sha256(canonical_json_bytes(claim_identity_dict(claim))).hexdigest()


def evidence_digests(claim: Mapping[str, object]) -> list[str]:
    """Sorted anchor and material digests a judgment of this claim was made against."""
    digests: set[str] = set()
    for anchor in claim_anchors(claim):
        digests.add(anchor_digest(anchor))
        material = anchor.get("material_sha256")
        if isinstance(material, str):
            digests.add(material)
    return sorted(digests)


def assessment_applicable(
    assessment: Mapping[str, object], claim: Mapping[str, object]
) -> bool:
    """Whether a recorded judgment still describes this claim (R2-F01).

    Bound to the claim's content digest and its evidence digests, never to the
    note revision: recording another review bumps the revision and leaves every
    unchanged claim's judgments applicable.
    """
    return (
        assessment.get("claim_sha256") == claim_digest(claim)
        and assessment.get("evidence_digests") == evidence_digests(claim)
    )


def assessments(claim: Mapping[str, object]) -> list[Mapping[str, object]]:
    raw = claim.get("assessments")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def latest_applicable(
    claim: Mapping[str, object], reviewer_kind: str
) -> Mapping[str, object] | None:
    """The newest applicable judgment by one reviewer kind, in stored order."""
    found = None
    for item in assessments(claim):
        if item.get("reviewer_kind") == reviewer_kind and assessment_applicable(item, claim):
            found = item
    return found


def scientific_support(claim: Mapping[str, object]) -> tuple[str, str]:
    """``(verdict, assessor_kind)``: a human judgment outranks an agent's."""
    human = latest_applicable(claim, "human")
    if human is not None:
        return str(human.get("support_verdict")), "human"
    agent = latest_applicable(claim, "agent")
    if agent is not None:
        return str(agent.get("support_verdict")), "agent"
    return "unchecked", "none"


def assessment_id_for(assessment: Mapping[str, object]) -> str:
    """Deterministic id of one recorded judgment (all fields but the id)."""
    body = {key: value for key, value in assessment.items() if key != "assessment_id"}
    return "assess-" + hashlib.sha256(canonical_json_bytes(body)).hexdigest()[:24]


# ---------------------------------------------------------------------------
# Markdown: one authoritative statement per claim
# ---------------------------------------------------------------------------


def _page_label(locator: Mapping[str, object]) -> str:
    if locator.get("kind") == "pdf-pages":
        start, end = locator.get("page_start"), locator.get("page_end")
        if end is not None and end != start:
            return f"physical pp. {start}-{end}"
        return f"physical p. {start}"
    return f"physical p. {locator.get('page')}"


def _evidence_line(anchor: Mapping[str, object]) -> str:
    locator = _mapping(anchor.get("locator"))
    evidence = _mapping(anchor.get("evidence"))
    head = (f"`{anchor.get('source_id')}` · `{anchor.get('material_relpath')}` · "
            f"{_page_label(locator)}")
    kind = anchor.get("evidence_type")
    if kind == "text-quote":
        return f"{head} · “{evidence.get('exact_quote')}”"
    unit = f" {evidence.get('unit')}" if evidence.get("unit") else ""
    condition = f" ({evidence.get('condition')})" if evidence.get("condition") else ""
    if kind == "numerical-observation":
        return f"{head} · {evidence.get('metric')}: `{evidence.get('value_text')}`{unit}{condition}"
    dataset = f" · dataset {evidence.get('dataset')}" if evidence.get("dataset") else ""
    return (f"{head} · `{evidence.get('table_label')}` · row `{evidence.get('row_key')}` · "
            f"column `{evidence.get('column_key')}` · `{evidence.get('value_text')}`"
            f"{unit}{dataset}{condition}")


def _conditions_line(conditions: Mapping[str, object]) -> str:
    parts = []
    for key in sorted(conditions):
        value = conditions[key]
        text = "; ".join(str(v) for v in value) if isinstance(value, list) else str(value)
        parts.append(f"`{key}={text}`")
    return ", ".join(parts)


def render_claim_block(claim: Mapping[str, object]) -> str:
    """The deterministic Markdown block for one claim (no trailing newline)."""
    claim_id = claim.get("claim_id")
    lines = [f"<!-- los-claim:begin id={claim_id} -->",
             f"{STATEMENT_PREFIX}{claim.get('statement')}"]
    conditions = _mapping(claim.get("conditions"))
    if conditions:
        lines.append(f"- *Conditions:* {_conditions_line(conditions)}")
    if claim.get("limitations"):
        lines.append(f"- *Limitations:* {claim.get('limitations')}")
    for anchor in claim_anchors(claim):
        lines.append(f"- *Primary evidence:* {_evidence_line(anchor)}")
    lines.append(f"<!-- los-claim:end id={claim_id} -->")
    return "\n".join(lines)


def render_claims_markdown(claims: Sequence[Mapping[str, object]]) -> str:
    """All claim blocks of a reference note, in stored order."""
    return "\n\n".join(render_claim_block(claim) for claim in claims)


def append_claims_section(body: str, claims: Sequence[Mapping[str, object]]) -> str:
    """A reference body with its rendered claim section appended, once."""
    return body.rstrip() + "\n\n## Claims\n\n" + render_claims_markdown(claims) + "\n"


def parse_claim_blocks(
    body: str,
) -> tuple[dict[str, list[str]], list[str], set[str]]:
    """``({claim_id: [statement, ...]}, problems, malformed_ids)`` from a body.

    A block holds exactly one ``> **Statement:** `` line; every one is
    counted, so a contradictory second statement is a problem rather than
    silently ignored. A well-formed block contributes its one statement, so
    a list per id makes a duplicated block visible instead of letting the
    last one win. ``malformed_ids`` names blocks that already have a problem
    of their own, so the caller does not also report them as missing.
    """
    statements: dict[str, list[str]] = {}
    problems: list[str] = []
    malformed: set[str] = set()
    current: str | None = None
    found: list[str] = []
    for line in body.splitlines():
        begin = _BEGIN_RE.match(line)
        end = _END_RE.match(line)
        if begin:
            if current is not None:
                problems.append(f"claim block {current} is not closed before {begin.group(1)}")
                malformed.add(current)
            current, found = begin.group(1), []
        elif end:
            if current is None or end.group(1) != current:
                problems.append(f"claim block end {end.group(1)} has no matching begin")
            else:
                if len(found) != 1:
                    problems.append(
                        f"claim block {current} has {len(found)} statement lines; "
                        "exactly one is required")
                    malformed.add(current)
                else:
                    statements.setdefault(current, []).append(found[0])
            current, found = None, []
        elif current is not None and line.startswith(STATEMENT_PREFIX):
            found.append(normalize_text(line[len(STATEMENT_PREFIX):]))
    if current is not None:
        problems.append(f"claim block {current} is not closed")
        malformed.add(current)
    return statements, problems, malformed


# ---------------------------------------------------------------------------
# Structural checks shared by every writer and the validator
# ---------------------------------------------------------------------------


def note_claims(meta: Mapping[str, object]) -> list[Mapping[str, object]]:
    raw = meta.get("claims")
    if not isinstance(raw, list):
        return []
    return [claim for claim in raw if isinstance(claim, Mapping)]


def research_origin_digests(meta: Mapping[str, object]) -> dict[str, str]:
    """``{observation_id: observation_record_sha256}`` the note's binding declares."""
    analysis = _mapping(meta.get("material_analysis"))
    origins = analysis.get("research_origins")
    out: dict[str, str] = {}
    if isinstance(origins, list):
        for origin in origins:
            if isinstance(origin, Mapping):
                out[str(origin.get("observation_id"))] = str(
                    origin.get("observation_record_sha256"))
    return out


def anchor_problems(anchor: Mapping[str, object], label: str) -> list[str]:
    problems: list[str] = []
    kind = anchor.get("evidence_type")
    if kind not in EVIDENCE_STATUS:
        return [f"{label}: evidence_type {kind!r} is not a canonical evidence type"]
    digest = anchor_digest(anchor)
    if anchor.get("anchor_sha256") != digest:
        problems.append(f"{label}: anchor_sha256 does not match its locator and evidence")
    if anchor.get("anchor_id") != anchor_id_for(digest):
        problems.append(f"{label}: anchor_id does not match anchor_sha256")
    verification = _mapping(anchor.get("admission_verification"))
    if verification.get("status") != EVIDENCE_STATUS[str(kind)]:
        problems.append(
            f"{label}: admission status {verification.get('status')!r} is not what "
            f"the verifier grants a {kind} ({EVIDENCE_STATUS[str(kind)]!r})")
    return problems


def claim_field_problems(
    meta: Mapping[str, object], *, binding_required: bool = True
) -> list[str]:
    """Every structural defect provable from the frontmatter alone, or ``[]``.

    Checks identities and digests recompute, origins are declared by the
    binding, and judgments and supersession records are well formed. Body
    text is :func:`claim_body_problems`; live bytes, the private store and
    other notes are checked by their owners.
    """
    claims = note_claims(meta)
    if "claims" not in meta:
        return []
    problems: list[str] = []
    role = meta.get("role", "synthesis")
    if role not in CLAIM_ROLES:
        return [f"role {role!r} cannot own claims (allowed: {', '.join(sorted(CLAIM_ROLES))})"]
    if (binding_required and role == "reference"
            and not isinstance(meta.get("material_analysis"), Mapping)):
        problems.append("a reference note owns claims only through its material_analysis binding")
    seen: set[str] = set()
    origins = research_origin_digests(meta)
    for index, claim in enumerate(claims):
        claim_id = str(claim.get("claim_id"))
        label = f"claim {claim_id}"
        if not CLAIM_ID_RE.match(claim_id):
            problems.append(f"claims[{index}]: claim_id {claim_id!r} is not a claim id")
        if claim_id in seen:
            problems.append(f"{label} appears twice")
        seen.add(claim_id)
        statement = claim.get("statement")
        if not isinstance(statement, str) or not statement or statement != normalize_text(statement):
            problems.append(f"{label}: statement must be non-empty NFC text with single spaces")
        if "conditions" in claim and (
                not claim.get("conditions")
                or claim.get("conditions") != canonical_conditions(_mapping(claim.get("conditions")))):
            problems.append(f"{label}: conditions must be non-empty and canonical, or omitted")
        limitations = claim.get("limitations")
        if "limitations" in claim and (
                not isinstance(limitations, str) or not limitations
                or limitations != normalize_text(limitations)):
            problems.append(f"{label}: limitations must be non-empty normalized text, or omitted")
        anchors = claim_anchors(claim)
        if not anchors:
            problems.append(f"{label} pins no evidence anchor")
        for position, anchor in enumerate(anchors):
            problems.extend(anchor_problems(anchor, f"{label} anchor {position}"))
        if claim.get("claim_sha256") != claim_digest(claim):
            problems.append(f"{label}: claim_sha256 does not match its statement, "
                            f"conditions, limitations and evidence (they hash to {claim_digest(claim)})")
        origin = _mapping(claim.get("origin"))
        if origin:
            obs = str(origin.get("observation_id"))
            if origins.get(obs) != origin.get("observation_record_sha256"):
                problems.append(f"{label}: origin {obs} is not one of the binding's "
                                "research_origins at the same record digest")
        supersedes = claim.get("supersedes_claim")
        if supersedes is not None and (
                not isinstance(supersedes, Mapping)
                or not {"note_id", "claim_id", "claim_sha256"} <= set(supersedes)
                or set(supersedes) - {"note_id", "claim_id", "claim_sha256", "reason"}):
            problems.append(f"{label}: supersedes_claim is "
                            "{note_id, claim_id, claim_sha256[, reason]}")
        for item in assessments(claim):
            kind, method = item.get("reviewer_kind"), item.get("method")
            if kind == "human" and (method != HUMAN_METHOD or item.get("reviewer_id") != HUMAN_REVIEWER_ID):
                problems.append(f"{label}: a human judgment is a human-review by {HUMAN_REVIEWER_ID}")
            if kind == "agent" and method not in AGENT_METHODS:
                problems.append(f"{label}: an agent judgment cannot claim method {method!r}")
            if item.get("assessment_id") != assessment_id_for(item):
                problems.append(f"{label}: assessment {item.get('assessment_id')} does not match its content")
    return problems


def claim_body_problems(meta: Mapping[str, object], body: str) -> list[str]:
    """Every claim-body defect: exactly one block and statement per declared claim.

    Reference and editable notes get the same block rules. A reference note's
    frozen body must additionally contain its deterministic rendered section
    once; an extra, repeated or undeclared block is a defect in either role,
    so a note cannot show a claim its frontmatter does not own.
    """
    if "claims" not in meta:
        return []
    claims = note_claims(meta)
    problems: list[str] = []
    if meta.get("role") == "reference" and claims:
        section = render_claims_markdown(claims)
        if body.count(section) != 1:
            problems.append("the frozen body must contain the rendered claim section "
                            "exactly once (note-analysis-prepare renders it)")
    blocks, block_problems, malformed = parse_claim_blocks(body)
    problems.extend(block_problems)
    wanted = {str(claim.get("claim_id")): claim.get("statement") for claim in claims}
    for claim_id, found in blocks.items():
        if claim_id not in wanted:
            problems.append(f"the body has a claim block {claim_id} the frontmatter does not declare")
        elif len(found) != 1:
            problems.append(f"the body repeats the claim block {claim_id}")
        elif found[0] != wanted[claim_id]:
            problems.append(f"claim {claim_id}: the body statement differs from the "
                            "frontmatter statement")
    for claim_id in wanted:
        if claim_id not in blocks and claim_id not in malformed:
            problems.append(f"claim {claim_id} has no claim block in the body")
    return problems


def claim_problems(meta: Mapping[str, object], body: str) -> list[str]:
    """Every structural defect of a note's claims, or ``[]`` (frontmatter and body)."""
    return claim_field_problems(meta) + claim_body_problems(meta, body)


def semantic_review_display(meta: Mapping[str, object]) -> str:
    """The note's review state as it may be shown.

    A note marked user-reviewed whose claims no longer all carry an
    applicable human judgment is shown as needing re-review; the stored field
    is not rewritten by a read.
    """
    stored = str(meta.get("semantic_review") or "unreviewed")
    claims = note_claims(meta)
    if stored == "user-reviewed" and claims and any(
            latest_applicable(claim, "human") is None for claim in claims):
        return "needs-re-review"
    return stored
