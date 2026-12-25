"""One parser for the study-agent permission (independent review #18).

Both the status read and the write-time enforcement use this pure function so
they cannot disagree about a malformed record.  The caller supplies today's
date; this module reads no clock and no filesystem.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
from dataclasses import dataclass
from typing import cast

import yaml

STUDY_DELEGATION = "system/contracts/delegations/study-agent.yaml"
STUDY_DELEGATION_KEYS = frozenset({
    "schema_version", "delegate", "granted_by", "granted", "expires",
    "status", "capability", "channel", "max_operations",
})


@dataclass(frozen=True)
class StudyDelegation:
    state: str
    data: dict[str, object] | None
    digest: str | None
    expires: str | None
    reason: str | None

    @property
    def active(self) -> bool:
        return self.state == "active"


def _state_for(
    data: object, today: _dt.date,
) -> tuple[str, dict[str, object] | None, str | None, str | None]:
    if not isinstance(data, dict):
        return "malformed", None, None, "it is not a mapping"
    data = cast(dict[str, object], data)
    if set(data) != STUDY_DELEGATION_KEYS:
        return "malformed", None, None, "it does not have the declared shape"
    expires = data.get("expires")
    granted = data.get("granted")
    expires_iso = expires.isoformat() if type(expires) is _dt.date else None
    if (
        type(data["schema_version"]) is not int or data["schema_version"] != 1
        or data["delegate"] != "study-agent"
        or data["granted_by"] != "aram"
        or data["capability"] != "study.save"
        or data["channel"] != "codex"
        or type(data["max_operations"]) is not int
        or not 1 <= data["max_operations"] <= 50
        or type(expires) is not _dt.date
        or type(granted) is not _dt.date
    ):
        return "malformed", None, expires_iso, "it does not have the declared shape"
    if data["status"] != "active":
        return "suspended", None, expires_iso, f"its status is {data['status']}"
    if today < granted:
        return "not-yet", None, expires_iso, (
            f"it covers {granted} to {expires}, not {today}"
        )
    if today > expires:
        return "expired", None, expires_iso, (
            f"it covers {granted} to {expires}, not {today}"
        )
    return "active", data, expires_iso, None


def parse_study_delegation(raw: bytes | None, today: _dt.date) -> StudyDelegation:
    """Parse raw permission bytes into the one canonical state.

    ``raw`` is None when the file is missing.  Any decode/YAML error is
    ``malformed`` with its reason; the digest is only present for readable
    bytes (even a suspended record still names its exact bytes so an older
    status read can report the date).
    """
    if raw is None:
        return StudyDelegation("missing", None, None, None, "it is missing")
    # Imported here: transactions.py loads this module, and must not start the
    # curriculum and knowledge loaders that live in the same package.
    from learning_os.store.loading.yamlio import UniqueKeySafeLoader

    try:
        text = raw.decode("utf-8")
        data = yaml.load(text, Loader=UniqueKeySafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        return StudyDelegation("malformed", None, None, None, f"it is unreadable ({exc})")
    state, payload, expires, reason = _state_for(data, today)
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    return StudyDelegation(state, payload, digest, expires, reason)


def delegation_problem(status: StudyDelegation) -> str:
    """The short human reason a write refuses under ``status``."""
    if status.reason:
        return status.reason
    if status.state == "missing":
        return f"{STUDY_DELEGATION} is missing"
    return f"{STUDY_DELEGATION} does not have the declared shape"
