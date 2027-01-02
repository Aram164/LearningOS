"""Small GatewayEnvelopeV2 driver shared by canonical-write tests."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from learning_os.store.contracts.capability_catalog import command_definitions
from learning_os.store.contracts.gateway import intent_sha256, request_artifact_id
from learning_os.store.contracts.payloads import payload_fields, subparsers
from learning_os.store.diary import DiaryStore
from learning_os.store.fingerprint import canonical_fingerprint
from learning_os.store.personal import load_joined
from learning_os.store.transactions import artifact_revision

LOS = Path(__file__).resolve().parent.parent / "tools" / "los.py"


def file_sha256(path: Path) -> str:
    """Return the content token required by V2 path-backed payload fields."""
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


# `request_artifact_id` is re-exported from production, not reimplemented here.
# A test copy of the guard string is a test that agrees with itself: the whole
# defect these tests exist to catch is Core and its callers deriving the id
# differently.
__all__ = [
    "as_he_sees",
    "approved_v2_call",
    "approved_v2_cli",
    "approved_v2_envelope",
    "file_sha256",
    "kept_privately",
    "request_artifact_id",
    "run_v2_capability",
]


def saves(root: Path) -> set[str]:
    """Every save there is proof of: receipts of the public ones, diary entries of the private ones."""
    from learning_os.adapters.obsidian_chat_core import receipt_index

    return set(receipt_index(root)[0]) | {entry["op_id"] for entry in kept_privately(root)}


def kept_privately(root: Path) -> list[dict]:
    """The entries his private diary holds, oldest first. Saves about him end here (ADR-038)."""
    return DiaryStore(root).read_batches()


def as_he_sees(root: Path):
    """The library with his private part laid over the plan."""
    return load_joined(root)


def approved_v2_envelope(
    root: Path,
    *,
    capability: str,
    payload: dict,
    artifact_ids: list[str] | tuple[str, ...],
    idempotency_key: str,
    expected_snapshot: str | None = None,
) -> dict:
    envelope = {
        "schema_version": 2,
        "request_id": f"request-{idempotency_key}",
        "idempotency_key": idempotency_key,
        "capability": capability,
        "channel": "operator",
        "expected_snapshot": (
            expected_snapshot
            if expected_snapshot is not None
            else f"sha256:{canonical_fingerprint(root)}"
        ),
        "expected_revisions": {
            artifact_id: artifact_revision(root, artifact_id)
            for artifact_id in artifact_ids
        },
        "approval": {
            "kind": "operator-approval",
            "subject_sha256": "sha256:" + "0" * 64,
        },
        "payload": payload,
    }
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    # The test-side operator asserts its review exactly as the sealer
    # carries a check record's: a digest over the checked payload,
    # snapshot and revisions (plus current material, where bound).
    # Production's per-payload rule decides, so a write that replaces only
    # in one mode (`stage.note.write` with `replace`) is reviewed too.
    from learning_os.adapters.study_policies import requires_reviewed_seal
    from learning_os.app.gateway import issue_review_evidence

    if requires_reviewed_seal(capability, payload):
        observed = None
        if capability in ("module.plan.import", "unit.plan.revise"):
            from learning_os.app.handlers.plan import (
                observed_material_for_payload,
            )

            fragment, problems = observed_material_for_payload(
                root, capability, payload)
            if not problems and fragment is not None:
                observed = fragment.get("observed_material")
        envelope["review"] = issue_review_evidence(
            root, capability, payload, envelope["expected_snapshot"],
            envelope["expected_revisions"], observed)
    return envelope


def run_v2_capability(root: Path, envelope: dict, *, ingress_command: str | None = None):
    command = ingress_command or ("ui-capability" if envelope.get("channel") == "ui" else "capability")
    return subprocess.run(
        [
            sys.executable,
            str(LOS),
            "--root",
            str(root),
            command,
            envelope["capability"],
            "--payload-file",
            "-",
        ],
        input=json.dumps(envelope),
        capture_output=True,
        text=True,
        timeout=120,
    )


def approved_v2_call(
    root: Path,
    *,
    capability: str,
    payload: dict,
    artifact_ids: list[str] | tuple[str, ...],
    idempotency_key: str,
    expected_snapshot: str | None = None,
):
    return run_v2_capability(
        root,
        approved_v2_envelope(
            root,
            capability=capability,
            payload=payload,
            artifact_ids=artifact_ids,
            idempotency_key=idempotency_key,
            expected_snapshot=expected_snapshot,
        ),
    )


def approved_v2_cli(
    root: Path,
    *cli_args: str,
    artifact_ids: list[str] | tuple[str, ...],
    idempotency_key: str,
    expected_snapshot: str | None = None,
):
    """Exercise one normal CLI-shaped gesture through its declared V2 gateway.

    Tests keep their readable command-line examples while the production rule
    remains absolute: the handler is reached only after a content-bound V2
    envelope.  Approval flags and concurrency flags are envelope authority and
    therefore never duplicated in the payload.
    """
    import los

    if not cli_args:
        raise ValueError("a CLI command is required")
    command = cli_args[0]
    parser = los.build_parser()
    commands = subparsers(parser)
    command_parser = commands.get(command)
    if command_parser is None:
        raise ValueError(f"unknown CLI command: {command}")
    parsed = parser.parse_args(["--root", str(root), *cli_args])
    payload: dict = {}
    for action in payload_fields(command_parser):
        if action.dest == "approve":
            continue
        value = getattr(parsed, action.dest)
        if action.option_strings and value == action.default:
            continue
        payload[action.dest] = value

    matches = [
        definition.name
        for definition in command_definitions(root).values()
        if definition.cli_command == command
    ]
    if len(matches) != 1:
        raise ValueError(
            f"CLI command {command!r} resolves {len(matches)} public capabilities"
        )
    return approved_v2_call(
        root,
        capability=matches[0],
        payload=payload,
        artifact_ids=artifact_ids,
        idempotency_key=idempotency_key,
        expected_snapshot=expected_snapshot,
    )
