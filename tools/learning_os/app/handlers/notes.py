"""Notes-area converted handlers (PLAN D4)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from jsonschema import ValidationError

from learning_os.app.agent_projections import (
    agent_note_content_search_payload,
    agent_record_search_payload,
    build_note_section_payload,
    build_note_toc_payload,
    parse_section_spec,
    rank_note_sections_for_query,
    resolve_heading_to_section_index,
    split_note_sections,
    strip_note_frontmatter,
)
from learning_os.app.context import OpContext
from learning_os.app.gateway import read_content_bound_file as _read_content_bound_file
from learning_os.app.handlers._shared import NOTES_PREFIX
from learning_os.app.handlers._shared import content_envelope as _content_envelope
from learning_os.app.handlers._shared import discovery_row as _discovery_row
from learning_os.app.handlers._shared import inbox_search_rows as _inbox_search_rows
from learning_os.app.handlers._shared import rewrite_frontmatter as _rewrite_frontmatter
from learning_os.app.handlers._shared import window_values as _window_values
from learning_os.app.note_claim_admission import (
    admit_created_claims,
    admit_revised_claims,
    check_new_claim_refs,
    refuse_forbidden_origins,
    resolve_claim_drafts,
    resolve_claim_refs,
)
from learning_os.app.projection import fresh_manifest as _fresh_manifest
from learning_os.app.proposal import Presentation, Result, TransactionProposal
from learning_os.app.registry import OperationEffects, register
from learning_os.app.study_replies import note_text, record_search_text, text_reply_payload
from learning_os.derive.garden import garden_id
from learning_os.derive.retention import closest_passages, comparable_notes
from learning_os.derive.search.index import NoteBlob, build_registry
from learning_os.derive.search.model import POSTINGS_NODE_ID
from learning_os.derive.search.query import candidates
from learning_os.domain import note_form as _note_form
from learning_os.domain import note_math as _note_math
from learning_os.domain.failures import (
    NotFound,
    StaleSnapshot,
    TransactionFailure,
    WriteRefused,
    unreadable_refusal,
)
from learning_os.domain.note_claims import EDITABLE_CLAIM_ROLES
from learning_os.domain.snapshot import Note, Repo
from learning_os.domain.suggest import expansion, not_found, suggest
from learning_os.domain.vocabulary import EVIDENCE_SCHEMES, FRONTMATTER_RE
from learning_os.store import observations
from learning_os.store.codec import render_exact_note as _render_exact_note
from learning_os.store.contracts.json_schema import load_standalone_validator
from learning_os.store.derived import DerivedError, Staging, commit_staging, evaluate
from learning_os.store.fingerprint import snapshot as _snapshot
from learning_os.store.fs import bytes_inside_owner as _bytes_inside_owner
from learning_os.store.fs import note_bytes as _note_bytes
from learning_os.store.loader import LoaderError, parse_frontmatter
from learning_os.store.loading import load_garden, load_notes
from learning_os.store.revisions import artifact_revision
from learning_os.store.transactions import parse_expected_revisions


def _require_note(ctx: OpContext, repo: Repo, req: dict) -> Note:
    note = repo.notes.get(req["note_id"])
    if note is None:
        message = not_found("note", req["note_id"], repo.notes)
        raise NotFound(
            "note", req["note_id"], repo.notes,
            site=f"{ctx.operation}.unknown-note",
            gateway_message=f"los: {message}",
            exit_code=2,
        )
    return note


@register("note.evidence.add", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def note_evidence(ctx: OpContext, req: dict) -> Result:
    """Append one evidence pointer to a note without touching its body.

    Evidence answers "have I actually worked through this?" (PHILOSOPHY §3.6).
    It is deliberately a pointer, not a verdict: the command records that a
    derivation, explanation, implementation, exercise or exam artifact exists
    and where it is. It never scores, ranks, or concludes anything about
    understanding — retrieval surfaces show the trail or its documented absence.

    The note body is passed through untouched; only the frontmatter is
    re-rendered. Entries are append-only, so an existing trail can never be
    silently rewritten or dropped by recording a new one.

    A trail is addressed by typed URI, never by bare path, so it survives the
    file moving. The scheme is checked here rather than left to REF-EVIDENCE
    so the failure names the allowed vocabulary instead of arriving as a
    validation rejection after the transaction has been assembled.
    """
    if not req["ref"].startswith(EVIDENCE_SCHEMES):
        raise WriteRefused(
            f"evidence ref '{req['ref']}' uses no valid URI scheme",
            site=f"{ctx.operation}.bad-scheme",
            extra_stderr=("     expected one of: " + ", ".join(EVIDENCE_SCHEMES),),
            gateway_message=(
                f"los: evidence ref '{req['ref']}' uses no valid URI scheme\n"
                "     expected one of: " + ", ".join(EVIDENCE_SCHEMES)
            ),
            exit_code=2,
        )
    repo = ctx.repo()
    note = _require_note(ctx, repo, req)
    original_bytes = note.path.read_bytes()
    content = original_bytes.decode("utf-8")
    try:
        meta, body = parse_frontmatter(content, note.path)
    except LoaderError as exc:
        raise WriteRefused(
            f"cannot read note frontmatter: {exc}",
            site=f"{ctx.operation}.unreadable-frontmatter",
            prefixed=True,
            exit_code=2,
        ) from exc
    existing = list(meta.get("evidence") or [])
    entry = {"type": req["evidence_type"], "ref": req["ref"]}
    if any(e.get("type") == entry["type"] and e.get("ref") == entry["ref"]
           for e in existing):
        raise WriteRefused(
            "that evidence is already recorded on this note",
            site=f"{ctx.operation}.already-recorded",
            prefixed=True,
            exit_code=2,
        )
    meta["evidence"] = existing + [entry]
    try:
        expected_revisions = parse_expected_revisions(req.get("expected_revision"))
    except ValueError as exc:
        raise WriteRefused(
            str(exc), site=f"{ctx.operation}.bad-expected-revision",
        ) from exc
    return Result(
        {"ok": True, "note_id": req["note_id"],
         "path": note.path.relative_to(ctx.root).as_posix(),
         "evidence": entry,
         "evidence_count": len(meta["evidence"]),
         "scheme": req["ref"].split("://", 1)[0]},
        proposal=TransactionProposal(
            capability="note.evidence.add",
            writes={note.path: _rewrite_frontmatter(meta, original_bytes)},
            artifact_ids=[req["note_id"]],
            expected_revisions=expected_revisions,
        ),


    )




@register("note.revise", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def note_revise(ctx: OpContext, req: dict) -> Result:
    """Replace one existing note after explicit, reviewable approval.

    IDs, paths, and roles are held stable; this is a semantic revision gateway,
    not a rename, move, role change, merge, or split operation.
    """
    if not req.get("approve"):
        raise WriteRefused(
            "note revision requires --approve after reviewing the full replacement",
            site=f"{ctx.operation}.needs-approve",
            prefixed=True,
            exit_code=2,
        )
    try:
        source, content_bytes = _read_content_bound_file(
            req["file"],
            req.get("file_sha256"),
            label="revised note file",
        )
        content = content_bytes.decode("utf-8")
    except (UnicodeDecodeError, WriteRefused) as exc:
        raise WriteRefused(
            f"cannot read revised note: {exc}",
            site=f"{ctx.operation}.bad-file",
            prefixed=True,
            exit_code=2,
        ) from exc
    repo = ctx.repo()
    note = _require_note(ctx, repo, req)
    try:
        meta, revised_body = parse_frontmatter(content, source)
    except LoaderError as exc:
        raise WriteRefused(
            f"invalid revised note: {exc}",
            site=f"{ctx.operation}.invalid-note",
            prefixed=True,
            exit_code=2,
        ) from exc
    if meta.get("id") != req["note_id"] or meta.get("type") != "note":
        raise WriteRefused(
            "revised note must preserve the requested note id and type",
            site=f"{ctx.operation}.id-mismatch",
            prefixed=True,
            exit_code=2,
        )
    if meta.get("role") != note.meta.get("role"):
        raise WriteRefused(
            "note-revise cannot change a note role",
            site=f"{ctx.operation}.role-change",
            prefixed=True,
            exit_code=2,
        )
    if note.meta.get("role") == "question":
        stored_target = (note.meta.get("atlas_question") or {}).get("target")
        replacement_target = (meta.get("atlas_question") or {}).get("target")
        if replacement_target != stored_target:
            # ARCHITECTURE.md §5.7: the dedicated capabilities exist so
            # question wording and provenance bindings can never be bypassed
            # by the general path. The target is atlas.question.save's fact;
            # revise may reword, never retarget.
            raise WriteRefused(
                "note-revise cannot change a question's target "
                "(atlas.question.save owns it)",
                site=f"{ctx.operation}.target-change",
                prefixed=True,
                exit_code=2,
            )
        answers = (meta.get("atlas_question") or {}).get("answer_notes", [])
        if not isinstance(answers, list) or any(
                not isinstance(answer, str) or answer == note.id or answer not in repo.notes
                for answer in answers):
            raise WriteRefused("question answer_notes must name existing other notes",
                               site=f"{ctx.operation}.invalid-answers")
    # R2-F02: judgments, origins and review state of a note's claims are not
    # this writer's to change; new evidence is re-verified on live bytes.
    if admit_revised_claims(repo, note.meta, meta, revised_body,
                            operation=ctx.operation):
        # D-F1: a new anchor carries the server's admission record, not the
        # caller's; every byte after the frontmatter is kept as submitted.
        content_bytes = _rewrite_frontmatter(meta, content_bytes)
        content = content_bytes.decode("utf-8")
    check_new_claim_refs(repo, note.meta, meta, operation=ctx.operation)
    binding = note.meta.get("material_analysis")
    if isinstance(binding, dict):
        written = content_bytes
        frozen_sha = str(
            binding.get("frozen_input_sha256", "")
        ).removeprefix("sha256:")
        frozen_size = binding.get("frozen_input_bytes")
        still_describes = (
            meta.get("material_analysis") == binding
            and isinstance(frozen_size, int) and frozen_size >= 0
            and hashlib.sha256(written[-frozen_size:] if frozen_size else b"").hexdigest() == frozen_sha
        )
        if not still_describes:
            revised_binding = meta.get("material_analysis")
            revised_ok = False
            if note.meta.get("role") == "synthesis" and isinstance(revised_binding, dict):
                evidence_keys = set(binding) - {
                    "frozen_input_sha256", "frozen_input_bytes",
                }
                same_evidence = (
                    set(revised_binding) == set(binding)
                    and all(revised_binding.get(key) == binding.get(key)
                            for key in evidence_keys)
                )
                new_size = revised_binding.get("frozen_input_bytes")
                new_sha = str(
                    revised_binding.get("frozen_input_sha256", "")
                ).removeprefix("sha256:")
                fresh = (
                    type(new_size) is int and new_size >= 0
                    and hashlib.sha256(written[-new_size:] if new_size else b"").hexdigest()
                    == new_sha
                    and new_sha != frozen_sha
                )
                original_fp = str(
                    binding.get("frozen_input_sha256", "")
                ).removeprefix("sha256:")
                history_line = next(
                    (line for line in (revised_body or "").splitlines()
                     if line.strip().startswith("- **History:**")),
                    "",
                )
                history_ok = (
                    bool(original_fp)
                    and original_fp in history_line
                    and len(history_line) <= 260
                )
                authorship_ok = meta.get("authorship") in {"mixed", "user"}
                if same_evidence and fresh and history_ok and authorship_ok:
                    revised_ok = True
            if not revised_ok:
                # note.schema.json: the note body is exactly the file's last N
                # bytes, and their sha256 is frozen. A revise that replaces
                # those bytes leaves the binding false; re-analysis is a new
                # note.analysis.save_batch. A retained explanation may be revised
                # in place only through the explicit procedure: same evidence
                # fields, freshly re-frozen body bytes, authorship mixed/user,
                # and a Sources History line naming the original agent
                # fingerprint.
                message = (
                    "note-revise cannot replace a reference note's frozen input "
                    "bytes (note.analysis.save_batch owns re-analysis)"
                )
                if note.meta.get("role") == "synthesis":
                    message += (
                        "; a retained explanation revision keeps the same evidence "
                        "fields, re-freezes the new body, sets authorship to mixed "
                        "or user, and records the original agent fingerprint in a "
                        "History line"
                    )
                raise WriteRefused(
                    message,
                    site=f"{ctx.operation}.binding-change",
                    prefixed=True,
                    exit_code=2,
                )
    if meta.get("authorship") != "user" and revised_body != note.body:
        math_issues = _note_math.check_note_math(revised_body)
        if math_issues:
            raise WriteRefused(
                _note_math.format_math_refusal(math_issues),
                site=f"{ctx.operation}.plain-math",
                prefixed=True,
                exit_code=2,
            )
    try:
        expected_revisions = parse_expected_revisions(req.get("expected_revision"))
    except ValueError as exc:
        raise WriteRefused(
            str(exc), site=f"{ctx.operation}.bad-expected-revision",
        ) from exc
    return Result(
        {"ok": True, "note_id": req["note_id"],
         "path": note.path.relative_to(ctx.root).as_posix()},
        proposal=TransactionProposal(
            capability="note.revise",
            writes={note.path: content_bytes if isinstance(binding, dict) else content.rstrip() + "\n"},
            artifact_ids=[req["note_id"]],
            expected_revisions=expected_revisions,
        ),


    )


#: Caller-supplied fields of the ``note`` object, in published order;
#: anything else refuses. Authorship, review state, timestamps, bindings,
#: and evidence are owned by the handler and can never be supplied —
#: mirroring note.analysis.save_batch.
NOTE_FIELDS_ORDERED = (
    "id", "title", "path", "role", "concepts", "sources", "contexts",
    "supersedes", "claims", "claim_refs", "head",
)
NOTE_FIELDS = frozenset(NOTE_FIELDS_ORDERED)

#: Stored-record fields the handler sets on every created note. An agent
#: that reads ``system/schema/note.schema.json`` meets them as required;
#: sending them refuses, so the refusal names them alongside the accepted
#: input fields instead of leaving the schema to mislead.
NOTE_HANDLER_OWNED = ("type", "created", "state", "authorship", "semantic_review")

#: Roles with a dedicated authoring capability keep it. A general creation
#: path must not mint reference notes without a material_analysis binding
#: or question notes without the Atlas wording/target preservation.
RESERVED_ROLES = {
    "reference": "note.analysis.save_batch",
    "question": "atlas.question.save",
}


def _safe(root: Path, path: Path) -> Path:
    """Reject links before reading even when a link would resolve in-tree."""
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise WriteRefused(
                f"note create cannot use a symlink: {relative}",
                site="note.create.symlink-path",
            )
    return path


def _schema(root: Path, name: str, data: object) -> None:
    validator = load_standalone_validator(
        root / f"system/schema/{name}.schema.json", format_checker=True,
    )
    try:
        validator.validate(data)
    except ValidationError as exc:
        raise WriteRefused(
            f"{name}: {exc.message}",
            site="note.create.bad-note-schema",
        ) from exc


def _destination(root: Path, note_id: str, relpath: object) -> Path:
    if not isinstance(relpath, str) or not relpath:
        raise WriteRefused(
            "note path must be a repo-relative note path",
            site="note.create.bad-path",
        )
    relative = Path(relpath)
    if relative.is_absolute() or ".." in relative.parts:
        raise WriteRefused(
            "note path must stay inside knowledge/notes/",
            site="note.create.path-escape",
        )
    if relative.suffix != ".md" or relative.stem != note_id:
        raise WriteRefused(
            "note filename must be the note id with .md",
            site="note.create.bad-filename",
        )
    try:
        relative.relative_to(NOTES_PREFIX)
    except ValueError:
        raise WriteRefused(
            "note path must stay inside knowledge/notes/",
            site="note.create.path-outside-notes",
        ) from None
    return _safe(root, root / relative)


def _id_list(note: dict, field: str) -> list[str]:
    value = note.get(field)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise WriteRefused(
            f"note {field} must be a list of ids",
            site="note.create.bad-id-list",
        )
    return value


def _precheck_note(note: object, body: bytes) -> dict:
    """Record shape and frozen-byte agreement, before the snapshot guard.

    Everything needing the loaded repository — id collision, reference
    registration, supersedes existence — stays in `_resolve_note_create`,
    inside the guard.
    """
    if not isinstance(note, dict):
        raise WriteRefused(
            "note must be an object",
            site="note.create.not-an-object",
        )
    unknown = set(note) - NOTE_FIELDS
    if unknown:
        raise WriteRefused(
            "note has unknown fields: " + ", ".join(sorted(unknown))
            + f" (accepted: {', '.join(NOTE_FIELDS_ORDERED)}; "
            + f"{'/'.join(NOTE_HANDLER_OWNED)} are set by the handler)",
            site="note.create.unknown-fields",
        )
    if not isinstance(note.get("id"), str):
        raise WriteRefused(
            "note needs a string id",
            site="note.create.id-not-string",
        )
    if not body:
        raise WriteRefused(
            "note body is empty",
            site="note.create.empty-body",
        )
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise WriteRefused(
            "note body is not valid UTF-8",
            site="note.create.body-not-utf8",
        ) from None
    if FRONTMATTER_RE.match(text):
        # The handler writes the note's frontmatter from the note's own
        # fields. A body that carries its own would produce two frontmatter
        # blocks, and the published summary would be the second block's YAML.
        raise WriteRefused(
            "note body carries its own frontmatter; the writer owns the "
            "frontmatter — strip it and send the body only",
            site="note.create.body-has-frontmatter",
        )
    math_issues = _note_math.check_note_math(text)
    if math_issues:
        raise WriteRefused(
            _note_math.format_math_refusal(math_issues),
            site="note.create.plain-math",
        )
    role = note.get("role", "synthesis")
    if not isinstance(role, str):
        raise WriteRefused(
            "note role must be a string",
            site="note.create.role-not-string",
        )
    if role in RESERVED_ROLES:
        raise WriteRefused(
            f"role {role!r} keeps its dedicated capability; use {RESERVED_ROLES[role]}",
            site="note.create.reserved-role",
        )
    if not isinstance(note.get("title"), str) or not note["title"].strip():
        raise WriteRefused(
            "new notes require a title",
            site="note.create.blank-title",
        )
    if note.get("head") is not None:
        head = note["head"]
        if not isinstance(head, dict):
            raise WriteRefused(
                "note head must be an object",
                site="note.create.bad-head",
            )
        unknown_head = set(head) - {"shows", "needs", "leaves_out", "pages", "also_used"}
        if unknown_head:
            raise WriteRefused(
                "note head has unknown fields: " + ", ".join(sorted(unknown_head))
                + " (accepted: shows, needs, leaves_out, pages, also_used)",
                site="note.create.bad-head",
            )
        for field in ("shows", "needs", "leaves_out"):
            if field in head and not isinstance(head[field], str):
                raise WriteRefused(
                    f"note head.{field} must be a string",
                    site="note.create.bad-head",
                )
            raw_head = head.get(field)
            if isinstance(raw_head, str) and raw_head:
                head_math = _note_math.check_note_math(raw_head)
                if head_math:
                    raise WriteRefused(
                        f"note head.{field}: {_note_math.format_math_refusal(head_math)}",
                        site="note.create.plain-math",
                    )
        for field in ("pages", "also_used"):
            value = head.get(field)
            if value is not None and (
                not isinstance(value, list)
                or any(not isinstance(item, str) for item in value)
            ):
                raise WriteRefused(
                    f"note head.{field} must be a list of strings",
                    site="note.create.bad-head",
                )
    return note


def _render_head_body(meta: dict, head: dict, body_text: str, root: Path) -> str:
    """Render the FILING 2.1 head and last section around the agent's text.

    The footer is display text only and always says ``not checked by the
    program``. A page handle becomes a clickable material link only when the
    existing search index resolves its 12-hex prefix uniquely and the page is
    inside the file; otherwise the agent's text stays plain.
    """
    from learning_os.store.materials.search_index import resolve_doc_prefix

    def page_items(raw: object) -> list[str]:
        items: list[str] = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, str) or not item.strip():
                continue
            cleaned = item.strip()
            match = re.fullmatch(r"([0-9a-f]{12}):(\d+)(?:-(\d+))?", cleaned)
            if match is not None and int(match.group(3) or match.group(2)) >= int(match.group(2)):
                first = int(match.group(2))
                last = int(match.group(3) or match.group(2))
                resolved = resolve_doc_prefix(root, match.group(1))
                if resolved is not None and last <= resolved[2]:
                    sha = resolved[0]
                    span = f"p. {first}" if first == last else f"pp. {first}–{last}"
                    items.append(
                        f"[pdf {span}](obsidian://learningos-material"
                        f"?sha256={sha}&page={first})"
                    )
                    continue
            items.append(cleaned)
        return items

    pages = page_items(head.get("pages"))
    also = page_items(head.get("also_used"))
    body_lines = body_text.lstrip("\n").splitlines()
    if body_lines and body_lines[0].startswith("# "):
        body_text = "\n".join(body_lines[1:]).lstrip("\n")
    rendered = _note_form.render(
        {
            "title": meta["title"],
            "shows": head.get("shows", ""),
            "needs": head.get("needs", ""),
            "leaves_out": head.get("leaves_out", ""),
            "by": "the agent",
            "date": meta["created"],
        },
        body_text,
        {
            "pages_text": ", ".join(pages) or "nothing named",
            "also_text": "; ".join(also) or "nothing else",
            "checked_text": "not checked by the program",
        },
    )
    return rendered


def _resolve_note_create(root: Path, repo, note: dict,
                         body: bytes) -> tuple[str, Path, bytes, dict[Path, bytes]]:
    """Classify one prechecked note against the loaded repository.

    Returns (note_id, destination, rendered_bytes, deprecations) where
    deprecations maps each newly-superseded note path to its re-rendered
    content. Any id collision, dangling reference, or unknown supersedes
    target refuses. Callers commit every returned write in one transaction.
    """
    note_id = note["id"]
    if note_id in repo.notes:
        raise WriteRefused(
            f"note id {note_id!r} already exists; revise it with note.revise",
            site="note.create.id-collision",
        )
    path = _destination(root, note_id, note.get("path"))
    if path.exists():
        raise WriteRefused(
            "note destination already exists",
            site="note.create.destination-exists",
        )
    for concept_id in _id_list(note, "concepts"):
        if concept_id not in repo.concepts:
            raise WriteRefused(
                f"note concept is not registered: {concept_id!r}",
                site="note.create.unknown-concept",
            )
    for source_id in _id_list(note, "sources"):
        if source_id not in repo.sources:
            raise WriteRefused(
                f"note source is not registered: {source_id!r}",
                site="note.create.unknown-source",
            )
    for context_id in _id_list(note, "contexts"):
        if context_id not in repo.workspaces:
            raise WriteRefused(
                f"note context is not a workspace: {context_id!r}",
                site="note.create.unknown-context",
            )
    supersedes = _id_list(note, "supersedes")
    if note_id in supersedes:
        raise WriteRefused(
            "a note cannot supersede itself",
            site="note.create.self-supersedes",
        )
    for old_id in supersedes:
        if old_id not in repo.notes:
            raise WriteRefused(
                f"superseded note does not exist: {old_id!r}",
                site="note.create.unknown-supersedes",
            )
    meta = {"id": note_id, "type": "note", "role": note.get("role", "synthesis"),
            "title": note["title"], "created": observations.today().isoformat(),
            "state": "rough", "authorship": "operator-drafted",
            "semantic_review": "unreviewed"}
    for field in ("concepts", "sources", "contexts", "supersedes"):
        if note.get(field):
            meta[field] = list(note[field])
    # R2: claim drafts become canonical claims here, pinned to live bytes;
    # judgments and research origins are never accepted from this writer.
    if note.get("claims") is not None:
        if meta["role"] not in EDITABLE_CLAIM_ROLES:
            raise WriteRefused(
                f"role {meta['role']!r} cannot own claims "
                f"(allowed: {', '.join(sorted(EDITABLE_CLAIM_ROLES))})",
                site="note.create.claims-invalid",
            )
        # D-F2: the shared role/origin rule, before drafts resolve, so the
        # refusal names the rule and matches claim.check --draft.
        if isinstance(note["claims"], list):
            refuse_forbidden_origins(note["claims"], role=meta["role"],
                                     operation="note.create")
        meta["claims"] = resolve_claim_drafts(root, repo, None, note["claims"])
    if note.get("claim_refs") is not None:
        meta["claim_refs"] = resolve_claim_refs(
            root, repo, note["claim_refs"], operation="note.create",
            revision_of=lambda artifact: artifact_revision(root, artifact))
    # Validate id before it can be used as a filename.
    _schema(root, "note", meta)
    body_text = body.decode("utf-8")
    if note.get("head") is not None:
        body = _render_head_body(meta, note["head"], body_text, root).encode("utf-8")
        body_text = body.decode("utf-8")
    admit_created_claims(repo, meta, body_text, operation="note.create",
                         verified=True)
    deprecations: dict[Path, bytes] = {}
    for old_id in supersedes:
        old = repo.notes[old_id]
        try:
            old_bytes = old.path.read_bytes()
            old_meta, _ = parse_frontmatter(old_bytes.decode("utf-8"), old.path)
        except (LoaderError, OSError) as exc:
            raise WriteRefused(
                f"cannot read superseded note {old_id!r}: {exc}",
                site="note.create.unreadable-superseded",
            ) from exc
        if old_meta.get("state") != "deprecated":
            old_meta["state"] = "deprecated"
            deprecations[old.path] = _rewrite_frontmatter(old_meta, old_bytes)
    return note_id, path, _render_exact_note(meta, body), deprecations


@register("note.create", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def note_create(ctx: OpContext, req: dict) -> Result:
    """Create one durable note from approved bytes.

    The governed form of WORKFLOWS §3: capture and scratch become durable
    understanding only through this capability (or the semantically narrower
    note.analysis.save, atlas.question.save, and shelving review.apply).
    Authorship and review defaults are owned by this handler; the body is
    preserved verbatim and bound to the approved SHA-256. A successor note
    declares `supersedes` and deprecates its predecessors atomically; the
    reverse link stays generated, never stored (ARCHITECTURE §5.5).
    """
    root = ctx.root
    try:
        _, body = _read_content_bound_file(
            req["body_file"], req.get("body_file_sha256"),
            label="note body file")
    except WriteRefused as exc:
        exc.site = "note.create.bad-body-file"
        raise
    note = _precheck_note(req["note"], body)
    repo = ctx.repo()
    note_id, path, content, deprecations = _resolve_note_create(
        root, repo, note, body)
    writes: dict[Path, str | bytes] = {path: content}
    writes.update(deprecations)
    try:
        expected_revisions = parse_expected_revisions(req.get("expected_revision"))
    except ValueError as exc:
        raise WriteRefused(
            str(exc), site="note.create.bad-expected-revision",
        ) from exc
    return Result(
        {"ok": True, "note_id": note_id,
         "note_path": path.relative_to(root).as_posix(),
         "deprecated": sorted(old.relative_to(root).as_posix()
                              for old in deprecations)},
        proposal=TransactionProposal(
            capability="note.create",
            writes=writes,
            artifact_ids=[note_id, *_id_list(note, "supersedes")],
            expected_revisions=expected_revisions,
        ),


    )


def _garden_notes(root):
    """(stable id, note) pairs for every garden seed.

    Loaded lazily on a durable-note miss, so the registered-note path —
    including its parse-only-notes budget — never pays for the garden.
    Identity is the same ``garden_id`` the manifest projects, so search
    rows and this read cannot disagree about what an id names.
    """
    repo = Repo(root=root)
    load_garden(repo, root)
    garden_root = root / "knowledge" / "garden"
    return [(garden_id(garden_root, note.path), note)
            for note in repo.garden_notes]


def _note_continuation(note_id: str, next_offset: object, limit: int, snapshot: str) -> dict[str, object]:
    """RECE D12: the exact snapshot-bound continuation, as metadata search's ``expand.next``."""
    if not isinstance(next_offset, int):
        return {}
    return {"expand": {"next": expansion(
        "note-read", note_id, "--offset", str(next_offset), "--limit", str(limit),
        "--expected-snapshot", snapshot)}}


def _render_note_read_payload(
    *,
    snapshot: str,
    note_id: str,
    rel_path: str,
    raw: bytes,
    content: str,
    offset: int,
    limit: int,
    req: dict,
) -> dict[str, object]:
    """Render full, agent, TOC, or section-selective payload for one note/garden seed."""
    want_toc = bool(req.get("toc"))
    section_spec = req.get("section")
    query_spec = req.get("query")
    context_sections = int(req.get("context_sections") or 0)
    omit_fm = bool(req.get("omit_frontmatter"))
    projection = str(req.get("projection") or "full")

    if context_sections < 0 or context_sections > 5:
        raise WriteRefused(
            "--context-sections must be between 0 and 5",
            site="note.content.bad-context-sections",
            prefixed=True,
            exit_code=2,
        )
    if want_toc and (section_spec is not None or query_spec is not None):
        raise WriteRefused(
            "--toc cannot be combined with --section or --query",
            site="note.content.conflicting-selectors",
            prefixed=True,
            exit_code=2,
        )
    if section_spec is not None and query_spec is not None:
        raise WriteRefused(
            "--section and --query cannot be combined",
            site="note.content.conflicting-selectors",
            prefixed=True,
            exit_code=2,
        )
    if context_sections > 0 and section_spec is None and query_spec is None:
        raise WriteRefused(
            "--context-sections requires --section or --query",
            site="note.content.context-without-selector",
            prefixed=True,
            exit_code=2,
        )

    content_sha256 = f"sha256:{hashlib.sha256(raw).hexdigest()}"

    if want_toc:
        return build_note_toc_payload(
            snapshot_id=snapshot,
            note_id=note_id,
            path=rel_path,
            content_sha256=content_sha256,
            content=content,
        )

    if section_spec is not None or query_spec is not None:
        _fm, sections = split_note_sections(content)
        if section_spec is not None:
            try:
                selected = parse_section_spec(sections, str(section_spec))
            except ValueError as exc:
                raise WriteRefused(
                    str(exc),
                    site="note.content.bad-section",
                    prefixed=True,
                    exit_code=2,
                ) from exc
            return build_note_section_payload(
                snapshot_id=snapshot,
                note_id=note_id,
                path=rel_path,
                content_sha256=content_sha256,
                content=content,
                selected_indices=selected,
                context_sections=context_sections,
                omit_frontmatter=True,
                selection_basis="explicit-section",
            )
        query_text = str(query_spec or "").strip()
        if not query_text:
            raise WriteRefused(
                "--query must be nonempty",
                site="note.content.empty-query",
                prefixed=True,
                exit_code=2,
            )
        selected = rank_note_sections_for_query(sections, query_text, top_k=2)
        return build_note_section_payload(
            snapshot_id=snapshot,
            note_id=note_id,
            path=rel_path,
            content_sha256=content_sha256,
            content=content,
            selected_indices=selected,
            context_sections=context_sections,
            omit_frontmatter=True,
            selection_basis="query-bm25",
            query=query_text,
        )

    if omit_fm or projection == "agent":
        body_content, fm_bytes = strip_note_frontmatter(content)
        payload = _content_envelope(
            "note-content", "note_id", note_id, rel_path,
            raw, body_content, offset, limit)
        out: dict[str, object] = {
            "schema_version": 1,
            "snapshot_id": snapshot,
            **payload,
            "frontmatter_omitted": fm_bytes > 0,
            "frontmatter_bytes": fm_bytes,
            **_note_continuation(note_id, payload["next_offset"], limit, snapshot),
        }
        if projection == "agent" and payload["next_offset"] is not None:
            _fm, sections = split_note_sections(content)
            out["toc"] = [sec.toc_outline_line() for sec in sections]
            out["expand"] = {
                **(out.get("expand") if isinstance(out.get("expand"), dict) else {}),
                "section": f"note-read {note_id} --section <idx> --expected-snapshot {snapshot}",
            }
        return out

    payload = _content_envelope(
        "note-content", "note_id", note_id, rel_path, raw, content, offset, limit)
    return {
        "schema_version": 1,
        "snapshot_id": snapshot,
        **payload,
        **_note_continuation(note_id, payload["next_offset"], limit, snapshot),
    }


def _note_result(req: dict, body: dict[str, object], meta: dict, content: str) -> Result:
    """The machine form, or with ``reply`` the note as readable text with its headings."""
    if not req.get("reply") or req.get("json"):
        return Result(body)
    front, sections = split_note_sections(content)
    state = [str(meta[key]) for key in ("authorship", "semantic_review") if meta.get(key)]
    return Result(text_reply_payload(body["snapshot_id"]), text_view={
        "snapshot_id": body["snapshot_id"],
        "form": "toc" if req.get("toc") else "text",
        "title": meta.get("title"),
        "state": ", ".join(state),
        "note": body,
        "outline": [{"index": row.index, "level": row.level, "heading": row.heading,
                     "end": row.end_char - len(front)} for row in sections],
    })


@register("note.content", kind="query", text=note_text, effects=OperationEffects.READ)
def note_read(ctx: OpContext, req: dict) -> Result:
    """Read a bounded segment, TOC, or heading section(s) of a durable note or garden seed."""
    root = ctx.root
    if req.get("reply") and not req.get("json"):
        req = {**req, "omit_frontmatter": True}
    try:
        offset, limit = _window_values(
            req["offset"], req["limit"], req.get("expected_snapshot"), 16000)
        snapshot = _snapshot(root, req.get("expected_snapshot"))
        repo = _note_collection(root)
        note = repo.notes.get(req["note_id"])
        if note is None:
            seeds = _garden_notes(root)
            garden = next((seed for stable_id, seed in seeds
                           if stable_id == req["note_id"]), None)
            if garden is None:
                candidates = [*repo.notes, *[stable_id for stable_id, _ in seeds]]
                message = not_found("note", req["note_id"], candidates)
                raise NotFound(
                    "note", req["note_id"], candidates,
                    site="note.content.unknown-note",
                    gateway_message=f"los: {message}",
                    exit_code=2,
                )
            raw = _bytes_inside_owner(
                root, garden.path, root / "knowledge" / "garden",
                escape="garden path escapes its garden owner",
                symlink="garden read refuses symlinks")
            content = raw.decode("utf-8")
            result_body = _render_note_read_payload(
                snapshot=snapshot,
                note_id=req["note_id"],
                rel_path=garden.path.relative_to(root).as_posix(),
                raw=raw,
                content=content,
                offset=offset,
                limit=limit,
                req=req,
            )
            _snapshot(root, snapshot)
            return _note_result(req, result_body, {"title": garden.slug}, content)
        raw = _note_bytes(root, note)
        content = raw.decode("utf-8")
        result_body = _render_note_read_payload(
            snapshot=snapshot,
            note_id=note.id,
            rel_path=note.path.relative_to(root).as_posix(),
            raw=raw,
            content=content,
            offset=offset,
            limit=limit,
            req=req,
        )
        _snapshot(root, snapshot)
        return _note_result(req, result_body, note.meta, content)
    except StaleSnapshot as exc:
        raise StaleSnapshot(
            str(exc),
            site="note.content.stale-snapshot",
            prefixed=True,
            exit_code=3,
        ) from exc
    except OSError as exc:
        raise WriteRefused(
            str(exc),
            site="note.content.read-failed",
            prefixed=True,
            exit_code=2,
        ) from exc
    except UnicodeError as exc:
        raise WriteRefused(
            str(exc),
            site="note.content.bad-encoding",
            prefixed=True,
            exit_code=2,
        ) from exc


#: Every record family ``search --type`` accepts: the manifest's
#: record types plus the two virtual discovery rows (garden seeds and
#: inbox files). An unknown value refuses with exit 2 instead of
#: answering an empty result, so ``total: 0`` always means "valid
#: filter, no matches". A test pins this set against the live
#: manifest's types, so a new record family updates it explicitly.
VALID_RECORD_TYPES = frozenset({
    "collection", "compatibility-alias", "concept", "coordination",
    "garden-note", "inbox-item", "module", "module-source-map", "note",
    "program", "project", "project-relationship", "source", "study-map",
    "topic-pack", "unit", "unit-material-synthesis", "workspace",
})


def _unknown_record_type(value: str) -> str:
    """Refusal for a mistyped ``--type``: suggestions plus the valid list."""
    hints = suggest(value, VALID_RECORD_TYPES)
    message = f"unknown record type: {value}"
    if hints:
        return (f"{message} (did you mean: {', '.join(hints)}? "
                f"valid types: {', '.join(sorted(VALID_RECORD_TYPES))})")
    return f"{message} (valid types: {', '.join(sorted(VALID_RECORD_TYPES))})"


def _array_window(req) -> tuple[int, int]:
    """Offset/limit check for the legacy array response: unbounded, valid only."""
    offset, limit = req["offset"], req["limit"]
    if offset < 0 or limit < 1:
        raise WriteRefused("offset must be nonnegative and limit at least 1")
    return offset, limit


#: Within one match strength: where a learner acts first, then what they read.
_SEARCH_TYPE_ORDER = {kind: rank for rank, kind in enumerate(
    ("unit", "concept", "module", "workspace", "note", "source"))}
_MATCHED_STAGE_LIMIT = 5


def _matched_stages(study_map: dict, words: list[str]) -> list[dict]:
    """Stages of one map whose title, or failing that objective, holds every word."""
    stages = [row for row in study_map.get("stages") or [] if isinstance(row, dict)]
    for field in ("title", "objective"):
        hits = [{"id": row.get("id"), "title": row.get("title")} for row in stages
                if all(word in str(row.get(field) or "").lower() for word in words)]
        if hits:
            return hits[:_MATCHED_STAGE_LIMIT]
    return []


#: Search match tiers, strongest first, as capabilities.yaml documents them.
_MATCH_EXACT = 0
_MATCH_TITLE = 1
_MATCH_ID = 2
_MATCH_OTHER = 3


def _match_strength(rec: dict, query: str, words: list[str], stages: list[dict]) -> int:
    """Strongest tier first: exact title or id, every word in a title, in the id, elsewhere."""
    title = str(rec.get("title") or "").lower()
    record_id = str(rec.get("id") or "").lower()
    if query in (title, record_id):
        return _MATCH_EXACT
    if all(word in title for word in words) or any(
            all(word in str(row["title"] or "").lower() for word in words) for row in stages):
        return _MATCH_TITLE
    return _MATCH_ID if all(word in record_id for word in words) else _MATCH_OTHER


def _metadata_matches(root: Path, req, snapshot: str) -> tuple[list[dict], list[str], list[int]]:
    """Literal-AND metadata matches, strongest first, stable within a strength.

    Shared by the legacy array response and the opt-in page packet, so the
    two cannot disagree about what matches. An operator that cuts output keeps
    the head, so the head must hold the record named after the query. A Unit or
    study map also names its matching stages, because search has no stage rows.
    An empty query lists rows in manifest order. An inbox listing failure refuses
    here: discovery must not silently omit drops. The caller's snapshot is
    shared with the manifest read so one search hashes once, not twice.
    """
    manifest = _fresh_manifest(root, snapshot_id=snapshot)
    words = [w for w in req["query"].lower().split() if w]
    rows = list(manifest["records"])
    if not req["type"] or req["type"] == "garden-note":
        rows.extend(manifest.get("garden_entries", []) or [])
    if not req["type"] or req["type"] == "inbox-item":
        try:
            rows.extend(_inbox_search_rows(root))
        except OSError as exc:
            raise WriteRefused(f"cannot list work/inbox: {exc}") from exc
    stages_by_unit = {rec.get("unit_id"): _matched_stages(rec, words) for rec in rows
                      if rec.get("type") == "study-map"} if words else {}
    query = " ".join(words)
    ranked = []
    hits = [0] * len(words)
    for rec in rows:
        if req["type"] and rec.get("type") != req["type"]:
            continue
        if rec.get("type") == "note" and rec.get("state") == "deprecated":
            continue
        if rec.get("type") == "concept" and rec.get("deprecated") is True:
            continue
        hay = "\n".join(flatten_search_values(rec)).lower()
        found = [word in hay for word in words]
        for index, hit in enumerate(found):
            if hit:
                hits[index] += 1
        if all(found):
            row = _discovery_row(rec)
            kind = rec.get("type")
            stages = []
            if kind in ("unit", "study-map"):
                stages = stages_by_unit.get(rec.get("id") if kind == "unit" else rec.get("unit_id")) or []
            if stages:
                row["matched_stages"] = stages
            ranked.append(((_match_strength(rec, query, words, stages),
                            _SEARCH_TYPE_ORDER.get(kind, len(_SEARCH_TYPE_ORDER))), row))
    if words:
        ranked.sort(key=lambda item: item[0])
    return [row for _, row in ranked], words, hits


def _metadata_next_command(req, limit: int, next_offset: int, snapshot: str) -> str:
    parts = ["search", req["query"]]
    if req["type"]:
        parts += ["--type", req["type"]]
    parts += ["--page", "--limit", str(limit), "--offset", str(next_offset),
              "--expected-snapshot", snapshot]
    return expansion(*parts)


def _metadata_search_page(ctx: OpContext, req: dict) -> Result:
    """Opt-in paged metadata packet: totals and a snapshot-bound continuation."""
    root = ctx.root
    try:
        offset, limit = _window_values(
            req["offset"], req["limit"], req.get("expected_snapshot"), 100)
        snapshot = _snapshot(root, req.get("expected_snapshot"))
        matches, words, hits = _metadata_matches(root, req, snapshot)
        notices = []
        if not matches and words:
            notices.append(
                f"los: {empty_search_hint('record', words, hits)}")
        total = len(matches)
        items = matches[offset:offset + limit]
        next_offset = offset + limit if offset + limit < total else None
        _snapshot(root, snapshot)
        return Result(
            {"schema_version": 1, "snapshot_id": snapshot,
             "contract": "metadata-search-page",
             "items": items, "total": total,
             "offset": offset, "returned": len(items),
             "next_offset": next_offset,
             "has_more": next_offset is not None,
             "expand": {"next": _metadata_next_command(req, limit, next_offset, snapshot)
                        if next_offset is not None else None}},
            human_view=Presentation(notices=tuple(notices)),

        )
    except StaleSnapshot as exc:
        raise StaleSnapshot(
            str(exc),
            site="note.search.stale-snapshot",
            prefixed=True,
            exit_code=3,
        ) from exc
    except OSError as exc:
        raise WriteRefused(
            str(exc),
            site="note.search.read-failed",
            prefixed=True,
            exit_code=2,
        ) from exc


def empty_search_hint(row_word: str, terms: list[str], hits: list[int]) -> str:
    """One-line stderr disclosure for an empty literal-AND result.

    Names how many rows each term matched on its own, so the caller can
    see which term eliminated the answer. stdout shapes stay untouched.
    """
    shown = [f"{term}={count}"
             for term, count in zip(terms[:20], hits[:20], strict=True)]
    if len(terms) > 20:
        shown.append(f"+{len(terms) - 20} more")
    plural = "s" if len(terms) != 1 else ""
    return (f"no {row_word} matches all {len(terms)} term{plural}; "
            f"per-term {row_word} hits: {' '.join(shown)}")


def flatten_search_values(value) -> list[str]:
    """Every searchable scalar inside a JSON-like value, in stable order.

    THE shared search haystack (F14): metadata search flattens each record
    and content search flattens each note's frontmatter through here, so a
    key name can never match in either path. Every string, number and
    boolean is searchable — ids and paths included — while key names,
    punctuation and nulls are not.
    """
    if isinstance(value, str):
        return [value]
    if isinstance(value, bool):
        return ["true" if value else "false"]
    if isinstance(value, (int, float)):
        return [json.dumps(value, ensure_ascii=False)]
    if isinstance(value, dict):
        found: list[str] = []
        for item in value.values():
            found.extend(flatten_search_values(item))
        return found
    if isinstance(value, (list, tuple)):
        found = []
        for item in value:
            found.extend(flatten_search_values(item))
        return found
    return []


#: A frontmatter mapping key at the start of its line: `key:`, an indented
#: `nested:`, a `- listed:` pair, or a quoted key. Values stay verbatim.
_FRONTMATTER_KEY_RE = re.compile(
    r"^(\s*(?:-\s+)?)"
    r"(?:[A-Za-z0-9_][A-Za-z0-9_.\-]*|\"[^\"]*\"|'[^']*')"
    r"(\s*:)")


def _blank_frontmatter_keys(front: str) -> str:
    """The frontmatter block with every key's `name:` footprint blanked.

    Length-preserving (spaces), so positions in the blanked text are true
    file positions and snippets keep true line numbers. Values — including
    colons and quotes inside them — stay verbatim and searchable.
    """
    out = []
    for line in front.split("\n"):
        match = _FRONTMATTER_KEY_RE.match(line)
        if match:
            end = match.end(2)
            line = " " * end + line[end:]
        out.append(line)
    return "\n".join(out)


def _note_match_text(meta: dict, text: str) -> str:
    """One note's content haystack: frontmatter values plus the verbatim body.

    Values come from the loader-parsed frontmatter through the shared
    flattener, so keys never match; the body is unchanged.
    """
    front = FRONTMATTER_RE.match(text)
    body = text[front.end():] if front else text
    return "\n".join([*flatten_search_values(meta), body])


def _content_term_hits(root, ordered, terms, *, actual_bytes=None):
    """Per-term note counts for an empty content result, or None.

    Best-effort by design: the search itself already answered [], so a
    read racing the hint must never fail the command.
    """
    try:
        hits = [0] * len(terms)
        for note in ordered:
            text = _note_match_text(
                note.meta, _search_note_bytes(root, note, actual_bytes).decode("utf-8"))
            for index, term in enumerate(terms):
                if term.search(text):
                    hits[index] += 1
        return hits
    except (WriteRefused, OSError, UnicodeError):
        return None


def _match_verified(items, terms):
    """Run the current regex verification over admitted note bytes.

    ``items`` is (note id, title, repo-relative path, raw bytes, parsed
    frontmatter). Pure: every read happened before this call, so the
    indexed path verifies from discovered bytes without re-reading.
    Matching is values-only in frontmatter (the shared flattener over the
    parsed meta) plus the verbatim body; snippet positions come from the
    key-blanked raw text, so they keep true file line numbers.
    """
    matches = []
    for note_id, title, relpath, raw, meta in items:
        text = raw.decode("utf-8")
        haystack = _note_match_text(meta, text)
        if not all(term.search(haystack) for term in terms):
            continue
        front = FRONTMATTER_RE.match(text)
        boundary = front.end() if front else 0
        body = text[boundary:]
        regions = {
            "metadata": "\n".join(flatten_search_values(
                {k: v for k, v in meta.items() if k not in {"claims", "claim_refs"}})),
            "claims": "\n".join(flatten_search_values(
                {k: v for k, v in meta.items() if k in {"claims", "claim_refs"}})),
            "prose": body,
        }
        kinds = [kind for kind, values in regions.items() if any(term.search(values) for term in terms)]
        # A decoded YAML scalar need not occur literally in the source.
        # Never assign it a guessed line or present a key as prose.
        blanked = _blank_frontmatter_keys(text[:boundary])
        locations = set()
        for term in terms:
            if (hit := term.search(body)) is not None:
                locations.add(boundary + hit.start())
            if (any(term.search(regions[key]) for key in ("metadata", "claims"))
                    and (hit := term.search(blanked)) is not None):
                locations.add(hit.start())
        snippets = []
        lines = set()
        for position in sorted(locations, key=lambda pos: (pos < boundary, pos)):
            line = text.count("\n", 0, position) + 1
            if line in lines:
                continue
            lines.add(line)
            start = max(text.rfind("\n", 0, position) + 1, position - 100)
            end = text.find("\n", position)
            end = min(end if end >= 0 else len(text), position + 180)
            snippets.append({"line": line, "text": text[start:end],
                             "region": "frontmatter" if position < boundary else "prose"})
            if len(snippets) == 8:
                break
        snippets.sort(key=lambda row: row["line"])
        matches.append({"id": note_id, "type": "note", "title": title,
                        "path": relpath,
                        "content_sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
                        "match_kind": kinds[0] if len(kinds) == 1 else "mixed",
                        "matched_in": kinds, "snippets": snippets})
    return matches


# MEASURED (S23 cold-search scaling, 2026-09-26): 145 notes 1.02s cold /
# 0.76s warm; 290 notes 1.07s / 0.84s; 725 notes 2.00s / 1.14s. Loader
# dominates (warm tracks cold); no index or rebuild work triggered.
def _search_note_bytes(root, note, actual_bytes):
    if actual_bytes is None:
        return _note_bytes(root, note)
    if note.id not in actual_bytes:
        actual_bytes[note.id] = _note_bytes(root, note)
    return actual_bytes[note.id]


def _exhaustive_content_search(root, ordered, terms, *, actual_bytes=None):
    """The current implementation, kept as the differential oracle."""
    matches = []
    for note in ordered:
        raw = _search_note_bytes(root, note, actual_bytes)
        matches.extend(_match_verified(
            [(note.id, note.meta.get("title", note.id),
              note.path.relative_to(root).as_posix(), raw, note.meta)], terms))
    return matches


def _indexed_content_search(root, ordered, terms, raw_terms, *, staging: Staging, actual_bytes=None):
    """Indexed path: derived postings narrow candidates, regex verifies.

    Reads every note once with the same admitted reader (identical
    refusals), then verifies only candidates from those bytes. A query
    the prefilter cannot narrow (None) verifies every note instead. The
    prefilter grams the shared values-plus-body haystack — the exact
    text verification matches — so frontmatter key names match at no
    stage: every true match is still a candidate, and false positives
    verify out.
    """
    blobs = {}
    for note in ordered:
        raw = _search_note_bytes(root, note, actual_bytes)
        blobs[note.id] = NoteBlob(
            note_id=note.id,
            relpath=note.path.relative_to(root).as_posix(),
            title=note.meta.get("title", note.id),
            raw=raw,
            haystack=_note_match_text(note.meta, raw.decode("utf-8")))
    registry, inputs = build_registry(list(blobs.values()))
    postings = evaluate(
        root, POSTINGS_NODE_ID, registry=registry, inputs=inputs, staging=staging,
    ).value
    shortlist = candidates(root, postings, raw_terms)
    if shortlist is None:
        selected = ordered
    else:
        wanted = set(shortlist)
        selected = [note for note in ordered if note.id in wanted]
    matches = []
    for note in selected:
        blob = blobs[note.id]
        matches.extend(_match_verified(
            [(blob.note_id, blob.title, blob.relpath, blob.raw, note.meta)],
            terms))
    return matches


def _note_collection(root):
    """Load only the note registry for note reads/search, not a complete Repo.

    The partial model stays inside these note-only paths. Full canonical
    fingerprints still guard the read before and after, including continuation.
    """
    repo = Repo(root=root)
    load_notes(repo, root)
    return repo


#: From here on the words are a text to compare, not a few words to look up.
_SENTENCE_WORDS = 4


def _by_fit(repo: Repo, matches: list[dict], query: str) -> list[dict]:
    """The same notes, the best one first, each with the part that fits best."""
    found = {row["id"]: row for row in matches}
    best = closest_passages(
        [note for note in comparable_notes(repo) if note.id in found], query,
        limit=len(found), per_note=1,
    )
    first = [{**found.pop(row["id"]), "passage": row} for row in best]
    return [*first, *found.values()]


def _content_search(ctx: OpContext, req: dict) -> Result:
    root = ctx.root
    try:
        offset, limit = _window_values(
            req["offset"], req["limit"], req.get("expected_snapshot"), 100)
        if req["type"] not in (None, "note"):
            raise WriteRefused(
                "--content currently supports durable notes; use --type note")
        raw_terms = req["query"].split()
        terms = [re.compile(re.escape(term), re.IGNORECASE) for term in raw_terms]
        if not terms:
            raise WriteRefused("content search requires a nonempty query")
        snapshot = _snapshot(root, req.get("expected_snapshot"))
        repo = _note_collection(root)
        # A read refuses when the failures bear on the answer it is about to
        # give, and this search is over notes: an unreadable note may be a
        # hit that never appears, while an unreadable project cannot be.
        # Refusal rather than a partial answer, because the bounded-read
        # envelope is a closed contract — a short answer here would have to
        # report itself as total.
        note_dir = root / "knowledge" / "notes"
        note_failures = [
            (path, message) for path, message in repo.parse_failures
            if path.is_relative_to(note_dir)
        ]
        if note_failures:
            raise WriteRefused(unreadable_refusal(root, note_failures, "search"))
        ordered = sorted(
            (
                row for row in repo.notes.values()
                if row.meta.get("state") != "deprecated"
            ),
            key=lambda row: row.id,
        )
        actual_bytes = {}

        def finish(matches) -> Result:
            notices = []
            hint_hits = None
            # Same order in both forms; only the readable one shows the fitting part.
            matches = _by_fit(repo, matches, req["query"])
            if not req.get("with_passage"):
                matches = [{k: v for k, v in row.items() if k != "passage"} for row in matches]
            payload = {
                "schema_version": 1, "snapshot_id": snapshot,
                "contract": "note-content-search",
                "items": matches[offset:offset + limit],
                "total": len(matches),
                "next_offset": offset + limit if offset + limit < len(matches) else None,
            }
            if not matches:
                hint_hits = _content_term_hits(root, ordered, terms, actual_bytes=actual_bytes)
                if hint_hits is not None:
                    notices.append(
                        f"los: {empty_search_hint('note', raw_terms, hint_hits)}")
            if not matches or len(terms) > _SENTENCE_WORDS:
                payload["closest"] = closest_passages(comparable_notes(repo), req["query"])
            _snapshot(root, snapshot)
            if req.get("projection") == "agent":
                section_indices: dict[tuple[str, str], int] = {}
                for row in payload.get("closest") or []:
                    nid = str(row.get("id") or "")
                    sec_name = str(row.get("section") or "")
                    note_obj = repo.notes.get(nid)
                    if note_obj is not None and sec_name:
                        raw_b = _search_note_bytes(root, note_obj, actual_bytes)
                        idx = resolve_heading_to_section_index(
                            raw_b.decode("utf-8"), sec_name,
                        )
                        if idx is not None:
                            section_indices[(nid, sec_name)] = idx
                return Result(
                    agent_note_content_search_payload(
                        payload,
                        raw_terms=raw_terms,
                        term_hits=hint_hits,
                        closest_section_indices=section_indices,
                    ),
                    human_view=Presentation(notices=tuple(notices)),
                )
            return Result(
                payload,
                human_view=Presentation(notices=tuple(notices)),
            )

        if os.environ.get("LOS_NO_CACHE") != "1":
            staging = Staging()
            try:
                matches = _indexed_content_search(
                    root, ordered, terms, raw_terms, staging=staging, actual_bytes=actual_bytes,
                )
            except DerivedError:
                staging.discard()
            else:
                result = finish(matches)  # Includes the final snapshot guard.
                if not staging.pending:
                    return result
                try:
                    # Query locks can be shared. Only exclusive maintenance may sweep.
                    commit_staging(root, staging, sweep=False)
                except (DerivedError, TransactionFailure, OSError):
                    staging.discard()
                else:
                    return result

        # Cache failures never mask source refusals. Reuse the same admitted
        # bytes for exhaustive verification, hints and the final snapshot guard.
        return finish(_exhaustive_content_search(root, ordered, terms, actual_bytes=actual_bytes))
    except StaleSnapshot as exc:
        raise StaleSnapshot(
            str(exc),
            site="note.search.stale-snapshot",
            prefixed=True,
            exit_code=3,
        ) from exc
    except OSError as exc:
        raise WriteRefused(
            str(exc),
            site="note.search.read-failed",
            prefixed=True,
            exit_code=2,
        ) from exc
    except UnicodeError as exc:
        raise WriteRefused(
            str(exc),
            site="note.search.bad-encoding",
            prefixed=True,
            exit_code=2,
        ) from exc


#: Rows of the readable reply; a caller that wants more says ``--limit``.
_READABLE_ROWS = 8
_MACHINE_ROWS = 50


def _search_readable(ctx: OpContext, req: dict) -> Result:
    """The same matches as the machine form, as one line each."""
    limit = _READABLE_ROWS if req.get("limit") is None else req["limit"]
    view: dict[str, object] = {"query": req["query"], "notes_only": bool(req.get("content"))}
    if req.get("content"):
        found = _content_search(ctx, {**req, "limit": limit, "projection": "full", "with_passage": True})
        payload = found.payload
        assert isinstance(payload, dict)
        view.update(snapshot_id=payload["snapshot_id"], items=payload["items"], total=payload["total"],
                    offset=req["offset"], closest=payload.get("closest"))
        notices = found.human_view.notices if isinstance(found.human_view, Presentation) else ()
        view["hint"] = notices[0].removeprefix("los: ").partition("; ")[2] if notices else None
    else:
        offset, limit = _array_window({**req, "limit": limit})
        snapshot = _snapshot(ctx.root, req.get("expected_snapshot"))
        matches, words, hits = _metadata_matches(ctx.root, req, snapshot)
        _snapshot(ctx.root, snapshot)
        kinds: dict[str, int] = {}
        for row in matches:
            kinds[str(row.get("type"))] = kinds.get(str(row.get("type")), 0) + 1
        view.update(snapshot_id=snapshot, items=matches[offset:offset + limit], total=len(matches),
                    offset=offset, kinds=kinds)
        if not matches and words:
            view["hint"] = empty_search_hint("record", words, hits).partition("; ")[2]
    return Result(text_reply_payload(view["snapshot_id"]), text_view=view)


@register("note.search", kind="query", text=record_search_text, effects=OperationEffects.DERIVED_WRITE)
def search(ctx: OpContext, req: dict) -> Result:
    """Search records, garden seeds, and inbox filenames; empty query lists rows."""
    if req["type"] is not None and req["type"] not in VALID_RECORD_TYPES:
        raise WriteRefused(_unknown_record_type(req["type"]))
    if req.get("reply") and not req.get("json"):
        return _search_readable(ctx, req)
    if req.get("limit") is None:
        req = {**req, "limit": _MACHINE_ROWS}
    projection = req.get("projection") or "full"
    if projection not in ("full", "agent"):
        raise WriteRefused(
            "--projection must be full or agent",
            site="note.search.bad-form",
            prefixed=True,
            exit_code=2,
        )
    if req.get("content"):
        if req.get("page"):
            raise WriteRefused(
                "--page pages metadata search; --content already paginates",
                site="note.search.page-content",
                prefixed=True,
                exit_code=2,
            )
        return _content_search(ctx, req)
    if req.get("page"):
        res = _metadata_search_page(ctx, req)
        if projection == "agent" and isinstance(res.payload, dict):
            return Result(
                agent_record_search_payload(
                    res.payload, snapshot_id=str(res.payload.get("snapshot_id") or ""),
                ),
                human_view=res.human_view,
            )
        return res
    root = ctx.root
    try:
        offset, limit = _array_window(req)
        snapshot = _snapshot(root, req.get("expected_snapshot"))
        matches, words, hits = _metadata_matches(root, req, snapshot)
        _snapshot(root, snapshot)
    except StaleSnapshot as exc:
        raise StaleSnapshot(
            str(exc),
            site="note.search.stale-snapshot",
            prefixed=True,
            exit_code=3,
        ) from exc
    except OSError as exc:
        raise WriteRefused(
            str(exc),
            site="note.search.read-failed",
            prefixed=True,
            exit_code=2,
        ) from exc
    notices = []
    if not matches and words:
        notices.append(f"los: {empty_search_hint('record', words, hits)}")
    shown = matches[offset:offset + limit]
    if len(matches) > offset + limit:
        notices.append(
            f"los: showing {len(shown)} of {len(matches)} matches; "
            f"continue with --offset {offset + limit}, or use --page for "
            "totals and a snapshot-bound continuation")
    if projection == "agent":
        return Result(
            agent_record_search_payload(shown, snapshot_id=snapshot),
            human_view=Presentation(notices=tuple(notices)),
        )
    return Result(
        shown,
        human_view=Presentation(notices=tuple(notices)),

    )
