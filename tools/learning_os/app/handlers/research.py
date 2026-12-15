"""Handlers for private research observation memory (R1).

Operations registered here write exclusively to ``<LearningOS>/reading-memory/research/``
via ``ResearchStore`` (`PRIVATE_MEMORY_WRITE`) or read under shared ``ResearchStore``
locks (`READ`) without mutating disk state:
- ``research.capture``
- ``research.search``
- ``research.inspect``
- ``research.recover``
"""

from __future__ import annotations

import datetime as dt
import hashlib
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from learning_os.app.context import OpContext
from learning_os.app.gateway import read_content_bound_file
from learning_os.app.proposal import Result
from learning_os.app.registry import OperationEffects, register
from learning_os.domain.failures import (
    IdempotencyConflict,
    NotFound,
    OutOfScope,
    StaleSnapshot,
    ValidationFailed,
    WriteRefused,
)
from learning_os.domain.relations import normalize_quote
from learning_os.domain.snapshot import Repo
from learning_os.store import observations
from learning_os.store.contracts.gateway import (
    INGRESS_CLI,
    ResearchBrokerContext,
    current_research_broker,
)
from learning_os.store.contracts.json_schema import validate_contract
from learning_os.store.materials.evidence_verify import (
    EvidenceVerifyError,
    PinnedMaterial,
    manifest_freshness_status,
    read_pinned_bytes_at_path,
    read_pinned_material,
    resolve_material_in_tree,
    verify_pdf_evidence,
    verify_source_membership,
)
from learning_os.store.materials.research_store import (
    DEFAULT_EXCLUDED_STATES,
    DIGEST_RE,
    NORMALIZATION_VERSION,
    OBS_ID_RE,
    VALID_EVIDENCE_TYPES,
    WORKSPACE_ID_RE,
    ResearchCollisionError,
    ResearchCorruptRecordError,
    ResearchIdempotencyConflictError,
    ResearchQuotaExceededError,
    ResearchRecoveryRequiredError,
    ResearchScopeError,
    ResearchStore,
    ResearchStoreError,
    canonical_anchor_payload,
    derive_lifecycle_state,
    normalize_ws,
    read_research_delegation,
    valid_idempotency_key,
    valid_session_id,
)
from learning_os.store.materials.research_store import (
    DELEGATION_RELPATH as DELEGATION_RELPATH,
)
from learning_os.store.materials.research_view import open_view
from learning_os.store.private_journal import (
    PrivateJournalError,
    canonical_json_bytes,
    parse_strict_json_object,
)

_FORBIDDEN_CALLER_KEYS = frozenset({
    "runtime_provenance",
    "claim_support",
    "scientific_support",
    "semantic_review",
    "canonical_status",
    "capture_verification",
    "record_sha256",
    "delegation_sha256",
    "broker_profile",
    "channel",
    "ingress",
    "observation_id",
    "anchor_id",
    "anchor_ids",
    "anchor_status",
    "created_at",
    "captured_at",
})
_TOP_BATCH_KEYS = frozenset({"items", "idempotency_key"})
_ITEM_KEYS = frozenset({
    "workspace_id",
    "statement",
    "evidence",
    "conditions",
    "limitations",
    "concepts",
    "supersedes",
    "caller_metadata",
})
_SINGLE_DRAFT_KEYS = _ITEM_KEYS | {"idempotency_key"}
_CONDITION_KEYS = frozenset({"dataset", "split", "model", "budget", "assumptions", "notes"})
_CALLER_META_KEYS = frozenset({"agent_label", "task_ref"})
#: Maximum lengths from research-observation.schema.json. Values are checked
#: for type and length before normalization so a malformed scientific
#: condition is refused, never silently dropped.
_CONDITION_TEXT_LIMITS = {"dataset": 240, "split": 160, "model": 160, "budget": 160, "notes": 600}
_ASSUMPTION_LIMITS = (16, 300)
_CALLER_META_LIMITS = {"agent_label": 80, "task_ref": 120}


def _shape_error(idx: int, field: str, detail: str) -> WriteRefused:
    return WriteRefused(f"items[{idx}] {field} {detail}", site="research.capture.bad-draft")


def _check_conditions(idx: int, cond: Mapping[str, object]) -> None:
    for key, value in cond.items():
        if key == "assumptions":
            max_items, max_len = _ASSUMPTION_LIMITS
            if not isinstance(value, list) or len(value) > max_items:
                raise _shape_error(idx, "conditions.assumptions", f"must be a list of at most {max_items} strings")
            for item in value:
                if not isinstance(item, str) or not normalize_ws(item) or len(item) > max_len:
                    raise _shape_error(
                        idx, "conditions.assumptions", f"items must be 1..{max_len} non-blank characters"
                    )
        elif not isinstance(value, str) or len(value) > _CONDITION_TEXT_LIMITS[key]:
            raise _shape_error(idx, f"conditions.{key}", f"must be a string up to {_CONDITION_TEXT_LIMITS[key]} chars")


def _check_caller_metadata(idx: int, meta: Mapping[str, object]) -> None:
    for key, value in meta.items():
        if not isinstance(value, str) or len(value) > _CALLER_META_LIMITS[key]:
            raise _shape_error(idx, f"caller_metadata.{key}", f"must be a string up to {_CALLER_META_LIMITS[key]} chars")
_EVIDENCE_COMMON_KEYS = frozenset({
    "source_id",
    "material_relpath",
    "expected_material_sha256",
    "evidence_type",
})
_EVIDENCE_KEYS_BY_TYPE: dict[str, frozenset[str]] = {
    "text-quote": _EVIDENCE_COMMON_KEYS | {"page_start", "page_end", "exact_quote"},
    "numerical-observation": _EVIDENCE_COMMON_KEYS | {"page", "metric", "value_text", "unit", "condition"},
    "table-observation": _EVIDENCE_COMMON_KEYS | {
        "page",
        "table_label",
        "caption",
        "row_key",
        "column_key",
        "value_text",
        "unit",
        "dataset",
        "condition",
    },
}
MAX_EVIDENCE_PER_ITEM = 8
MAX_SEARCH_LIMIT = 50
_VALID_EVIDENCE_FILTER = frozenset(VALID_EVIDENCE_TYPES)
_VALID_LIFECYCLE_FILTER = frozenset({
    "active",
    "consolidation-candidate",
    "superseded",
    "archived",
    "rejected",
})
_VALID_FRESHNESS_FILTER = frozenset({"current", "stale", "missing", "uninventoried", "unknown"})
_VALID_REVIEW_FILTER = frozenset({"unreviewed", "reviewed-private"})


def _read_delegation(
    root: Path,
    *,
    channel: str,
    now: dt.datetime,
) -> tuple[dict[str, object] | None, str | None, str | None, str | None]:
    """Load and validate ``research-observer.yaml`` -> ``(policy, sha256, err_kind, err_msg)``."""
    return read_research_delegation(root, channel=channel, now=now)


def _identity_for_call(
    ctx: OpContext,
    broker: ResearchBrokerContext | None,
    requested_session: object,
) -> tuple[str, str | None, str, str]:
    """Return ``(ingress, broker_profile, channel, session_id)``."""
    if broker is not None:
        if requested_session is not None and requested_session != broker.session_id:
            raise WriteRefused(
                "--session cannot differ from broker-stamped session_id",
                site="research.capture.bad-draft",
            )
        return broker.ingress, broker.broker_profile, broker.channel, broker.session_id
    if requested_session is None:
        session_id = "operator-cli"
    else:
        if not valid_session_id(requested_session):
            raise WriteRefused(
                f"invalid --session value: {requested_session!r}",
                site="research.capture.bad-draft",
            )
        session_id = cast(str, requested_session)
    return INGRESS_CLI, None, ctx.channel, session_id


def _load_capture_draft_bytes(req: Mapping[str, object]) -> bytes:
    draft = req.get("draft")
    record_json = req.get("record_json")
    if draft is not None and record_json is not None:
        raise WriteRefused(
            "provide either --draft or --record-json, never both",
            site="research.capture.bad-draft",
        )
    if draft is None and record_json is None:
        raise WriteRefused(
            "research-capture requires --draft PATH or --record-json JSON",
            site="research.capture.bad-draft",
        )
    if draft is not None:
        if not isinstance(draft, str) or not draft:
            raise WriteRefused("invalid --draft path", site="research.capture.bad-draft")
        _, raw_bytes = read_content_bound_file(draft, label="research draft")
        return raw_bytes
    text = cast(str, record_json)
    if text == "-":
        return sys.stdin.read().encode("utf-8")
    return text.encode("utf-8")


def _resolve_concepts(repo: Repo, raw_concepts: object) -> list[str]:
    if raw_concepts is None:
        return []
    if not isinstance(raw_concepts, list) or len(raw_concepts) > 16:
        raise WriteRefused(
            "concepts must be a list of at most 16 items",
            site="research.capture.bad-draft",
        )
    by_folded: dict[str, list[str]] = {}
    for cid, meta in repo.concepts.items():
        by_folded.setdefault(normalize_quote(cid).casefold(), []).append(cid)
        title = meta.get("title") if isinstance(meta, Mapping) else None
        if isinstance(title, str) and title.strip():
            by_folded.setdefault(normalize_quote(title).casefold(), []).append(cid)
        aliases = meta.get("aliases") if isinstance(meta, Mapping) else None
        if isinstance(aliases, list):
            for alias in aliases:
                if isinstance(alias, str) and alias.strip():
                    by_folded.setdefault(normalize_quote(alias).casefold(), []).append(cid)

    resolved: list[str] = []
    for raw in raw_concepts:
        if not isinstance(raw, str) or not raw.strip():
            raise WriteRefused(
                "each concept entry must be a non-empty string",
                site="research.capture.concept-unknown",
            )
        if raw in repo.concepts:
            resolved.append(raw)
            continue
        candidates = sorted(set(by_folded.get(normalize_quote(raw).casefold(), [])))
        if len(candidates) == 1:
            resolved.append(candidates[0])
        elif len(candidates) > 1:
            raise WriteRefused(
                f"ambiguous concept reference {raw!r}: {candidates}",
                site="research.capture.concept-unknown",
            )
        else:
            raise NotFound(
                "concept",
                raw,
                sorted(repo.concepts),
                site="research.capture.concept-unknown",
            )
    return sorted(set(resolved))


def _raise_for_verify_error(exc: EvidenceVerifyError) -> None:
    # A9's static AST census requires each refusal site string literal at its raise statement.
    match exc.reason:
        case "source-unknown":
            raise WriteRefused(exc.message, site="research.capture.source-unknown")
        case "source-membership-mismatch":
            raise WriteRefused(exc.message, site="research.capture.source-membership-mismatch")
        case "material-missing":
            raise WriteRefused(exc.message, site="research.capture.material-missing")
        case "material-sha-mismatch":
            raise WriteRefused(exc.message, site="research.capture.material-sha-mismatch")
        case "page-out-of-bounds":
            raise WriteRefused(exc.message, site="research.capture.page-out-of-bounds")
        case "quote-mismatch":
            raise WriteRefused(exc.message, site="research.capture.quote-mismatch")
        case "value-not-found":
            raise WriteRefused(exc.message, site="research.capture.value-not-found")
        case "table-token-mismatch":
            raise WriteRefused(exc.message, site="research.capture.table-token-mismatch")
        case _:
            raise WriteRefused(exc.message, site="research.capture.material-unsafe-path")


def _canonical_obs_links(repo: Repo) -> dict[str, dict[str, set[str]]]:
    """Canonical relationships per private observation: relation -> note ids.

    ``binding-origin`` is a note's material-analysis declaration that it
    references the observation; ``preserves`` and ``derived-from`` are
    claim-level relationships. Only a claim level is promotion: a binding may
    cite an observation for an ordinary analysis that owns no claims, and
    that must not read as a promotion.
    """
    out: dict[str, dict[str, set[str]]] = {}

    def add(obs_id: object, relation: str, note_id: str) -> None:
        if isinstance(obs_id, str) and OBS_ID_RE.fullmatch(obs_id):
            out.setdefault(obs_id, {}).setdefault(relation, set()).add(note_id)

    for note_id in sorted(repo.notes):
        meta = repo.notes[note_id].meta
        if not isinstance(meta, Mapping):
            continue
        analysis = meta.get("material_analysis")
        origins = analysis.get("research_origins") if isinstance(analysis, Mapping) else None
        for origin in origins if isinstance(origins, list) else []:
            if isinstance(origin, Mapping):
                add(origin.get("observation_id"), "binding-origin", note_id)
        claims = meta.get("claims")
        for claim in claims if isinstance(claims, list) else []:
            origin = claim.get("origin") if isinstance(claim, Mapping) else None
            if isinstance(origin, Mapping):
                relation = ("preserves" if origin.get("relation") == "preserves"
                            else "derived-from")
                add(origin.get("observation_id"), relation, note_id)
    return out


def _promoted_obs_map(repo: Repo) -> dict[str, list[str]]:
    """Notes that actually preserve each observation as a canonical claim."""
    return {obs_id: sorted(links["preserves"])
            for obs_id, links in _canonical_obs_links(repo).items()
            if links.get("preserves")}


def _canonical_status(links: Mapping[str, set[str]] | None) -> str:
    """The strongest canonical relationship: promotion is claim-level only."""
    if not links:
        return "unpromoted"
    if links.get("preserves"):
        return "promoted"
    if links.get("derived-from"):
        return "derived"
    return "referenced"


def _canonical_link_rows(links: Mapping[str, set[str]] | None) -> list[dict[str, str]]:
    relations = ("preserves", "derived-from", "binding-origin")
    return [{"note_id": note_id, "relation": relation}
            for relation in relations
            for note_id in sorted((links or {}).get(relation, ()))]


def _canonical_links_for(repo: Repo, obs_id: str) -> dict[str, set[str]]:
    return _canonical_obs_links(repo).get(obs_id, {})


def _live_anchor_freshness(
    repo: Repo,
    anchor: Mapping[str, object],
) -> tuple[str, str, str | None]:
    """Compute ``(freshness_status, source_identity_status, observed_sha256)`` without mutating."""
    source_id = cast(str, anchor["source_id"])
    relpath = cast(str, anchor["material_relpath"])
    recorded_sha = cast(str, anchor["material_sha256"])

    materials_dir = repo.learningos_root / "materials"
    try:
        physical_path, canonical_rel = resolve_material_in_tree(materials_dir, relpath)
        content, observed_sha = read_pinned_bytes_at_path(physical_path)
    except EvidenceVerifyError as exc:
        src_status = "unregistered" if source_id not in repo.sources else "mismatch"
        if exc.reason == "material-missing":
            return "missing", src_status, None
        return "stale", src_status, None

    del content  # digest only here
    try:
        verify_source_membership(repo, source_id, physical_path)
        src_status = "registered-member"
    except EvidenceVerifyError as exc:
        src_status = "unregistered" if exc.reason == "source-unknown" else "mismatch"

    if observed_sha != recorded_sha:
        return "stale", src_status, observed_sha
    if src_status != "registered-member":
        # Identical bytes no longer owned by the recorded source are not
        # current evidence for that source: "current" must never let an agent
        # read broken attribution as established.
        return "stale", src_status, observed_sha
    manifest_status = manifest_freshness_status(repo, canonical_rel, observed_sha)
    if manifest_status == "stale":
        return "stale", src_status, observed_sha
    if manifest_status == "uninventoried":
        return "uninventoried", src_status, observed_sha
    return "current", src_status, observed_sha


def _worst_freshness(statuses: Sequence[str]) -> str:
    for candidate in ("missing", "stale", "uninventoried", "current"):
        if candidate in statuses:
            return candidate
    return "unknown"


def _committed_capture(
    root: Path,
    store: ResearchStore,
    idem_key: str,
    payload_sha256: str,
    allowed_workspaces: set[str],
) -> dict[str, object] | None:
    """Look up an exact retry's committed outcome under the store lock.

    Recovery runs first, scoped to the delegation, so a capture interrupted
    after its journal was written still replays exactly once. The stored
    response is validated before it is returned.
    """
    try:
        with store.locked(
            create=False, shared=False, recover=True, recover_scope=allowed_workspaces
        ) as present:
            if not present:
                return None
            replay = store.lookup_replay(idem_key, payload_sha256)
    except ResearchIdempotencyConflictError as exc:
        raise IdempotencyConflict(str(exc), site="research.capture.idempotency-conflict") from exc
    except ResearchRecoveryRequiredError as exc:
        raise ValidationFailed(
            f"research store needs operator recovery first: {exc}",
            site="research.capture.store-unavailable",
        ) from exc
    except ResearchStoreError as exc:
        raise ValidationFailed(str(exc), site="research.capture.store-unavailable") from exc
    if replay is None:
        return None
    try:
        validate_contract(root, "research-capture.schema.json", replay)
    except ValueError as exc:
        raise ValidationFailed(
            f"stored replay record for {idem_key!r} is not a valid capture response: {exc}",
            site="research.capture.store-unavailable",
        ) from exc
    return replay


def _validate_capture_draft_items(
    repo: Repo,
    draft_obj: Mapping[str, object],
    delegation: Mapping[str, object],
    *,
    allowed_workspace_filter: set[str] | frozenset[str] | None = None,
    cli_idem: object = None,
) -> tuple[str | None, list[dict[str, object]], list[dict[str, object]], str, set[str]]:
    """Validate draft shape and delegation bounds without side effects or material I/O."""
    forbidden_top = sorted(_FORBIDDEN_CALLER_KEYS & set(draft_obj))
    if forbidden_top:
        raise WriteRefused(
            f"caller payload may not supply server-owned field(s): {', '.join(forbidden_top)}",
            site="research.capture.bad-draft",
        )

    draft_idem = draft_obj.get("idempotency_key")
    if cli_idem is not None and draft_idem is not None and cli_idem != draft_idem:
        raise WriteRefused(
            "--idempotency-key disagrees with draft idempotency_key",
            site="research.capture.bad-draft",
        )
    idem_key_raw = cli_idem if cli_idem is not None else draft_idem
    idem_key: str | None = None
    if idem_key_raw is not None:
        if not valid_idempotency_key(idem_key_raw):
            raise WriteRefused(
                f"invalid idempotency_key {idem_key_raw!r}",
                site="research.capture.bad-draft",
            )
        idem_key = cast(str, idem_key_raw)

    if "items" in draft_obj:
        extra_top = sorted(set(draft_obj) - _TOP_BATCH_KEYS)
        if extra_top:
            raise WriteRefused(
                f"batch draft contains unexpected top-level keys: {', '.join(extra_top)}",
                site="research.capture.bad-draft",
            )
        raw_seq = draft_obj["items"]
        if not isinstance(raw_seq, list) or not raw_seq:
            raise WriteRefused(
                "batch draft 'items' must be a non-empty JSON array",
                site="research.capture.bad-draft",
            )
        items_raw = [dict(x) if isinstance(x, Mapping) else x for x in raw_seq]
    else:
        extra_top = sorted(set(draft_obj) - _SINGLE_DRAFT_KEYS)
        if extra_top:
            raise WriteRefused(
                f"draft contains unknown key(s): {', '.join(extra_top)}",
                site="research.capture.bad-draft",
            )
        items_raw = [{k: v for k, v in draft_obj.items() if k != "idempotency_key"}]

    max_batch = cast(int, delegation["max_per_batch"])
    if len(items_raw) > max_batch:
        raise OutOfScope(
            f"batch item count ({len(items_raw)}) exceeds delegation max_per_batch ({max_batch})",
            site="research.capture.batch-limit-exceeded",
        )

    delegated_workspaces = set(cast("list[str]", delegation["allowed_workspaces"]))
    allowed_workspaces = (
        delegated_workspaces
        if allowed_workspace_filter is None
        else (delegated_workspaces & set(allowed_workspace_filter))
    )
    validated_items: list[dict[str, object]] = []

    for idx, raw_item in enumerate(items_raw):
        if not isinstance(raw_item, Mapping):
            raise WriteRefused(
                f"items[{idx}] must be a JSON object",
                site="research.capture.bad-draft",
            )
        forbidden_item = sorted(_FORBIDDEN_CALLER_KEYS & set(raw_item))
        if forbidden_item:
            raise WriteRefused(
                f"items[{idx}] contains forbidden server-owned field(s): {', '.join(forbidden_item)}",
                site="research.capture.bad-draft",
            )
        unknown_item = sorted(set(raw_item) - _ITEM_KEYS)
        if unknown_item:
            raise WriteRefused(
                f"items[{idx}] has unknown field(s): {', '.join(unknown_item)}",
                site="research.capture.bad-draft",
            )

        workspace_id = raw_item.get("workspace_id")
        if not isinstance(workspace_id, str) or WORKSPACE_ID_RE.fullmatch(workspace_id) is None:
            raise WriteRefused(
                f"items[{idx}] invalid workspace_id: {workspace_id!r}",
                site="research.capture.workspace-unknown",
            )
        if workspace_id not in repo.workspaces:
            raise NotFound(
                "workspace",
                workspace_id,
                sorted(repo.workspaces),
                site="research.capture.workspace-unknown",
            )
        if workspace_id not in allowed_workspaces:
            raise OutOfScope(
                f"workspace {workspace_id!r} is outside research-observer allowed_workspaces",
                site="research.capture.workspace-not-delegated",
            )

        statement = raw_item.get("statement")
        if not isinstance(statement, str) or not normalize_ws(statement) or len(statement) > 2000:
            raise WriteRefused(
                f"items[{idx}] statement must be 1..2000 non-whitespace characters",
                site="research.capture.bad-draft",
            )

        limitations_raw = raw_item.get("limitations", "")
        if limitations_raw is None:
            limitations_raw = ""
        if not isinstance(limitations_raw, str) or len(limitations_raw) > 1200:
            raise WriteRefused(
                f"items[{idx}] limitations must be a string up to 1200 chars",
                site="research.capture.bad-draft",
            )

        cond_raw = raw_item.get("conditions")
        if cond_raw is not None:
            if not isinstance(cond_raw, Mapping) or (set(cond_raw) - _CONDITION_KEYS):
                raise WriteRefused(
                    f"items[{idx}] conditions has invalid shape or unknown keys",
                    site="research.capture.bad-draft",
                )
            _check_conditions(idx, cond_raw)

        meta_raw = raw_item.get("caller_metadata")
        if meta_raw is not None:
            if not isinstance(meta_raw, Mapping) or (set(meta_raw) - _CALLER_META_KEYS):
                raise WriteRefused(
                    f"items[{idx}] caller_metadata has invalid shape or unknown keys",
                    site="research.capture.bad-draft",
                )
            _check_caller_metadata(idx, meta_raw)

        supersedes = raw_item.get("supersedes")
        if supersedes is not None and (
            not isinstance(supersedes, str) or OBS_ID_RE.fullmatch(supersedes) is None
        ):
            raise WriteRefused(
                f"items[{idx}] supersedes must be obs-<24hex> or null",
                site="research.capture.bad-draft",
            )

        ev_list = raw_item.get("evidence")
        if not isinstance(ev_list, list) or not 1 <= len(ev_list) <= MAX_EVIDENCE_PER_ITEM:
            raise WriteRefused(
                f"items[{idx}] evidence must contain 1..{MAX_EVIDENCE_PER_ITEM} anchor specs",
                site="research.capture.bad-draft",
            )

        ev_specs: list[tuple[str, Mapping[str, object], str, str, str | None]] = []
        for a_idx, ev in enumerate(ev_list):
            if not isinstance(ev, Mapping):
                raise WriteRefused(
                    f"items[{idx}].evidence[{a_idx}] must be an object",
                    site="research.capture.bad-draft",
                )
            etype = ev.get("evidence_type")
            if not isinstance(etype, str) or etype not in _EVIDENCE_KEYS_BY_TYPE:
                raise WriteRefused(
                    f"items[{idx}].evidence[{a_idx}] unsupported evidence_type: {etype!r}",
                    site="research.capture.bad-draft",
                )
            unknown_ev = sorted(set(ev) - _EVIDENCE_KEYS_BY_TYPE[etype])
            if unknown_ev:
                raise WriteRefused(
                    f"items[{idx}].evidence[{a_idx}] unexpected field(s): {', '.join(unknown_ev)}",
                    site="research.capture.bad-draft",
                )
            source_id = ev.get("source_id")
            material_relpath = ev.get("material_relpath")
            if not isinstance(source_id, str) or not source_id:
                raise WriteRefused(
                    f"items[{idx}].evidence[{a_idx}] missing source_id",
                    site="research.capture.source-unknown",
                )
            if not isinstance(material_relpath, str) or not material_relpath:
                raise WriteRefused(
                    f"items[{idx}].evidence[{a_idx}] missing material_relpath",
                    site="research.capture.material-unsafe-path",
                )
            expected_sha_raw = ev.get("expected_material_sha256")
            expected_sha: str | None = None
            if expected_sha_raw is not None:
                if not isinstance(expected_sha_raw, str) or DIGEST_RE.fullmatch(expected_sha_raw) is None:
                    raise WriteRefused(
                        f"items[{idx}].evidence[{a_idx}] expected_material_sha256 must be 64 lowercase hex",
                        site="research.capture.material-sha-mismatch",
                    )
                expected_sha = expected_sha_raw

            ev_specs.append((etype, ev, source_id, material_relpath, expected_sha))

        validated_items.append({
            "workspace_id": workspace_id,
            "statement": statement,
            "conditions": cond_raw,
            "limitations": limitations_raw,
            "concepts": raw_item.get("concepts"),
            "supersedes": supersedes,
            "caller_metadata": meta_raw,
            "evidence": ev_specs,
        })

    normalized_raw = [cast("dict[str, object]", dict(cast("Mapping[str, object]", item))) for item in items_raw]
    payload_sha256 = hashlib.sha256(
        canonical_json_bytes({"items": normalized_raw})
    ).hexdigest()
    return idem_key, normalized_raw, validated_items, payload_sha256, allowed_workspaces


def _verify_and_prepare_capture_items(
    repo: Repo,
    validated_items: Sequence[Mapping[str, object]],
    items_raw: Sequence[Mapping[str, object]] | None = None,
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    """Verify concepts and material evidence for validated capture items with zero writes."""
    pinned_cache: dict[tuple[str, str, str | None], PinnedMaterial] = {}
    prepared_items: list[dict[str, object]] = []
    pinned_items: list[dict[str, object]] = []
    preview_rows: list[dict[str, object]] = []

    for idx, item in enumerate(validated_items):
        concept_ids = _resolve_concepts(repo, item["concepts"])
        prepared_anchors: list[dict[str, object]] = []
        preview_anchors: list[dict[str, object]] = []
        pinned_ev_list: list[dict[str, object]] = []

        for etype, ev, source_id, material_relpath, expected_sha in cast(
            "list[tuple[str, Mapping[str, object], str, str, str | None]]", item["evidence"]
        ):
            cache_key = (source_id, material_relpath, expected_sha)
            pinned_found = pinned_cache.get(cache_key)
            if pinned_found is None:
                try:
                    pinned = read_pinned_material(
                        repo,
                        source_id=source_id,
                        material_relpath=material_relpath,
                        expected_sha256=expected_sha,
                    )
                except EvidenceVerifyError as exc:
                    _raise_for_verify_error(exc)
                pinned_cache[cache_key] = pinned
            else:
                pinned = pinned_found

            try:
                anchor_status, canonical_locator, canonical_evidence, extractor = verify_pdf_evidence(
                    pinned.content,
                    evidence_type=etype,
                    spec=ev,
                )
            except EvidenceVerifyError as exc:
                _raise_for_verify_error(exc)

            locator_check, evidence_check = canonical_anchor_payload(
                evidence_type=etype,
                spec=ev,
            )
            assert canonical_locator == locator_check and canonical_evidence == evidence_check

            pinned_ev = dict(ev)
            pinned_ev["material_relpath"] = pinned.canonical_relpath
            pinned_ev["expected_material_sha256"] = pinned.sha256
            pinned_ev_list.append(pinned_ev)

            prepared_anchors.append({
                "source_id": source_id,
                "material_relpath": pinned.canonical_relpath,
                "material_sha256": pinned.sha256,
                "evidence_type": etype,
                "normalization_version": NORMALIZATION_VERSION,
                "locator": canonical_locator,
                "evidence": canonical_evidence,
                "capture_verification": {
                    "status": anchor_status,
                    "extractor": extractor,
                    "manifest_status_at_capture": pinned.manifest_status,
                },
            })
            preview_anchors.append({
                "source_id": source_id,
                "material_relpath": pinned.canonical_relpath,
                "material_sha256": pinned.sha256,
                "manifest_status": pinned.manifest_status,
                "evidence_type": etype,
                "locator": canonical_locator,
                "evidence": canonical_evidence,
                "status": anchor_status,
                "extractor": extractor,
            })

        base_raw = dict(items_raw[idx]) if items_raw is not None else {
            k: v for k, v in item.items() if k != "evidence" and v is not None
        }
        base_raw["evidence"] = pinned_ev_list
        pinned_items.append(base_raw)

        prepared_items.append({
            "workspace_id": item["workspace_id"],
            "statement": item["statement"],
            "conditions": item["conditions"],
            "limitations": item["limitations"],
            "concept_ids": concept_ids,
            "supersedes": item["supersedes"],
            "caller_metadata": item["caller_metadata"],
            "anchors": prepared_anchors,
        })
        preview_rows.append({
            "workspace_id": item["workspace_id"],
            "statement": normalize_ws(cast(str, item["statement"])),
            "conditions": item["conditions"] or {},
            "limitations": normalize_ws(cast(str, item["limitations"])),
            "concepts": concept_ids,
            "supersedes": item["supersedes"],
            "caller_metadata": item["caller_metadata"] or {},
            "anchors": preview_anchors,
        })

    return prepared_items, pinned_items, preview_rows


def prepare_capture_items(
    root: Path,
    draft_obj: Mapping[str, object],
    *,
    repo: Repo,
    channel: str = "operator",
    now: dt.datetime | None = None,
    allowed_workspace_filter: set[str] | frozenset[str] | None = None,
) -> dict[str, object]:
    """Side-effect-free preflight and material digest pinning for ``research.capture``."""
    current_now = now if now is not None else observations.now()
    delegation, delegation_sha, err_kind, err_msg = _read_delegation(
        root, channel=channel, now=current_now
    )
    if err_kind == "invalid":
        raise OutOfScope(err_msg or "invalid delegation", site="research.capture.delegation-invalid")
    if err_kind == "inactive":
        raise OutOfScope(err_msg or "inactive delegation", site="research.capture.delegation-inactive")
    assert delegation is not None and delegation_sha is not None

    _, items_raw, validated_items, _unpinned_sha, allowed_workspaces = _validate_capture_draft_items(
        repo,
        draft_obj,
        delegation,
        allowed_workspace_filter=allowed_workspace_filter,
    )
    prepared_items, pinned_items, preview_rows = _verify_and_prepare_capture_items(
        repo, validated_items, items_raw=items_raw
    )
    supersedes_targets = {
        cast(str, item["supersedes"])
        for item in validated_items
        if item.get("supersedes") is not None
    }
    if supersedes_targets:
        store = ResearchStore(root)
        with store.locked(create=False, shared=True, recover=False) as present:
            if not present:
                first_missing = sorted(supersedes_targets)[0]
                raise WriteRefused(
                    f"supersedes targets unknown observation {first_missing!r}",
                    site="research.capture.bad-draft",
                )
            if store.has_pending_journal():
                raise ValidationFailed(
                    "research store needs operator recovery first",
                    site="research.capture.store-unavailable",
                )
            for sup_id in sorted(supersedes_targets):
                sup_path = store.root / "observations" / f"{sup_id}.json"
                if not sup_path.exists():
                    raise WriteRefused(
                        f"supersedes targets unknown observation {sup_id!r}",
                        site="research.capture.bad-draft",
                    )
                superseded = store.read_observation(sup_id)
                if superseded["workspace_id"] not in allowed_workspaces:
                    raise OutOfScope(
                        "supersedes targets an observation outside the delegated workspaces",
                        site="research.capture.workspace-not-delegated",
                    )

    pinned_draft: dict[str, object] = {"items": pinned_items}
    payload_sha256 = hashlib.sha256(canonical_json_bytes(pinned_draft)).hexdigest()
    return {
        "delegation_sha256": delegation_sha,
        "allowed_workspaces": sorted(allowed_workspaces),
        "max_per_batch": cast(int, delegation["max_per_batch"]),
        "max_per_session": cast(int, delegation["max_per_session"]),
        "max_occurrences_per_session": cast(int, delegation["max_occurrences_per_session"]),
        "max_payload_bytes": cast(int, delegation["max_payload_bytes"]),
        "pinned_draft": pinned_draft,
        "payload_sha256": payload_sha256,
        "prepared_items": prepared_items,
        "preview_items": preview_rows,
    }


@register("research.capture", kind="command", lock="shared", effects=OperationEffects.PRIVATE_MEMORY_WRITE)
def research_capture(ctx: OpContext, req: dict[str, object]) -> Result:
    """Capture one or more verified research observations into private memory."""
    if open_view(ctx.root) is not None:
        raise OutOfScope(
            "research.capture is unavailable inside a read-only research view",
            site="research.capture.delegation-inactive",
        )
    now = observations.now()
    broker = current_research_broker()
    ingress, broker_profile, effective_channel, session_id = _identity_for_call(
        ctx, broker, req.get("session")
    )

    delegation, delegation_sha, err_kind, err_msg = _read_delegation(
        ctx.root, channel=effective_channel, now=now
    )
    if err_kind == "invalid":
        raise OutOfScope(err_msg or "invalid delegation", site="research.capture.delegation-invalid")
    if err_kind == "inactive":
        raise OutOfScope(err_msg or "inactive delegation", site="research.capture.delegation-inactive")
    assert delegation is not None and delegation_sha is not None

    try:
        raw_bytes = _load_capture_draft_bytes(req)
    except WriteRefused as exc:
        if exc.site is None:
            raise WriteRefused(str(exc), site="research.capture.bad-draft") from exc
        raise

    max_bytes = cast(int, delegation["max_payload_bytes"])
    if len(raw_bytes) > max_bytes:
        raise WriteRefused(
            f"research capture draft ({len(raw_bytes)} bytes) exceeds max_payload_bytes ({max_bytes})",
            site="research.capture.bad-draft",
        )

    try:
        draft_obj = parse_strict_json_object(raw_bytes, source_label="research draft")
    except PrivateJournalError as exc:
        raise WriteRefused(str(exc), site="research.capture.bad-draft") from exc

    repo = ctx.repo()
    idem_key, _, validated_items, payload_sha256, allowed_workspaces = _validate_capture_draft_items(
        repo,
        draft_obj,
        delegation,
        cli_idem=req.get("idempotency_key"),
    )
    store = ResearchStore(ctx.root)

    # An exact retry returns the committed outcome before any evidence is
    # re-verified: the replay reports a historical commit, not a fresh
    # assertion, so a source changed or unmounted since must not turn a
    # successful write into an apparent failure. Authorization above
    # (delegation, workspaces, batch limit) still applies to the retry.
    if idem_key is not None:
        replay = _committed_capture(ctx.root, store, idem_key, payload_sha256, allowed_workspaces)
        if replay is not None:
            return Result(replay)

    prepared_items, _, _ = _verify_and_prepare_capture_items(repo, validated_items)

    runtime_prov: dict[str, object] = {
        "ingress": ingress,
        "broker_profile": broker_profile,
        "channel": effective_channel,
        "session_id": session_id,
        "delegation_sha256": delegation_sha,
    }

    try:
        # Recovery before a capture replays only transactions inside this
        # delegation's workspaces; anything else waits for the operator.
        with store.locked(
            create=True, shared=False, recover=True, recover_scope=allowed_workspaces
        ):
            result_payload = store.capture_batch(
                prepared_items=prepared_items,
                runtime_provenance=runtime_prov,
                session_id=session_id,
                max_per_session=cast(int, delegation["max_per_session"]),
                max_occurrences_per_session=cast(int, delegation["max_occurrences_per_session"]),
                now=now,
                idempotency_key=idem_key,
                payload_sha256=payload_sha256,
                workspace_scope=allowed_workspaces,
            )
    except ResearchScopeError as exc:
        raise OutOfScope(str(exc), site="research.capture.workspace-not-delegated") from exc
    except ResearchRecoveryRequiredError as exc:
        raise ValidationFailed(
            f"research store needs operator recovery first: {exc}",
            site="research.capture.store-unavailable",
        ) from exc
    except ResearchIdempotencyConflictError as exc:
        raise IdempotencyConflict(str(exc), site="research.capture.idempotency-conflict") from exc
    except ResearchQuotaExceededError as exc:
        raise OutOfScope(str(exc), site="research.capture.session-quota-exceeded") from exc
    except (ResearchCollisionError, ResearchCorruptRecordError, ResearchStoreError) as exc:
        raise ValidationFailed(str(exc), site="research.capture.store-unavailable") from exc

    return Result(result_payload)


def broker_delegation_scope(
    root: Path,
    broker: ResearchBrokerContext | None,
    *,
    now: dt.datetime,
    denied_site: str,
) -> set[str] | None:
    """When invoked via restricted ``research`` broker or view, return active ``allowed_workspaces``."""
    view = open_view(root)
    broker_scope: set[str] | None = None
    if broker is not None:
        delegation, _, err_kind, err_msg = _read_delegation(
            root, channel=broker.channel, now=now
        )
        if err_kind is not None or delegation is None:
            raise OutOfScope(err_msg or "research delegation unavailable", site=denied_site)
        broker_scope = set(cast("list[str]", delegation["allowed_workspaces"]))
    if view is not None:
        if view.state in {"absent", "recovery-required", "unavailable", "corrupt"} and broker is None:
            return broker_scope
        view_scope = set(view.allowed_workspaces)
        return view_scope if broker_scope is None else (broker_scope & view_scope)
    return broker_scope


def observation_rows_with_status(
    ctx: OpContext,
    repo: Repo,
    *,
    allowed_workspaces: set[str] | None,
    ws_filter: object,
    include_archived: bool,
) -> tuple[str, str | None, list[dict[str, object]], int, int]:
    """Read scoped observations and explicit store state/reason without writing."""
    view = open_view(ctx.root)
    state_reason: str | None = None
    effective_allowed = allowed_workspaces
    if view is not None:
        if view.state in {
            "absent",
            "delegation-inactive",
            "recovery-required",
            "unavailable",
            "corrupt",
        }:
            return view.state, view.reason, [], 0, view.unreadable_source_records
        if view.state == "empty":
            return "empty", view.reason, [], 0, view.unreadable_source_records
        view_allowed = set(view.allowed_workspaces)
        effective_allowed = (
            view_allowed if effective_allowed is None else (effective_allowed & view_allowed)
        )
        store = view.open_store(ctx.root)
        try:
            with store.locked(create=False, shared=True, recover=False) as present:
                if not present:
                    return "corrupt", "materialized research view directory missing", [], 0, 0
                obs_list, anchors_by_id, lifecycle_by_obs, unreadable = store.scan_observations()
        except ResearchCorruptRecordError as exc:
            return "corrupt", str(exc), [], 0, 0
        except ResearchStoreError as exc:
            return "unavailable", str(exc), [], 0, 0
        unreadable = max(unreadable, view.unreadable_source_records)
        state_reason = view.reason
    else:
        store = ResearchStore(ctx.root)
        with store.locked(create=False, shared=True, recover=False) as present:
            if not present:
                return "absent", None, [], 0, 0
            if store.has_pending_journal():
                return (
                    "recovery-required",
                    "pending uncommitted research journal requires recovery",
                    [],
                    0,
                    0,
                )
            obs_list, anchors_by_id, lifecycle_by_obs, unreadable = store.scan_observations()

    links_map = _canonical_obs_links(repo)
    freshness_cache: dict[str, str] = {}
    rows: list[dict[str, object]] = []
    excluded_archived = 0
    scoped_present = False

    for obs in obs_list:
        obs_id = cast(str, obs["observation_id"])
        workspace_id = cast(str, obs["workspace_id"])
        if effective_allowed is not None and workspace_id not in effective_allowed:
            continue
        scoped_present = True
        if ws_filter is not None and workspace_id != ws_filter:
            continue

        events = lifecycle_by_obs.get(obs_id, [])
        lifecycle_state, semantic_review = derive_lifecycle_state(events)

        if not include_archived and lifecycle_state in DEFAULT_EXCLUDED_STATES:
            excluded_archived += 1
            continue

        concept_ids = list(cast("list[str]", obs["concept_ids"]))
        anchor_ids = list(cast("list[str]", obs["anchor_ids"]))
        obs_anchors = [anchors_by_id[aid] for aid in anchor_ids if aid in anchors_by_id]
        source_ids = sorted({cast(str, a["source_id"]) for a in obs_anchors})

        anchor_freshness: list[str] = []
        anchor_statuses: list[str] = []
        for a in obs_anchors:
            aid = cast(str, a["anchor_id"])
            if aid not in freshness_cache:
                f_status, _, _ = _live_anchor_freshness(repo, a)
                freshness_cache[aid] = f_status
            anchor_freshness.append(freshness_cache[aid])
            c_ver = cast("Mapping[str, object]", a["capture_verification"])
            anchor_statuses.append(cast(str, c_ver["status"]))

        material_freshness = _worst_freshness(anchor_freshness)
        canonical_status = _canonical_status(links_map.get(obs_id))
        rows.append({
            "observation_id": obs_id,
            "statement": cast(str, obs["statement"]),
            "workspace_id": workspace_id,
            "source_ids": source_ids,
            "material_freshness": material_freshness,
            "anchor_statuses": sorted(set(anchor_statuses)),
            "claim_support": "unchecked",
            "semantic_review": semantic_review,
            "lifecycle_state": lifecycle_state,
            "canonical_status": canonical_status,
            "concepts": concept_ids,
            "created_at": cast(str, obs["created_at"]),
            "snippet_locator": store.format_locator_snippet(obs_anchors),
            "_anchors": obs_anchors,
            "_conditions": obs.get("conditions") or {},
            "_limitations": obs["limitations"],
        })

    if scoped_present:
        return "available", state_reason, rows, excluded_archived, unreadable
    if unreadable > 0:
        return (
            "corrupt",
            f"{unreadable} corrupt or unreadable source record(s)",
            [],
            0,
            unreadable,
        )
    return "empty", state_reason, [], 0, 0


def observation_rows(
    ctx: OpContext,
    repo: Repo,
    *,
    allowed_workspaces: set[str] | None,
    ws_filter: object,
    include_archived: bool,
) -> tuple[str, list[dict[str, object]], int, int]:
    """Read scoped observations and their shared status without recovering or writing."""
    state, _reason, rows, excluded_archived, unreadable = observation_rows_with_status(
        ctx,
        repo,
        allowed_workspaces=allowed_workspaces,
        ws_filter=ws_filter,
        include_archived=include_archived,
    )
    norm_state = "ok" if state in {"available", "empty"} else state
    return norm_state, rows, excluded_archived, unreadable


@register("research.search", kind="query", lock="shared", effects=OperationEffects.READ)
def research_search(ctx: OpContext, req: dict[str, object]) -> Result:
    """Search durable private research observations under shared read lock (zero writes)."""
    now = observations.now()
    broker = current_research_broker()
    allowed_workspaces = broker_delegation_scope(
        ctx.root,
        broker,
        now=now,
        denied_site="research.search.workspace-not-delegated",
    )

    ws_filter = req.get("workspace")
    if ws_filter is not None:
        if not isinstance(ws_filter, str) or not ws_filter.strip():
            raise WriteRefused("invalid --workspace filter", site="research.search.bad-request")
        if allowed_workspaces is not None and ws_filter not in allowed_workspaces:
            raise OutOfScope(
                f"workspace {ws_filter!r} is outside research broker allowed_workspaces",
                site="research.search.workspace-not-delegated",
            )

    limit_raw = req.get("limit", 20)
    offset_raw = req.get("offset", 0)
    if (
        type(limit_raw) is not int
        or not 1 <= limit_raw <= MAX_SEARCH_LIMIT
        or type(offset_raw) is not int
        or offset_raw < 0
    ):
        raise WriteRefused(
            f"limit must be 1..{MAX_SEARCH_LIMIT} and offset >= 0",
            site="research.search.bad-request",
        )

    sha_filter_raw = req.get("material_sha256")
    sha_filter: str | None = None
    if sha_filter_raw is not None:
        if not isinstance(sha_filter_raw, str):
            raise WriteRefused("invalid --material-sha256", site="research.search.bad-request")
        bare = sha_filter_raw[len("sha256:"):] if sha_filter_raw.startswith("sha256:") else sha_filter_raw
        if DIGEST_RE.fullmatch(bare) is None:
            raise WriteRefused(
                "material_sha256 must be 64 lowercase hex digits",
                site="research.search.bad-request",
            )
        sha_filter = bare

    ev_filter = req.get("evidence_type")
    if ev_filter is not None and ev_filter not in _VALID_EVIDENCE_FILTER:
        raise WriteRefused(
            f"invalid --evidence-type {ev_filter!r}",
            site="research.search.bad-request",
        )

    lifecycle_filter = req.get("lifecycle")
    if lifecycle_filter is not None and lifecycle_filter not in _VALID_LIFECYCLE_FILTER:
        raise WriteRefused(
            f"invalid --lifecycle {lifecycle_filter!r}",
            site="research.search.bad-request",
        )

    freshness_filter = req.get("freshness")
    if freshness_filter is not None and freshness_filter not in _VALID_FRESHNESS_FILTER:
        raise WriteRefused(
            f"invalid --freshness {freshness_filter!r}",
            site="research.search.bad-request",
        )

    review_filter = req.get("review_status")
    if review_filter is not None and review_filter not in _VALID_REVIEW_FILTER:
        raise WriteRefused(
            f"invalid --review-status {review_filter!r}",
            site="research.search.bad-request",
        )

    empty_obs_sha = hashlib.sha256(canonical_json_bytes([])).hexdigest()
    expected_obs = req.get("expected_observations")
    clean_expected = (
        expected_obs[len("sha256:"):]
        if isinstance(expected_obs, str) and expected_obs.startswith("sha256:")
        else expected_obs
    )
    try:
        state, state_reason, rows, excluded_archived, unreadable = observation_rows_with_status(
            ctx, ctx.repo(), allowed_workspaces=allowed_workspaces, ws_filter=ws_filter,
            include_archived=bool(req.get("include_archived", False)) or lifecycle_filter is not None,
        )
    except ResearchStoreError as exc:
        raise ValidationFailed(str(exc), site="research.search.store-unavailable") from exc

    if state == "absent":
        if isinstance(clean_expected, str) and clean_expected and clean_expected != empty_obs_sha:
            raise StaleSnapshot(
                f"research search results changed since expected_observations {clean_expected!r}",
                site="research.search.stale-observations",
            )
        return Result({
            "schema_version": 1,
            "contract": "research-search-v1",
            "status": "ok",
            "reason": state_reason,
            "recovery_pending": False,
            "store_available": False,
            "remedy": None,
            "total_matched": 0,
            "returned": 0,
            "has_more": False,
            "observations_sha256": empty_obs_sha,
            "coverage": {
                "index_basis": "live-scan",
                "excluded_archived_count": 0,
                "unreadable_records": 0,
            },
            "hits": [],
        })
    if state in {"recovery-required", "delegation-inactive", "unavailable", "corrupt"}:
        recovery_pending = state == "recovery-required"
        return Result({
            "schema_version": 1,
            "contract": "research-search-v1",
            "status": state,
            "reason": state_reason,
            "recovery_pending": recovery_pending,
            "store_available": recovery_pending,
            "remedy": (
                ".venv/bin/python tools/los.py research-recover --json"
                if recovery_pending
                else None
            ),
            "total_matched": 0,
            "returned": 0,
            "has_more": False,
            "observations_sha256": empty_obs_sha,
            "coverage": {
                "index_basis": "live-scan",
                "excluded_archived_count": excluded_archived,
                "unreadable_records": unreadable,
            },
            "hits": [],
        })

    source_filter = req.get("source")
    concept_filter = req.get("concept")
    query_raw = req.get("query")
    query_terms = (
        [tok for tok in normalize_ws(query_raw).casefold().split() if tok]
        if isinstance(query_raw, str) and query_raw.strip()
        else []
    )
    matched_hits: list[dict[str, object]] = []
    for row in rows:
        obs_anchors = cast("list[dict[str, object]]", row.pop("_anchors"))
        conditions = cast("Mapping[str, object]", row.pop("_conditions"))
        limitations = cast(str, row.pop("_limitations"))
        if lifecycle_filter is not None and row["lifecycle_state"] != lifecycle_filter:
            continue
        if review_filter is not None and row["semantic_review"] != review_filter:
            continue
        if isinstance(concept_filter, str) and concept_filter:
            if concept_filter not in cast("list[str]", row["concepts"]):
                continue
        if isinstance(source_filter, str) and source_filter:
            if source_filter not in cast("list[str]", row["source_ids"]):
                continue
        if sha_filter is not None and not any(a["material_sha256"] == sha_filter for a in obs_anchors):
            continue
        if ev_filter is not None and not any(a["evidence_type"] == ev_filter for a in obs_anchors):
            continue
        if freshness_filter is not None and row["material_freshness"] != freshness_filter:
            continue
        if query_terms:
            pieces = [
                cast(str, row["statement"]), limitations, cast(str, row["workspace_id"]),
                *cast("list[str]", row["concepts"]), *cast("list[str]", row["source_ids"]),
            ]
            for val in conditions.values():
                if isinstance(val, str):
                    pieces.append(val)
                elif isinstance(val, list):
                    pieces.extend(str(item) for item in val)
            for a in obs_anchors:
                ev_obj = cast("Mapping[str, object]", a.get("evidence") or {})
                for val in ev_obj.values():
                    if isinstance(val, str):
                        pieces.append(val)
            haystack = " ".join(pieces).casefold()
            if not all(term in haystack for term in query_terms):
                continue
        matched_hits.append(row)

    matched_hits.sort(
        key=lambda row: (str(row["created_at"]), str(row["observation_id"])),
        reverse=True,
    )
    observations_sha256 = hashlib.sha256(canonical_json_bytes(matched_hits)).hexdigest()
    expected_obs = req.get("expected_observations")
    if isinstance(expected_obs, str) and expected_obs:
        clean_expected = (
            expected_obs[len("sha256:"):] if expected_obs.startswith("sha256:") else expected_obs
        )
        if clean_expected != observations_sha256:
            raise StaleSnapshot(
                f"research search results changed since expected_observations {clean_expected!r}",
                site="research.search.stale-observations",
            )

    paged = matched_hits[offset_raw : offset_raw + limit_raw]
    return Result({
        "schema_version": 1,
        "contract": "research-search-v1",
        "status": "ok",
        "reason": state_reason,
        "recovery_pending": False,
        "store_available": True,
        "remedy": None,
        "total_matched": len(matched_hits),
        "returned": len(paged),
        "has_more": (offset_raw + len(paged)) < len(matched_hits),
        "observations_sha256": observations_sha256,
        "coverage": {
            "index_basis": "live-scan",
            "excluded_archived_count": excluded_archived,
            "unreadable_records": unreadable,
        },
        "hits": paged,
    })


QUALIFIED_FIELDS = ("statement", "conditions", "limitations")
INSPECT_COMPACT_CONTRACT = "research-inspect-compact-v1"


def qualified_statement(
    statement: str, conditions: object, limitations: object, *, max_bytes: int | None,
) -> dict[str, object]:
    """RECE D5/A2: a statement with its qualifications as one value, never a cut string.

    Absent qualifications are ``{}`` and ``""``. When the whole unit exceeds ``max_bytes``,
    every non-empty field is withheld as ``null`` and named in ``truncated``, so a reader
    never gets an assertion that silently lost its conditions or limitations.
    """
    unit: dict[str, object] = {
        "text": statement,
        "conditions": dict(conditions) if isinstance(conditions, Mapping) else {},
        "limitations": limitations if isinstance(limitations, str) else "",
        "truncated": [],
    }
    if max_bytes is None or len(canonical_json_bytes(unit)) <= max_bytes:
        return unit
    withheld = [name for name, key in zip(QUALIFIED_FIELDS, ("text", "conditions", "limitations"), strict=True)
                if unit[key]]
    for name, key in zip(QUALIFIED_FIELDS, ("text", "conditions", "limitations"), strict=True):
        if name in withheld:
            unit[key] = None
    unit["truncated"] = withheld
    return unit


def observation_revision(
    *,
    observation_id: str,
    record_sha256: str,
    lifecycle_state: str | None,
    semantic_review: str,
    canonical_status: str,
    canonical_links: Sequence[Mapping[str, str]],
    claim_support: str,
    material_freshness: str,
    source_identity: Sequence[Mapping[str, object]],
) -> str:
    """RECE D6 (+A1 canonical links): the observation's current scientific-state identity.

    Covers the immutable record digest and every mutable epistemic state research-inspect
    serves; excludes query, rank, budget and presentation, so it names state, not delivery.
    """
    payload = {
        "observation_id": observation_id,
        "record_sha256": record_sha256,
        "lifecycle_state": lifecycle_state,
        "semantic_review": semantic_review,
        "canonical_status": canonical_status,
        "canonical_links": [dict(row) for row in canonical_links],
        "claim_support": claim_support,
        "material_freshness": material_freshness,
        "source_identity": sorted((dict(row) for row in source_identity), key=lambda row: str(row["anchor_id"])),
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _inspect_degraded_result(
    status: str,
    *,
    reason: str | None = None,
    recovery_pending: bool = False,
    compact: bool = False,
) -> Result:
    remedy = (
        ".venv/bin/python tools/los.py research-recover --json"
        if recovery_pending
        else None
    )
    if compact:
        return Result({
            "schema_version": 1,
            "contract": INSPECT_COMPACT_CONTRACT,
            "status": status,
            "reason": reason,
            "recovery_pending": recovery_pending,
            "remedy": remedy,
            "observation_id": None,
            "statement": None,
            "workspace_id": None,
            "source_ids": [],
            "lifecycle_state": None,
            "semantic_review": "unreviewed",
            "canonical_status": "unpromoted",
            "claim_support": "unchecked",
            "material_freshness": "unknown",
            "revision": None,
            "follow_up": None,
        })
    return Result({
        "schema_version": 1,
        "contract": "research-inspect-v1",
        "status": status,
        "reason": reason,
        "recovery_pending": recovery_pending,
        "remedy": remedy,
        "observation": None,
        "anchors": [],
        "lifecycle_state": None,
        "lifecycle_events": [],
        "occurrence_count": 0,
        "canonical_status": "unpromoted",
        "promoted_note_ids": [],
        "canonical_links": [],
        "claim_support": "unchecked",
        "semantic_review": "unreviewed",
        "source_identity": [],
        "material_freshness": "unknown",
        "primary_checks": [],
        "next_commands": [remedy] if remedy else [],
    })


@register("research.inspect", kind="query", lock="shared", effects=OperationEffects.READ)
def research_inspect(ctx: OpContext, req: dict[str, object]) -> Result:
    """Inspect one private research observation, its anchors, lifecycle, and live material state."""
    now = observations.now()
    broker = current_research_broker()
    allowed_workspaces = broker_delegation_scope(
        ctx.root,
        broker,
        now=now,
        denied_site="research.inspect.workspace-not-delegated",
    )

    obs_id = req.get("observation")
    if not isinstance(obs_id, str) or OBS_ID_RE.fullmatch(obs_id) is None:
        raise WriteRefused(
            f"invalid observation identifier: {obs_id!r} (expected obs-<24hex>)",
            site="research.inspect.bad-observation",
        )
    compact = bool(req.get("compact", False))
    verify_primary = bool(req.get("verify_primary", False))
    if compact and verify_primary:
        # RECE A4: the compact projection has no place for primary-check results; never drop them.
        raise WriteRefused(
            "--compact cannot be combined with --verify-primary; run research-inspect "
            f"{obs_id} --verify-primary for the full record with its primary checks",
            site="research.inspect.compact-verify-primary",
            exit_code=2,
        )

    view = open_view(ctx.root)
    if view is not None:
        if view.state in {"delegation-inactive", "recovery-required", "unavailable", "corrupt"}:
            return _inspect_degraded_result(
                view.state,
                reason=view.reason,
                recovery_pending=view.state == "recovery-required",
                compact=compact,
            )
        if view.state in {"absent", "empty"}:
            raise NotFound(
                "observation",
                obs_id,
                [],
                site="research.inspect.unknown-observation",
            )
        view_allowed = set(view.allowed_workspaces)
        allowed_workspaces = (
            view_allowed if allowed_workspaces is None else (allowed_workspaces & view_allowed)
        )
        store = view.open_store(ctx.root)
    else:
        store = ResearchStore(ctx.root)

    try:
        with store.locked(create=False, shared=True, recover=False) as present:
            if not present:
                raise NotFound(
                    "observation",
                    obs_id,
                    (),
                    site="research.inspect.unknown-observation",
                )
            if store.has_pending_journal():
                return _inspect_degraded_result(
                    "recovery-required",
                    reason="pending uncommitted research journal requires recovery",
                    recovery_pending=True,
                    compact=compact,
                )
            obs_path = store.root / "observations" / f"{obs_id}.json"
            if not obs_path.exists() and not obs_path.is_symlink():
                # A confined caller learns nothing about other workspaces'
                # observation IDs from a miss.
                candidates = [] if allowed_workspaces is not None else [
                    p.stem
                    for p in sorted((store.root / "observations").glob("obs-*.json"))
                    if p.is_file() and not p.is_symlink()
                ][:50]
                raise NotFound(
                    "observation",
                    obs_id,
                    candidates,
                    site="research.inspect.unknown-observation",
                )
            obs = store.read_observation(obs_id)
            if allowed_workspaces is not None and obs["workspace_id"] not in allowed_workspaces:
                raise OutOfScope(
                    f"observation {obs_id} belongs to workspace {obs['workspace_id']!r} "
                    "outside research broker allowed_workspaces",
                    site="research.inspect.workspace-not-delegated",
                )
            anchors = [
                store.read_anchor(aid) for aid in cast("list[str]", obs["anchor_ids"])
            ]
            events = store.read_lifecycle(obs_id)
            occ_count = store.count_occurrences(obs_id)
    except ResearchCorruptRecordError as exc:
        raise ValidationFailed(str(exc), site="research.inspect.corrupt-record") from exc
    except ResearchStoreError as exc:
        raise ValidationFailed(str(exc), site="research.inspect.store-unavailable") from exc

    repo = ctx.repo()
    links = _canonical_links_for(repo, obs_id)
    promoted = sorted(links.get("preserves", set()))
    lifecycle_state, semantic_review = derive_lifecycle_state(events)

    source_identities: list[dict[str, object]] = []
    freshness_list: list[str] = []
    primary_checks: list[dict[str, object]] = []

    for anchor in anchors:
        freshness, src_status, observed_sha = _live_anchor_freshness(repo, anchor)
        freshness_list.append(freshness)
        source_identities.append({
            "anchor_id": anchor["anchor_id"],
            "source_id": anchor["source_id"],
            "material_relpath": anchor["material_relpath"],
            "expected_sha256": anchor["material_sha256"],
            "observed_sha256": observed_sha,
            "source_identity": src_status,
            "material_freshness": freshness,
        })
        if verify_primary:
            anchor_id = cast(str, anchor["anchor_id"])
            try:
                pinned = read_pinned_material(
                    repo,
                    source_id=cast(str, anchor["source_id"]),
                    material_relpath=cast(str, anchor["material_relpath"]),
                    expected_sha256=cast(str, anchor["material_sha256"]),
                )
                etype = cast(str, anchor["evidence_type"])
                locator = cast("Mapping[str, object]", anchor["locator"])
                evidence = cast("Mapping[str, object]", anchor["evidence"])
                spec: dict[str, object] = dict(evidence)
                if etype == "text-quote":
                    spec["page_start"] = locator["page_start"]
                    spec["page_end"] = locator["page_end"]
                else:
                    spec["page"] = locator["page"]
                status, _, _, extractor = verify_pdf_evidence(
                    pinned.content, evidence_type=etype, spec=spec
                )
                primary_checks.append({
                    "anchor_id": anchor_id,
                    "ok": True,
                    "status": status,
                    "extractor": extractor,
                    "observed_sha256": pinned.sha256,
                })
            except EvidenceVerifyError as exc:
                primary_checks.append({
                    "anchor_id": anchor_id,
                    "ok": False,
                    "reason": exc.reason,
                    "detail": exc.message,
                })

    canonical_status = _canonical_status(links)
    canonical_links = _canonical_link_rows(links)
    material_freshness = _worst_freshness(freshness_list)
    if compact:
        # RECE 2c: the complete stored scientific unit and its current epistemic state.
        return Result({
            "schema_version": 1,
            "contract": INSPECT_COMPACT_CONTRACT,
            "status": "ok",
            "reason": None,
            "recovery_pending": False,
            "remedy": None,
            "observation_id": obs_id,
            "statement": qualified_statement(
                cast(str, obs["statement"]), obs.get("conditions"), obs.get("limitations"), max_bytes=None,
            ),
            "workspace_id": obs["workspace_id"],
            "source_ids": sorted({cast(str, anchor["source_id"]) for anchor in anchors}),
            "lifecycle_state": lifecycle_state,
            "semantic_review": semantic_review,
            "canonical_status": canonical_status,
            "claim_support": "unchecked",
            "material_freshness": material_freshness,
            "revision": observation_revision(
                observation_id=obs_id,
                record_sha256=cast(str, obs["record_sha256"]),
                lifecycle_state=lifecycle_state,
                semantic_review=semantic_review,
                canonical_status=canonical_status,
                canonical_links=canonical_links,
                claim_support="unchecked",
                material_freshness=material_freshness,
                source_identity=source_identities,
            ),
            "follow_up": f"research-inspect {obs_id}",
        })
    next_cmds = [
        f".venv/bin/python tools/los.py research-inspect {obs_id} --verify-primary --json",
        ".venv/bin/python tools/los.py note-analysis-prepare --json",
    ]
    # RECE D5: the observation, statement and qualifications first, follow the envelope
    # status directly, so a prefix of the serialized answer keeps them.
    lead = ("observation_id", "statement", "conditions", "limitations")
    ordered_obs = {**{key: obs[key] for key in lead if key in obs},
                   **{key: value for key, value in obs.items() if key not in lead}}
    return Result({
        "schema_version": 1,
        "contract": "research-inspect-v1",
        "status": "ok",
        "observation": ordered_obs,
        "reason": None,
        "recovery_pending": False,
        "remedy": None,
        "anchors": anchors,
        "lifecycle_state": lifecycle_state,
        "lifecycle_events": events,
        "occurrence_count": occ_count,
        "canonical_status": canonical_status,
        "promoted_note_ids": promoted,
        "canonical_links": canonical_links,
        "claim_support": "unchecked",
        "semantic_review": semantic_review,
        "source_identity": source_identities,
        "material_freshness": material_freshness,
        "primary_checks": primary_checks,
        "next_commands": next_cmds,
    })


@register("research.recover", kind="command", lock="shared", effects=OperationEffects.PRIVATE_MEMORY_WRITE)
def research_recover(ctx: OpContext, req: dict[str, object]) -> Result:
    """Complete any interrupted research-store journal recovery cleanly under LOCK_EX."""
    del req  # no parameters beyond optional --json
    if open_view(ctx.root) is not None:
        raise OutOfScope(
            "research.recover is unavailable inside a read-only research view",
            site="research.recover.delegation-refused",
        )
    now = observations.now()
    broker = current_research_broker()
    allowed_workspaces = broker_delegation_scope(
        ctx.root,
        broker,
        now=now,
        denied_site="research.recover.delegation-refused",
    )

    store = ResearchStore(ctx.root)
    try:
        with store.locked(create=False, shared=False, recover=False) as present:
            if not present:
                return Result({
                    "schema_version": 1,
                    "contract": "research-recover-v1",
                    "status": "ok",
                    "store_available": False,
                    "replayed_journals": [],
                    "removed_temp_files": [],
                    "recovered_observation_ids": [],
                    "recovery_pending_after": False,
                })
            # A confined session replays only transactions wholly inside its
            # delegated workspaces; the operator CLI (scope None) replays all.
            replayed, removed, recovered_obs = store.recover(
                allowed_workspaces=allowed_workspaces
            )
            pending_after = store.has_pending_journal()
    except ResearchRecoveryRequiredError as exc:
        raise OutOfScope(str(exc), site="research.recover.delegation-refused") from exc
    except ResearchStoreError as exc:
        raise ValidationFailed(str(exc), site="research.recover.store-unavailable") from exc

    return Result({
        "schema_version": 1,
        "contract": "research-recover-v1",
        "status": "ok",
        "store_available": True,
        "replayed_journals": replayed,
        "removed_temp_files": removed,
        "recovered_observation_ids": recovered_obs,
        "recovery_pending_after": pending_after,
    })
