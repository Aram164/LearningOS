"""Practice verification handlers (P6 steps 35-36).

`practice.context` is a bounded, snapshot-bound read of prompt-safe item
summaries — never solution text. `practice.verification.record` is the one
guarded gesture that writes the sidecar: it recomputes the item and its
content hash in the handler, checks the status-specific proof, and binds the
exact expected old row plus both artifact revisions.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from datetime import UTC
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from learning_os.app.context import OpContext
from learning_os.app.proposal import Result, TransactionProposal
from learning_os.app.registry import OperationEffects, register
from learning_os.app.study_replies import (
    practice_text,
    render_unknown_topic_or_lecture,
    text_reply_payload,
)
from learning_os.derive.surroundings import ask_practice_view, build_surroundings
from learning_os.domain.failures import (
    NotFound,
    StaleSnapshot,
    WriteRefused,
)
from learning_os.domain.practice import (
    content_sha256,
    exercise_title,
    extract_items,
    private_practice_item,
)
from learning_os.domain.relations import EvidenceBinding
from learning_os.domain.snapshot import Repo
from learning_os.domain.topic_names import names as concept_names
from learning_os.store import observations
from learning_os.store.contracts.gateway import current_gateway_request
from learning_os.store.contracts.json_schema import validate_contract
from learning_os.store.fingerprint import snapshot as _snapshot
from learning_os.store.materials.page_tasks import ASKS, page_tasks, paper_tasks
from learning_os.store.practice import (
    ARTIFACT_ID,
    METHOD_FOR_STATUS,
    PracticeIndex,
    PracticeProof,
    PracticeRow,
    current_material_digest,
    dump_sidecar,
    load_sidecar,
    note_context_entries,
    row_for,
    sidecar_path,
    verified_binding,
)
from learning_os.store.revisions import artifact_revision
from learning_os.store.study_store import StudyStore, StudyStoreError
from learning_os.store.transactions import parse_expected_revisions


class PracticeContextRequest(TypedDict):
    note_id: str
    item_id: NotRequired[str]
    expected_snapshot: NotRequired[str]


class ReviewedVerification(TypedDict):
    item_id: str
    expected_old: object
    new_status: str
    method: str
    concept_ids: list[str]
    artifact_sha256: str
    reviewer_id: str
    source_binding: NotRequired[dict[str, object] | None]
    comparison_sha256: NotRequired[str | None]


def _strip_quotes(value: object) -> object:
    if isinstance(value, Mapping):
        stripped: dict[str, object] = {}
        for key, item in value.items():
            if key != "quote":
                stripped[str(key)] = _strip_quotes(item)
        return stripped
    if isinstance(value, list):
        return [_strip_quotes(item) for item in value]
    return copy.deepcopy(value)


def _redact_verification_row(row: PracticeRow | None) -> dict[str, object] | None:
    """Return a deep-copied sidecar row without official-answer `quote` text."""
    if row is None:
        return None
    return cast(dict[str, object], _strip_quotes(row))


def _private_exercises(root: Path) -> list[dict[str, object]]:
    try:
        return StudyStore(root).exercises(include_inactive=False)
    except StudyStoreError as exc:
        raise WriteRefused(
            "The private study folder could not be read.",
            site="practice.context.private-unreadable",
            exit_code=2,
        ) from exc


def _private_about(repo: Repo, about: str) -> tuple[str, list[str]]:
    if about in repo.concepts:
        return concept_names(repo.concepts[about])[0], [about]
    for unit in repo.units.values():
        data = unit.data if isinstance(unit.data, dict) else {}
        kmap = data.get("knowledge_map")
        nodes = kmap.get("nodes") if isinstance(kmap, Mapping) else []
        for node in nodes if isinstance(nodes, list) else []:
            if isinstance(node, Mapping) and node.get("id") == about:
                raw = node.get("concept_ids")
                concepts = (
                    [str(x) for x in raw if isinstance(x, str)]
                    if isinstance(raw, list) else []
                )
                return str(node.get("title") or about), concepts
    if about in repo.units:
        data = repo.units[about].data
        return str(data.get("title") or about), []
    return about, []


def _private_practice_result(
    root: Path,
    repo: Repo,
    snapshot: str,
    req: dict[str, object],
    record: Mapping[str, object],
) -> Result:
    item = private_practice_item(dict(record))
    about = str(record.get("about") or "")
    about_label, concept_ids = _private_about(repo, about)
    if req.get("reply") and not req.get("json"):
        view: dict[str, object] = {
            "snapshot_id": snapshot,
            "reply": req.get("reply"),
            "item": {
                "kind": "practice_private",
                "id": item.item_id,
                "label": item.label,
                "title": exercise_title(record.get("number"), item.prompt),
                "task": item.prompt,
                "about": about,
                "about_label": about_label,
                "place": record.get("place"),
                "number": record.get("number"),
            },
        }
        if _snapshot(root) != snapshot:
            raise WriteRefused(
                "snapshot changed while reading practice context",
                site="practice.context.snapshot-changed",
            )
        return Result(text_reply_payload(snapshot), text_view=view)
    payload: dict[str, object] = {
        "schema_version": 1,
        "snapshot_id": snapshot,
        "contract": "practice-context-v1",
        "note_id": item.item_id,
        "note_revision": 0,
        "practice_index_revision": 0,
        "diagnostics": [],
        "skipped": [],
        "items": [{
            "item_id": item.item_id,
            "label": item.label,
            "kind": item.kind,
            "prompt": item.prompt,
            "line": None,
            "status": "unverified",
            "checked": False,
            "ineligibility": ["solution unchecked"],
            "content_sha256": str(
                record.get("sha256")
                or content_sha256(item.item_id, item.prompt, item.solution)
            ),
            "concept_ids": concept_ids,
            "stored_row": None,
        }],
    }
    validate_contract(root, "practice-context.schema.json", payload)
    return Result(payload)


@register("practice.context", kind="porcelain", text=practice_text, effects=OperationEffects.READ)
def practice_context(ctx: OpContext, req: dict[str, object]) -> Result:
    """Prompt-safe practice summaries for one note, at one snapshot."""
    root = ctx.root
    request = cast(PracticeContextRequest, req)
    snapshot = _snapshot(root, request.get("expected_snapshot"))
    repo = ctx.repo()
    note = repo.notes.get(request["note_id"])
    if note is None and request["note_id"].startswith("exercise-"):
        try:
            record = StudyStore(root).exercise(request["note_id"])
        except StudyStoreError as exc:
            raise WriteRefused(
                "The private study folder could not be read.",
                site="practice.context.private-unreadable",
                exit_code=2,
            ) from exc
        if record is not None and record.get("status") == "active":
            return _private_practice_result(root, repo, snapshot, req, record)
    if note is None and req.get("reply") and not req.get("json"):
        surroundings = build_surroundings(repo)
        lecture_val = req.get("lecture")
        lecture_id = lecture_val if isinstance(lecture_val, str) else None
        item_view, refusal = ask_practice_view(
            surroundings, request["note_id"], open_unit=lecture_id,
            private_exercises=_private_exercises(root),
        )
        place = surroundings.places.get(request["note_id"])
        source_id = str(place.get("source_id")) if place else request["note_id"]
        if refusal is not None and source_id in repo.sources:
            papers = paper_tasks(root, repo, source_id)
            if papers:
                refusal, item_view = None, {
                    "kind": "papers", "id": source_id, "papers": papers,
                    "title": str(repo.sources[source_id].get("title") or source_id)}
        if _snapshot(root) != snapshot:
            raise StaleSnapshot(
                "snapshot changed while reading practice context",
                site="practice.context.snapshot-changed",
                prefixed=True,
                exit_code=3,
            )
        if refusal is not None:
            near_labels = refusal.get("nearest")
            msg = render_unknown_topic_or_lecture(
                str(refusal["word"]),
                near_labels if isinstance(near_labels, list) else (),
                {"reply": req.get("reply")},
            )
            raise WriteRefused(
                msg,
                site="practice.context.unknown-note",
                exit_code=2,
            )
        assert item_view is not None
        if item_view.get("kind") == "practice_topic":
            tasks = page_tasks(root, surroundings.index.patterns[str(item_view["id"])])
            if tasks is not None:
                found = {row["asks"] for row in tasks}
                item_view = {**item_view, "page_tasks": tasks,
                             "page_tasks_missing": [asks for asks in ASKS if asks not in found]}
        view: dict[str, object] = {
            "snapshot_id": snapshot,
            "reply": req.get("reply"),
            "item": item_view,
        }
        return Result(text_reply_payload(snapshot), text_view=view)
    if note is None:
        raise NotFound(
            "note", request["note_id"], repo.notes,
            site="practice.context.unknown-note")
    entries, diagnostics, skipped = note_context_entries(repo, note)
    if request.get("item_id"):
        matched = [(row, line) for row, line in entries if row.item.item_id == request["item_id"]]
        if not matched:
            raise NotFound(
                "practice item", request["item_id"],
                [entry.item.item_id for entry, _line in entries],
                site="practice.context.unknown-item")
        entries = matched
    items = []
    for entry, line in entries:
        row = entry.row
        items.append({
            "item_id": entry.item.item_id,
            "label": entry.item.label,
            "kind": entry.item.kind,
            "prompt": entry.item.prompt,
            "line": line,
            "status": entry.status,
            "checked": entry.checked,
            "ineligibility": list(entry.reasons),
            "content_sha256": content_sha256(
                entry.item.item_id, entry.item.prompt, entry.item.solution),
            "concept_ids": list((row["concept_ids"] if row else []) or note.meta.get("concepts") or []),
            "stored_row": _redact_verification_row(row),
        })
    if _snapshot(root) != snapshot:
        raise WriteRefused(
            "snapshot changed while reading practice context",
            site="practice.context.snapshot-changed")
    result: dict[str, object] = {
        "schema_version": 1, "snapshot_id": snapshot,
        "contract": "practice-context-v1",
        "note_id": note.id,
        "note_revision": artifact_revision(root, note.id),
        "practice_index_revision": artifact_revision(root, ARTIFACT_ID),
        "diagnostics": diagnostics,
        "skipped": skipped,
        "items": items,
    }
    validate_contract(root, "practice-context.schema.json", result)
    return Result(result)


@register("practice.verification.record", kind="command",
          effects=OperationEffects.CANONICAL_WRITE)
def practice_verification_record(ctx: OpContext, req: dict[str, object]) -> Result:
    """Record one reviewed verification in the practice sidecar."""
    root = ctx.root
    if current_gateway_request() is None:
        raise WriteRefused(
            "practice verification requires GatewayEnvelopeV2",
            site="practice.verification.record.gateway-required",
            prefixed=True, exit_code=2)
    record = cast(ReviewedVerification, req["record"])
    item_id = record["item_id"]
    note_id, _, label = item_id.partition("#")
    repo = ctx.repo()
    note = repo.notes.get(note_id)
    if note is None or not label:
        raise WriteRefused(
            "record names an unknown practice item",
            site="practice.verification.record.unknown-item")
    extraction = extract_items(note.id, note.meta.get("role"), note.body)
    item = next((row for row in extraction.items if row.item_id == item_id), None)
    if item is None:
        # Gated per item: a problem with one item (or the whole note's
        # markup) blocks that item only; its clean siblings stay recordable.
        problems = [d.reason for d in extraction.diagnostics
                    if d.label in (None, label)]
        if problems:
            raise WriteRefused(
                f"practice item {item_id} is ambiguous or unsupported: "
                + "; ".join(problems),
                site="practice.verification.record.ambiguous-item")
        raise WriteRefused(
            "record names an unknown practice item",
            site="practice.verification.record.unknown-item")
    unknown = [cid for cid in record["concept_ids"] if cid not in repo.concepts]
    if unknown:
        raise WriteRefused(
            f"record names unknown concepts: {', '.join(sorted(unknown))}",
            site="practice.verification.record.unknown-concept")

    status = record["new_status"]
    if status not in METHOD_FOR_STATUS:
        raise WriteRefused(
            f"unknown verification status: {status}",
            site="practice.verification.record.bad-status")
    if record["method"] != METHOD_FOR_STATUS[status]:
        raise WriteRefused(
            f"status {status} requires method {METHOD_FOR_STATUS[status]}",
            site="practice.verification.record.method-mismatch")
    binding = record.get("source_binding")
    if status == "source-matched":
        if not isinstance(binding, dict):
            raise WriteRefused(
                "source-matched requires the official answer's source binding",
                site="practice.verification.record.binding-required")
        if "file_sha256" not in binding:
            # Core pins the file it can read; a person never types a digest.
            binding = {
                "source_id": binding.get("source_id"),
                "material_relpath": binding.get("material_relpath"),
                "file_sha256": current_material_digest(
                    repo, binding.get("material_relpath")) or "",
                **{key: value for key, value in binding.items()
                   if key not in ("source_id", "material_relpath")},
            }
        problem = verified_binding(repo, binding)
        if problem:
            raise WriteRefused(
                problem, site="practice.verification.record.binding-refused")
        if not str(binding.get("quote") or "").strip():
            # A page number alone proves only that the page exists; the
            # official answer has to be quoted and found on it.
            raise WriteRefused(
                "source-matched needs an excerpt of the official answer, "
                "found verbatim on the pinned page",
                site="practice.verification.record.binding-refused")
    if status == "cross-checked":
        # Nothing stores an independent comparison yet, so a comparison
        # digest could not be checked against anything: any caller could
        # self-attest it. Refused until Core can resolve the comparison.
        raise WriteRefused(
            "cross-checked cannot be recorded until Core stores the independent "
            "comparison it names; record source-matched or confirmed instead",
            site="practice.verification.record.comparison-required")

    data = load_sidecar(root)
    current = row_for(data, item_id)
    redacted_current = _redact_verification_row(current)
    expected_old = record["expected_old"]
    if expected_old != current and expected_old != redacted_current:
        raise WriteRefused(
            "the expected old verification row no longer matches; reload and review",
            site="practice.verification.record.stale-row")

    source_binding = cast(EvidenceBinding, copy.deepcopy(binding)) if status == "source-matched" else None
    proof: PracticeProof = {
        "method": record["method"],
        "verified_at": observations.now().astimezone(UTC).isoformat(),
        "artifact_sha256": record["artifact_sha256"],
        "reviewer_id": record["reviewer_id"],
        "source_binding": source_binding,
        "comparison_sha256": record.get("comparison_sha256"),
    }
    bindings = list(current["source_bindings"]) if current else []
    if source_binding is not None and source_binding not in bindings:
        bindings.append(source_binding)
    new_row: PracticeRow = {
        "item_id": item_id,
        "concept_ids": list(record["concept_ids"]),
        "kind": item.kind,
        "status": status,
        "content_sha256": content_sha256(item.item_id, item.prompt, item.solution),
        "source_bindings": bindings,
        "verifications": [*(current["verifications"] if current else []), proof],
    }
    rows = [row for row in data["items"] if row["item_id"] != item_id]
    rows.append(new_row)
    new_data: PracticeIndex = {"items": rows}
    from learning_os.store.contracts.json_schema import load_standalone_validator

    validator = load_standalone_validator(
        root / "system/schema/practice-index.schema.json", format_checker=True)
    errors = sorted(validator.iter_errors(new_data), key=str)
    if errors:
        raise WriteRefused(
            f"practice-index: {errors[0].message}",
            site="practice.verification.record.bad-proof")
    if record["artifact_sha256"] != new_row["content_sha256"]:
        # The proof binds what was reviewed: the item's content hash as
        # practice.context showed it. Anything else reviewed other content.
        raise WriteRefused(
            "the reviewed item content differs from the current item; "
            "reload practice items and review it again",
            site="practice.verification.record.artifact-mismatch")
    path = sidecar_path(root)
    try:
        expected_revisions = parse_expected_revisions(cast(list[str] | None, req.get("expected_revision")))
    except ValueError as exc:
        raise WriteRefused(
            str(exc), site="practice.verification.record.bad-expected-revision",
        ) from exc
    return Result(
        {"ok": True, "item_id": item_id, "status": status},
        proposal=TransactionProposal(
            capability="practice.verification.record",
            writes={path: dump_sidecar(new_data)},
            artifact_ids=(ARTIFACT_ID, note.id),
            expected_revisions=expected_revisions,
        ),
    )
