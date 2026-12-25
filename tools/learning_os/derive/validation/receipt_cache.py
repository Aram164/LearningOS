"""Every committed receipt, read once per validation.

A committed receipt never changes, and there is one more after every save. What
a clean one says is therefore remembered by its content
(``store/derived/remembered.py``): only a new or changed receipt is parsed and
checked against its schema. One with a finding is read again each time, so its
message is always the fresh one. The checks across receipts (two with one id,
two with one idempotency key) run over all of them, every time.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import yaml

from learning_os.domain.validation import Issue
from learning_os.store.derived.remembered import Remembered, content_key, remembered
from learning_os.store.digests import file_content
from learning_os.store.loading.yamlio import UniqueKeySafeLoader

if TYPE_CHECKING:
    from learning_os.domain.snapshot import Repo


class ReceiptValidator(Protocol):
    """The receipt pass's input surface, without importing the rule orchestrator."""

    repo: Repo
    memory_root: Path
    issues: list[Issue]

    def err(self, code: str, msg: str, path: str = "") -> None: ...

    def warn(self, code: str, msg: str, path: str = "") -> None: ...

    def _rel(self, path: Path) -> str: ...

    def _schema_check(self, name: str, instance: Any, where: str) -> None: ...

    def _schema_key(self, name: str) -> str: ...


#: Where an early version kept its verdicts. Never written; the name survives so
#: that `diagnostics_prune --derived-state` and the reports clean-up remove leftovers.
SIDECAR_RELATIVE = Path("generated/reports/validation-report-receipts.cache.json")


@dataclass(frozen=True)
class ReceiptClaims:
    """One readable receipt: where it is, its id, and what it recorded.

    ``revisions`` maps each artifact to the revision this transaction
    recorded it reaching (``artifact_revisions[*].after``). Only well-formed
    claims of a committed receipt appear; a malformed row is the schema
    check's to report, and an unparseable receipt yields no row at all.
    ``parsed`` is the whole receipt when it has no finding.
    """

    rel: str
    transaction_id: Any
    revisions: dict[str, int]
    parsed: dict[str, Any] | None = field(default=None, repr=False, compare=False)


def _revision_claims(data: Any) -> dict[str, int]:
    """``artifact -> after`` for each well-formed claim of a committed receipt."""
    if not isinstance(data, dict) or data.get("status") != "committed":
        return {}
    rows = data.get("artifact_revisions")
    if not isinstance(rows, dict):
        return {}
    claims: dict[str, int] = {}
    for artifact, entry in rows.items():
        after = entry.get("after") if isinstance(entry, dict) else None
        if isinstance(artifact, str) and isinstance(after, int) \
                and not isinstance(after, bool):
            claims[artifact] = after
    return claims


def _read(validator: ReceiptValidator, path: Path, rel: str, schema_key: str,
          clean: Remembered) -> tuple[Any, bool] | None:
    """One receipt and whether it is free of findings, or None when unreadable."""
    mark = len(validator.issues)
    try:
        # The key is the hash of exactly the bytes that get parsed: reading the
        # file twice could bless a replacement that landed in between.
        content = file_content(validator.repo.root, path, path.read_bytes)
        key = content_key(schema_key, hashlib.sha256(content).hexdigest())
        known = clean.get(key)
        if known is not None:
            return known, True
        data = yaml.load(content.decode("utf-8"), Loader=UniqueKeySafeLoader) or {}
    except Exception as exc:  # noqa: BLE001 - report as validation issue
        validator.err("TRANSACTION-RECEIPT", f"cannot parse receipt: {exc}", rel)
        return None
    validator._schema_check("transaction-receipt", data, rel)
    spotless = len(validator.issues) == mark and isinstance(data, dict)
    if spotless:
        clean.put(key, data)
    return data, spotless


def receipt_file_issues(validator: ReceiptValidator) -> list[ReceiptClaims]:
    """Per-receipt parse and schema issues plus cross-receipt duplicates.

    Returns every parseable receipt in sorted-path order, for the checks that
    compare receipts with the ledgers and with the files on disk.
    """
    root = validator.repo.root
    clean = remembered("clean-receipts", validator.memory_root)
    schema_key = validator._schema_key("transaction-receipt")
    seen: set = set()
    seen_keys: dict[str, str] = {}
    claimed: list[ReceiptClaims] = []
    for path in sorted((root / "operations" / "transactions").glob("transaction-*.yaml")):
        rel = validator._rel(path)
        receipt = _read(validator, path, rel, schema_key, clean)
        if receipt is None:
            continue
        data, spotless = receipt
        transaction_id = data.get("id") if isinstance(data, dict) else None
        request = data.get("request") if isinstance(data, dict) else None
        key = request.get("idempotency_key") if isinstance(request, dict) else None
        claimed.append(ReceiptClaims(rel=rel, transaction_id=transaction_id,
                                     revisions=_revision_claims(data),
                                     parsed=data if spotless else None))
        # Two committed receipts sharing one idempotency key is genuinely
        # ambiguous: replay can prove at most one of them. Ledger loss
        # followed by key reuse produces exactly this (JF-13/L4).
        if transaction_id in seen:
            validator.err("TRANSACTION-RECEIPT",
                          f"duplicate transaction receipt id '{transaction_id}'", rel)
        seen.add(transaction_id)
        if isinstance(key, str) and key:
            first = seen_keys.setdefault(key, rel)
            if first != rel:
                validator.err("TRANSACTION-RECEIPT",
                              f"duplicate idempotency key '{key}' also committed "
                              f"in {first}", rel)
    return claimed
