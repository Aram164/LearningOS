"""Deterministic causal resolver prototype (track #2, Phase 2A).

Two evidence planes, strictly separated:

- The EXECUTION plane (spans/events) says what the software appeared to do:
  which stage broke, whether rollback appeared to complete.
- The AUTHORITY plane (receipt, typed refusal, idempotency ledger, observed
  snapshot) decides what definitively happened.

The resolver joins them into one diagnosis. Its central rule: execution
telemetry informs, authority decides. A `rolled-back` observation plus an
`INTERNAL_FAILURE` response is AMBIGUOUS, never NOT_COMMITTED — telemetry is
weaker than the receipt/recovery machinery and must never promote an
indeterminate response into a definitive conclusion.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from learning_os.domain.codes import (
    AMBIGUOUS_MIGRATION,
    IDEMPOTENCY_CONFLICT,
    INVALID_REQUEST,
    OUT_OF_SCOPE,
    PROJECTION_FAILED,
    REVISION_CONFLICT,
    STALE_SNAPSHOT,
    UNCONFIRMED,
    UNKNOWN_CAPABILITY,
    VALIDATION_FAILED,
)
from learning_os.domain.failures import (
    ReplayEvidenceError,
    TransactionFailure,
    TransactionIdempotencyConflict,
)
from learning_os.store.contracts.gateway import GatewayRequestContext
from learning_os.store.diagnostics import conventions
from learning_os.store.diary import DiaryError, DiaryStore
from learning_os.store.evidence import verify_committed_evidence
from learning_os.store.fingerprint import FINGERPRINT_DEFINITION_VERSION, data_roots_fingerprint
from learning_os.store.loading.yamlio import UniqueKeySafeLoader
from learning_os.store.receipt_chain import has_unreceipted_history_or_drift

#: UI-side received outcomes that name a stage. Only transport losses map
#: today: an unreadable response means the child never answered, whatever
#: Core did or did not do. Anything else stays unstaged — the Core spans or
#: the response code must name it.
UI_RECEIVED_TO_STAGE = {
    "UNREADABLE_RESPONSE": "ui.transport",
}


#: Response code to the stage that produced it. INTERNAL_FAILURE and
#: IDEMPOTENCY_CONFLICT are deliberately absent: they name no stage, and the
#: spans must supply it.
CODE_TO_STAGE = {
    STALE_SNAPSHOT: "core.snapshot_guard",
    REVISION_CONFLICT: "core.revision_guard",
    INVALID_REQUEST: "core.admission",
    UNKNOWN_CAPABILITY: "core.admission",
    OUT_OF_SCOPE: "core.admission",
    AMBIGUOUS_MIGRATION: "core.admission",
    UNCONFIRMED: "core.approval",
    VALIDATION_FAILED: "core.validation",
    PROJECTION_FAILED: "core.projection",
}


#: Receipts, the idempotency ledger, unreadable files, and the keys the private diary holds.
type AuthorityFiles = tuple[list[dict], dict, list[str], frozenset[str]]


@dataclass
class AuthorityEvidence:
    """Everything that can prove (not merely suggest) an outcome."""

    request_id: str
    idempotency_key: str
    capability: str
    receipts: list[dict] = field(default_factory=list)
    ledger: dict = field(default_factory=dict)
    verified_receipt: dict | None = None
    kept_private: bool = False
    verification_error: str | None = None
    response_code: str | None = None
    response_codes: list = field(default_factory=list)
    response_replayed: bool = False
    response_snapshot_after: str | None = None
    response_transaction_id: str | None = None
    transport_error: str | None = None
    observed_snapshot: str | None = None
    #: True when the live manifest snapshot chains to a receipt at or after
    #: this write's own receipt: the projection is caught up past the
    #: commit, so the write is settled even though its exact snapshot is
    #: no longer live (JF-19). A manifest behind the commit — or showing
    #: a snapshot no receipt accounts for — leaves this False.
    superseded_snapshot: bool = False
    #: True when the live manifest matches no receipt yet the authored-data
    #: roots equal the newest receipt's recorded state: only
    #: ``system/schema/**`` / ``system/contracts/**`` moved since that
    #: receipt, so committed writes up to it are settled. A data move
    #: without a receipt — or a newest receipt too old to record the
    #: data-roots digest — leaves this False, keeping verify-observation.
    contract_only_drift: bool = False
    #: The newest receipt id behind ``contract_only_drift``, for the
    #: reason trail. None unless the drift was proven contract-only.
    contract_only_receipt_id: str | None = None
    #: True when the newest receipt predates the current fingerprint
    #: definition yet its recorded data-roots digest matches the digest
    #: recomputed under its own definition: the authored data is
    #: unchanged and only the snapshot meaning moved (see
    #: ``fingerprint_definition_transition_receipt``), so committed
    #: writes up to it are settled. Anything else leaves this False,
    #: keeping verify-observation.
    definition_transition_drift: bool = False
    #: The newest receipt id behind ``definition_transition_drift``,
    #: for the reason trail. None unless the transition was proven.
    definition_transition_receipt_id: str | None = None
    #: Authority files (relative paths) that yielded no evidence because
    #: they were unreadable, unparseable, or wrongly shaped. Skipped, never
    #: fatal — but recorded, so a corrupt receipt is explicit uncertainty
    #: rather than a silent absence.
    unreadable_authority: list[str] = field(default_factory=list)


def manifest_covers_receipt(receipts: list[dict], manifest_snapshot: str | None,
                            snapshot_after: str | None) -> bool:
    """Whether the live manifest is at or past one committed write (JF-19).

    Pure position check over the receipt inventory: both snapshots must
    chain to receipts, and the manifest's receipt must sort at or after
    the write's (transaction ids are time-ordered). Anything unchained —
    a manifest behind the commit, or a snapshot no receipt accounts for
    (hand-modified tree) — answers False, keeping verify-observation.
    """
    if not manifest_snapshot or not snapshot_after:
        return False
    if manifest_snapshot == snapshot_after:
        return True
    manifest_ids = sorted(
        str(receipt.get("id", "")) for receipt in receipts
        if receipt.get("snapshot_after") == manifest_snapshot)
    write_ids = sorted(
        str(receipt.get("id", "")) for receipt in receipts
        if receipt.get("snapshot_after") == snapshot_after)
    return bool(manifest_ids) and bool(write_ids) \
        and manifest_ids[-1] >= write_ids[-1]


def newest_receipt(receipts: list[dict]) -> dict | None:
    """The newest receipt by time-ordered id, or None when there are none."""
    if not receipts:
        return None
    return max(receipts, key=lambda receipt: str(receipt.get("id", "")))


def contract_only_drift_receipt(
    root: Path, receipts: list[dict], manifest_snapshot: str | None,
) -> dict | None:
    """The newest receipt when only contract files moved since it, else None.

    Reads plus one data-roots digest, never inference: the live manifest
    must match no receipt (anything chained keeps the positional rule),
    and the newest receipt must record a data-roots digest equal to
    today's. A newest receipt too old to record the digest — or any
    authored-data move without a receipt — answers None, keeping
    verify-observation for the hand-edit signal this check exists for.
    """
    if not manifest_snapshot:
        return None
    if any(receipt.get("snapshot_after") == manifest_snapshot
           for receipt in receipts):
        return None
    newest = newest_receipt(receipts)
    if newest is None:
        return None
    metadata = newest.get("metadata")
    definition = metadata.get("fingerprint_definition", 1) \
        if isinstance(metadata, dict) else 1
    if type(definition) is not int or definition not in (1, FINGERPRINT_DEFINITION_VERSION):
        return None
    recorded = metadata.get("data_roots_sha256") \
        if isinstance(metadata, dict) else None
    if not isinstance(recorded, str) or not recorded:
        return None
    if f"sha256:{data_roots_fingerprint(root)}" != recorded:
        return None
    if has_unreceipted_history_or_drift(root, receipts):
        return None
    return newest


def fingerprint_definition_transition_receipt(
    root: Path, receipts: list[dict], manifest_snapshot: str | None,
) -> dict | None:
    """The newest receipt when it predates the current fingerprint
    definition yet matches under its own, else None.

    Definition 2 excluded declared local-only attachments from every
    snapshot digest, so every pre-exclusion receipt's ``snapshot_after``
    and ``data_roots_sha256`` describe bytes the current walk no longer
    hashes. A newest receipt recording an older definition, whose
    recorded data-roots digest equals the digest recomputed under that
    same definition, proves the authored data is unchanged since it —
    the move is definitional, not drift. Anything else (a chained
    manifest, a current-definition receipt, an unknown definition, a
    digest mismatch, a receipt too old to record the digest) answers
    None, keeping verify-observation.
    """
    if not manifest_snapshot:
        return None
    if any(receipt.get("snapshot_after") == manifest_snapshot
           for receipt in receipts):
        return None
    newest = newest_receipt(receipts)
    if newest is None:
        return None
    metadata = newest.get("metadata")
    if not isinstance(metadata, dict):
        return None
    definition = metadata.get("fingerprint_definition", 1)
    if not isinstance(definition, int) or isinstance(definition, bool) \
            or definition >= FINGERPRINT_DEFINITION_VERSION:
        return None
    recorded = metadata.get("data_roots_sha256")
    if not isinstance(recorded, str) or not recorded:
        return None
    try:
        current = f"sha256:{data_roots_fingerprint(root, definition=definition)}"
    except ValueError:
        return None
    if current != recorded:
        return None
    if has_unreceipted_history_or_drift(root, receipts):
        return None
    return newest


def load_authority_files(root: Path) -> AuthorityFiles:
    """Read every receipt, the idempotency ledger and the private diary's keys, once.

    Pure reads, no inference. A file that is missing, unreadable,
    unparseable (including any ``yaml.YAMLError``, which is not a
    ``ValueError``), or wrongly shaped is skipped and reported by relative
    path — never fatal, because one corrupt receipt must not break
    diagnostics for unrelated operations. Callers diagnosing several
    operations share one call instead of re-parsing the inventory per op.
    """
    receipts = []
    unreadable = []
    for path in sorted((root / "operations" / "transactions").glob("transaction-*.yaml")):
        try:
            data = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeySafeLoader)
        except (OSError, ValueError, yaml.YAMLError):
            unreadable.append(path.relative_to(root).as_posix())
            continue
        if isinstance(data, dict) and (
                "request" not in data or isinstance(data["request"], dict)):
            data = dict(data)
            data["_path"] = path.relative_to(root).as_posix()
            receipts.append(data)
        else:
            unreadable.append(path.relative_to(root).as_posix())
    ledger: dict = {}
    ledger_path = root / "operations" / "transactions" / "idempotency.yaml"
    if ledger_path.is_file():
        try:
            raw = yaml.load(ledger_path.read_text(encoding="utf-8"),
                            Loader=UniqueKeySafeLoader)
            if not isinstance(raw, dict) or raw.get("schema_version") != 1 \
                    or raw.get("type") != "transaction-idempotency-ledger" \
                    or not isinstance(raw.get("entries"), dict):
                raise ValueError("unsupported idempotency ledger shape")
            entries = raw["entries"]
        except (OSError, ValueError, yaml.YAMLError):
            unreadable.append(ledger_path.relative_to(root).as_posix())
            entries = {}
        if isinstance(entries, dict):
            ledger = entries
        else:
            unreadable.append(ledger_path.relative_to(root).as_posix())
    diary = DiaryStore(root)
    try:
        kept = frozenset(str(batch["op_id"]) for batch in diary.read_batches())
    except DiaryError:
        unreadable.append("reading-memory/diary/log.jsonl")
        kept = frozenset()
    return receipts, ledger, unreadable, kept


def collect_authority(root: Path, *, request_id: str, idempotency_key: str,
                      capability: str, response: dict | None = None,
                      transport_error: str | None = None,
                      observed_snapshot: str | None = None,
                      manifest_snapshot: str | None = None,
                      response_codes: list | None = None,
                      authority_files: AuthorityFiles | None = None,
                      drift_cache: dict | None = None) -> AuthorityEvidence:
    """Read receipts and the idempotency ledger; pure reads, no inference.

    ``authority_files`` is one shared :func:`load_authority_files` result
    for callers diagnosing several operations; it is used read-only and
    never re-parsed. Without it, the files are loaded fresh here.
    """
    if authority_files is None:
        authority_files = load_authority_files(root)
    receipts, ledger, unreadable, kept = authority_files
    # Strict verification through the same checklist the Gateway replay
    # uses: the trace supplies this operation's identity, the ledger row
    # supplies the trusted channel/intent, and the approval subject is
    # bound by the admission invariant (approval == intent). A receipt
    # only proves COMMITTED when this passes; anything else is ambiguity.
    verified_receipt: dict | None = None
    verification_error: str | None = None
    raw_row = ledger.get(idempotency_key)
    if isinstance(raw_row, dict) and isinstance(raw_row.get("channel"), str) \
            and isinstance(raw_row.get("intent_sha256"), str):
        trusted = GatewayRequestContext(
            request_id=request_id, idempotency_key=idempotency_key,
            capability=capability, channel=raw_row["channel"],
            intent_sha256=raw_row["intent_sha256"],
            # Nominal: the verifier never reads the approval kind, only
            # the subject binding proven against the row's intent.
            approval_kind="direct-user-gesture",
            approval_subject_sha256=raw_row["intent_sha256"],
        )
        try:
            verified = verify_committed_evidence(root, trusted)
        except (ReplayEvidenceError, TransactionIdempotencyConflict,
                TransactionFailure) as exc:
            verification_error = str(exc)
        else:
            if verified is not None:
                verified_receipt = dict(verified[0])
                verified_receipt["_path"] = verified[1]["receipt_path"]
    error = (response or {}).get("error") or {}
    codes = list(response_codes) if response_codes is not None else [error.get("code")]
    snapshot_after = (response or {}).get("snapshot_after") or (
        (verified_receipt or {}).get("snapshot_after")
    )
    # The contract-only check walks every authored-data root once. A caller
    # diagnosing several operations against one shared ``authority_files``
    # passes one ``drift_cache`` so the walk happens once per invocation,
    # not once per row; the answer depends only on the shared receipts and
    # the live manifest snapshot, which are the cache key's whole input.
    if drift_cache is not None and manifest_snapshot in drift_cache:
        drift_receipt = drift_cache[manifest_snapshot]
    else:
        drift_receipt = contract_only_drift_receipt(root, receipts, manifest_snapshot)
        if drift_cache is not None:
            drift_cache[manifest_snapshot] = drift_receipt
    drift_id = drift_receipt.get("id") if drift_receipt is not None else None
    # The definition-transition check re-walks the data roots under the
    # old definition (including the scans), so it runs only when the
    # contract-only check found nothing, and shares the drift cache
    # under its own key.
    transition_key = ("fingerprint-definition", manifest_snapshot)
    if drift_receipt is not None:
        transition_receipt = None
    elif drift_cache is not None and transition_key in drift_cache:
        transition_receipt = drift_cache[transition_key]
    else:
        transition_receipt = fingerprint_definition_transition_receipt(
            root, receipts, manifest_snapshot)
        if drift_cache is not None:
            drift_cache[transition_key] = transition_receipt
    transition_id = transition_receipt.get("id") \
        if transition_receipt is not None else None
    return AuthorityEvidence(
        request_id=request_id,
        idempotency_key=idempotency_key,
        capability=capability,
        receipts=receipts,
        ledger=ledger,
        verified_receipt=verified_receipt,
        kept_private=idempotency_key in kept,
        verification_error=verification_error,
        response_code=error.get("code"),
        response_codes=codes,
        response_replayed=bool((response or {}).get("replayed", False)),
        response_snapshot_after=snapshot_after,
        response_transaction_id=(response or {}).get("transaction_id"),
        transport_error=transport_error,
        observed_snapshot=observed_snapshot,
        superseded_snapshot=manifest_covers_receipt(
            receipts, manifest_snapshot, snapshot_after),
        contract_only_drift=drift_receipt is not None,
        contract_only_receipt_id=str(drift_id) if drift_id else None,
        definition_transition_drift=transition_receipt is not None,
        definition_transition_receipt_id=str(transition_id) if transition_id else None,
        unreadable_authority=list(unreadable),
    )


@dataclass
class CausalDiagnosis:
    first_failure_stage: str | None
    execution_outcome: str
    canonical_outcome: str
    projection_outcome: str
    recovery_requirement: str
    authoritative_evidence: list[str] = field(default_factory=list)
    attempts: list[dict] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "first_failure_stage": self.first_failure_stage,
            "execution_outcome": self.execution_outcome,
            "canonical_outcome": self.canonical_outcome,
            "projection_outcome": self.projection_outcome,
            "recovery_requirement": self.recovery_requirement,
            "authoritative_evidence": list(self.authoritative_evidence),
            "attempts": [dict(attempt) for attempt in self.attempts],
            "reasons": list(self.reasons),
        }


def matching_receipt(receipts: list[dict], request_id: str,
                     idempotency_key: str) -> dict | None:
    """The committed receipt for one request, or None (shared rule)."""
    for receipt in receipts:
        request = receipt.get("request") or {}
        if request.get("request_id") == request_id \
                and request.get("idempotency_key") == idempotency_key \
                and receipt.get("status") == "committed":
            return receipt
    return None


def _matching_receipt(authority: AuthorityEvidence) -> dict | None:
    return matching_receipt(authority.receipts, authority.request_id,
                            authority.idempotency_key)


def _events(records: list[dict]) -> list[dict]:
    return [record for record in records
            if record.get("v") == conventions.VOCAB_VERSION
            and record.get("kind") == "event"]


def _ui_dispatched_without_core(records: list[dict]) -> bool:
    kinds = {(record.get("kind"), record.get("name")) for record in records
             if record.get("v") == conventions.VOCAB_VERSION}
    return ("event", conventions.EVENT_ENVELOPE_DISPATCHED) in kinds \
        and not any(kind == "span-start" for kind, _ in kinds)


def _attempt_spans(records: list[dict]) -> list[dict]:
    """One row per attempt span, earliest first, replays linked to attempt 0."""
    starts = {}
    ends = {}
    for record in records:
        if record.get("v") != conventions.VOCAB_VERSION:
            continue
        if record.get("kind") == "span-start" and record.get("name") == "attempt":
            starts.setdefault(record.get("span"), record)
        elif record.get("kind") == "span-end" and record.get("name") == "attempt":
            ends[record.get("span")] = record
    ordered = sorted(starts, key=lambda span: starts[span].get("ts", 0))
    attempts = []
    for index, span in enumerate(ordered):
        end = ends.get(span, {})
        attempts.append({
            "span": span,
            "status": end.get("status", "unknown"),
            "replay_of": ordered[0] if index > 0 else None,
        })
    return attempts


def _codes_cover_attempts(records: list[dict], codes: list) -> bool:
    """Whether one response code exists per counted attempt.

    Attempts are counted from UI dispatches and Core attempt spans,
    whichever reports more, so a transport-lost dispatch or a crashed
    attempt without a response summary still withholds proof.
    """
    dispatches = sum(1 for record in records
                     if record.get("name") == conventions.EVENT_ENVELOPE_DISPATCHED)
    spans = sum(1 for record in records
                if record.get("kind") == "span-start"
                and record.get("name") == "attempt")
    return len(codes) >= max(dispatches, spans, 1)


def _refusals_prove_no_commit(records: list[dict],
                              authority: AuthorityEvidence) -> bool:
    """Whether the recorded refusals cover every counted attempt.

    A definitive refusal proves no-commit only for its own attempt. A
    recovery refusal (STALE/REVISION/INVALID on attempt 2) says nothing
    about an ambiguous attempt 1 — the UI-side rule, applied here to the
    merged trace. Success responses never count as refusals.
    """
    codes = authority.response_codes or [authority.response_code]
    if not all(code in conventions.DEFINITIVE_NO_COMMIT_CODES for code in codes):
        return False
    return _codes_cover_attempts(records, codes)


def _conflict_proves_no_commit(records: list[dict],
                               authority: AuthorityEvidence) -> bool:
    """Whether a lone key conflict retires this request (JF-19).

    Every counted attempt ended in IDEMPOTENCY_CONFLICT: the key is bound
    to a different intent, so this request cannot have committed. The
    ledger row and any matching receipt are the other intent's evidence,
    which is why this check runs before the contradiction branches.
    """
    codes = authority.response_codes or [authority.response_code]
    if not codes or not all(code == IDEMPOTENCY_CONFLICT for code in codes):
        return False
    return _codes_cover_attempts(records, codes)


def resolve(records: list[dict], authority: AuthorityEvidence) -> CausalDiagnosis:
    """One diagnosis from execution records plus authority evidence."""
    events = sorted(_events(records), key=lambda record: record.get("ts", 0))
    attempts = _attempt_spans(records)
    evidence: list[str] = []
    reasons: list[str] = []
    if authority.unreadable_authority:
        reasons.append(
            "authority files unreadable, excluded from evidence: "
            + ", ".join(sorted(authority.unreadable_authority)))

    if authority.verified_receipt is not None:
        evidence.append(f"receipt:{authority.verified_receipt['_path']}")
    else:
        suspect = _matching_receipt(authority)
        if suspect is not None:
            evidence.append(f"receipt:{suspect['_path']}")
    if authority.kept_private:
        evidence.append(f"diary:{authority.idempotency_key}")
    ledger_entry = authority.ledger.get(authority.idempotency_key)
    if ledger_entry is not None:
        evidence.append(f"ledger:{authority.idempotency_key}")
    if authority.response_code is not None:
        evidence.append(f"response:{authority.response_code}")
    if authority.response_replayed:
        evidence.append("response:replayed=true")
    if authority.observed_snapshot is not None:
        evidence.append(f"observed:{authority.observed_snapshot}")

    # --- canonical outcome: authority decides ---------------------------
    # COMMITTED requires a receipt verified through the same strict
    # checklist the Gateway replay uses — agreement on one transaction id
    # was a weaker parallel truth system, and it is gone.
    canonical: str
    if authority.verified_receipt is not None:
        canonical = "COMMITTED"
        reasons.append("a committed receipt verified against its ledger entry, "
                       "the live revision floor, and the capability catalog")
    elif authority.kept_private:
        canonical = "COMMITTED"
        reasons.append("the private diary holds this request; no public file belongs to it")
    elif _conflict_proves_no_commit(records, authority):
        canonical = "NOT_COMMITTED"
        reasons.append("every counted attempt ended in IDEMPOTENCY_CONFLICT: "
                       "the key is bound to a different intent, so this "
                       "request cannot have committed")
    elif authority.verification_error is not None:
        canonical = "AMBIGUOUS"
        reasons.append("committed evidence failed strict verification: "
                       f"{authority.verification_error}")
    elif _matching_receipt(authority) is not None or ledger_entry is not None:
        canonical = "AMBIGUOUS"
        reasons.append("authority evidence is present but unverified — "
                       "contradiction, not proof")
    elif _refusals_prove_no_commit(records, authority):
        canonical = "NOT_COMMITTED"
        codes = authority.response_codes or [authority.response_code]
        reasons.append(f"every counted attempt ended in a definitive refusal "
                       f"({', '.join(sorted(set(codes)))}): the write "
                       "cannot have committed")
    else:
        canonical = "AMBIGUOUS"
        codes = authority.response_codes or [authority.response_code]
        if any(code in conventions.DEFINITIVE_NO_COMMIT_CODES for code in codes):
            reasons.append("a definitive refusal on a later attempt cannot prove "
                           "an earlier ambiguous attempt wrote nothing")
        elif authority.response_code is not None:
            reasons.append(f"{authority.response_code} is not a definitive "
                           "no-commit code, and no receipt exists")
        else:
            reasons.append("no response and no receipt: nothing is knowable")

    # --- execution outcome: spans report --------------------------------
    names = [event.get("name") for event in events]
    errored_end = any(
        record.get("v") == conventions.VOCAB_VERSION
        and record.get("kind") == "span-end"
        and record.get("status") == "error"
        for record in records)
    if conventions.EVENT_CORE_TRANSACTION_COMMITTED in names:
        execution = "committed"
    elif conventions.EVENT_ROLLBACK_COMPLETED in names:
        execution = "rolled-back"
    elif not records and authority.transport_error is not None:
        execution = "transport-lost"
    elif any(event.get("name") == conventions.EVENT_STAGE_FAILED
             for event in events) or errored_end:
        execution = "refused"
    elif authority.transport_error is not None and not events:
        execution = "transport-lost"
    elif _ui_dispatched_without_core(records):
        execution = "transport-lost"
        reasons.append("the UI dispatched but no Core attempt exists: "
                       "the child never ran")
    else:
        execution = "unknown"
        reasons.append("no execution records name an outcome")

    # --- first failure stage: first error, then close attrs, then code ---
    stage: str | None = None
    for event in events:
        if event.get("name") == conventions.EVENT_STAGE_FAILED \
                and event.get("stage") in conventions.FAILURE_STAGES:
            stage = event["stage"]
            break
    if stage is None:
        for record in records:
            candidate = (record.get("attrs") or {}).get("stage")
            if record.get("kind") == "span-end" and candidate in conventions.FAILURE_STAGES:
                stage = candidate
                break
    if stage is None and authority.response_code in CODE_TO_STAGE:
        stage = CODE_TO_STAGE[authority.response_code]
    if stage is None:
        for event in events:
            if event.get("name") == conventions.EVENT_UI_RESPONSE_RECEIVED:
                candidate = UI_RECEIVED_TO_STAGE.get(
                    (event.get("attrs") or {}).get("code"))
                if candidate is not None:
                    stage = candidate
                    break
    if stage is None and authority.transport_error is not None:
        stage = "ui.transport"
    if stage is None and execution == "transport-lost":
        stage = "ui.transport"

    # --- projection outcome ---------------------------------------------
    if conventions.EVENT_PROJECTION_PUBLISHED in names:
        projection = "published"
    elif stage == "core.projection" \
            or conventions.EVENT_PROJECTION_STARTED in names:
        projection = "failed"
    elif execution == "refused" or authority.kept_private:
        projection = "skipped"
    else:
        projection = "unknown"

    # --- recovery requirement -------------------------------------------
    if canonical == "NOT_COMMITTED":
        recovery = "none"
        reasons.append("definitive refusal: nothing to reconcile")
    elif authority.kept_private:
        recovery = "none"
    elif canonical == "COMMITTED":
        if authority.observed_snapshot is not None \
                and authority.response_snapshot_after is not None \
                and authority.observed_snapshot == authority.response_snapshot_after:
            recovery = "none"
            reasons.append("receipt observed in the projection: settled")
        elif authority.superseded_snapshot:
            recovery = "none"
            reasons.append("live manifest is past this commit: settled "
                           "(the exact snapshot is historical, not missing)")
        elif authority.contract_only_drift:
            recovery = "none"
            anchor = (f" (newest receipt {authority.contract_only_receipt_id})"
                      if authority.contract_only_receipt_id else "")
            reasons.append(
                "live snapshot matches no receipt, but only system/schema/** "
                "and system/contracts/** changed since the newest receipt"
                f"{anchor}; authored data unchanged: settled")
        elif authority.definition_transition_drift:
            recovery = "none"
            anchor = (f" (newest receipt {authority.definition_transition_receipt_id})"
                      if authority.definition_transition_receipt_id else "")
            reasons.append(
                "live snapshot matches no receipt, but the newest receipt "
                f"predates fingerprint definition {FINGERPRINT_DEFINITION_VERSION} "
                "and the authored-data roots match it under its own definition"
                f"{anchor}: definitional move, not drift: settled")
        else:
            recovery = "verify-observation"
            reasons.append("receipt exists but no observation is on record")
    else:
        recovery = "reconcile-exact-request"
        reasons.append("ambiguous outcome: the exact request stays recoverable")

    return CausalDiagnosis(
        first_failure_stage=stage,
        execution_outcome=execution,
        canonical_outcome=canonical,
        projection_outcome=projection,
        recovery_requirement=recovery,
        authoritative_evidence=evidence,
        attempts=attempts,
        reasons=reasons,
    )
