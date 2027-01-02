"""Admission and settlement of proposals in the Obsidian chat controller."""

from __future__ import annotations

import datetime as _dt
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

import yaml

from learning_os.adapters.obsidian_chat_around import (
    TURN_AROUND,
    render_answer_around,
)
from learning_os.adapters.obsidian_chat_core import (
    ChatMap,
    ChatRefusal,
    ChatRequest,
    GitStatusError,
    Scope,
    chat_event,
    chat_lock,
    chat_question,
    core_settlement_state,
    gateway_result,
    matching_receipt,
    named_ids,
    normalize_user_message,
    parse_capability_hint,
    read_verified_private_file,
    receipt_index,
    remove_private_file,
    require_private_directory,
    result_error,
    run_core,
    sandbox_markers_present,
    save_map,
    snapshot_tree,
    tree_diff,
    unreceipted_changes,
    utc_now,
    write_new_private,
    write_private,
)
from learning_os.adapters.obsidian_chat_memory import (
    apply_pre_capture_controls,
    commit_noted_candidates,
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
from learning_os.app.study_replies import render_line
from learning_os.derive.learning_runtime import read_stage_results
from learning_os.derive.projection.modules_view import academic_deadlines, exam_spine
from learning_os.derive.semantics.predicates import needs_study_map
from learning_os.derive.semesters import (
    current_semester,
    is_listed,
    module_listing,
    semester_matches,
    semester_plan,
)
from learning_os.domain import note_form
from learning_os.domain.codes import REVISION_CONFLICT, STALE_SNAPSHOT
from learning_os.domain.curriculum.lifecycle import module_lifecycle, workspace_is_open
from learning_os.domain.failures import (
    IdempotencyConflict,
    NotFound,
    OutOfScope,
    StaleSnapshot,
    ValidationFailed,
    WriteRefused,
)
from learning_os.domain.note_claims import EDITABLE_CLAIM_ROLES
from learning_os.domain.practice import exercise_title
from learning_os.domain.snapshot import Program, Repo, Workspace
from learning_os.domain.study_items import (
    ITEM_FIELDS as _STUDY_ITEM_FIELDS,
)
from learning_os.domain.study_items import (
    PROGRAM_WRITTEN_FIELDS as _STUDY_PROGRAM_FIELDS,
)
from learning_os.domain.topic_names import KIND as RELATION_KINDS
from learning_os.domain.topic_names import find as find_topic
from learning_os.domain.topic_names import language as message_language
from learning_os.domain.topic_names import names as concept_names
from learning_os.domain.vocabulary import FRONTMATTER_RE
from learning_os.store import observations
from learning_os.store.chat_questions import first_page_mention
from learning_os.store.contracts.json_schema import load_standalone_validator
from learning_os.store.contracts.write_scopes import path_segment, write_target
from learning_os.store.loader import LoaderError, load_repo, parse_frontmatter
from learning_os.store.loading.yamlio import UniqueKeySafeLoader
from learning_os.store.materials.research_store import (
    ResearchStore,
    ResearchStoreError,
    read_research_delegation,
)
from learning_os.store.private_journal import canonical_json_bytes
from learning_os.store.strict_json import loads_strict

ALLOWLIST = frozenset({
    "stage.progress.update",
    "learner.stage-result.append",
    "unit.note.append",
    "research.capture",
    "note.create",
    "module.attempt.record",
    "module.status.update",
    "module.sitting.update",
    "program.semester.update",
    "workspace.next-action.update",
    "study.save",
    "study.take-back",
    "unit.plan.revise",
})
_STUDY_CAPABILITIES = frozenset({"study.save", "study.take-back"})
_KEPT_REGISTER_FILES = (
    "operations/transactions/idempotency.yaml",
    "operations/transactions/revisions.yaml",
    "operations/transactions/lineage.yaml",
)
_ACADEMIC_RECORD_CAPABILITIES = frozenset({
    "module.attempt.record",
    "module.status.update",
    "module.sitting.update",
    "program.semester.update",
    "workspace.next-action.update",
})
_PROGRAM_ID_RE = re.compile(r"(?<![a-zA-Z0-9-])program-[a-z0-9-]+(?![a-zA-Z0-9-])")
_PUBLISH_CAPABILITIES = frozenset({"note.create"})
_NOTES_PREFIX = Path("knowledge/notes")
_SCHEMAS = Path(__file__).with_suffix("")
_HINTS = {"stage-progress": "stage.progress.update", "unit-note": "unit.note.append",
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
    r"^(prop-[a-f0-9]{8}-[1-9][0-9]*-[a-f0-9]{8})\.(?:body\.md|package\.yaml|payload\.json|check\.json|envelope\.json)$"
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
    delegated: bool = False
    announced: bool = False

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

    def package_file(self, state_dir: Path) -> Path:
        return state_dir / "proposals" / path_segment(f"{self.proposal_id}.package.yaml")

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
    for suffix in ("payload.json", "check.json", "envelope.json", "body.md", "package.yaml"):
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
    module_id: str | None = None
    program_id: str | None = None
    workspace_id: str | None = None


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


def _valid_iso_date(raw_date: object, field_label: str) -> None:
    try:
        _dt.date.fromisoformat(str(raw_date))
    except ValueError as exc:
        raise ChatRefusal(f"{field_label} must be a valid ISO date (YYYY-MM-DD).") from exc


def _validate_academic_proposal(
    root: Path,
    capability: str,
    payload: dict[str, object],
    scope: Scope,
    raw_input: str,
) -> ValidatedProposal:
    if scope.ambiguities:
        raise ChatRefusal("Resolve the ambiguous study scope first.")
    repo = load_repo(root)
    if capability in {"module.attempt.record", "module.status.update", "module.sitting.update"}:
        module_id = str(payload["module_id"])
        explicit = named_ids(raw_input)
        if scope.module_id is not None and module_id != scope.module_id:
            raise ChatRefusal("The proposal targets a different module than the resolved study scope.")
        if module_id != scope.module_id and module_id not in explicit:
            raise ChatRefusal("Name the module in your message or open one of its units.")
        module = repo.modules.get(module_id)
        if module is None:
            raise ChatRefusal(f"Unknown module: {module_id}.")
        if capability == "module.attempt.record":
            _valid_iso_date(payload["date"], "The attempt date")
        elif capability == "module.sitting.update":
            _valid_iso_date(payload["withdrawal_deadline"], "The withdrawal deadline")
            ex = module.get("examination") or {}
            sittings = ex.get("sittings") or [] if isinstance(ex, Mapping) else []
            termin = payload["termin"]
            if not any(isinstance(s, Mapping) and s.get("termin") == termin for s in sittings):
                raise ChatRefusal(f"Module {module_id} has no sitting for termin {termin}.")
        return ValidatedProposal(
            capability, payload, _sha(_json_bytes(payload)), module_id=module_id,
        )

    if capability == "program.semester.update":
        program_id = str(payload["program_id"])
        explicit_programs = sorted({m.group(0) for m in _PROGRAM_ID_RE.finditer(raw_input)})
        if len(explicit_programs) > 1:
            raise ChatRefusal("Several programs were named; name only one target program.")
        if program_id not in explicit_programs:
            raise ChatRefusal("Name the program (for example `program-bachelors`) in your message.")
        program = repo.programs.get(program_id)
        if program is None:
            raise ChatRefusal(f"Unknown program: {program_id}.")
        if not program.data.get("semester_bound"):
            raise ChatRefusal(f"Program {program_id} is not semester-bound.")
        sem = cast("Mapping[str, object]", payload["semester"])
        plan = semester_plan(program.data, sem)
        if plan["semesters"] == (program.data.get("semesters") or []):
            raise ChatRefusal("That semester is already current with the same title and order.")
        return ValidatedProposal(
            capability, payload, _sha(_json_bytes(payload)), program_id=program_id,
        )

    workspace_id = str(payload["workspace_id"])
    explicit_ws = sorted({m.group(1) for m in WORKSPACE_MSG_RE.finditer(raw_input)})
    if len(explicit_ws) > 1:
        raise ChatRefusal("Several workspaces were named; name only one target workspace.")
    if scope.workspace_id is not None and workspace_id != scope.workspace_id:
        raise ChatRefusal("The proposal targets a different workspace than the resolved study scope.")
    if workspace_id != scope.workspace_id and workspace_id not in explicit_ws:
        raise ChatRefusal("Name the workspace in your message or open a file under work/active/<workspace-id>/.")
    ws = repo.workspaces.get(workspace_id)
    if ws is None:
        raise ChatRefusal(f"Unknown workspace: {workspace_id}.")
    if ws.archived or ws.status != "active":
        raise ChatRefusal(f"Workspace {workspace_id} is not active.")
    if ws.section("Next Action") is None:
        raise ChatRefusal(f"Workspace {workspace_id} has no Next Action section.")
    return ValidatedProposal(
        capability, payload, _sha(_json_bytes(payload)), workspace_id=workspace_id,
    )


def _check_study_program_fields(capability: str, payload: Mapping[str, object]) -> None:
    """Refuse fields the program writes before schema validation hides their name."""
    if capability == "study.save":
        if "run" in payload:
            raise ChatRefusal('"run" is written by the program. Leave it out.')
        items = payload.get("items")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                kind = item.get("type")
                if not isinstance(kind, str) or kind not in _STUDY_ITEM_FIELDS:
                    continue
                for field_name in item:
                    if field_name in _STUDY_PROGRAM_FIELDS:
                        raise ChatRefusal(
                            f'"{field_name}" is written by the program. Leave it out.'
                        )
                    if field_name not in _STUDY_ITEM_FIELDS[kind]:
                        raise ChatRefusal(f'"{field_name}" is not a field of a {kind} item.')
    elif capability == "study.take-back" and "run_id" in payload:
        raise ChatRefusal('"run_id" is written by the program. Leave it out.')


def _validate_unit_plan_revise_proposal(
    root: Path,
    payload: dict[str, object],
    scope: Scope,
    raw_input: str,
) -> ValidatedProposal:
    if scope.ambiguities:
        raise ChatRefusal("Resolve the ambiguous study scope first.")
    repo = load_repo(root)
    unit_id = str(payload["unit_id"])
    if repo.units.get(unit_id) is None:
        raise ChatRefusal(f"Unknown unit: {unit_id}.")
    if (
        scope.unit_id is not None
        and unit_id != scope.unit_id
        and unit_id not in named_ids(raw_input)
    ):
        raise ChatRefusal("The proposal targets a different unit than the resolved study scope.")
    record = cast("Mapping[str, object]", payload["record"])
    changes = record.get("route_changes")
    if (
        not isinstance(changes, Mapping)
        or set(changes) != {"add"}
        or not isinstance(changes.get("add"), list)
        or not 1 <= len(changes["add"]) <= 3
    ):
        raise ChatRefusal("A new place is one to three additions to one lecture, and nothing else.")
    for entry in cast("list[object]", changes["add"]):
        if (
            not isinstance(entry, Mapping)
            or not isinstance(entry.get("source_id"), str)
            or not isinstance(entry.get("route"), Mapping)
        ):
            raise ChatRefusal("Each added place needs its source and its route.")
    if not isinstance(record.get("plan_contract"), Mapping) or not isinstance(
        record.get("claim_evidence"), list
    ):
        raise ChatRefusal("A new place needs its plan contract and its proof.")
    return ValidatedProposal(
        "unit.plan.revise", payload, _sha(_json_bytes(payload)), unit_id=unit_id,
    )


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
    _check_study_program_fields(capability, payload)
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

    if capability in _STUDY_CAPABILITIES:
        return ValidatedProposal(capability, payload, _sha(_json_bytes(payload)))
    if capability == "unit.plan.revise":
        return _validate_unit_plan_revise_proposal(root, payload, scope, raw_input)
    if capability == "research.capture":
        return _validate_research_capture_proposal(root, payload, scope, raw_input)
    if capability == "note.create":
        return _validate_note_create_proposal(payload, scope, raw_input)
    if capability in _ACADEMIC_RECORD_CAPABILITIES:
        return _validate_academic_proposal(root, capability, payload, scope, raw_input)

    if scope.ambiguities:
        raise ChatRefusal("Resolve the ambiguous study scope first.")
    explicit = named_ids(raw_input)
    hint = parse_capability_hint(raw_input)
    if capability == "unit.note.append":
        unit_id = str(payload["unit_id"])
        raw_stages = payload.get("stage_id") or ()
        stage_ids = [str(item) for item in raw_stages]
        if unit_id != scope.unit_id and unit_id not in explicit:
            raise ChatRefusal("Name the unit in your message or open a note inside it.")
        if scope.unit_id is not None and unit_id != scope.unit_id:
            raise ChatRefusal("The proposal targets a different unit than the resolved study scope.")
        if scope.stage_id is not None and any(sid != scope.stage_id and sid not in explicit for sid in stage_ids):
            raise ChatRefusal("The proposal targets a different stage than the resolved study scope.")
        if hint and (
            _HINTS.get(hint.action) != capability
            or hint.unit != unit_id
            or (hint.stage is not None and hint.stage not in stage_ids)
        ):
            raise ChatRefusal("The proposal does not match your marker.")
        repo = load_repo(root)
        unit = repo.units.get(unit_id)
        current = repo.study_maps.get(unit.data.get("current_study_map") or "") if unit else None
        if unit is None or current is None or current.unit_id != unit_id or current.module_id != unit.module_id:
            raise ChatRefusal("The unit lacks an active study map.")
        known_stages = {row.get("id") for row in current.data.get("stages", [])}
        if any(sid not in known_stages for sid in stage_ids):
            raise ChatRefusal("The stage is missing from the unit's current study map.")
        if scope.module_id is not None and unit.module_id != scope.module_id:
            raise ChatRefusal("The proposal targets a unit outside the resolved module scope.")
        if hint and hint.module != unit.module_id:
            raise ChatRefusal("The proposal does not match your marker.")
        validated_stage = stage_ids[0] if len(stage_ids) == 1 else None
        return ValidatedProposal(capability, payload, _sha(_json_bytes(payload)), unit_id, validated_stage)

    is_result = capability == "learner.stage-result.append"
    unit_id = str(payload["unit" if is_result else "unit_id"])
    stage_id = str(payload["stage" if is_result else "stage_id"])
    if (unit_id != scope.unit_id and unit_id not in explicit
            or stage_id != scope.stage_id and stage_id not in explicit):
        raise ChatRefusal("Name the unit and stage in your message or open the stage's working note.")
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
            or not isinstance(proposal.delegated, bool)
            or not isinstance(proposal.announced, bool)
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


def _format_attempt(row: Mapping[str, object] | None) -> str:
    if row is None:
        return "(none)"
    parts = [f"date={row.get('date')}", f"result={row.get('result')}"]
    if "grade" in row:
        parts.append(f"grade={row['grade']}")
    if "notes" in row:
        parts.append(f"notes={row['notes']!r}")
    return ", ".join(parts)


def _find_attempt(module: Mapping[str, object], termin: object) -> Mapping[str, object] | None:
    attempts = module.get("attempts")
    if not isinstance(attempts, list):
        return None
    for row in attempts:
        if isinstance(row, Mapping) and row.get("termin") == termin:
            return row
    return None


def _find_sitting(module: Mapping[str, object], termin: object) -> Mapping[str, object] | None:
    ex = module.get("examination")
    if not isinstance(ex, Mapping):
        return None
    sittings = ex.get("sittings")
    if not isinstance(sittings, list):
        return None
    for row in sittings:
        if isinstance(row, Mapping) and row.get("termin") == termin:
            return row
    return None


def _deadline_maps(repo: Repo, module_id: str) -> tuple[dict[int, str], list[str], list[str]]:
    deadlines = [row for row in academic_deadlines(repo) if row.get("module_id") == module_id]
    reg_states: dict[int, str] = {}
    withdrawals: list[str] = []
    for row in deadlines:
        kind = row.get("kind")
        termin_val = row.get("termin")
        if kind == "exam" and isinstance(termin_val, int):
            reg_states[termin_val] = str(row.get("registration_state") or "unknown")
        elif kind == "withdrawal-deadline":
            withdrawals.append(
                f"termin {termin_val} {row.get('start_date')} ({row.get('registration_state')})"
            )
    spine = [
        f"{date} termin {att.get('termin')}"
        for date, mid, _, att in exam_spine(repo)
        if mid == module_id
    ]
    return reg_states, sorted(withdrawals), spine


def _append_module_consequences(
    lines: list[str],
    before_repo: Repo,
    after_repo: Repo,
    module_id: str,
    before_mod: Mapping[str, object],
    after_mod: Mapping[str, object],
) -> None:
    unit_statuses = [str(u.data.get("status", "")) for u in before_repo.units.values() if u.module_id == module_id]
    b_lc = module_lifecycle(before_mod, unit_statuses)
    a_lc = module_lifecycle(after_mod, unit_statuses)
    b_list = module_listing(before_repo, before_mod)
    a_list = module_listing(after_repo, after_mod)
    mapped_units = {sm.unit_id for sm in before_repo.study_maps.values()}
    b_need = sum(
        1 for u in before_repo.units.values()
        if u.module_id == module_id
        and needs_study_map(
            unit_status=cast("str | None", u.data.get("status")),
            module_status=cast("str | None", before_mod.get("status")),
            has_study_map=u.id in mapped_units,
        )
    )
    a_need = sum(
        1 for u in before_repo.units.values()
        if u.module_id == module_id
        and needs_study_map(
            unit_status=cast("str | None", u.data.get("status")),
            module_status=cast("str | None", after_mod.get("status")),
            has_study_map=u.id in mapped_units,
        )
    )
    b_reg, b_wd, b_spine = _deadline_maps(before_repo, module_id)
    a_reg, a_wd, a_spine = _deadline_maps(after_repo, module_id)

    lines.append("Derived consequences (computed in-memory, no write):")
    for key in ("administrative_status", "operational_state", "is_actionable", "is_settled", "is_retired"):
        lines.append(f"  {key:<24}{b_lc.get(key)} → {a_lc.get(key)}")
    lines.append(f"  {'listed (open modules)':<24}{b_list.get('listed')} → {a_list.get('listed')}")
    lines.append(
        f"  {'semester_matches_current':<24}"
        f"{b_list.get('semester_matches_current')} → {a_list.get('semester_matches_current')}"
    )
    lines.append(f"  {'units needing study map':<24}{b_need} → {a_need}")
    for t in sorted(set(b_reg) | set(a_reg)):
        lines.append(
            f"  {f'termin {t} reg_state':<24}"
            f"{b_reg.get(t, '(none)')} → {a_reg.get(t, '(none)')}"
        )
    lines.append(
        f"  {'upcoming withdrawals':<24}"
        f"{', '.join(b_wd) if b_wd else '(none)'} → {', '.join(a_wd) if a_wd else '(none)'}"
    )
    lines.append(
        f"  {'exam_spine':<24}"
        f"{', '.join(b_spine) if b_spine else '(none)'} → {', '.join(a_spine) if a_spine else '(none)'}"
    )
    lines.append(
        "  Program credit totals:  not derived by Core "
        f"(module credits metadata: {before_mod.get('credits')} → {after_mod.get('credits')})"
    )


def _render_academic_preview(
    root: Path,
    proposal: Proposal,
    validated: ValidatedProposal,
    result_writes: Mapping[Path, object],
    record: Mapping[str, object],
) -> str:
    """Render before → after record facts and derived Core consequences without writes."""
    capability = proposal.capability
    before_repo = load_repo(root)
    lines: list[str] = []

    if capability in {"module.attempt.record", "module.status.update", "module.sitting.update"}:
        assert validated.module_id is not None
        module_id = validated.module_id
        mod_path = before_repo.module_origins[module_id]
        raw_written = result_writes.get(mod_path)
        if not isinstance(raw_written, str):
            raise ChatRefusal("The checked module update output was unavailable.")
        after_mod_obj = yaml.load(raw_written, Loader=UniqueKeySafeLoader)
        if not isinstance(after_mod_obj, dict):
            raise ChatRefusal("The checked module update output was malformed.")
        before_mod = before_repo.modules[module_id]
        after_mod = cast("dict[str, object]", after_mod_obj)
        after_repo = replace(before_repo, modules={**before_repo.modules, module_id: after_mod})
        lines.append(f"Module: {before_mod.get('title', module_id)} ({module_id})")
        if capability == "module.attempt.record":
            termin = proposal.payload["termin"]
            lines.insert(0, f"Record module attempt (termin {termin})")
            lines.append(
                f"Attempt termin {termin}: "
                f"{_format_attempt(_find_attempt(before_mod, termin))} → "
                f"{_format_attempt(_find_attempt(after_mod, termin))}"
            )
            lines.append(f"Module status:          {before_mod.get('status')} → {after_mod.get('status')}")
        elif capability == "module.status.update":
            lines.insert(0, "Update module status")
            lines.append(f"Module status:          {before_mod.get('status')} → {after_mod.get('status')}")
        else:
            termin = proposal.payload["termin"]
            b_sit = _find_sitting(before_mod, termin) or {}
            a_sit = _find_sitting(after_mod, termin) or {}
            lines.insert(0, f"Update module sitting withdrawal deadline (termin {termin})")
            lines.append(f"Sitting date:           {b_sit.get('date')} ({b_sit.get('label', '')})")
            lines.append(
                "Withdrawal deadline:    "
                f"{b_sit.get('withdrawal_deadline') or '(none)'} → "
                f"{a_sit.get('withdrawal_deadline') or '(none)'}"
            )
        _append_module_consequences(lines, before_repo, after_repo, module_id, before_mod, after_mod)
    elif capability == "program.semester.update":
        assert validated.program_id is not None
        program_id = validated.program_id
        before_prog = before_repo.programs[program_id]
        raw_written = result_writes.get(before_prog.path)
        if not isinstance(raw_written, str):
            raise ChatRefusal("The checked program semester update output was unavailable.")
        after_prog_data = yaml.load(raw_written, Loader=UniqueKeySafeLoader)
        if not isinstance(after_prog_data, dict):
            raise ChatRefusal("The checked program semester update output was malformed.")
        after_prog = Program(
            id=before_prog.id,
            path=before_prog.path,
            data=cast("dict[str, object]", after_prog_data),
        )
        after_repo = replace(before_repo, programs={**before_repo.programs, program_id: after_prog})
        b_cur = current_semester(before_prog.data)
        a_cur = current_semester(after_prog.data)
        b_cur_str = f"{b_cur['id']} ({b_cur.get('title', '')})" if b_cur else "(none)"
        a_cur_str = f"{a_cur['id']} ({a_cur.get('title', '')})" if a_cur else "(none)"
        b_listed = sorted(
            mid for mid, mod in before_repo.modules.items()
            if mod.get("area_id") == program_id and is_listed(mod)
        )
        a_listed = sorted(
            mid for mid, mod in after_repo.modules.items()
            if mod.get("area_id") == program_id and is_listed(mod)
        )
        b_sem_id = str(b_cur["id"]) if b_cur and b_cur.get("id") else None
        a_sem_id = str(a_cur["id"]) if a_cur and a_cur.get("id") else None
        before_rows = before_prog.data.get("semesters")
        semester_added = a_sem_id is not None and not any(
            isinstance(row, Mapping) and str(row.get("id")) == a_sem_id
            for row in (before_rows if isinstance(before_rows, list) else [])
        )
        b_match = [
            mid for mid in b_listed
            if semester_matches(b_sem_id, cast("str | None", before_repo.modules[mid].get("semester")))
        ]
        a_match = [
            mid for mid in a_listed
            if semester_matches(a_sem_id, cast("str | None", after_repo.modules[mid].get("semester")))
        ]
        lines.extend([
            "Update program current semester",
            f"Program: {before_prog.data.get('title', program_id)} ({program_id})",
            f"Current semester:       {b_cur_str} → {a_cur_str}",
            f"Semester row added:     {semester_added}",
            "Derived consequences (computed in-memory, no write):",
            f"  {'listed open modules':<24}{len(b_listed)} → {len(a_listed)} (unchanged by term turn)",
            f"  {'modules matching term':<24}{len(b_match)} → {len(a_match)}",
            f"  {'exam/unit records':<24}untouched (kept in own records)",
            "  Program credit totals:  not derived by Core (unchanged)",
        ])
    else:
        assert validated.workspace_id is not None
        ws_id = validated.workspace_id
        before_ws = before_repo.workspaces[ws_id]
        raw_written = result_writes.get(before_ws.path)
        if not isinstance(raw_written, str):
            raise ChatRefusal("The checked workspace update output was unavailable.")
        after_meta, after_body = parse_frontmatter(raw_written, before_ws.path)
        after_ws = Workspace(
            id=before_ws.id,
            path=before_ws.path,
            meta=after_meta,
            body=after_body,
            archived=before_ws.archived,
        )
        before_action = (before_ws.section("Next Action") or "").strip() or "(none)"
        after_action = (after_ws.section("Next Action") or "").strip() or "(none)"
        b_open = workspace_is_open(before_ws.archived, before_ws.status)
        a_open = workspace_is_open(after_ws.archived, after_ws.status)
        lines.extend([
            "Update workspace next action",
            f"Workspace: {before_ws.meta.get('title', ws_id)} ({ws_id})",
            f"Status: {before_ws.status} → {after_ws.status}",
            f"Next Action (before): {before_action}",
            f"Next Action (after):  {after_action}",
            "Derived consequences (computed in-memory, no write):",
            f"  {'workspace_is_open':<24}{b_open} → {a_open}",
            f"  {'bootstrap listed':<24}{b_open} → {a_open}",
            "  Program credit totals:  unaffected (workspace CONTEXT.md only)",
        ])

    writes = record.get("writes")
    warnings = record.get("warnings_delta")
    paths = [str(path) for path in writes] if isinstance(writes, list) else []
    warning_count = len(warnings) if isinstance(warnings, (list, dict)) else 0
    lines.append(
        f"Core check: passed · writes {len(paths)} files: {', '.join(paths)} · "
        f"new warnings: {warning_count or 'none'}"
    )
    return "\n".join(lines)


_GERMAN_RELATION_PHRASES = {
    "needs": "braucht",
    "needed for": "gebraucht für",
    "builds on": "baut auf",
    "extended by": "erweitert durch",
    "gives": "ergibt",
    "follows from": "folgt aus",
    "general case of": "allgemeiner als",
    "special case of": "Spezialfall von",
    "used in": "gebraucht in",
    "uses": "benutzt",
    "leads to": "führt zu",
    "answers a problem from": "löst ein Problem von",
    "not the same as": "nicht dasselbe wie",
}


def _preview_core_line(record: Mapping[str, object]) -> str:
    writes = record.get("writes")
    warnings = record.get("warnings_delta")
    paths = [str(path) for path in writes] if isinstance(writes, list) else []
    warning_count = len(warnings) if isinstance(warnings, (list, dict)) else 0
    if not paths:
        writes_text = "writes 0 files"
    elif len(paths) == 1:
        writes_text = f"writes 1 file: {paths[0]}"
    else:
        writes_text = f"writes {len(paths)} files: {', '.join(paths)}"
    return (
        f"Core check: passed · {writes_text} · "
        f"new warnings: {warning_count or 'none'}"
    )


def _study_items(payload: Mapping[str, object]) -> list[Mapping[str, object]]:
    raw = payload.get("items")
    if not isinstance(raw, list):
        return []
    return [cast("Mapping[str, object]", item) for item in raw if isinstance(item, Mapping)]


def _place_from_handles(handles: object) -> str:
    if not isinstance(handles, list):
        return ""
    pages: list[int] = []
    labels: list[str] = []
    for raw in handles:
        if not isinstance(raw, str):
            continue
        labels.append(raw)
        match = re.fullmatch(r"([0-9a-f]{12}):([1-9][0-9]*)(?:-([1-9][0-9]*))?", raw.strip())
        if match is None:
            continue
        first = int(match.group(2))
        last = int(match.group(3) or match.group(2))
        pages.extend((first, last))
    if not pages:
        return labels[0] if labels else ""
    first_page, last_page = min(pages), max(pages)
    return (
        f"pdf p. {first_page}" if first_page == last_page
        else f"pdf pp. {first_page}\u2013{last_page}"
    )


def _place_from_handle(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    match = re.fullmatch(r"([0-9a-f]{12}):([1-9][0-9]*)", raw.strip())
    return f"pdf p. {int(match.group(2))}" if match is not None else raw.strip()


def _concept_labels(repo: Repo, concept_ids: object) -> list[str]:
    if not isinstance(concept_ids, list):
        return []
    out: list[str] = []
    for raw in concept_ids:
        cid = str(raw)
        concept = repo.concepts.get(cid)
        out.append(concept_names(concept)[0] if concept is not None else cid)
    return out


def _topic_label(repo: Repo, word: object) -> str:
    text = str(word or "")
    cid = find_topic(text, repo.concepts) if text else None
    if cid is not None and cid in repo.concepts:
        return concept_names(repo.concepts[cid])[0]
    return text


def _relation_phrase(kind: object, lang: str) -> str:
    entry = RELATION_KINDS.get(str(kind))
    phrase = entry[0] if entry is not None else str(kind)
    if lang == "de":
        return _GERMAN_RELATION_PHRASES.get(phrase, phrase)
    return phrase


def _kept_label(root: Path, repo: Repo, item_id: str) -> dict[str, object]:
    from learning_os.app.handlers.study import kept_label

    return kept_label(repo, item_id)


def _stay_text(root: Path, repo: Repo, stay: Mapping[str, object]) -> str:
    item_id = str(stay.get("id") or "")
    label = str(_kept_label(root, repo, item_id).get("title") or item_id)
    reason = str(stay.get("reason") or "")
    date_raw = stay.get("date")
    date_text = (
        note_form.day(str(date_raw)[:10])
        if isinstance(date_raw, str) and len(date_raw) >= 10 else ""
    )
    if reason == "changed":
        suffix = f", changed by you on {date_text}" if date_text else ", changed by you"
        return f"{label} ({item_id}){suffix}"
    if reason == "solved":
        return f"{label} ({item_id}), a task of it is recorded as solved"
    if reason == "pinned":
        return f"{label} ({item_id}), pinned"
    if reason == "guess":
        return f"{label} ({item_id}), your guess"
    return f"{label} ({item_id}), {reason or 'stays'}"


def _render_study_preview(
    root: Path,
    proposal: Proposal,
    result_payload: Mapping[str, object],
    record: Mapping[str, object],
) -> str:
    repo = load_repo(root)
    capability = proposal.capability
    if capability == "study.save":
        notes_raw = result_payload.get("notes")
        connections_raw = result_payload.get("connections")
        notes = [cast("Mapping[str, object]", row) for row in notes_raw
                 if isinstance(row, Mapping)] if isinstance(notes_raw, list) else []
        connections = [cast("Mapping[str, object]", row) for row in connections_raw
                       if isinstance(row, Mapping)] if isinstance(connections_raw, list) else []
        # Results preserve item order within their kind.
        lines = ["Keep study items"]
        explanations = [r for r in notes if r.get("type") == "explanation"]
        exercises = [r for r in notes if r.get("type") == "exercise"]
        exp_i = 0
        ex_i = 0
        conn_i = 0
        for item in _study_items(proposal.payload):
            kind = str(item.get("type") or "")
            if kind == "explanation":
                row = explanations[exp_i] if exp_i < len(explanations) else {}
                exp_i += 1
                topics = ", ".join(_concept_labels(repo, row.get("concepts"))) or _topic_label(
                    repo, item.get("about")
                )
                place = _place_from_handles(item.get("pages"))
                lines.append(
                    f"- Explanation: {item.get('title', '')} · {topics} · {place} → {row.get('id', '')}"
                )
            elif kind == "exercise":
                row = exercises[ex_i] if ex_i < len(exercises) else {}
                ex_i += 1
                title = row.get("title") or item.get("about", "")
                if row.get("private") or item.get("origin") not in ("aram", "agent"):
                    lines.append(
                        f"- Private exercise: {title} · solution unchecked → {row.get('id', '')}"
                    )
                else:
                    lines.append(
                        f"- Exercise: {title} → {row.get('id', '')}"
                    )
            else:
                row = connections[conn_i] if conn_i < len(connections) else {}
                conn_i += 1
                if kind == "connection":
                    phrase = _relation_phrase(item.get("kind"), "en")
                    lines.append(
                        f"- Connection: {_topic_label(repo, item.get('from'))} {phrase} "
                        f"{_topic_label(repo, item.get('to'))} — {item.get('reason', '')} "
                        f"({_place_from_handle(item.get('page'))}) → {row.get('id', '')}"
                    )
                else:
                    lines.append(
                        f"- Guess: {_topic_label(repo, item.get('from'))} and "
                        f"{_topic_label(repo, item.get('to'))} → {row.get('id', '')}"
                    )
        lines.append(_preview_core_line(record))
        return "\n".join(lines)

    action = str(result_payload.get("action") or "take-back")
    heading = {
        "take-back": "Take back study items",
        "reject": "Reject study items",
        "restore": "Bring back study items",
    }.get(action, "Take back study items")
    done = {"restore": "Back again", "reject": "Rejected"}.get(action, "Withdrawn")
    lines = [heading]
    changed_raw = result_payload.get("changed_ids")
    changed = [str(x) for x in changed_raw] if isinstance(changed_raw, list) else []
    for item_id in changed:
        label = _kept_label(root, repo, item_id)
        lines.append(f"- {done}: {label.get('title', item_id)} ({item_id})")
    stays_raw = result_payload.get("stays")
    stays = [cast("Mapping[str, object]", row) for row in stays_raw
             if isinstance(row, Mapping)] if isinstance(stays_raw, list) else []
    for stay in stays:
        lines.append(f"- Stays: {_stay_text(root, repo, stay)}")
    lines.append(_preview_core_line(record))
    return "\n".join(lines)


def _render_unit_plan_preview(
    root: Path,
    proposal: Proposal,
    record: Mapping[str, object],
) -> str:
    repo = load_repo(root)
    unit_id = str(proposal.payload.get("unit_id") or "")
    unit = repo.units.get(unit_id)
    unit_title = str(unit.data.get("title") or unit_id) if unit is not None else unit_id
    record_payload = cast("Mapping[str, object]", proposal.payload["record"])
    changes = cast("Mapping[str, object]", record_payload["route_changes"])
    adds = cast("list[object]", changes["add"])
    lines = [f"Add a place to {unit_title} ({unit_id})"]
    for raw in adds:
        entry = cast("Mapping[str, object]", raw)
        route = cast("Mapping[str, object]", entry["route"])
        covers = route.get("covers")
        cover_labels = ", ".join(str(x) for x in covers) if isinstance(covers, list) else ""
        lines.append(
            f"- {route.get('title', '')} · {route.get('format', '')} · "
            f"{route.get('locator', '')} · {entry.get('source_id', '')}"
        )
        lines.append(f"  What it adds: {route.get('angle', '')}")
        if cover_labels:
            lines.append(f"  Covers: {cover_labels}")
    lines.append(_preview_core_line(record))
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
    checked = record.get("study_preview")
    if capability in _STUDY_CAPABILITIES and proposal.delegated and isinstance(checked, dict):
        return _render_study_preview(root, proposal, checked, record)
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
    if capability in _STUDY_CAPABILITIES:
        return _render_study_preview(root, proposal, result_payload, record)
    if capability == "unit.plan.revise":
        return _render_unit_plan_preview(root, proposal, record)
    if capability == "note.create":
        return _render_note_create_preview(root, proposal, provider, result_payload, result_writes, record)
    if capability in _ACADEMIC_RECORD_CAPABILITIES:
        return _render_academic_preview(root, proposal, validated, result_writes, record)
    assert validated.unit_id is not None
    repo = load_repo(root)
    unit = repo.units[validated.unit_id]
    study_map = repo.study_maps[unit.data["current_study_map"]]
    unit_title = f"Unit: {unit.data.get('title', unit.id)} ({unit.id})"
    if capability == "stage.progress.update":
        assert validated.stage_id is not None
        stage = next(row for row in study_map.data["stages"] if row["id"] == validated.stage_id)
        stage_title = f"Stage: {stage.get('title', validated.stage_id)} ({validated.stage_id})"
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
        assert validated.stage_id is not None
        stage = next(row for row in study_map.data["stages"] if row["id"] == validated.stage_id)
        stage_title = f"Stage: {stage.get('title', validated.stage_id)} ({validated.stage_id})"
        count = sum(row.get("unit") == unit.id and row.get("stage") == validated.stage_id
                    for row in read_stage_results(repo))
        lines = ["Record a result", unit_title, stage_title]
        lines.extend(f"{key.title()}: {proposal.payload[key]}" for key in
                     ("workspace", "activity", "result", "assistance", "note") if key in proposal.payload)
        lines.append(f"Results already recorded for this stage: {count}")
    else:
        assert capability == "unit.note.append"
        working_note_rel = str(result_payload.get("working_note") or "")
        working_note, _ = write_target(root, working_note_rel)
        exists = working_note.is_file()
        old = working_note.read_text(encoding="utf-8") if exists else ""
        new = result_writes.get(working_note)
        if not isinstance(new, str):
            raise ChatRefusal("The checked note body was unavailable.")
        label = working_note.relative_to(root).as_posix()
        if not exists:
            lines = [f"Create unit note {label}", *new.splitlines()]
        else:
            lines = [f"Append to unit note {label}", *old.splitlines()[-3:]]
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


def _run_study_tool(
    root: Path, tool: str, args: list[str], *, stdin_text: str | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    from learning_os.adapters.study_broker import run_study_chat_tool

    return run_study_chat_tool(root, tool, args, stdin_text, timeout=timeout)


def _study_gateway_result(
    root: Path, proposal: Proposal, envelope_text: str, *, timeout: int = 120,
) -> tuple[int, dict[str, object]]:
    if sandbox_markers_present(dict(os.environ)):
        raise ChatRefusal("The chat controller must run outside the model sandbox.")
    before = snapshot_tree(root)
    receipts_before, _ = receipt_index(root)
    result: dict[str, object] = {}
    try:
        process = _run_study_tool(
            root, "capability",
            ["capability", proposal.capability, "--payload-file", "-"],
            stdin_text=envelope_text, timeout=timeout,
        )
        try:
            data = loads_strict(process.stdout)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            result = data
        elif process.returncode:
            try:
                err_data = loads_strict(process.stderr) if process.stderr.strip() else None
            except (ValueError, RecursionError):
                err_data = None
            if isinstance(err_data, dict):
                result = err_data
            else:
                result = {
                    "error": {
                        "message": process.stderr.strip()[-1800:]
                        or "Core refused the request."
                    }
                }
    finally:
        changed = tree_diff(before, snapshot_tree(root))
        missing = unreceipted_changes(root, changed, receipts_before)
        if missing:
            raise GitStatusError(
                "changes lack a matching receipt: " + ", ".join(sorted(missing))
            )
    return process.returncode, result


def _load_committed_receipt(root: Path, proposal: Proposal) -> dict[str, object] | None:
    summary = proposal.receipt or {}
    relative = summary.get("receipt_path")
    if not isinstance(relative, str):
        return None
    if relative.startswith("/") or ".." in Path(relative).parts:
        return None
    path = root / relative
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _pending_commit_path(state_dir: Path) -> Path:
    return state_dir / "kept-pending.json"


def _read_pending_receipts(state_dir: Path) -> list[str]:
    path = _pending_commit_path(state_dir)
    try:
        raw = loads_strict(read_verified_private_file(path).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        if (
            item.startswith("/")
            or ".." in Path(item).parts
            or not item.startswith("operations/transactions/transaction-")
            or not item.endswith(".yaml")
        ):
            continue
        out.append(item)
    return out


def _write_pending_receipts(state_dir: Path, receipts: list[str]) -> None:
    path = _pending_commit_path(state_dir)
    if not receipts:
        remove_private_file(path)
        return
    write_private(path, _json_bytes(sorted(set(receipts))))


def _record_git_obligation(
    state_dir: Path, chat_key: str, receipt_rel: str,
) -> bool:
    """Persist the Git commit obligation separately from announcement."""
    if not isinstance(receipt_rel, str) or not receipt_rel:
        return False
    try:
        pending = _read_pending_receipts(state_dir)
        _write_pending_receipts(state_dir, [*pending, receipt_rel])
        return True
    except (OSError, ValueError) as exc:
        message = (
            "LearningOS: could not record the pending Git commit "
            f"({exc}); the kept files stay in the working tree."
        )
        print(message, file=sys.stderr, flush=True)
        try:
            chat_event(state_dir, chat_key, "kept-obligation-failed", str(exc)[:300])
        except OSError:
            pass
        return False


def _load_receipt_by_rel(
    root: Path, relative: str,
) -> dict[str, object] | None:
    if relative.startswith("/") or ".." in Path(relative).parts:
        return None
    path = root / relative
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _discover_kept_receipts(root: Path) -> list[str]:
    """Committed study receipts whose files are still uncommitted in Git."""
    try:
        from learning_os.store.fs import clean_git_env

        proc = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--", "operations/transactions"],
            cwd=root, capture_output=True, timeout=30,
            env=clean_git_env(extra={"GIT_OPTIONAL_LOCKS": "0"}),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for entry in proc.stdout.split(b"\0"):
        if len(entry) < 4:
            continue
        relative = entry[3:].decode("utf-8", "replace")
        if not re.fullmatch(
            r"operations/transactions/transaction-[0-9]{8}-[0-9]{6}-[0-9]{3}\.yaml",
            relative,
        ):
            continue
        receipt = _load_receipt_by_rel(root, relative)
        if (
            receipt is not None
            and receipt.get("capability") in _STUDY_CAPABILITIES
            and receipt.get("status") == "committed"
        ):
            out.append(relative)
    return out


def _receipt_paths_for_commit(receipt: dict[str, object], receipt_rel: str) -> list[str]:
    paths: list[str] = []
    writes = receipt.get("writes")
    if isinstance(writes, list):
        for row in writes:
            if isinstance(row, Mapping) and isinstance(row.get("path"), str):
                paths.append(str(row["path"]))
    paths.append(receipt_rel)
    for register in _KEPT_REGISTER_FILES:
        paths.append(register)
    return paths


def _commit_run_id(receipts: list[dict[str, object]], fallback: object = None) -> str:
    for receipt in reversed(receipts):
        meta = receipt.get("metadata")
        run = meta.get("run") if isinstance(meta, Mapping) else None
        if isinstance(run, Mapping) and run.get("id"):
            return str(run["id"])
    return str(fallback or "study")


def _attempt_pending_kept_commits(
    root: Path, state_dir: Path, *, fallback_run_id: object = None,
) -> str | None:
    pending = _read_pending_receipts(state_dir)
    discovered = _discover_kept_receipts(root)
    receipt_rels = sorted({*pending, *discovered})
    receipts: list[dict[str, object]] = []
    valid_rels: list[str] = []
    for rel in receipt_rels:
        receipt = _load_receipt_by_rel(root, rel)
        if receipt is None:
            continue
        receipts.append(receipt)
        valid_rels.append(rel)
    if not receipts:
        if pending and discovered == []:
            # Pending obligation names a receipt that no longer resolves:
            # keep it visible instead of silently dropping the record.
            return "a pending kept receipt could not be read"
        return None
    paths: list[str] = []
    for receipt, rel in zip(receipts, valid_rels, strict=True):
        paths.extend(_receipt_paths_for_commit(receipt, rel))
    existing_paths = sorted({path for path in paths if (root / path).is_file()})
    if not existing_paths:
        return None
    from learning_os.app.session import commit_kept_paths

    error = commit_kept_paths(
        root, existing_paths, _commit_run_id(receipts, fallback_run_id),
    )
    if error is not None:
        try:
            _write_pending_receipts(state_dir, valid_rels)
        except (OSError, ValueError) as exc:
            print(
                f"LearningOS: could not record the pending Git commit ({exc}).",
                file=sys.stderr, flush=True,
            )
        return error
    try:
        _write_pending_receipts(state_dir, [])
    except (OSError, ValueError) as exc:
        print(
            f"LearningOS: could not clear the pending Git commit record ({exc}).",
            file=sys.stderr, flush=True,
        )
    return None


def _commit_kept_proposal(root: Path, state_dir: Path, proposal: Proposal) -> None:
    summary = proposal.receipt or {}
    receipt_rel = summary.get("receipt_path")
    if not isinstance(receipt_rel, str):
        return
    receipt = _load_committed_receipt(root, proposal)
    if receipt is None:
        return
    _record_git_obligation(state_dir, proposal.chat_key, receipt_rel)
    error = _attempt_pending_kept_commits(
        root, state_dir,
        fallback_run_id=proposal.payload.get("run_id") or proposal.payload.get("run") or "study",
    )
    if error is not None:
        chat_event(state_dir, proposal.chat_key, "kept-commit-failed", error[:300])


def reconcile_pending_kept_commits(root: Path, state_dir: Path, chat_key: str) -> None:
    """Retry every committed study receipt's unfinished local Git commit."""
    error = _attempt_pending_kept_commits(root, state_dir)
    if error is not None:
        try:
            chat_event(state_dir, chat_key, "kept-commit-pending", error[:300])
        except OSError:
            pass


def _new_study_run_id() -> str:
    return f"run-{observations.today().strftime('%Y%m%d')}-{secrets.token_hex(4)}"


#: A narrow, anchored command, never a keyword search.  Negation, questions,
#: quotes and multi-clause messages are refused before any pattern applies.
_UNDO_FORBIDDEN_RE = re.compile(
    r"[?;\n\"'“”‘’]"
    r"|\b(?:not|never|no|n't|don't|doesn't|isn't|won't|cannot|can't"
    r"|nicht|kein|keine|keinen|keines|nichts|niemals"
    r"|what|how|why|when|where|who|which|does|do|did|is|are|can|could"
    r"|would|should|if|maybe|perhaps|explain|means?|mean"
    r"|was|wie|warum|wieso|ob|wenn|erklär\w*|bedeutet)\b",
    re.IGNORECASE,
)
_EN_TARGET = (
    r"(?:(?:that|this|it)(?:\s+(?:last\s+)?"
    r"(?:run|save|change|one|explanation|connection|exercise))?"
    r"|(?:that\s+last|the\s+last)\s+"
    r"(?:run|save|change|one|explanation|connection|exercise))"
)
_DE_TARGET = (
    r"(?:(?:das|dies|es)(?:\s+(?:letzte\s+)?"
    r"(?:Lauf|Save|Änderung|Erklärung|Verbindung|Aufgabe))?"
    r"|(?:den|die|das)\s+letzten?\s+"
    r"(?:Lauf|Save|Änderung|Erklärung|Verbindung|Aufgabe))"
)
_IMMEDIATE_UNDO_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("take-back", re.compile(rf"^(?:please\s+)?(?:undo|revert)\s+{_EN_TARGET}(?:\s+please)?$", re.I)),
    ("take-back", re.compile(rf"^(?:please\s+)?take\s+{_EN_TARGET}\s+back(?:\s+please)?$", re.I)),
    ("take-back", re.compile(rf"^(?:please\s+)?take\s+back\s+{_EN_TARGET}(?:\s+please)?$", re.I)),
    ("restore", re.compile(rf"^(?:please\s+)?bring\s+{_EN_TARGET}\s+back(?:\s+please)?$", re.I)),
    ("restore", re.compile(rf"^(?:please\s+)?bring\s+back\s+{_EN_TARGET}(?:\s+please)?$", re.I)),
    ("restore", re.compile(rf"^(?:please\s+)?restore\s+{_EN_TARGET}(?:\s+please)?$", re.I)),
    ("reject", re.compile(rf"^(?:please\s+)?reject\s+{_EN_TARGET}(?:\s+please)?$", re.I)),
    ("reject", re.compile(rf"^(?:please\s+)?throw\s+{_EN_TARGET}\s+out(?:\s+for\s+good)?(?:\s+please)?$", re.I)),
    ("reject", re.compile(rf"^(?:please\s+)?throw\s+out\s+{_EN_TARGET}(?:\s+for\s+good)?(?:\s+please)?$", re.I)),
    ("take-back", re.compile(rf"^(?:bitte\s+)?mach\s+(?:{_DE_TARGET})\s+rückgängig(?:\s+bitte)?$", re.I)),
    ("take-back", re.compile(r"^(?:bitte\s+)?rückgängig(?:\s+machen)?(?:\s+bitte)?$", re.I)),
    ("take-back", re.compile(rf"^(?:bitte\s+)?nimm\s+{_DE_TARGET}\s+zurück(?:\s+bitte)?$", re.I)),
    ("restore", re.compile(rf"^(?:bitte\s+)?hol\s+{_DE_TARGET}\s+zurück(?:\s+bitte)?$", re.I)),
    ("restore", re.compile(rf"^(?:bitte\s+)?bring\s+{_DE_TARGET}\s+zurück(?:\s+bitte)?$", re.I)),
    ("reject", re.compile(rf"^(?:bitte\s+)?verwirf\s+{_DE_TARGET}(?:\s+bitte)?$", re.I)),
    ("reject", re.compile(rf"^(?:bitte\s+)?wirf\s+{_DE_TARGET}(?:\s+(?:endgültig|für\s+immer))?\s+(?:raus|weg)(?:\s+bitte)?$", re.I)),
)


def _immediate_undo_command(message: str) -> str | None:
    """Return take-back/reject/restore only for a narrow, unambiguous command."""
    text = " ".join(str(message or "").split())
    if not text or _UNDO_FORBIDDEN_RE.search(text):
        return None
    stripped = text.rstrip(".!").strip()
    for action, pattern in _IMMEDIATE_UNDO_PATTERNS:
        if pattern.fullmatch(stripped):
            return action
    return None


def _settled_at(proposal: Proposal) -> str:
    """When this proposal was confirmed as committed (UTC, the controller's clock)."""
    return next(
        (row.get("at", "") for row in reversed(proposal.history)
         if row.get("state") == "committed"),
        "",
    )


def _latest_committed_contribution(
    root: Path, state_dir: Path, proposal: Proposal,
) -> dict[str, object] | None:
    """Controller-resolved most recent committed study contribution in this chat.

    A private exercise has no receipt in Core, so its own proposal is the record.
    Leaving it out would let "undo that" reach the older public save before it.
    """
    proposals_dir = state_dir / "proposals"
    if not proposals_dir.is_dir():
        return None
    ranked: list[tuple[tuple[str, str], Proposal, dict[str, object]]] = []
    private: list[tuple[str, Proposal]] = []
    for path in sorted(proposals_dir.glob("prop-*.json")):
        item = load_proposal(state_dir, path.stem)
        if (
            item is None
            or item.chat_key != proposal.chat_key
            or item.state != "committed"
            or item.capability not in _STUDY_CAPABILITIES
        ):
            continue
        receipt = _load_committed_receipt(root, item)
        if receipt is None:
            if (item.receipt or {}).get("private_only") is True:
                private.append((_settled_at(item), item))
            continue
        order = (
            str(receipt.get("committed_at") or ""),
            str(receipt.get("id") or ""),
        )
        ranked.append((order, item, receipt))
    if private:
        settled, item = max(private, key=lambda row: row[0])
        if settled > max((_settled_at(row[1]) for row in ranked), default=""):
            run = item.payload.get("run")
            if not isinstance(run, str) or not run:
                return None
            return {
                "capability": item.capability,
                "run_ids": frozenset({run}),
                "action": (
                    "save" if item.capability == "study.save"
                    else _takeback_action(root, item)
                ),
            }
    if not ranked:
        return None
    ranked.sort(key=lambda row: row[0])
    latest_order = ranked[-1][0]
    latest = [row for row in ranked if row[0] == latest_order]
    resolved: list[tuple[str, frozenset[str], str]] = []
    for _order, item, receipt in latest:
        meta = receipt.get("metadata")
        run = meta.get("run") if isinstance(meta, Mapping) else None
        # A take-back is named by its own run or by the run it took back:
        # `study-kept` shows an agent only the second.
        run_ids = frozenset(
            value for value in (
                run.get("id") if isinstance(run, Mapping) else None,
                item.payload.get("run"), item.payload.get("run_id"),
            ) if isinstance(value, str) and value
        )
        if not run_ids:
            return None
        if item.capability == "study.save":
            action = "save"
        else:
            raw_action = meta.get("study_action") if isinstance(meta, Mapping) else None
            action = (
                str(raw_action)
                if isinstance(raw_action, str) and raw_action in {"take-back", "reject", "restore"}
                else _takeback_action(root, item)
            )
        resolved.append((item.capability, run_ids, action))
    if len(set(resolved)) != 1:
        return None
    capability, run_ids, action = resolved[0]
    return {"capability": capability, "run_ids": run_ids, "action": action}


def _immediate_undo_authorized(
    root: Path, state_dir: Path, proposal: Proposal, message: str,
) -> bool:
    command = _immediate_undo_command(message)
    if command is None:
        return False
    latest = _latest_committed_contribution(root, state_dir, proposal)
    if latest is None:
        return False
    latest_capability = str(latest["capability"])
    latest_action = str(latest["action"])
    expected_runs = cast(frozenset[str], latest["run_ids"])
    if latest_capability == "study.save":
        if command == "restore":
            return False
        expected_action = "reject" if command == "reject" else "take-back"
    elif latest_capability == "study.take-back" and latest_action in {"take-back", "reject"}:
        if command == "reject" and latest_action == "take-back":
            expected_action = "reject"
        elif command == "reject":
            return False
        else:
            expected_action = "restore"
    elif latest_capability == "study.take-back" and latest_action == "restore":
        if command == "restore":
            return False
        expected_action = "reject" if command == "reject" else "take-back"
    else:
        return False
    payload = proposal.payload
    if proposal.capability != "study.take-back":
        return False
    if payload.get("run") not in expected_runs or payload.get("ids") is not None:
        return False
    rejected = payload.get("rejected") is True
    restore = payload.get("restore") is True
    if expected_action == "take-back":
        return not rejected and not restore
    if expected_action == "reject":
        return rejected and not restore
    return restore and not rejected


_GUESS_USER_RE = re.compile(
    r"\b(?:i\s+think|i\s+guess|i\s+suspect|my\s+guess|i\s+believe"
    r"|ich\s+denke|ich\s+vermute|ich\s+glaube|meine\s+vermutung)\b",
    re.I,
)
_AUTHORSHIP_USER_RE = re.compile(
    r"\b(?:i\s+(?:wrote|made|authored|solved)|my\s+(?:own\s+)?"
    r"(?:exercise|task|solution|answer|guess)"
    r"|ich\s+habe\b[^.!?\n]{0,40}\b(?:geschrieben|gelöst|gemacht)"
    r"|meine\s+(?:eigene\s+)?(?:aufgabe|lösung|übung|vermutung))\b",
    re.I,
)
_RECORD_USER_RE = re.compile(
    r"\b(?:note|save|keep|record|remember|store|write\s+down"
    r"|notier\w*|merk\s+dir|speicher\w*|behalte\w*|schreib\w*)\b",
    re.I,
)


def _user_authorized_guess(message: str) -> bool:
    if _UNDO_FORBIDDEN_RE.search(message or ""):
        return False
    return bool(
        _GUESS_USER_RE.search(message or "")
        and _RECORD_USER_RE.search(message or "")
    )


def _user_authorized_authorship(message: str) -> bool:
    if _UNDO_FORBIDDEN_RE.search(message or ""):
        return False
    return bool(
        _AUTHORSHIP_USER_RE.search(message or "")
        and _RECORD_USER_RE.search(message or "")
    )


def _needs_attribution_authorization(
    payload: Mapping[str, object],
) -> tuple[bool, bool]:
    needs_guess = False
    needs_authorship = False
    for item in _study_items(payload):
        kind = item.get("type")
        if kind == "guess":
            needs_guess = True
        elif kind == "exercise" and (
            item.get("origin") == "aram" or item.get("solution_by") == "aram"
        ):
            needs_authorship = True
    return needs_guess, needs_authorship


def _attribution_authorized(message: str, payload: Mapping[str, object]) -> bool:
    needs_guess, needs_authorship = _needs_attribution_authorization(payload)
    if needs_guess and not _user_authorized_guess(message):
        return False
    if needs_authorship and not _user_authorized_authorship(message):
        return False
    return True


def _split_study_save_proposed(proposed: object) -> list[object]:
    if not isinstance(proposed, dict) or proposed.get("capability") != "study.save":
        return [proposed]
    raw = proposed.get("payload_json")
    if not isinstance(raw, str):
        return [proposed]
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return [proposed]
    if not isinstance(payload, dict):
        return [proposed]
    items = payload.get("items")
    if not isinstance(items, list):
        return [proposed]
    private: list[object] = []
    public: list[object] = []
    for item in items:
        if (
            isinstance(item, Mapping)
            and item.get("type") == "exercise"
            and item.get("origin") not in ("aram", "agent")
        ):
            private.append(item)
        else:
            public.append(item)
    if not private or not public:
        return [proposed]
    base = {key: value for key, value in payload.items() if key != "items"}
    return [
        {
            **proposed,
            "payload_json": json.dumps({**base, "items": group}, ensure_ascii=False),
        }
        for group in (private, public)
    ]


def _clean_study_reason(message: str) -> str:
    text = message.strip()
    text = re.sub(r"^seal_envelope:\s*", "", text)
    if "\n" in text:
        text = next((line.strip() for line in text.splitlines() if line.strip()), text)
    text = text.removesuffix("; fix the payload and seal again").strip()
    if text.startswith("Not saved, "):
        text = text[len("Not saved, "):]
    elif text.startswith("Not saved: "):
        text = text[len("Not saved: "):]
    return text


def _study_failure_line(
    root: Path, lang: str, message: str, *, capability: str = "study.save",
) -> str:
    reason = _clean_study_reason(message)
    if capability == "study.take-back":
        return render_line(lang, "not-taken-back", reason=reason)
    match = re.search(r"exists already as ([a-z0-9][a-z0-9-]*)", reason)
    if match is not None:
        repo = load_repo(root)
        note = repo.notes.get(match.group(1))
        if note is not None:
            title = str(note.meta.get("title") or note.id)
            created = str(note.meta.get("created") or observations.today().isoformat())
            return render_line(lang, "already", title=title, date=note_form.day(created))
    if lang != "de" and reason.startswith("item "):
        return f"Not saved, {reason}"
    return render_line(lang, "not-saved", reason=reason)


def _study_check_result(
    root: Path, proposal: Proposal, state_dir: Path,
) -> dict[str, object]:
    record = _read_record(proposal.file(state_dir, "check"))
    snapshot = record.get("expected_snapshot")
    if not isinstance(snapshot, str):
        return {}
    try:
        result_payload, _writes = preview_registered_operation(
            root,
            proposal.capability,
            proposal.payload,
            request_id=proposal.request_id,
            idempotency_key=proposal.key,
            channel=proposal.gateway_channel,
            approval_kind="operator-approval",
            snapshot=snapshot,
            expected_revisions=record.get("expected_revisions", {}),
        )
    except (ChatRefusal, WriteRefused, OSError):
        return {}
    return result_payload


def _takeback_action(root: Path, proposal: Proposal) -> str:
    payload = proposal.payload
    if payload.get("rejected") is True:
        return "reject"
    if payload.get("restore") is True:
        return "restore"
    run_value = payload.get("run")
    if isinstance(run_value, str):
        from learning_os.app.handlers.study import receipt_documents
        from learning_os.store.receipt_chain import receipt_run

        for receipt in receipt_documents(root):
            if receipt.get("capability") != "study.take-back":
                continue
            run = receipt_run(receipt)
            if isinstance(run, Mapping) and run.get("id") == run_value:
                return "restore"
    return "take-back"


def _study_success_lines(root: Path, proposal: Proposal, lang: str) -> list[str]:
    receipt = _load_committed_receipt(root, proposal)
    summary = proposal.receipt if isinstance(proposal.receipt, Mapping) else {}
    domain_raw = summary.get("domain_result")
    domain = domain_raw if isinstance(domain_raw, Mapping) else None
    if receipt is None and domain is None:
        return []
    repo = load_repo(root)
    meta_raw = receipt.get("metadata") if receipt is not None else {}
    meta = cast("Mapping[str, object]", meta_raw) if isinstance(meta_raw, Mapping) else {}
    run_raw = meta.get("run")
    run = cast("Mapping[str, object]", run_raw) if isinstance(run_raw, Mapping) else {}
    items_raw = run.get("items")
    run_items = [
        cast("Mapping[str, object]", row) for row in items_raw
        if isinstance(row, Mapping)
    ] if isinstance(items_raw, list) else []
    if proposal.capability == "study.save":
        lines: list[str] = []
        raw_notes = domain.get("notes") if domain is not None else []
        private_rows = [
            cast("Mapping[str, object]", row) for row in raw_notes
            if isinstance(row, Mapping) and row.get("private")
        ] if isinstance(raw_notes, list) else []
        private_index = 0
        for index, item in enumerate(_study_items(proposal.payload)):
            run_item = run_items[index] if index < len(run_items) else {}
            item_id = str(run_item.get("id") or "")
            kind = str(item.get("type") or "")
            if kind == "exercise" and item.get("origin") not in ("aram", "agent"):
                row = private_rows[private_index] if private_index < len(private_rows) else {}
                private_index += 1
                title = str(
                    row.get("title")
                    or exercise_title(item.get("number"), str(item.get("task") or ""))
                )
                lines.append(render_line(lang, "saved-private", title=title))
                continue
            if kind == "explanation":
                note = repo.notes.get(item_id)
                concepts = note.meta.get("concepts") if note is not None else None
                topics = ", ".join(_concept_labels(repo, concepts)) or _topic_label(
                    repo, item.get("about")
                )
                title = str(
                    item.get("title")
                    or (note.meta.get("title") if note is not None else "")
                    or ""
                )
                lines.append(render_line(
                    lang, "saved", title=title, topics=topics,
                    place=_place_from_handles(item.get("pages")),
                ))
            elif kind == "connection":
                a = _topic_label(repo, item.get("from"))
                b = _topic_label(repo, item.get("to"))
                lines.append(render_line(
                    lang, "saved-link", A=a,
                    phrase=_relation_phrase(item.get("kind"), lang), B=b,
                    reason=str(item.get("reason") or ""),
                    place=_place_from_handle(item.get("page")),
                ))
            elif kind == "guess":
                lines.append(render_line(
                    lang, "saved-guess",
                    A=_topic_label(repo, item.get("from")),
                    B=_topic_label(repo, item.get("to")),
                ))
            elif kind == "exercise":
                note = repo.notes.get(item_id)
                title = str(
                    (note.meta.get("title") if note is not None else "")
                    or item.get("about") or "exercise"
                )
                if title.startswith("Exercise "):
                    title = title[len("Exercise "):]
                concepts = note.meta.get("concepts") if note is not None else None
                topics = ", ".join(_concept_labels(repo, concepts)) or _topic_label(
                    repo, item.get("about")
                )
                lines.append(render_line(lang, "saved-task", title=title, topics=topics))
        return lines
    action = (
        str(domain.get("action"))
        if domain is not None and domain.get("action")
        else _takeback_action(root, proposal)
    )
    if domain is not None and isinstance(domain.get("changed_ids"), list):
        changed_ids = [str(item) for item in cast(list[object], domain["changed_ids"])]
    else:
        raw_changed = meta.get("updated_ids")
        changed_ids = (
            [str(item) for item in raw_changed] if isinstance(raw_changed, list)
            else [str(row.get("id") or "") for row in run_items]
        )
    titles = [
        str(_kept_label(root, repo, item_id).get("title") or item_id)
        for item_id in changed_ids if item_id
    ]
    joined = ", ".join(titles) if titles else str(proposal.payload.get("run") or "it")
    if action == "reject":
        return [render_line(lang, "thrown-out", title=title) for title in (titles or [joined])]
    key = "brought-back" if action == "restore" else "taken-back"
    return [render_line(lang, key, titles=joined)]


def _study_recovered_titles(root: Path, proposal: Proposal) -> str:
    repo = load_repo(root)
    if proposal.capability == "study.save":
        titles: list[str] = []
        for item in _study_items(proposal.payload):
            kind = str(item.get("type") or "")
            if kind == "explanation":
                titles.append(str(item.get("title") or "explanation"))
            elif kind == "connection":
                a = _topic_label(repo, item.get("from"))
                b = _topic_label(repo, item.get("to"))
                titles.append(f"{a} {_relation_phrase(item.get('kind'), 'en')} {b}")
            elif kind == "guess":
                titles.append(
                    f"{_topic_label(repo, item.get('from'))} and "
                    f"{_topic_label(repo, item.get('to'))}"
                )
            elif kind == "exercise":
                if item.get("origin") not in ("aram", "agent"):
                    titles.append(exercise_title(
                        item.get("number"), str(item.get("task") or ""),
                    ))
                else:
                    titles.append(str(item.get("about") or "exercise"))
        return ", ".join(titles) or "study item"
    receipt = _load_committed_receipt(root, proposal)
    titles = []
    if receipt is not None:
        meta_raw = receipt.get("metadata")
        meta = cast("Mapping[str, object]", meta_raw) if isinstance(meta_raw, Mapping) else {}
        run_raw = meta.get("run")
        run = cast("Mapping[str, object]", run_raw) if isinstance(run_raw, Mapping) else {}
        raw_items = run.get("items")
        if isinstance(raw_items, list):
            for row in raw_items:
                if isinstance(row, Mapping) and row.get("id"):
                    item_id = str(row["id"])
                    titles.append(str(_kept_label(root, repo, item_id).get("title") or item_id))
    return ", ".join(titles) or str(proposal.payload.get("run") or "study item")


def _study_failure_message(root: Path, state_dir: Path, proposal: Proposal, lang: str) -> None:
    print(_study_failure_line(
        root, lang, proposal.error or "Core did not confirm the change.",
        capability=proposal.capability,
    ), flush=True)


def _announce_study_success(
    root: Path, state_dir: Path, proposal: Proposal, lang: str,
) -> None:
    summary = proposal.receipt or {}
    receipt_rel = summary.get("receipt_path")
    if isinstance(receipt_rel, str):
        _record_git_obligation(state_dir, proposal.chat_key, receipt_rel)
    for line in _study_success_lines(root, proposal, lang):
        print(line, flush=True)
    proposal.announced = True
    proposal.save(state_dir, "committed")
    _commit_kept_proposal(root, state_dir, proposal)


def check_and_seal(
    root: Path,
    state_dir: Path,
    request: ChatRequest,
    chat: ChatMap,
    validated: ValidatedProposal,
    *,
    provider: ChatProvider = CODEX_PROVIDER,
    delegated: bool = False,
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
        delegated=delegated and validated.capability in _STUDY_CAPABILITIES,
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
        elif validated.capability == "program.semester.update":
            pkg_bytes = yaml.safe_dump(validated.payload, sort_keys=False, allow_unicode=True).encode("utf-8")
            pkg_path = proposal.package_file(state_dir)
            write_new_private(pkg_path, pkg_bytes)
            pkg_payload: dict[str, object] = {
                "file": str(pkg_path),
                "file_sha256": _sha(pkg_bytes),
            }
            pkg_sha = _sha(_json_bytes(pkg_payload))
            proposal.payload = pkg_payload
            proposal.payload_sha256 = pkg_sha
            validated = replace(validated, payload=pkg_payload, payload_sha256=pkg_sha)
        write_new_private(payload_path, _json_bytes(validated.payload))
        check_args = [
            "--capability", validated.capability, "--payload", f"@{payload_path}", "--key", proposal.key,
            *common, "--guards", "auto", "--check-out", str(check_path),
        ]
        # A study save needs no review evidence, so one call checks it and seals it.
        in_one_call = validated.capability in _STUDY_CAPABILITIES
        if in_one_call:
            check_args += ["--out", str(envelope_path)]
        if proposal.delegated:
            checked = _run_study_tool(root, "seal", check_args, timeout=120)
        else:
            checked = run_core(root, "seal_envelope.py", check_args, timeout=120)
        if not check_path.is_file():
            raise ChatRefusal(checked.stderr.strip()[-1800:] or "Core returned no check record.")
        record = _read_record(check_path)
        if checked.returncode or record.get("ok") is not True:
            raise ChatRefusal(check_refusal_message(record))
        preview = render_preview(root, proposal, validated, record, provider=provider)
        format_approval_message(proposal, preview, "AAAA")
        seal_args = ["--guards-from", str(check_path), *common, "--out", str(envelope_path)]
        if in_one_call:
            # Approval and the gateway's fresh guarded submit remain separate.
            sealed = checked
        else:
            sealed = run_core(root, "seal_envelope.py", seal_args, timeout=120)
        if sealed.returncode or envelope_path.is_symlink() or not envelope_path.is_file():
            raise ChatRefusal(sealed.stderr.strip()[-1800:] or "Core did not seal the checked change.")
        envelope_bytes = envelope_path.read_bytes()
        write_private(envelope_path, envelope_bytes)
        envelope = _read_record(envelope_path)
        snapshot = envelope.get("expected_snapshot")
        if (envelope.get("payload") != validated.payload or envelope.get("request_id") != proposal.request_id
                or envelope.get("idempotency_key") != proposal.key or not isinstance(snapshot, str)
                or snapshot != record.get("expected_snapshot")
                or envelope.get("expected_revisions") != record.get("expected_revisions")):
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


def present(
    state_dir: Path,
    proposal: Proposal,
    preview: str,
    *,
    prefix: str = "",
    line_key: str | None = None,
    lang: str = "en",
) -> None:
    if proposal.state != "checked" or proposal.preview_sha256 != _sha(preview.encode()):
        raise ChatRefusal("The proposal preview changed before it could be shown.")
    code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
    if line_key is not None:
        output = prefix + render_line(lang, line_key, preview=preview, CODE=code) + "\n"
    else:
        output = prefix + format_approval_message(proposal, preview, code)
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


def _verify_package_artifact(state_dir: Path, proposal: Proposal) -> str | None:
    try:
        require_private_directory(state_dir)
        require_private_directory(state_dir / "proposals")
    except (ChatRefusal, OSError):
        return "The kept package artifact changed: unsafe saved chat state permissions or symlink."
    pkg_path = proposal.package_file(state_dir)
    if proposal.payload.get("file") != str(pkg_path):
        return "The kept package artifact changed."
    expected_sha = proposal.payload.get("file_sha256")
    if not isinstance(expected_sha, str) or _SHA256_TOKEN_RE.fullmatch(expected_sha) is None:
        return "The kept package artifact changed."
    try:
        pkg_bytes = read_verified_private_file(pkg_path)
    except (OSError, ValueError):
        return "The kept package artifact changed."
    if _sha(pkg_bytes) != expected_sha:
        return "The kept package artifact changed."
    payload_path = proposal.file(state_dir, "payload")
    try:
        payload_bytes = read_verified_private_file(payload_path)
    except (OSError, ValueError):
        return "The kept proposal payload changed."
    if _sha(payload_bytes) != proposal.payload_sha256:
        return "The kept proposal payload changed."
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
    elif proposal.capability == "program.semester.update":
        pkg_error = _verify_package_artifact(state_dir, proposal)
        if pkg_error is not None:
            proposal.error = pkg_error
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
        if proposal.delegated and proposal.capability in _STUDY_CAPABILITIES:
            code, result = _study_gateway_result(
                root, proposal, env_bytes.decode("utf-8"), timeout=120,
            )
        else:
            code, result = gateway_result(root, "los.py", [
                "capability", proposal.capability, "--payload-file", str(path),
            ], timeout=120)
    except subprocess.SubprocessError:
        chat_event(state_dir, proposal.chat_key, "submission-unconfirmed")
        return
    receipt = matching_receipt(root, result, proposal.request_id, proposal.key)
    if code == 0 and receipt is not None:
        domain_result = result.get("result")
        proposal.receipt = (
            {**receipt, "domain_result": domain_result}
            if proposal.capability in _STUDY_CAPABILITIES
            and isinstance(domain_result, dict)
            else receipt
        )
        proposal.error = None
        proposal.save(state_dir, "committed")
        return
    private_result = result.get("result")
    if (
        code == 0
        and proposal.capability in _STUDY_CAPABILITIES
        and result.get("ok") is True
        and result.get("request_id") == proposal.request_id
        and result.get("idempotency_key") == proposal.key
        and result.get("capability") == proposal.capability
        and result.get("transaction_id") is None
        and result.get("receipt_path") is None
        and isinstance(private_result, dict)
        and private_result.get("ok") is True
        and private_result.get("private_only") is True
    ):
        proposal.receipt = {
            "private_only": True,
            "domain_result": private_result,
        }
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
        if proposal.vault_path != str(root):
            continue
        if proposal.chat_key == current_key:
            was_unsettled = proposal.state in _UNSETTLED
            if was_unsettled:
                submit(root, state_dir, proposal)
            if proposal.state == "committed" and (
                was_unsettled
                or (
                    proposal.capability in _STUDY_CAPABILITIES
                    and not proposal.announced
                )
            ):
                committed_for_current.append(proposal)
            continue
        if proposal.state not in _UNSETTLED:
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
    if receipt.get("private_only") and proposal.capability in _STUDY_CAPABILITIES:
        return "private study folder"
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


def _supersede_pending(
    state_dir: Path, request: ChatRequest, chat: ChatMap, proposal: Proposal,
) -> None:
    if chat.pending_proposal_id and chat.pending_proposal_id != proposal.proposal_id:
        prior = load_proposal(state_dir, chat.pending_proposal_id)
        if prior and prior.chat_key == request.key and (
            prior.state in _PREVIEW_STATES
            or (prior.state == "lapsed" and prior.turn == chat.turns - 1)
        ):
            prior.save(state_dir, "superseded")


def _present_study_pending(
    root: Path,
    state_dir: Path,
    request: ChatRequest,
    chat: ChatMap,
    proposal: Proposal,
    preview: str,
    *,
    permission_state: Mapping[str, object],
    lang: str,
    takeback: bool,
) -> ChatMap:
    _supersede_pending(state_dir, request, chat, proposal)
    new_chat = replace(chat, pending_proposal_id=proposal.proposal_id)
    save_map(state_dir, request.key, new_chat)
    state = str(permission_state.get("state") or "missing")
    prefix = ""
    if state == "expired":
        expires = permission_state.get("expires")
        date_text = (
            note_form.day(expires)
            if isinstance(expires, str) and expires else ""
        )
        prefix = render_line(lang, "expired", date=date_text, preview=preview) + "\n\n"
    elif state != "active":
        prefix = render_line(lang, "switched-off", preview=preview) + "\n\n"
    if takeback and state == "active":
        present(state_dir, proposal, preview, line_key="ask-code", lang=lang)
    else:
        present(state_dir, proposal, preview, prefix=prefix)
    return new_chat


def _study_refusal_hint(error: str) -> str:
    """Summarise known refusals without echoing titles, quotes, stderr or private paths."""
    reason = _clean_study_reason(error)
    if "compared names none of the notes that come closest" in reason:
        ids = re.findall(r"\((note-[a-z0-9-]{1,72})\)", reason)[:5]
        return "missing comparison with close notes" + (" " + ", ".join(ids) if ids else "")
    match = re.search(r"exists already as (note-[a-z0-9-]{1,72})\b", reason)
    if match:
        return "already kept as " + match[1]
    limit = re.search(r"the ([a-z_]{1,30}) has \d+ characters, at most (\d{1,5})", reason)
    if limit:
        return f"{limit[1]} exceeds {limit[2]} characters"
    for marker, hint in (
        ("same language", "the claims need both German and English"),
        ("belongs to no registered source", "unregistered page source"),
        ("nothing to take back", "no eligible untouched item"),
        ("stale", "the checked state changed"),
        ("invalid", "invalid study proposal"),
    ):
        if marker in reason:
            return hint
    return "check failed, review the proposal before retrying"


def _study_result(
    chat: ChatMap, capability: str, error: str | None = None, *, uncertain: bool = False,
) -> ChatMap:
    # Private and public parts can succeed or fail independently.
    status = "applied"
    if uncertain:
        status = "application unconfirmed, check study-kept before retrying"
    elif error is not None:
        status = "not saved" if capability == "study.save" else "not applied"
        status += " (" + _study_refusal_hint(error) + ")"
    summary = f"{capability} {status}"
    return replace(chat, study_feedback="\n".join(filter(None, (chat.study_feedback, summary)))[-1024:])


def _submitted_study_result(chat: ChatMap, proposal: Proposal) -> ChatMap:
    return _study_result(
        chat, proposal.capability, proposal.error or "unconfirmed",
        uncertain=proposal.state in _UNSETTLED,
    )


def study_turn_context(state_dir: Path, request: ChatRequest, chat: ChatMap | None) -> str:
    """The last controller result, sent as data on this chat's next model turn only."""
    if (chat is None or chat.state == "reset" or chat.chat_id != request.chat_id
            or chat.vault_path != str(request.context.vault_path)):
        return ""
    lines = [chat.study_feedback] if chat.study_feedback else []
    # handle_reply may already have expired, rejected or applied the previous preview.
    # Its state file is authoritative. Never copy a preview, challenge or code digest.
    proposal = load_proposal(state_dir, chat.pending_proposal_id) if chat.pending_proposal_id else None
    if (proposal and proposal.chat_key == request.key and proposal.turn == chat.turns
            and proposal.vault_path == chat.vault_path and proposal.chat_id == chat.chat_id
            and proposal.capability in _STUDY_CAPABILITIES):
        status = {
            "checked": "checked, not applied",
            "presented": "awaiting user confirmation, not applied",
            "lapsed": "confirmation expired on follow-up, not applied",
            "rejected": "user declined, not applied",
            "committed": "applied",
            "stale": "checked state changed, not applied",
        }.get(proposal.state, "application not confirmed")
        if proposal.state == "failed":
            status = "failed (" + _study_refusal_hint(proposal.error or "") + ")"
        lines.append(f"{proposal.capability} {status}")
    return "Previous study result\n" + "\n".join(lines) if lines else ""


def _process_study_validated(
    root: Path,
    state_dir: Path,
    request: ChatRequest,
    chat: ChatMap,
    validated: ValidatedProposal,
    *,
    provider: ChatProvider,
    permission: Mapping[str, object],
    lang: str,
) -> ChatMap:
    capability = validated.capability
    state = str(permission.get("state") or "missing")
    active = state == "active"
    attempts = 0
    while attempts < 3:
        attempts += 1
        try:
            proposal, preview = check_and_seal(
                root, state_dir, request, chat, validated,
                provider=provider, delegated=active,
            )
        except (ChatRefusal, OSError) as exc:
            message = str(exc)
            lowered = message.lower()
            if active and capability == "study.save" and attempts < 3 and (
                "snapshot changed" in lowered or "stale" in lowered
            ):
                continue
            print(_study_failure_line(root, lang, message, capability=capability), flush=True)
            return _study_result(chat, capability, message)
        if capability == "study.save":
            if active:
                if not _attribution_authorized(request.user_message, proposal.payload):
                    proposal.delegated = False
                    return _present_study_pending(
                        root, state_dir, request, chat, proposal, preview,
                        permission_state=permission, lang=lang, takeback=False,
                    )
                proposal.save(state_dir, "approved")
                submit(root, state_dir, proposal)
                if proposal.state == "committed":
                    _announce_study_success(root, state_dir, proposal, lang)
                    return _study_result(chat, capability)
                if proposal.state == "stale" and attempts < 3:
                    continue
                print(
                    _study_failure_line(
                        root, lang, proposal.error or "Core did not confirm the save."
                    ),
                    flush=True,
                )
                return _submitted_study_result(chat, proposal)
            proposal.delegated = False
            return _present_study_pending(
                root, state_dir, request, chat, proposal, preview,
                permission_state=permission, lang=lang, takeback=False,
            )
        if capability == "study.take-back":
            if active:
                result = _study_check_result(root, proposal, state_dir)
                stays_raw = result.get("stays")
                untouched = isinstance(stays_raw, list) and not stays_raw
                if untouched and _immediate_undo_authorized(
                    root, state_dir, proposal, request.user_message,
                ):
                    proposal.save(state_dir, "approved")
                    submit(root, state_dir, proposal)
                    if proposal.state == "committed":
                        _announce_study_success(root, state_dir, proposal, lang)
                        return _study_result(chat, capability)
                    if proposal.state == "stale" and attempts < 3:
                        continue
                    print(
                        _study_failure_line(
                            root, lang,
                            proposal.error or "Core did not confirm the take-back.",
                            capability=capability,
                        ),
                        flush=True,
                    )
                    return _submitted_study_result(chat, proposal)
                proposal.delegated = False
                return _present_study_pending(
                    root, state_dir, request, chat, proposal, preview,
                    permission_state=permission, lang=lang, takeback=True,
                )
            proposal.delegated = False
            return _present_study_pending(
                root, state_dir, request, chat, proposal, preview,
                permission_state=permission, lang=lang, takeback=True,
            )
    return chat


def _finish_study_turn(
    root: Path,
    state_dir: Path,
    request: ChatRequest,
    chat: ChatMap,
    scope: Scope,
    proposed: object,
    *,
    provider: ChatProvider,
    lang: str,
) -> None:
    from learning_os.app.handlers.study import study_permission_state

    parts = _split_study_save_proposed(proposed)
    run_id = _new_study_run_id()
    permission = study_permission_state(root)
    previous_pending = chat.pending_proposal_id
    for part in parts:
        if chat.pending_proposal_id != previous_pending:
            # One confirmation slot. Never replace a challenge just printed.
            message = ("Bitte den zweiten Teil nach der Bestätigung separat speichern."
                       if lang == "de" else "Request the second save separately after confirmation.")
            print(message, flush=True)
            chat = _study_result(chat, "study.save", message)
            break
        try:
            validated = validate_proposal(root, part, scope, request.user_message)
        except ChatRefusal as exc:
            cap = str(part.get("capability") or "study.save") if isinstance(part, Mapping) else "study.save"
            print(_study_failure_line(root, lang, str(exc), capability=cap), flush=True)
            chat = _study_result(chat, cap, str(exc))
            continue
        if validated.capability == "study.save":
            payload = dict(validated.payload)
            payload["run"] = run_id
            validated = replace(
                validated, payload=payload, payload_sha256=_sha(_json_bytes(payload)),
            )
        elif validated.capability == "study.take-back":
            payload = dict(validated.payload)
            payload["run_id"] = run_id
            validated = replace(
                validated, payload=payload, payload_sha256=_sha(_json_bytes(payload)),
            )
        else:
            continue
        chat = _process_study_validated(
            root, state_dir, request, chat, validated,
            provider=provider, permission=permission, lang=lang,
        )
    if chat.study_feedback:
        save_map(state_dir, request.key, chat)


def announce_recovered_study(
    root: Path, state_dir: Path, proposal: Proposal, lang: str,
) -> str:
    """Print and persist the truth for a kept study save recovered after a crash."""
    summary = proposal.receipt or {}
    receipt_rel = summary.get("receipt_path")
    if isinstance(receipt_rel, str):
        _record_git_obligation(state_dir, proposal.chat_key, receipt_rel)
    titles = _study_recovered_titles(root, proposal)
    line = render_line(lang, "restored-after-crash", titles=titles)
    print(line, flush=True)
    proposal.announced = True
    proposal.save(state_dir, "committed")
    _commit_kept_proposal(root, state_dir, proposal)
    return line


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
            lang = message_language(request.user_message)
            if proposal.state == "committed" and proposal.receipt:
                if proposal.capability in _STUDY_CAPABILITIES:
                    _announce_study_success(root, state_dir, proposal, lang)
                elif is_publish_proposal:
                    print(
                        f"Created the public-intended local note ({receipt_label(proposal)}; "
                        "uncommitted in working tree, not committed or pushed to GitHub)."
                    )
                else:
                    print(f"Applied the checked change ({receipt_label(proposal)}).")
            elif proposal.capability in _STUDY_CAPABILITIES:
                print(
                    _study_failure_line(
                        root, lang,
                        proposal.error or "Core has yet to confirm the approved change.",
                        capability=proposal.capability,
                    ),
                    flush=True,
                )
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


def _print_answer_around(
    root: Path,
    state_dir: Path,
    request: ChatRequest,
    chat: ChatMap,
    scope: Scope,
    raw: str,
    shown_answer: str,
    question: str | None,
) -> ChatMap:
    turn = TURN_AROUND.get()
    open_unit = turn.open_unit if turn is not None else scope.unit_id
    looked_topics = turn.looked_topics if turn is not None else ()
    lines_mode = turn.lines_mode if turn is not None else "once"
    found_topics = turn.found if turn is not None else ()
    page = first_page_mention(shown_answer)
    try:
        outcome = render_answer_around(
            root,
            message=request.user_message,
            raw_answer=raw,
            shown_answer=shown_answer,
            open_unit=open_unit,
            looked_topics=looked_topics,
            shown=chat.shown,
            lines_mode=lines_mode,
        )
    except Exception as exc:  # noqa: BLE001 - best-effort enrichment never blocks an answer
        chat_event(state_dir, request.key, "around-failed", type(exc).__name__)
        if question is not None:
            fallback_topic = (
                found_topics[0] if found_topics
                else (looked_topics[0] if looked_topics else None)
            )
            try:
                chat_question(
                    state_dir, request.key, question,
                    topic=fallback_topic, found=found_topics, page=page,
                )
            except Exception:  # noqa: BLE001 - never cost the answer because the log failed
                chat_event(state_dir, request.key, "question-log-failed")
        return chat
    if outcome.settled_reason == "invalid":
        chat_event(state_dir, request.key, "around-settled", "invalid")
    if outcome.lines_text:
        print(f"\n{outcome.lines_text}", flush=True)
    if outcome.no_page_text:
        prefix = "\n" if not outcome.lines_text else ""
        print(f"{prefix}{outcome.no_page_text}", flush=True)
    if outcome.target_key is not None:
        updated_shown: dict[str, list[str]] = {
            k: list(v) for k, v in (chat.shown or {}).items()
        }
        updated_shown["last"] = [outcome.target_key, outcome.lang]
        if outcome.lines_printed:
            seen_lines = updated_shown.get("lines", [])
            if outcome.target_key not in seen_lines:
                seen_lines.append(outcome.target_key)
            updated_shown["lines"] = seen_lines
        if updated_shown != (chat.shown or {}):
            chat = replace(chat, shown=updated_shown)
            save_map(state_dir, request.key, chat)
    if question is not None:
        topic = outcome.question_topic or (
            found_topics[0] if found_topics
            else (looked_topics[0] if looked_topics else None)
        )
        try:
            chat_question(
                state_dir, request.key, question,
                topic=topic, found=found_topics, page=page, ended=outcome.ended,
            )
        except Exception:  # noqa: BLE001 - never cost the answer because the log failed
            chat_event(state_dir, request.key, "question-log-failed")
    return chat


def finish_answer(
    root: Path,
    state_dir: Path,
    request: ChatRequest,
    chat: ChatMap,
    scope: Scope,
    raw: str,
    *,
    provider: ChatProvider = CODEX_PROVIDER,
    decoded: tuple[str, object] | None = None,
) -> None:
    answer, proposed = decode_answer(raw, provider=provider) if decoded is None else decoded
    turn = TURN_AROUND.get()
    control = turn.control if turn is not None else None
    if control is None:
        control = apply_pre_capture_controls(
            root, message=request.user_message, scope=scope, turn_key=f"{request.key}:{chat.turns}",
        )
        if control.notice:
            print(control.notice, flush=True)
    print(answer or "(no answer text)", flush=True)
    chat = _print_answer_around(root, state_dir, request, chat, scope, raw, answer, control.question)
    noted = commit_noted_candidates(
        root,
        raw_answer=raw,
        scope=scope,
        turn_key=f"{request.key}:{chat.turns}",
        control=control,
        lecture=turn.open_unit if turn is not None else None,
        lang=message_language(request.user_message),
    )
    if noted.notice:
        print(f"\n{noted.notice}", flush=True)
    if proposed is None:
        return
    if (
        isinstance(proposed, Mapping)
        and proposed.get("capability") in _STUDY_CAPABILITIES
    ):
        _finish_study_turn(
            root, state_dir, request, chat, scope, proposed,
            provider=provider, lang=message_language(request.user_message),
        )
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
