"""Admission and settlement of proposals in the Obsidian chat controller."""

from __future__ import annotations

import difflib
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import cast
from uuid import uuid4

from learning_os.adapters.obsidian_chat_core import (
    ChatMap,
    ChatRefusal,
    ChatRequest,
    Scope,
    chat_event,
    chat_lock,
    core_settlement_state,
    gateway_result,
    matching_receipt,
    named_ids,
    normalize_user_message,
    parse_capability_hint,
    read_verified_private_file,
    remove_private_file,
    require_private_directory,
    result_error,
    run_core,
    sandbox_markers_present,
    save_map,
    utc_now,
    write_new_private,
    write_private,
)
from learning_os.adapters.obsidian_chat_provider import (
    CODEX_PROVIDER,
    ChatProvider,
    provider_gateway_channel,
    provider_request_id_prefix,
)
from learning_os.adapters.obsidian_chat_research import (
    WORKSPACE_CONFLICT_PREFIX,
    WORKSPACE_MSG_RE,
)
from learning_os.app.check import check_refusal_message
from learning_os.app.handlers.notes import RESERVED_ROLES
from learning_os.app.handlers.research import prepare_capture_items
from learning_os.app.note_claim_admission import resolve_claim_drafts
from learning_os.app.pipeline import preview_registered_operation
from learning_os.derive.learning_runtime import read_stage_results
from learning_os.domain.codes import REVISION_CONFLICT, STALE_SNAPSHOT
from learning_os.domain.failures import (
    IdempotencyConflict,
    NotFound,
    OutOfScope,
    StaleSnapshot,
    ValidationFailed,
    WriteRefused,
)
from learning_os.domain.note_claims import EDITABLE_CLAIM_ROLES
from learning_os.domain.vocabulary import FRONTMATTER_RE
from learning_os.store import observations
from learning_os.store.contracts.json_schema import load_standalone_validator
from learning_os.store.contracts.write_scopes import path_segment, write_target
from learning_os.store.loader import LoaderError, load_repo, parse_frontmatter
from learning_os.store.materials.research_store import (
    ResearchStore,
    ResearchStoreError,
    read_research_delegation,
)
from learning_os.store.private_journal import canonical_json_bytes

ALLOWLIST = frozenset({
    "stage.progress.update",
    "learner.stage-result.append",
    "stage.note.write",
    "research.capture",
    "note.create",
})
_PUBLISH_CAPABILITIES = frozenset({"note.create"})
_NOTES_PREFIX = Path("knowledge/notes")
_SCHEMAS = Path(__file__).with_suffix("")
_HINTS = {"stage-progress": "stage.progress.update", "stage-note": "stage.note.write",
          "stage-result": "learner.stage-result.append"}
_PROPOSAL_ID = re.compile(r"prop-[a-f0-9]{8}-[1-9][0-9]*-[a-f0-9]{8}")
_APPROVALS = frozenset({"yes", "ja", "approve", "apply"})
_PUBLISH_WORDS = frozenset({"publish"})
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_REPLY = re.compile(r"(?:yes|ja) ([a-hj-np-z2-9]{4})")
_CODE_ATTEMPT = re.compile(r"(?:yes|ja|approve|apply) [a-z0-9]{4}")
_PUBLISH_REPLY = re.compile(r"publish ([a-hj-np-z2-9]{4})")
_PUBLISH_ATTEMPT = re.compile(r"publish [a-z0-9]{4}")
_REJECTIONS = frozenset({"no", "nein"})
_UNSETTLED = frozenset({"approved", "submitting"})
_PREVIEW_STATES = frozenset({"checked", "presented"})
_NON_TERMINAL_PROPOSAL_STATES = frozenset({
    "drafted", "validated", "checked", "presented", "approved", "submitting",
})
_TERMINAL_PROPOSAL_STATES = frozenset({
    "committed", "failed", "stale", "rejected", "lapsed", "superseded", "conflict", "reset",
})
_MAX_APPROVAL_MESSAGE_BYTES = 65_536
_SHA256_TOKEN_RE = re.compile(r"sha256:[a-f0-9]{64}")
_PROPOSAL_ARTIFACT_RE = re.compile(
    r"^(prop-[a-f0-9]{8}-[1-9][0-9]*-[a-f0-9]{8})\.(?:body\.md|payload\.json|check\.json|envelope\.json)$"
)
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
_NEGATED_PUBLISH_RE = re.compile(
    r"\b(?:do\s+not|don't|never|without|avoid)\b[^.!?\n]{0,30}\b(?:publish|publishing|make\s+public|canonical|public\s+note)\b"
    r"|\bnot\s+(?:to\s+)?(?:publish|public|canonical)\b",
    re.IGNORECASE,
)
_EXPLICIT_PUBLISH_RE = re.compile(
    r"\bpublish(?:ing|ed)?\b"
    r"|\bcanonical\s+(?:public\s+)?notes?\b"
    r"|\bpublic\s+(?:canonical\s+)?notes?\b"
    r"|\bdurable\s+notes?\b"
    r"|\b(?:canonical|public)\s+knowledge\s+base\b"
    r"|\bknowledge/notes/"
    r"|\bnote\.create\b"
    r"|\b(?:veröffentlichen|veroeffentlichen|kanonische?\s+notiz)\b",
    re.IGNORECASE,
)


@dataclass
class Proposal:
    proposal_id: str
    chat_key: str
    chat_id: str
    vault_path: str
    turn: int
    capability: str
    payload: dict[str, object]
    payload_sha256: str
    state: str = "drafted"
    history: list[dict[str, str]] = field(default_factory=list)
    expected_snapshot: str | None = None
    check_sha256: str | None = None
    envelope_sha256: str | None = None
    preview_sha256: str | None = None
    code_sha256: str | None = None
    receipt: dict[str, object] | None = None
    error: str | None = None
    request_id_prefix: str = ""
    gateway_channel: str = "codex"
    schema: str = "learningos-chat-proposal/1"

    @property
    def key(self) -> str:
        return "chat-" + self.proposal_id

    @property
    def request_id(self) -> str:
        return f"{self.request_id_prefix}request-{self.key}"

    def file(self, state_dir: Path, suffix: str) -> Path:
        tag = f".{suffix}" if suffix != "state" else ""
        return state_dir / "proposals" / path_segment(f"{self.proposal_id}{tag}.json")

    def body_file(self, state_dir: Path) -> Path:
        return state_dir / "proposals" / path_segment(f"{self.proposal_id}.body.md")

    def save(self, state_dir: Path, state: str) -> None:
        self.state = state
        self.history.append({"state": state, "at": utc_now()})
        write_private(self.file(state_dir, "state"), _json_bytes(asdict(self)))
        if state in _TERMINAL_PROPOSAL_STATES:
            cleanup_proposal_artifacts(state_dir, self.proposal_id)


def cleanup_proposal_artifacts(state_dir: Path, proposal_id: str) -> int:
    """Remove staging artifacts (never the proposal state file) for ``proposal_id``."""
    if not _PROPOSAL_ID.fullmatch(proposal_id):
        return 0
    proposals_dir = state_dir / "proposals"
    if proposals_dir.is_symlink() or not proposals_dir.is_dir():
        return 0
    removed = 0
    for suffix in ("payload.json", "check.json", "envelope.json", "body.md"):
        if remove_private_file(proposals_dir / path_segment(f"{proposal_id}.{suffix}")):
            removed += 1
    return removed


def sweep_stale_proposal_artifacts(state_dir: Path, current_key: str) -> int:
    """Sweep orphaned or terminal proposal staging artifacts while keeping active/unsettled ones."""
    proposals_dir = state_dir / "proposals"
    if proposals_dir.is_symlink() or not proposals_dir.is_dir():
        return 0
    removed = 0
    for entry in sorted(proposals_dir.iterdir()):
        match = _PROPOSAL_ARTIFACT_RE.fullmatch(entry.name)
        if match is None:
            continue
        pid = match.group(1)
        state_path = proposals_dir / path_segment(f"{pid}.json")
        if not state_path.exists() and not state_path.is_symlink():
            if remove_private_file(entry):
                removed += 1
            continue
        proposal = load_proposal(state_dir, pid)
        if proposal is None or proposal.state in _NON_TERMINAL_PROPOSAL_STATES:
            continue
        if proposal.state not in _TERMINAL_PROPOSAL_STATES:
            continue
        if proposal.chat_key == current_key:
            if remove_private_file(entry):
                removed += 1
            continue
        try:
            with chat_lock(state_dir, proposal.chat_key):
                locked = load_proposal(state_dir, pid)
                if locked is not None and locked.state in _TERMINAL_PROPOSAL_STATES:
                    if remove_private_file(entry):
                        removed += 1
        except ChatRefusal:
            continue
    return removed


def _json_bytes(data: object) -> bytes:
    return (json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n").encode()


def _sha(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


@dataclass(frozen=True)
class ValidatedProposal:
    capability: str
    payload: dict[str, object]
    payload_sha256: str
    unit_id: str | None = None
    stage_id: str | None = None
    preflight: dict[str, object] | None = None


def decode_answer(
    raw: str, *, provider: ChatProvider = CODEX_PROVIDER,
) -> tuple[str, object]:
    return provider.normalize_answer(raw)


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate proposal field: {key}")
        result[key] = value
    return result


def _has_disallowed_file_or_ref(value: object) -> bool:
    if isinstance(value, str):
        return value.startswith("@")
    if isinstance(value, list):
        return any(_has_disallowed_file_or_ref(item) for item in value)
    if isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str) and (k.endswith("_file") or _has_disallowed_file_or_ref(v)):
                return True
    return False


def _validate_research_capture_proposal(
    root: Path,
    payload: dict[str, object],
    scope: Scope,
    raw_input: str,
) -> ValidatedProposal:
    if scope.ambiguities:
        conflict = next((a for a in scope.ambiguities if a.startswith(WORKSPACE_CONFLICT_PREFIX)), None)
        if conflict is not None:
            raise ChatRefusal(f"Resolve the ambiguous study scope first: {conflict}")
        raise ChatRefusal("Resolve the ambiguous study scope first.")
    msg_workspaces = sorted({m.group(1) for m in WORKSPACE_MSG_RE.finditer(raw_input)})
    if len(msg_workspaces) > 1:
        raise ChatRefusal(f"{WORKSPACE_CONFLICT_PREFIX} {', '.join(msg_workspaces)}.")
    msg_ws = msg_workspaces[0] if len(msg_workspaces) == 1 else None
    if msg_ws is not None and scope.workspace_id is not None and msg_ws != scope.workspace_id:
        raise ChatRefusal("The research observation targets a different workspace than the resolved scope.")
    effective_ws = scope.workspace_id if scope.workspace_id is not None else msg_ws
    if effective_ws is None:
        delegation, _, err_kind, err_msg = read_research_delegation(
            root, channel="operator", now=observations.now(),
        )
        if err_kind == "inactive":
            raise ChatRefusal(err_msg or "Research delegation is inactive.")
        if err_kind is None and delegation is not None:
            allowed = sorted(set(cast("list[str]", delegation["allowed_workspaces"])))
            if len(allowed) == 1:
                effective_ws = allowed[0]
            elif len(allowed) > 1:
                raise ChatRefusal(
                    "Multiple research workspaces are delegated; name one workspace in your message "
                    "or open a file under work/active/<workspace-id>/ before capturing."
                )
    if effective_ws is None:
        raise ChatRefusal(
            "Specify an active delegated workspace by naming it in your message or opening a file "
            "under work/active/<workspace-id>/ before capturing."
        )

    raw_items = (
        [dict(cast("Mapping[str, object]", item)) for item in cast("list[object]", payload["items"])]
        if "items" in payload
        else [dict(payload)]
    )
    for item in raw_items:
        item_ws = item.get("workspace_id")
        if item_ws is not None and item_ws != effective_ws:
            raise ChatRefusal("The research observation targets a different workspace than the resolved scope.")
        item["workspace_id"] = effective_ws

    ws_filter = {effective_ws}
    try:
        preflight = prepare_capture_items(
            root,
            {"items": raw_items},
            repo=load_repo(root),
            channel="operator",
            allowed_workspace_filter=ws_filter,
        )
    except (
        WriteRefused,
        NotFound,
        OutOfScope,
        ValidationFailed,
        StaleSnapshot,
        IdempotencyConflict,
        ResearchStoreError,
    ) as exc:
        raise ChatRefusal(str(exc)) from exc

    return ValidatedProposal(
        "research.capture",
        dict(cast("Mapping[str, object]", preflight["pinned_draft"])),
        str(preflight["payload_sha256"]),
        preflight=preflight,
    )


def _has_explicit_publication_intent(raw_input: str) -> bool:
    return bool(_EXPLICIT_PUBLISH_RE.search(raw_input)) and _NEGATED_PUBLISH_RE.search(raw_input) is None


def _validate_note_create_proposal(
    payload: dict[str, object],
    scope: Scope,
    raw_input: str,
) -> ValidatedProposal:
    if scope.ambiguities:
        raise ChatRefusal("Resolve the ambiguous study scope first.")
    if not _has_explicit_publication_intent(raw_input):
        raise ChatRefusal(
            "Canonical notes stay private in R1 by default. "
            "Ask explicitly to publish a canonical public note before creating one."
        )
    note = dict(cast("Mapping[str, object]", payload["note"]))
    body = str(payload["body"])
    if not body.strip():
        raise ChatRefusal("The note body cannot be empty.")
    if FRONTMATTER_RE.match(body):
        raise ChatRefusal("The note body cannot include frontmatter; provide markdown body content only.")
    note_id = str(note["id"])
    title = str(note["title"])
    if not title.strip():
        raise ChatRefusal("New canonical notes require a non-blank title.")
    rel = Path(str(note["path"]))
    if rel.is_absolute() or ".." in rel.parts or rel.suffix != ".md" or rel.stem != note_id:
        raise ChatRefusal("The note path must match knowledge/notes/.../<note-id>.md.")
    try:
        rel.relative_to(_NOTES_PREFIX)
    except ValueError as exc:
        raise ChatRefusal("The note path must stay inside knowledge/notes/.") from exc
    role = str(note.get("role", "synthesis"))
    if role in RESERVED_ROLES:
        raise ChatRefusal(f"Role {role!r} keeps its dedicated capability; use {RESERVED_ROLES[role]}.")
    if note.get("claims") is not None and role not in EDITABLE_CLAIM_ROLES:
        raise ChatRefusal(
            f"Role {role!r} cannot own claims (allowed: {', '.join(sorted(EDITABLE_CLAIM_ROLES))})."
        )
    supersedes = cast("list[str]", note.get("supersedes") or [])
    if note_id in supersedes:
        raise ChatRefusal("A note cannot supersede itself.")
    return ValidatedProposal("note.create", payload, _sha(_json_bytes(payload)))


def validate_proposal(root: Path, proposed: object, scope: Scope, raw_input: str) -> ValidatedProposal:
    if not isinstance(proposed, dict):
        raise ChatRefusal("The proposal format is invalid.")
    capability = proposed.get("capability")
    if not isinstance(capability, str) or capability not in ALLOWLIST:
        raise ChatRefusal("That change is outside the chat's supported capabilities.")
    raw = proposed.get("payload_json")
    if not isinstance(raw, str):
        raise ChatRefusal("The proposal is missing its payload.")
    try:
        if len(raw.encode()) > 65_536:
            raise ChatRefusal("The proposal payload exceeds 64 KB.")
        payload = json.loads(raw, object_pairs_hook=_unique_pairs)
    except (ValueError, RecursionError) as exc:
        raise ChatRefusal("The proposal payload is malformed.") from exc
    if not isinstance(payload, dict):
        raise ChatRefusal("The proposal payload must be an object.")
    if (
        any(key.endswith(("_file", "_sha256")) or (isinstance(value, str) and value.startswith("@"))
            for key, value in payload.items())
        or _has_disallowed_file_or_ref(payload)
    ):
        raise ChatRefusal("The proposal must use inline values for supported fields.")
    schema_path = _SCHEMAS / f"{capability}.schema.json"
    if not schema_path.is_file():
        raise ChatRefusal("The proposal schema is unavailable.")
    validator = load_standalone_validator(schema_path)
    error = next(validator.iter_errors(payload), None)
    if error is not None:
        field_name = ".".join(str(part) for part in error.absolute_path) or "payload"
        raise ChatRefusal(f"The proposal has an invalid {field_name} field.")

    if capability == "research.capture":
        return _validate_research_capture_proposal(root, payload, scope, raw_input)
    if capability == "note.create":
        return _validate_note_create_proposal(payload, scope, raw_input)

    if scope.ambiguities:
        raise ChatRefusal("Resolve the ambiguous study scope first.")
    is_result = capability == "learner.stage-result.append"
    unit_id = str(payload["unit" if is_result else "unit_id"])
    stage_id = str(payload["stage" if is_result else "stage_id"])
    explicit = named_ids(raw_input)
    if (unit_id != scope.unit_id and unit_id not in explicit
            or stage_id != scope.stage_id and stage_id not in explicit):
        raise ChatRefusal("Name the unit and stage in your message or open the stage's working note.")
    hint = parse_capability_hint(raw_input)
    if hint and (_HINTS.get(hint.action) != capability or hint.unit != unit_id
                 or (hint.stage is not None and hint.stage != stage_id)):
        raise ChatRefusal("The proposal does not match your marker.")

    repo = load_repo(root)
    unit = repo.units.get(unit_id)
    current = repo.study_maps.get(unit.data.get("current_study_map") or "") if unit else None
    if (unit is None or current is None or current.unit_id != unit_id
            or current.module_id != unit.module_id
            or not any(row.get("id") == stage_id for row in current.data.get("stages", []))):
        raise ChatRefusal("The stage is missing from the unit's current study map.")
    if scope.module_id is not None and unit.module_id != scope.module_id:
        raise ChatRefusal("The proposal targets a unit outside the resolved module scope.")
    if scope.unit_id is not None and unit_id != scope.unit_id:
        raise ChatRefusal("The proposal targets a different unit than the resolved study scope.")
    if scope.stage_id is not None and stage_id != scope.stage_id:
        raise ChatRefusal("The proposal targets a different stage than the resolved study scope.")
    if hint and hint.module != unit.module_id:
        raise ChatRefusal("The proposal does not match your marker.")
    if is_result:
        candidates = sorted(
            name for name, workspace in repo.workspaces.items()
            if not workspace.archived and workspace.status == "active"
            and (unit.module_id in workspace.meta.get("module_ids", [])
                 or unit_id in workspace.meta.get("unit_ids", []))
        )
        named = set(re.findall(r"(?<![a-zA-Z0-9-])workspace-[a-z0-9-]+", raw_input))
        if named:
            candidates = [name for name in candidates if name in named]
        if len(candidates) != 1:
            raise ChatRefusal("Choose one active workspace for this stage. Candidates: "
                              + (", ".join(candidates) or "none"))
        payload["workspace"] = candidates[0]
    return ValidatedProposal(capability, payload, _sha(_json_bytes(payload)),
                             unit_id, stage_id)


def _read_record(path: Path) -> dict[str, object]:
    if path.is_symlink():
        raise ValueError("unexpected symlink in saved chat state")
    record = json.loads(path.read_bytes())
    if not isinstance(record, dict):
        raise ValueError("expected a chat record")
    return record


def load_proposal(state_dir: Path, proposal_id: str) -> Proposal | None:
    if not _PROPOSAL_ID.fullmatch(proposal_id):
        return None
    try:
        path = state_dir / "proposals" / path_segment(f"{proposal_id}.json")
        raw = _read_record(path)
        proposal = Proposal(**raw)  # type: ignore[arg-type]
        if (
            proposal.schema != "learningos-chat-proposal/1" or proposal.proposal_id != proposal_id
            or proposal.capability not in ALLOWLIST or not isinstance(proposal.chat_id, str)
            or not isinstance(proposal.vault_path, str) or not isinstance(proposal.payload, dict)
            or not isinstance(proposal.request_id_prefix, str)
            or proposal.gateway_channel != "codex"
            or len(proposal.request_id) > 128
            or _REQUEST_ID_RE.fullmatch(proposal.request_id) is None
            or proposal.payload_sha256 != _sha(_json_bytes(proposal.payload))
        ):
            return None
        key = hashlib.sha256(f"{proposal.vault_path}\0{proposal.chat_id}".encode()).hexdigest()
        return proposal if proposal.chat_key == key else None
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def _render_note_create_preview(
    root: Path,
    proposal: Proposal,
    provider: ChatProvider,
    result_payload: Mapping[str, object],
    result_writes: Mapping[Path, object],
    record: Mapping[str, object],
) -> str:
    """Render complete, non-truncated preview for canonical public-intended note creation."""
    note_rel = str(result_payload.get("note_path") or "")
    dest_path = root / note_rel
    raw_written = result_writes.get(dest_path)
    if isinstance(raw_written, bytes):
        rendered_text = raw_written.decode("utf-8")
    elif isinstance(raw_written, str):
        rendered_text = raw_written
    else:
        raise ChatRefusal("The checked canonical note content was unavailable.")
    meta, body_text = parse_frontmatter(rendered_text, dest_path)

    lines = [
        "Create canonical public-intended note",
        f"Destination: {note_rel} (local working tree canonical public-intended note; rough, unreviewed; NOT committed or pushed to GitHub)",
        (
            f"Provenance: agent-drafted (obsidian-chat:{provider.name}), operator-published "
            f"(authorship={meta.get('authorship', 'operator-drafted')}, "
            f"semantic_review={meta.get('semantic_review', 'unreviewed')})"
        ),
        (
            f"Metadata: id={meta.get('id')} · title={meta.get('title')} · role={meta.get('role')} · "
            f"state={meta.get('state')} · created={meta.get('created')}"
        ),
    ]
    for field_name, label in (
        ("concepts", "Concepts"),
        ("sources", "Sources"),
        ("contexts", "Contexts"),
        ("supersedes", "Supersedes"),
    ):
        vals = meta.get(field_name)
        if isinstance(vals, list) and vals:
            lines.append(f"{label}: {', '.join(str(v) for v in vals)}")
    deprecated = result_payload.get("deprecated")
    if isinstance(deprecated, list) and deprecated:
        lines.append(f"Deprecates notes: {', '.join(str(p) for p in deprecated)}")

    claim_refs = meta.get("claim_refs")
    if isinstance(claim_refs, list) and claim_refs:
        lines.append(f"Claim relationships ({len(claim_refs)}):")
        for ref in claim_refs:
            if not isinstance(ref, Mapping):
                continue
            lines.append(
                f"  - {ref.get('relation')} -> {ref.get('note_id')}#{ref.get('claim_id')} "
                f"(source_rev={ref.get('source_note_revision')}, claim_sha256={ref.get('claim_sha256')})"
            )

    claims = meta.get("claims")
    if isinstance(claims, list) and claims:
        lines.append(f"Claims ({len(claims)}):")
        for idx, claim in enumerate(claims, start=1):
            if not isinstance(claim, Mapping):
                continue
            assessments = claim.get("assessments")
            a_count = len(assessments) if isinstance(assessments, list) else 0
            lines.append(
                f"  Claim {idx}: {claim.get('claim_id')} · sha256:{str(claim.get('claim_sha256') or '')[:16]}… · "
                f"assessments={a_count or 'none (human review remains in UI)'}"
            )
            lines.append(f"    Statement: {claim.get('statement')}")
            conds = claim.get("conditions")
            if isinstance(conds, Mapping) and conds:
                lines.append(f"    Conditions: {json.dumps(conds, sort_keys=True, ensure_ascii=False)}")
            else:
                lines.append("    Conditions: (none)")
            lines.append(f"    Limitations: {claim.get('limitations') or '(none)'}")
            sup_claim = claim.get("supersedes_claim")
            if isinstance(sup_claim, Mapping):
                lines.append(
                    f"    Supersedes claim: {json.dumps(sup_claim, sort_keys=True, ensure_ascii=False)}"
                )
            anchors = claim.get("evidence_anchors")
            if isinstance(anchors, list):
                for a_idx, anchor in enumerate(anchors, start=1):
                    if not isinstance(anchor, Mapping):
                        continue
                    ver = cast("Mapping[str, object]", anchor.get("admission_verification") or {})
                    lines.append(
                        f"    Anchor {a_idx}: {anchor.get('source_id')} · {anchor.get('material_relpath')} "
                        f"(sha256:{str(anchor.get('material_sha256') or '')[:16]}…, id={anchor.get('anchor_id')}, "
                        f"check={ver.get('status')} via {ver.get('extractor')})"
                    )
                    lines.append(
                        f"      Type={anchor.get('evidence_type')} "
                        f"Locator={json.dumps(anchor.get('locator') or {}, sort_keys=True, ensure_ascii=False)}"
                    )
                    ev_obj = dict(cast("Mapping[str, object]", anchor.get("evidence") or {}))
                    ev_obj.pop("quote_sha256", None)
                    lines.append(
                        f"      Evidence: {json.dumps(ev_obj, sort_keys=True, ensure_ascii=False)}"
                    )

    body_lines = body_text.splitlines()
    lines.append(
        f"Body artifact: {proposal.proposal_id}.body.md ({proposal.payload.get('body_file_sha256')})"
    )
    lines.append(f"Note body ({len(body_lines)} lines):")
    lines.extend(body_lines)

    writes = record.get("writes")
    warnings = record.get("warnings_delta")
    paths = [str(path) for path in writes] if isinstance(writes, list) else []
    warning_count = len(warnings) if isinstance(warnings, (list, dict)) else 0
    lines.append(
        f"Core check: passed · writes {len(paths)} files: {', '.join(paths)} · "
        f"new warnings: {warning_count or 'none'} · uncommitted (not pushed to GitHub)"
    )
    return "\n".join(lines)


def render_preview(
    root: Path,
    proposal: Proposal,
    validated: ValidatedProposal,
    record: dict[str, object],
    *,
    provider: ChatProvider = CODEX_PROVIDER,
) -> str:
    snapshot = record.get("expected_snapshot")
    if not isinstance(snapshot, str):
        raise ChatRefusal("Core did not return a checked snapshot.")
    capability = proposal.capability
    result_payload, result_writes = preview_registered_operation(
        root,
        capability,
        proposal.payload,
        request_id=proposal.request_id,
        idempotency_key=proposal.key,
        channel=proposal.gateway_channel,
        approval_kind="operator-approval",
        snapshot=snapshot,
        expected_revisions=record.get("expected_revisions", {}),
    )
    if capability == "note.create":
        return _render_note_create_preview(root, proposal, provider, result_payload, result_writes, record)
    assert validated.unit_id is not None and validated.stage_id is not None
    repo = load_repo(root)
    unit = repo.units[validated.unit_id]
    study_map = repo.study_maps[unit.data["current_study_map"]]
    stage = next(row for row in study_map.data["stages"] if row["id"] == validated.stage_id)
    stage_title = f"Stage: {stage.get('title', validated.stage_id)} ({validated.stage_id})"
    unit_title = f"Unit: {unit.data.get('title', unit.id)} ({unit.id})"
    if capability == "stage.progress.update":
        after = result_payload
        before_progress = stage.get("progress") or {}
        progress = after.get("progress")
        after_progress = progress if isinstance(progress, dict) else {}
        fields = (
            ("stage status", stage.get("status"), after.get("status")),
            ("current stage", study_map.data.get("current_stage"), after.get("current_stage")),
            ("map status", study_map.data.get("status"), after.get("map_status")),
            ("progress summary", before_progress.get("summary"), after_progress.get("summary")),
            ("progress next", before_progress.get("next"), after_progress.get("next")),
        )
        lines = ["Record stage progress", unit_title, stage_title]
        lines.extend(f"{label:<18}{before or '(none)'} → {after_value or '(none)'}"
                     for label, before, after_value in fields)
    elif capability == "learner.stage-result.append":
        count = sum(row.get("unit") == unit.id and row.get("stage") == validated.stage_id
                    for row in read_stage_results(repo))
        lines = ["Record a result", unit_title, stage_title]
        lines.extend(f"{key.title()}: {proposal.payload[key]}" for key in
                     ("workspace", "activity", "result", "assistance", "note") if key in proposal.payload)
        lines.append(f"Results already recorded for this stage: {count}")
    else:
        working_note, _ = write_target(root, str(stage.get("working_note", "")))
        exists = working_note.is_file()
        old = working_note.read_text(encoding="utf-8") if exists else ""
        new = result_writes.get(working_note)
        if not isinstance(new, str):
            raise ChatRefusal("The checked note body was unavailable.")
        label = working_note.relative_to(root).as_posix()
        if not exists:
            lines = [f"Create stage note {label}", *new.splitlines()]
        elif proposal.payload.get("replace"):
            diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), n=2, lineterm=""))
            lines = [f"Replace stage note {label}", *diff]
            rendered_lines = "\n".join(lines).splitlines()
            if len(diff) > 60 or len(rendered_lines) > 78:
                raise ChatRefusal(
                    "The replacement diff is too large to inspect completely in chat. "
                    "Use the Review workflow instead."
                )
        else:
            lines = [f"Append to stage note {label}", *old.splitlines()[-3:]]
            lines.extend("+ " + line for line in new[len(old):].splitlines())
    body = "\n".join(lines).splitlines()
    writes = record.get("writes")
    warnings = record.get("warnings_delta")
    paths = [str(path) for path in writes] if isinstance(writes, list) else []
    warning_count = len(warnings) if isinstance(warnings, (list, dict)) else 0
    body.append(f"Core check: passed · writes {len(paths)} files: {', '.join(paths)} · "
                f"new warnings: {warning_count or 'none'}")
    return "\n".join(body)


def _render_research_capture_preview(
    proposal: Proposal,
    preflight: Mapping[str, object],
) -> str:
    """Render complete, non-truncated evidence-bound preview for R1 research capture."""
    preview_items = cast("list[Mapping[str, object]]", preflight["preview_items"])
    lines = [
        f"Capture private research observation(s) (R1, {len(preview_items)} item(s))",
        "Destination: Private research memory (R1; remains unpromoted and unchecked)",
    ]
    for idx, row in enumerate(preview_items, start=1):
        meta = cast("Mapping[str, object]", row.get("caller_metadata") or {})
        lines.append(
            f"Item {idx}: workspace={row['workspace_id']} · provenance=agent-drafted "
            f"({meta.get('agent_label', 'obsidian-chat')}), operator-approved ({meta.get('task_ref', proposal.proposal_id)})"
        )
        lines.append(f"  Statement: {row['statement']}")
        lines.append(f"  Limitations: {row['limitations'] or '(none)'}")
        conditions = cast("Mapping[str, object]", row.get("conditions") or {})
        if conditions:
            lines.append(f"  Conditions: {json.dumps(conditions, sort_keys=True, ensure_ascii=False)}")
        concepts = cast("list[str]", row.get("concepts") or [])
        lines.append(f"  Concepts: {', '.join(concepts) if concepts else '(none)'}")
        if row.get("supersedes"):
            lines.append(f"  Supersedes: {row['supersedes']}")
        for a_idx, anchor in enumerate(cast("list[Mapping[str, object]]", row["anchors"]), start=1):
            lines.append(
                f"  Anchor {a_idx}: {anchor['source_id']} · {anchor['material_relpath']} "
                f"(sha256:{str(anchor['material_sha256'])[:16]}…, manifest={anchor['manifest_status']}, "
                f"check={anchor['status']} via {anchor['extractor']})"
            )
            lines.append(
                f"    Type={anchor['evidence_type']} Locator={json.dumps(anchor['locator'], sort_keys=True, ensure_ascii=False)}"
            )
            ev_obj = dict(cast("Mapping[str, object]", anchor["evidence"]))
            ev_obj.pop("quote_sha256", None)
            lines.append(
                f"    Evidence: {json.dumps(ev_obj, sort_keys=True, ensure_ascii=False)}"
            )
    lines.append(
        "Core preflight: passed · writes private R1 store (zero canonical repo files) · "
        f"payload sha256:{_research_payload_sha256(proposal.payload)[:16]}…"
    )
    return "\n".join(lines)


def _research_payload_sha256(payload: Mapping[str, object]) -> str:
    items_obj = payload.get("items")
    if not isinstance(items_obj, list):
        raise ValueError("capture draft missing items list")
    return hashlib.sha256(canonical_json_bytes({"items": items_obj})).hexdigest()


def _check_and_seal_research_capture(
    root: Path,
    state_dir: Path,
    request: ChatRequest,
    chat: ChatMap,
    validated: ValidatedProposal,
    provider: ChatProvider,
) -> tuple[Proposal, str]:
    proposal_id = f"prop-{request.key[:8]}-{chat.turns}-{uuid4().hex[:8]}"
    base_items = [
        dict(cast("Mapping[str, object]", item))
        for item in cast("list[object]", validated.payload["items"])
    ]
    ws_filter = {str(item["workspace_id"]) for item in base_items}
    final_items: list[dict[str, object]] = []
    for item in base_items:
        stamped = dict(item)
        stamped["caller_metadata"] = {
            "agent_label": f"obsidian-chat:{provider.name}",
            "task_ref": f"proposal:{proposal_id}:operator-approved",
        }
        final_items.append(stamped)

    preflight = prepare_capture_items(
        root,
        {"items": final_items},
        repo=load_repo(root),
        channel="operator",
        allowed_workspace_filter=ws_filter,
    )
    pinned_draft = dict(cast("Mapping[str, object]", preflight["pinned_draft"]))
    proposal = Proposal(
        proposal_id,
        request.key,
        request.chat_id,
        str(root),
        chat.turns,
        validated.capability,
        pinned_draft,
        _sha(_json_bytes(pinned_draft)),
        expected_snapshot=str(preflight["delegation_sha256"]),
        request_id_prefix=provider_request_id_prefix(provider),
        gateway_channel=provider_gateway_channel(provider),
    )
    proposal.save(state_dir, "drafted")
    proposal.save(state_dir, "validated")
    try:
        payload_path = proposal.file(state_dir, "payload")
        write_new_private(payload_path, _json_bytes(proposal.payload))
        preview = _render_research_capture_preview(proposal, preflight)
        format_approval_message(proposal, preview, "AAAA")
        proposal.preview_sha256 = _sha(preview.encode())
        proposal.save(state_dir, "checked")
    except (ChatRefusal, WriteRefused, OSError, ValueError) as exc:
        proposal.error = str(exc)
        proposal.save(state_dir, "failed")
        raise ChatRefusal(proposal.error) from exc
    return proposal, preview


def _pin_note_create_material_hashes(
    root: Path,
    note_spec: dict[str, object],
) -> None:
    claims_obj = note_spec.get("claims")
    if not isinstance(claims_obj, list) or not claims_obj:
        return
    repo = load_repo(root)
    resolved_claims = resolve_claim_drafts(root, repo, None, claims_obj)
    pinned_claims: list[object] = []
    for c_idx, raw_claim in enumerate(claims_obj):
        if not isinstance(raw_claim, Mapping):
            pinned_claims.append(raw_claim)
            continue
        claim_copy = dict(raw_claim)
        raw_ev = claim_copy.get("evidence")
        resolved_anchors = cast("list[Mapping[str, object]]", resolved_claims[c_idx]["evidence_anchors"])
        if isinstance(raw_ev, list) and len(raw_ev) == len(resolved_anchors):
            pinned_ev: list[object] = []
            for a_idx, raw_anchor in enumerate(raw_ev):
                if isinstance(raw_anchor, Mapping):
                    anchor_copy = dict(raw_anchor)
                    anchor_copy.setdefault(
                        "expected_material_sha256",
                        str(resolved_anchors[a_idx]["material_sha256"]),
                    )
                    pinned_ev.append(anchor_copy)
                else:
                    pinned_ev.append(raw_anchor)
            claim_copy["evidence"] = pinned_ev
        pinned_claims.append(claim_copy)
    note_spec["claims"] = pinned_claims


def check_and_seal(
    root: Path,
    state_dir: Path,
    request: ChatRequest,
    chat: ChatMap,
    validated: ValidatedProposal,
    *,
    provider: ChatProvider = CODEX_PROVIDER,
) -> tuple[Proposal, str]:
    if sandbox_markers_present(dict(os.environ)):
        raise ChatRefusal("The chat controller must run outside the model sandbox.")
    if validated.capability == "research.capture":
        try:
            return _check_and_seal_research_capture(
                root, state_dir, request, chat, validated, provider,
            )
        except (
            WriteRefused,
            NotFound,
            OutOfScope,
            ValidationFailed,
            StaleSnapshot,
            IdempotencyConflict,
            ResearchStoreError,
        ) as exc:
            raise ChatRefusal(str(exc)) from exc
    proposal = Proposal(
        f"prop-{request.key[:8]}-{chat.turns}-{uuid4().hex[:8]}",
        request.key, request.chat_id, str(root), chat.turns, validated.capability,
        validated.payload, validated.payload_sha256,
        request_id_prefix=provider_request_id_prefix(provider),
        gateway_channel=provider_gateway_channel(provider),
    )
    if len(proposal.request_id) > 128 or _REQUEST_ID_RE.fullmatch(proposal.request_id) is None:
        raise ChatRefusal("The proposal request id is invalid.")
    proposal.save(state_dir, "drafted")
    proposal.save(state_dir, "validated")
    payload_path = proposal.file(state_dir, "payload")
    check_path = proposal.file(state_dir, "check")
    envelope_path = proposal.file(state_dir, "envelope")
    common = ["--request-id", proposal.request_id, "--channel", proposal.gateway_channel,
              "--approval-kind", "operator-approval"]
    try:
        if validated.capability == "note.create":
            body_bytes = str(validated.payload["body"]).encode("utf-8")
            body_path = proposal.body_file(state_dir)
            write_new_private(body_path, body_bytes)
            note_spec = dict(cast("Mapping[str, object]", validated.payload["note"]))
            _pin_note_create_material_hashes(root, note_spec)
            seal_payload: dict[str, object] = {
                "body_file": str(body_path),
                "body_file_sha256": _sha(body_bytes),
                "note": note_spec,
            }
            seal_sha = _sha(_json_bytes(seal_payload))
            proposal.payload = seal_payload
            proposal.payload_sha256 = seal_sha
            validated = replace(validated, payload=seal_payload, payload_sha256=seal_sha)
        write_new_private(payload_path, _json_bytes(validated.payload))
        checked = run_core(root, "seal_envelope.py", [
            "--capability", validated.capability, "--payload", f"@{payload_path}", "--key", proposal.key,
            *common, "--guards", "auto", "--check-out", str(check_path),
        ], timeout=120)
        if not check_path.is_file():
            raise ChatRefusal(checked.stderr.strip()[-1800:] or "Core returned no check record.")
        record = _read_record(check_path)
        if checked.returncode or record.get("ok") is not True:
            raise ChatRefusal(check_refusal_message(record))
        preview = render_preview(root, proposal, validated, record, provider=provider)
        format_approval_message(proposal, preview, "AAAA")
        sealed = run_core(root, "seal_envelope.py", [
            "--guards-from", str(check_path), *common, "--out", str(envelope_path),
        ], timeout=120)
        if sealed.returncode or envelope_path.is_symlink() or not envelope_path.is_file():
            raise ChatRefusal(sealed.stderr.strip()[-1800:] or "Core did not seal the checked change.")
        envelope_bytes = envelope_path.read_bytes()
        write_private(envelope_path, envelope_bytes)
        envelope = _read_record(envelope_path)
        snapshot = envelope.get("expected_snapshot")
        if (envelope.get("payload") != validated.payload or envelope.get("request_id") != proposal.request_id
                or envelope.get("idempotency_key") != proposal.key or not isinstance(snapshot, str)
                or snapshot != record.get("expected_snapshot")):
            raise ChatRefusal("The sealed envelope does not match the reviewed change.")
        proposal.check_sha256 = _sha(check_path.read_bytes())
        proposal.expected_snapshot = snapshot
        proposal.envelope_sha256 = _sha(envelope_bytes)
        proposal.preview_sha256 = _sha(preview.encode())
        proposal.save(state_dir, "checked")
    except (ChatRefusal, WriteRefused, LoaderError, OSError, ValueError, subprocess.SubprocessError) as exc:
        proposal.error = str(exc)
        proposal.save(state_dir, "failed")
        raise ChatRefusal(proposal.error) from exc
    return proposal, preview


def _safe_markdown_fence(preview: str) -> str:
    """Wrap ``preview`` in a fenced code block strictly longer than any contained backtick run."""
    max_run = max((len(match.group(0)) for match in re.finditer(r"`+", preview)), default=0)
    fence = "`" * max(3, max_run + 1)
    if preview.endswith("\n"):
        return f"{fence}text\n{preview}{fence}"
    return f"{fence}text\n{preview}\n{fence}"


def format_approval_message(proposal: Proposal, preview: str, code: str) -> str:
    """Format the lossless bounded approval message, refusing oversized previews."""
    is_publish = proposal.capability in _PUBLISH_CAPABILITIES
    action_line = (
        f"Reply `publish {code}` to create this public-intended note in the local LearningOS working tree "
        "(uncommitted; push to GitHub separately when ready), or `no` to drop it.\n"
        if is_publish
        else f"Reply `yes {code}` to apply this exact change, or `no` to drop it.\n"
    )
    output = ("\n\nLearningOS checked change\n\n"
              f"{_safe_markdown_fence(preview)}\n\n"
              f"{action_line}")
    encoded_len = len(output.encode("utf-8"))
    if encoded_len > _MAX_APPROVAL_MESSAGE_BYTES:
        raise ChatRefusal(
            f"The checked change preview exceeds the {_MAX_APPROVAL_MESSAGE_BYTES}-byte "
            f"chat message limit ({encoded_len} bytes) and cannot be displayed completely."
        )
    return output


def present(state_dir: Path, proposal: Proposal, preview: str) -> None:
    if proposal.state != "checked" or proposal.preview_sha256 != _sha(preview.encode()):
        raise ChatRefusal("The proposal preview changed before it could be shown.")
    code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
    output = format_approval_message(proposal, preview, code)
    if sys.stdout.write(output) != len(output):
        raise OSError("the checked preview was not fully written")
    sys.stdout.flush()
    try:
        fd = sys.stdout.fileno()
    except OSError:
        pass
    else:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.fsync(fd)
    proposal.code_sha256 = _sha(f"{proposal.proposal_id}\0{code}".encode())
    proposal.save(state_dir, "presented")


def _research_chat_session_id(chat_key: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "-", chat_key)[:58]
    return f"chat-{cleaned}" if len(cleaned) >= 1 else "chat-session"


def _submit_research_capture(root: Path, state_dir: Path, proposal: Proposal) -> None:
    try:
        expected_r1_sha = _research_payload_sha256(proposal.payload)
    except (ValueError, TypeError):
        proposal.error = "The trusted capture proposal payload is invalid."
        proposal.save(state_dir, "failed")
        return

    store = ResearchStore(root)
    pre_st = store.settlement_state(proposal.key, expected_r1_sha)
    pre_settlement = pre_st["settlement"]
    if pre_settlement == "committed":
        resp = dict(cast("Mapping[str, object]", pre_st["response"]))
        if proposal.state == "submitting":
            resp["replayed"] = True
        proposal.receipt = resp
        proposal.error = None
        proposal.save(state_dir, "committed")
        return
    if pre_settlement == "conflict":
        proposal.error = "Idempotency conflict on private research capture."
        proposal.save(state_dir, "failed")
        return
    if pre_settlement == "uncertain":
        proposal.error = "Private research store settlement could not be confirmed."
        chat_event(state_dir, proposal.chat_key, "submission-unconfirmed")
        return

    draft_path = proposal.file(state_dir, "payload")
    try:
        require_private_directory(state_dir)
        require_private_directory(state_dir / "proposals")
        raw_bytes = read_verified_private_file(draft_path)
        draft_obj = json.loads(raw_bytes)
        if not isinstance(draft_obj, Mapping):
            raise ValueError("capture draft must be a JSON object")
        r1_payload_sha = _research_payload_sha256(draft_obj)
        if r1_payload_sha != expected_r1_sha or _sha(raw_bytes) != proposal.payload_sha256:
            raise ValueError("kept capture draft digest mismatch")
    except (ChatRefusal, OSError, ValueError, TypeError):
        if pre_settlement == "committed-pending-recovery":
            proposal.error = "Capture is written in R1's durable journal and awaits recovery."
            chat_event(state_dir, proposal.chat_key, "submission-unconfirmed")
            return
        proposal.error = "The kept capture draft changed."
        proposal.save(state_dir, "failed")
        return

    proposal.save(state_dir, "submitting")
    code = 1
    result: dict[str, object] = {}
    try:
        code, result = gateway_result(root, "los.py", [
            "research-capture",
            "--draft", str(draft_path),
            "--idempotency-key", proposal.key,
            "--session", _research_chat_session_id(proposal.chat_key),
            "--json",
        ], timeout=120)
    except subprocess.SubprocessError:
        chat_event(state_dir, proposal.chat_key, "submission-unconfirmed")
        result = {}

    post_st = store.settlement_state(proposal.key, expected_r1_sha)
    if post_st["settlement"] == "committed":
        if code == 0 and result.get("status") == "captured":
            proposal.receipt = result
        else:
            proposal.receipt = dict(cast("Mapping[str, object]", post_st["response"]))
        proposal.error = None
        proposal.save(state_dir, "committed")
        return
    if post_st["settlement"] == "committed-pending-recovery":
        proposal.error = "Capture is written in R1's durable journal and awaits recovery."
        chat_event(state_dir, proposal.chat_key, "submission-unconfirmed")
        return
    if post_st["settlement"] == "uncertain":
        proposal.error = "Private research store settlement could not be confirmed."
        chat_event(state_dir, proposal.chat_key, "submission-unconfirmed")
        return
    if post_st["settlement"] == "conflict":
        proposal.error = "Idempotency conflict on private research capture."
        proposal.save(state_dir, "failed")
        return
    proposal.error = result_error(result) if result else str(post_st.get("reason") or "Capture was refused.")
    proposal.save(state_dir, "failed")


def _verify_note_create_body_artifact(state_dir: Path, proposal: Proposal) -> str | None:
    try:
        require_private_directory(state_dir)
        require_private_directory(state_dir / "proposals")
    except (ChatRefusal, OSError):
        return "The kept note body artifact changed: unsafe saved chat state permissions or symlink."
    body_path = proposal.body_file(state_dir)
    if proposal.payload.get("body_file") != str(body_path):
        return "The kept note body artifact changed."
    expected_sha = proposal.payload.get("body_file_sha256")
    if not isinstance(expected_sha, str) or _SHA256_TOKEN_RE.fullmatch(expected_sha) is None:
        return "The kept note body artifact changed."
    try:
        body_bytes = read_verified_private_file(body_path)
    except (OSError, ValueError):
        return "The kept note body artifact changed."
    if _sha(body_bytes) != expected_sha:
        return "The kept note body artifact changed."
    payload_path = proposal.file(state_dir, "payload")
    try:
        payload_bytes = read_verified_private_file(payload_path)
    except (OSError, ValueError):
        return "The kept note payload changed."
    if _sha(payload_bytes) != proposal.payload_sha256:
        return "The kept note payload changed."
    return None


def submit(root: Path, state_dir: Path, proposal: Proposal) -> None:
    if sandbox_markers_present(dict(os.environ)):
        raise ChatRefusal("The chat controller must run outside the model sandbox.")
    if proposal.capability == "research.capture":
        _submit_research_capture(root, state_dir, proposal)
        return
    settlement, settled_receipt = core_settlement_state(root, proposal.request_id, proposal.key)
    if settlement == "committed" and settled_receipt is not None:
        proposal.receipt = settled_receipt
        proposal.error = None
        proposal.save(state_dir, "committed")
        return
    if settlement == "uncertain":
        proposal.error = "Core transaction settlement could not be confirmed."
        chat_event(state_dir, proposal.chat_key, "submission-unconfirmed")
        return
    if proposal.capability == "note.create":
        body_error = _verify_note_create_body_artifact(state_dir, proposal)
        if body_error is not None:
            proposal.error = body_error
            proposal.save(state_dir, "failed")
            return
    path = proposal.file(state_dir, "envelope")
    try:
        require_private_directory(state_dir)
        require_private_directory(state_dir / "proposals")
        env_bytes = read_verified_private_file(path)
    except (ChatRefusal, OSError, ValueError):
        proposal.error = "The kept envelope changed."
        proposal.save(state_dir, "failed")
        return
    if _sha(env_bytes) != proposal.envelope_sha256:
        proposal.error = "The kept envelope changed."
        proposal.save(state_dir, "failed")
        return
    proposal.save(state_dir, "submitting")
    try:
        code, result = gateway_result(root, "los.py", [
            "capability", proposal.capability, "--payload-file", str(path),
        ], timeout=120)
    except subprocess.SubprocessError:
        chat_event(state_dir, proposal.chat_key, "submission-unconfirmed")
        return
    receipt = matching_receipt(root, result, proposal.request_id, proposal.key)
    if code == 0 and receipt is not None:
        proposal.receipt = receipt
        proposal.error = None
        proposal.save(state_dir, "committed")
        return
    error = result.get("error")
    if not isinstance(error, dict) or not isinstance(error.get("code"), str):
        chat_event(state_dir, proposal.chat_key, "submission-unconfirmed")
        return
    proposal.error = result_error(result)
    proposal.save(state_dir, "stale" if error["code"] in {STALE_SNAPSHOT, REVISION_CONFLICT} else "failed")


def reconcile_all(root: Path, state_dir: Path, current_key: str) -> list[Proposal]:
    if sandbox_markers_present(dict(os.environ)):
        raise ChatRefusal("The chat controller must run outside the model sandbox.")
    committed_for_current: list[Proposal] = []
    proposals_dir = state_dir / "proposals"
    if not proposals_dir.is_dir():
        return committed_for_current
    for path in sorted(proposals_dir.glob("prop-*.json")):
        if not _PROPOSAL_ID.fullmatch(path.stem):
            continue
        proposal = load_proposal(state_dir, path.stem)
        if proposal is None:
            chat_event(state_dir, current_key, "proposal-corrupt", path.name)
            continue
        if proposal.vault_path != str(root) or proposal.state not in _UNSETTLED:
            continue
        if proposal.chat_key == current_key:
            submit(root, state_dir, proposal)
            if proposal.state == "committed":
                committed_for_current.append(proposal)
            continue
        try:
            with chat_lock(state_dir, proposal.chat_key):
                current = load_proposal(state_dir, proposal.proposal_id)
                if current and current.state in _UNSETTLED:
                    submit(root, state_dir, current)
        except ChatRefusal:
            continue
    sweep_stale_proposal_artifacts(state_dir, current_key)
    return committed_for_current


def receipt_label(proposal: Proposal) -> str:
    """Format a committed proposal's receipt or R1 observation summary."""
    receipt = proposal.receipt or {}
    if "transaction_id" in receipt:
        return f"receipt {receipt['transaction_id']}"
    if proposal.capability == "research.capture":
        results = receipt.get("results")
        if isinstance(results, list) and results:
            obs_ids = [
                str(r["observation_id"])
                for r in results
                if isinstance(r, Mapping) and isinstance(r.get("observation_id"), str)
            ]
            if obs_ids:
                return f"private R1 observation {', '.join(obs_ids)}"
        if isinstance(receipt.get("observation_id"), str):
            return f"private R1 observation {receipt['observation_id']}"
    return f"key {proposal.key}"


def handle_reply(
    root: Path, state_dir: Path, request: ChatRequest, chat: ChatMap | None,
) -> bool:
    if sandbox_markers_present(dict(os.environ)):
        raise ChatRefusal("The chat controller must run outside the model sandbox.")
    normalized = normalize_user_message(request.user_message)
    proposal = load_proposal(state_dir, chat.pending_proposal_id) if chat and chat.pending_proposal_id else None
    if proposal is not None and (proposal.chat_key != request.key or proposal.vault_path != str(root)):
        proposal = None
    if proposal and proposal.state in _UNSETTLED:
        print("Your previous approval is being reconciled with Core. Try this message again shortly.")
        return True
    is_publish_proposal = bool(proposal and proposal.capability in _PUBLISH_CAPABILITIES)
    code_match = _CODE_REPLY.fullmatch(normalized)
    publish_match = _PUBLISH_REPLY.fullmatch(normalized)
    code_attempt = bool(code_match or _CODE_ATTEMPT.fullmatch(normalized))
    publish_attempt = bool(publish_match or _PUBLISH_ATTEMPT.fullmatch(normalized))
    matched_match = publish_match if is_publish_proposal else code_match
    matches_code = bool(
        matched_match and proposal and proposal.code_sha256
        and hmac.compare_digest(
            proposal.code_sha256,
            _sha(f"{proposal.proposal_id}\0{matched_match[1].upper()}".encode()),
        )
    )
    is_active_presented = bool(proposal and proposal.state == "presented" and chat and proposal.turn == chat.turns)
    if code_attempt or normalized in _APPROVALS or publish_attempt or normalized in _PUBLISH_WORDS:
        if matches_code and proposal and proposal.state == "committed" and proposal.receipt:
            print(f"That change was already applied ({receipt_label(proposal)}).")
        elif matches_code and is_active_presented and proposal is not None:
            proposal.save(state_dir, "approved")
            submit(root, state_dir, proposal)
            if proposal.state == "committed" and proposal.receipt:
                if is_publish_proposal:
                    print(
                        f"Created the public-intended local note ({receipt_label(proposal)}; "
                        "uncommitted in working tree, not committed or pushed to GitHub)."
                    )
                else:
                    print(f"Applied the checked change ({receipt_label(proposal)}).")
            else:
                print(proposal.error or "Core has yet to confirm the approved change.")
        elif is_active_presented and is_publish_proposal:
            if code_attempt or normalized in _APPROVALS:
                print(
                    "Canonical notes need explicit publication confirmation. "
                    "Reply `publish` and the 4 characters shown in the checked change."
                )
            else:
                print(
                    "This canonical note needs its publication code. "
                    "Reply `publish` and the 4 characters shown in the checked change."
                )
        elif is_active_presented:
            if publish_attempt or normalized in _PUBLISH_WORDS:
                print(
                    "This change is not a canonical publication. "
                    "Reply `yes` and the 4 characters shown in the checked change."
                )
            else:
                print("This change needs its code. Reply `yes` and the 4 characters shown in the checked change.")
        else:
            if proposal and proposal.state in _PREVIEW_STATES:
                proposal.save(state_dir, "lapsed")
            print("There is no checked change to apply.")
        return True
    if normalized in _REJECTIONS:
        if proposal and proposal.state in _PREVIEW_STATES:
            proposal.save(state_dir, "rejected")
            print("Dropped the checked change.")
        else:
            print("There is no checked change to drop.")
        return True
    if proposal and proposal.state in _PREVIEW_STATES:
        proposal.save(state_dir, "lapsed")
    return False


def finish_answer(
    root: Path,
    state_dir: Path,
    request: ChatRequest,
    chat: ChatMap,
    scope: Scope,
    raw: str,
    *,
    provider: ChatProvider = CODEX_PROVIDER,
) -> None:
    answer, proposed = decode_answer(raw, provider=provider)
    print(answer or "(no answer text)", flush=True)
    if proposed is None:
        return
    try:
        validated = validate_proposal(root, proposed, scope, request.user_message)
        proposal, preview = check_and_seal(root, state_dir, request, chat, validated, provider=provider)
    except (ChatRefusal, OSError) as exc:
        print(f"I can't apply that: {exc}", flush=True)
        return
    if chat.pending_proposal_id and chat.pending_proposal_id != proposal.proposal_id:
        prior = load_proposal(state_dir, chat.pending_proposal_id)
        if prior and prior.chat_key == request.key and (
            prior.state in _PREVIEW_STATES
            or (prior.state == "lapsed" and prior.turn == chat.turns - 1)
        ):
            prior.save(state_dir, "superseded")
    save_map(state_dir, request.key, replace(chat, pending_proposal_id=proposal.proposal_id))
    present(state_dir, proposal, preview)
