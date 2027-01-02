"""Commit one transaction proposal through the canonical engine (PLAN D4).

The adapter forwards proposal effects and guards to
``TransactionService.commit`` (SPEC §11.1, amendment (i) K9): hooks resolve as
STANDARD / None (omitted) / callable, ``clock=None`` and
``expected_snapshot=None`` omit their engine argument, and ``translate`` runs
before the standard legacy catches.
"""

from __future__ import annotations

import functools
from collections.abc import Iterable, Mapping, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Required, TypedDict

from learning_os.app.build_ahead import BuildAhead, Overview
from learning_os.app.context import OpContext
from learning_os.app.outcomes import record_gateway_refusal as _record_gateway_refusal
from learning_os.app.outcomes import refusal_from_failure as _refusal_from_failure
from learning_os.app.personal import keep_beside
from learning_os.app.projection import prepare_repo
from learning_os.app.projection import publish as _publish
from learning_os.app.proposal import (
    CommitConfirmation,
    CommitIssues,
    CommitOutcome,
    RollbackHook,
    TouchedHook,
    TransactionProposal,
    TransactionWritesHook,
    ValidationHook,
)
from learning_os.derive.projection import generate_all
from learning_os.derive.validation import validate
from learning_os.domain.codes import REVISION_CONFLICT
from learning_os.domain.failures import (
    PostCommitFailure,
    ProjectionFailure,
    Refusal,
    TransactionConflict,
    TransactionSnapshotConflict,
    TransactionValidationFailure,
    WriteRefused,
)
from learning_os.domain.snapshot import Repo
from learning_os.domain.transaction import PublishHook, StagedPublication, TransactionResult
from learning_os.domain.validation import Issue
from learning_os.store.contracts.gateway import current_gateway_request
from learning_os.store.derived import remembered
from learning_os.store.fingerprint import canonical_fingerprint as _canonical_fingerprint
from learning_os.store.fingerprint import seed_source_fingerprint
from learning_os.store.loader import load_repo
from learning_os.store.manifest_identity import observe_inputs as _observe_inputs
from learning_os.store.session_ledger import load_session_ledger as _load_session_ledger
from learning_os.store.session_ledger import record_touched as _record_touched
from learning_os.store.transactions import (
    TransactionFailure,
    TransactionPublicationUncertain,
    TransactionRollbackIncomplete,
    TransactionService,
)
from learning_os.store.warning_baseline import delta, load_baseline, signatures_from_issues


def _confirmation_from(result: TransactionResult | None) -> CommitConfirmation:
    """Receipt facts a command reports after its own successful transaction."""
    if result is None:
        return {}
    parts = result.receipt_path.parts
    try:
        relative = Path(*parts[parts.index("operations"):]).as_posix()
    except ValueError:
        relative = result.receipt_path.name
    return {
        "transaction_id": result.transaction_id,
        "receipt_path": relative,
        "artifact_revisions": dict(result.revisions),
        "snapshot_after": result.snapshot_after,
        "replayed": bool(result.replayed),
    }


#: What the last successful commit in this context proved with its own
#: validation (agent-cost PLAN D4). Only ``seal_envelope.py --submit`` reads
#: it, to print one line after the gateway's unchanged JSON result, so that
#: an agent does not validate the same state twice more to learn it. It is a
#: report, never an input: nothing reads it to decide a write, and the result
#: JSON that transcripts, recordings and the UI parse stays byte-identical.
#: A context variable, not a module global: it belongs to the call that set
#: it, and the caller resets it before the call it reports on.
LAST_VALIDATION: ContextVar[dict[str, object] | None] = ContextVar("last_validation", default=None)


def _validation_summary(root: Path, issues: list[Issue]) -> dict[str, object]:
    """What this commit's own validation proved (agent-cost PLAN D4).

    The commit already validates the whole tree after its writes land, and
    every issue it found is here, warnings included. The counts and the
    warning-baseline delta come from that same run. It reports and never
    refuses: which writes are accepted is unchanged.
    """
    signatures, errors = signatures_from_issues(issues)
    try:
        baseline, _ = load_baseline(root)
    except ValueError:
        regressions = None  # an unreadable baseline: say so, do not guess
    else:
        regressions, _repairs = delta(baseline, signatures)
    return {
        "errors": len(errors),
        "warnings": sum(1 for issue in issues if issue.severity == "W"),
        "new_warning_signatures": regressions,
    }


class _CommitArguments(TypedDict, total=False):
    """Engine keywords, including the hooks the proposal may omit entirely."""

    capability: Required[str]
    writes: Required[Mapping[Path, str | bytes]]
    artifact_ids: Required[Iterable[str]]
    deletes: Iterable[Path]
    expected_revisions: Mapping[str, int]
    validate_state: ValidationHook
    publish: PublishHook
    rollback_publish: RollbackHook
    touched: TouchedHook
    metadata: Mapping[str, object] | None
    expected_snapshot: str
    transaction_writes: TransactionWritesHook
    write_authorities: Mapping[Path, str]


def _build_overview(
    repo: Repo, inputs_before: dict[str, object] | None, snapshot: str,
) -> Overview:
    """In the child: every generated file, and the remembered answers that took."""
    before = remembered.used()
    seed_source_fingerprint(repo, snapshot)
    outputs = generate_all(repo, inputs_before=inputs_before)
    return outputs, {
        name: {key: answer for key, answer in found.items() if key not in before.get(name, {})}
        for name, found in remembered.used().items()
    }


def commit_proposal(ctx: OpContext, proposal: TransactionProposal) -> CommitOutcome:
    """Commit one named, receipt-producing canonical transaction.

    The outcome carries the confirmation back to the caller explicitly: a command reports
    the receipt for *its own* transaction, and a module global could not
    express that — it outlived the operator lock and was read after release.
    On any failure the confirmation is empty, so a caller cannot accidentally
    report a receipt for a write that did not happen.

    ``validate_extra`` is one plan-class gate: ``validate_extra(repo, issues)``
    receives the staged repository and that run's complete validation issues
    (errors and warnings alike) and returns the refusal list the transaction
    fails on. It runs inside the commit's validation step — after the writes
    land, before anything is published — so a refusal still rolls everything
    back. Without it the gate is the historical errors-only list.
    """
    root = ctx.root
    if current_gateway_request() is None:
        # Name the way through, not only the refusal: the bare named command
        # is what agents find first, and without a pointer the envelope format
        # has to be reverse-engineered from the gateway source.
        return CommitOutcome(2, [
            "canonical writes must use GatewayEnvelopeV2; direct CLI application "
            f"is disabled — apply it with `los capability {proposal.capability} "
            f"--payload-file ENVELOPE.json` (payload schema: `los capabilities "
            f"{proposal.capability} --json`; envelope: WORKFLOWS §25c)"
        ], {})
    # PLAN D7: after a failed push only the stored-SHA retry or close may
    # follow, so a new canonical write owned by that session refuses here,
    # before any canonical mutation or receipt. Identity resolves exactly
    # as the touched callback claims it (explicit, then the sealed
    # envelope, then the environment, then the channel — including the
    # goal handler's sealed override); another session's write proceeds.
    # The read fails closed: a missing ledger is a session with no window
    # yet (allowed), but unreadable/unsupported own metadata cannot
    # authorize the write, so the loader's complaint refuses it. The
    # committed_unpushed refusal keys on the state, never on the SHA
    # being non-null. The message reuses the session machine's §13 row-8
    # refusal verbatim, naming the stored SHA exactly as that machine
    # does for the same bytes.
    try:
        own = _load_session_ledger(root)
    except WriteRefused as exc:
        return CommitOutcome(2, [str(exc)], {})
    if own is not None and own["state"] == "committed_unpushed":
        return CommitOutcome(2, [f"already committed as {own['commit_sha']}; "
                   "use --push or --close"], {})
    # The proposal's family (proposal.family) is selected by its owning
    # capability; the engine refuses a gateway request whose capability
    # does not match the transaction it carries, so a family cannot be
    # substituted at commit time.
    if proposal.clock is None:
        service = TransactionService(root)
    else:
        service = TransactionService(root, clock=proposal.clock)
    delete_paths = tuple(Path(path) for path in (proposal.deletes or ()))
    for path in (*proposal.writes, *delete_paths):
        if path.exists() and not path.is_file():
            return CommitOutcome(
                2, [f"cannot change {path}: target is not a regular file"], {})
    validated_repo: Repo | None = None
    observed_before: dict[str, object] | None = None
    canonical_before: str | None = None
    validation_summary: dict[str, object] = {}
    ahead: BuildAhead | None = None

    def _safe_observe() -> dict[str, object] | None:
        try:
            return _observe_inputs(root)
        except Exception:
            return None

    def validation_errors() -> Sequence[object]:
        nonlocal validated_repo, observed_before, canonical_before, ahead
        observed_before = _safe_observe()
        canonical_before = f"sha256:{_canonical_fingerprint(root)}"
        validated_repo = load_repo(root)
        if proposal.publish == "STANDARD":
            ahead = BuildAhead.start(functools.partial(
                _build_overview, validated_repo, observed_before, canonical_before))
        issues = validate(validated_repo, online=False)
        validation_summary.clear()
        validation_summary.update(_validation_summary(root, issues))
        problems = ([issue for issue in issues if issue.severity == "E"] if proposal.validate_extra is None
                    else proposal.validate_extra(validated_repo, issues))
        if proposal.about_him and not problems:
            keep_beside(root, proposal.about_him, "about-him")
        return problems

    def publish_validated_state(snapshot_after_id: str | None = None) -> StagedPublication:
        nonlocal validated_repo, observed_before, canonical_before
        if validated_repo is None:
            observed_before = _safe_observe()
            canonical_before = f"sha256:{_canonical_fingerprint(root)}"
            repo = load_repo(root)
        else:
            repo = validated_repo
        if snapshot_after_id is not None:
            seed_source_fingerprint(repo, snapshot_after_id)
        built = ahead.result() if ahead is not None else None
        if built is not None:
            remembered.add(root, built[1])
        staged = prepare_repo(
            repo, inputs_before=observed_before,
            canonical_before=canonical_before or snapshot_after_id,
            outputs=built[0] if built is not None else None,
        )
        validated_repo = None
        observed_before = None
        canonical_before = None
        return staged

    validate_state = (
        validation_errors if proposal.validate_state == "STANDARD" else proposal.validate_state
    )
    publish = publish_validated_state if proposal.publish == "STANDARD" else proposal.publish

    def standard_rollback_publish() -> None:
        _publish(root)

    def standard_touched(paths: Iterable[Path]) -> None:
        _record_touched(root, paths)

    rollback_publish = (
        standard_rollback_publish if proposal.rollback_publish == "STANDARD" else proposal.rollback_publish
    )
    touched = (
        standard_touched if proposal.touched == "STANDARD" else proposal.touched
    )

    kwargs: _CommitArguments = {
        "capability": proposal.capability, "writes": proposal.writes,
        "artifact_ids": proposal.artifact_ids}
    if proposal.deletes is not None:
        kwargs["deletes"] = delete_paths
    kwargs["expected_revisions"] = (
        {} if proposal.expected_revisions is None else proposal.expected_revisions)
    if validate_state is not None:
        kwargs["validate_state"] = validate_state
    if publish is not None:
        kwargs["publish"] = publish
    if rollback_publish is not None:
        kwargs["rollback_publish"] = rollback_publish
    if touched is not None:
        kwargs["touched"] = touched
    kwargs["metadata"] = proposal.metadata
    if proposal.expected_snapshot is not None:
        kwargs["expected_snapshot"] = proposal.expected_snapshot
    if proposal.transaction_writes is not None:
        kwargs["transaction_writes"] = proposal.transaction_writes
    if proposal.write_authorities is not None:
        kwargs["write_authorities"] = proposal.write_authorities

    try:
        if proposal.translate is None:
            result = service.commit(**kwargs)
        else:
            try:
                result = service.commit(**kwargs)
            except BaseException as exc:
                translated = proposal.translate(exc)
                if translated is None:
                    raise
                raise translated from exc
    except TransactionConflict as exc:
        _record_gateway_refusal(REVISION_CONFLICT, True)
        return CommitOutcome(3, CommitIssues(
            ["artifact revision conflict — reload the affected record before writing"],
            details={"conflicts": {
                artifact: {"expected": expected, "actual": actual}
                for artifact, (expected, actual) in exc.conflicts.items()
            }}), {}, refusal=Refusal(REVISION_CONFLICT, True))
    except TransactionSnapshotConflict:
        # The V2 gateway owns the typed stale-snapshot response. Let the exact
        # expected/actual values cross that boundary without being flattened
        # into a generic transaction failure.
        raise
    except (ProjectionFailure, PostCommitFailure, TransactionPublicationUncertain,
            TransactionRollbackIncomplete):
        # Typed failure provenance crosses the (code, errors) channel by
        # propagation: the gateway classifies by its attrs, and direct CLI
        # use still exits 2 through los.py's TransactionFailure handler.
        raise
    except TransactionFailure as exc:
        if isinstance(exc, TransactionValidationFailure) and proposal.older_error is not None:
            older = next((issue for issue in validate(load_repo(root), online=False)
                          if issue.severity == "E"), None)
            if older is not None:
                raise proposal.older_error(older) from exc
        # Canonical write refusal is a handled operator error, not an internal
        # process failure. Preserve the gateway's established exit-code 2.
        # A typed failure also records its V2 code for the gateway dispatch;
        # an untyped one stays prose and classifies as INVALID_REQUEST.
        refusal = _refusal_from_failure(exc)
        if refusal is not None:
            _record_gateway_refusal(refusal.code, refusal.retryable)
        return CommitOutcome(2, [str(exc)], {}, refusal=refusal)
    finally:
        if ahead is not None:
            ahead.stop()
    remembered.keep(root)
    confirmation = _confirmation_from(result)
    if validation_summary and not confirmation.get("replayed"):
        LAST_VALIDATION.set(dict(validation_summary))
    return CommitOutcome(0, [], confirmation)
