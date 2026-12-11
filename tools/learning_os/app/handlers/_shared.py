"""Raising twins of shared printing lookups (SPEC R3)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, TypedDict

from learning_os.app.context import OpContext
from learning_os.app.gateway import context_from_v2 as _context_from_v2
from learning_os.app.gateway import read_structured_file as _read_structured_file
from learning_os.app.gateway import validate_capability_envelope as _validate_capability_envelope
from learning_os.app.proposal import GatewayDispatch, Result
from learning_os.domain.failures import NotFound, ValidationFailed, WriteRefused
from learning_os.domain.suggest import not_found
from learning_os.store.codec import dump_yaml
from learning_os.store.fs import iter_non_symlink_files
from learning_os.store.loader import LoaderError
from learning_os.store.revisions import artifact_revision
from learning_os.store.transactions import parse_expected_revisions

NOTES_PREFIX = Path("knowledge/notes")


def render_creation_check(record: dict, prepared: dict) -> dict:
    """Today's ``--check`` output from the shadow check record.

    The record is the canonical validation of the exact writes this
    request would make, staged on a shadow copy of the repository. A
    package the apply would refuse is refused here with the same text: a
    check that says ok for something the write refuses is worse than no
    check, because it is a promise the system does not keep.
    """
    if not record["ok"]:
        raise ValidationFailed(
            "canonical validation failed: "
            + "; ".join(map(str, record["errors"][:8])))
    return {
        **prepared,
        "ok": True,
        "check": True,
        "expected_snapshot": record["expected_snapshot"],
        "expected_revisions": record["expected_revisions"],
        "expected_write_paths": record["writes"],
        "warnings_delta": record.get("warnings_delta", []),
    }


def guard_rows(root, artifacts):
    return {rid: artifact_revision(root, rid) for rid in sorted(set(artifacts))}


def map_for_unit(repo, unit_id):
    maps = [sm for sm in repo.study_maps.values() if sm.unit_id == unit_id]
    if len(maps) > 1:
        raise WriteRefused(f"unit {unit_id} has ambiguous study maps")
    return maps[0] if maps else None


def input_record(req: dict, label: str) -> dict:
    """The inline record or structured file, from the request (SPEC §12).

    Moved from ``commands.collection_entry`` with ``args.<dest>`` retargeted
    to the request dict; the source and publish units share this copy.
    """
    value = req.get("record")
    if value is not None:
        if not isinstance(value, dict):
            raise WriteRefused(f"{label} must be an object")
        return value
    file_name = req.get("file")
    if not file_name:
        raise WriteRefused(f"{label} is required")
    return _read_structured_file(file_name)


def require_gateway_v2() -> None:
    """Refuse a direct CLI apply of an approved write (SPEC §12).

    Moved verbatim from ``commands.collection_entry``; the source units
    share this copy, and ``commands.vnext`` keeps its own for platform.
    """
    from learning_os.store.contracts.gateway import current_gateway_request

    if current_gateway_request() is None:
        raise WriteRefused(
            "this approved write must use GatewayEnvelopeV2; direct CLI publication is disabled"
        )


def inbox_search_rows(root: Path) -> list[dict]:
    """One discovery row per inbox file, matched on names only, never bytes.

    Inbox drops are arbitrary files (binary captures included), so the
    metadata search reads no content here: the haystack is the file name
    and path. Content stays behind ``inbox-read``, which refuses non-text.
    Raises OSError when the listing itself fails; a missing inbox is empty.
    """
    inbox = root / "work" / "inbox"
    if not inbox.is_dir():
        return []
    rows = []
    for path in iter_non_symlink_files(inbox):
        rel = path.relative_to(inbox).as_posix()
        if any(part.startswith(".") for part in rel.split("/")):
            continue
        rows.append({"id": rel, "type": "inbox-item", "title": path.name,
                     "path": f"work/inbox/{rel}"})
    return rows

def discovery_row(rec):
    """One stable discovery row, shared by search and inbox-list.

    ``semantic_review`` and ``authorship`` are the manifest's own projected
    values (the note record's fields), so discovery can answer "has the
    learner reviewed this?" before a body read. A record type that carries no
    such provenance answers ``None`` — the same convention as ``status`` and
    ``state`` — never an invented "reviewed".
    """
    return {k: rec.get(k) for k in
            ("id", "type", "title", "path", "status",
             "state", "deprecated", "semantic_review", "authorship")}

def content_envelope(contract, ref_key, ref, relpath, raw, content, offset, limit):
    return {
        "contract": contract, ref_key: ref, "path": relpath,
        "content_sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "offset": offset, "offset_unit": "unicode_characters",
        "total_characters": len(content),
        "start_line": content.count("\n", 0, offset) + 1,
        "content": content[offset:offset + limit],
        "next_offset": offset + limit if offset + limit < len(content) else None,
    }

def window_values(offset: int, limit: int, expected_snapshot: str | None,
                   maximum: int) -> tuple[int, int]:
    """Offset/limit validation with the exact commands.reads._window rules."""
    if offset < 0 or not 1 <= limit <= maximum:
        raise WriteRefused(f"offset must be nonnegative and limit between 1 and {maximum}")
    if offset and not expected_snapshot:
        raise WriteRefused("continuation requires --expected-snapshot from the previous response")
    return offset, limit


def require_unit_map_or_error(ctx: OpContext, unit_id: str):
    """The raising twin of support._unit_map_or_error (SPEC R3).

    Loads through ``ctx.repo()`` and returns the same
    ``(repo, unit, study_map)`` triple; both refusals raise with the
    original's identical messages.
    """
    repo = ctx.repo()
    unit = repo.units.get(unit_id)
    if unit is None:
        message = not_found("unit", unit_id, repo.units)
        raise NotFound(
            "unit", unit_id, repo.units,
            site=f"{ctx.operation}.unknown-unit",
            gateway_message=f"los: {message}",
            exit_code=2,
        )
    map_id = unit.data.get("current_study_map")
    study_map = repo.study_maps.get(map_id) if map_id else None
    if study_map is None:
        raise WriteRefused(
            f"unit has no current study map: {unit_id}",
            site=f"{ctx.operation}.no-study-map",
            prefixed=True,
            exit_code=2,
        )
    return repo, unit, study_map


def require_stage(ctx: OpContext, data: dict, stage_id: str):
    """The raising twin of the support._stage lookup with its refusal (SPEC R3).

    Returns the stage row; the unknown-stage refusal raises with the
    caller's identical message and candidates.
    """
    stage = next((row for row in data.get("stages", []) or []
                  if isinstance(row, dict) and row.get("id") == stage_id), None)
    if stage is None:
        ids = [str(row["id"]) for row in data.get("stages", []) or []
               if isinstance(row, dict) and row.get("id")]
        message = not_found("stage", stage_id, ids)
        raise NotFound(
            "stage", stage_id, ids,
            site=f"{ctx.operation}.unknown-stage",
            gateway_message=f"los: {message}",
            exit_code=2,
        )
    return stage


def apply_reviewed_envelope(ctx: OpContext, *, capability_name: str,
                            payload: dict, reviewed_content: bytes,
                            reviewed_sha256: str,
                            review_report: str | None) -> GatewayDispatch:
    """Validate reviewed bytes and report, then return a ``GatewayDispatch``.

    Verifies that ``reviewed_content`` still hashes to ``reviewed_sha256`` and
    that ``review_report`` carries a matching, validated V2 ``gateway_envelope``
    (including exact capability, payload, snapshot, and revisions), raising
    ``WriteRefused`` on mismatch before handing the envelope to ``pipeline.py``
    for dispatch.
    """
    actual = "sha256:" + hashlib.sha256(reviewed_content).hexdigest()
    if actual != reviewed_sha256:
        message = ("reviewed bytes changed since --check; re-run --check, "
                   "review the new report and its SHA, then apply that SHA")
        detail = json.dumps({"expected": reviewed_sha256, "actual": actual})
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.reviewed-bytes-changed",
            extra_stderr=(detail,),
            gateway_message=f"los: {message}\n{detail}",
            exit_code=2,
        )
    if not review_report:
        message = ("reviewed apply requires --review-report with the saved "
                   "--check JSON")
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.reviewed-needs-report",
            prefixed=True,
            exit_code=2,
        )
    try:
        report = _read_structured_file(review_report)
        envelope = report.get("gateway_envelope")
        if not isinstance(envelope, dict):
            raise WriteRefused("review report has no prepared gateway envelope")
        _validate_capability_envelope(ctx.root, envelope, kind="request")
        _context_from_v2(envelope)
        if report.get("ok") is not True or report.get("mode") != "check" \
                or report.get("reviewed_file_sha256") != actual \
                or envelope.get("capability") != capability_name \
                or envelope.get("payload") != payload \
                or envelope.get("expected_snapshot") != report.get("expected_snapshot") \
                or envelope.get("expected_revisions") != report.get("expected_revisions"):
            raise WriteRefused(
                "review report does not match the exact reviewed input and guards")
    except (OSError, ValueError, WriteRefused) as exc:
        raise WriteRefused(
            str(exc),
            site=f"{ctx.operation}.reviewed-report-invalid",
            prefixed=True,
            exit_code=2,
        ) from exc
    return GatewayDispatch(envelope)


class ChangePlan(TypedDict):
    diff: list[dict[str, object]]
    diff_sha256: str
    writes: dict[Path, str]
    artifact_ids: list[str]
    expected_revisions: dict[str, int]


def reject_symlinks(
    root: Path, path: Path, *, prefix: str = "cannot use a symlink",
) -> Path:
    """Reject symlink segments anywhere between *root* and *path*."""
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise WriteRefused(f"{prefix}: {relative}")
    return path


def canonical_diff_sha256(diff: Sequence[Mapping[str, object]]) -> str:
    """Digest a canonical diff list deterministically across platforms."""
    canonical = json.dumps(list(diff), sort_keys=True, ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def diff_check_result(
    plan: Mapping[str, Any],
    *,
    expected_snapshot: str | None = None,
    extra: Mapping[str, object] | None = None,
) -> Result:
    """Build the standard `--check` payload from a staged change plan."""
    body: dict[str, object] = {
        "ok": True,
        "check": True,
        "records": len(plan["diff"]),
        "diff": plan["diff"],
        "diff_sha256": plan["diff_sha256"],
        "expected_revisions": plan["expected_revisions"],
        "artifact_ids": plan["artifact_ids"],
    }
    if expected_snapshot is not None:
        body["expected_snapshot"] = expected_snapshot
    if extra:
        body.update(extra)
    return Result(body)


def apply_diff_revisions(
    ctx: OpContext,
    req: Mapping[str, object],
    plan: Mapping[str, Any],
    *,
    mismatch_message: str,
) -> dict[str, int]:
    """Verify `--expected-diff-sha256` against *plan* and parse revisions."""
    expected_diff = req.get("expected_diff_sha256")
    if not expected_diff:
        message = "apply needs --expected-diff-sha256 from a check run"
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.needs-expected-diff",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        )
    if expected_diff != plan["diff_sha256"]:
        raise WriteRefused(
            mismatch_message,
            site=f"{ctx.operation}.diff-changed",
            gateway_message=json.dumps({"ok": False, "error": mismatch_message}),
            exit_code=2,
        )
    try:
        raw_revisions = req.get("expected_revision")
        if raw_revisions is not None and (
            isinstance(raw_revisions, str | bytes)
            or not isinstance(raw_revisions, Sequence)
        ):
            raise ValueError("expected_revision must be a list of <artifact-id>=<revision> tokens")
        return parse_expected_revisions(raw_revisions)
    except ValueError as exc:
        raise WriteRefused(
            str(exc), site=f"{ctx.operation}.bad-expected-revision",
        ) from exc


def rewrite_frontmatter(meta: dict, original: bytes) -> bytes:
    """Replace metadata while preserving every byte after its closing line."""
    front = re.match(rb"\A---[^\S\r\n]*\r?\n.*?\r?\n---[^\S\r\n]*(?:\r?\n|$)",
                     original, re.DOTALL)
    if front is None:
        raise LoaderError("note has no frontmatter block")
    return ("---\n" + dump_yaml(meta).rstrip() + "\n---\n").encode("utf-8") + original[front.end():]
