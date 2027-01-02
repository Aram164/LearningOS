"""The operations pipeline for registered operations (SPEC §11.2).

``run_cli`` serves direct CLI invocations; ``run_gateway`` serves V2 gateway
envelopes. Both build an :class:`Outcome`: the commit facts plus the exact
bytes for the adapter to write and the process exit.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from learning_os.app.context import OpContext
from learning_os.app.context import take_gateway_refusal as _take_gateway_refusal
from learning_os.app.encoders import json_layout as _json_layout
from learning_os.app.gateway import context_from_v2 as _context_from_v2
from learning_os.app.gateway import prepare_dispatch, review_evidence_error
from learning_os.app.gateway import preview_request_context as _preview_request_context
from learning_os.app.gateway import validate_capability_envelope as _validate_capability_envelope
from learning_os.app.lock import operator_lock as _operator_lock
from learning_os.app.proposal import (
    CommitConfirmation,
    CommitOutcome,
    DeliveryCompletion,
    FreshStart,
    GatewayDispatch,
    InboxCompletion,
    Presentation,
    ResponsePayload,
    Result,
    TransactionProposal,
    delivery_output,
)
from learning_os.app.registry import REGISTRY, Operation, OperationEffects
from learning_os.domain.codes import (
    INTERNAL_FAILURE,
    INVALID_REQUEST,
    STALE_SNAPSHOT,
    UNCONFIRMED,
    UNKNOWN_CAPABILITY,
)
from learning_os.domain.failures import (
    PostCommitFailure,
    PracticeSidecarUnreadable,
    ProjectionFailure,
    Refusal,
    ReplayEvidenceError,
    ToolFailure,
    TransactionFailure,
    TransactionIdempotencyConflict,
    TransactionPublicationUncertain,
    TransactionRecoveryConflict,
    TransactionRollbackIncomplete,
    TransactionSnapshotConflict,
    WriteRefused,
)
from learning_os.domain.failures import ReplayRecoveryError as _ReplayRecoveryError
from learning_os.store.contracts.gateway import (
    GATEWAY_SCHEMA_VERSION,
    INGRESS_CLI,
    GatewayRequestContext,
    current_gateway_request,
    current_research_broker,
    gateway_request_context,
    verified_gateway_snapshot,
)
from learning_os.store.contracts.requests import request_schema
from learning_os.store.personal import take_unseen

if TYPE_CHECKING:
    from learning_os.domain.transaction import TransactionResult
    from learning_os.store.contracts.capability_catalog import CapabilityDefinition


# The outcome table, commit engine, renderer and session/evidence helpers pull
# broad dependency trees.  They are imported only on the paths that need them
# so a successful read command loads its own handler instead of the full
# command surface.  Module-level wrappers keep the historical patch seams
# (tests replace ``pipeline.commit_proposal``/``classify``/...).
def classify(exc: BaseException, context: str):
    from learning_os.app.outcomes import classify as _classify

    return _classify(exc, context)


def error_object(*args, **kwargs):
    from learning_os.app.outcomes import error_object as _error_object

    return _error_object(*args, **kwargs)


def resolve(row, exc: BaseException):
    from learning_os.app.outcomes import resolve as _resolve

    return _resolve(row, exc)


def commit_proposal(*args, **kwargs):
    from learning_os.app.commit import commit_proposal as _commit_proposal

    return _commit_proposal(*args, **kwargs)


def _ensure_handlers(operation: str) -> None:
    from learning_os.app.handlers import ensure_registered

    ensure_registered(operation)


@dataclass(frozen=True)
class Outcome:
    """The commit facts plus the exact bytes for the adapter to write."""

    commit: str                        # "none" | "committed" | "unknown"
    ok: bool
    payload: dict[str, object] | list[object] | None
    error: dict | None                 # error object §9.2
    exit_code: int
    receipt: dict | None               # transaction_id, receipt_path, snapshot_after
    replayed: bool
    stdout: str                        # exactly what the adapter prints
    stderr: str


_KIND_TO_INVOCATION = {
    "query": "query",
    "command": "command",
    "porcelain": "porcelain",
    # S13 candidate J7: tool-kind operations are lock-free reads; "query" is
    # the closest invocation enumerant. Unread by all S13 code paths.
    "tool": "query",
}


def _audit_failure(operation: str | None, exc: BaseException) -> None:
    """Witness an exception turned into a refusal (SPEC (bf) item 10).

    With no hook registered ``sys.audit`` does nothing, so production
    behavior is byte-identical. Only ``WriteRefused`` carries an
    explicit ``exit_code`` (amendment (ac)); anything else has no
    override and no site.
    """
    code = exc.exit_code if isinstance(exc, WriteRefused) else None
    sys.audit("learningos.refusal", operation, "failure",
              getattr(exc, "site", None), type(exc).__name__, code)


def _audit_commit_refused(operation: str | None, code: int) -> None:
    """Witness a ``commit_proposal`` non-zero code (SPEC (bf) item 10)."""
    sys.audit("learningos.refusal", operation, "commit-refused",
              None, None, code)


def _audit_direct_refused(operation: str | None, code: int) -> None:
    """Witness a direct gateway refusal's actual exit (SPEC (bg) item 1)."""
    sys.audit("learningos.refusal", operation, "direct-refused",
              None, None, code)


def _audit_diagnostic_failed(operation: str | None) -> None:
    """Witness a rendered diagnostic failure's exit 1 (SPEC (ct) item 1)."""
    sys.audit("learningos.refusal", operation, "diagnostic-failure",
              None, None, 1)


def _audit_command_failure(operation: str | None, code: int) -> None:
    """Witness a raw child-process failure's actual exit (SPEC (cx) D-9)."""
    sys.audit("learningos.refusal", operation, "command-failure",
              None, None, code)


def _check_payload(
    ctx: OpContext, entry: Operation, proposal: TransactionProposal, payload: dict[str, object],
) -> dict[str, object]:
    """Validate once and pass the prepared data to the check renderer."""
    from learning_os.app.check import check_proposal
    from learning_os.app.render import call_renderer

    if entry.effects is OperationEffects.PRIVATE_MEMORY_WRITE:
        from learning_os.app.personal import check_personal

        record = check_personal(ctx, proposal)
    else:
        record = check_proposal(ctx, proposal, include_impact=True)
    if entry.render_check is None:
        return record
    prepared = payload.prepared if isinstance(payload, ResponsePayload) else payload
    return cast(dict[str, object], call_renderer(
        ctx.operation, "render_check", entry.render_check, record, prepared,
    ))


def _success_payload(data, confirmation: CommitConfirmation) -> dict | list:
    if not isinstance(data, ResponsePayload):
        # A read returns its payload as is, a list included; only a commit
        # confirmation is merged into a mapping.
        return {**data, **confirmation} if confirmation else data
    if data.confirmation == "omit":
        return data.success
    if data.confirmation == "prepend":
        return {**confirmation, **data.success}
    if data.confirmation == "delivery":
        return delivery_output(confirmation["delivery_receipt"])
    return {**data.success, **confirmation}


def _commit_result(ctx: OpContext, entry: Operation, result: Result) -> CommitOutcome:
    """Commit what a handler proposed: his part into the diary, all else into the library."""
    proposal = cast(TransactionProposal, result.proposal)
    if entry.effects is OperationEffects.PRIVATE_MEMORY_WRITE:
        from learning_os.app.personal import commit_personal

        return commit_personal(ctx, proposal, result.gesture, _success_payload(result.payload, {}))
    return _commit_with_gesture(ctx, proposal, result.gesture)


def _kept_answer(
    root: Path, operation: str, request: GatewayRequestContext,
) -> Mapping[str, object] | None:
    """The answer of an earlier exact request that was kept in the diary, if there is one."""
    _ensure_handlers(operation)
    if REGISTRY[operation].effects is not OperationEffects.PRIVATE_MEMORY_WRITE:
        return None
    from learning_os.app.personal import kept_answer

    return kept_answer(root, request)


def _commit_with_gesture(
    ctx: OpContext, proposal: TransactionProposal, gesture: GatewayRequestContext | None,
) -> CommitOutcome:
    """Commit one handler result, entering a gesture context when set.

    SPEC (br) R7: a terminal direct-user-gesture write commits inside the
    handler-built context, exactly as `los observe` does. A gesture under
    an ambient gateway request is a programming error: the handler must
    not be reached that way. Without a gesture this is commit_proposal.
    """
    if gesture is None:
        outcome = commit_proposal(ctx, proposal)
    else:
        if current_gateway_request() is not None:
            raise AssertionError(
                f"{ctx.operation}: a gesture commit needs no ambient gateway request")
        with gateway_request_context(gesture), verified_gateway_snapshot(
                ctx.root, gesture.expected_snapshot):
            outcome = commit_proposal(ctx, proposal)
    code, errors, confirmation = outcome.code, outcome.issues, outcome.confirmation
    if code:
        if proposal.refusal is not None:
            gate_errors, refusal = proposal.refusal
            if gate_errors:
                lines = tuple(map(str, gate_errors[:12]))
                refusal.extra_stderr = lines
                # The gateway message carries the gate's issues too, as the
                # refusal's CLI diagnostics do; nothing the learner must fix
                # is dropped from either surface.
                base = (refusal.gateway_message
                        if refusal.gateway_message is not None else str(refusal))
                refusal.gateway_message = base + "".join(f"\n{line}" for line in lines)
                raise refusal
        return outcome
    try:
        completion = proposal.completion
        if isinstance(completion, DeliveryCompletion):
            receipt = completion.service.apply_delivery_receipt(
                confirmation, completion.touched_base)
            touched = [ctx.root / rel for rel in receipt.pop("touched_paths", [])]
            if touched:
                from learning_os.store.session_ledger import record_touched
                record_touched(ctx.root, touched)
            confirmation = {**confirmation, "delivery_receipt": receipt}
        elif isinstance(completion, InboxCompletion):
            from learning_os.store.transactions import prune_committed_inbox_dirs
            prune_committed_inbox_dirs(ctx.root, completion.inbox, completion.target)
        elif isinstance(completion, FreshStart):
            from learning_os.app.personal import start_afresh
            start_afresh(ctx.root, completion.unit_id)
        elif completion is not None:
            raise TypeError(f"unknown application completion: {completion!r}")
    except PostCommitFailure:
        raise
    except Exception as exc:
        raise PostCommitFailure(str(exc), transaction_id=confirmation["transaction_id"],
            receipt_path=confirmation["receipt_path"],
            snapshot_after=confirmation["snapshot_after"]) from exc
    return CommitOutcome(code, errors, confirmation, refusal=outcome.refusal)


def _commit_refusal_facts(
    operation: str, outcome: CommitOutcome,
) -> tuple[Refusal | None, str, dict[str, object]]:
    """Audit a commit refusal and consume its legacy context fallback once."""
    _audit_commit_refused(operation, outcome.code)
    ambient = _take_gateway_refusal()
    return (
        outcome.refusal or ambient,
        "; ".join(map(str, outcome.issues[:12])),
        getattr(outcome.issues, "details", {}),
    )


_CONTENT_ADDRESSED_REPLAY_OPERATIONS = frozenset({
    "ai-action.delivery.apply",
    "goal.decide",
    "note.analysis.save_batch",
})


def _require_canonical_write_proposal(
    operation: str, entry: Operation, result: Result, *, checking: bool,
) -> None:
    """Fail closed when a CANONICAL_WRITE handler omits a commit proposal or dispatch."""
    if (
        entry.effects != OperationEffects.CANONICAL_WRITE
        or checking
        or result.proposal is not None
        or result.private_writes
    ):
        return
    if (
        operation in _CONTENT_ADDRESSED_REPLAY_OPERATIONS
        and isinstance(result.payload, dict)
        and result.payload.get("replayed") is True
    ):
        return
    raise AssertionError(
        f"{operation}: CANONICAL_WRITE operation returned neither a "
        "TransactionProposal nor a GatewayDispatch"
    )


def run_cli(root: Path, operation: str, args) -> Outcome:
    """Run registered ``operation`` for a direct CLI invocation (SPEC 11.2).

    Honors an explicit ``entry.lock`` override first (``shared`` / ``exclusive``);
    otherwise takes the shared operator lock for a query, the exclusive lock
    for a command or porcelain operation, and no lock for a tool. Any other
    kind string takes the exclusive lock (fail-safe default, S13 candidate J17).
    """

    _ensure_handlers(operation)
    entry = REGISTRY[operation]
    if entry.lock == "none":
        return _execute_cli(root, operation, entry, args)
    if entry.lock == "shared":
        with _operator_lock(root, shared=True):
            return _execute_cli(root, operation, entry, args)
    if entry.lock == "exclusive":
        with _operator_lock(root):
            return _execute_cli(root, operation, entry, args)
    kind = getattr(args, "_operation_kind", entry.kind)
    if kind == "query":
        with _operator_lock(root, shared=True):
            return _execute_cli(root, operation, entry, args)
    if kind == "tool":
        return _execute_cli(root, operation, entry, args)
    with _operator_lock(root):
        return _execute_cli(root, operation, entry, args)


def _execute_cli(root: Path, operation: str, entry: Operation, args) -> Outcome:
    schema = request_schema(root, operation)
    properties = schema.get("properties", {})
    req = {key: value for key, value in vars(args).items() if key in properties}
    checking = req.get("check") is True
    research_broker = current_research_broker()
    channel = research_broker.channel if research_broker is not None else "operator"
    ctx = OpContext(root=root, operation=operation, channel=channel,
        invocation="check" if checking else _KIND_TO_INVOCATION.get(getattr(args, "_operation_kind", entry.kind), "command"),
        gateway=None, effects=entry.effects)
    commit, receipt, replayed = "none", None, False
    payload: dict[str, object] | list[object]
    _take_gateway_refusal()
    take_unseen()
    try:
        result = entry.handler(ctx, req)
        if isinstance(result.payload, GatewayDispatch):
            from learning_os.store.contracts.capability_catalog import command_definitions
            from learning_os.store.diagnostics import tracer as diag_tracer

            envelope = result.payload.envelope
            attempt = diag_tracer.begin_attempt({"capability": envelope["capability"]})
            return run_gateway(root, envelope, requested=envelope["capability"],
                definitions=command_definitions(root), attempt=attempt,
                replay_only=False)
        _require_canonical_write_proposal(operation, entry, result, checking=checking)
        if checking and result.proposal is not None:
            payload = _check_payload(ctx, entry, result.proposal, result.payload)
        elif result.proposal is not None:
            committed = _commit_result(ctx, entry, result)
            if committed.code:
                refusal, complaint, details = _commit_refusal_facts(operation, committed)
                error = _classify_failure(
                    committed.code, complaint or f"{operation} failed", refusal=refusal,
                )
                error["details"].update(details)
                return Outcome(commit=commit, ok=False, payload=None, error=error,
                    exit_code=committed.code, receipt=receipt, replayed=replayed, stdout="",
                    stderr=_render_cli_error(error, args))
            commit = "committed"
            confirmation = committed.confirmation
            receipt = {key: confirmation.get(key) for key in
                       ("transaction_id", "receipt_path", "snapshot_after")}
            replayed = bool(confirmation.get("replayed", False))
            payload = _success_payload(result.payload, confirmation)
        else:
            payload = _success_payload(result.payload, {})
        unseen = take_unseen()
        if unseen is not None and isinstance(payload, dict):
            payload = {**payload, "his_part": unseen}
        exit_code = 1 if result.diagnostic_failed else 0
        presentation = result.human_view
        view = presentation.view if isinstance(presentation, Presentation) else presentation
        if (
            getattr(args, "reply", None) in ("text", "chat")
            and not getattr(args, "json", False)
            and entry.text is not None
            and result.text_view is not None
        ):
            from learning_os.app.render import call_renderer
            from learning_os.app.study_replies import text_reply_payload

            stdout = call_renderer(operation, "text", entry.text, result.text_view) + "\n"
            snapshot_id = result.text_view.get("snapshot_id")
            if snapshot_id is None and isinstance(payload, dict):
                generated = payload.get("_generated")
                snapshot_id = payload.get("snapshot_id") or (
                    generated.get("snapshot_id") if isinstance(generated, dict) else None
                )
            payload = text_reply_payload(snapshot_id)
        elif entry.human is not None and not getattr(args, "json", False):
            from learning_os.app.render import call_renderer

            stdout = (call_renderer(operation, "human", entry.human, payload, view)
                      if view is not None else
                      call_renderer(operation, "human", entry.human, payload)) + "\n"
        else:
            stdout = json.dumps(payload, ensure_ascii=False, **_json_layout()) + "\n"
        if result.diagnostic_failed:
            _audit_diagnostic_failed(operation)
    except Exception as exc:
        if isinstance(exc, ToolFailure):
            _audit_command_failure(operation, exc.exit_code)
        elif classify(exc, "cli") is not None:
            _audit_failure(operation, exc)
        return _cli_refusal(exc, entry=entry, args=args, commit=commit,
                            receipt=receipt, replayed=replayed)
    return Outcome(commit=commit, ok=exit_code == 0, payload=payload, error=None,
        exit_code=exit_code, receipt=receipt, replayed=replayed, stdout=stdout,
        stderr="".join(f"{line}\n" for line in (
            *([f"los: his part: {unseen}"] if unseen is not None else []),
            *(presentation.notices if isinstance(presentation, Presentation) else ()))))


def _render_cli_error(error: dict, args) -> str:
    if getattr(args, "json", False):
        return json.dumps({"error": error}, ensure_ascii=False, **_json_layout()) + "\n"
    if getattr(args, "reply", None) in ("text", "chat"):
        return f"{error['message']}\n"
    lines = [f"los: {error['code']}: {error['message']}"]
    details = error.get("details") or {}
    for suggestion in details.get("suggestions", []):
        if suggestion not in error["message"]:
            lines.append(f"  did you mean: {suggestion}")
    if details.get("conflicts"):
        lines.append(json.dumps({"conflicts": details["conflicts"]}, ensure_ascii=False))
    lines.extend(map(str, details.get("diagnostics", [])))
    if details.get("remedy"):
        lines.append(f"  next: {details['remedy']}")
    return "\n".join(lines) + "\n"


def _cli_error_code(exc: Exception) -> tuple[str, bool]:
    """The D16 stderr/JSON code: the gateway.refusal code for the failure.

    Failures the refusal table does not type fall back to INVALID_REQUEST,
    exactly as _classify_failure's untyped branch does.
    """

    row = classify(exc, "gateway.refusal")
    if row is not None:
        resolved = resolve(row, exc)
        if resolved["code"] is not None:
            return resolved["code"], bool(resolved["retryable"])
    return INVALID_REQUEST, False


def _cli_refusal(exc: Exception, *, entry=None, args=None,
                 commit="none", receipt=None, replayed=False) -> Outcome:
    """Registered-operation CLI refusal rendering (SPEC 9.4, D16, OD4b).

    Without --json, stderr carries `los: <CODE>: <message>`, then one `  did
    you mean: <id>` line per suggestion not already contained in the message,
    then `  next: <remedy>` when present; R2-style extra_stderr lines, if any,
    print verbatim last. With --json, stderr carries {"error": <error object>}
    and stdout is empty. Unregistered commands keep their current output (they
    never reach this path).
    """

    row = classify(exc, "cli")
    if row is None:
        raise
    message = str(exc)
    code, retryable = _cli_error_code(exc)
    reason = getattr(exc, "reason", None)
    suggestions = getattr(exc, "suggestions", None) or ()
    remedy = getattr(exc, "remedy", None)
    error = error_object(code, message, retryable=retryable, reason=reason,
                         suggestions=list(suggestions) or None, remedy=remedy)
    diagnostics = tuple(getattr(exc, "extra_stderr", ()) or ())
    if diagnostics:
        error["details"]["diagnostics"] = list(map(str, diagnostics))
    if isinstance(exc, ToolFailure) and not getattr(args, "json", False):
        # A failed external tool is a command failure, not a typed refusal
        # (SPEC (cy) R6, (cx) D-9): its diagnostic prints once, without a
        # refusal code, and its exit is the tool's.
        stderr = f"los: {message}\n"
    else:
        stderr = _render_cli_error(error, args)
    stdout = ""
    if isinstance(exc, PostCommitFailure):
        commit = "committed"
        receipt = {key: getattr(exc, key) for key in (
            "transaction_id", "receipt_path", "snapshot_after")}
    elif isinstance(exc, TransactionRollbackIncomplete) or (
            isinstance(exc, ProjectionFailure) and not exc.rollback_complete):
        commit = "unknown"
    elif isinstance(exc, TransactionPublicationUncertain):
        commit = "unknown"
    return Outcome(commit=commit, ok=False, payload=None, error=error,
                   exit_code=resolve(row, exc)["exit"], receipt=receipt,
                   replayed=replayed, stdout=stdout, stderr=stderr)


def _classify_failure(code: int, message: str, *,
                      failure: BaseException | None = None,
                      refusal: Refusal | None = None) -> dict:
    """Turn a failed dispatch into a typed V2 error by type, never by prose.

    ``code`` is the handler's exit status, retained for call compatibility
    and deliberately ignored: exit 3 alone is ambiguous (a snapshot guard,
    a revision conflict, and a stale reviewed digest all use it), and the
    message echoes user-supplied ids that may name snapshots, approvals,
    or any other lookalike. The V2 code comes from the refusal's type —
    either the ``failure`` that propagated out of the handler, or the
    ``refusal`` pair a catching handler step recorded for the gateway.
    An untyped refusal is ``INVALID_REQUEST``.
    """
    if refusal is not None:
        return error_object(refusal.code, message, retryable=refusal.retryable)
    if failure is not None:
        row = classify(failure, "gateway.refusal")
        if row is not None:
            resolved = resolve(row, failure)
            if resolved["code"] is not None:
                if (isinstance(failure, WriteRefused)
                        and failure.gateway_message is not None):
                    message = failure.gateway_message
                reason = remedy = suggestions = None
                if (isinstance(failure, WriteRefused)
                        and failure.reason is not None):
                    reason = failure.reason
                    suggestions = getattr(failure, "suggestions", None)
                    remedy = failure.remedy
                return error_object(resolved["code"], message,
                                      retryable=resolved["retryable"],
                                      reason=reason, suggestions=suggestions,
                                      remedy=remedy)
    return error_object(INVALID_REQUEST, message, retryable=False)


def _v2_exit_code(handler_code: int, error: dict | None) -> int:
    """Exit status for a V2 dispatch: STALE_SNAPSHOT exits 3 on every path.

    Every other refusal keeps the handler's own exit code.
    """
    if error is not None and error.get("code") == STALE_SNAPSHOT:
        return 3
    return handler_code


def _resolved_dispatch_error(exc: BaseException) -> dict:
    """Resolve one typed ``gateway.dispatch`` failure to its error object."""
    row = classify(exc, "gateway.dispatch")
    assert row is not None
    resolved = resolve(row, exc)
    return error_object(resolved["code"], str(exc),
                        retryable=resolved["retryable"],
                        details=resolved["details"])


def _v2_response(
    envelope: dict,
    *,
    ok: bool,
    replayed: bool = False,
    transaction_id: str | None = None,
    receipt_path: str | None = None,
    snapshot_after: str | None = None,
    result: dict | None = None,
    error: dict | None = None,
) -> dict:
    from learning_os.store.diagnostics import conventions as diag_conventions
    from learning_os.store.diagnostics import tracer as diag_tracer

    # Phase 4A: the persisted response summary. IDs and codes only — never
    # `result` (domain facts may echo learner content) and never the error
    # message (validator text may quote canonical prose). The Operations
    # view and the resolver rebuild responses from this alone.
    diag_tracer.emit_event(
        diag_conventions.EVENT_RESPONSE_EMITTED,
        status="ok" if ok else "error",
        attrs={
            "ok": ok,
            "code": (error or {}).get("code"),
            "retryable": (error or {}).get("retryable", False),
            "replayed": replayed,
            "transaction_id": transaction_id,
            "receipt_path": receipt_path,
            "snapshot_after": snapshot_after,
        })
    return {
        "schema_version": 2,
        "request_id": str(envelope.get("request_id") or "invalid-request"),
        "idempotency_key": str(envelope.get("idempotency_key") or "invalid-request"),
        "capability": str(envelope.get("capability") or "invalid-capability"),
        "ok": ok,
        "replayed": replayed,
        "transaction_id": transaction_id,
        "receipt_path": receipt_path,
        "snapshot_after": snapshot_after,
        "result": dict(result or {}),
        "error": error,
    }


# An exact retry must answer with the domain fact the first call answered
# with, not merely with bookkeeping. The caller asked "where did my capture
# go?", and a replay that omits `captured` forces the interface to either guess
# or send the write a second time. The path is recovered from the already
# committed receipt — the handler is never rerun, so a file capture never
# reopens or rereads the external source it was approved against.
_REPLAY_DOMAIN_RESULT: dict[str, tuple[str, str]] = {
    "capture.create": ("captured", "work/inbox/"),
    "garden.seed.create": ("seed_path", "knowledge/garden/"),
}


def _replayed_batch_result(payload: object,
                           replay: TransactionResult) -> dict:
    """Recover the original batch breakdown from verified evidence alone.

    A retry carries an envelope proven identical-intent to the approved one,
    so its bundle is the verified request record, in request order; the
    validated receipt's ``writes`` prove what the transaction created. The
    replayed set is exactly the difference — no handler rerun, no live
    canonical reads. Replayed-note paths come from the bundle rather than
    the receipt, which is sound only because durable notes are never
    deleted or moved (``artifact.delete`` is forbidden; ``note.revise``
    preserves id, path, and role).
    """
    from learning_os.app.session import UNPROVABLE_AGGREGATE_LEDGERS

    if not isinstance(payload, dict) or not isinstance(
            payload.get("bundle"), dict):
        raise _ReplayRecoveryError(
            "replayed batch evidence carries no verified bundle")
    notes = payload["bundle"].get("notes")
    if not isinstance(notes, list) or not notes:
        raise _ReplayRecoveryError(
            "replayed batch evidence carries no verified notes list")
    requested: list[tuple[str, str]] = []
    for item in notes:
        analysis = item.get("analysis") if isinstance(item, dict) else None
        if not isinstance(analysis, dict) \
                or not isinstance(analysis.get("id"), str) \
                or not isinstance(analysis.get("path"), str):
            raise _ReplayRecoveryError(
                "replayed batch evidence carries a malformed bundle item")
        requested.append((analysis["id"], analysis["path"]))
    if len({note_id for note_id, _ in requested}) != len(requested):
        raise _ReplayRecoveryError(
            "replayed batch evidence carries duplicate note ids")
    receipt = replay.receipt
    if not isinstance(receipt, dict):
        raise _ReplayRecoveryError("replayed evidence carries no receipt")
    writes = receipt.get("writes")
    if not isinstance(writes, list):
        raise _ReplayRecoveryError("replayed batch receipt writes are malformed")
    by_id = dict(requested)
    created: set[str] = set()
    for row in writes:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str):
            raise _ReplayRecoveryError(
                "replayed batch receipt write row is malformed")
        written = row["path"]
        if written in UNPROVABLE_AGGREGATE_LEDGERS:
            continue
        if row.get("created") is not True \
                or not written.startswith("knowledge/notes/") \
                or ".." in written.split("/") \
                or not written.endswith(".md"):
            raise _ReplayRecoveryError(
                f"replayed batch receipt writes outside knowledge/notes/: "
                f"{written}")
        note_id = written.rsplit("/", 1)[-1][:-len(".md")]
        if note_id not in by_id or by_id[note_id] != written \
                or note_id in created:
            raise _ReplayRecoveryError(
                f"replayed batch receipt write matches no requested note: "
                f"{written}")
        created.add(note_id)
    return {
        "created_note_ids": [note_id for note_id, _ in requested
                             if note_id in created],
        "replayed_note_ids": [note_id for note_id, _ in requested
                              if note_id not in created],
        "note_paths": dict(requested),
    }


def _replayed_domain_result(root: Path, capability: str,
                            replay: TransactionResult,
                            payload: object = None) -> dict:
    """Recover the original domain facts from the already-validated receipt.

    ``replay.receipt`` has already been schema-validated and cross-bound to
    this exact request by ``replay_for_request`` — its capability, status, and
    transaction id are trustworthy. This checks only the domain-specific shape
    every capture-like capability's receipt must have: exactly one created
    write inside the capability's own directory. Rereading or re-verifying the
    generic fields here would be the "weaker helper" the recovery design
    forbids. A batch receipt instead carries the created subset of a verified
    bundle, recovered with the retry envelope's identical-intent payload.
    """
    if capability == "note.analysis.save_batch":
        return _replayed_batch_result(payload, replay)
    try:
        field, prefix = _REPLAY_DOMAIN_RESULT[capability]
    except KeyError:
        return {}
    receipt = replay.receipt
    if not isinstance(receipt, dict):
        raise _ReplayRecoveryError("replayed evidence carries no receipt")
    writes = receipt.get("writes")
    if not isinstance(writes, list) or len(writes) != 1:
        raise _ReplayRecoveryError(
            f"replayed receipt must record exactly one write, found "
            f"{len(writes) if isinstance(writes, list) else 'a non-list'}"
        )
    row = writes[0]
    if not isinstance(row, dict) or not row.get("created") \
            or not isinstance(row.get("path"), str):
        raise _ReplayRecoveryError("replayed receipt write row is malformed")
    written = row["path"]
    if not written.startswith(prefix) or ".." in written.split("/"):
        raise _ReplayRecoveryError(
            f"replayed receipt writes outside {prefix}: {written}"
        )
    return {field: written}


# Shared multi-entry ledgers a transaction only ever partially writes. Receipt
# V2 proves this transaction's own row inside each of them (cross-checked by
# `replay_for_request`), never their whole byte content — so replay-repair can
def _replay_response(root: Path, envelope: dict,
                     replay: TransactionResult) -> dict:
    receipt_path = replay.receipt_path.relative_to(root).as_posix()
    confirmation = {
        "transaction_id": replay.transaction_id,
        "receipt_path": receipt_path,
        "artifact_revisions": dict(replay.revisions),
        "snapshot_after": replay.snapshot_after,
        "replayed": True,
        **_replayed_domain_result(root, str(envelope.get("capability")), replay,
                                  envelope.get("payload")),
    }
    return _v2_response(
        envelope,
        ok=True,
        replayed=True,
        transaction_id=replay.transaction_id,
        receipt_path=receipt_path,
        snapshot_after=replay.snapshot_after,
        result=confirmation,
    )


def close_attempt(attempt, code: int, status: str,
                   attrs: dict | None = None) -> int:
    """Close the attempt span and report the exit code unchanged.

    The response emission is recorded here — the one place every gateway
    return funnels through — so no return site can forget its span.
    """
    from learning_os.store.diagnostics import conventions as diag_conventions
    from learning_os.store.diagnostics import tracer as diag_tracer

    stage = (attrs or {}).get("stage")
    if status == "error" and stage in diag_conventions.FAILURE_STAGES:
        diag_tracer.emit_event(
            diag_conventions.EVENT_STAGE_FAILED,
            span_id=attempt.span_id, context=attempt.context,
            stage=stage, status="error",
            attrs={"exit_code": code})
    attempt.close(status, {"exit_code": code, **(attrs or {})})
    return code


def _commit_from_response(response: dict | None) -> str:
    """The Outcome commit flag derived from the final V2 response (SPEC §11.2).

    ``"committed"`` when the response proves a commit (ok, a replay, or a
    transaction id); ``"unknown"`` when the error details prove an incomplete
    rollback; ``"none"`` otherwise. The two site-known unknowns — the
    ``gateway.dispatch`` Exception row and a carried
    ``TransactionRollbackIncomplete`` refusal — pass ``commit="unknown"``
    explicitly at their ``_finish`` call.
    """
    if response is None:
        return "none"
    if response.get("ok") or response.get("replayed") \
            or response.get("transaction_id") is not None:
        return "committed"
    error = response.get("error") or {}
    if (error.get("details") or {}).get("rollback_complete") is False:
        return "unknown"
    return "none"


def _finish(attempt, code: int, status: str, attrs: dict | None, *,
            stdout: list[str], stderr: list[str],
            response: dict | None = None,
            commit: str | None = None) -> Outcome:
    """Close the gateway attempt before building the returned outcome."""
    exit_code = close_attempt(attempt, code, status, attrs)
    if response is None:
        return Outcome(commit="none", ok=False, payload=None, error=None,
                       exit_code=exit_code, receipt=None, replayed=False,
                       stdout="".join(stdout), stderr="".join(stderr))
    transaction_id = response.get("transaction_id")
    if transaction_id is not None:
        receipt: dict | None = {
            "transaction_id": transaction_id,
            "receipt_path": response.get("receipt_path"),
            "snapshot_after": response.get("snapshot_after"),
        }
    else:
        receipt = None
    ok = bool(response.get("ok"))
    return Outcome(
        commit=commit if commit is not None else _commit_from_response(response),
        ok=ok,
        payload=dict(response.get("result") or {}) if ok else None,
        error=response.get("error"),
        exit_code=exit_code,
        receipt=receipt,
        replayed=bool(response.get("replayed", False)),
        stdout="".join(stdout),
        stderr="".join(stderr),
    )


def _registered_compute(root: Path, operation: str, envelope: dict,
                        payload: dict, *, context: GatewayRequestContext,
                        definitions: Mapping[str, CapabilityDefinition]) -> tuple[int, dict]:
    """Run a registered handler, checking or committing its proposal once.

    Shared schema-driven admission first (``prepare_dispatch``), then the
    request filtered to the effective request-schema properties, then the
    handler. A proposal commits once via ``commit_proposal``. Success is a
    data projection plus receipt facts; typed refusals propagate to
    dispatch classification. In check mode the proposal is checked, never
    committed, and rendered with ``render_check``.
    """
    _ensure_handlers(operation)
    entry = REGISTRY[operation]
    namespace = prepare_dispatch(root, definitions[operation], envelope, payload)
    properties = request_schema(root, operation).get("properties", {})
    req = {key: value for key, value in vars(namespace).items()
           if key in properties}
    checking = payload.get("check") is True
    ctx = OpContext(
        root=root,
        operation=operation,
        channel=context.channel,
        invocation="check" if checking else _KIND_TO_INVOCATION.get(
            entry.kind, "command"),
        gateway=context,
        effects=entry.effects,
    )
    _take_gateway_refusal()
    try:
        res = entry.handler(ctx, req)
    except ToolFailure as exc:
        raise WriteRefused("external-tool failure results are CLI-only", exit_code=2) from exc
    if isinstance(res.payload, GatewayDispatch):
        raise WriteRefused(f"{operation}: reviewed dispatch is CLI-only", exit_code=2)
    _require_canonical_write_proposal(operation, entry, res, checking=checking)
    if checking and res.proposal is not None:
        rendered = _check_payload(ctx, entry, res.proposal, res.payload)
        _take_gateway_refusal()
        return 0, rendered
    review_error = review_evidence_error(root, envelope)
    if review_error is not None:
        _audit_direct_refused(operation, 2)
        return 2, {"error": review_error, "error_code": UNCONFIRMED}
    if res.proposal is None:
        final = _success_payload(res.payload, {})
        _take_gateway_refusal()
    else:
        committed = _commit_result(ctx, entry, res)
        if committed.code != 0:
            refusal, complaint, details = _commit_refusal_facts(operation, committed)
            result: dict[str, object] = {"error": complaint, "error_details": details}
            if refusal is not None:
                result["error_code"] = refusal.code
                result["error_retryable"] = refusal.retryable
            return committed.code, result
        _take_gateway_refusal()
        final = _success_payload(res.payload, committed.confirmation)
    if res.diagnostic_failed:
        error_text = json.dumps(final, separators=(",", ":"))
        _audit_diagnostic_failed(operation)
        return 1, {"error": error_text}
    return 0, final


def _v2_error_outcome(
    root: Path,
    envelope: dict,
    attempt,
    *,
    exit_code: int,
    error: dict,
    stage_attrs: dict | None,
    stdout: list[str],
    stderr: list[str],
    transaction_id: str | None = None,
    receipt_path: str | None = None,
    snapshot_after: str | None = None,
    commit: str | None = None,
) -> Outcome:
    """Validate, serialize, and close a V2 refusal outcome."""
    response = _v2_response(
        envelope,
        ok=False,
        transaction_id=transaction_id,
        receipt_path=receipt_path,
        snapshot_after=snapshot_after,
        error=error,
    )
    _validate_capability_envelope(root, response, kind="result")
    stdout.append(json.dumps(response, ensure_ascii=False, **_json_layout()) + "\n")
    return _finish(
        attempt, exit_code, "error", stage_attrs,
        stdout=stdout, stderr=stderr, response=response, commit=commit,
    )


def _outcome_from_table(
    root: Path,
    envelope: dict,
    attempt,
    exc: BaseException,
    *,
    context: str,
    stdout: list[str],
    stderr: list[str],
    message: str | None = None,
    transaction_id: str | None = None,
    receipt_path: str | None = None,
    snapshot_after: str | None = None,
    commit: str | None = None,
) -> Outcome:
    """Translate ``exc`` via ``outcomes.TABLE[context]`` into a V2 Outcome."""
    row = classify(exc, context)
    assert row is not None
    resolved = resolve(row, exc)
    error = error_object(
        resolved["code"],
        str(exc) if message is None else message,
        retryable=resolved["retryable"],
        details=resolved["details"],
    )
    return _v2_error_outcome(
        root, envelope, attempt,
        exit_code=resolved["exit"],
        error=error,
        stage_attrs=resolved["close"],
        stdout=stdout,
        stderr=stderr,
        transaction_id=transaction_id,
        receipt_path=receipt_path,
        snapshot_after=snapshot_after,
        commit=commit,
    )


def _replay_failure_tag(exc: BaseException) -> str:
    if isinstance(exc, TransactionIdempotencyConflict):
        return "conflict"
    if isinstance(exc, (ReplayEvidenceError, _ReplayRecoveryError)):
        return "evidence-error"
    if isinstance(exc, TransactionRecoveryConflict):
        return "recovery-conflict"
    return "lookup-failed"


def run_gateway(root: Path, envelope: dict, *, requested: str,
                definitions: Mapping[str, CapabilityDefinition],
                attempt, replay_only: bool,
                ingress: str = INGRESS_CLI) -> Outcome:
    """Run one V2 envelope through admission at the supplied entry point."""
    from learning_os.app.admission import gesture_allowed, gesture_refusal, ingress_refusal
    from learning_os.app.session import (
        repair_replayed_session_ownership as _repair_replayed_session_ownership,
    )
    from learning_os.store.diagnostics import conventions as diag_conventions
    from learning_os.store.evidence import replay_for_request
    from learning_os.store.fingerprint import canonical_fingerprint
    from learning_os.store.revisions import load_revisions

    stdout: list[str] = []
    stderr: list[str] = []
    is_v2 = envelope.get("schema_version") == 2
    try:
        _validate_capability_envelope(root, envelope, kind="request")
    except WriteRefused as exc:
        if not is_v2:
            close_attempt(attempt, 2, "error", {"stage": "core.admission"})
            raise
        _audit_failure(envelope.get("capability"), exc)
        return _v2_error_outcome(
            root, envelope, attempt,
            exit_code=2,
            error=error_object(INVALID_REQUEST, str(exc), retryable=False),
            stage_attrs={"stage": "core.admission"},
            stdout=stdout, stderr=stderr,
        )
    attempt.event(diag_conventions.EVENT_ENVELOPE_VALIDATED,
                  attrs={"request_id": envelope.get("request_id"),
                         "idempotency_key": envelope.get("idempotency_key")})
    if envelope.get("capability") != requested:
        _audit_direct_refused(envelope.get("capability"), 2)
        return _v2_error_outcome(
            root, envelope, attempt,
            exit_code=2,
            error=error_object(
                INVALID_REQUEST,
                "envelope capability does not match requested capability",
                retryable=False,
            ),
            stage_attrs={"stage": "core.admission"},
            stdout=stdout, stderr=stderr,
        )
    # ``command_definitions`` is the public allowlist; an unknown name receives a
    # typed GatewayResultV2 error rather than a transport exit.
    if requested not in definitions:
        from learning_os.store.contracts.capability_catalog import unknown_capability_message

        _audit_direct_refused(envelope.get("capability"), 2)
        return _v2_error_outcome(
            root, envelope, attempt,
            exit_code=2,
            error=error_object(
                UNKNOWN_CAPABILITY,
                unknown_capability_message(requested),
                retryable=False,
            ),
            stage_attrs={"stage": "core.admission"},
            stdout=stdout, stderr=stderr,
        )
    refusal = ingress_refusal(
        ingress, envelope["channel"], requested, envelope["approval"]["kind"])
    if refusal is not None:
        # 2B: the ingress, not the envelope, decides which provenance a
        # request may claim; this runs before approval and the snapshot check.
        _audit_direct_refused(envelope.get("capability"), 2)
        return _v2_error_outcome(
            root, envelope, attempt,
            exit_code=2,
            error=error_object(UNCONFIRMED, refusal, retryable=False),
            stage_attrs={"stage": "core.admission"},
            stdout=stdout, stderr=stderr,
        )
    payload = envelope.get("payload", {})
    try:
        context = _context_from_v2(envelope, ingress=ingress)
    except WriteRefused as exc:
        _audit_failure(envelope.get("capability"), exc)
        return _v2_error_outcome(
            root, envelope, attempt,
            exit_code=2,
            error=error_object(UNCONFIRMED, str(exc), retryable=False),
            stage_attrs={"stage": "core.approval"},
            stdout=stdout, stderr=stderr,
        )
    if context.approval_kind == "direct-user-gesture" \
            and not gesture_allowed(context.capability, context.channel):
        # Closed user-originated gesture allowlist; untrusted producers claiming
        # a gesture outside it fail closed before the snapshot check.
        _audit_direct_refused(envelope.get("capability"), 2)
        return _v2_error_outcome(
            root, envelope, attempt,
            exit_code=2,
            error=error_object(
                UNCONFIRMED,
                gesture_refusal(context.capability, context.channel),
                retryable=False,
            ),
            stage_attrs={"stage": "core.approval"},
            stdout=stdout, stderr=stderr,
        )
    attempt.event(diag_conventions.EVENT_APPROVAL_PASSED)
    # Replay lookup, evidence validation, response construction, and
    # session-ledger repair are one critical section under the exclusive
    # operator lock so concurrent replays never race the session ledger or read
    # an in-flight commit.
    replay: TransactionResult | None = None
    failure: BaseException | None = None
    try:
        with _operator_lock(root):
            restore_guards_current = False
            response: dict | None = None
            try:
                replay = replay_for_request(root, context)
                if replay is not None:
                    response = _replay_response(root, envelope, replay)
                    _validate_capability_envelope(root, response, kind="result")
                    _repair_replayed_session_ownership(
                        root, replay,
                        session_id=envelope.get("session_id"))
                elif (kept := _kept_answer(root, requested, context)) is not None:
                    response = _v2_response(
                        envelope, ok=True, replayed=True,
                        snapshot_after=envelope["expected_snapshot"], result=dict(kept))
                    _validate_capability_envelope(root, response, kind="result")
                elif replay_only:
                    # Check the capability payload without invoking its handler.
                    prepare_dispatch(root, definitions[requested], envelope, payload)
                    revisions = load_revisions(root)
                    restore_guards_current = (
                        envelope["expected_snapshot"] == f"sha256:{canonical_fingerprint(root)}"
                        and all(revisions.get(artifact, 0) == wanted
                                for artifact, wanted in envelope["expected_revisions"].items())
                    )
            except (
                TransactionIdempotencyConflict,
                ReplayEvidenceError,
                _ReplayRecoveryError,
                TransactionRecoveryConflict,
                TransactionFailure,
            ) as exc:
                _audit_failure(envelope.get("capability"), exc)
                attempt.event(
                    diag_conventions.EVENT_REPLAY_CHECKED,
                    status="error",
                    attrs={"outcome": _replay_failure_tag(exc)},
                )
                return _outcome_from_table(
                    root, envelope, attempt, exc,
                    context="gateway.replay",
                    stdout=stdout, stderr=stderr,
                )
            attempt.event(diag_conventions.EVENT_REPLAY_CHECKED,
                          attrs={"outcome": "miss" if response is None else "hit"})
            if response is not None:
                stdout.append(json.dumps(response, ensure_ascii=False, **_json_layout()) + "\n")
                return _finish(attempt, 0, "ok", {"replayed": True},
                               stdout=stdout, stderr=stderr, response=response)
            if replay_only:
                _audit_direct_refused(envelope.get("capability"), 2)
                return _v2_error_outcome(
                    root, envelope, attempt,
                    exit_code=2,
                    error=error_object(
                        UNCONFIRMED,
                        "no committed receipt exists for this exact request",
                        retryable=False,
                        details={"receipt_absent": True, "guards_current": restore_guards_current},
                    ),
                    stage_attrs={"stage": "core.replay"},
                    stdout=stdout, stderr=stderr,
                )
            actual_snapshot = f"sha256:{canonical_fingerprint(root)}"
            if envelope["expected_snapshot"] != actual_snapshot:
                _audit_direct_refused(envelope.get("capability"), 3)
                return _v2_error_outcome(
                    root, envelope, attempt,
                    exit_code=3,
                    error=error_object(
                        STALE_SNAPSHOT,
                        "canonical state changed since this request was approved",
                        retryable=True,
                        details={
                            "expected": envelope["expected_snapshot"],
                            "actual": actual_snapshot,
                        },
                    ),
                    stage_attrs={"stage": "core.snapshot_guard"},
                    stdout=stdout, stderr=stderr,
                )
            attempt.event(diag_conventions.EVENT_SNAPSHOT_GUARD_PASSED)
            with gateway_request_context(context), verified_gateway_snapshot(
                root, actual_snapshot
            ):
                _ensure_handlers(requested)
                if requested not in REGISTRY:
                    raise WriteRefused(f"capability {requested} is not registered")
                code, result = _registered_compute(
                    root, requested, envelope, payload,
                    context=context, definitions=definitions)
    except WriteRefused as exc:
        _audit_failure(envelope.get("capability"), exc)
        # Preserve an explicit exit_code override (amendment (ac)).
        code = exc.exit_code if exc.exit_code is not None else 2
        result = {"error": str(exc)}
        failure = exc
    except TransactionSnapshotConflict as exc:
        _audit_failure(envelope.get("capability"), exc)
        return _outcome_from_table(
            root, envelope, attempt, exc,
            context="gateway.dispatch",
            message="canonical state changed before the transaction write window",
            stdout=stdout, stderr=stderr,
        )
    except (
        ProjectionFailure,
        TransactionPublicationUncertain,
        PostCommitFailure,
        TransactionRecoveryConflict,
        TransactionRollbackIncomplete,
    ) as exc:
        _audit_failure(envelope.get("capability"), exc)
        transaction_id = receipt_path = snapshot_after = commit = None
        if isinstance(exc, (TransactionPublicationUncertain, PostCommitFailure)):
            transaction_id = exc.transaction_id
            receipt_path = exc.receipt_path
            if isinstance(exc, TransactionPublicationUncertain):
                commit = "unknown"
            else:
                snapshot_after = exc.snapshot_after
        elif isinstance(exc, TransactionRollbackIncomplete):
            commit = "unknown"
        return _outcome_from_table(
            root, envelope, attempt, exc,
            context="gateway.dispatch",
            stdout=stdout, stderr=stderr,
            transaction_id=transaction_id, receipt_path=receipt_path,
            snapshot_after=snapshot_after, commit=commit,
        )
    except (TransactionFailure, PracticeSidecarUnreadable, ValueError) as exc:
        _audit_failure(envelope.get("capability"), exc)
        code, result = 2, {"error": str(exc)}
        failure = exc
    except Exception as exc:  # fail closed behind a typed V2 boundary
        _audit_failure(envelope.get("capability"), exc)
        return _outcome_from_table(
            root, envelope, attempt, exc,
            context="gateway.dispatch",
            message=str(exc) or type(exc).__name__,
            stdout=stdout, stderr=stderr,
            commit="unknown",
        )
    confirmation = result if code == 0 else {}
    complaint = str(result.get("error") or f"{requested} failed")
    carried = result.get("error_code")
    refusal = Refusal(carried, bool(result.get("error_retryable"))) \
        if isinstance(carried, str) else None
    error = None if code == 0 else _classify_failure(
        code, complaint, failure=failure, refusal=refusal)
    if error is not None:
        error["details"].update(result.get("error_details", {}))
    response = _v2_response(
        envelope,
        ok=code == 0,
        replayed=bool(confirmation.get("replayed", False)),
        transaction_id=confirmation.get("transaction_id"),
        receipt_path=confirmation.get("receipt_path"),
        snapshot_after=confirmation.get("snapshot_after"),
        result=result if code == 0 else {},
        error=error,
    )
    _validate_capability_envelope(root, response, kind="result")
    stdout.append(json.dumps(response, ensure_ascii=False, **_json_layout()) + "\n")
    # A carried (INTERNAL_FAILURE, True) pair is TransactionRollbackIncomplete,
    # whose commit outcome is genuinely unknown.
    carried_unknown = refusal == Refusal(INTERNAL_FAILURE, True)
    return _finish(
        attempt, _v2_exit_code(code, error),
        "ok" if code == 0 else "error",
        {"replayed": bool(confirmation.get("replayed", False))} if code == 0 else {},
        stdout=stdout, stderr=stderr, response=response,
        commit="unknown" if carried_unknown else None)


def preview_registered_operation(
    root: Path,
    capability: str,
    payload: dict[str, object],
    *,
    request_id: str,
    idempotency_key: str,
    channel: str,
    approval_kind: str,
    snapshot: str,
    expected_revisions: object,
) -> tuple[dict[str, object], dict[Path, str]]:
    """Run one registered operation in check mode and return its payload and writes."""
    context = _preview_request_context(
        request_id=request_id,
        idempotency_key=idempotency_key,
        capability=capability,
        channel=channel,
        approval_kind=approval_kind,
        expected_snapshot=snapshot,
    )
    envelope = {
        "schema_version": GATEWAY_SCHEMA_VERSION,
        "capability": capability,
        "expected_snapshot": snapshot,
        "expected_revisions": expected_revisions if isinstance(expected_revisions, dict) else {},
    }
    with _operator_lock(root, shared=True):
        _ensure_handlers(capability)
        ctx = OpContext(
            root=root,
            operation=capability,
            channel=channel,
            invocation="check",
            gateway=context,
            effects=REGISTRY[capability].effects,
        )
        if ctx.snapshot_id() != snapshot:
            raise WriteRefused("The checked snapshot changed. Ask for the change again.")
        with gateway_request_context(context), verified_gateway_snapshot(root, snapshot):
            from learning_os.store.contracts.capability_catalog import command_definitions

            namespace = prepare_dispatch(root, command_definitions(root)[capability], envelope, payload)
            keys = request_schema(root, capability).get("properties", {})
            params = {name: value for name, value in vars(namespace).items() if name in keys}
            result = REGISTRY[capability].handler(ctx, params)
    if result.proposal is None or not isinstance(result.payload, dict):
        raise WriteRefused("Core did not produce checked effects for the preview.")
    return result.payload, result.proposal.writes
