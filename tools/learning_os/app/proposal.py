"""Transaction proposals and handler results (PLAN D4)."""

from __future__ import annotations

import copy
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Literal, Protocol, TypedDict

from learning_os.domain.ai_types import ApplyDeliveryResult
from learning_os.domain.failures import Refusal, WriteRefused
from learning_os.domain.personal import Change
from learning_os.domain.snapshot import Repo
from learning_os.domain.transaction import PublishHook
from learning_os.domain.validation import Issue
from learning_os.store.contracts.gateway import GatewayRequestContext

type ValidationHook = Callable[[], Sequence[object]]
type ExtraValidationHook = Callable[[Repo, list[Issue]], Sequence[object]]
type RollbackHook = Callable[[], None]
type TouchedHook = Callable[[Iterable[Path]], None]
type TransactionWritesHook = Callable[[str], Mapping[Path, str | bytes]]


class CommitFamily(Enum):
    """The three transaction families the commit boundary actually has.

    Selected by the owning capability, never by the caller: the AI
    delivery family applies reviewed AI deliveries, the goal family
    records goal decisions, and everything else is ordinary. The engine
    refuses a gateway request whose capability does not match the
    transaction it carries, so a family cannot be substituted at commit
    time. Mandatory engine phases live in ``TransactionService`` and no
    family can bypass them.
    """

    ORDINARY = "ordinary"
    GOAL = "goal"
    AI = "ai"


def commit_family(capability: str) -> CommitFamily:
    if capability == "ai-action.delivery.apply":
        return CommitFamily.AI
    if capability == "goal.decision.record":
        return CommitFamily.GOAL
    return CommitFamily.ORDINARY


class CommitConfirmation(TypedDict, total=False):
    """Receipt facts or an empty mapping when there is no receipt."""

    transaction_id: str
    receipt_path: str
    artifact_revisions: dict[str, int]
    snapshot_after: str
    replayed: bool
    private_only: bool
    delivery_receipt: ApplyDeliveryResult


@dataclass(frozen=True)
class CommitOutcome:
    """The exit status, issues, and receipt or refusal facts of a commit."""

    code: int
    issues: Sequence[object]
    confirmation: CommitConfirmation
    refusal: Refusal | None = None


class CommitIssues(list[object]):
    """Human-readable validation issues plus structured refusal facts."""
    def __init__(self, issues: Iterable[object] = (), *,
                 details: Mapping[str, object] | None = None) -> None:
        super().__init__(issues)
        self.details = dict(details or {})


class DeliveryReceiptReader(Protocol):
    def apply_delivery_receipt(
        self, confirmation: CommitConfirmation, touched_base: tuple[Path, ...],
    ) -> ApplyDeliveryResult: ...


@dataclass(frozen=True)
class DeliveryCompletion:
    service: DeliveryReceiptReader
    touched_base: tuple[Path, ...]


@dataclass(frozen=True)
class InboxCompletion:
    inbox: Path
    target: Path


@dataclass(frozen=True)
class FreshStart:
    """He starts this lecture's replaced plan anew: what he did with the old one no longer counts."""

    unit_id: str


@dataclass(frozen=True)
class TransactionProposal:
    """Every input of one ``TransactionService.commit`` call (SPEC §11.1)."""

    capability: str
    writes: Mapping[Path, str | bytes]
    artifact_ids: Collection[str]
    deletes: tuple[Path, ...] | None = ()
    expected_revisions: Mapping[str, int] = field(default_factory=dict)
    metadata: Mapping[str, object] | None = None
    write_authorities: Mapping[Path, str] | None = None
    transaction_writes: TransactionWritesHook | None = None
    validate_extra: ExtraValidationHook | None = None
    # STANDARD selects the application hook. None omits the engine keyword;
    # an explicit callback supplies the handler's own hook.
    validate_state: ValidationHook | None | Literal["STANDARD"] = "STANDARD"
    publish: PublishHook | None | Literal["STANDARD"] = "STANDARD"
    rollback_publish: RollbackHook | None | Literal["STANDARD"] = "STANDARD"
    touched: TouchedHook | None | Literal["STANDARD"] = "STANDARD"
    clock: Callable[[], datetime] | None = None
    expected_snapshot: str | None = None        # None omits the engine kwarg (standard shapes); AI carries its explicit token
    completion: DeliveryCompletion | InboxCompletion | FreshStart | None = None
    # Facts about him that belong with these writes. They go into his diary once the staged
    # content is valid and before it is decided, so that no interruption can lose them.
    about_him: tuple[Change, ...] = ()
    refusal: tuple[Sequence[object], WriteRefused] | None = None
    translate: Callable[[BaseException], BaseException | None] | None = None
    # The call site's own except-chain around commit; the pipeline raises the
    # translation `from` the original, or re-raises the original when None.
    older_error: Callable[[Issue], WriteRefused] | None = None
    # When the staged content does not validate, the commit looks at the library
    # without it. Was that broken already, this words the refusal for its first error.

    @property
    def family(self) -> CommitFamily:
        """The commit family the owning capability selects for this proposal."""
        return commit_family(self.capability)


@dataclass(frozen=True)
class GatewayDispatch:
    """An already reviewed, guard-bound envelope for the shared pipeline."""
    envelope: dict[str, object]


type ConfirmationMode = Literal["merge", "prepend", "omit", "delivery"]


def delivery_output(receipt: Mapping[str, object]) -> dict[str, object]:
    """The AI-delivery success JSON from a delivery receipt.

    Shared by the committed path (pipeline ``_success_payload``) and the
    replayed path (the AI handler, which commits nothing): both report the
    same receipt facts, so the field mapping lives exactly once, here at
    the proposal boundary that defines the receipt's consumers.
    """
    return {
        "ok": True,
        "transaction_id": receipt["transaction_id"],
        "receipt_path": receipt["receipt_path"],
        "snapshot_after": receipt["snapshot_after"],
        "artifact_revisions": receipt["revision_updates"],
        "replayed": receipt.get("replayed", False),
        "receipt": receipt,
    }


class ResponsePayload(dict[str, object]):
    """Prepared check data and a declarative success projection.

    Kept a ``dict`` subclass (R6): human renderers, the replayed-batch recovery
    and the JSON envelope read a result payload as a mapping, while only
    ``_check_payload`` and ``_success_payload`` read the explicit copies. The
    constructor owns both copies, so a caller that mutates an input afterwards
    changes neither projection nor the inherited mapping.
    """

    def __init__(self, prepared: dict[str, object], success: dict[str, object] | None = None,
                 *, confirmation: ConfirmationMode = "merge") -> None:
        if confirmation not in ("merge", "prepend", "omit", "delivery"):
            raise ValueError(f"unknown confirmation projection: {confirmation}")
        self.prepared = copy.deepcopy(prepared)
        self.success = copy.deepcopy(self.prepared if success is None else success)
        super().__init__(self.prepared)
        self.confirmation = confirmation


@dataclass(frozen=True)
class Presentation:
    view: dict[str, object] | None = None
    notices: tuple[str, ...] = ()


@dataclass(frozen=True)
class Result:
    """What a registered handler returns (SPEC §11.1)."""

    payload: dict[str, object] | GatewayDispatch
    proposal: TransactionProposal | None = None
    diagnostic_failed: bool = False                # exit 1, a result rather than a refusal
    human_view: dict[str, object] | Presentation | None = None  # SPEC (bu) 1: render-only data for the human renderer; --json ignores it
    gesture: GatewayRequestContext | None = None  # SPEC (br) R7: a terminal direct-user-gesture write; the pipeline commits inside this context
    text_view: dict[str, object] | None = None  # Render-only view for Operation.text (--text / LOS_REPLY=text); --json ignores it
    # A command whose whole effect lives in the private study folder beside Core:
    # its journal is the record, so it returns no canonical transaction proposal.
    # Still requires the GatewayEnvelopeV2 context; direct CLI writes stay refused.
    private_writes: bool = False
