"""Source intake and revision, and collection entries."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from learning_os.app.claim_admission import lineage_artifacts
from learning_os.app.context import OpContext
from learning_os.app.gateway import prepare_review_envelope
from learning_os.app.gateway import read_content_bound_file as _read_content_bound_file
from learning_os.app.handlers._shared import (
    ChangePlan as _SourceChangePlan,
)
from learning_os.app.handlers._shared import apply_diff_revisions as _source_apply_revisions
from learning_os.app.handlers._shared import canonical_diff_sha256 as _diff_sha256
from learning_os.app.handlers._shared import diff_check_result as _diff_check_result
from learning_os.app.handlers._shared import input_record as _input_record
from learning_os.app.handlers._shared import reject_symlinks as _reject_symlinks
from learning_os.app.handlers._shared import render_creation_check as _render_creation_check
from learning_os.app.handlers._shared import require_gateway_v2 as _require_gateway_v2
from learning_os.app.proposal import ResponsePayload, Result, TransactionProposal
from learning_os.app.registry import OperationEffects, register
from learning_os.derive.material_synthesis import COMPARED_BASIS_FIELDS as _COMPARED_BASIS_FIELDS
from learning_os.derive.material_synthesis import (
    MaterialSynthesisError,
    current_unit_material_basis,
    publication_lineage_record,
    validate_unit_material_synthesis,
)
from learning_os.derive.semantics.lineage import LEDGER_RELATIVE, dump_ledger, load_ledger
from learning_os.domain.failures import WriteRefused
from learning_os.domain.suggest import with_suggestions
from learning_os.domain.validation import CANONICAL_TREES, SUFFIX_RE
from learning_os.store.codec import dump_yaml as _dump_yaml
from learning_os.store.contracts.gateway import current_gateway_request
from learning_os.store.contracts.json_schema import ContractValidationError, validate_contract
from learning_os.store.fs import iter_non_symlink_files
from learning_os.store.layout import PathBoundaryError, resolve_symlinks_inside
from learning_os.store.materials.resolution import (
    canonical_material_uri,
    materials_mount,
    parse_material_uri,
    sha256_file,
)
from learning_os.store.revisions import artifact_revision
from learning_os.store.transactions import parse_expected_revisions

SOURCE_ID = re.compile(r"^source-[a-z0-9]+(?:-[a-z0-9]+)*$")
COLLECTION_STEM = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
COLLECTION_REVISE_FIELDS = frozenset({"collection", "source", "why"})
TOPIC_REVISE_FIELDS = frozenset({"id", "add", "remove"})


class _SourceRevisionPlan(_SourceChangePlan):
    dossier_publications: list[tuple[str, dict[str, object], str]]


def _source_change_check(plan: _SourceChangePlan) -> Result:
    return _diff_check_result(plan)


def _splice_why(raw: str, stem: str, position: int, sid: str,
                old: str, why: str) -> str:
    """Replace only the targeted entry's `why` scalar in the original text.

    A full YAML round-trip rewrites layout everywhere (81 to 91 lines on the
    math bookshelf); the revision owns one scalar, so only its source span is
    replaced. Indentation, the `why:` key, quoting elsewhere, sibling entries,
    header comments and blank lines survive byte-identical. Anything the
    splice cannot prove safe — flow style, anchors, duplicate keys, a raw
    text that no longer carries the loaded line — is refused, never guessed.
    """
    try:
        root = yaml.compose(raw)
    except yaml.YAMLError as exc:
        raise WriteRefused(f"collection '{stem}' does not parse: {exc}") from exc
    if not isinstance(root, yaml.MappingNode):
        raise WriteRefused(f"collection '{stem}' is not a mapping")
    entries_node = None
    for key, value in root.value:
        if isinstance(key, yaml.ScalarNode) and key.value == "entries":
            entries_node = value
    if not isinstance(entries_node, yaml.SequenceNode):
        raise WriteRefused(f"collection '{stem}' has no entries list")
    if position >= len(entries_node.value):
        raise WriteRefused(
            f"collection '{stem}' changed under the revision — re-run --check")
    entry_node = entries_node.value[position]
    if not isinstance(entry_node, yaml.MappingNode):
        raise WriteRefused(
            f"collection '{stem}' entry {position} is not a mapping")
    fields = [(k.value, v) for k, v in entry_node.value
              if isinstance(k, yaml.ScalarNode)]
    if sum(1 for name, _ in fields if name == "why") != 1:
        raise WriteRefused(
            f"collection '{stem}' entry {position} has no single 'why' scalar")
    sources = [v.value for name, v in fields
               if name == "source" and isinstance(v, yaml.ScalarNode)]
    if sources != [sid]:
        raise WriteRefused(
            f"collection '{stem}' changed under the revision — re-run --check")
    value = next(v for name, v in fields if name == "why")
    if not isinstance(value, yaml.ScalarNode) or value.value != old:
        raise WriteRefused(
            f"collection '{stem}' no longer carries the checked line — "
            "re-run --check")
    lines = raw.splitlines(keepends=True)
    start, end = value.start_mark, value.end_mark
    span_start = start.line
    span_end = end.line if end.column > 0 else end.line - 1
    # The prefix (indent, dash, `why:` key, spacing) is preserved verbatim;
    # flow style cannot reach here with a clean suffix (a closing `}`/`]`
    # always trails the scalar) and is refused below.
    prefix = lines[span_start][:start.column]
    comment = ""
    if value.style in (">", "|"):
        rest = lines[span_start][start.column:]
        match = re.match(r"^[|>][+-]?[0-9]?[ \t]*(#[^\n]*)?\n?$", rest)
        if match is None:
            raise WriteRefused(
                f"collection '{stem}' entry {position} carries an exotic "
                "block header — refusing the splice")
        comment = match.group(1) or ""
    else:
        rest = lines[span_end][end.column:]
        match = re.match(r"^[ \t]*(#[^\n]*)?\n?$", rest)
        if match is None:
            raise WriteRefused(
                f"collection '{stem}' entry {position} carries trailing "
                "content after its 'why' — refusing the splice")
        comment = match.group(1) or ""
    dumped = yaml.safe_dump({"why": why}, width=4096, allow_unicode=True,
                            sort_keys=False)
    if not dumped.startswith("why: "):
        raise WriteRefused("could not serialize the replacement line")
    scalar_lines = dumped[len("why: "):].rstrip("\n").split("\n")
    replacement = [prefix + scalar_lines[0] + "\n"]
    replacement.extend(line + "\n" for line in scalar_lines[1:])
    if comment:
        replacement[-1] = replacement[-1][:-1] + "  " + comment + "\n"
    if span_end == len(lines) - 1 and not lines[span_end].endswith("\n"):
        replacement[-1] = replacement[-1][:-1]
    return "".join(lines[:span_start] + replacement + lines[span_end + 1:])


def _plan_collection_entry_revise(root: Path, repo, item: Any) -> _SourceChangePlan:
    """Validate one collection-entry revision; return diff, writes, guards.

    Moved from ``commands.collection_entry._plan_revise`` for its
    conversion (SPEC §12): the repository now arrives as a parameter
    (``ctx.repo()`` at the call sites) instead of a fresh ``load_repo``.
    """
    if not isinstance(item, dict):
        raise WriteRefused("collection revise payload must be an object")
    for field in sorted(set(item) - COLLECTION_REVISE_FIELDS):
        raise WriteRefused(
            f"field '{field}' is outside the revise allowlist "
            "(only one entry's 'why' is revised here; source, group, order "
            "and every other entry are never written through revision)"
        )
    if "collection" not in item or "source" not in item or "why" not in item:
        raise WriteRefused("a revision needs 'collection', 'source' and 'why'")
    stem, sid, why = item.get("collection"), item.get("source"), item.get("why")
    if not isinstance(stem, str) or not COLLECTION_STEM.match(stem):
        raise WriteRefused("'collection' must be a kebab-case filename stem")
    if not isinstance(sid, str) or not SOURCE_ID.match(sid):
        raise WriteRefused("'source' must match source-<slug>")
    if not isinstance(why, str) or not why.strip() or "\n" in why or "\r" in why:
        raise WriteRefused("'why' must be a nonempty one-line string")
    doc = (repo.collections or {}).get(stem)
    if doc is None:
        raise WriteRefused(with_suggestions(
            f"unknown collection: {stem}", stem, repo.collections or {}))
    origin = (repo.collection_origins or {}).get(stem)
    if origin is None:
        raise WriteRefused(f"collection '{stem}' has no file origin")
    entries = doc.get("entries") or []
    hits = [position for position, entry in enumerate(entries)
            if isinstance(entry, dict) and entry.get("source") == sid]
    if not hits:
        known_sources = [str(entry.get("source")) for entry in entries
                         if isinstance(entry, dict) and entry.get("source")]
        raise WriteRefused(with_suggestions(
            f"collection '{stem}' has no entry for source {sid}",
            sid, known_sources))
    if len(hits) > 1:
        raise WriteRefused(
            f"collection '{stem}' matches {len(hits)} entries for {sid} — "
            "deduplicate the collection before revising one line"
        )
    (position,) = hits
    old = entries[position].get("why")
    if old == why:
        raise WriteRefused(
            f"collection '{stem}' entry for {sid} already carries that line: no change"
        )
    if not isinstance(old, str):
        raise WriteRefused(
            f"collection '{stem}' entry for {sid} carries a non-string 'why' — "
            "repair the collection before revising one line"
        )
    try:
        # Universal newlines: a CRLF shelf normalizes to LF here, like
        # every governed write in the system — content and layout survive,
        # endings follow the writer.
        raw = origin.read_text(encoding="utf-8")
    except OSError as exc:
        raise WriteRefused(f"cannot re-read {origin}: {exc}") from exc
    spliced = _splice_why(raw, stem, position, sid, old, why)
    try:
        before_text = yaml.safe_load(raw)
        parsed = yaml.safe_load(spliced)
    except yaml.YAMLError as exc:
        raise WriteRefused(f"collection '{stem}' splice failed to parse: {exc}") from exc
    # Differential proof, same parser both sides: the splice replaced exactly
    # the targeted scalar and nothing else. (Comparing against the loaded doc
    # instead would false-refuse on loader normalization such as dates.)
    expected = copy.deepcopy(before_text)
    expected["entries"][position]["why"] = why
    if parsed != expected:
        raise WriteRefused(
            f"collection '{stem}' splice verification failed — refusing the write")
    try:
        validate_contract(root, "collections.schema.json", parsed)
    except ValueError as exc:
        raise WriteRefused(f"{stem}: {exc}") from exc
    artifact = f"collection:{stem}"
    diff = [{"collection": stem, "source": sid,
             "group": entries[position].get("group"),
             "before": old, "after": why}]
    return {
        "diff": diff,
        "diff_sha256": _diff_sha256(diff),
        "writes": {origin: spliced},
        "artifact_ids": [artifact],
        "expected_revisions": {artifact: artifact_revision(root, artifact)},
    }


@register("collection.entry.revise", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def collection_entry_revise(ctx: OpContext, req: dict) -> Result:
    """Revise one collection entry's `why`, atomically."""
    root = ctx.root
    repo = ctx.repo()
    try:
        data = _input_record(req, "collection revise record")
        plan = _plan_collection_entry_revise(root, repo, data)
    except WriteRefused as exc:
        message = str(exc)
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.bad-record",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        ) from exc
    if req.get("check") is True:
        return _source_change_check(plan)
    if not req.get("approve"):
        message = "collection entry revision requires explicit approval"
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.needs-approval",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        )
    _require_gateway_v2()
    try:
        plan = _plan_collection_entry_revise(root, repo, data)
    except WriteRefused as exc:
        message = str(exc)
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.bad-record",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        ) from exc
    expected_revisions = _source_apply_revisions(
        ctx, req, plan,
        mismatch_message="revision diff changed since check; re-run --check",
    )

    return Result(
        {"ok": True},
        proposal=TransactionProposal(
            capability="collection.entry.revise",
            writes=plan["writes"],
            artifact_ids=tuple(plan["artifact_ids"]),
            expected_revisions=expected_revisions,
        ),
    )


@register("collection.create", kind="command",
           render_check=_render_creation_check, effects=OperationEffects.CANONICAL_WRITE)
def collection_create(ctx: OpContext, req: dict) -> Result:
    """Create one source collection as one transaction.

    A collection's identity is its kebab-case filename (ARCHITECTURE §3.3),
    so the reviewed file's own name is the identity: the collection is
    created at `sources/collections/<stem>.yaml` and nowhere else.

    An existing destination is refused. An absent artifact revision resolves
    to `0`, so a revision of `0` cannot prove the identity is free; the
    filesystem check is the one that can, and it runs under the operator
    lock.
    """
    root = ctx.root
    try:
        source, content = _read_content_bound_file(
            req.get("file"),
            req.get("file_sha256"),
            label="collection file",
        )
    except WriteRefused as exc:
        exc.site = f"{ctx.operation}.bad-file"
        exc.gateway_message = f"los: {exc}"
        exc.exit_code = 2
        raise
    stem = source.stem
    if not COLLECTION_STEM.match(stem):
        raise WriteRefused(
            f"a collection's identity is its kebab-case filename stem; "
            f"{source.name!r} is not one",
            site=f"{ctx.operation}.bad-stem",
            prefixed=True,
            exit_code=2,
        )
    try:
        record = yaml.safe_load(content.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise WriteRefused(
            f"invalid collection YAML: {exc}",
            site=f"{ctx.operation}.bad-yaml",
            prefixed=True,
            exit_code=2,
        ) from exc
    if not isinstance(record, dict):
        raise WriteRefused(
            "a collection record must be a mapping",
            site=f"{ctx.operation}.bad-record",
            prefixed=True,
            exit_code=2,
        )
    try:
        validate_contract(root, "collections.schema.json", record)
    except ContractValidationError as exc:
        raise WriteRefused(
            f"{stem}: {exc}",
            site=f"{ctx.operation}.bad-record",
            prefixed=True,
            exit_code=2,
        ) from exc
    target = root / "sources" / "collections" / f"{stem}.yaml"
    if target.exists():
        raise WriteRefused(
            f"collection '{stem}' already exists at "
            f"{target.relative_to(root)}; creation never overwrites",
            site=f"{ctx.operation}.already-exists",
            prefixed=True,
            exit_code=2,
        )
    writes = {target: _dump_yaml(record)}
    file_sha = "sha256:" + hashlib.sha256(content).hexdigest()
    artifact = f"collection:{stem}"

    if req.get("check"):
        expected_revisions = {artifact: artifact_revision(root, artifact)}
        prepared = {
            "ok": True,
            "check": True,
            "mode": "check",
            "capability": "collection.create",
            "collection": stem,
            "files_checked": 1,
            "reviewed_file_sha256": file_sha,
            "changes": "present",
            "gateway_envelope": prepare_review_envelope(
                "collection.create",
                {"file": str(source), "file_sha256": file_sha},
                ctx.snapshot_id(),
                expected_revisions,
            ),
        }
        # The proposal is returned so the pipeline runs the shadow
        # validation of this exact write: a collection the apply would
        # refuse is refused by the check too.
        return Result(
            prepared,
            proposal=TransactionProposal(
                capability="collection.create",
                writes=writes,
                artifact_ids=[artifact],
                expected_revisions=expected_revisions,
            ),
        )

    try:
        expected_revisions = parse_expected_revisions(req.get("expected_revision"))
    except ValueError as exc:
        raise WriteRefused(
            str(exc),
            site=f"{ctx.operation}.bad-expected-revision",
            prefixed=True,
            exit_code=2,
        ) from exc

    return Result(
        ResponsePayload({"ok": True}, {
            "ok": True, "mode": "apply", "collection": stem, "files_written": 1,
        }),
        proposal=TransactionProposal(
            capability="collection.create",
            writes=writes,
            artifact_ids=[artifact],
            expected_revisions=expected_revisions,
        ),
    )


SOURCE_TYPES = frozenset({
    "book", "paper", "lecture", "course", "video", "website",
    "documentation", "software", "conversation", "other",
})
MAX_BATCH = 20


CREATE_FIELDS = frozenset({
    "action", "id", "partition", "title", "type", "authors", "organization",
    "year", "url", "identifiers", "discovery", "thematic_group_ids",
})
CORRECT_FIELDS = frozenset({
    "action", "id", "title", "organization", "year", "url", "identifiers",
    "remove_url", "remove_identifiers", "discovery", "thematic_group_ids",
})

PARTITION_FOR_GROUP = {
    "thematic-group-mathematics": "mathematics.yaml",
    "thematic-group-optimization": "optimization.yaml",
    "thematic-group-machine-learning": "machine-learning.yaml",
    "thematic-group-ml-systems": "ml-systems.yaml",
    "thematic-group-data-systems": "data-systems.yaml",
    "thematic-group-algorithms": "algorithms.yaml",
    "thematic-group-software": "software.yaml",
    "thematic-group-method-admin": "method-admin.yaml",
}
SUBJECT_PARTITIONS = frozenset(PARTITION_FOR_GROUP.values())


def _normalize_link(url: str) -> str:
    """A stable comparison form for taught-object identity, not a judgment.

    Scheme and host casefold, the fragment drops, one trailing slash drops.
    Anything that is not an http(s) URL compares as its own stripped text.
    """
    text = url.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return text
    path = parts.path.rstrip("/") or ""
    query = f"?{parts.query}" if parts.query else ""
    return f"{parts.scheme.lower()}://{parts.hostname.lower()}{path}{query}"

def _registry_link_index(repo) -> dict[str, tuple[str, str]]:
    """Every held address in normalized form -> (source id, where)."""
    index: dict[str, tuple[str, str]] = {}
    for sid in sorted(repo.sources):
        record = repo.sources[sid]
        url = record.get("url")
        if isinstance(url, str) and url.strip():
            index.setdefault(_normalize_link(url), (sid, "url"))
        identifiers = record.get("identifiers") or {}
        if isinstance(identifiers, dict):
            for label in sorted(identifiers):
                address = identifiers[label]
                if isinstance(address, str) and address.strip():
                    index.setdefault(
                        _normalize_link(address), (sid, f"identifiers.{label}"))
    return index

def _cited_elsewhere(root: Path, url: str, exclude: set[Path]) -> str | None:
    """First canonical file citing the exact URL, outside the files rewritten.

    Mirrors the validator's canonical-text walk (Markdown/YAML only, Garden
    and quarantine excluded): a route locator, stage resource or note that
    cites the address keeps it alive, and intake refuses to remove it.
    """
    for tree in CANONICAL_TREES:
        base = root / tree
        if not base.is_dir():
            continue
        for path in iter_non_symlink_files(base):
            if path.suffix.lower() not in (".md", ".yaml", ".yml"):
                continue
            try:
                relative = path.resolve().relative_to(root.resolve())
            except (OSError, ValueError):
                continue
            if relative.parts[:2] == ("knowledge", "garden") \
                    or "quarantine" in relative.parts:
                continue
            if path.resolve() in exclude:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if url in text:
                return relative.as_posix()
    return None

def _refuse_outside_allowlist(item: dict, allowed: frozenset[str], sid: str) -> None:
    for field in sorted(set(item) - allowed):
        if field in CREATE_FIELDS:
            raise WriteRefused(f"{sid}: field '{field}' is create-only")
        raise WriteRefused(
            f"{sid}: field '{field}' is outside the intake allowlist "
            "(evaluations, topics, material, routes, selections, notes, "
            "feedback and observations are never written through intake)"
        )

def _require_text(item: dict, field: str, sid: str) -> str:
    value = item.get(field)
    if not isinstance(value, str) or not value.strip():
        raise WriteRefused(f"{sid}: '{field}' must be a non-empty string")
    return value

def _plan_one(root: Path, repo, item: Any, index: int,
              planned: dict[str, tuple[str, str]], prospective: set[str],
              *, link_index=None) -> tuple[dict, dict, Path]:
    """Validate one intake row; return (record, diff-row, destination).

    ``prospective`` is every source id the registry will hold once this
    batch applies (existing ids plus every create id in the batch): a
    numeric collision suffix is refused unless its base is in that set,
    so a batch introducing both sides still validates as a whole.
    """
    tag = f"records[{index}]"
    if not isinstance(item, dict):
        raise WriteRefused(f"{tag} must be an object")
    action = item.get("action")
    if action not in ("create", "correct"):
        raise WriteRefused(f"{tag}: 'action' must be 'create' or 'correct'")
    sid = item.get("id")
    if not isinstance(sid, str) or not SOURCE_ID.match(sid):
        raise WriteRefused(
            f"{tag}: 'id' must match source-<slug> "
            "(prospective candidate-source-* ids are never registered as active)"
        )
    known = repo.sources.get(sid)
    if action == "create":
        if known is not None:
            raise WriteRefused(f"{sid}: already registered (existing)")
        base = SUFFIX_RE.match(sid)
        if base is not None and base.group("base") not in prospective:
            raise WriteRefused(
                f"{sid}: numeric suffix needs its base '{base.group('base')}' "
                "in the registry (suffixes are collision-only)"
            )
        _refuse_outside_allowlist(item, CREATE_FIELDS, sid)
        title = _require_text(item, "title", sid)
        kind = item.get("type")
        if kind not in SOURCE_TYPES:
            raise WriteRefused(f"{sid}: 'type' must be one of {sorted(SOURCE_TYPES)}")
        discovery = item.get("discovery")
        if not isinstance(discovery, dict):
            raise WriteRefused(f"{sid}: create needs 'discovery' provenance")
        partition = item.get("partition")
        groups = item.get("thematic_group_ids", [])
        if not isinstance(groups, list) or any(not isinstance(g, str) for g in groups):
            raise WriteRefused(f"{sid}: 'thematic_group_ids' must be a list of ids")
        for gid in groups:
            if gid not in repo.thematic_groups:
                raise WriteRefused(f"{sid}: thematic group '{gid}' is not registered")
            if gid not in PARTITION_FOR_GROUP:
                raise WriteRefused(
                    f"{sid}: thematic group '{gid}' has no partition mapping; "
                    "no partition can be assigned without an authoritative rule"
                )
        if groups:
            allowed = sorted({PARTITION_FOR_GROUP[g] for g in groups})
            if partition not in allowed:
                raise WriteRefused(
                    f"{sid}: partition '{partition}' does not match its groups "
                    f"(expected one of {allowed})"
                )
        elif partition not in SUBJECT_PARTITIONS and partition != "sources.yaml":
            raise WriteRefused(
                f"{sid}: unclassified partition '{partition}' must be "
                "'sources.yaml' or a subject partition "
                f"({', '.join(sorted(SUBJECT_PARTITIONS))})"
            )
        if not isinstance(partition, str):
            raise WriteRefused(f"{sid}: create needs a 'partition' file")
        record: dict[str, Any] = {"id": sid, "title": title, "type": kind}
        for field in ("authors", "organization", "year", "url", "identifiers",
                      "discovery", "thematic_group_ids"):
            if item.get(field) is not None:
                record[field] = item[field]
        destination = (root / "sources" / "sources.yaml"
                       if partition == "sources.yaml"
                       else root / "sources" / "registry" / partition)
        before: dict[str, Any] = {}
    else:
        if known is None:
            raise WriteRefused(f"{sid}: correcting an unknown id")
        _refuse_outside_allowlist(item, CORRECT_FIELDS, sid)
        record = dict(known)
        url = item.get("url")
        remove_url = item.get("remove_url", False)
        if url is not None and remove_url:
            raise WriteRefused(f"{sid}: 'url' is both replaced and removed")
        if remove_url is True:
            if not record.get("url"):
                raise WriteRefused(f"{sid}: no 'url' held to remove")
        elif remove_url not in (False, None):
            raise WriteRefused(f"{sid}: 'remove_url' must be true to remove")
        remove_labels = item.get("remove_identifiers", [])
        if not isinstance(remove_labels, list) \
                or any(not isinstance(label, str) for label in remove_labels):
            raise WriteRefused(f"{sid}: 'remove_identifiers' must be a list of labels")
        held = record.get("identifiers") or {}
        if not isinstance(held, dict):
            raise WriteRefused(f"{sid}: existing identifiers are not a mapping")
        for label in remove_labels:
            if label not in held:
                raise WriteRefused(f"{sid}: identifiers label '{label}' is not held")
        incoming = item.get("identifiers") or {}
        if not isinstance(incoming, dict):
            raise WriteRefused(f"{sid}: 'identifiers' must be a label->address mapping")
        for label in remove_labels:
            if label in incoming:
                raise WriteRefused(f"{sid}: identifiers label '{label}' is both set and removed")
        for field in ("title", "organization", "year", "url", "discovery",
                      "thematic_group_ids"):
            if item.get(field) is not None:
                record[field] = item[field]
        if incoming:
            merged = dict(held)
            merged.update(incoming)
            record["identifiers"] = merged
        if remove_labels:
            kept = {label: address for label, address in record["identifiers"].items()
                    if label not in set(remove_labels)}
            if kept:
                record["identifiers"] = kept
            else:
                record.pop("identifiers", None)
        if remove_url is True:
            record.pop("url", None)
        groups = record.get("thematic_group_ids", [])
        if not isinstance(groups, list) or any(not isinstance(g, str) for g in groups):
            raise WriteRefused(f"{sid}: 'thematic_group_ids' must be a list of ids")
        for gid in groups:
            if gid not in repo.thematic_groups:
                raise WriteRefused(f"{sid}: thematic group '{gid}' is not registered")
        old_groups = known.get("thematic_group_ids", [])
        old_discovery = known.get("discovery")
        if (isinstance(old_discovery, dict) and groups != old_groups
                and "thematic_group_ids" in item):
            new_basis = record.get("discovery")
            old_pairs = {(b.get("kind"), b.get("ref"))
                         for b in (old_discovery.get("basis") or [])
                         if isinstance(b, dict)}
            new_pairs = {(b.get("kind"), b.get("ref"))
                         for b in ((new_basis or {}).get("basis") or [])
                         if isinstance(b, dict)} if isinstance(new_basis, dict) else set()
            if not (new_pairs - old_pairs):
                raise WriteRefused(
                    f"{sid}: correcting the shelf of a discovered source "
                    "needs a new discovery basis item"
                )
        origin = repo.source_origins.get(sid)
        destination = Path(origin) if origin else root / "sources" / "sources.yaml"
        before = known
    try:
        validate_contract(root, "sources.schema.json", {"sources": [record]})
    except ValueError as exc:
        raise WriteRefused(f"{sid}: {exc}") from exc
    titles = (record.get("discovery") or {}).get("child_titles") or {}
    labels = record.get("identifiers") or {}
    for label in sorted(titles):
        if label not in labels:
            raise WriteRefused(
                f"{sid}: discovery.child_titles key '{label}' "
                "has no matching identifiers label"
            )
    added: list[str] = []
    if action == "create":
        if isinstance(record.get("url"), str):
            added.append(record["url"])
        for address in (record.get("identifiers") or {}).values():
            if isinstance(address, str):
                added.append(address)
    else:
        if item.get("url") is not None and item.get("url") != before.get("url"):
            added.append(item["url"])
        for label, address in incoming.items():
            if held.get(label) != address and isinstance(address, str):
                added.append(address)
    if link_index is None:
        link_index = _registry_link_index(repo)
    for raw in added:
        holder, where = link_index.get(_normalize_link(raw), (None, ""))
        if holder is not None and holder != sid:
            raise WriteRefused(
                f"{sid}: address {raw} is already held by '{holder}' ({where})"
            )
        earlier = planned.get(_normalize_link(raw))
        if earlier is not None and earlier[0] != sid:
            raise WriteRefused(
                f"{sid}: address {raw} is also added by '{earlier[0]}' in this batch"
            )
        planned[_normalize_link(raw)] = (sid, raw)
    if action == "correct":
        removed: list[str] = []
        if remove_url is True and isinstance(before.get("url"), str):
            removed.append(before["url"])
        for label in remove_labels:
            address = held.get(label)
            if isinstance(address, str):
                removed.append(address)
        exclude = {destination.resolve()} if destination.exists() else set()
        for raw in removed:
            cite = _cited_elsewhere(root, raw, exclude)
            if cite is not None:
                raise WriteRefused(
                    f"{sid}: cannot remove {raw} — still cited by {cite}"
                )
        keeps_link = isinstance(record.get("url"), str) \
            or any(isinstance(a, str) for a in (record.get("identifiers") or {}).values()) \
            or isinstance(record.get("material"), str)
        if removed and not keeps_link:
            raise WriteRefused(
                f"{sid}: removal would leave no reachable locator "
                "(url, identifiers address, or material)"
            )
    tracked = [f for f in
               ("title", "type", "authors", "organization", "year", "url",
                "identifiers", "discovery", "thematic_group_ids")
               if f in record or f in before]
    fields = {}
    for field in tracked:
        old, new = before.get(field), record.get(field)
        if old != new:
            fields[field] = {"before": old, "after": new}
    if action == "correct" and not fields:
        raise WriteRefused(f"{sid}: no intake field changes")
    try:
        filename = destination.resolve().relative_to(
            (root / "sources").resolve()).as_posix()
    except ValueError:
        filename = destination.name
    diff_row = {"id": sid, "action": action, "partition": filename, "fields": fields}
    return record, diff_row, destination


def _plan_source_intake(root: Path, repo, items: Any) -> _SourceChangePlan:
    """Validate a batch and render its diff, writes and guards.

    Moved from ``commands.source_catalog._plan_intake`` for its
    conversion (SPEC (bs) item 1): the repository now arrives as a
    parameter (``ctx.repo()`` at the call sites) instead of a fresh
    ``load_repo``.
    """
    if not isinstance(items, list) or not items:
        raise WriteRefused("intake payload needs a non-empty 'records' list")
    if len(items) > MAX_BATCH:
        raise WriteRefused(
            f"batch of {len(items)} exceeds the {MAX_BATCH}-record bound "
            "(one transaction and one receipt stay reviewable)"
        )
    planned: dict[str, tuple[str, str]] = {}
    diff = []
    per_file: dict[Path, dict[str, dict]] = {}
    seen: set[str] = set()
    link_index = _registry_link_index(repo)
    # The prospective registry: existing ids plus every id this batch
    # creates. Numeric suffixes validate against the batch as a whole, so
    # a batch introducing both a base and its collision counterpart is
    # accepted while a lone suffix is refused.
    prospective = set(repo.sources)
    for item in items:
        if isinstance(item, dict) and item.get("action") == "create" \
                and isinstance(item.get("id"), str):
            prospective.add(item["id"])
    for position, item in enumerate(items):
        record, row, destination = _plan_one(root, repo, item, position, planned,
                                             prospective, link_index=link_index)
        if record["id"] in seen:
            raise WriteRefused(f"{record['id']}: named twice in one batch")
        seen.add(record["id"])
        diff.append(row)
        per_file.setdefault(destination, {})[record["id"]] = record
    writes: dict[Path, str] = {}
    for destination, changed in per_file.items():
        if destination.exists():
            try:
                current = yaml.safe_load(destination.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError) as exc:
                raise WriteRefused(f"cannot re-read {destination}: {exc}") from exc
            if not isinstance(current, dict) or not isinstance(current.get("sources"), list):
                raise WriteRefused(f"{destination} is not a source registry file")
            kept = [entry for entry in current["sources"]
                    if not (isinstance(entry, dict) and entry.get("id") in changed)]
            order = [entry.get("id") for entry in current["sources"]
                     if isinstance(entry, dict) and entry.get("id") in changed]
            merged = kept + [changed[sid] for sid in order
                             if sid in changed]
            merged += [changed[sid] for sid in sorted(changed) if sid not in set(order)]
            document = {"sources": merged}
        else:
            document = {"sources": [changed[sid] for sid in sorted(changed)]}
        writes[destination] = _dump_yaml(document)
    artifact_ids = sorted(seen)
    return {
        "diff": diff,
        "diff_sha256": _diff_sha256(diff),
        "writes": writes,
        "artifact_ids": artifact_ids,
        "expected_revisions": {sid: artifact_revision(root, sid) for sid in artifact_ids},
    }


@register("source.intake.record", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def source_intake_record(ctx: OpContext, req: dict) -> Result:
    """Create metadata-only sources or correct intake-owned fields, atomically."""
    root = ctx.root
    repo = ctx.repo()
    try:
        data = _input_record(req, "intake records")
        plan = _plan_source_intake(root, repo, data.get("records"))
    except WriteRefused as exc:
        message = str(exc)
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.bad-records",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        ) from exc
    if req.get("check") is True:
        return _source_change_check(plan)
    if not req.get("approve"):
        message = "source intake requires explicit approval"
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.needs-approval",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        )
    _require_gateway_v2()
    try:
        plan = _plan_source_intake(root, repo, data.get("records"))
    except WriteRefused as exc:
        message = str(exc)
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.bad-records",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        ) from exc
    expected_revisions = _source_apply_revisions(
        ctx, req, plan,
        mismatch_message="intake diff changed since check; re-run --check",
    )

    return Result(
        {"ok": True},
        proposal=TransactionProposal(
            capability="source.intake.record",
            writes=plan["writes"],
            artifact_ids=tuple(plan["artifact_ids"]),
            expected_revisions=expected_revisions,
        ),
    )


REVISE_FIELDS = frozenset({"id", "material", "material_sha256", "evaluations",
                           "material_syntheses", "dossier_rebases"})


INTAKE_OWNED_FIELDS = frozenset({
    "partition", "title", "type", "authors", "organization", "year", "url",
    "identifiers", "remove_url", "remove_identifiers", "discovery",
    "thematic_group_ids",
})
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def _refuse_outside_revise_allowlist(item: dict, sid: str) -> None:
    for field in sorted(set(item) - REVISE_FIELDS):
        if field in INTAKE_OWNED_FIELDS:
            raise WriteRefused(f"{sid}: field '{field}' is owned by intake")
        raise WriteRefused(
            f"{sid}: field '{field}' is outside the revise allowlist "
            "(only 'material' and 'evaluations' are revised here; identity, "
            "intake-owned fields, topics, routes, selections, notes, feedback "
            "and observations are never written through revision)"
        )

def _resolve_revise_material(root: Path, repo, uri: str,
                             sid: str) -> tuple[str, str, int]:
    """Resolve a requested material URI to (manifest key, live sha256, size).

    Resolution follows the runtime exactly (materials_resolution.
    material_location): id-form URIs through ``repo.materials_root`` — the
    .flat/ alias farm when it exists — with no physical-form fallback, so a
    link the learner could not open is refused here instead of recorded. A
    folder-level reference has no single hashable byte string, so only one
    concrete file is attachable, and a selector (``#page=2``) is refused: a
    source's material is its whole file.

    The tree is mounted when ``materials_mount`` says so, the predicate every
    other reader uses: a ``materials/`` link to a readable directory counts
    (#14). Resolution keeps that link's own spelling for both the boundary
    and the path, so the containment check compares like with like.
    """
    parsed = parse_material_uri(uri)
    if parsed is None:
        raise WriteRefused(f"{sid}: '{uri}' is not a safe material:// URI")
    authority = parsed.authority
    if authority != sid:
        raise WriteRefused(
            f"{sid}: material URI authority '{authority}' must equal the source id"
        )
    canonical = canonical_material_uri(uri)
    if canonical is not None and canonical != uri:
        raise WriteRefused(
            f"{sid}: '{uri}' is not the canonical material spelling; "
            f"use '{canonical}'"
        )
    if parsed.selector:
        raise WriteRefused(
            f"{sid}: '{uri}' selects inside a file ('{parsed.selector}'); a "
            "source's material is the whole file — put the selector on a route"
        )
    physical = repo.learningos_root / "materials"
    tree, _why = materials_mount(repo)
    if tree is None:
        raise WriteRefused(
            f"{sid}: materials tree not mounted at {physical} — attach needs "
            "the live bytes, not just the URI"
        )
    try:
        resolved = resolve_symlinks_inside(
            physical, repo.materials_root / parsed.path, strict=False)
        relative = resolved.relative_to(physical)
    except (OSError, PathBoundaryError, ValueError):
        raise WriteRefused(
            f"{sid}: '{uri}' does not resolve to a file in the materials tree"
        ) from None
    try:
        if resolved.is_dir():
            raise WriteRefused(
                f"{sid}: '{uri}' must resolve to one file, not a directory"
            )
        if not resolved.is_file():
            raise WriteRefused(
                f"{sid}: '{uri}' does not resolve to a file in the materials tree"
            )
        digest = sha256_file(resolved)
        size = resolved.stat().st_size
    except OSError as exc:
        raise WriteRefused(
            f"{sid}: '{uri}' could not be inspected in the materials tree: {exc}"
        ) from exc
    live = digest[len("sha256:"):] if digest.startswith("sha256:") else digest
    return relative.as_posix(), live, size

def _read_unit_dossier(path: Path, sid: str, uid: str) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise WriteRefused(f"{sid}: cannot read the dossier for '{uid}': {exc}") from exc
    if not isinstance(data, dict):
        raise WriteRefused(f"{sid}: dossier for '{uid}' is not a mapping")
    return data

def _read_dossier_status(path: Path, sid: str, uid: str):
    return _read_unit_dossier(path, sid, uid).get("status")

def _dossier_digest(data: dict) -> str:
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()

def _rebase_routes_or_refuse(sid: str, uid: str, live_basis: dict,
                             staged_basis: dict, by_route: dict,
                             comparisons: list,
                             requested_ids: list) -> list[dict]:
    """Changed routes eligible for the dossier rebase shortcut, else refused.

    The shortcut is deliberately narrow: only `material_checksums` may move,
    and every moved route must be screened, evidence-free, analysis-free and
    outside every comparison. Anything else keeps the full reviewed
    replacement path, where a human re-examines the changed evidence.
    """
    for field in _COMPARED_BASIS_FIELDS:
        if field == "material_checksums":
            continue
        if live_basis.get(field) != staged_basis.get(field):
            raise WriteRefused(
                f"{sid}: unit '{uid}' moves '{field}' too — the rebase shortcut "
                "covers only material_checksums; use a full reviewed replacement"
            )
    live_sums = live_basis.get("material_checksums") or {}
    staged_sums = staged_basis.get("material_checksums") or {}
    if set(live_sums) != set(staged_sums):
        raise WriteRefused(
            f"{sid}: unit '{uid}' gains or loses checksummed routes — use a "
            "full reviewed replacement"
        )
    changed = sorted(rid for rid in live_sums if live_sums[rid] != staged_sums[rid])
    if sorted(requested_ids) != changed:
        raise WriteRefused(
            f"{sid}: unit '{uid}' rebase names route_ids {sorted(requested_ids)} "
            f"but the attach moves {changed}; name exactly the moved routes"
        )
    compared: set[str] = set()
    for comparison in comparisons:
        if isinstance(comparison, dict):
            compared.add(comparison.get("left_route_id"))
            compared.add(comparison.get("right_route_id"))
    moved = []
    for rid in changed:
        if rid in compared:
            raise WriteRefused(
                f"{sid}: unit '{uid}' route '{rid}' appears in a comparison — "
                "its narrative may depend on the old material; use a full "
                "reviewed replacement"
            )
        assessment = by_route.get(rid) or {}
        status = assessment.get("review_status")
        if status != "screened":
            raise WriteRefused(
                f"{sid}: unit '{uid}' route '{rid}' is not screened "
                f"({status or 'no status'}) — use a full reviewed replacement"
            )
        if assessment.get("evidence"):
            raise WriteRefused(
                f"{sid}: unit '{uid}' route '{rid}' carries evidence bound to "
                "the old material; use a full reviewed replacement"
            )
        if assessment.get("analysis_refs"):
            raise WriteRefused(
                f"{sid}: unit '{uid}' route '{rid}' carries analysis references "
                "bound to the old material; use a full reviewed replacement"
            )
        moved.append({"route_id": rid, "before": live_sums[rid],
                      "after": staged_sums[rid],
                      "reason": assessment.get("reason")})
    return moved

def _source_referrers(repo, sid: str) -> dict:
    """Every route, dossier and collection entry naming this source.

    Evidence for the reviewer; the basis comparison in `_plan_revise`
    decides which dossiers the new material actually moves, and collection
    entries are listed so a stale operational claim is noticed — this
    operation never rewrites collection content itself.
    """
    routes = []
    for mid in sorted(repo.module_source_maps or {}):
        entries = (repo.module_source_maps[mid] or {}).get("sources") or []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("source_id") != sid:
                continue
            for route in entry.get("unit_routes") or []:
                if isinstance(route, dict) and route.get("id"):
                    routes.append({
                        "module_id": mid, "unit_id": route.get("unit_id"),
                        "route_id": route.get("id"),
                    })
    routes.sort(key=lambda row: (row["module_id"], row["unit_id"] or "",
                                 row["route_id"]))
    dossiers = set()
    for row in routes:
        unit = (repo.units or {}).get(row["unit_id"])
        path = getattr(unit, "path", None)
        if path is not None and (path.parent / "material-synthesis.yaml").is_file():
            dossiers.add(row["unit_id"])
    collections = []
    for stem in sorted(repo.collections or {}):
        doc = repo.collections[stem] or {}
        for entry in doc.get("entries") or []:
            if isinstance(entry, dict) and entry.get("source") == sid:
                collections.append({"collection": stem,
                                    "group": entry.get("group"),
                                    "why": entry.get("why")})
    return {"routes": routes, "dossiers": sorted(dossiers),
            "collections": collections}


def _plan_source_record_revise(root: Path, repo, item: Any) -> _SourceRevisionPlan:
    """Validate one source-record revision; return its diff, writes, guards.

    Moved from ``commands.source_catalog._plan_revise`` for its
    conversion (SPEC (bs) item 1): the repository now arrives as a
    parameter (``ctx.repo()`` at the call sites) instead of a fresh
    ``load_repo``.
    """
    if not isinstance(item, dict):
        raise WriteRefused("revise payload must be an object")
    sid = item.get("id")
    if not isinstance(sid, str) or not SOURCE_ID.match(sid):
        raise WriteRefused("'id' must match source-<slug>")
    known = repo.sources.get(sid)
    if known is None:
        raise WriteRefused(f"{sid}: revising an unknown source")
    _refuse_outside_revise_allowlist(item, sid)
    record = dict(known)
    if "material" in item:
        uri = item["material"]
        if not isinstance(uri, str) or not uri.strip():
            raise WriteRefused(f"{sid}: 'material' must be a non-empty string")
        if uri != known.get("material"):
            if known.get("material") is not None:
                raise WriteRefused(
                    f"{sid}: already holds {known['material']} — replacing a "
                    "material binding is not supported; it would orphan every "
                    "route and dossier resolved against those bytes"
                )
            want = item.get("material_sha256")
            if not isinstance(want, str) or not _SHA256_HEX.match(want):
                raise WriteRefused(
                    f"{sid}: a material change needs 'material_sha256' as "
                    "64 lowercase hex"
                )
            key, live, _size = _resolve_revise_material(root, repo, uri, sid)
            manifest_path = root / "records" / "materials-manifest.yaml"
            try:
                manifest = yaml.safe_load(
                    manifest_path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                manifest = {}
            recorded = manifest.get("files") or {}
            want_row = None
            for row_key, row in recorded.items():
                if (isinstance(row_key, str) and isinstance(row, dict)
                        and unicodedata.normalize("NFC", row_key)
                        == unicodedata.normalize("NFC", key)):
                    want_row = row
                    break
            if want_row is None:
                raise WriteRefused(
                    f"{sid}: '{key}' is absent from the materials manifest — "
                    "run `make inventory` before attaching it"
                )
            if want_row.get("sha256") != live:
                raise WriteRefused(
                    f"{sid}: live bytes of '{key}' do not match the manifest "
                    "entry — rebuild it (`make inventory`) before attaching"
                )
            if live != want:
                raise WriteRefused(
                    f"{sid}: live bytes of '{key}' do not match the request hash"
                )
            record["material"] = uri
    elif "material_sha256" in item:
        raise WriteRefused(f"{sid}: 'material_sha256' without a 'material' change")
    if "evaluations" in item:
        evaluations = item["evaluations"]
        if not isinstance(evaluations, list):
            raise WriteRefused(f"{sid}: 'evaluations' must be a list of evaluation mappings")
        for position, evaluation in enumerate(evaluations):
            sections = (evaluation.get("useful_sections")
                        if isinstance(evaluation, dict) else None)
            if sections is not None and not isinstance(sections, list):
                raise WriteRefused(f"{sid}: evaluations[{position}].useful_sections must be a list")
            for entry in sections or []:
                if isinstance(entry, dict) and ({"locator", "use"} & set(entry)):
                    raise WriteRefused(
                        f"{sid}: evaluations[{position}].useful_sections uses "
                        "'locator'/'use' pseudo-fields — write one "
                        "section-to-note pair per object instead, e.g. "
                        "{'§4.1, physical PDF pp. 141–149': 'Discrete "
                        "conditioning, reversed urn tree, ...'}"
                    )
        record["evaluations"] = item["evaluations"]
    try:
        validate_contract(root, "sources.schema.json", {"sources": [record]})
    except ValueError as exc:
        raise WriteRefused(f"{sid}: {exc}") from exc
    fields = {}
    for field in ("material", "evaluations"):
        old, new = known.get(field), record.get(field)
        if old != new:
            fields[field] = {"before": old, "after": new}
    if not fields:
        raise WriteRefused(f"{sid}: no source-record changes")
    refers = _source_referrers(repo, sid)
    # Routes without their own vault_path inherit this record's material, so an
    # attach can move a dossier's basis without touching any route (SaD L04).
    # Freshness is therefore computed against the PROPOSED record; every unit
    # whose approved basis moves must ship a reviewed replacement validated
    # against that staged state — or a reviewed rebase when the shortcut's
    # strict conditions hold — in this same transaction.
    affected: list[str] = []
    replacements: dict[str, dict] = {}
    rebased: dict[str, dict] = {}
    dossier_writes: dict[Path, str] = {}
    dossier_publications: list[tuple[str, dict[str, object], str]] = []
    if "material" in fields:
        syntheses = item.get("material_syntheses", [])
        if not isinstance(syntheses, list):
            raise WriteRefused(f"{sid}: 'material_syntheses' must be a list")
        requested: dict[str, dict] = {}
        for position, entry in enumerate(syntheses):
            where = f"material_syntheses[{position}]"
            if not isinstance(entry, dict) or set(entry) != {"unit_id", "dossier"}:
                raise WriteRefused(f"{where} needs exactly unit_id and dossier")
            uid, dossier = entry["unit_id"], entry["dossier"]
            if not isinstance(uid, str) or not isinstance(dossier, dict):
                raise WriteRefused(f"{where} needs a unit id and a dossier mapping")
            if uid in requested:
                raise WriteRefused(f"{where} replaces '{uid}' twice")
            requested[uid] = dossier
        rebases = item.get("dossier_rebases", [])
        if not isinstance(rebases, list):
            raise WriteRefused(f"{sid}: 'dossier_rebases' must be a list")
        requested_rebases: dict[str, dict] = {}
        for position, entry in enumerate(rebases):
            where = f"dossier_rebases[{position}]"
            if not isinstance(entry, dict) or set(entry) != {
                    "unit_id", "dossier_digest", "route_ids", "provenance"}:
                raise WriteRefused(
                    f"{where} needs exactly unit_id, dossier_digest, "
                    "route_ids and provenance"
                )
            uid, digest, rids, provenance = (
                entry["unit_id"], entry["dossier_digest"],
                entry["route_ids"], entry["provenance"])
            if not isinstance(uid, str):
                raise WriteRefused(f"{where} needs a unit id")
            if not isinstance(digest, str) or not digest:
                raise WriteRefused(f"{where} needs the current dossier digest")
            if (not isinstance(rids, list) or not rids
                    or not all(isinstance(rid, str) for rid in rids)):
                raise WriteRefused(
                    f"{where} 'route_ids' must be a non-empty list of route ids"
                )
            if (not isinstance(provenance, dict)
                    or not all(isinstance(provenance.get(key), str)
                               and provenance.get(key)
                               for key in ("request_id", "delivery_id",
                                           "provider"))):
                raise WriteRefused(
                    f"{where} 'provenance' must carry request_id, "
                    "delivery_id and provider"
                )
            if uid in requested_rebases:
                raise WriteRefused(f"{where} rebases '{uid}' twice")
            requested_rebases[uid] = entry
        staged = copy.copy(repo)
        staged.sources = {**repo.sources, sid: record}
        required: list[str] = []
        bases: dict[str, tuple[dict, dict]] = {}
        for uid in refers["dossiers"]:
            unit = (repo.units or {}).get(uid)
            if unit is None or getattr(unit, "path", None) is None:
                raise WriteRefused(f"{sid}: unit '{uid}' is not registered")
            try:
                live_basis = current_unit_material_basis(root, uid, repo=repo, cache={})
                staged_basis = current_unit_material_basis(root, uid, repo=staged, cache={})
            except MaterialSynthesisError as exc:
                raise WriteRefused(
                    f"{sid}: cannot establish the dossier basis for '{uid}': {exc}"
                ) from exc
            if any(live_basis[field] != staged_basis[field]
                   for field in _COMPARED_BASIS_FIELDS):
                affected.append(uid)
                bases[uid] = (live_basis, staged_basis)
                dossier_path = unit.path.parent / "material-synthesis.yaml"
                if _read_dossier_status(dossier_path, sid, uid) == "approved":
                    required.append(uid)
        for uid in requested:
            if uid not in required:
                raise WriteRefused(
                    f"{sid}: replacement dossier for '{uid}' is not needed "
                    "(no approved dossier basis changes there)"
                )
        for uid in requested_rebases:
            if uid in requested:
                raise WriteRefused(
                    f"{sid}: unit '{uid}' takes only one of "
                    "'material_syntheses' and 'dossier_rebases'"
                )
            if uid not in required:
                unit = (repo.units or {}).get(uid)
                if unit is None:
                    raise WriteRefused(
                        f"{sid}: unit '{uid}' is not registered"
                    )
                unit_path = getattr(unit, "path", None)
                dossier_path = (unit_path.parent / "material-synthesis.yaml"
                                if unit_path is not None else None)
                if dossier_path is not None and not dossier_path.exists():
                    raise WriteRefused(
                        f"{sid}: rebase for '{uid}' has no dossier to rebase "
                        "(no material-synthesis.yaml there)"
                    )
                raise WriteRefused(
                    f"{sid}: rebase for '{uid}' is not needed "
                    "(no approved dossier basis changes there)"
                )
        for uid in required:
            if uid not in requested and uid not in requested_rebases:
                raise WriteRefused(
                    f"{sid}: attaching material changes the approved dossier "
                    f"basis for '{uid}'; supply a reviewed replacement dossier "
                    "under 'material_syntheses' or a rebase under "
                    "'dossier_rebases'"
                )
        for uid in sorted(requested):
            try:
                validate_unit_material_synthesis(root, uid, requested[uid], repo=staged)
            except MaterialSynthesisError as exc:
                raise WriteRefused(
                    f"{sid}: replacement dossier for '{uid}' is not valid: {exc}"
                ) from exc
            unit = repo.units[uid]
            dossier_path = unit.path.parent / "material-synthesis.yaml"
            live_provenance = (
                _read_unit_dossier(dossier_path, sid, uid).get("basis") or {}
            ).get("ai_provenance")
            submitted = (requested[uid].get("basis") or {}).get("ai_provenance")
            if submitted == live_provenance:
                raise WriteRefused(
                    f"{sid}: replacement dossier for '{uid}' reuses the live "
                    "dossier's provenance unchanged — stamp the reviewed "
                    "replacement with its own request_id/delivery_id "
                    "(provenance must identify the event that produced the "
                    "new basis, as the publish gate requires)"
                )
            dossier_writes[dossier_path] = _dump_yaml(requested[uid])
            dossier_publications.append((uid, requested[uid], dossier_writes[dossier_path]))
        replacements = {uid: requested[uid] for uid in sorted(requested)}
        for uid in sorted(requested_rebases):
            entry = requested_rebases[uid]
            unit = repo.units[uid]
            dossier_path = unit.path.parent / "material-synthesis.yaml"
            live_dossier = _read_unit_dossier(dossier_path, sid, uid)
            if _dossier_digest(live_dossier) != entry["dossier_digest"]:
                raise WriteRefused(
                    f"{sid}: dossier for '{uid}' changed since the rebase was "
                    "prepared; re-run --check"
                )
            live_provenance = (live_dossier.get("basis") or {}).get("ai_provenance")
            if entry["provenance"] == live_provenance:
                raise WriteRefused(
                    f"{sid}: rebase for '{uid}' reuses the live dossier's "
                    "provenance unchanged — stamp the rebase with its own "
                    "request_id/delivery_id (provenance must identify the "
                    "event that produced the new basis, as the publish gate "
                    "requires)"
                )
            by_route = {row["route_id"]: row
                        for row in live_dossier.get("route_assessments", []) or []
                        if isinstance(row, dict) and row.get("route_id")}
            live_basis, staged_basis = bases[uid]
            moved = _rebase_routes_or_refuse(
                sid, uid, live_basis, staged_basis, by_route,
                live_dossier.get("comparisons", []) or [],
                entry["route_ids"])
            try:
                validate_unit_material_synthesis(root, uid, live_dossier, repo=repo)
            except MaterialSynthesisError as exc:
                raise WriteRefused(
                    f"{sid}: dossier for '{uid}' is already stale: {exc}; use "
                    "a full reviewed replacement"
                ) from exc
            rebased_dossier = copy.deepcopy(live_dossier)
            rebased_dossier["basis"] = {
                **staged_basis, "ai_provenance": entry["provenance"]}
            try:
                validate_unit_material_synthesis(root, uid, rebased_dossier, repo=staged)
            except MaterialSynthesisError as exc:
                raise WriteRefused(
                    f"{sid}: rebased dossier for '{uid}' is not valid: {exc}"
                ) from exc
            dossier_writes[dossier_path] = _dump_yaml(rebased_dossier)
            dossier_publications.append((uid, rebased_dossier, dossier_writes[dossier_path]))
            rebased[uid] = {"routes": moved,
                            "dossier_digest": entry["dossier_digest"],
                            "provenance": entry["provenance"]}
    elif "material_syntheses" in item:
        raise WriteRefused(f"{sid}: 'material_syntheses' without a 'material' change")
    elif "dossier_rebases" in item:
        raise WriteRefused(f"{sid}: 'dossier_rebases' without a 'material' change")
    origin = repo.source_origins.get(sid)
    destination = Path(origin) if origin else root / "sources" / "sources.yaml"
    try:
        current = yaml.safe_load(destination.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise WriteRefused(f"cannot re-read {destination}: {exc}") from exc
    if not isinstance(current, dict) or not isinstance(current.get("sources"), list):
        raise WriteRefused(f"{destination} is not a source registry file")
    merged = [record if (isinstance(entry, dict) and entry.get("id") == sid)
              else entry for entry in current["sources"]]
    try:
        filename = destination.resolve().relative_to(
            (root / "sources").resolve()).as_posix()
    except ValueError:
        filename = destination.name
    diff: list[dict[str, object]] = [{
        "id": sid, "partition": filename, "fields": fields,
        "refers": refers, "affected_units": affected,
        "replacements": replacements, "rebases": rebased,
    }]
    writes = {destination: _dump_yaml({"sources": merged})}
    writes.update(dossier_writes)
    unit_ids = sorted(set(replacements) | set(rebased))
    artifacts = lineage_artifacts([sid, *unit_ids], bool(dossier_publications))
    revisions = {artifact: artifact_revision(root, artifact) for artifact in artifacts}
    return {
        "diff": diff,
        "diff_sha256": _diff_sha256(diff),
        "writes": writes,
        "dossier_publications": dossier_publications,
        "artifact_ids": artifacts,
        "expected_revisions": revisions,
    }


@register("source.record.revise", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def source_record_revise(ctx: OpContext, req: dict) -> Result:
    """Attach verified local material to one existing source, atomically."""
    root = ctx.root
    repo = ctx.repo()
    try:
        data = _input_record(req, "revise record")
        plan = _plan_source_record_revise(root, repo, data)
    except WriteRefused as exc:
        message = str(exc)
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.bad-record",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        ) from exc
    if req.get("check") is True:
        return _source_change_check(plan)
    if not req.get("approve"):
        message = "source revision requires explicit approval"
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.needs-approval",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        )
    _require_gateway_v2()
    try:
        plan = _plan_source_record_revise(root, repo, data)
    except WriteRefused as exc:
        message = str(exc)
        raise WriteRefused(
            message,
            site=f"{ctx.operation}.bad-record",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        ) from exc
    expected_revisions = _source_apply_revisions(
        ctx, req, plan,
        mismatch_message="revision diff changed since check; re-run --check",
    )
    if plan["dossier_publications"]:
        records = load_ledger(root)
        request = current_gateway_request()
        for uid, dossier, content in plan["dossier_publications"]:
            claim_id = f"dossier:{dossier['id']}"
            records[claim_id] = publication_lineage_record(
                root, uid, dossier, content, request, prior=records.get(claim_id))
        plan["writes"][root / LEDGER_RELATIVE] = dump_ledger(records, root)

    return Result(
        {"ok": True},
        proposal=TransactionProposal(
            capability="source.record.revise",
            writes=plan["writes"],
            artifact_ids=tuple(plan["artifact_ids"]),
            expected_revisions=expected_revisions,
        ),
    )


def _plan_source_topic_one(
    root: Path,
    repo,
    item: object,
    position: int,
) -> tuple[dict[str, object], dict[str, object], Path]:
    """Validate one source's topic delta row and compute its updated record."""
    if not isinstance(item, dict):
        raise WriteRefused(f"record {position}: must be an object")
    sid = item.get("id")
    if not isinstance(sid, str) or not sid or not SOURCE_ID.match(sid):
        raise WriteRefused(f"record {position}: 'id' must match source-<slug>")
    extra = sorted(set(item) - TOPIC_REVISE_FIELDS)
    if extra:
        raise WriteRefused(f"{sid}: unsupported field(s): {', '.join(extra)}")
    known = repo.sources.get(sid)
    if known is None:
        raise WriteRefused(f"{sid}: unknown source id")

    raw_add = item.get("add")
    raw_remove = item.get("remove")
    add_list = [] if raw_add is None else raw_add
    remove_list = [] if raw_remove is None else raw_remove
    if not isinstance(add_list, list) or any(
        not isinstance(tid, str) or not tid for tid in add_list
    ):
        raise WriteRefused(f"{sid}: 'add' must be a list of topic ids")
    if not isinstance(remove_list, list) or any(
        not isinstance(tid, str) or not tid for tid in remove_list
    ):
        raise WriteRefused(f"{sid}: 'remove' must be a list of topic ids")
    if not add_list and not remove_list:
        raise WriteRefused(f"{sid}: at least one topic in 'add' or 'remove' is required")
    if len(set(add_list)) != len(add_list):
        raise WriteRefused(f"{sid}: 'add' contains duplicate topic ids")
    if len(set(remove_list)) != len(remove_list):
        raise WriteRefused(f"{sid}: 'remove' contains duplicate topic ids")

    overlap = sorted(set(add_list) & set(remove_list))
    if overlap:
        raise WriteRefused(
            f"{sid}: topic(s) cannot be both added and removed: {', '.join(overlap)}"
        )
    unknown_topics = sorted({tid for tid in (*add_list, *remove_list) if tid not in repo.topics})
    if unknown_topics:
        raise WriteRefused(
            f"{sid}: unknown topic id(s): {', '.join(unknown_topics)}"
        )

    raw_existing = known.get("topics")
    if raw_existing is not None and (
        not isinstance(raw_existing, list)
        or any(not isinstance(tid, str) for tid in raw_existing)
    ):
        raise WriteRefused(f"{sid}: existing 'topics' is not a list of topic ids")
    before = list(raw_existing or [])
    before_set = set(before)

    already = [tid for tid in add_list if tid in before_set]
    if already:
        raise WriteRefused(
            f"{sid}: topic(s) already assigned: {', '.join(already)}"
        )
    missing = [tid for tid in remove_list if tid not in before_set]
    if missing:
        raise WriteRefused(
            f"{sid}: topic(s) not currently assigned: {', '.join(missing)}"
        )

    remove_set = set(remove_list)
    after = [tid for tid in before if tid not in remove_set] + sorted(add_list)

    record = copy.deepcopy(known)
    if after:
        record["topics"] = after
    else:
        record.pop("topics", None)
    try:
        validate_contract(root, "sources.schema.json", {"sources": [record]})
    except (ValueError, ContractValidationError) as exc:
        raise WriteRefused(f"{sid}: {exc}") from exc

    origin = repo.source_origins.get(sid)
    destination = _reject_symlinks(
        root,
        Path(origin) if origin else root / "sources" / "sources.yaml",
        prefix="source registry cannot use a symlink",
    )
    try:
        filename = destination.resolve().relative_to(
            (root / "sources").resolve()
        ).as_posix()
    except ValueError:
        filename = destination.name
    diff_row: dict[str, object] = {
        "id": sid,
        "partition": filename,
        "before": before,
        "after": after,
        "added": sorted(add_list),
        "removed": sorted(remove_list),
    }
    return record, diff_row, destination


def _plan_source_topics_revise(root: Path, repo, data: object) -> _SourceChangePlan:
    """Validate a source topic revision batch and group writes by partition."""
    if not isinstance(data, dict) or set(data) != {"records"}:
        raise WriteRefused(
            "topic revision payload must be an object with only a 'records' list"
        )
    items = data.get("records")
    if not isinstance(items, list) or not items:
        raise WriteRefused("topic revision payload needs a non-empty 'records' list")
    if len(items) > MAX_BATCH:
        raise WriteRefused(
            f"batch of {len(items)} exceeds the {MAX_BATCH}-record bound "
            "(one transaction and one receipt stay reviewable)"
        )

    diff: list[dict[str, object]] = []
    per_file: dict[Path, dict[str, dict[str, object]]] = {}
    seen: set[str] = set()
    for position, item in enumerate(items):
        record, row, destination = _plan_source_topic_one(root, repo, item, position)
        sid = str(record["id"])
        if sid in seen:
            raise WriteRefused(f"{sid}: named twice in one batch")
        seen.add(sid)
        diff.append(row)
        per_file.setdefault(destination, {})[sid] = record

    writes: dict[Path, str] = {}
    for destination, changed in per_file.items():
        # Decode the bytes themselves: read_text() translates CRLF to LF, and
        # the round-trip guard below must compare what is really on disk.
        try:
            raw = destination.read_bytes().decode("utf-8")
            current = yaml.safe_load(raw)
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise WriteRefused(f"cannot re-read {destination}: {exc}") from exc
        if (
            not isinstance(current, dict)
            or set(current) != {"sources"}
            or not isinstance(current.get("sources"), list)
        ):
            raise WriteRefused(f"{destination} is not a source registry file")
        # The rewrite below re-renders the whole file. Fail closed when that
        # would not reproduce the current bytes, so comments, hand layout and
        # line endings are never changed silently by a topic change.
        if _dump_yaml(current) != raw:
            try:
                rel = destination.relative_to(root).as_posix()
            except ValueError:
                rel = destination.name
            raise WriteRefused(
                f"{rel}: not in canonical registry layout (a rewrite would change "
                "comments, hand formatting or line endings); normalize the file "
                "before revising topics"
            )
        matched: set[str] = set()
        merged: list[object] = []
        for entry in current["sources"]:
            if (
                isinstance(entry, dict)
                and isinstance(entry.get("id"), str)
                and entry["id"] in changed
            ):
                entry_id = entry["id"]
                matched.add(entry_id)
                merged.append(changed[entry_id])
            else:
                merged.append(entry)
        absent = sorted(set(changed) - matched)
        if absent:
            raise WriteRefused(
                f"{destination}: target source(s) missing on disk: {', '.join(absent)}"
            )
        writes[destination] = _dump_yaml({"sources": merged})

    artifact_ids = sorted(seen)
    return {
        "diff": diff,
        "diff_sha256": _diff_sha256(diff),
        "writes": writes,
        "artifact_ids": artifact_ids,
        "expected_revisions": {sid: artifact_revision(root, sid) for sid in artifact_ids},
    }


@register("source.topics.revise", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def source_topics_revise(ctx: OpContext, req: dict) -> Result:
    """Add or remove topics on 1 to 20 existing sources, atomically."""
    root = ctx.root
    repo = ctx.repo()
    try:
        data = _input_record(req, "topic revision records")
        plan = _plan_source_topics_revise(root, repo, data)
    except WriteRefused as exc:
        message = str(exc)
        raise WriteRefused(
            message,
            site="source.topics.revise.bad-records",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        ) from exc
    if req.get("check") is True:
        return _diff_check_result(plan, expected_snapshot=ctx.snapshot_id())
    if not req.get("approve"):
        message = "source topic revision requires explicit approval"
        raise WriteRefused(
            message,
            site="source.topics.revise.needs-approval",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        )
    _require_gateway_v2()
    expected_revisions = _source_apply_revisions(
        ctx, req, plan,
        mismatch_message="topic revision diff changed since check; re-run --check",
    )
    return Result(
        {"ok": True},
        proposal=TransactionProposal(
            capability="source.topics.revise",
            writes=plan["writes"],
            artifact_ids=tuple(plan["artifact_ids"]),
            expected_revisions=expected_revisions,
        ),
    )
