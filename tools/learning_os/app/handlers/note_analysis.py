"""Durable analysis notes: preparation and saving."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import stat
from pathlib import Path, PurePosixPath

from jsonschema import ValidationError

from learning_os.app.context import OpContext
from learning_os.app.gateway import prepare_review_envelope
from learning_os.app.gateway import read_content_bound_file as _read_content_bound_file
from learning_os.app.gateway import read_structured_file as _read_structured_file
from learning_os.app.handlers._shared import NOTES_PREFIX
from learning_os.app.note_claim_admission import (
    admit_analysis_claims,
    complete_research_origins,
    origin_workspaces,
    resolve_claim_drafts,
)
from learning_os.app.proposal import ResponsePayload, Result, TransactionProposal
from learning_os.app.registry import OperationEffects, register
from learning_os.domain import ids
from learning_os.domain.failures import WriteRefused
from learning_os.domain.note_claims import append_claims_section
from learning_os.store import observations
from learning_os.store.codec import render_exact_note as _analysis_render_exact_note
from learning_os.store.contracts.batch_notes import (
    ANALYSIS_FIELDS,
    ANALYSIS_FIELDS_ORDERED,
    ANALYSIS_HANDLER_OWNED,
    BATCH_FIELDS,
    BATCH_ITEM_FIELDS,
    BATCH_MAX_NOTES,
    BATCH_MIN_NOTES,
)
from learning_os.store.contracts.json_schema import load_standalone_validator
from learning_os.store.contracts.write_scopes import (
    WriteScopeError,
    guard_tool_output_path,
    path_segment,
)
from learning_os.store.fs import atomic_write_text_exclusive
from learning_os.store.layout import PathBoundaryError
from learning_os.store.material_analysis import (
    BARE_DIGEST_RE,
    CARD_HANDLE_RE,
    READING_ORIGIN_FIELDS,
    binding_consistent,
    normalize_binding_spellings,
    observe_local_material,
)
from learning_os.store.materials.evidence_verify import (
    EvidenceVerifyError,
)
from learning_os.store.materials.evidence_verify import (
    check_promotion_material as _shared_check_promotion_material,
)
from learning_os.store.materials.reading_cards import (
    ReadingStore,
    ReadingStoreError,
)
from learning_os.store.materials.resolution import (
    MATERIAL_RESOURCE_SUFFIXES,
    MATERIAL_SCHEME,
    material_uri_authority,
    resolve_material_target,
)
from learning_os.store.revisions import artifact_revision
from learning_os.store.transactions import parse_expected_revisions


@register("note.analysis.save", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def note_analysis_save(ctx: OpContext, req: dict) -> Result:
    """Preserve one source analysis as a durable reference note."""
    root = ctx.root
    _, body = _read_content_bound_file(
        req["body_file"], req.get("body_file_sha256"),
        label="analysis body file")
    binding = _precheck_analysis(req["analysis"], body)
    repo = ctx.repo()
    note_id, path, content = _resolve_note(
        root, repo, req["analysis"], binding, body)
    if content is None:
        return Result(
            {"ok": True, "replayed": True, "note_id": note_id,
             "note_path": path.relative_to(root).as_posix()},

        )
    try:
        expected_revisions = parse_expected_revisions(req.get("expected_revision"))
    except ValueError as exc:
        raise WriteRefused(str(exc)) from exc
    return Result(
        {"ok": True, "replayed": False, "note_id": note_id,
         "note_path": path.relative_to(root).as_posix()},
        proposal=TransactionProposal(
            capability="note.analysis.save",
            writes={path: content},
            artifact_ids=[note_id],
            expected_revisions=expected_revisions,
        ),


    )


def _read_batch_items(bundle: object) -> list[tuple[int, dict, dict, bytes]]:
    """Read and precheck every batch body before the snapshot guard.

    Each item carries its own content-bound body file, so the bytes hashed
    here are the approved bytes even if a file changes before the write.
    Returns (index, analysis, binding, body) per item, in request order.
    """
    if not isinstance(bundle, dict):
        raise WriteRefused("bundle must be an object")
    unknown = set(bundle) - BATCH_FIELDS
    if unknown:
        raise WriteRefused("bundle has unknown fields: "
                           + ", ".join(sorted(str(key) for key in unknown)))
    items = bundle.get("notes")
    if not isinstance(items, list) or len(items) < BATCH_MIN_NOTES:
        raise WriteRefused("bundle must carry a non-empty notes list")
    if len(items) > BATCH_MAX_NOTES:
        raise WriteRefused(f"batch carries {len(items)} notes; "
                           f"at most {BATCH_MAX_NOTES} per batch")
    prepared: list[tuple[int, dict, dict, bytes]] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise WriteRefused(f"batch item {index} must be an object")
        unknown = set(item) - BATCH_ITEM_FIELDS
        if unknown:
            raise WriteRefused(f"batch item {index} has unknown fields: "
                               + ", ".join(sorted(str(key) for key in unknown)))
        if not isinstance(item.get("body_file"), str) or not item["body_file"]:
            raise WriteRefused(f"batch item {index} needs a body_file path")
        _, body = _read_content_bound_file(
            item["body_file"], item.get("body_file_sha256"),
            label=f"batch item {index} body file")
        try:
            binding = _precheck_analysis(item.get("analysis"), body)
        except WriteRefused as exc:
            raise WriteRefused(f"batch item {index}: {exc}") from exc
        note_id = item["analysis"]["id"]
        if note_id in seen:
            # Even two identical rows refuse: the transaction needs unique
            # artifact ids, and silently dropping one would lie about what
            # the batch carried.
            raise WriteRefused(
                f"batch carries note id {note_id} twice; refusing")
        seen.add(note_id)
        prepared.append((index, item["analysis"], binding, body))
    return prepared


@register("note.analysis.save_batch", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def note_analysis_save_batch(ctx: OpContext, req: dict) -> Result:
    """Preserve up to 20 source analyses atomically under one receipt."""
    root = ctx.root
    prepared = _read_batch_items(req["bundle"])
    repo = ctx.repo()
    writes: dict[Path, bytes] = {}
    created: list[str] = []
    replayed_ids: list[str] = []
    paths: dict[str, str] = {}
    for index, analysis, binding, body in prepared:
        try:
            note_id, path, content = _resolve_note(
                root, repo, analysis, binding, body)
        except WriteRefused as exc:
            raise WriteRefused(
                f"batch item {index} ({analysis['id']}): {exc}") from exc
        paths[note_id] = path.relative_to(root).as_posix()
        if content is None:
            replayed_ids.append(note_id)
        else:
            created.append(note_id)
            writes[path] = content
    if not writes:
        return Result(
            {"ok": True, "replayed": True, "created_note_ids": [],
             "replayed_note_ids": replayed_ids, "note_paths": paths},

        )
    # The envelope guards every batch id, but only new notes become
    # transaction artifacts: replayed notes keep their revision exactly
    # as a single-note replay does.
    try:
        revisions = parse_expected_revisions(req.get("expected_revision"))
    except ValueError as exc:
        raise WriteRefused(str(exc)) from exc
    wanted = set(created)
    expected = {artifact: revision
                for artifact, revision
                in revisions.items()
                if artifact in wanted}

    def finish_analysis_save_batch(confirmation):
        return {**confirmation, "ok": True, "replayed": False,
                "created_note_ids": created,
                "replayed_note_ids": replayed_ids, "note_paths": paths}

    return Result(
        ResponsePayload({"ok": True, "replayed": False, "created_note_ids": created,
         "replayed_note_ids": replayed_ids, "note_paths": paths}, finish_analysis_save_batch({}), confirmation='prepend'),
        proposal=TransactionProposal(
            capability="note.analysis.save_batch",
            writes=writes,
            artifact_ids=created,
            expected_revisions=expected,
        ),



    )


def _analysis_safe(root: Path, path: Path) -> Path:
    """Reject links before reading even when a link would resolve in-tree."""
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise WriteRefused(f"analysis save cannot use a symlink: {relative}")
    return path


def _analysis_schema(root: Path, name: str, data: object) -> None:
    validator = load_standalone_validator(
        root / f"system/schema/{name}.schema.json", format_checker=True,
    )
    try:
        validator.validate(data)
    except ValidationError as exc:
        raise WriteRefused(f"{name}: {exc.message}") from exc


def _analysis_destination(root: Path, note_id: str, relpath: object) -> Path:
    if not isinstance(relpath, str) or not relpath:
        raise WriteRefused("analysis path must be a repo-relative note path")
    relative = Path(relpath)
    if relative.is_absolute() or ".." in relative.parts:
        raise WriteRefused("analysis path must stay inside knowledge/notes/")
    if relative.suffix != ".md" or relative.stem != note_id:
        raise WriteRefused("analysis filename must be the note id with .md")
    try:
        relative.relative_to(NOTES_PREFIX)
    except ValueError:
        raise WriteRefused("analysis path must stay inside knowledge/notes/") from None
    path = root / relative
    return _analysis_safe(root, path)


def _normalize_binding_material_uri(repo, binding: dict) -> dict:
    """Resolve a ``material://`` binding to its materials-relative path.

    The URI authority must equal the binding's ``source_id``: naming a
    registered source's file while withholding (or mismatching) the source
    claim is incoherent. Resolution prefers the id-alias tree
    (``materials/.flat``), which maps the authority to the physical folder;
    without it the REL resolves under the source's registered material
    folder. An unresolvable URI still normalizes lexically, so the
    observability check below can diagnose it honestly.
    """
    material = binding.get("material")
    if not isinstance(material, str) or not material.startswith(MATERIAL_SCHEME):
        return binding
    source_id = binding.get("source_id")
    authority = material_uri_authority(material)
    if authority is None:
        raise WriteRefused(
            f"binding.material is not a safe material:// URI: {material!r} "
            "(expected material://SOURCE_ID/REL)")
    if source_id is None:
        raise WriteRefused(
            "binding.material is a material:// URI but the binding names no "
            f"source_id; use the materials-relative path instead, or resolve "
            f"against {authority!r}")
    if authority != source_id:
        raise WriteRefused(
            f"binding.material authority {authority!r} must equal "
            f"binding.source_id {source_id!r}")
    parts = PurePosixPath(material[len(MATERIAL_SCHEME):]).parts
    if len(parts) < 2:
        raise WriteRefused(
            f"binding.material names no file: {material!r} "
            "(expected material://SOURCE_ID/REL)")
    # Canonical recognition is separate from the legacy safety diagnostics.
    if ids.is_valid("material-uri", material):
        material = ids.parse("material-uri", material)
        parts = PurePosixPath(material[len(MATERIAL_SCHEME):]).parts
    rel = "/".join(parts[1:])
    materials_dir = repo.learningos_root / "materials"
    try:
        target = resolve_material_target(
            material, resolution_root=repo.materials_root,
            boundary_root=materials_dir)
    except (PathBoundaryError, FileNotFoundError, OSError):
        target = None
    if target is not None:
        relative = target.resolve().relative_to(materials_dir.resolve())
        return {**binding, "material": relative.as_posix()}
    registered = (repo.sources.get(source_id) or {}).get("material")
    if material_uri_authority(registered) is None:
        raise WriteRefused(
            f"source {source_id!r} registers no local material; cannot resolve "
            f"binding.material {material!r}")
    folder = str(registered)[len(MATERIAL_SCHEME):].rstrip("/")
    if PurePosixPath(folder).suffix.lower() in MATERIAL_RESOURCE_SUFFIXES:
        folder = PurePosixPath(folder).parent.as_posix()
    candidate = f"{folder}/{rel}" if folder not in ("", ".") else rel
    return {**binding, "material": candidate}


def _verify_resolved_material(root: Path, repo, binding: dict) -> None:
    """A resolved binding claims live registered bytes: observe them.

    Digest agreement proves the agent's story is coherent; this proves it
    is true. The material must exist and hash to the claimed live digest
    right now, and it must be the source's registered file or lie under
    the source's registered directory — compared as resolved filesystem
    locations so `.flat` id-aliases match their physical targets.

    Each unobservable state names itself: `stale` only when the observed
    bytes genuinely differ, a missing file as not resolving, an escaping
    path as not materials-relative.
    """
    materials = root.parent / "materials"
    observation = observe_local_material(
        materials, str(binding.get("material") or ""),
        str(binding.get("live_source_digest") or ""))
    if observation["status"] == "stale":
        raise WriteRefused(
            "resolved material is not observable at its claimed live "
            "digest (stale)")
    if observation["status"] == "missing":
        raise WriteRefused(
            f"resolved material does not resolve: {binding.get('material')!r} "
            "names no readable file under materials/ (expected a "
            "materials-relative path like 'course/deck.pdf', a "
            "material://SOURCE_ID/REL URI, or a leading materials/ path)")
    if observation["status"] != "current":
        raise WriteRefused(
            "resolved material is not a materials-relative path: "
            f"{binding.get('material')!r} (expected a path under materials/ "
            "without a leading '/' or '..')")
    # New promotions establish exact source ownership with the card's path.
    if binding.get("reading_origin") is None:
        _check_source_owns_material(
            root, repo, str(binding.get("source_id") or ""),
            str(binding.get("material") or ""))


def _check_source_owns_material(root: Path, repo, source_id: str, material: str,
                                *, subject: str = "resolved material") -> None:
    """Refuse a material that is not the source's registered bytes' home.

    Digest agreement says two files hold the same bytes; it says nothing about
    which source they belong to, and a card or a note that names another
    source's copy has attributed the observation to the wrong authority even
    when the hashes match. Ownership is compared as resolved filesystem
    locations so `.flat` id-aliases match their physical targets.
    """
    materials = root.parent / "materials"
    registered = (repo.sources.get(source_id) or {}).get("material")
    authority = material_uri_authority(registered)
    if authority is None:
        raise WriteRefused(
            f"{subject}: source {source_id!r} registers no local material")
    # A route's locator resolves under the registered URI's authority
    # (`project_material_resource` builds material://AUTHORITY/LOCATOR), so a
    # span `material-span` binds may sit beside the registered file or folder
    # (older-lecture-slides/ next to lecture-slides/). The authority tree is
    # the source's material, exactly as route projection reads it.
    try:
        boundary = materials.resolve()
        base = (repo.materials_root / str(registered)[len(MATERIAL_SCHEME):]).resolve()
        scope = (repo.materials_root / authority).resolve()
        target = (materials / material).resolve()
        base.relative_to(boundary)
        scope.relative_to(boundary)
        target.relative_to(boundary)
    except (OSError, ValueError):
        raise WriteRefused(
            f"{subject} escapes the materials tree") from None
    if target != base and base not in target.parents \
            and scope not in target.parents:
        raise WriteRefused(
            f"{subject} is not the source's registered file or "
            "under its registered directory")


def _check_promotion_material(root: Path, repo, source_id: str,
                              card_material: str, binding_material: str) -> None:
    """Bind the kept card to the live file and its exact source membership."""
    try:
        _shared_check_promotion_material(
            root, repo, source_id, card_material, binding_material
        )
    except EvidenceVerifyError as exc:
        if exc.reason == "material-unsafe-path":
            raise WriteRefused(
                "the card and binding must resolve to the same physical file"
            ) from None
        raise WriteRefused(
            "the card's material is not the source's registered file, "
            "a member of its registered directory, or a file named by one of its routes"
        ) from None


def _precheck_analysis(analysis: object, body: bytes) -> dict:
    """Record shape, binding coherence, and frozen-byte agreement.

    Shared by single and batch saves so both refuse the same bytes for the
    same reason. Everything needing the loaded repository — source
    registration, live-byte observation, replay classification — stays in
    `_resolve_note`, inside the snapshot guard.
    """
    if not isinstance(analysis, dict):
        raise WriteRefused("analysis must be an object")
    unknown = set(analysis) - ANALYSIS_FIELDS
    if unknown:
        raise WriteRefused(
            "analysis has unknown fields: " + ", ".join(sorted(unknown))
            + f" (accepted: {', '.join(ANALYSIS_FIELDS_ORDERED)}; "
            + f"{'/'.join(ANALYSIS_HANDLER_OWNED)} are set by the handler)")
    if not isinstance(analysis.get("id"), str):
        raise WriteRefused("analysis needs a string id")
    concepts = analysis.get("concepts")
    if concepts is not None:
        if not isinstance(concepts, list) or not concepts:
            raise WriteRefused(
                "analysis concepts must be a non-empty list of concept ids or "
                "declared aliases; omit the field to make no claim")
        if any(not isinstance(entry, str) or not entry.strip() for entry in concepts):
            raise WriteRefused(
                "analysis concepts must be a non-empty list of concept ids or "
                "declared aliases")
        spellings = [entry.strip() for entry in concepts]
        if len({entry.casefold() for entry in spellings}) != len(spellings):
            raise WriteRefused(
                "analysis concepts repeat one spelling; list each concept once")
        analysis["concepts"] = spellings
    if not body:
        raise WriteRefused("analysis body is empty")
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        raise WriteRefused("analysis body is not valid UTF-8") from None
    binding = analysis.get("binding")
    if isinstance(binding, dict):
        # The read surface's own spellings normalize before any check, so a
        # sha256:-prefixed digest compares equal to its bare twin below.
        spelling = normalize_binding_spellings(binding)
        if spelling is not None:
            raise WriteRefused(spelling)
    problem = binding_consistent(binding if isinstance(binding, dict) else {})
    if problem is not None:
        raise WriteRefused(problem)
    missing = [field for field in ("frozen_input_sha256", "frozen_input_bytes")
               if field not in binding]
    if missing:
        # A typed refusal, not a KeyError surfacing as INTERNAL_FAILURE (which
        # operations must then treat as an ambiguous, possibly-committed write).
        raise WriteRefused(
            f"analysis binding lacks {', '.join(missing)}; note-analysis-prepare "
            "derives both from the body bytes (one note is a batch of one)")
    frozen = hashlib.sha256(body).hexdigest()
    if binding["frozen_input_sha256"] != frozen:
        raise WriteRefused("analysis body does not match frozen_input_sha256")
    if binding["frozen_input_bytes"] != len(body):
        raise WriteRefused("analysis body does not match frozen_input_bytes")
    _check_reading_origin_shape(binding)
    return binding


def _check_reading_origin_shape(binding: dict) -> None:
    """Refuse a malformed origin before anything reads the store.

    The semantic checks — does that card version exist, do its stored bytes
    hash to the named digest, was it settled, does the paraphrase survive —
    need the repository and the private store, so they run inside the snapshot
    guard in ``_resolve_note``. This is only the part decidable from the
    request: the object is closed, the handle is canonical, the version is a
    stored-version number and the digest is bare hex (the read's ``sha256:``
    spelling normalizes earlier, so an operator can paste the served value).
    """
    origin = binding.get("reading_origin")
    if origin is None:
        return
    if not isinstance(origin, dict):
        raise WriteRefused(
            "analysis binding reading_origin must be an object "
            "({card, version, record_sha256, material?})")
    unknown = set(origin) - READING_ORIGIN_FIELDS
    if unknown:
        raise WriteRefused(
            "reading_origin has unknown fields: " + ", ".join(sorted(unknown))
            + " (accepted: card, version, record_sha256, material; the binding "
            "already carries the material digest and inspected range)")
    card = origin.get("card")
    if not isinstance(card, str) or not CARD_HANDLE_RE.match(card):
        raise WriteRefused(
            "reading_origin.card must be a stored card handle "
            "(card-<16 hex>-p<start>-<end>), got "
            f"{card!r}")
    version = origin.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise WriteRefused(
            f"reading_origin.version must be a stored version number (1 or "
            f"greater), got {version!r}")
    digest = origin.get("record_sha256")
    if not isinstance(digest, str) or not BARE_DIGEST_RE.match(digest):
        raise WriteRefused(
            "reading_origin.record_sha256 must be the bare 64-character sha256 "
            f"of the card's stored bytes, got {digest!r}")
    material = origin.get("material")
    if material is not None and (not isinstance(material, str) or not material.strip()):
        raise WriteRefused(
            "reading_origin.material must be a materials-relative path when "
            f"present, got {material!r}")


def _collapsed_paragraphs(body: bytes) -> list[str]:
    """The body's paragraphs, whitespace-collapsed, in order.

    A paragraph is separated by a blank line. Collapsing runs of whitespace on
    both sides means a hard-wrapped paragraph compares equal to the same words
    on one line, so the check does not depend on the author's line width.
    """
    text = body.decode("utf-8")
    return [" ".join(block.split()) for block in re.split(r"\n[ \t]*\n", text)]


def _observation_preserved(body: bytes, paraphrase: str) -> bool:
    """Whether the approved paraphrase stands as its own paragraph."""
    wanted = " ".join(paraphrase.split())
    if not wanted:
        return False
    return wanted in _collapsed_paragraphs(body)


def _verify_reading_origin(root: Path, repo, binding: dict, body: bytes) -> None:
    """Verify a promoted analysis's cited reading card, clause by clause.

    Runs only when the save creates a note: a replay of the committed
    transaction never reaches here (the gateway answers it from its receipt),
    and a semantically identical re-save of an existing note is answered by
    `_resolve_note`'s replay branch, so neither depends on the private store
    still existing. A *different* request reusing the note id collides on the
    stored metadata before this point.

    Every refusal names the clause that failed, because the operator's next
    action differs per clause: re-read the source, re-settle the entry, pick
    the exact version, or reference the right material.
    """
    origin = binding.get("reading_origin")
    if origin is None:
        return
    if binding.get("resolution") != "resolved":
        raise WriteRefused(
            "a reading origin needs a resolved binding: it claims that the "
            "card's material still is this source's registered bytes, so a "
            f"{binding.get('resolution')!r} binding cannot carry one")
    card = origin["card"]
    version = origin["version"]
    store = ReadingStore(root)
    try:
        with store.locked(create=False) as exists:
            if not exists:
                raise WriteRefused(
                    "the reading origin cannot be verified: the private "
                    "reading store is not present, so the cited card has no "
                    "record to check")
            stored = store.card_version_stored(
                card, version=version,
                digest=str(binding.get("recorded_source_digest") or ""))
            if stored is None:
                raise WriteRefused(
                    f"reading_origin names card {card!r} version {version}, "
                    "which the private store does not hold")
            record, raw = stored
            written = record.get("written") or {}
            entry, settled = store.entry(str(written.get("entry") or ""))
    except ReadingStoreError as exc:
        raise WriteRefused(
            f"the cited reading card does not resolve: {exc}") from exc

    stored_digest = hashlib.sha256(raw).hexdigest()
    if stored_digest != origin["record_sha256"]:
        raise WriteRefused(
            f"reading_origin.record_sha256 is {origin['record_sha256']}, but "
            f"card {card!r} version {version} stores bytes hashing to "
            f"{stored_digest}; the note would cite a record nobody can read")
    if record.get("card") != card or record.get("version") != version:
        raise WriteRefused(
            "the stored card record does not name the version that was read")
    recorded = record.get("recorded_source_digest")
    if recorded != binding.get("recorded_source_digest"):
        raise WriteRefused(
            f"the card was written against material digest {recorded}, but "
            f"this note binds {binding.get('recorded_source_digest')}; a "
            "promotion cites the bytes the card actually read")
    if record.get("inspected_range") != binding.get("inspected_range"):
        raise WriteRefused(
            f"the card inspected pages {record.get('inspected_range')}, but "
            f"this note binds {binding.get('inspected_range')}")
    card_material = str(record.get("material") or "")
    # Preserve the shared route semantics for ordinary analysis. Promotion
    # additionally pins the card and the binding to the same source member.
    alias = origin.get("material")
    if alias is not None:
        if alias != card_material:
            raise WriteRefused(
                f"reading_origin.material must be the card's own path "
                f"({card_material!r}), not {alias!r}")
        if alias == binding.get("material"):
            raise WriteRefused(
                "reading_origin.material repeats binding.material; omit it "
                "when the card and the note name the same path")
    elif card_material != binding.get("material"):
        raise WriteRefused(
            f"the card was written against {card_material!r} but this note "
            f"binds {binding.get('material')!r}; set reading_origin.material "
            "to the card's path when the two legitimately differ")
    _check_promotion_material(
        root, repo, str(binding.get("source_id") or ""), card_material,
        str(binding.get("material") or ""))
    settlement = (entry or {}).get("settlement") or {}
    if not settled or entry is None or settlement.get("card") != {
        "card": card, "version": version,
    }:
        raise WriteRefused(
            f"card {card!r} version {version} was never settled into a saved "
            "entry; a promotion cites an observation the learner kept, so "
            "settle it with material-card-settle first")
    if settlement.get("outcome") != "saved":
        raise WriteRefused(
            f"card {card!r} version {version} was settled as "
            f"{settlement.get('outcome')!r}, not 'saved'; only a kept card is "
            "promotable")
    if settlement.get("covering_card") is not None:
        raise WriteRefused(
            "that settlement was covered by another card, so it does not "
            "stand as its own observation")
    writer = str(written.get("session") or "")
    settled_by = str(settlement.get("session") or "")
    adopted = [str(item) for item in entry.get("adopted_from") or []]
    if settled_by != writer and writer not in adopted:
        raise WriteRefused(
            f"card {card!r} was settled by session {settled_by!r}, which "
            f"neither wrote it ({writer!r}) nor adopted that session; the "
            "observation is not that session's to promote")
    expected_entry = {
        "entry": written.get("entry"),
        "session": settled_by,
        "state": "settled",
        "recorded_source_digest": recorded,
        "inspected_range": record["inspected_range"],
        "material": card_material,
    }
    mismatches = [field for field, value in expected_entry.items() if entry.get(field) != value]
    if mismatches:
        raise WriteRefused(
            "the settled entry disagrees with the card's writing entry: "
            + ", ".join(mismatches))
    if not _observation_preserved(body, str(record.get("paraphrase") or "")):
        raise WriteRefused(
            "the note body does not preserve the card's observation: the "
            "approved paraphrase must stand as its own paragraph (the card "
            "reads: " + repr(str(record.get("paraphrase") or "")) + ")")


def _canonical_concept(repo, raw: str) -> str:
    """One registry id for an id or declared alias, matched case-insensitively.

    The projection keys ``concept_to_notes`` by canonical id, so storing an
    alias would write a backlink row nothing can join; and an unknown or
    ambiguous spelling is refused rather than guessed, because a tag that
    silently means a different concept is worse than no tag.
    """
    if raw in repo.concepts:
        return raw
    lowered = raw.casefold()
    exact = [cid for cid in repo.concepts if cid.casefold() == lowered]
    if len(exact) == 1:
        return exact[0]
    hits = sorted(
        cid for cid, concept in repo.concepts.items()
        if isinstance(concept, dict)
        and any(str(alias).casefold() == lowered
                for alias in (concept.get("aliases") or []))
    )
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise WriteRefused(
            f"unknown concept: {raw!r} matches no id or declared alias")
    raise WriteRefused(
        f"concept {raw!r} is ambiguous across {len(hits)} concepts "
        f"({', '.join(hits[:3])}); use an id")


def _canonical_concepts(repo, analysis: dict) -> list[str] | None:
    """The canonical tag list this request claims, or None when it claims none.

    ``None`` and ``[]`` are different statements: an omitted field makes no
    claim (a retry must not erase tags), an explicit list is a claim that must
    match what is stored.
    """
    raw = analysis.get("concepts")
    if raw is None:
        return None
    return sorted({_canonical_concept(repo, entry) for entry in raw})


def _resolve_note(root: Path, repo, analysis: dict, binding: dict,
                  body: bytes) -> tuple[str, Path, bytes | None]:
    """Classify one prechecked analysis against the loaded repository.

    Returns (note_id, destination, rendered_bytes); rendered_bytes is None
    when the request replays an identical note. Any collision, unregistered
    source, or unobservable resolved material refuses. Callers commit every
    returned write in one transaction.

    A material:// URI resolves here — this is the first point with the
    loaded repository — before any check that could misdiagnose it. The
    normalized binding replaces the request's, so the envelope, the intent
    hash, and the stored frontmatter all carry the canonical form.
    """
    binding = _normalize_binding_material_uri(repo, binding)
    origins = binding.get("research_origins")
    if origins is not None:
        # Complete every declaration against the private store, whether or
        # not the note owns claims: a binding may reference observations that
        # are not (or not yet) promoted into a claim.
        completed, _ = complete_research_origins(root, origins)
        binding["research_origins"] = completed
    analysis["binding"] = binding
    concepts = _canonical_concepts(repo, analysis)
    if concepts is not None:
        analysis["concepts"] = concepts
    note_id = analysis["id"]
    if binding["resolution"] == "resolved":
        if binding.get("source_id") not in repo.sources:
            raise WriteRefused("resolved source is not registered")
        _verify_resolved_material(root, repo, binding)
    existing = repo.notes.get(note_id)
    path = _analysis_destination(root, note_id, analysis.get("path"))
    if existing:
        if "material_analysis" not in existing.meta:
            raise WriteRefused("this note id is not a source analysis")
        # The loader strips leading body whitespace on read, so replay
        # compares exact on-disk bytes: the body is the file's last N
        # bytes where N is the stored frozen_input_bytes.
        stored = existing.meta["material_analysis"].get("frozen_input_bytes")
        try:
            stored_body = existing.path.read_bytes()[-stored:] \
                if isinstance(stored, int) else None
        except OSError:
            stored_body = None
        if concepts is not None and (
                (existing.meta.get("concepts") or []) != concepts):
            raise WriteRefused(
                "concept tags differ from the stored note; retag it through "
                "note.revise, not by replaying the analysis")
        same = (
            existing.meta.get("title") == analysis.get("title")
            and existing.meta.get("material_analysis") == binding
            and existing.meta.get("claims") == analysis.get("claims")
            and stored_body == body
            and existing.path == path
        )
        if not same:
            raise WriteRefused(
                "note id collides with a different analysis; refusing")
        return note_id, path, None
    if not isinstance(analysis.get("title"), str) or not analysis["title"].strip():
        raise WriteRefused("new analyses require a title")
    _verify_reading_origin(root, repo, binding, body)
    meta = {"id": note_id, "type": "note", "role": "reference",
            "title": analysis["title"], "created": observations.today().isoformat(),
            "state": "rough", "authorship": "operator-drafted",
            "semantic_review": "unreviewed",
            "material_analysis": copy.deepcopy(binding)}
    workspaces = origin_workspaces(root, binding)
    if workspaces:
        meta["contexts"] = workspaces
    if concepts:
        meta["concepts"] = list(concepts)
    if analysis.get("claims") is not None:
        meta["claims"] = copy.deepcopy(analysis["claims"])
    # Validate id before it can be used as a filename.
    _analysis_schema(root, "note", meta)
    # R2: claims and research origins are admitted by the one checker every
    # note writer shares; it re-verifies pinned evidence on live bytes.
    admit_analysis_claims(root, repo, meta, body.decode("utf-8"))
    if path.exists():
        raise WriteRefused("analysis destination already exists")
    return note_id, path, _analysis_render_exact_note(meta, body)


DRAFTS_FIELDS = frozenset({"notes"})
DRAFT_ITEM_FIELDS = frozenset({"id", "title", "path", "binding", "concepts", "body",
                               "claims"})
DRAFT_FROZEN_REFUSED = ("frozen_input_sha256", "frozen_input_bytes")


def _read_drafts_file(value: object) -> dict:
    """Read the UTF-8 JSON drafts file, or stdin JSON when given `-`.

    JSON is the only accepted format: bodies are JSON strings, so what the
    author writes is codepoint-exactly what prep stages — no folding style
    can silently mangle whitespace the way a YAML block choice could.
    """
    if value == "-":
        return _read_structured_file("-", label="batch drafts")
    if not isinstance(value, str) or not value:
        raise WriteRefused("drafts must be a UTF-8 JSON file (.json)")
    if Path(value).suffix.lower() != ".json":
        raise WriteRefused("drafts must be a UTF-8 JSON file (.json)")
    return _read_structured_file(value, label="batch drafts")


def _read_draft_items(drafts: object) -> list[tuple[dict, dict, bytes, object]]:
    """Validate drafts and derive every hash. No repository state needed.

    Returns (analysis, binding, body_bytes, claim_drafts) per item, in draft
    order. Claim drafts need the repository and live materials, so prepare
    resolves them later and re-derives the hashes over the rendered body.
    Drafts carry no derived hashes: a precomputed frozen value refuses
    rather than being silently recomputed, since a stale one signals
    confusion about which bytes were approved.
    """
    if not isinstance(drafts, dict):
        raise WriteRefused("drafts must be an object")
    unknown = set(drafts) - DRAFTS_FIELDS
    if unknown:
        raise WriteRefused("drafts has unknown fields: "
                           + ", ".join(sorted(str(key) for key in unknown)))
    notes = drafts.get("notes")
    if not isinstance(notes, list) or len(notes) < BATCH_MIN_NOTES:
        raise WriteRefused("drafts must carry a non-empty notes list")
    if len(notes) > BATCH_MAX_NOTES:
        raise WriteRefused(f"drafts carry {len(notes)} notes; "
                           f"at most {BATCH_MAX_NOTES} per batch")
    prepared: list[tuple[dict, dict, bytes, object]] = []
    seen: set[str] = set()
    for index, item in enumerate(notes):
        if not isinstance(item, dict):
            raise WriteRefused(f"draft {index} must be an object")
        unknown = set(item) - DRAFT_ITEM_FIELDS
        if unknown:
            raise WriteRefused(f"draft {index} has unknown fields: "
                               + ", ".join(sorted(str(key) for key in unknown)))
        for field in ("id", "title", "path"):
            if not isinstance(item.get(field), str) or not item[field]:
                raise WriteRefused(f"draft {index} needs a non-empty {field}")
        binding = item.get("binding")
        if not isinstance(binding, dict):
            raise WriteRefused(f"draft {index} needs a binding object")
        for derived in DRAFT_FROZEN_REFUSED:
            if derived in binding:
                raise WriteRefused(
                    f"draft {index} must not precompute {derived}; "
                    f"prep derives it from the body")
        body = item.get("body")
        if not isinstance(body, str) or not body:
            raise WriteRefused(f"draft {index} needs a non-empty body string")
        body_bytes = body.encode("utf-8")
        completed = dict(binding)
        completed["frozen_input_sha256"] = hashlib.sha256(body_bytes).hexdigest()
        completed["frozen_input_bytes"] = len(body_bytes)
        analysis = {"id": item["id"], "title": item["title"],
                    "path": item["path"], "binding": completed}
        if "concepts" in item:
            analysis["concepts"] = item["concepts"]
        try:
            checked = _precheck_analysis(analysis, body_bytes)
        except WriteRefused as exc:
            raise WriteRefused(f"draft {index}: {exc}") from exc
        if item["id"] in seen:
            raise WriteRefused(
                f"drafts carry note id {item['id']} twice; refusing")
        seen.add(item["id"])
        prepared.append((analysis, checked, body_bytes, item.get("claims")))
    return prepared


def _with_claims(root: Path, repo, analysis: dict, binding: dict, body_bytes: bytes,
                 claim_drafts: object) -> tuple[dict, bytes]:
    """Resolve claim drafts, render them into the body and re-derive the hashes.

    The statement is rendered once from the structured claim, so the frozen
    body and the frontmatter cannot hold two versions of it (R2, AD-08).
    """
    claims = resolve_claim_drafts(root, repo, binding, claim_drafts)
    body = append_claims_section(body_bytes.decode("utf-8"), claims).encode("utf-8")
    binding["frozen_input_sha256"] = hashlib.sha256(body).hexdigest()
    binding["frozen_input_bytes"] = len(body)
    analysis["binding"] = binding
    analysis["claims"] = claims
    return _precheck_analysis(analysis, body), body


def _resolve_out_dir(root: Path, value: object) -> Path:
    """Validate the staging dir without changing a byte (2A+2D R1).

    Returns the guarded staging dir itself, never a tuple: the 2A census
    proves each staging write from this guarded value, and a tuple element
    is unanchored to it. Prep writes no canonical data, so staging lives
    out-of-tree by contract, like every other draft. A non-empty directory
    without a valid mark is refused, so prep never deletes files it did
    not stage (2D, CL-16). The previous ``envelope.json`` is validated too:
    a symlink or a non-file is refused before anything is restaged, and the
    envelope destination passes the generic guard. Every check here is
    read-only; mutation happens only in :func:`_restage_out_dir`, after all
    drafts validate.
    """
    if not isinstance(value, str) or not value or value == "-":
        raise WriteRefused(
            "--out must be a staging directory outside the repository")
    # Prep refuses every in-repository directory, generated/ and .venv/
    # included, so it says so before the generic guard's broader wording.
    lexical = Path(value).expanduser()
    if not lexical.is_absolute():
        lexical = Path.cwd() / lexical
    try:
        inside = lexical.resolve().is_relative_to(root.resolve())
    except OSError:
        inside = False
    if inside:
        raise WriteRefused("staging dir must stay outside the repository")
    try:
        resolved = guard_tool_output_path(value, repo_root=root, allow_existing_dir=True)
    except WriteScopeError as exc:
        raise WriteRefused(f"cannot use staging dir {value}: {exc}") from exc
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        pass
    else:
        raise WriteRefused("staging dir must stay outside the repository")
    bodies = resolved / "bodies"
    envelope_path = resolved / "envelope.json"
    if resolved.is_dir() and any(resolved.iterdir()):
        if not _stage_marked(resolved):
            raise WriteRefused(
                f"staging dir {resolved} holds files that note-analysis-prepare "
                "did not stage; use a new or empty directory, or the directory "
                "an earlier prep created")
        if bodies.is_symlink() or (bodies.exists() and not bodies.is_dir()):
            raise WriteRefused(
                f"staging bodies path is not a directory: {bodies}")
        if envelope_path.is_symlink():
            raise WriteRefused(
                f"staging envelope is a symlink and is left untouched: {envelope_path}")
        if envelope_path.exists() and not envelope_path.is_file():
            raise WriteRefused(
                f"staging envelope is not a regular file: {envelope_path}")
    try:
        guard_tool_output_path(envelope_path, repo_root=root)
    except WriteScopeError as exc:
        raise WriteRefused(
            f"cannot stage envelope into {resolved}: {exc}") from exc
    return resolved


def _restage_out_dir(resolved: Path) -> None:
    """Claim the validated staging dir (2A+2D R1).

    Runs only after every draft resolved: a marked re-preparation removes
    the previous owned bodies so fewer notes leave no stale files behind,
    while a new or empty dir gets ``bodies/`` and the stage mark. The mark
    is read again here, at the moment of mutation, so ``rmtree`` only ever
    runs on a dir that still carries prep's exact mark; a dir that lost it
    since validation takes the claim branch, which refuses an existing
    ``bodies/`` instead of deleting it.
    """
    bodies = resolved / "bodies"
    try:
        if _stage_marked(resolved):
            if bodies.exists():
                shutil.rmtree(bodies)
            bodies.mkdir()
        else:
            bodies.mkdir(parents=True)
            _mark_stage(resolved)
    except OSError as exc:
        raise WriteRefused(f"cannot stage into {resolved}: {exc}") from exc


#: Ownership mark of a prep-created staging dir (2D, CL-16).
_STAGE_MARKER = ".learningos-note-analysis-stage.json"
_STAGE_MARK = {"owner": "note.analysis.prepare", "schema": 1}


def _mark_stage(out: Path) -> None:
    """Claim a staging dir that was just found new or empty."""
    atomic_write_text_exclusive(
        out / _STAGE_MARKER, json.dumps(_STAGE_MARK, sort_keys=True) + "\n",
        durable=False)


def _stage_marked(out: Path) -> bool:
    """True only for a regular, unlinked mark with the exact owner record."""
    try:
        fd = os.open(out / _STAGE_MARKER, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return False
        raw = handle.read(4096)
    try:
        return json.loads(raw.decode("utf-8")) == _STAGE_MARK
    except (UnicodeDecodeError, ValueError):
        return False


@register("note.analysis.prepare", kind="tool", effects=OperationEffects.DERIVED_WRITE)
def note_analysis_prepare(ctx: OpContext, req: dict) -> Result:
    """Drafts in, reviewable staging plus the exact envelope out.

    Read-only against the repository: no operator lock, no canonical
    writes, no publication. Every check runs before a single staged byte,
    so a refused prep stages no body files and no envelope.
    Review the staged files, then submit the envelope unchanged through
    ``note.analysis.save_batch``; the content hashes and intent binding
    refuse anything altered after review.
    """
    root = ctx.root
    prepared = _read_draft_items(_read_drafts_file(req["drafts"]))
    # R1: validate the staging dir first; nothing is restaged until every
    # draft below resolves, so a refused re-preparation keeps the previous
    # staged bodies and envelope byte-identical.
    out = _resolve_out_dir(root, req["out"])
    repo = ctx.repo()
    snapshot = ctx.snapshot_id()
    staged: list[tuple[str, str, bytes, dict, bool]] = []
    for index, (analysis, binding, body_bytes, claim_drafts) in enumerate(prepared):
        try:
            if claim_drafts is not None:
                binding, body_bytes = _with_claims(
                    root, repo, analysis, binding, body_bytes, claim_drafts)
            note_id, path, content = _resolve_note(
                root, repo, analysis, binding, body_bytes)
        except WriteRefused as exc:
            raise WriteRefused(
                f"draft {index} ({analysis['id']}): {exc}") from exc
        staged.append((note_id, path.relative_to(root).as_posix(),
                       body_bytes, analysis, content is not None))
    # Build the whole proposal in memory before touching the staging dir.
    bodies: list[tuple[Path, bytes]] = []
    bundle_notes = []
    report = []
    for note_id, relpath, body_bytes, analysis, predicted_new in staged:
        body_file = out / "bodies" / f"{path_segment(note_id)}.bin"
        bodies.append((body_file, body_bytes))
        digest = hashlib.sha256(body_bytes).hexdigest()
        bundle_notes.append({
            "analysis": analysis,
            "body_file": str(body_file),
            "body_file_sha256": f"sha256:{digest}",
        })
        report.append({
            "note_id": note_id,
            "note_path": relpath,
            "predicted_new": predicted_new,
            "frozen_input_sha256": digest,
            "body_file": str(body_file),
        })
    revisions = {note_id: artifact_revision(root, note_id)
                 for note_id, _, _, _, _ in staged}
    envelope = prepare_review_envelope(
        "note.analysis.save_batch", {"bundle": {"notes": bundle_notes}},
        snapshot, revisions)
    envelope_text = json.dumps(envelope, indent=2, ensure_ascii=False) + "\n"
    # All drafts resolved: restage now, then publish. The envelope goes
    # through the bounded atomic helper, which refuses a symlinked leaf
    # and replaces the file without following it (2A+2D R1).
    _restage_out_dir(out)
    envelope_path = out / "envelope.json"
    try:
        for staged_file, staged_bytes in bodies:
            staged_file.write_bytes(staged_bytes)
        atomic_write_text_exclusive(
            envelope_path, envelope_text, boundary=out, durable=False)
    except OSError as exc:
        raise WriteRefused(f"cannot write staging dir {out}: {exc}") from exc
    submit = (f".venv/bin/python tools/los.py capability note.analysis.save_batch "
              f"--payload-file {envelope_path}")
    return Result(
        {"ok": True, "out_dir": str(out),
         "envelope": str(envelope_path),
         "expected_snapshot": snapshot,
         "expected_revisions": revisions,
         "notes": report, "submit": submit},

    )
