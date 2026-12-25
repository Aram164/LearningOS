"""One strict verifier for committed-write evidence.

``replay_for_request`` (the Gateway) and the Diagnostics resolver
(Operations) must never disagree about whether a receipt proves a commit,
so both call :func:`verify_committed_evidence` here instead of each
carrying its own checklist. The checks bind the idempotency ledger row,
its named receipt file, the live revision floor, and the capability
catalog field by field; any mismatch raises rather than choosing a
lenient reading.

This module sits below orchestration in the dependency graph: it reads
evidence but never writes, never imports the transaction engine, and
keeps its heavier catalog/delivery imports lazy the way the moved code
always has.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator

from learning_os.domain.failures import (
    ReplayEvidenceError,
    TransactionFailure,
    TransactionIdempotencyConflict,
)
from learning_os.domain.transaction import TransactionResult
from learning_os.store.contracts.gateway import GatewayRequestContext
from learning_os.store.contracts.json_schema import (
    load_standalone_validator,
    transaction_receipt_errors,
)
from learning_os.store.contracts.write_scopes import WriteScopeError, scope_matches, write_target
from learning_os.store.layout import PathBoundaryError, read_text_inside
from learning_os.store.revisions import dump_revisions, load_revisions, revision_ledger_path


def idempotency_ledger_path(root: Path) -> Path:
    return root / "operations" / "transactions" / "idempotency.yaml"


def dump_idempotency_entries(entries: Mapping[str, Mapping]) -> str:
    # Keep the broad loading facade out of transaction startup; Python
    # initialises a package before one of its submodules (see revisions.py).
    from learning_os.store.loading.yamlio import fast_dump

    return fast_dump(
        {
            "schema_version": 1,
            "type": "transaction-idempotency-ledger",
            "entries": {key: dict(entries[key]) for key in sorted(entries)},
        },
        sort_keys=False,
        allow_unicode=True,
        width=100,
    )



def load_idempotency_entries(root: Path) -> dict[str, dict]:
    path = idempotency_ledger_path(root)
    if not path.exists() and not path.is_symlink():
        return {}
    try:
        from learning_os.store.loading.yamlio import parsed_yaml

        data = parsed_yaml(read_text_inside(root, path))
    except (OSError, PathBoundaryError, yaml.YAMLError) as exc:
        raise TransactionFailure(f"idempotency ledger is unreadable: {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1 \
            or data.get("type") != "transaction-idempotency-ledger":
        raise TransactionFailure("idempotency ledger has an unsupported contract")
    entries = data.get("entries")
    if not isinstance(entries, dict):
        raise TransactionFailure("idempotency ledger entries must be a mapping")
    normalized: dict[str, dict] = {}
    for key, row in entries.items():
        if not isinstance(key, str) or not key or not isinstance(row, dict):
            raise TransactionFailure("idempotency ledger contains an invalid entry")
        required = {
            "request_id", "capability", "channel", "intent_sha256", "transaction_id",
            "receipt_path", "revisions", "snapshot_before", "snapshot_after",
        }
        if set(row) != required or not all(isinstance(row.get(name), str) for name in (
            "request_id", "capability", "channel", "intent_sha256", "transaction_id",
            "receipt_path", "snapshot_before", "snapshot_after",
        )) or not isinstance(row.get("revisions"), dict):
            raise TransactionFailure(f"idempotency ledger entry is malformed: {key}")
        if any(
            not isinstance(artifact, str) or isinstance(revision, bool)
            or not isinstance(revision, int) or revision < 0
            for artifact, revision in row["revisions"].items()
        ):
            raise TransactionFailure(f"idempotency ledger revisions are malformed: {key}")
        normalized[key] = dict(row)
    return normalized


def default_authority_root(root: Path) -> Path | None:
    implicit_catalogue = root / "system" / "contracts" / "capabilities.yaml"
    return root if implicit_catalogue.is_file() else None


def _verify_bound_request_write(receipt: Mapping, request_id: object) -> None:
    """Verify the receipt wrote the request record named by its delivery."""
    if not isinstance(request_id, str) or not request_id:
        raise ReplayEvidenceError("bound delivery for this receipt names no request")
    written_paths = {
        row.get("path") for row in receipt.get("writes") or () if isinstance(row, dict)
    }
    if f"operations/ai-actions/requests/{request_id}/request.yaml" not in written_paths:
        raise ReplayEvidenceError(
            "the delivery this receipt names belongs to a different request than "
            "the one this transaction wrote"
        )


def _check_delivery_delegation(
    root: Path,
    receipt: Mapping,
    delegated: set[str],
    *,
    authority_root: Path | None = None,
    require_local_delivery: bool = True,
) -> bool:
    """Check the claimed grants and return whether the local delivery proved them.

    An ``ai-action.delivery.apply`` receipt may claim delegated grants, but a
    claim in the receipt under review is not evidence of itself. When the
    approved delivery exists on disk (or ``require_local_delivery=True``, the
    default for live replay and Diagnostics), this re-reads and hash-verifies the
    exact approved delivery the receipt names (the same binding
    ``apply_delivery`` performed at commit time) and treats only the capability
    names its own operations record as proven. It never trusts
    ``receipt["authority"]`` for this — that is precisely the field being
    checked.

    Whole-ledger validation (``require_local_delivery=False``) still verifies
    on-disk deliveries in full whenever present, and on clean clones where the
    gitignored delivery bundle is absent it validates the digest formats,
    request write binding, and the policy ceiling for the claimed action.
    The absent bundle leaves the delegation unverified.
    """
    metadata = receipt.get("metadata")
    delivery_id = metadata.get("delivery_id") if isinstance(metadata, dict) else None
    approved = metadata.get("approved_delivery") if isinstance(metadata, dict) else None
    delivery_sha256 = approved.get("delivery_sha256") if isinstance(approved, dict) else None
    artifact_sha256 = approved.get("artifact_sha256") if isinstance(approved, dict) else None
    if not isinstance(delivery_id, str) or not delivery_id \
            or not isinstance(delivery_sha256, str) \
            or not isinstance(artifact_sha256, dict):
        raise ReplayEvidenceError(
            "idempotent receipt for ai-action.delivery.apply carries no bound "
            "delivery evidence to prove its delegated authority"
        )

    from learning_os.domain.ai_errors import AIActionError
    from learning_os.store.ai_actions.binding import read_bound_delivery, validated_sha256
    from learning_os.store.ai_actions.registry import ActionRegistry
    from learning_os.store.ai_actions.storage import FilesystemAIActionRepository

    # Resolving the id is inside the guard too: the exchange-identifier rule is
    # stricter than the receipt schema's `safeArtifactId` (which accepts a
    # two-character id the repository refuses), so a schema-valid receipt can
    # still make this raise. Letting an AIActionError escape here would leave
    # the gateway with an unhandled traceback instead of a typed refusal.
    try:
        directory = FilesystemAIActionRepository(root).delivery_dir(delivery_id)
    except AIActionError as exc:
        raise ReplayEvidenceError(
            f"cannot re-verify the delivery this receipt claims: {exc}"
        ) from exc

    try:
        directory.lstat()
        delivery_present = True
    except FileNotFoundError:
        delivery_present = False
    except OSError as exc:
        raise ReplayEvidenceError(
            f"cannot inspect the delivery this receipt claims: {exc}"
        ) from exc

    if require_local_delivery or delivery_present:
        try:
            delivery, _artifacts = read_bound_delivery(
                directory, delivery_sha256=delivery_sha256, artifact_sha256=artifact_sha256,
            )
        except AIActionError as exc:
            raise ReplayEvidenceError(
                f"cannot re-verify the delivery this receipt claims: {exc}"
            ) from exc

        # The delivery must be the one whose request this transaction actually
        # wrote. `metadata.delivery_id` is part of the evidence under review, so on
        # its own it only proves that *some* real delivery has those bytes: a
        # tampered receipt could point at an unrelated delivery that happens to
        # carry the capability it wants proven. Every `ai-action.delivery.apply`
        # transaction writes its request record, and a delivery names that same
        # request, so requiring the two to agree ties the delivery back to a write
        # row this receipt cannot invent.
        _verify_bound_request_write(receipt, delivery.get("request_id"))

        operations = delivery.get("operations")
        if not isinstance(operations, list):
            raise ReplayEvidenceError("bound delivery for this receipt has no operations")
        allowed: set[str] = set()
        for operation in operations:
            if not isinstance(operation, dict) or not isinstance(operation.get("capability"), str):
                raise ReplayEvidenceError("bound delivery for this receipt has a malformed operation")
            allowed.add(operation["capability"])
        # `garden.update` bookkeeping (the AI-side state file) is written on every
        # pilot delivery except a whole-unit material-synthesis delivery, whether
        # or not an explicit `garden.update` operation is present — see
        # `AIActionService.apply_delivery`. The `action_id` that decides it is read
        # from the hash-verified delivery, never from the receipt's own metadata:
        # metadata is part of the evidence under review, so letting it name the
        # action would let a tampered receipt grant itself this scope by writing a
        # different action id.
        action_id = delivery.get("action_id")
    else:
        assert isinstance(metadata, dict)
        try:
            validated_sha256(delivery_sha256, label="delivery_sha256")
            if not artifact_sha256:
                raise ReplayEvidenceError(
                    "idempotent receipt for ai-action.delivery.apply carries empty artifact digests"
                )
            for artifact_name, digest in artifact_sha256.items():
                if not isinstance(artifact_name, str) or not artifact_name:
                    raise ReplayEvidenceError(
                        "idempotent receipt for ai-action.delivery.apply names an invalid artifact"
                    )
                validated_sha256(digest, label=f"artifact_sha256[{artifact_name}]")
            _verify_bound_request_write(receipt, metadata.get("request_id"))
            action_id = metadata.get("action_id")
            if not isinstance(action_id, str) or not action_id:
                raise ReplayEvidenceError(
                    "idempotent receipt for ai-action.delivery.apply names no action_id"
                )
            contracts_root = authority_root or default_authority_root(root) or root
            action = ActionRegistry(
                contracts_root / "system" / "contracts" / "ai-actions"
            ).get(action_id)
        except AIActionError as exc:
            raise ReplayEvidenceError(
                f"cannot re-verify the delivery this receipt claims: {exc}"
            ) from exc
        allowed = set(action.allowed_capabilities)

    if action_id != "unit.compare-materials":
        allowed.add("garden.update")
    unsupported = sorted(delegated - allowed)
    if unsupported:
        reason = (
            "its bound delivery does not prove"
            if delivery_present else "outside the claimed action's capability policy"
        )
        raise ReplayEvidenceError(
            f"idempotent receipt claims AI-action delegated authority {reason}: "
            f"{', '.join(unsupported)}"
        )
    return delivery_present


def _verify_evidence_row(
    root: Path,
    request: GatewayRequestContext,
    row: dict,
    *,
    live_revisions: Mapping[str, int],
    authority_root: Path | None = None,
    check_catalog_scopes: bool = True,
    scopes_by_capability: Mapping[str, tuple[str, ...]] | None = None,
    require_local_delivery: bool = True,
    targets_root: Path | None = None,
    receipt_validator: Draft202012Validator | None = None,
    parsed_receipt: Mapping[str, object] | None = None,
    admitted: set[str] | None = None,
) -> tuple[dict, dict, Path, bool]:
    """Check one ledger row against its receipt, or raise.

    ``admitted`` collects the written paths found safe: 700 receipts name the
    same few hundred files, and a pass over all of them asks once per file.
    """
    if row["capability"] != request.capability \
            or row["intent_sha256"] != request.intent_sha256:
        raise TransactionIdempotencyConflict(
            "idempotency key was already used for a different approved intent"
        )
    if row["request_id"] != request.request_id:
        # Replay binds the exact committed request (WORKFLOWS §25c step 4): name
        # it, so the recovery is to resubmit that saved envelope unchanged.
        raise TransactionIdempotencyConflict(
            "idempotency ledger records a different request id for this key "
            f"({row['request_id']}); an exact retry resubmits that request's saved "
            "envelope unchanged"
        )
    if row["channel"] != request.channel:
        raise ReplayEvidenceError(
            "idempotency ledger records a different channel for this key"
        )

    receipt_relative = str(row["receipt_path"])
    try:
        receipt_path, normalized = write_target(root, root / receipt_relative)
    except WriteScopeError as exc:
        raise ReplayEvidenceError(
            f"idempotency ledger names an unsafe receipt: {exc}"
        ) from exc
    if normalized != receipt_relative or not receipt_path.is_file():
        raise ReplayEvidenceError(
            "idempotency ledger names a missing or non-canonical receipt"
        )

    if parsed_receipt is not None:
        if not isinstance(parsed_receipt, dict):
            raise ReplayEvidenceError("idempotent receipt is not a mapping")
        receipt = parsed_receipt
    else:
        from learning_os.store.loading.yamlio import UniqueKeySafeLoader

        try:
            receipt = yaml.load(read_text_inside(root, receipt_path), Loader=UniqueKeySafeLoader)
        except (OSError, PathBoundaryError, yaml.YAMLError) as exc:
            raise ReplayEvidenceError(f"idempotent receipt is unreadable: {exc}") from exc
        if not isinstance(receipt, dict):
            raise ReplayEvidenceError("idempotent receipt is not a mapping")

        schema_root = authority_root or default_authority_root(root) or root
        present, schema_errors = transaction_receipt_errors(
            schema_root,
            receipt,
            validator=receipt_validator,
        )
        if not present:
            raise ReplayEvidenceError(
                "no transaction receipt schema available to verify replay evidence"
            )
        if schema_errors:
            detail = "; ".join(
                f"{'/'.join(str(part) for part in error.path) or '<receipt>'}: {error.message}"
                for error in schema_errors[:4]
            )
            raise ReplayEvidenceError(f"idempotent receipt fails schema validation: {detail}")

    if receipt.get("schema_version") != 2:
        raise ReplayEvidenceError("idempotent receipt is not a GatewayEnvelopeV2 receipt")
    if receipt.get("id") != row["transaction_id"]:
        raise ReplayEvidenceError("idempotent receipt id does not match its ledger entry")
    if receipt.get("capability") != request.capability:
        raise ReplayEvidenceError("idempotent receipt names a different capability")
    if receipt.get("status") != "committed":
        raise ReplayEvidenceError("idempotent receipt is not committed")

    receipt_request = receipt.get("request")
    if not isinstance(receipt_request, dict):
        raise ReplayEvidenceError("idempotent receipt has no request record")
    if receipt_request.get("idempotency_key") != request.idempotency_key:
        raise ReplayEvidenceError("idempotent receipt does not match its ledger entry")
    if receipt_request.get("intent_sha256") != request.intent_sha256:
        raise ReplayEvidenceError("idempotent receipt does not match its ledger entry")
    if receipt_request.get("request_id") != request.request_id:
        raise ReplayEvidenceError("idempotent receipt names a different request id")
    if receipt_request.get("channel") != request.channel:
        raise ReplayEvidenceError("idempotent receipt names a different channel")
    approval = receipt_request.get("approval")
    approval_subject = approval.get("subject_sha256") if isinstance(approval, dict) else None
    if approval_subject != request.approval_subject_sha256:
        raise ReplayEvidenceError(
            "idempotent receipt approval subject does not match this request"
        )

    if receipt.get("snapshot_before") != row["snapshot_before"] \
            or receipt.get("snapshot_after") != row["snapshot_after"]:
        raise ReplayEvidenceError("idempotent receipt snapshot does not match its ledger entry")

    artifact_revisions = receipt.get("artifact_revisions")
    if not isinstance(artifact_revisions, dict):
        raise ReplayEvidenceError("idempotent receipt has no artifact revisions")
    for artifact, after in row["revisions"].items():
        entry = artifact_revisions.get(artifact)
        if not isinstance(entry, dict) or entry.get("after") != after:
            raise ReplayEvidenceError(
                f"idempotent receipt artifact revision does not match its ledger entry: {artifact}"
            )

    # The live revision ledger must not contradict this receipt.
    for artifact, after in row["revisions"].items():
        current = live_revisions.get(artifact, 0)
        if current < after:
            raise ReplayEvidenceError(
                f"the artifact revision ledger contradicts this receipt: {artifact} "
                f"stands at {current}, below the {after} this transaction recorded"
            )

    writes = receipt.get("writes")
    if not isinstance(writes, list) or not writes:
        raise ReplayEvidenceError("idempotent receipt records no writes")

    authority = receipt.get("authority")
    grants = authority.get("grants") if isinstance(authority, dict) else None
    if not isinstance(grants, list) or not grants:
        raise ReplayEvidenceError("idempotent receipt has no authority grants")

    granted_capabilities: list[str] = []
    for grant in grants:
        if not isinstance(grant, dict):
            raise ReplayEvidenceError("idempotent receipt authority grant is malformed")
        granted_capability = grant.get("capability")
        declared = grant.get("declared_writes")
        if not isinstance(granted_capability, str) or not isinstance(declared, list):
            raise ReplayEvidenceError("idempotent receipt authority grant is malformed")
        granted_capabilities.append(granted_capability)

    resolved_authority_root = authority_root or default_authority_root(root)
    allowed_scopes: list[str] = []
    delegation_verified = True
    if resolved_authority_root is not None:
        if check_catalog_scopes:
            if scopes_by_capability is None:
                from learning_os.store.contracts.capability_catalog import (
                    command_definitions,
                    domain_capability_definitions,
                )

                scopes_by_capability = {
                    name: definition.writes
                    for name, definition in {
                        **command_definitions(resolved_authority_root, include_internal=True),
                        **domain_capability_definitions(resolved_authority_root),
                    }.items()
                }

            def catalog_scopes_for(name: str) -> tuple[str, ...]:
                scopes = scopes_by_capability.get(name)
                if scopes is None:
                    raise ReplayEvidenceError(
                        f"idempotent receipt names an unknown write authority: {name}"
                    )
                return scopes

            for grant in grants:
                granted_capability = grant["capability"]
                declared = grant["declared_writes"]
                if tuple(declared) != tuple(catalog_scopes_for(granted_capability)):
                    raise ReplayEvidenceError(
                        "idempotent receipt authority grant does not match the declared "
                        f"capability scope: {granted_capability}"
                    )

            for granted_capability in granted_capabilities:
                allowed_scopes.extend(catalog_scopes_for(granted_capability))

        if request.capability == "ai-action.delivery.apply":
            if "ai-action.delivery.apply" not in granted_capabilities:
                raise ReplayEvidenceError(
                    "idempotent receipt for ai-action.delivery.apply carries no grant "
                    "for its own top-level capability"
                )
            delegated = set(granted_capabilities) - {"ai-action.delivery.apply"}
            if delegated:
                delegation_verified = _check_delivery_delegation(
                    root,
                    receipt,
                    delegated,
                    authority_root=resolved_authority_root,
                    require_local_delivery=require_local_delivery,
                )
        elif granted_capabilities != [request.capability]:
            raise ReplayEvidenceError(
                "idempotent receipt authority grants must carry exactly the top-level "
                "request capability"
            )

    write_root = targets_root or root
    for entry in writes:
        if not isinstance(entry, dict):
            raise ReplayEvidenceError("idempotent receipt write row is malformed")
        relative = entry.get("path")
        if not isinstance(relative, str) or not relative:
            raise ReplayEvidenceError("idempotent receipt write row names no path")
        if admitted is None or relative not in admitted:
            try:
                _write_path, normalized_write = write_target(write_root, write_root / relative)
            except WriteScopeError as exc:
                raise ReplayEvidenceError(
                    f"idempotent receipt write path is unsafe: {exc}"
                ) from exc
            if normalized_write != relative:
                raise ReplayEvidenceError(
                    f"idempotent receipt write path is not canonical: {relative}"
                )
            if admitted is not None:
                admitted.add(relative)
        if resolved_authority_root is not None and check_catalog_scopes and not any(
            scope_matches(relative, pattern) for pattern in allowed_scopes
        ):
            raise ReplayEvidenceError(
                "idempotent receipt write path is outside its capability's "
                f"declared scope: {relative}"
            )

    return receipt, row, receipt_path, delegation_verified


def verify_committed_evidence(
    root: Path,
    request: GatewayRequestContext,
    *,
    authority_root: Path | None = None,
    check_catalog_scopes: bool = True,
) -> tuple[dict, dict, Path] | None:
    """Verify the committed evidence for one idempotency key, strictly.

    The single checklist behind both ``replay_for_request`` (which turns a
    hit into a ``TransactionResult``) and the Diagnostics resolver (which
    turns it into a COMMITTED verdict). Every cross-binding below runs
    before anything is returned, and a mismatch or malformed value always
    raises rather than silently choosing a lenient reading. ``None`` means
    only one thing: no ledger row exists for this idempotency key at all —
    every other outcome is either verified ``(receipt, row, receipt_path)``
    or an exception. Nothing here invokes a capability handler.
    """
    row = load_idempotency_entries(root).get(request.idempotency_key)
    if row is None:
        return None
    live_revisions = load_revisions(root)
    receipt, row, receipt_path, _ = _verify_evidence_row(
        root,
        request,
        row,
        live_revisions=live_revisions,
        authority_root=authority_root,
        check_catalog_scopes=check_catalog_scopes,
    )
    return receipt, row, receipt_path


def verify_idempotency_ledger_rows(
    root: Path,
    *,
    authority_root: Path | None = None,
    check_catalog_scopes: bool = False,
    targets_root: Path | None = None,
    parsed_receipts: Mapping[str, Mapping[str, object]] | None = None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Cross-check every idempotency ledger row against its committed receipt.

    Reuses :func:`_verify_evidence_row` across the whole ledger while loading
    the shared ledgers once. Whole-ledger validation defaults
    ``check_catalog_scopes=False`` so retired or tightened capability write
    globs do not fail historical committed rows, while still verifying receipt
    presence, schema, hashes, request bindings, revision floors, and writes.
    When ``parsed_receipts`` supplies clean receipts already parsed and
    schema-checked against ``root`` in the same validation pass (and
    ``authority_root`` does not redirect the schema root), those rows skip
    re-parsing and re-checking the receipt schema while keeping every live check.
    Return errors and the keys whose delegated authority remains unverified.
    Bundles present on disk are hash-verified. When a bundle is absent,
    the digest formats, request write and claimed action policy are still
    checked for consistency.
    """
    entries = load_idempotency_entries(root)
    if not entries:
        return [], []
    live_revisions = load_revisions(root)
    scopes_by_capability: dict[str, tuple[str, ...]] | None = None
    resolved_authority_root = authority_root or default_authority_root(root)
    if resolved_authority_root is not None and check_catalog_scopes:
        from learning_os.store.contracts.capability_catalog import (
            command_definitions,
            domain_capability_definitions,
        )

        scopes_by_capability = {
            name: definition.writes
            for name, definition in {
                **command_definitions(resolved_authority_root, include_internal=True),
                **domain_capability_definitions(resolved_authority_root),
            }.items()
        }

    schema_root = resolved_authority_root or root
    usable_parsed = (
        parsed_receipts
        if parsed_receipts is not None and (authority_root is None or authority_root == root)
        else None
    )
    schema_path = schema_root / "system" / "schema" / "transaction-receipt.schema.json"
    receipt_validator: Draft202012Validator | None = None
    validator_built = False

    failures: list[tuple[str, str]] = []
    admitted: set[str] = set()
    unverified: list[str] = []
    for key in sorted(entries):
        row = entries[key]
        try:
            ctx = GatewayRequestContext(
                request_id=str(row["request_id"]),
                idempotency_key=key,
                capability=str(row["capability"]),
                channel=str(row["channel"]),
                intent_sha256=str(row["intent_sha256"]),
                approval_kind="operator-approval",
                approval_subject_sha256=str(row["intent_sha256"]),
            )
            rel = str(row["receipt_path"])
            pre_parsed = usable_parsed.get(rel) if usable_parsed is not None else None
            if pre_parsed is None and not validator_built:
                validator_built = True
                if schema_path.is_file():
                    try:
                        receipt_validator = load_standalone_validator(
                            schema_path, format_checker=True
                        )
                    except (OSError, ValueError):
                        receipt_validator = None
            _, _, _, delegation_verified = _verify_evidence_row(
                root,
                ctx,
                row,
                live_revisions=live_revisions,
                authority_root=authority_root,
                check_catalog_scopes=check_catalog_scopes,
                scopes_by_capability=scopes_by_capability,
                require_local_delivery=False,
                targets_root=targets_root,
                receipt_validator=receipt_validator,
                parsed_receipt=pre_parsed,
                admitted=admitted,
            )
            if not delegation_verified:
                unverified.append(key)
        except (ReplayEvidenceError, KeyError, TypeError, ValueError) as exc:
            failures.append((key, str(exc)))
    return failures, unverified


def verify_new_committed_evidence(
    root: Path,
    receipts_before: set[str],
    *,
    authority_root: Path | None = None,
) -> dict[str, dict]:
    """Verify receipts committed during one turn against their idempotency rows strictly.

    Returns ``{receipt_id: receipt}`` for new committed receipts whose ledger row,
    receipt, request binding and live revision floor all verify. Anything missing,
    malformed, pending or inconsistent is simply left out.
    """
    from learning_os.store.receipt_chain import committed_receipts, load_receipts

    try:
        receipts, _malformed = load_receipts(root)
        entries = load_idempotency_entries(root)
    except Exception:
        return {}
    committed, _skipped = committed_receipts(receipts)
    new_ids = sorted({
        str(receipt.get("id"))
        for receipt in committed
        if str(receipt.get("id")) not in receipts_before
    })
    verified: dict[str, dict] = {}
    for rid in new_ids:
        relative = f"operations/transactions/{rid}.yaml"
        path = root / relative
        if not path.is_file() or path.is_symlink():
            continue
        matches = [
            (key, row)
            for key, row in entries.items()
            if row.get("transaction_id") == rid and row.get("receipt_path") == relative
        ]
        if len(matches) != 1:
            continue
        key, row = matches[0]
        try:
            context = GatewayRequestContext(
                request_id=str(row["request_id"]),
                idempotency_key=key,
                capability=str(row["capability"]),
                channel=str(row["channel"]),
                intent_sha256=str(row["intent_sha256"]),
                approval_kind="operator-approval",
                approval_subject_sha256=str(row["intent_sha256"]),
            )
            checked = verify_committed_evidence(root, context, authority_root=authority_root)
        except Exception:
            continue
        if checked is None:
            continue
        receipt, checked_row, checked_path = checked
        if (
            str(receipt.get("id")) != rid
            or receipt.get("status") != "committed"
            or Path(checked_path).resolve() != path.resolve()
            or checked_row.get("transaction_id") != rid
        ):
            continue
        verified[rid] = receipt
    return verified


def replay_for_request(
    root: Path,
    request: GatewayRequestContext,
    *,
    authority_root: Path | None = None,
) -> TransactionResult | None:
    """Return the original committed receipt for an exact approved retry.

    Verification itself lives in :mod:`learning_os.store.evidence`, shared with
    the Diagnostics resolver so the Gateway and Operations can never
    disagree about what a receipt proves. ``None`` means only one thing:
    no ledger row exists for this idempotency key at all — every other
    outcome is either a validated replay or an exception. Nothing here
    invokes a capability handler.
    """
    verified = verify_committed_evidence(
        root, request, authority_root=authority_root)
    if verified is None:
        return None
    receipt, row, receipt_path = verified
    return TransactionResult(
        transaction_id=str(row["transaction_id"]),
        receipt_path=receipt_path,
        revisions={str(key): int(value) for key, value in row["revisions"].items()},
        snapshot_before=str(row["snapshot_before"]),
        snapshot_after=str(row["snapshot_after"]),
        replayed=True,
        receipt=receipt,
    )


def shared_ledgers_canonical(root: Path) -> bool:
    """Return True iff live revisions.yaml and idempotency.yaml are canonically serialized."""
    try:
        rev_path = revision_ledger_path(root)
        idem_path = idempotency_ledger_path(root)
        revisions = load_revisions(root)
        entries = load_idempotency_entries(root)
        if rev_path.is_file() and rev_path.read_bytes() != dump_revisions(revisions).encode("utf-8"):
            return False
        if idem_path.is_file() and idem_path.read_bytes() != dump_idempotency_entries(entries).encode("utf-8"):
            return False
    except (OSError, TransactionFailure):
        return False
    return True


def shared_ledgers_proven_since(
    root: Path,
    *,
    revisions_sha256: str | None = None,
    idempotency_sha256: str | None = None,
) -> bool:
    """Prove live revisions.yaml/idempotency.yaml advanced from recorded hashes only via committed receipts."""
    if revisions_sha256 is None and idempotency_sha256 is None:
        return False
    try:
        rev_path = revision_ledger_path(root)
        idem_path = idempotency_ledger_path(root)
        revisions = dict(load_revisions(root))
        entries = {key: dict(value) for key, value in load_idempotency_entries(root).items()}
        if rev_path.is_file() and rev_path.read_bytes() != dump_revisions(revisions).encode("utf-8"):
            return False
        if idem_path.is_file() and idem_path.read_bytes() != dump_idempotency_entries(entries).encode("utf-8"):
            return False
    except (OSError, TransactionFailure):
        return False

    def _matches(cur_revisions: dict[str, int], cur_entries: dict[str, dict]) -> bool:
        if revisions_sha256 is not None:
            rev_digest = hashlib.sha256(dump_revisions(cur_revisions).encode("utf-8")).hexdigest()
            if rev_digest != revisions_sha256:
                return False
        if idempotency_sha256 is not None:
            idem_digest = hashlib.sha256(
                dump_idempotency_entries(cur_entries).encode("utf-8")
            ).hexdigest()
            if idem_digest != idempotency_sha256:
                return False
        return True

    if _matches(revisions, entries):
        return True

    from learning_os.store.loading.yamlio import UniqueKeySafeLoader

    schema_root = default_authority_root(root) or root
    schema_path = schema_root / "system" / "schema" / "transaction-receipt.schema.json"
    try:
        validator = (
            load_standalone_validator(schema_path)
            if schema_path.is_file()
            else None
        )
    except (OSError, ValueError):
        return False

    tx_dir = root / "operations" / "transactions"
    if not tx_dir.is_dir():
        return False
    for receipt_path in sorted(tx_dir.glob("transaction-*.yaml"), reverse=True):
        if receipt_path.is_symlink():
            return False
        try:
            receipt = yaml.load(read_text_inside(root, receipt_path), Loader=UniqueKeySafeLoader)
        except (OSError, PathBoundaryError, yaml.YAMLError):
            return False
        if not isinstance(receipt, dict):
            return False
        if validator is not None and any(validator.iter_errors(receipt)):
            return False
        if receipt.get("id") != receipt_path.stem or receipt.get("status") != "committed":
            return False
        artifact_revisions = receipt.get("artifact_revisions")
        if not isinstance(artifact_revisions, dict) or not artifact_revisions:
            return False
        idem_key: str | None = None
        if receipt.get("schema_version") == 2:
            req = receipt.get("request")
            if not isinstance(req, dict) or not isinstance(req.get("idempotency_key"), str):
                return False
            idem_key = req["idempotency_key"]
            row = entries.get(idem_key)
            if row is None or row.get("transaction_id") != receipt.get("id"):
                return False
        for artifact, bounds in artifact_revisions.items():
            if not isinstance(bounds, dict) or revisions.get(artifact, 0) != bounds.get("after"):
                return False
        for artifact, bounds in artifact_revisions.items():
            before = bounds.get("before", 0)
            if before == 0:
                revisions.pop(artifact, None)
            else:
                revisions[artifact] = int(before)
        if idem_key is not None:
            entries.pop(idem_key, None)
        if _matches(revisions, entries):
            return True
    return False
