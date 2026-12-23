"""The operation registry (PLAN D4)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, TypeVar

from learning_os.app.context import OpContext
from learning_os.app.proposal import Result


class OperationEffects(StrEnum):
    READ = "read"
    DERIVED_WRITE = "derived-write"
    CANONICAL_WRITE = "canonical-write"
    OPERATIONAL_WRITE = "operational-write"
    PRIVATE_MEMORY_WRITE = "private-memory-write"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Operation:
    name: str
    kind: str                          # query | command | porcelain | tool
    handler: Callable[[OpContext, dict[str, object]], Result]
    # Renders the human default output; None = JSON default. One argument
    # (payload), or two (payload, human_view) when the Result sets one (SPEC (bu) 1).
    human: Callable[[dict], str] | Callable[[dict, dict], str] | None = None
    # Renders a short readable reply (--text or LOS_REPLY=text); receives Result.text_view.
    text: Callable[[dict[str, object]], str] | None = None
    render_check: Callable[[dict, dict], dict] | None = None  # (check record, prepared Result.payload)
    # Execution traits (D05): conservative defaults; a query kind alone does
    # not prove purity. Traits describe execution, never write authority.
    parallel_safe: bool = False
    memo_profile: str = "none"
    read_session_profile: str = "none"
    # Invocation kind controls dispatch/locking, not effects. A new operation
    # is a write barrier until its owner explicitly declares a read.
    effects: OperationEffects = OperationEffects.UNKNOWN
    # Optional override when an operation's lock requirement differs from its
    # invocation kind (e.g. a derived-write tool that still loads repo state, or
    # `session.end`, which takes its own lock around local phases only so
    # network `git push` never holds the operator lock).
    lock: Literal["shared", "exclusive", "none"] | None = None

    def __post_init__(self) -> None:
        if self.lock not in (None, "shared", "exclusive", "none"):
            raise ValueError(f"invalid operation lock mode: {self.lock!r}")


REGISTRY: dict[str, Operation] = {}
_Handler = TypeVar("_Handler", bound=Callable[[OpContext, dict[str, object]], Result])


def register(
    name: str,
    *,
    kind: str,
    human: Callable[[dict], str] | Callable[[dict, dict], str] | None = None,
    text: Callable[[dict[str, object]], str] | None = None,
    render_check: Callable[[dict, dict], dict] | None = None,
    parallel_safe: bool = False,
    memo_profile: str = "none",
    read_session_profile: str = "none",
    effects: OperationEffects = OperationEffects.UNKNOWN,
    lock: Literal["shared", "exclusive", "none"] | None = None,
) -> Callable[[_Handler], _Handler]:
    """Register ``fn`` under ``name``; returns ``fn`` unchanged (stackable)."""

    def decorator(fn: _Handler) -> _Handler:
        if name in REGISTRY:
            raise ValueError(f"operation {name!r} is already registered")
        REGISTRY[name] = Operation(
            name=name, kind=kind, handler=fn,
            human=human, text=text, render_check=render_check,
            parallel_safe=parallel_safe, memo_profile=memo_profile,
            read_session_profile=read_session_profile,
            effects=OperationEffects(effects),
            lock=lock,
        )
        return fn

    return decorator
