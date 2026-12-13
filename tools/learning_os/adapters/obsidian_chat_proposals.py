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
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from uuid import uuid4

from learning_os.adapters.obsidian_chat_core import (
    ChatMap,
    ChatRefusal,
    ChatRequest,
    Scope,
    chat_event,
    chat_lock,
    gateway_result,
    matching_receipt,
    named_ids,
    normalize_user_message,
    parse_capability_hint,
    result_error,
    run_core,
    sandbox_markers_present,
    save_map,
    utc_now,
    write_private,
)
from learning_os.adapters.obsidian_chat_provider import (
    CODEX_PROVIDER,
    ChatProvider,
    provider_gateway_channel,
    provider_request_id_prefix,
)
from learning_os.app.check import check_refusal_message
from learning_os.app.pipeline import preview_registered_operation
from learning_os.derive.learning_runtime import read_stage_results
from learning_os.domain.codes import REVISION_CONFLICT, STALE_SNAPSHOT
from learning_os.domain.failures import WriteRefused
from learning_os.store.contracts.json_schema import load_standalone_validator
from learning_os.store.contracts.write_scopes import path_segment, write_target
from learning_os.store.loader import load_repo

ALLOWLIST = frozenset({"stage.progress.update", "learner.stage-result.append", "stage.note.write"})
_SCHEMAS = Path(__file__).with_suffix("")
_HINTS = {"stage-progress": "stage.progress.update", "stage-note": "stage.note.write",
          "stage-result": "learner.stage-result.append"}
_PROPOSAL_ID = re.compile(r"prop-[a-f0-9]{8}-[1-9][0-9]*-[a-f0-9]{8}")
_APPROVALS = frozenset({"yes", "ja", "approve", "apply"})
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_REPLY = re.compile(r"(?:yes|ja) ([a-hj-np-z2-9]{4})")
_CODE_ATTEMPT = re.compile(r"(?:yes|ja|approve|apply) [a-z0-9]{4}")
_REJECTIONS = frozenset({"no", "nein"})
_UNSETTLED = frozenset({"approved", "submitting"})
_PREVIEW_STATES = frozenset({"checked", "presented"})
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")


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

    def save(self, state_dir: Path, state: str) -> None:
        self.state = state
        self.history.append({"state": state, "at": utc_now()})
        write_private(self.file(state_dir, "state"), _json_bytes(asdict(self)))


def _json_bytes(data: object) -> bytes:
    return (json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n").encode()


def _sha(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


@dataclass(frozen=True)
class ValidatedProposal:
    capability: str
    payload: dict[str, object]
    payload_sha256: str
    unit_id: str
    stage_id: str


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
    if any(key.endswith(("_file", "_sha256")) or
           (isinstance(value, str) and value.startswith("@")) for key, value in payload.items()):
        raise ChatRefusal("The proposal must use inline values for supported fields.")
    schema_path = _SCHEMAS / f"{capability}.schema.json"
    if not schema_path.is_file():
        raise ChatRefusal("The proposal schema is unavailable.")
    validator = load_standalone_validator(schema_path)
    error = next(validator.iter_errors(payload), None)
    if error is not None:
        field_name = ".".join(str(part) for part in error.absolute_path) or "payload"
        raise ChatRefusal(f"The proposal has an invalid {field_name} field.")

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


def render_preview(
    root: Path, proposal: Proposal, validated: ValidatedProposal, record: dict[str, object],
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
            note_lines = new.splitlines()
            lines = [f"Create stage note {label}", *note_lines[:40]]
            if len(note_lines) > 40:
                lines.append(f"… {len(note_lines) - 40} more lines")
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
    if len(body) > 78:
        body = body[:77] + [f"… {len(body) - 77} more lines"]
    writes = record.get("writes")
    warnings = record.get("warnings_delta")
    paths = [str(path) for path in writes] if isinstance(writes, list) else []
    warning_count = len(warnings) if isinstance(warnings, (list, dict)) else 0
    body.append(f"Core check: passed · writes {len(paths)} files: {', '.join(paths)} · "
                f"new warnings: {warning_count or 'none'}")
    return "\n".join(body)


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
    write_private(payload_path, _json_bytes(validated.payload))
    common = ["--request-id", proposal.request_id, "--channel", proposal.gateway_channel,
              "--approval-kind", "operator-approval"]
    try:
        checked = run_core(root, "seal_envelope.py", [
            "--capability", validated.capability, "--payload", f"@{payload_path}", "--key", proposal.key,
            *common, "--guards", "auto", "--check-out", str(check_path),
        ], timeout=120)
        if not check_path.is_file():
            raise ChatRefusal(checked.stderr.strip()[-1800:] or "Core returned no check record.")
        record = _read_record(check_path)
        if checked.returncode or record.get("ok") is not True:
            raise ChatRefusal(check_refusal_message(record))
        preview = render_preview(root, proposal, validated, record)
        sealed = run_core(root, "seal_envelope.py", [
            "--guards-from", str(check_path), *common, "--out", str(envelope_path),
        ], timeout=120)
        if sealed.returncode or not envelope_path.is_file():
            raise ChatRefusal(sealed.stderr.strip()[-1800:] or "Core did not seal the checked change.")
        envelope = _read_record(envelope_path)
        snapshot = envelope.get("expected_snapshot")
        if (envelope.get("payload") != validated.payload or envelope.get("request_id") != proposal.request_id
                or envelope.get("idempotency_key") != proposal.key or not isinstance(snapshot, str)
                or snapshot != record.get("expected_snapshot")):
            raise ChatRefusal("The sealed envelope does not match the reviewed change.")
        proposal.check_sha256 = _sha(check_path.read_bytes())
        proposal.expected_snapshot = snapshot
        proposal.envelope_sha256 = _sha(envelope_path.read_bytes())
        proposal.preview_sha256 = _sha(preview.encode())
        proposal.save(state_dir, "checked")
    except (ChatRefusal, WriteRefused, OSError, ValueError, subprocess.SubprocessError) as exc:
        proposal.error = str(exc)
        proposal.save(state_dir, "failed")
        raise ChatRefusal(proposal.error) from exc
    return proposal, preview


def present(state_dir: Path, proposal: Proposal, preview: str) -> None:
    if proposal.state != "checked" or proposal.preview_sha256 != _sha(preview.encode()):
        raise ChatRefusal("The proposal preview changed before it could be shown.")
    code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
    body = preview.replace("```", "'''")
    output = ("\n\nLearningOS checked change\n\n"
              f"```text\n{body}\n```\n\n"
              f"Reply `yes {code}` to apply this exact change, or `no` to drop it.\n")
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


def submit(root: Path, state_dir: Path, proposal: Proposal) -> None:
    if sandbox_markers_present(dict(os.environ)):
        raise ChatRefusal("The chat controller must run outside the model sandbox.")
    path = proposal.file(state_dir, "envelope")
    if path.is_symlink() or not path.is_file() or _sha(path.read_bytes()) != proposal.envelope_sha256:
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
    return committed_for_current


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
    code_match = _CODE_REPLY.fullmatch(normalized)
    code_attempt = bool(code_match or _CODE_ATTEMPT.fullmatch(normalized))
    matches_code = bool(
        code_match and proposal and proposal.code_sha256
        and hmac.compare_digest(
            proposal.code_sha256, _sha(f"{proposal.proposal_id}\0{code_match[1].upper()}".encode()),
        )
    )
    if code_attempt or normalized in _APPROVALS:
        if matches_code and proposal and proposal.state == "committed" and proposal.receipt:
            print(f"That change was already applied (receipt {proposal.receipt['transaction_id']}).")
        elif matches_code and proposal and proposal.state == "presented" and chat and proposal.turn == chat.turns:
            proposal.save(state_dir, "approved")
            submit(root, state_dir, proposal)
            if proposal.state == "committed" and proposal.receipt:
                print(f"Applied the checked change (receipt {proposal.receipt['transaction_id']}).")
            else:
                print(proposal.error or "Core has yet to confirm the approved change.")
        elif proposal and proposal.state == "presented" and chat and proposal.turn == chat.turns:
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
