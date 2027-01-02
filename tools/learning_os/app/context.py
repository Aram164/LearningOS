"""The operation context for the pipeline (PLAN D4)."""

from __future__ import annotations

import contextvars
import json
from dataclasses import dataclass
from pathlib import Path

from learning_os.domain.failures import Refusal, StaleSnapshot, WriteRefused
from learning_os.domain.snapshot import Repo
from learning_os.store.contracts.gateway import (
    GatewayRequestContext,
    current_gateway_request,
    gateway_snapshot_is_verified,
)
from learning_os.store.fingerprint import canonical_fingerprint
from learning_os.store.loader import load_repo
from learning_os.store.personal import joined

#: The typed refusal a failed handler step recorded for the gateway.
#:
#: Handlers answer with an int exit code plus printed prose, so a typed
#: refusal caught inside a handler (a revision conflict in
#: ``_write_transaction``, a stale delivery in the AI-action handler)
#: would lose its type at that boundary. The catching step records the
#: ``(code, retryable)`` pair here instead, and the gateway dispatch
#: takes it after a non-zero return. Never reconstructed from prose or
#: from the exit code: exit 3 alone is ambiguous (a snapshot guard, a
#: revision conflict, and a stale reviewed digest all use it).  This lives
#: with the request context so the success path does not import the full
#: outcome table; ``app.outcomes`` re-exports the same contextvar helpers.
_GATEWAY_REFUSAL: contextvars.ContextVar[Refusal | None] = (
    contextvars.ContextVar("learningos_gateway_refusal", default=None)
)


def record_gateway_refusal(code: str, retryable: bool) -> None:
    """Carry one typed refusal across the handler's int-exit boundary."""
    _GATEWAY_REFUSAL.set(Refusal(code, retryable))


def take_gateway_refusal() -> Refusal | None:
    """Read and clear the recorded refusal, if any."""
    refusal = _GATEWAY_REFUSAL.get()
    _GATEWAY_REFUSAL.set(None)
    return refusal


@dataclass
class OpContext:
    root: Path
    operation: str
    channel: str                       # "cli" | "ui" | "operator" | "codex" | "system-task"
    invocation: str                    # "query" | "command" | "check" | "replay" | "porcelain"
    gateway: GatewayRequestContext | None
    effects: str | None = None

    def repo(self) -> Repo:
        """What this operation works on: the library as he sees it, but never where it is rewritten.

        A command that writes the plan or its overview sees the files alone, so his part cannot
        get back into them (ADR-038). Where it must not lose his work it asks ``joined()``.
        """
        if self.effects in (None, "private-memory-write"):
            return self.joined()
        if self.effects in ("read", "derived-write"):
            return self.joined(whole=False)
        return self.plan()

    def joined(self, *, whole: bool = True) -> Repo:
        """The library with his part laid over it, read once per request.

        A reader gets what its session may see of him; what changes him needs the ``whole``.
        """
        if whole:
            if not hasattr(self, "_whole"):
                self._whole = joined(self.plan(), whole=True)
            return self._whole
        if not hasattr(self, "_scoped"):
            self._scoped = joined(self.plan(), whole=False)
        return self._scoped

    def plan(self) -> Repo:
        """The loaded repository as its files say it, loaded once and cached on the context."""
        from learning_os.app.read_session import current_session

        session = current_session(self.root)
        if session is not None:
            return session.repository()
        try:
            return self._repo
        except AttributeError:
            self._repo = load_repo(self.root)
            return self._repo

    def snapshot_id(self) -> str:
        """The live snapshot token, walked once and cached on the context."""
        from learning_os.app.read_session import current_session

        session = current_session(self.root)
        if session is not None:
            return session.snapshot
        try:
            return self._snapshot
        except AttributeError:
            self._snapshot = "sha256:" + canonical_fingerprint(self.root)
            return self._snapshot

    def require_snapshot(self, expected: str | None) -> None:
        """Raise unless ``expected`` matches the active gateway request and live state.

        Canonical writes require an active ``GatewayRequestContext``; there is no
        unguarded or direct-CLI snapshot bypass.
        """
        request = current_gateway_request()
        if request is None:
            raise WriteRefused(
                "canonical writes must use GatewayEnvelopeV2; direct CLI "
                "application is disabled — reloading will not change this. "
                "Submit the write with `los capability NAME --payload-file ENVELOPE.json` "
                "(envelope: WORKFLOWS §25c).",
                prefixed=True,
                exit_code=2,
            )
        if expected is None or not expected.strip():
            raise WriteRefused(
                "--expected-snapshot was empty; refusing to write without "
                "a concurrency token",
                prefixed=True,
                exit_code=3,
            )
        if request.expected_snapshot != expected:
            raise StaleSnapshot(
                "handler snapshot does not match the approved gateway intent",
                prefixed=True,
            )
        # cmd_capability marks this only while it holds the same operator
        # lock through the complete handler dispatch.
        if gateway_snapshot_is_verified(self.root, expected):
            return
        actual = self.snapshot_id()
        if actual == expected:
            return
        detail = json.dumps({"expected": expected, "actual": actual})
        line = (
            "projection conflict — authored files changed since the app "
            "loaded; reload before writing"
        )
        raise StaleSnapshot(
            f"{line}\n{detail}",
            prefixed=True,
        )
