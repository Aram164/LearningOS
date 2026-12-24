"""GatewayEnvelopeV2 intent hashing and request-local transaction context."""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

GATEWAY_SCHEMA_VERSION = 2
INGRESS_CLI = "cli"
INGRESS_UI = "ui-ingress"
INGRESS_KEEPER = "keeper-broker"
INGRESS_STUDY_CHAT = "study-chat"
INGRESS_RESEARCH_BROKER = "research-broker"
KEEPER_CAPABILITY = "concept.relations.change"
KEEPER_CHANNEL = "system-task"
STUDY_CHANNEL = "codex"
STUDY_CAPABILITIES = frozenset({"study.save", "study.take-back"})
GATEWAY_CHANNELS = frozenset({"ui", "codex", "operator", "system-task"})
APPROVAL_KINDS = frozenset({
    "direct-user-gesture",
    "approved-delivery",
    "operator-approval",
})

# Capabilities whose write target is named by the handler, not by the caller.
# A caller cannot guard `capture:work/inbox/20260829-…md` because the filename
# does not exist until the handler picks it, so these two guard the *request*
# instead. Both sides have to derive the identical string: Core when it opens
# the transaction, and every interface when it builds the envelope. The literal
# lived in three places and drifted; this mapping is now the only one.
REQUEST_SCOPED_ARTIFACT_PREFIXES: Mapping[str, str] = {
    "capture.create": "capture-request",
    "garden.seed.create": "garden-request",
    "study.save": "study-request",
    "study.take-back": "study-request",
}

def request_artifact_id(capability: str, idempotency_key: str) -> str:
    """Return the one request-scoped artifact id for a dynamically-named write."""
    try:
        prefix = REQUEST_SCOPED_ARTIFACT_PREFIXES[str(capability)]
    except KeyError as exc:
        raise ValueError(
            f"{capability} does not use request-scoped artifacts"
        ) from exc
    key = str(idempotency_key).strip()
    if not key:
        raise ValueError(
            f"{capability} requires a non-empty idempotency key to guard its request"
        )
    return f"{prefix}:{key}"


def intent_subject(envelope: Mapping) -> dict:
    """Return the exact approval subject; request identities are not intent.

    The sealed `session_id` is intent, not identity: it routes the
    transaction's rows into a session ledger, so tampering with it (or
    adding or removing it) must invalidate the approval. It is covered
    only when present, so envelopes sealed before it existed hash
    exactly as they always did.
    """
    subject = {
        "schema_version": envelope.get("schema_version"),
        "capability": envelope.get("capability"),
        "channel": envelope.get("channel"),
        "expected_snapshot": envelope.get("expected_snapshot"),
        "expected_revisions": envelope.get("expected_revisions"),
        "payload": envelope.get("payload"),
    }
    if envelope.get("session_id") is not None:
        subject["session_id"] = envelope.get("session_id")
    return subject


def review_record_sha256(*, capability: str, payload: object,
                         expected_snapshot: object,
                         expected_revisions: object,
                         observed_material: object = None) -> str:
    """The verifiable binding of one reviewed check record.

    A digest over the record's checked payload, snapshot and revisions —
    plus the observed-material fragment where the review binds material
    identity — so a gateway can recompute it from the applying envelope
    (and, for material, the current tree) and refuse an apply that does
    not carry the review it claims. Core separately verifies that it
    registered this digest after a successful preflight.
    """
    subject: dict[str, object] = {
        "schema": 1,
        "capability": capability,
        "payload": payload,
        "expected_snapshot": expected_snapshot,
        "expected_revisions": expected_revisions,
    }
    if observed_material is not None:
        subject["observed_material"] = observed_material
    encoded = json.dumps(
        subject, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def intent_sha256(envelope: Mapping) -> str:
    encoded = json.dumps(
        intent_subject(envelope),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class GatewayRequestContext:
    request_id: str
    idempotency_key: str
    capability: str
    channel: str
    intent_sha256: str
    approval_kind: str
    approval_subject_sha256: str
    # The approved projection identity. Real GatewayEnvelopeV2 requests always
    # provide it; ``None`` remains available for focused service tests and
    # historical callers that construct the context directly.
    expected_snapshot: str | None = None
    # The sealed session identity, when the envelope carries one. Optional
    # and additive: ``None`` preserves the environment-then-channel
    # resolution every existing caller relies on.
    session_id: str | None = None
    # The process entry point that admitted this request (2B, CL-29/30): set
    # by the gateway from the entry point, never read from the envelope.
    ingress: str | None = None


_CURRENT_REQUEST: contextvars.ContextVar[GatewayRequestContext | None] = (
    contextvars.ContextVar("learningos_gateway_request", default=None)
)
_VERIFIED_SNAPSHOT: contextvars.ContextVar[tuple[str, str | None] | None] = (
    contextvars.ContextVar("learningos_verified_gateway_snapshot", default=None)
)


@dataclass(frozen=True)
class ResearchBrokerContext:
    """Broker-stamped ingress identity for confined ``--profile research`` runs."""

    ingress: str
    broker_profile: str
    channel: str
    session_id: str


_CURRENT_RESEARCH_BROKER: contextvars.ContextVar[ResearchBrokerContext | None] = (
    contextvars.ContextVar("learningos_research_broker", default=None)
)


def current_research_broker() -> ResearchBrokerContext | None:
    return _CURRENT_RESEARCH_BROKER.get()


@contextlib.contextmanager
def research_broker_context(
    *,
    session_id: str,
    broker_profile: str = "research",
    channel: str = KEEPER_CHANNEL,
) -> Iterator[None]:
    """Attach confined broker identity inside ``research_ingress`` after FIFO verification."""
    ctx = ResearchBrokerContext(
        ingress=INGRESS_RESEARCH_BROKER,
        broker_profile=broker_profile,
        channel=channel,
        session_id=session_id,
    )
    token = _CURRENT_RESEARCH_BROKER.set(ctx)
    try:
        yield
    finally:
        _CURRENT_RESEARCH_BROKER.reset(token)


def current_gateway_request() -> GatewayRequestContext | None:
    return _CURRENT_REQUEST.get()


def gateway_snapshot_is_verified(root: Path, snapshot: str) -> bool:
    """Whether ``snapshot`` was observed while the gateway holds ``root``'s lock."""
    return _VERIFIED_SNAPSHOT.get() == (str(root.resolve()), snapshot)


@contextlib.contextmanager
def verified_gateway_snapshot(root: Path, snapshot: str | None) -> Iterator[None]:
    """Mark one locked V2 dispatch as already compared with canonical state."""
    token = _VERIFIED_SNAPSHOT.set((str(root.resolve()), snapshot))
    try:
        yield
    finally:
        _VERIFIED_SNAPSHOT.reset(token)


@contextlib.contextmanager
def gateway_request_context(context: GatewayRequestContext) -> Iterator[None]:
    token = _CURRENT_REQUEST.set(context)
    try:
        yield
    finally:
        _CURRENT_REQUEST.reset(token)
