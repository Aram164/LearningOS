#!/usr/bin/env python3
"""Seal one GatewayEnvelopeV2 from caller-supplied intent (WORKFLOWS §25c).

The §25c ceremony without hand-rolled hashing: reads the current snapshot
live, takes guards, payload, and identities on the command line, and emits
the sealed envelope. Reads the repository; writes nothing canonical (an
--out path inside the repo is refused — envelopes belong in scratch).

With ``--guards auto`` the guard set is derived from the registered operation's
proposal via ``_derive_registered_guards``: checked once (or inspected directly
with ``--submit``) without committing, and read against the live snapshot and
revision ledger under the same operator lock.

With ``--submit`` the tool also applies what it sealed: one call per write.
The gateway receives the envelope exactly as ``los capability NAME
--payload-file`` would, and the result is printed as that command prints it.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
import secrets
import sys
from pathlib import Path

EXPECTED_CORE_ROOT_ENV = "LOS_EXPECTED_CORE_ROOT"


def _verify_learning_os_origin_pre_import() -> Path:
    """Fail closed before importing learning_os if sys.path resolves another checkout."""
    script_pkg = (Path(__file__).resolve().parent / "learning_os").resolve()
    env_core = os.environ.get(EXPECTED_CORE_ROOT_ENV)
    if env_core:
        env_pkg = (Path(env_core).resolve() / "tools" / "learning_os").resolve()
        if not env_pkg.is_dir():
            sys.stderr.write(
                f"seal_envelope: execution identity check failed before import: "
                f"{EXPECTED_CORE_ROOT_ENV} package directory missing ({env_pkg}); "
                "refusing to execute\n"
            )
            raise SystemExit(2)
        if script_pkg.is_dir() and script_pkg != env_pkg:
            sys.stderr.write(
                f"seal_envelope: execution identity mismatch before import: script package "
                f"{script_pkg} differs from {EXPECTED_CORE_ROOT_ENV} {env_pkg}; "
                "refusing to execute\n"
            )
            raise SystemExit(2)
        if not script_pkg.is_dir():
            script_pkg = env_pkg
    if not script_pkg.is_dir():
        sys.stderr.write(
            f"seal_envelope: execution identity check failed before import: expected package "
            f"directory missing ({script_pkg}); refusing to execute\n"
        )
        raise SystemExit(2)
    spec = importlib.util.find_spec("learning_os")
    origin = Path(spec.origin).resolve() if (spec is not None and spec.origin) else None
    if origin is None or origin.parent != script_pkg:
        sys.stderr.write(
            f"seal_envelope: execution identity mismatch before import: expected {script_pkg}, "
            f"resolved {origin}; refusing to execute\n"
        )
        raise SystemExit(2)
    return script_pkg


def _audit_loaded_learning_os_modules(expected_pkg: Path) -> None:
    """Verify every loaded learning_os module resolves strictly inside expected_pkg."""
    pkg = sys.modules.get("learning_os")
    pkg_file = getattr(pkg, "__file__", None) if pkg is not None else None
    if not isinstance(pkg_file, str) or Path(pkg_file).resolve().parent != expected_pkg:
        sys.stderr.write(
            f"seal_envelope: execution identity mismatch after import: expected {expected_pkg}, "
            f"loaded {pkg_file!r}; refusing to execute\n"
        )
        raise SystemExit(2)
    for name, module in list(sys.modules.items()):
        if name != "learning_os" and not name.startswith("learning_os."):
            continue
        mod_file = getattr(module, "__file__", None)
        if mod_file is None:
            continue
        resolved = Path(mod_file).resolve()
        if resolved != expected_pkg and expected_pkg not in resolved.parents:
            sys.stderr.write(
                f"seal_envelope: split-module execution identity mismatch: {name} loaded from "
                f"{resolved}, expected inside {expected_pkg}; refusing to execute\n"
            )
            raise SystemExit(2)


_EXPECTED_LEARNING_OS_PKG = _verify_learning_os_origin_pre_import()

from learning_os.adapters.seal_parser import (  # noqa: E402
    SEAL_GUARDS_STDIN_ENV,
    build_seal_parser,
    normalize_check_record,
)
from learning_os.adapters.study_broker import (  # noqa: E402
    GATE_SOCK_ENV,
    send_broker_request,
)
from learning_os.adapters.study_policies import (  # noqa: E402
    REVIEWED_SEALING_CAPABILITIES,
    requires_reviewed_seal,
)
from learning_os.app.admission import ingress_refusal  # noqa: E402
from learning_os.app.handlers import ensure_registered  # noqa: E402
from learning_os.app.registry import REGISTRY  # noqa: E402
from learning_os.domain.failures import WriteRefused  # noqa: E402
from learning_os.store.contracts.gateway import (  # noqa: E402
    APPROVAL_KINDS,
    GATEWAY_CHANNELS,
    GATEWAY_SCHEMA_VERSION,
    INGRESS_CLI,
    INGRESS_KEEPER,
    INGRESS_STUDY_CHAT,
    KEEPER_CAPABILITY,
    intent_sha256,
)
from learning_os.store.contracts.write_scopes import guard_tool_output_path  # noqa: E402
from learning_os.store.fingerprint import canonical_fingerprint  # noqa: E402
from learning_os.store.fs import atomic_write_text_exclusive, write_file_create_only  # noqa: E402
from learning_os.store.study_fence import (  # noqa: E402
    MAX_STUDY_JSON_BYTES,
    STUDY_FENCE_CORE_ENV,
    STUDY_FENCE_SCRATCH_ENV,
    read_optional_study_or_staged_file,
    write_local_output_file,
)

_audit_loaded_learning_os_modules(_EXPECTED_LEARNING_OS_PKG)

# capability-envelope.schema.json bounds request_id at 128 characters.
REQUEST_ID_MAX = 128

# Replacement, import, and revision capabilities must pass a reviewed preflight
# record (`--check-out REC` or `--check --report-out REC`) via `--guards-from`
# rather than one-call `--submit` (D-13). Declared in study_policies; any
# capability that replaces only in one mode (`REVIEWED_SEALING_MODES`)
# is decided per payload by `requires_reviewed_seal`.
REVIEW_REQUIRED_CAPABILITIES = REVIEWED_SEALING_CAPABILITIES


def _every_reason(refusal: WriteRefused) -> str:
    """The refusal with each reason the command itself prints, so nobody has to run it a second way."""
    return "\n".join([f"{refusal}; fix the payload and seal again", *refusal.extra_stderr])


def _fresh_request_id(key: str) -> str:
    """Mint a new request id for this sealing run (WORKFLOWS §25c step 4).

    Each sealing run is a new attempt with its own key, so a key-derived id is
    never needed. An exact retry does not come back here: it resubmits the
    envelope this run already produced, because replay binds the committed
    request id and refuses a re-sealed envelope under a used key.
    """
    suffix = secrets.token_hex(4)
    stem = key[:REQUEST_ID_MAX - len("request--") - len(suffix)]
    return f"request-{stem}-{suffix}"


def _parse_revision(spec: str) -> tuple[str, int]:
    artifact, sep, revision = spec.partition("=")
    if not sep or not artifact.strip():
        raise ValueError(f"revision must look like ART=REV, got {spec!r}")
    try:
        number = int(revision)
    except ValueError as exc:
        raise ValueError(f"revision must look like ART=REV, got {spec!r}") from exc
    if number < 0:
        raise ValueError(f"revision must look like ART=REV, got {spec!r}")
    return artifact.strip(), number


def _load_payload(spec: str) -> dict:
    if spec.startswith("@"):
        raw = Path(spec[1:]).read_bytes()
        if len(raw) > MAX_STUDY_JSON_BYTES:
            raise ValueError(
                f"payload file exceeds size limit ({MAX_STUDY_JSON_BYTES} bytes)"
            )
        text = raw.decode("utf-8")
    else:
        text = spec
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"payload is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    return payload


def _bind_file_digests(root: Path, capability: str, payload: dict,
                       force: bool = False) -> dict:
    """Fill ``X_sha256`` for every file the payload names in a byte-bound field ``X``.

    A gateway write binds an external file to its exact bytes
    (``read_content_bound_file``), and the request schema pairs each such
    field with its digest (``file``/``file_sha256``,
    ``body_file``/``body_file_sha256``). On the operator channel the approver
    is the sealing operator, so hashing the bytes here binds exactly what its
    own ``sha256sum`` would (agent-cost D3). A digest the caller supplies is
    kept. A check record keeps the filled payload, so a file that changes
    after review no longer matches its ``--guards-from`` record. With
    ``force`` — a payload derived from a record — every digest is recomputed
    from the current bytes, so the derivation cannot replay a reviewed digest
    for bytes that have since changed.
    """
    from learning_os.store.contracts.requests import request_schema

    try:
        properties = request_schema(root, capability).get("properties", {})
    except (OSError, ValueError):
        return payload
    bound = dict(payload)
    for name in sorted(properties):
        field = name.removesuffix("_sha256")
        value = payload.get(field)
        if field == name or field not in properties \
                or (name in payload and not force) \
                or not isinstance(value, str) or value == "-":
            continue
        fence_core = os.environ.get(STUDY_FENCE_CORE_ENV)
        if fence_core:
            fence_scratch = os.environ.get(STUDY_FENCE_SCRATCH_ENV)
            try:
                _study_path, content = read_optional_study_or_staged_file(
                    value,
                    core_root=Path(fence_core),
                    scratch_dir=Path(fence_scratch) if fence_scratch else None,
                    label=name,
                )
            except WriteRefused as exc:
                raise ValueError(str(exc)) from exc
            if content is None:
                continue  # the handler's own refusal names the missing file
        else:
            source = Path(value).expanduser().resolve()
            if not source.is_file():
                continue  # the handler's own refusal names the missing file
            content = source.read_bytes()
        bound[name] = "sha256:" + hashlib.sha256(content).hexdigest()
        print(f"seal_envelope: bound {name} to the bytes of {value}", file=sys.stderr)
    return bound


def _scratch_path_problem(root: Path, raw: str, flag: str) -> str | None:
    """The refusal for an in-repo write target that is not the .venv scratch.

    The documented review flow holds records and envelopes "outside the
    repository"; an agent whose harness confines writes to the checkout can
    use the checkout's gitignored ``.venv/`` — dot-prefixed components are
    invisible to the canonical fingerprint and to Git, so scratch there can
    never move the snapshot or enter the canonical tree.
    """
    try:
        lexical = Path(os.path.abspath(Path(raw).expanduser()))
        target = lexical.resolve()
    except (RuntimeError, ValueError, OSError) as exc:
        return f"cannot resolve {flag} {raw!r}: {exc}"
    if not (target.is_relative_to(root) or lexical.is_relative_to(root)):
        return None
    venv = root / ".venv"
    if target == venv or venv in target.parents:
        return None
    return (f"seal_envelope: refusing to write {flag} inside the repository; "
            "point it outside the repository or at the checkout's gitignored "
            ".venv/ scratch")


_normalize_check_record = normalize_check_record


def _guards_from_record(
    record: object, capability: str, payload: dict,
    *, root: Path | None = None,
) -> tuple[str, dict[str, int]]:
    # S13 candidate J9-J12: record validation, in SPEC order.
    if not isinstance(record, dict) or record.get("schema") != 1:
        raise ValueError("--guards-from record schema must be 1")
    if record.get("ok") is not True:
        raise ValueError("--guards-from record reports a failed check")
    if record.get("capability") != capability:
        raise ValueError(f"--guards-from record is for capability "
                         f"{record.get('capability')!r}, not {capability!r}")
    sealing = {key: value for key, value in payload.items() if key != "check"}
    if (json.dumps(sealing, sort_keys=True)
            != json.dumps(record.get("payload"), sort_keys=True)):
        raise ValueError("--guards-from record payload differs from the sealing payload")
    binding = record.get("observed_material")
    if isinstance(binding, dict) and binding.get("sha256") and root is not None:
        from learning_os.app.handlers.plan import observed_material_for_payload

        fragment, problems = observed_material_for_payload(root, capability, sealing)
        if problems or fragment is None:
            detail = f": {problems[0]}" if problems else ""
            raise ValueError(
                "material inventory changed since check record; re-run "
                f"--check / --check-out and review the fresh record{detail}"
            )
        if fragment["observed_material"]["sha256"] != binding["sha256"]:
            raise ValueError(
                "relevant material changed since check record; re-run "
                "--check / --check-out and review the fresh record"
            )
    return record["expected_snapshot"], dict(record["expected_revisions"])


def _record_guards(
    path: str, capability: str, payload: dict, *, root: Path | None = None,
) -> tuple[str, dict[str, int]]:
    """The snapshot and revisions of a passing ``--check-out`` record at ``path``.

    Refuses a record that is unreadable, of another schema, failed, for
    another capability, or for another payload than the one being sealed.
    """
    record = _normalize_check_record(json.loads(Path(path).read_text(encoding="utf-8")))
    return _guards_from_record(record, capability, payload, root=root)


def _derive_registered_guards(root: Path, *, capability: str, payload: dict,
                              key: str, request_id: str, channel: str,
                              approval_kind: str, snapshot: str | None,
                              check_out: str | None,
                              preflight: bool = True,
                              ingress: str = INGRESS_CLI) -> tuple[str, dict[str, int]]:
    """Derive the guard set for a registered operation through the pipeline.

    The same admission (``prepare_dispatch``), namespace-to-request
    filtering, gateway request context and lock/snapshot discipline as the
    gateway's registered compute step, but the handler's proposal is
    checked once with ``check_proposal`` instead of committed. The record
    supplies the snapshot and revision guards; with ``check_out`` the
    record (plus the sealing payload) is written even when the check
    fails, so the reviewer reads the refusal. No transaction interception:
    a registered handler returns its proposal rather than committing.

    ``preflight=False`` skips the staged-shadow check. The guards never
    came from it: they are the revision ledger read for the proposal's
    artifact set under this lock. ``--submit`` uses it, because its commit
    validates the real tree anyway, and the shadow check would only run the
    same rules a second time on a copy of the repository.
    """
    from learning_os.app.check import check_proposal
    from learning_os.app.context import OpContext
    from learning_os.app.gateway import prepare_dispatch
    from learning_os.app.lock import operator_lock as _operator_lock
    from learning_os.domain.failures import WriteRefused
    from learning_os.store.contracts.capability_catalog import (
        CLOSED_OPERATIONS,
        command_definitions,
    )
    from learning_os.store.contracts.gateway import (
        GatewayRequestContext,
        gateway_request_context,
        verified_gateway_snapshot,
    )
    from learning_os.store.contracts.requests import request_schema

    definitions = command_definitions(root)
    if capability not in definitions:
        replacement = CLOSED_OPERATIONS.get(capability)
        if replacement is not None:
            raise ValueError(f"capability {capability} is closed; use {replacement} instead")
        raise ValueError(f"unknown capability: {capability}")
    if not ensure_registered(capability):
        raise ValueError(f"{capability} is not a registered operation")

    operation = REGISTRY[capability]
    envelope_stub = {
        "schema_version": GATEWAY_SCHEMA_VERSION,
        "capability": capability,
        "expected_snapshot": snapshot,
        "expected_revisions": {},
    }
    context = GatewayRequestContext(
        request_id=request_id,
        idempotency_key=key,
        capability=capability,
        channel=channel,
        intent_sha256="sha256:" + "0" * 64,
        approval_kind=approval_kind,
        approval_subject_sha256="sha256:" + "0" * 64,
        expected_snapshot=None,  # set once the snapshot below is read
        ingress=ingress,
    )
    with _operator_lock(root):
        # SPEC (co): one context, one walk. The context is built before
        # the snapshot read so the seal reuses its cached walk; the check
        # record below then reads the same cached token instead of
        # walking again. An explicit caller snapshot never seeds the
        # cache: the record keeps its independent walk.
        ctx = OpContext(
            root=root,
            operation=capability,
            channel=channel,
            invocation="check",
            gateway=context,
            effects=operation.effects,
        )
        actual_snapshot = ctx.snapshot_id() if check_out is not None else None
        if actual_snapshot is not None and snapshot is not None and snapshot != actual_snapshot:
            raise ValueError("--snapshot does not match the state being checked")
        live_snapshot = actual_snapshot or snapshot or ctx.snapshot_id()
        envelope_stub["expected_snapshot"] = live_snapshot
        context = GatewayRequestContext(
            request_id=context.request_id,
            idempotency_key=context.idempotency_key,
            capability=context.capability,
            channel=context.channel,
            intent_sha256=context.intent_sha256,
            approval_kind=context.approval_kind,
            approval_subject_sha256=context.approval_subject_sha256,
            expected_snapshot=live_snapshot,
            ingress=ingress,
        )
        ctx.gateway = context
        with gateway_request_context(context), verified_gateway_snapshot(
                root, live_snapshot):
            try:
                namespace = prepare_dispatch(
                    root, definitions[capability], envelope_stub, payload)
            except WriteRefused as exc:
                raise ValueError(_every_reason(exc)) from exc
            properties = request_schema(root, capability).get(
                "properties", {})
            req = {name: value for name, value in vars(namespace).items()
                   if name in properties}
            try:
                res = operation.handler(ctx, req)
            except WriteRefused as exc:
                raise ValueError(_every_reason(exc)) from exc
            if res.proposal is None:
                if check_out:
                    raise ValueError(
                        "--check-out requires a registered operation "
                        "returning a proposal")
                raise ValueError(
                    "guard derivation stopped before any transaction "
                    f"({capability} returned no proposal); seal this payload "
                    "with explicit --revision guards instead")
            if not preflight:
                if req.get("check") is True:
                    raise ValueError(
                        "a check payload never commits; run the command's "
                        "own --check instead of --submit")
                from learning_os.store.revisions import load_revisions
                from learning_os.store.transactions import transaction_artifacts

                revisions = load_revisions(root)
                artifacts = transaction_artifacts(
                    root, res.proposal.artifact_ids, res.proposal.writes,
                    res.proposal.deletes or ())
                return live_snapshot, {
                    artifact: revisions.get(artifact, 0)
                    for artifact in artifacts
                }
            record = check_proposal(ctx, res.proposal, include_impact=check_out is not None)
        if check_out is not None:
            from learning_os.app.gateway import issue_review_evidence

            sealing = {name: value for name, value in payload.items() if name != "check"}
            record_out = {**record, "payload": sealing, "idempotency_key": key}
            if record["ok"] is True and requires_reviewed_seal(capability, sealing):
                observed = None
                if capability in ("module.plan.import", "unit.plan.revise"):
                    from learning_os.app.handlers.plan import observed_material_for_payload

                    fragment, problems = observed_material_for_payload(root, capability, sealing)
                    if problems:
                        raise ValueError("; ".join(problems))
                    if fragment is not None:
                        observed = fragment.get("observed_material")
                        record_out["observed_material"] = observed
                record_out["review"] = issue_review_evidence(
                    root, capability, sealing, record["expected_snapshot"],
                    record["expected_revisions"], observed)
    if check_out is not None:
        target = guard_tool_output_path(check_out, repo_root=root)
        target.parent.mkdir(parents=True, exist_ok=True)
        record_text = json.dumps(record_out, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        if ingress == INGRESS_STUDY_CHAT:
            # The broker owns this private check file. Never publish this
            # controller-only preview to a receipt or the model.
            record_out["study_preview"] = res.payload
            record_text = json.dumps(record_out, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        write_file_create_only(target, record_text.encode("utf-8"),
                               mode=0o600 if ingress == INGRESS_STUDY_CHAT else 0o644)
    if record["ok"] is not True:
        # The refusal names its category: a payload failure keeps the
        # historical sentence (the procedure transcripts quote it), while an
        # environment failure says the payload cannot fix it and names the
        # lawful recovery. The classification comes from the check record's
        # producer, never from parsing this text.
        from learning_os.app.check import check_refusal_message

        raise ValueError(check_refusal_message(record))
    if check_out is None and req.get("check") is True:
        # A check never commits: the legacy dry run of a passing check
        # stopped before any transaction and advised explicit guards
        # (SPEC (bd) item 5). A check record (--check-out) is the reviewed
        # journey and keeps its guards.
        raise ValueError(
            "guard derivation stopped before any transaction"
            f" (exit 0: {capability} failed); "
            "seal this payload with explicit --revision guards instead")
    return snapshot or record["expected_snapshot"], dict(
        record["expected_revisions"])


def _committed_request(root: Path, key: str,
                       committed: dict) -> tuple[Path, dict] | None:
    """The kept envelope that committed ``key``, and its path, if one was kept.

    It is the key's retry file when that holds the committed request id and
    intent. A crash between a commit and its promotion leaves the committing
    attempt under its own name; it is promoted here, so an exact retry still
    replays. Nothing that holds the committed request is ever replaced.
    """
    from learning_os.store.session_ledger import (
        legacy_seals,
        promote_sealed_request,
        sealed_attempts,
        sealed_request_path,
    )

    def holding(candidate: Path) -> dict | None:
        try:
            envelope = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(envelope, dict) \
                and envelope.get("request_id") == committed.get("request_id") \
                and intent_sha256(envelope) == committed.get("intent_sha256"):
            return envelope
        return None

    path = sealed_request_path(root, key)
    stored = holding(path)
    if stored is not None:
        return path, stored
    for attempt in sealed_attempts(root, key, str(committed.get("request_id"))):
        stored = holding(attempt)
        if stored is not None:
            promote_sealed_request(attempt, root, key)
            return path, stored
    for old in legacy_seals(root, key):
        stored = holding(old)
        if stored is not None:
            return old, stored
    return None


def _from_study_receipt(root: Path, key: str, row: dict, *, capability: str,
                        payload: dict, channel: str, session_id: str | None,
                        approval_kind: str) -> dict | None:
    """Recover ordinary save guards from verified evidence, never today's tree.

    Review bundles and plan envelopes have independent verification consumers.
    Only discard a redundant body when reconstruction reproduces it in full.
    """
    from learning_os.domain.failures import TransactionFailure
    from learning_os.store.contracts.gateway import GatewayRequestContext
    from learning_os.store.evidence import verify_committed_evidence

    if capability not in ("study.save", "study.take-back") or row["capability"] != capability:
        return None
    request = GatewayRequestContext(
        request_id=row["request_id"], idempotency_key=key, channel=channel, capability=capability,
        intent_sha256=row["intent_sha256"], approval_kind=approval_kind,
        approval_subject_sha256=row["intent_sha256"], expected_snapshot=row["snapshot_before"],
        session_id=session_id)
    try:
        verified = verify_committed_evidence(root, request)
    except (OSError, TransactionFailure):
        return None
    if verified is None:
        return None
    receipt = verified[0]
    envelope = {
        "schema_version": GATEWAY_SCHEMA_VERSION, "request_id": row["request_id"],
        "idempotency_key": key, "capability": capability, "channel": channel,
        **({"session_id": session_id} if session_id is not None else {}),
        "expected_snapshot": receipt["snapshot_before"],
        "expected_revisions": receipt.get("expected_revisions"),
        "payload": payload, "approval": receipt["request"]["approval"],
    }
    return envelope if intent_sha256(envelope) == row["intent_sha256"] else None


def _settle_attempt(root: Path, key: str, attempt: Path) -> None:
    """After the gateway answered: keep the attempt if it committed, else drop it."""
    from learning_os.store.evidence import load_idempotency_entries
    from learning_os.store.session_ledger import discard_sealed_request

    committed = load_idempotency_entries(root).get(key)
    if committed is not None:
        saved = _committed_request(root, key, committed)
        if saved is not None:
            path, body = saved
            if (path.parent == attempt.parent and "review" not in body
                    and body == _from_study_receipt(
                        root, key, committed, capability=body["capability"], payload=body["payload"],
                        channel=body["channel"], session_id=body.get("session_id"),
                        approval_kind=body["approval"]["kind"])):
                discard_sealed_request(root, path)
    discard_sealed_request(root, attempt)  # a no-op once it was promoted


def _same_authored_intent(kept: dict, *, capability: str, channel: str,
                          session_id: str | None, payload: dict) -> bool:
    """Whether a kept envelope says what this caller asks, guards aside.

    These are the intent fields a caller chooses (``intent_subject``); the
    guards are not, because a retry seals after its own commit moved the
    tree. A sealed session decides whose ledger owns the rows, so adding,
    removing or changing it is another request, as a new channel is.
    """
    return (kept.get("capability") == capability
            and kept.get("channel") == channel
            and kept.get("session_id") == session_id
            and kept.get("payload") == payload)


def _seal_with_key(root: Path, *, capability: str, payload: dict, key: str,
                   channel: str, approval_kind: str, session_id: str | None,
                   request_id: str | None,
                   guards: tuple[str, dict[str, int]] | None = None,
                   review: dict | None = None,
                   ingress: str = INGRESS_CLI) -> tuple[Path, bool]:
    """Seal one operator write under ``key``; return the file to submit and
    whether it is a new attempt.

    If ``key`` already committed this exact capability, channel, session and
    payload, its kept envelope is returned unchanged, so the gateway replays
    the original receipt. Otherwise a fresh envelope is sealed into a new attempt file of
    its own: with ``guards`` (a reviewed check record's snapshot and
    revisions), against exactly those, so a tree that moved since the review
    is refused as stale; without, against the live snapshot with the guards
    ``--guards auto`` derives, minus the staged-shadow check. A private file
    means a second caller sealing the same key cannot change the bytes this
    caller submits, and a refused attempt cannot replace the retry file of a
    key that already committed (``_settle_attempt``). A used key with another
    payload, channel or session is sealed afresh and refused by the gateway
    as ``IDEMPOTENCY_CONFLICT``, never answered with the old request. Sealing
    here adds no authority: on the operator channel the approval subject is
    the operator's assertion, which this tool computes as well as an agent can.
    """
    from learning_os.store.evidence import load_idempotency_entries
    from learning_os.store.session_ledger import save_sealed_request, sealed_attempt_path

    committed = load_idempotency_entries(root).get(key)
    if committed is not None:
        kept = _committed_request(root, key, committed)
        if kept is not None and _same_authored_intent(
                kept[1], capability=capability, channel=channel,
                session_id=session_id, payload=payload):
            return kept[0], False
        if kept is None and review is None:
            restored = _from_study_receipt(
                root, key, committed, capability=capability, payload=payload, channel=channel,
                session_id=session_id, approval_kind=approval_kind)
            if restored is not None:
                attempt = sealed_attempt_path(root, key, committed["request_id"])
                save_sealed_request(root, attempt, json.dumps(restored, ensure_ascii=False))
                return attempt, True
    request_id = request_id or _fresh_request_id(key)
    common = dict(capability=capability, payload=payload, key=key,
                  request_id=request_id, channel=channel,
                  approval_kind=approval_kind, snapshot=None)
    if guards is not None:
        snapshot, revisions = guards
    else:
        snapshot, revisions = _derive_registered_guards(
            root, check_out=None, preflight=False, ingress=ingress, **common)
    envelope = {
        "schema_version": GATEWAY_SCHEMA_VERSION,
        "request_id": request_id,
        "idempotency_key": key,
        "capability": capability,
        "channel": channel,
        **({"session_id": session_id} if session_id is not None else {}),
        "expected_snapshot": snapshot,
        "expected_revisions": revisions,
        "payload": payload,
    }
    if review is not None:
        envelope["review"] = review
    envelope["approval"] = {"kind": approval_kind,
                            "subject_sha256": intent_sha256(envelope)}
    attempt = sealed_attempt_path(root, key, request_id)
    save_sealed_request(root, attempt, json.dumps(envelope, indent=2, sort_keys=True,
                                            ensure_ascii=False) + "\n")
    return attempt, True


def _submit(root: Path, args: argparse.Namespace, payload: dict,
            session_id: str | None, *, guards_record: dict | None = None,
            ingress: str = INGRESS_CLI) -> int:
    """Seal in process and hand the envelope to the gateway (agent-cost D1).

    The gateway reads the exact file this call sealed: a new attempt of its
    own, which becomes the key's retry file only if it is what committed, or
    the kept envelope of a key that already committed this payload, so a
    retry replays. The commit validates the real tree once; the
    staged-shadow check ``--guards auto`` runs is skipped, because it would
    only run the same rules again. With ``--guards-from`` the reviewed
    journey is two calls: ``--guards auto --check-out REC`` for the review,
    then this, which seals with the record's guards and submits.
    """
    from learning_os.adapters.capability import cmd_capability
    from learning_os.app import commit as _commit
    from learning_os.domain.failures import TransactionFailure, WriteRefused

    try:
        if guards_record is not None:
            guards = _guards_from_record(
                guards_record, args.capability, payload, root=root)
        elif args.guards_from:
            guards = _record_guards(
                args.guards_from, args.capability, payload, root=root)
        else:
            if requires_reviewed_seal(args.capability, payload):
                raise ValueError(
                    f"{args.capability!r} requires --guards-from REC with --submit"
                )
            guards = None
        review = None
        if guards is not None:
            review_record = guards_record
            if review_record is None and args.guards_from:
                review_record = _normalize_check_record(json.loads(
                    Path(args.guards_from).read_text(encoding="utf-8")))
            if review_record is not None:
                review = review_record.get("review")
        sealed, fresh = _seal_with_key(
            root, capability=args.capability, payload=payload, key=args.key,
            channel=args.channel, approval_kind=args.approval_kind,
            session_id=session_id, request_id=args.request_id, guards=guards,
            review=review, ingress=ingress)
    except (OSError, ValueError, WriteRefused, TransactionFailure) as exc:
        print(f"seal_envelope: {exc}", file=sys.stderr)
        return 2
    _commit.LAST_VALIDATION.set(None)
    old_stdin = sys.stdin
    try:
        sys.stdin = io.StringIO(sealed.read_text(encoding="utf-8"))
        code = cmd_capability(argparse.Namespace(
            root=str(root), name=args.capability,
            payload_file="-",
            replay_only=False), ingress=ingress)
    finally:
        sys.stdin = old_stdin
    if fresh:
        _settle_attempt(root, args.key, sealed)
    if code == 0:
        print(_validation_line(_commit.LAST_VALIDATION.get()), file=sys.stderr)
    return code


def _validation_line(proved: dict | None) -> str:
    """One line saying what the commit's own validation proved (PLAN D4)."""
    if proved is None:
        return ("seal_envelope: validation: none ran in this call (an exact "
                "replay commits nothing new); run tools/validate.py --compact "
                "if the current state needs checking")
    counts = f"{proved['errors']} error(s), {proved['warnings']} warning(s)"
    new = proved["new_warning_signatures"]
    if new is None:
        return (f"seal_envelope: validation: {counts}; the warning baseline is "
                "unreadable — run tools/warning_baseline.py --check")
    if new:
        return (f"seal_envelope: validation: {counts}; NEW warning signature(s): "
                + "; ".join(new))
    return (f"seal_envelope: validation: {counts}, no new warning signature — "
            "this commit's own validation; no separate validate.py or "
            "warning_baseline.py run is needed")


def build_parser() -> argparse.ArgumentParser:
    """The seal's CLI surface.

    Factored out of ``main`` so the A11 surface snapshot can introspect the
    same parser that defines the flags, instead of a second copy that drifts.
    """
    return build_seal_parser(__doc__)


def _dispatch_via_socket(
    gate_sock: str,
    raw_argv: list[str],
    args: argparse.Namespace,
) -> int:
    """Route a seal_envelope call through LOS_GATE_SOCK while performing local scratch I/O."""
    guards_from_raw: str | None = None
    if args.guards_from:
        try:
            guards_from_raw = Path(args.guards_from).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            hint = (
                " ($LOS_SCRATCH_DIR resets across non-persistent launches; re-run "
                "--check-out / --check to inspect a fresh record before --guards-from)"
                if isinstance(exc, FileNotFoundError)
                else ""
            )
            print(f"seal_envelope: cannot read --guards-from {args.guards_from}: {exc}{hint}",
                  file=sys.stderr)
            return 2
    payload_at_raw: str | None = None
    if isinstance(args.payload, str) and args.payload.startswith("@"):
        try:
            payload_at_raw = Path(args.payload[1:]).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            print(f"seal_envelope: cannot read --payload {args.payload}: {exc}",
                  file=sys.stderr)
            return 2
    try:
        resp = send_broker_request(
            gate_sock,
            {
                "tool": "seal_envelope",
                "argv": raw_argv,
                "cwd": os.getcwd(),
                "guards_from_text": guards_from_raw,
                "payload_at_text": payload_at_raw,
            },
        )
    except (OSError, ValueError) as exc:
        print(f"seal_envelope: study broker unavailable ({exc}); failing closed",
              file=sys.stderr)
        return 2
    err = resp.get("stderr")
    if isinstance(err, str) and err:
        sys.stderr.write(err)
    check_out_raw = resp.get("check_out_text")
    if args.check_out and isinstance(check_out_raw, str):
        try:
            write_local_output_file(args.check_out, check_out_raw, mkdir_parents=True, exclusive=True)
        except OSError as exc:
            print(f"seal_envelope: cannot write --check-out {args.check_out}: {exc}",
                  file=sys.stderr)
            return 2
    code_val = resp.get("exit_code")
    exit_code = int(code_val) if isinstance(code_val, int) else 2
    out = resp.get("stdout")
    if args.out and exit_code == 0 and isinstance(out, str):
        try:
            write_local_output_file(args.out, out, mkdir_parents=True, exclusive=True)
        except OSError as exc:
            print(f"seal_envelope: cannot write --out {args.out}: {exc}",
                  file=sys.stderr)
            return 2
    elif isinstance(out, str) and out:
        sys.stdout.write(out)
    return exit_code


def main(argv: list[str] | None = None, *, ingress: str = INGRESS_CLI) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(argv)

    # S13 candidate J13-J14c: flag-combination usage errors, first.
    if args.check_out and args.guards_from:
        print("seal_envelope: --check-out cannot be combined with --guards-from",
              file=sys.stderr)
        return 2
    if args.guards_from and args.revision:
        print("seal_envelope: --guards-from cannot be combined with explicit "
              "--revision guards", file=sys.stderr)
        return 2
    if args.guards_from and args.snapshot:
        print("seal_envelope: --guards-from cannot be combined with explicit "
              "--snapshot", file=sys.stderr)
        return 2
    if args.check_out and args.guards != "auto":
        print("seal_envelope: --check-out requires --guards auto", file=sys.stderr)
        return 2
    if args.submit:
        # A one-call write takes its guards from derivation or from one
        # reviewed check record (--guards-from) and keeps its envelope as
        # retry state, so an explicit guard or output would be a second,
        # conflicting source for the same fact.
        clashing = [flag for flag, value in (
            ("--revision", args.revision), ("--snapshot", args.snapshot),
            ("--check-out", args.check_out), ("--out", args.out)) if value]
        if clashing:
            print(f"seal_envelope: --submit derives its own guards and keeps "
                  f"its own envelope; drop {', '.join(clashing)}", file=sys.stderr)
            return 2
        if not args.guards_from and args.capability in REVIEW_REQUIRED_CAPABILITIES:
            print(
                f"seal_envelope: {args.capability!r} replaces or revises existing "
                "records and refuses one-call --submit without --guards-from; run "
                "--guards auto --check-out REC (or los ... --check --report-out REC), "
                "inspect REC, then submit with --guards-from REC --submit",
                file=sys.stderr,
            )
            return 2

    if args.channel not in GATEWAY_CHANNELS:
        print(f"seal_envelope: unknown channel {args.channel!r}", file=sys.stderr)
        return 2
    sealed_session = args.session_id.strip() if args.session_id else None
    if args.session_id is not None and not sealed_session:
        print("seal_envelope: --session-id must name a session, not blank text",
              file=sys.stderr)
        return 2
    if sealed_session is not None and len(sealed_session) > 128:
        print("seal_envelope: --session-id is longer than 128 characters",
              file=sys.stderr)
        return 2
    if args.approval_kind not in APPROVAL_KINDS:
        print(f"seal_envelope: unknown approval kind {args.approval_kind!r}",
              file=sys.stderr)
        return 2
    try:
        revisions = dict(_parse_revision(spec) for spec in args.revision)
    except ValueError as exc:
        print(f"seal_envelope: {exc}", file=sys.stderr)
        return 2

    # The reviewed record carries the identity the submit applies (issue
    # #86): with --guards-from, derive capability, payload and key from it,
    # and refuse an explicit flag that contradicts what was reviewed.
    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parent.parent
    for flag, raw in (("--out", args.out), ("--check-out", args.check_out)):
        if raw:
            problem = _scratch_path_problem(root, raw, flag)
            if problem:
                print(problem, file=sys.stderr)
                return 2

    gate_sock = os.environ.get(GATE_SOCK_ENV)
    if gate_sock and ingress == INGRESS_CLI:
        return _dispatch_via_socket(gate_sock, raw_argv, args)

    # The record supplies a missing capability below. The broker checks it
    # before launching this worker, and the sealer checks it before any work.
    candidate = KEEPER_CAPABILITY if args.guards_from and args.capability is None else args.capability
    refusal = ingress_refusal(ingress, args.channel, candidate, args.approval_kind)
    if refusal:
        print(f"seal_envelope: {refusal}", file=sys.stderr)
        return 2

    record = None
    derived_payload = False
    explicit_payload_given = args.payload is not None
    if args.guards_from:
        try:
            guards_raw = (
                sys.stdin.read()
                if args.guards_from == "-"
                and os.environ.get(SEAL_GUARDS_STDIN_ENV) == "1"
                else Path(args.guards_from).read_text(encoding="utf-8")
            )
            record = _normalize_check_record(json.loads(guards_raw))
        except (OSError, ValueError) as exc:
            print(f"seal_envelope: {exc}", file=sys.stderr)
            return 2
        if not isinstance(record, dict) or record.get("schema") != 1:
            print("seal_envelope: --guards-from record schema must be 1",
                  file=sys.stderr)
            return 2
        if (args.capability is not None
                and args.capability != record.get("capability")):
            print(f"seal_envelope: --capability {args.capability!r} differs "
                  f"from the reviewed record's capability "
                  f"{record.get('capability')!r}", file=sys.stderr)
            return 2
        if (args.key is not None and record.get("idempotency_key") is not None
                and args.key != record["idempotency_key"]):
            print(f"seal_envelope: --key {args.key!r} differs from the "
                  f"reviewed record's idempotency key "
                  f"{record['idempotency_key']!r}", file=sys.stderr)
            return 2
        if args.capability is None:
            if record.get("capability") is None:
                print("seal_envelope: the reviewed record names no capability; "
                      "pass --capability", file=sys.stderr)
                return 2
            args.capability = record["capability"]
        if args.payload is None:
            if record.get("payload") is None:
                print("seal_envelope: the reviewed record carries no payload; "
                      "pass --payload", file=sys.stderr)
                return 2
            args.payload = json.dumps(record["payload"], ensure_ascii=False)
            derived_payload = True
        if args.key is None:
            if record.get("idempotency_key") is None:
                print("seal_envelope: the reviewed record predates the "
                      "idempotency key; pass --key", file=sys.stderr)
                return 2
            args.key = record["idempotency_key"]
    else:
        missing = [flag for flag, value in (
            ("--capability", args.capability), ("--payload", args.payload),
            ("--key", args.key)) if value is None]
        if missing:
            print(f"seal_envelope: {' and '.join(missing)} required (a "
                  "--guards-from record can supply all three)", file=sys.stderr)
            return 2
    if ingress == INGRESS_KEEPER and args.capability != KEEPER_CAPABILITY:
        print(f"seal_envelope: the Atlas Keeper may write only {KEEPER_CAPABILITY}", file=sys.stderr)
        return 2
    explicit_payload = args.payload if (args.guards_from and explicit_payload_given) else None

    try:
        payload = _load_payload(args.payload)
    except (ValueError, OSError) as exc:
        print(f"seal_envelope: {exc}", file=sys.stderr)
        return 2

    try:
        payload = _bind_file_digests(root, args.capability, payload,
                                     force=derived_payload)
    except ValueError as exc:
        print(f"seal_envelope: {exc}", file=sys.stderr)
        return 2

    if (args.submit and not args.guards_from
            and args.capability not in REVIEW_REQUIRED_CAPABILITIES
            and requires_reviewed_seal(args.capability, payload)):
        # The same rule as above, for any write that replaces only in one mode
        # (declared in REVIEWED_SEALING_MODES).
        print(
            f"seal_envelope: {args.capability!r} with this payload replaces an "
            "existing record and refuses one-call --submit without --guards-from; "
            "run --guards auto --check-out REC, inspect REC, then submit with "
            "--guards-from REC --submit",
            file=sys.stderr,
        )
        return 2

    if explicit_payload is not None:
        # Binding may add digest fields, so the restated payload is compared
        # after binding: anything still different is not what was reviewed.
        if (json.dumps({k: v for k, v in payload.items() if k != "check"},
                       sort_keys=True)
                != json.dumps(record.get("payload"), sort_keys=True)):
            print("seal_envelope: --payload differs from the reviewed "
                  "record's payload", file=sys.stderr)
            return 2

    if args.submit:
        return _submit(root, args, payload, sealed_session, guards_record=record, ingress=ingress)

    request_id = args.request_id or _fresh_request_id(args.key)
    if args.guards_from:
        try:
            snapshot, revisions = _guards_from_record(
                record, args.capability, payload, root=root)
        except (ValueError, OSError) as exc:
            print(f"seal_envelope: {exc}", file=sys.stderr)
            return 2
    elif args.guards == "auto":
        from learning_os.store.contracts.capability_catalog import CLOSED_OPERATIONS

        if args.capability in CLOSED_OPERATIONS:
            print(
                f"seal_envelope: capability {args.capability} is closed; "
                f"use {CLOSED_OPERATIONS[args.capability]} instead",
                file=sys.stderr,
            )
            return 2
        if not ensure_registered(args.capability):
            message = ("--check-out requires a registered operation"
                       if args.check_out else
                       f"{args.capability} is not a registered operation")
            print(f"seal_envelope: {message}", file=sys.stderr)
            return 2
        try:
            snapshot, derived = _derive_registered_guards(
                root, capability=args.capability, payload=payload,
                key=args.key, request_id=request_id, channel=args.channel,
                approval_kind=args.approval_kind, snapshot=args.snapshot,
                check_out=args.check_out, ingress=ingress)
        except (ValueError, OSError) as exc:
            print(f"seal_envelope: {exc}", file=sys.stderr)
            return 2
        if ingress == INGRESS_STUDY_CHAT and args.check_out and args.out:
            try:
                checked = json.loads(Path(args.check_out).read_text(encoding="utf-8"))
                guards = _guards_from_record(checked, args.capability, payload, root=root)
                if (guards != (snapshot, derived) or checked.get("idempotency_key") != args.key
                        or revisions or requires_reviewed_seal(args.capability, payload)):
                    raise ValueError("the checked study guards changed")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(f"seal_envelope: {exc}", file=sys.stderr)
                return 2
        revisions = {**derived, **revisions}
        print("seal_envelope: guards auto: "
              + ", ".join(f"{artifact}={revisions[artifact]}"
                          for artifact in sorted(revisions)),
              file=sys.stderr)
    else:
        snapshot = args.snapshot or f"sha256:{canonical_fingerprint(root)}"
    envelope = {
        "schema_version": GATEWAY_SCHEMA_VERSION,
        "request_id": request_id,
        "idempotency_key": args.key,
        "capability": args.capability,
        "channel": args.channel,
        **({"session_id": sealed_session} if sealed_session is not None else {}),
        "expected_snapshot": snapshot,
        "expected_revisions": revisions,
        "payload": payload,
    }
    if args.guards_from and isinstance(record.get("review"), dict):
        envelope["review"] = record["review"]
    envelope["approval"] = {
        "kind": args.approval_kind,
        "subject_sha256": intent_sha256(envelope),
    }
    text = json.dumps(envelope, indent=2, sort_keys=True, ensure_ascii=False)
    if args.out:
        try:
            target = guard_tool_output_path(args.out, repo_root=root)
            atomic_write_text_exclusive(target, text + "\n", error_factory=OSError)
        except ValueError as exc:
            print(f"seal_envelope: {exc}", file=sys.stderr)
            return 2
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
