"""Atlas-area converted handlers (PLAN D4)."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import UTC, date
from pathlib import Path

import yaml
from jsonschema import ValidationError

from learning_os.app.context import OpContext
from learning_os.app.handlers._shared import apply_diff_revisions as _apply_diff_revisions
from learning_os.app.handlers._shared import canonical_diff_sha256 as _canonical_diff_sha256
from learning_os.app.handlers._shared import diff_check_result as _diff_check_result
from learning_os.app.handlers._shared import input_record as _input_record
from learning_os.app.handlers._shared import reject_symlinks as _reject_symlinks
from learning_os.app.handlers._shared import require_gateway_v2 as _require_gateway_v2
from learning_os.app.proposal import Result, TransactionProposal
from learning_os.app.registry import OperationEffects, register
from learning_os.derive import abilities
from learning_os.derive.learning_runtime import runtime_path
from learning_os.derive.surroundings import nearest_topics
from learning_os.domain.failures import NotFound, WriteRefused
from learning_os.domain.suggest import suggest, with_suggestions
from learning_os.domain.topic_names import build_topic_index, cut, names
from learning_os.domain.validation import SUFFIX_RE
from learning_os.store import observations
from learning_os.store.codec import dump_yaml as _dump_yaml
from learning_os.store.codec import render_frontmatter as _render_frontmatter
from learning_os.store.contracts.atlas_question import (
    QUESTION_FIELDS,
    QUESTION_FIELDS_ORDERED,
    QUESTION_HANDLER_OWNED,
)
from learning_os.store.contracts.gateway import (
    INGRESS_KEEPER,
    KEEPER_CHANNEL,
    current_gateway_request,
)
from learning_os.store.contracts.json_schema import (
    load_standalone_validator,
    validate_contract,
)
from learning_os.store.fingerprint import snapshot as _snapshot
from learning_os.store.loading.yamlio import UniqueKeySafeLoader
from learning_os.store.revisions import artifact_revision
from learning_os.store.transactions import parse_expected_revisions


def _safe(root: Path, path: Path) -> Path:
    """Reject links before reading even when a link would resolve in-tree."""
    return _reject_symlinks(root, path, prefix="Atlas cannot use a symlink")

def _schema(root: Path, name: str, data: object) -> None:
    validator = load_standalone_validator(
        root / f"system/schema/{name}.schema.json", format_checker=True,
    )
    try:
        validator.validate(data)
    except ValidationError as exc:
        raise WriteRefused(f"{name}: {exc.message}") from exc

RELATION_ARTIFACT = "registry-concept-relations"

def _registries(root: Path) -> dict[Path, dict]:
    single = _safe(root, root / "knowledge/concept-relations.yaml")
    folder = _safe(root, root / "knowledge/concept-relations")
    paths = ([single] if single.exists() else []) + (
        sorted(folder.glob("*.yaml")) if folder.exists() else [])
    if single.exists() and len(paths) > 1:
        raise WriteRefused("both consolidated and partitioned relations exist")
    records = {}
    for path in paths:
        data = yaml.load(_safe(root, path).read_text(encoding="utf-8"), Loader=UniqueKeySafeLoader)
        _schema(root, "concept-relations", data)
        records[path] = data
    return records




@register("ability.context", kind="porcelain", effects=OperationEffects.READ)
def ability_context(ctx: OpContext, req: dict) -> Result:
    """Snapshot-bound ability horizon and focused expansion."""
    root = ctx.root
    try:
        if not 1 <= req["limit"] <= 50:
            raise WriteRefused(
                "ability-context limit must be 1..50",
                site="ability.context.bad-limit",
                prefixed=True,
                exit_code=2,
            )
        brief = req.get("brief", False)
        section = req.get("section")
        if brief and not req["ability_id"]:
            raise WriteRefused(
                "ability-context --brief needs a named ability",
                site="ability.context.brief-needs-id",
                prefixed=True,
                exit_code=2,
            )
        if section and not req["ability_id"]:
            raise WriteRefused(
                "ability-context --section needs a named ability",
                site="ability.context.section-needs-id",
                prefixed=True,
                exit_code=2,
            )
        if brief and section:
            raise WriteRefused(
                "ability-context takes --brief or --section evidence, not both",
                site="ability.context.brief-and-section",
                prefixed=True,
                exit_code=2,
            )
        offset = req.get("offset", 0) or 0
        if offset < 0:
            raise WriteRefused(
                "ability-context offset must be nonnegative",
                site="ability.context.negative-offset",
                prefixed=True,
                exit_code=2,
            )
        if req["ability_id"] and offset and not section:
            raise WriteRefused(
                "ability-context --offset pages the global horizon or "
                "--section evidence, not a focused ability",
                site="ability.context.offset-needs-section",
                prefixed=True,
                exit_code=2,
            )
        if brief and req["limit"] != 12:
            # 12 is the parser default: an explicit window on a single
            # summary is silently meaningless, so it refuses instead.
            raise WriteRefused(
                "ability-context --brief is one summary; page evidence with "
                "--section evidence",
                site="ability.context.brief-with-limit",
                prefixed=True,
                exit_code=2,
            )
        if offset and not req["expected_snapshot"]:
            raise WriteRefused(
                "continuation requires --expected-snapshot from the previous "
                "response",
                site="ability.context.offset-needs-snapshot",
                prefixed=True,
                exit_code=2,
            )
        snapshot = _snapshot(root, req["expected_snapshot"])
        repo = ctx.repo()
        if repo.parse_failures:
            raise WriteRefused(
                "ability-context refuses unreadable canonical records",
                site="ability.context.unreadable-records",
                prefixed=True,
                exit_code=2,
            )
        payload = abilities.ability_context(
            repo, focus=req["ability_id"], limit=req["limit"],
            offset=offset, brief=brief, section=section, snapshot=snapshot)
        if (req["ability_id"] is not None
                and req["ability_id"] not in repo.abilities
                and payload.get("state") == "unmapped"):
            # An unknown identity, not a known-but-unmapped ability.
            # The unmapped shape stays what the UI reads (its decoder
            # tolerates extra keys); the flag and suggestions say this
            # is a mistyped id and where to look next.
            payload["known_identity"] = False
            payload["suggestions"] = suggest(req["ability_id"], repo.abilities)
        result = {"schema_version": 1, "snapshot_id": snapshot,
                  "contract": "ability-context-v1", **payload}
        validate_contract(root, "ability-context.schema.json", result)
        rows = payload.get("abilities", [])
        if "ability" in payload:
            rows = [payload["ability"]]
        for row in rows:
            reasons, codes = row.get("reasons"), row.get("reason_codes")
            if not isinstance(reasons, list) or not isinstance(codes, list) \
                    or len(reasons) != len(codes):
                raise WriteRefused(
                    "ability-context reason_codes must be parallel to reasons",
                    site="ability.context.reasons-not-parallel",
                    prefixed=True,
                    exit_code=2,
                )
        _snapshot(root, snapshot)
        return Result(
            {"schema_version": 1, "snapshot_id": snapshot, **result},

        )
    except (OSError, ValueError) as exc:
        raise WriteRefused(
            str(exc),
            prefixed=True,
            exit_code=2,
        ) from exc


@register("ability.candidate.append", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def ability_candidate_append(ctx: OpContext, req: dict) -> Result:
    """Capture a tentative cross-ability connection; it never grants credit."""
    root = ctx.root
    if current_gateway_request() is None:
        raise WriteRefused(
            "ability candidates require GatewayEnvelopeV2",
            site="ability.candidate.append.gateway-required",
            prefixed=True,
            exit_code=2,
        )
    repo = ctx.repo()
    if (req["from_ability"] not in repo.abilities
            or req["to_ability"] not in repo.abilities
            or req["from_ability"] == req["to_ability"]
            or repo.abilities[req["from_ability"]].get("lifecycle") == "retired"
            or repo.abilities[req["to_ability"]].get("lifecycle") == "retired"):
        raise WriteRefused(
            "candidate endpoints must be two active abilities",
            site="ability.candidate.append.bad-endpoints",
            prefixed=True,
            exit_code=2,
        )
    if not req["source_ref"].startswith(
            ("conversation://", "note://", "project://")):
        raise WriteRefused(
            "candidate source-ref must identify the discovery",
            site="ability.candidate.append.bad-source-ref",
            prefixed=True,
            exit_code=2,
        )
    try:
        abilities.read_ability_candidates(repo)
        path = runtime_path(root, root / "knowledge/ability-candidates.jsonl")
        row = {
            "id": "ability-candidate-" + observations.new_hex(),
            "from": req["from_ability"], "to": req["to_ability"],
            "kind": req["kind"], "carries": req["carries"],
            "changes": req["changes"], "conditions": list(req["condition"]),
            "source_ref": req["source_ref"],
            "created_at": observations.now().astimezone(UTC).isoformat(),
            "state": "candidate",
        }
        validator = load_standalone_validator(
            root / "system/schema/ability-candidate.schema.json",
            format_checker=True,
        )
        errors = sorted(validator.iter_errors(row), key=str)
        if errors:
            raise WriteRefused(
                f"ability candidate: {errors[0].message}",
                site="ability.candidate.append.candidate-schema-refused",
                prefixed=True,
                exit_code=2,
            )
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        new = old + ("\n" if old and not old.endswith("\n") else "")
        new += json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n"
        try:
            expected_revisions = parse_expected_revisions(
                req.get("expected_revision"))
        except ValueError as exc:
            raise WriteRefused(
                str(exc),
                site="ability.candidate.append.bad-expected-revision",
                prefixed=True,
                exit_code=2,
            ) from exc
        return Result(
            {"ok": True, "candidate_id": row["id"]},
            proposal=TransactionProposal(
                capability="ability.candidate.append",
                writes={path: new},
                artifact_ids=["ability-candidates"],
                expected_revisions=expected_revisions,
            ),


        )
    except (OSError, ValueError) as exc:
        raise WriteRefused(
            str(exc),
            prefixed=True,
            exit_code=2,
        ) from exc


@register("atlas.question.save", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def atlas_question_save(ctx: OpContext, req: dict) -> Result:
    """Save or resolve an explicitly authored personal question."""
    root = ctx.root
    question = req["question"]
    if not isinstance(question, dict):
        raise WriteRefused("question must be an object")
    unknown = set(question) - QUESTION_FIELDS
    if unknown:
        raise WriteRefused(
            "question has unknown fields: " + ", ".join(sorted(unknown))
            + f" (accepted: {', '.join(QUESTION_FIELDS_ORDERED)}; "
            + f"{'/'.join(QUESTION_HANDLER_OWNED)} are set by the handler)",
            site="atlas.question.save.unknown-fields",
        )
    if not isinstance(question.get("id"), str):
        raise WriteRefused(
            "question needs a string id",
            site="atlas.question.save.id-not-string",
        )
    if "target" in question and not isinstance(question["target"], dict):
        raise WriteRefused(
            "question target must be an object",
            site="atlas.question.save.target-not-object",
        )
    repo = ctx.repo()
    note_id = question["id"]
    existing = repo.notes.get(note_id)
    if existing:
        if existing.meta.get("role") != "question" or "atlas_question" not in existing.meta:
            raise WriteRefused(
                "this note is not an Atlas question",
                site="atlas.question.save.not-a-question",
            )
        if "target" in question and question["target"] != existing.meta["atlas_question"]["target"]:
            raise WriteRefused(
                "the original question target is preserved",
                site="atlas.question.save.retarget-refused",
            )
        meta, body, path = copy.deepcopy(existing.meta), existing.body, existing.path
    else:
        if not all(key in question for key in ("title", "text", "target")):
            raise WriteRefused(
                "new questions require title, text and target",
                site="atlas.question.save.new-needs-fields",
            )
        meta = {"id": note_id, "type": "note", "role": "question",
                "title": question["title"], "created": observations.today().isoformat(),
                "authorship": "user", "atlas_question": {
                    "state": "open", "target": copy.deepcopy(question["target"])}}
        body = question["text"]
        # Validate id before it can be used as a filename.
        try:
            _schema(root, "note", meta)
        except WriteRefused as exc:
            raise WriteRefused(
                str(exc), site="atlas.question.save.bad-new-note",
            ) from exc
        path = root / "knowledge/notes/questions" / f"{note_id}.md"
        if path.exists():
            raise WriteRefused("question destination already exists")
        target = question["target"]
        concept_ids = target.get("concepts", []) or [target.get("from"), target.get("to")]
        if any(cid not in repo.concepts for cid in concept_ids):
            raise WriteRefused(
                "question target contains an unknown concept",
                site="atlas.question.save.unknown-concept",
            )
        if "from" in target and not any(all(row.get(k) == target[k] for k in ("from", "type", "to")) for row in repo.relations):
            raise WriteRefused(
                "question connection target does not exist",
                site="atlas.question.save.missing-connection",
            )
    _safe(root, path)
    if "title" in question:
        meta["title"] = question["title"]
    if "text" in question:
        if not isinstance(question["text"], str) or not question["text"].strip():
            raise WriteRefused(
                "question text cannot be empty",
                site="atlas.question.save.blank-text",
            )
        body = question["text"]
    for field in ("state", "answer_notes"):
        if field in question:
            meta["atlas_question"][field] = copy.deepcopy(question[field])
    try:
        _schema(root, "note", meta)
    except WriteRefused as exc:
        raise WriteRefused(
            str(exc), site="atlas.question.save.bad-question-fields",
        ) from exc
    for answer in meta["atlas_question"].get("answer_notes", []):
        if answer not in repo.notes or answer == note_id:
            raise WriteRefused(
                "answer note must resolve to another durable note",
                site="atlas.question.save.bad-answer-note",
            )
    try:
        expected_revisions = parse_expected_revisions(req.get("expected_revision"))
    except ValueError as exc:
        raise WriteRefused(
            str(exc), site="atlas.question.save.bad-expected-revision",
        ) from exc
    return Result(
        {"ok": True, "note_id": note_id,
         "note_path": path.relative_to(root).as_posix()},
        proposal=TransactionProposal(
            capability="atlas.question.save",
            writes={path: _render_frontmatter(meta, body)},
            artifact_ids=[note_id],
            expected_revisions=expected_revisions,
        ),


    )


#: The Atlas keeper (ADR-024 §Amendment 2026-11-23): an agent running a
#: bounded job writes relations on this channel, under Aram's standing
#: delegation, and Aram vetoes or pins afterwards in the app.
KEEPER_DELEGATION = "system/contracts/delegations/atlas-keeper.yaml"
_DELEGATION_KEYS = frozenset({
    "schema_version", "delegate", "granted_by", "granted", "expires",
    "status", "capability", "channel", "max_operations",
})


def _keeper_refused(reason: str, site: str) -> WriteRefused:
    return WriteRefused(reason, site=f"concept.relations.change.{site}")


def _keeper_delegation(root: Path) -> tuple[dict, str]:
    """The active delegation and the SHA-256 of its exact bytes, or a refusal.

    Every Keeper receipt records the `system-task` channel, its commit time
    and, from data contract 70 on (2B, CL-31), `metadata.delegation_sha256`:
    the digest of the exact delegation bytes admitted here, so a receipt names
    the policy it ran under even when that policy was an uncommitted edit.
    Older Keeper receipts carry no digest and can be matched to a committed
    delegation by time only.
    """
    path = root / KEEPER_DELEGATION

    def inactive(why: str) -> WriteRefused:
        return _keeper_refused(
            f"the Atlas keeper has no active delegation: {why}", "keeper-delegation")

    if path.is_symlink() or not path.is_file():
        raise inactive(f"{KEEPER_DELEGATION} is missing")
    raw = path.read_bytes()
    try:
        data = yaml.load(raw.decode("utf-8"), Loader=UniqueKeySafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise inactive(f"{KEEPER_DELEGATION} is unreadable ({exc})") from exc
    if (not isinstance(data, dict) or set(data) != _DELEGATION_KEYS
            # Exact-int: a bool or float comparing equal to 1 (True, 1.0)
            # is not the declared version — same bar as max_operations below.
            or type(data["schema_version"]) is not int or data["schema_version"] != 1
            or data["capability"] != "concept.relations.change"
            or data["channel"] != KEEPER_CHANNEL
            or type(data["max_operations"]) is not int
            or not 1 <= data["max_operations"] <= 50
            or type(data["expires"]) is not date
            or type(data["granted"]) is not date):
        raise inactive(f"{KEEPER_DELEGATION} does not have the declared shape")
    if data["status"] != "active":
        raise inactive(f"its status is {data['status']}")
    today = observations.now().date()
    if not data["granted"] <= today <= data["expires"]:
        raise inactive(f"it covers {data['granted']} to {data['expires']}, not {today}")
    return data, "sha256:" + hashlib.sha256(raw).hexdigest()


def _keeper_scope(operations: list, delegation: dict) -> None:
    """Refuse what the keeper may not do; Aram's decisions stay his."""
    if len(operations) > delegation["max_operations"]:
        raise _keeper_refused(
            f"the keeper's delegation allows at most {delegation['max_operations']} "
            "operations per batch", "keeper-scope")
    for operation in operations:
        kind = operation["action"]
        old = operation.get("old") if isinstance(operation.get("old"), dict) else {}
        new = operation.get("new") if isinstance(operation.get("new"), dict) else {}
        if kind == "remove":
            raise _keeper_refused(
                "the keeper retracts a relation with a reason; it never deletes one",
                "keeper-scope")
        if old.get("pinned") is True or old.get("origin") == "aram":
            raise _keeper_refused(
                "relations Aram authored or pinned are his; the keeper may only "
                "report a conflict with them", "keeper-scope")
        if old.get("status") == "vetoed":
            raise _keeper_refused(
                "vetoed relations are Aram's decision; the keeper never revives "
                "or modifies them", "keeper-scope")
        if new.get("pinned") is True or new.get("status") == "vetoed" \
                or new.get("evidence_disputed", False) != old.get("evidence_disputed", False):
            raise _keeper_refused(
                "pinning, vetoing and disputing evidence are Aram's decisions",
                "keeper-scope")
        if new.get("origin", "pilot") != old.get("origin", "pilot"):
            raise _keeper_refused(
                "the keeper writes relations as origin pilot and never changes "
                "a relation's origin", "origin-mismatch")
        if new.get("status", "active") == "active" and not new.get("evidence"):
            raise _keeper_refused(
                "an active keeper relation must cite at least one verified quote "
                "from the course materials", "keeper-evidence")


@register("concept.relations.change", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def concept_relations_change(ctx: OpContext, req: dict) -> Result:
    """Apply only explicitly authored relation operations.

    The app (`ui`) records Aram's own additions as origin `aram`. The Atlas
    keeper (`system-task`) writes only under an active delegation, only with
    verified evidence, never over a pinned or Aram-authored row, and its
    additions are stamped origin `pilot`.
    """
    root = ctx.root
    changes = req["change"]
    if not isinstance(changes, dict) or set(changes) != {"operations"}:
        raise WriteRefused(
            "change must contain only operations",
            site="concept.relations.change.change-not-operations",
        )
    operations = changes["operations"]
    if not isinstance(operations, list) or not 1 <= len(operations) <= 50:
        raise WriteRefused(
            "supply between 1 and 50 explicit operations",
            site="concept.relations.change.empty-operations",
        )
    request = current_gateway_request()
    channel = request.channel if request is not None else None
    metadata: dict | None = None
    if channel == KEEPER_CHANNEL:
        if request is None or request.ingress != INGRESS_KEEPER:
            raise WriteRefused("use the managed Atlas Keeper launch")
        delegation, delegation_sha256 = _keeper_delegation(root)
        metadata = {"delegation_sha256": delegation_sha256}
        for operation in operations:
            if not isinstance(operation, dict) or not isinstance(operation.get("action"), str):
                break  # the per-operation checks below refuse it precisely
        else:
            _keeper_scope(operations, delegation)
    registries = _registries(root)
    repo = ctx.repo()
    from learning_os.domain.relations import is_decorated

    def _stamped(new_row: dict) -> dict:
        """An added row with its author recorded (who made it, not who kept it)."""
        author = {"ui": "aram", KEEPER_CHANNEL: "pilot"}.get(channel)
        if author is None:
            return copy.deepcopy(new_row)
        if new_row.get("origin", author) != author:
            raise _keeper_refused(
                f"a relation added through {channel} is recorded as origin {author}",
                "origin-mismatch")
        return {**copy.deepcopy(new_row), "origin": author}

    def _check_evidence(row: dict) -> None:
        # Known source + current digest + the quote verbatim on the pinned
        # page, through the existing span machinery (plan step 6).
        from learning_os.store.practice import verified_binding

        for binding in row.get("evidence") or []:
            problem = verified_binding(repo, binding)
            if problem:
                raise WriteRefused(
                    problem,
                    site="concept.relations.change.evidence-refused",
                )

    def _expected_revisions() -> dict[str, int]:
        try:
            return parse_expected_revisions(req.get("expected_revision"))
        except ValueError as exc:
            raise WriteRefused(
                str(exc), site="concept.relations.change.bad-expected-revision",
            ) from exc

    changed = set()
    for operation in operations:
        if not isinstance(operation, dict):
            raise WriteRefused(
                "operation must be an object",
                site="concept.relations.change.operation-not-object",
            )
        kind = operation.get("action")
        required = {"add": {"action", "new"}, "replace": {"action", "old", "new"},
                    "remove": {"action", "old"}}.get(kind)
        if required is None or set(operation) != required:
            raise WriteRefused(
                "expected exact add, replace, or remove operation",
                site="concept.relations.change.inexact-operation",
            )
        operation = copy.deepcopy(operation)
        candidate_new = operation.get("new")
        if (isinstance(candidate_new, dict)
                and candidate_new.get("status") == "vetoed"
                and ("status_reason" not in candidate_new
                     or (isinstance(candidate_new.get("status_reason"), str)
                         and not candidate_new["status_reason"].strip()))):
            operation["new"] = {**candidate_new, "status_reason": "rejected by Aram"}
        for key in ("old", "new"):
            if key in operation:
                try:
                    _schema(root, "concept-relations", {"relations": [operation[key]]})
                except WriteRefused as exc:
                    raise WriteRefused(
                        str(exc),
                        site="concept.relations.change.bad-relation-row",
                    ) from exc
        if "new" in operation:
            _check_evidence(operation["new"])
            new_row = operation["new"]
            if new_row.get("status") == "retracted":
                reason = str(new_row.get("status_reason", ""))
                if not reason.strip() or len(reason.strip()) > 400:
                    raise WriteRefused(
                        "retract/veto requires a 1-400 character reason",
                        site="concept.relations.change.reason-required",
                    )
        if "old" in operation:
            matches = [(path, i) for path, data in registries.items()
                       for i, row in enumerate(data["relations"]) if row == operation["old"]]
            if len(matches) != 1:
                raise WriteRefused(
                    "the exact previous relation no longer exists uniquely; reload and review",
                    site="concept.relations.change.old-not-found",
                )
            path, index = matches[0]
            old_row = operation["old"]
            if old_row.get("pinned"):
                unpin = (kind == "replace"
                         and {**operation["new"]} == {**old_row, "pinned": False})
                if not unpin:
                    raise WriteRefused(
                        "a pinned relation only accepts an exact unpin toggle",
                        site="concept.relations.change.pinned-row",
                    )
            if kind == "remove" and is_decorated(old_row):
                raise WriteRefused(
                    "decorated relations are retracted, not hard-deleted",
                    site="concept.relations.change.decorated-remove",
                )
            if (kind == "replace" and old_row.get("status") == "vetoed"
                    and operation["new"].get("status", "active") == "active"):
                old_sources = {b.get("source_id")
                               for b in old_row.get("evidence") or []}
                fresh = [b for b in operation["new"].get("evidence") or []
                         if b.get("source_id") not in old_sources]
                if not fresh:
                    raise WriteRefused(
                        "restoring a vetoed relation requires fresh evidence "
                        "from a previously unused registered source",
                        site="concept.relations.change.restore-needs-fresh-evidence",
                    )
            if kind == "remove":
                registries[path]["relations"].pop(index)
            else:
                registries[path]["relations"][index] = copy.deepcopy(operation["new"])
        else:
            stamped = _stamped(operation["new"])
            identity = (stamped.get("from"), stamped.get("type"), stamped.get("to"))
            existing = next(
                (row for data in registries.values() for row in data["relations"]
                 if (row.get("from"), row.get("type"), row.get("to")) == identity),
                None,
            )
            if existing is not None:
                _expected_revisions()
                status = existing.get("status", "active")
                if status == "vetoed":
                    hint = "restore it with fresh evidence from an unused registered source via replace"
                elif status == "retracted":
                    hint = "restore or update it via replace"
                else:
                    hint = "update it via replace"
                raise WriteRefused(
                    f"relation ({identity[0]}, {identity[1]}, {identity[2]}) already exists "
                    f"with status {status}; {hint} instead of add",
                    site="concept.relations.change.identity-exists",
                )
            single = root / "knowledge/concept-relations.yaml"
            path = single if single in registries else root / "knowledge/concept-relations/atlas.yaml"
            _safe(root, path)
            registries.setdefault(path, {"relations": []})["relations"].append(stamped)
        changed.add(path)
    writes = {path: yaml.safe_dump(registries[path], sort_keys=False, allow_unicode=True)
              for path in changed}
    # Existing validator rejects duplicates, unknown endpoints/sources and prerequisite cycles.
    expected_revisions = _expected_revisions()
    def relation_name(row: object) -> str | None:
        if not isinstance(row, dict):
            return None
        if not all(isinstance(row.get(key), str) and row.get(key)
                   for key in ("from", "type", "to")):
            return None
        return f"{row['from']}.{row['type']}.{row['to']}"
    touched = sorted({
        name for operation in operations
        if isinstance(operation, dict)
        for key in ("old", "new")
        if (name := relation_name(operation.get(key))) is not None
    })
    created = sorted({
        name for operation in operations
        if isinstance(operation, dict) and operation.get("action") == "add"
        and (name := relation_name(operation.get("new"))) is not None
    })
    metadata = dict(metadata or {})
    if created:
        metadata["created_ids"] = created
    if touched:
        metadata["updated_ids"] = touched
    metadata = metadata or None
    return Result(
        {"ok": True, "operation_count": len(operations)},
        proposal=TransactionProposal(
            capability="concept.relations.change",
            writes=writes,
            artifact_ids=[RELATION_ARTIFACT],
            expected_revisions=expected_revisions,
            metadata=metadata,
        ),


    )


@register("atlas.context", kind="porcelain", effects=OperationEffects.READ)
def atlas_context(ctx: OpContext, req: dict) -> Result:
    """Read connection editor guards and personal questions for one concept."""
    root = ctx.root
    snapshot = _snapshot(root, req.get("expected_snapshot"))
    repo = ctx.repo()
    if req["concept_id"] not in repo.concepts:
        complaint = with_suggestions(
            f"unknown concept: {req['concept_id']}",
            req["concept_id"], repo.concepts)
        raise NotFound(
            "concept", req["concept_id"], repo.concepts,
            message=complaint,
            site="atlas.context.unknown-concept",
        )
    # This is a scoped editor read, not another full-manifest endpoint.
    rows = [copy.deepcopy(row) for data in _registries(root).values()
            for row in data["relations"]
            if req["concept_id"] in (row["from"], row["to"])]
    questions = []
    for note in repo.notes.values():
        question = note.meta.get("atlas_question")
        if not isinstance(question, dict):
            continue
        target = question["target"]
        ids = target.get("concepts", []) or [target.get("from"), target.get("to")]
        if req["concept_id"] in ids:
            questions.append({"id": note.id, "title": note.meta["title"],
                              "path": note.path.relative_to(root).as_posix(),
                              "revision": artifact_revision(root, note.id),
                              **copy.deepcopy(question)})
    if _snapshot(root) != snapshot:
        raise WriteRefused(
            "snapshot changed while reading Atlas",
            site="atlas.context.snapshot-changed",
        )
    return Result(
        {"schema_version": 1, "snapshot_id": snapshot,
         "relation_revision": artifact_revision(root, RELATION_ARTIFACT),
         "relations": rows, "questions": questions},

    )


CONCEPT_ARTIFACT = "registry-concepts"
MAX_CONCEPT_BATCH = 20
_CONCEPT_CREATE_FIELDS_ORDERED = (
    "id",
    "label",
    "aliases",
    "description",
    "domain_hints",
    "description_evidence",
)
_CONCEPT_CREATE_FIELDS = frozenset(_CONCEPT_CREATE_FIELDS_ORDERED)
_CONCEPT_CREATE_DISALLOWED = frozenset({"deprecated", "replaced_by"})


def _norm_term(value: str) -> str:
    return value.strip().casefold()


def _concept_identity_index(repo) -> dict[str, tuple[str, str]]:
    """Map normalized existing labels and aliases to their owning concept id."""
    terms: dict[str, tuple[str, str]] = {}
    for cid in sorted(repo.concepts):
        concept = repo.concepts[cid]
        label = concept.get("label")
        if isinstance(label, str) and label.strip():
            terms.setdefault(_norm_term(label), (cid, label))
        for alias in concept.get("aliases") or []:
            if isinstance(alias, str) and alias.strip():
                terms.setdefault(_norm_term(alias), (cid, alias))
    return terms


def _validate_concept_create_record(
    root: Path,
    repo,
    item: object,
    position: int,
    seen_ids: set[str],
    existing_terms: dict[str, tuple[str, str]],
    batch_terms: dict[str, tuple[str, str]],
    prospective_ids: set[str],
) -> dict[str, object]:
    """Validate one new concept row against schema, evidence and uniqueness."""
    if not isinstance(item, dict):
        raise WriteRefused(f"concept[{position}]: record must be an object")
    disallowed = sorted(_CONCEPT_CREATE_DISALLOWED & set(item))
    if disallowed:
        raise WriteRefused(
            f"concept[{position}]: disallowed field(s) at create: {', '.join(disallowed)}"
        )
    extra = sorted(set(item) - _CONCEPT_CREATE_FIELDS)
    if extra:
        raise WriteRefused(
            f"concept[{position}]: unsupported field(s): {', '.join(extra)}"
        )
    cid = item.get("id")
    if not isinstance(cid, str) or not cid.strip():
        raise WriteRefused(f"concept[{position}]: 'id' must be a non-empty string")
    label = item.get("label")
    if not isinstance(label, str) or not label.strip():
        raise WriteRefused(f"{cid}: 'label' must be a non-empty string")

    record: dict[str, object] = {}
    for field in _CONCEPT_CREATE_FIELDS_ORDERED:
        if field in item and (field in {"id", "label"} or item[field] is not None):
            record[field] = copy.deepcopy(item[field])

    aliases = record.get("aliases")
    if aliases is not None:
        if not isinstance(aliases, list) or any(
            not isinstance(a, str) or not a.strip() for a in aliases
        ):
            raise WriteRefused(f"{cid}: 'aliases' must be a list of non-empty strings")

    _schema(root, "concepts", {"concepts": [record]})

    if cid in repo.concepts:
        raise WriteRefused(f"{cid}: concept id already exists")
    if cid in seen_ids:
        raise WriteRefused(f"{cid}: duplicate concept id in batch")
    # The validator warns ID-SUFFIX on a suffixed id whose base is absent;
    # refusing here keeps a create from adding a new warning signature.
    suffix = SUFFIX_RE.match(cid)
    if suffix is not None and suffix.group("base") not in prospective_ids:
        raise WriteRefused(
            f"{cid}: numeric suffix needs its base '{suffix.group('base')}' "
            "in the registry or this batch (suffixes are collision-only)"
        )

    own_terms: dict[str, str] = {_norm_term(label): label}
    for alias in (record.get("aliases") or []):  # type: ignore[union-attr]
        own_terms.setdefault(_norm_term(alias), alias)
    for norm_val, raw_term in own_terms.items():
        if norm_val in existing_terms:
            holder, holder_raw = existing_terms[norm_val]
            raise WriteRefused(
                f"{cid}: label or alias {raw_term!r} collides with existing "
                f"concept '{holder}' ({holder_raw!r})"
            )
        if norm_val in batch_terms:
            holder, holder_raw = batch_terms[norm_val]
            raise WriteRefused(
                f"{cid}: label or alias {raw_term!r} collides with "
                f"'{holder}' in this batch ({holder_raw!r})"
            )

    from learning_os.store.practice import verified_binding

    for binding in (record.get("description_evidence") or []):  # type: ignore[union-attr]
        problem = verified_binding(repo, binding)
        if problem:
            raise WriteRefused(f"{cid}: {problem}")

    seen_ids.add(cid)
    for norm_val, raw_term in own_terms.items():
        batch_terms[norm_val] = (cid, raw_term)
    return record


def _render_consolidated_concepts(
    root: Path,
    consolidated: Path,
    raw: str,
    records: list[dict[str, object]],
) -> str:
    """Append or insert concept records into consolidated YAML safely."""
    rel = consolidated.relative_to(root).as_posix()
    try:
        doc = yaml.load(raw, Loader=UniqueKeySafeLoader)
        tree = yaml.compose(raw)
    except yaml.YAMLError as exc:
        raise WriteRefused(f"cannot parse {rel}: {exc}") from exc
    if (
        not isinstance(doc, dict)
        or set(doc) != {"concepts"}
        or not isinstance(doc["concepts"], list)
    ):
        raise WriteRefused(f"{rel} must be a mapping with a single 'concepts' list")
    if not isinstance(tree, yaml.MappingNode):
        raise WriteRefused(f"{rel} must be a YAML mapping")
    concepts_node = next(
        (
            val
            for key, val in tree.value
            if isinstance(key, yaml.ScalarNode) and key.value == "concepts"
        ),
        None,
    )
    if not isinstance(concepts_node, yaml.SequenceNode):
        raise WriteRefused(f"{rel} 'concepts' value must be a YAML sequence")

    rendered = _dump_yaml({"concepts": records})
    if not rendered.startswith("concepts:\n"):
        raise WriteRefused(f"unexpected rendered YAML header for {rel}")
    block = rendered[len("concepts:\n"):]

    existing = doc["concepts"]
    if existing:
        if concepts_node.flow_style:
            raise WriteRefused(
                f"{rel} uses inline flow sequence layout; block sequence required"
            )
        first_line_no = concepts_node.value[0].start_mark.line
        raw_lines = raw.splitlines()
        if first_line_no >= len(raw_lines):
            raise WriteRefused(f"{rel}: unsupported concepts sequence layout")
        first_line = raw_lines[first_line_no]
        stripped_leading = first_line.lstrip(" ")
        if not stripped_leading.startswith("-"):
            raise WriteRefused(
                f"{rel}: unsupported concepts sequence item layout (expected block '-' item)"
            )
        indent = len(first_line) - len(stripped_leading)
        if indent > 0:
            pad = " " * indent
            block = "".join(
                (pad + line if line.strip() else line)
                for line in block.splitlines(keepends=True)
            )
        prefix = raw if raw.endswith("\n") else raw + "\n"
        updated = prefix + block
    else:
        before_node = raw[:concepts_node.start_mark.index].rstrip(" \t")
        after_node = raw[concepts_node.end_mark.index:]
        if after_node.strip() == "":
            updated = before_node + "\n" + block
        else:
            updated = before_node + "\n" + block + after_node.lstrip(" \t")

    try:
        parsed = yaml.load(updated, Loader=UniqueKeySafeLoader)
    except yaml.YAMLError as exc:
        raise WriteRefused(f"{rel}: updated YAML failed parse-back check: {exc}") from exc
    if parsed != {"concepts": [*existing, *records]}:
        raise WriteRefused(f"{rel}: updated YAML failed parse-back equality check")
    if existing and not updated.startswith(raw):
        raise WriteRefused(f"{rel}: byte-preservation check failed")
    return updated


def _plan_concept_create(root: Path, repo, data: object) -> dict[str, object]:
    """Validate a concept creation batch and render diff, writes and guards."""
    if not isinstance(data, dict) or set(data) != {"concepts"}:
        raise WriteRefused(
            "concept creation payload must be an object with only a 'concepts' list"
        )
    items = data.get("concepts")
    if not isinstance(items, list) or not items:
        raise WriteRefused("concept creation payload needs a non-empty 'concepts' list")
    if len(items) > MAX_CONCEPT_BATCH:
        raise WriteRefused(
            f"batch of {len(items)} exceeds the {MAX_CONCEPT_BATCH}-record bound "
            "(one transaction and one receipt stay reviewable)"
        )

    existing_terms = _concept_identity_index(repo)
    seen_ids: set[str] = set()
    batch_terms: dict[str, tuple[str, str]] = {}
    prospective_ids = set(repo.concepts) | {
        item["id"] for item in items
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    records = [
        _validate_concept_create_record(
            root, repo, item, position, seen_ids, existing_terms, batch_terms,
            prospective_ids,
        )
        for position, item in enumerate(items)
    ]

    consolidated = _safe(root, root / "knowledge/concepts.yaml")
    part_dir = root / "knowledge/concepts"
    if part_dir.exists():
        _safe(root, part_dir)

    writes: dict[Path, str] = {}
    record_paths: list[str] = []
    if consolidated.exists():
        rel = consolidated.relative_to(root).as_posix()
        # Decode the bytes themselves: read_text() translates CRLF to LF, so
        # the byte-preservation check would pass on text the file never held.
        try:
            raw = consolidated.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise WriteRefused(f"cannot read {rel}: {exc}") from exc
        if "\r" in raw:
            raise WriteRefused(
                f"{rel}: CR or CRLF line endings are not supported; convert the "
                "file to LF line endings before creating concepts"
            )
        writes[consolidated] = _render_consolidated_concepts(root, consolidated, raw, records)
        record_paths = [rel] * len(records)
    else:
        for rec in records:
            cid = str(rec["id"])
            dest = _safe(root, part_dir / f"{cid}.yaml")
            if dest.exists():
                raise WriteRefused(
                    f"{cid}: partition file already exists at {dest.relative_to(root)}"
                )
            content = _dump_yaml({"concepts": [rec]})
            if yaml.load(content, Loader=UniqueKeySafeLoader) != {"concepts": [rec]}:
                raise WriteRefused(f"{cid}: partitioned YAML failed parse-back equality check")
            writes[dest] = content
            record_paths.append(dest.relative_to(root).as_posix())

    diff: list[dict[str, object]] = [
        {
            "id": rec["id"],
            "label": rec["label"],
            "path": rel,
            "record": rec,
        }
        for rec, rel in zip(records, record_paths, strict=True)
    ]
    return {
        "diff": diff,
        "diff_sha256": _canonical_diff_sha256(diff),
        "writes": writes,
        "paths": sorted(set(record_paths)),
        "artifact_ids": [CONCEPT_ARTIFACT],
        "expected_revisions": {CONCEPT_ARTIFACT: artifact_revision(root, CONCEPT_ARTIFACT)},
        "created": [str(rec["id"]) for rec in records],
    }


def _nearest_to_new(root: Path, repo, diff: object) -> dict[str, list[str]]:
    """For each new topic the topics it may already be, each with its meaning."""
    rows = diff if isinstance(diff, list) else []
    index = build_topic_index(repo.concepts)
    asked = [names(row["record"]) for row in rows]
    near = nearest_topics(root, [(label, *others) for label, _, others in asked], index)
    return {
        str(row["id"]): [
            f"{index.concepts[cid][0]} ({cid}): "
            + cut(str(repo.concepts[cid].get("description") or "no meaning yet"), 120)
            for cid in found
        ]
        for row, found in zip(rows, near, strict=True)
    }


@register("concept.create", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def concept_create(ctx: OpContext, req: dict) -> Result:
    """Create 1 to 20 new concept definitions in the concept registry, atomically."""
    root = ctx.root
    repo = ctx.repo()
    try:
        data = _input_record(req, "concept records")
        plan = _plan_concept_create(root, repo, data)
    except WriteRefused as exc:
        message = str(exc)
        raise WriteRefused(
            message,
            site="concept.create.bad-records",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        ) from exc
    if req.get("check") is True:
        return _diff_check_result(
            plan,
            expected_snapshot=ctx.snapshot_id(),
            extra={"paths": plan["paths"], "nearest": _nearest_to_new(root, repo, plan["diff"])},
        )
    if not req.get("approve"):
        message = "concept creation requires explicit approval"
        raise WriteRefused(
            message,
            site="concept.create.needs-approval",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        )
    _require_gateway_v2()
    expected_revisions = _apply_diff_revisions(
        ctx, req, plan,
        mismatch_message="concept creation diff changed since check; re-run --check",
    )
    return Result(
        {"ok": True, "created": plan["created"]},
        proposal=TransactionProposal(
            capability="concept.create",
            writes=plan["writes"],  # type: ignore[arg-type]
            artifact_ids=(CONCEPT_ARTIFACT,),
            expected_revisions=expected_revisions,
        ),
    )


_CONCEPT_ID_RE = re.compile(r"^concept-[a-z0-9]+(?:-[a-z0-9]+)*$")
_CONCEPT_TOPIC_REVISE_FIELDS = frozenset({
    "id", "add", "remove", "primary",
    "label", "description", "first_name", "add_names", "remove_names",
})


def _node_content_end(node: yaml.Node) -> int:
    """Byte/character index right after the last content token inside *node*."""
    if isinstance(node, yaml.ScalarNode):
        return node.end_mark.index
    if isinstance(node, yaml.SequenceNode):
        if node.flow_style or not node.value:
            return node.end_mark.index
        return _node_content_end(node.value[-1])
    if isinstance(node, yaml.MappingNode):
        if node.flow_style or not node.value:
            return node.end_mark.index
        return _node_content_end(node.value[-1][1])
    return node.end_mark.index


def _line_start(raw: str, idx: int) -> int:
    nl = raw.rfind("\n", 0, idx)
    return 0 if nl == -1 else nl + 1


def _line_end(raw: str, idx: int) -> int:
    if idx > 0 and raw[idx - 1] == "\n":
        return idx
    nl = raw.find("\n", idx)
    return len(raw) if nl == -1 else nl + 1


def _render_field_block(field: str, value: object, indent: int) -> str:
    rendered = _dump_yaml({field: value})
    pad = " " * indent
    return "".join(
        (pad + line if line.strip() else line)
        for line in rendered.splitlines(keepends=True)
    )


def _concept_field_edit(
    rel: str, cid: str, raw: str, item_node: yaml.MappingNode, field: str,
    before: object, after: object,
) -> tuple[tuple[int, int, str] | None, str]:
    """One in-place edit for a field that exists, or the block to append for one that does not."""
    key_indent = item_node.value[0][0].start_mark.column
    index = next(
        (idx for idx, (key, _val) in enumerate(item_node.value)
         if isinstance(key, yaml.ScalarNode) and key.value == field),
        None,
    )
    if index is None:
        return None, _render_field_block(field, after, key_indent) if after else ""
    key_node, val_node = item_node.value[index]
    k_start = key_node.start_mark.index
    l_start = _line_start(raw, k_start)
    val_end = _line_end(raw, _node_content_end(val_node))
    if raw[l_start:k_start].strip() == "":
        start, end = l_start, val_end
        replacement = _render_field_block(field, after, key_indent) if after else ""
    elif after:
        # The field is the first key on the `- ` sequence-item line.
        start, end = k_start, val_end
        replacement = _render_field_block(field, after, key_indent)[key_indent:]
    else:
        if index + 1 >= len(item_node.value):
            raise WriteRefused(f"{rel}: cannot remove sole '{field}' key from concept '{cid}'")
        start, end = k_start, item_node.value[index + 1][0].start_mark.index
        replacement = ""
    # C2: fail closed rather than silently stripping an authored YAML comment.
    # A '#' that belongs to the value itself is content, not a comment.
    if raw[start:end].count("#") > str(before).count("#"):
        raise WriteRefused(
            f"{rel}: concept '{cid}' contains comments inside its '{field}' block; "
            "refusing automatic rewrite so authored comments are not lost"
        )
    return (start, end, replacement), ""


def _edit_concept_fields_in_yaml(
    root: Path,
    destination: Path,
    raw: str,
    updates: dict[str, dict[str, object]],
) -> str:
    """Update only the named fields of targeted concepts in place, preserving comments & layout."""
    rel = destination.relative_to(root).as_posix()
    if "\r" in raw:
        raise WriteRefused(
            f"{rel}: CR or CRLF line endings are not supported; convert the "
            "file to LF line endings before revising concept topics"
        )
    try:
        doc = yaml.load(raw, Loader=UniqueKeySafeLoader)
        tree = yaml.compose(raw)
    except yaml.YAMLError as exc:
        raise WriteRefused(f"cannot parse {rel}: {exc}") from exc
    if (
        not isinstance(doc, dict)
        or set(doc) != {"concepts"}
        or not isinstance(doc["concepts"], list)
    ):
        raise WriteRefused(f"{rel} must be a mapping with a single 'concepts' list")
    if not isinstance(tree, yaml.MappingNode):
        raise WriteRefused(f"{rel} must be a YAML mapping")
    concepts_node = next(
        (
            val
            for key, val in tree.value
            if isinstance(key, yaml.ScalarNode) and key.value == "concepts"
        ),
        None,
    )
    if not isinstance(concepts_node, yaml.SequenceNode) or concepts_node.flow_style:
        raise WriteRefused(
            f"{rel}: 'concepts' must be a block YAML sequence (flow sequences are refused)"
        )
    if len(concepts_node.value) != len(doc["concepts"]):
        raise WriteRefused(f"{rel}: parsed concept count does not match YAML AST")

    expected_concepts = copy.deepcopy(doc["concepts"])
    edits: list[tuple[int, int, str]] = []
    matched: set[str] = set()

    for item_data, item_node in zip(expected_concepts, concepts_node.value, strict=True):
        if not isinstance(item_data, dict):
            continue
        cid = item_data.get("id")
        if not isinstance(cid, str) or cid not in updates:
            continue
        if cid in matched:
            raise WriteRefused(f"{rel}: concept '{cid}' appears more than once on disk")
        matched.add(cid)

        if (
            not isinstance(item_node, yaml.MappingNode)
            or item_node.flow_style
            or not item_node.value
        ):
            raise WriteRefused(
                f"{rel}: concept '{cid}' must be a block YAML mapping to revise it in place"
            )
        appended = ""
        for field, after in updates[cid].items():
            before = item_data.get(field)
            if after:
                item_data[field] = copy.deepcopy(after)
            else:
                item_data.pop(field, None)
            edit, new_block = _concept_field_edit(rel, cid, raw, item_node, field, before, after)
            appended += new_block
            if edit is not None:
                edits.append(edit)
        if appended:
            insert_at = _line_end(raw, _node_content_end(item_node))
            prefix = "" if (insert_at == 0 or raw[insert_at - 1] == "\n") else "\n"
            edits.append((insert_at, insert_at, prefix + appended))

    absent = sorted(set(updates) - matched)
    if absent:
        raise WriteRefused(
            f"{rel}: target concept(s) missing on disk: {', '.join(absent)}"
        )

    edits.sort(key=lambda e: (e[0], e[1]), reverse=True)
    updated = raw
    prev_start = len(raw) + 1
    for start, end, replacement in edits:
        if end > prev_start:
            raise WriteRefused(f"{rel}: overlapping YAML edit spans refused")
        updated = updated[:start] + replacement + updated[end:]
        prev_start = start

    try:
        parsed = yaml.load(updated, Loader=UniqueKeySafeLoader)
    except yaml.YAMLError as exc:
        raise WriteRefused(f"{rel}: updated YAML failed parse-back check: {exc}") from exc
    if parsed != {"concepts": expected_concepts}:
        raise WriteRefused(f"{rel}: updated YAML failed parse-back equality check")
    return updated


def _plan_concept_words(
    cid: str, item: dict, known: dict,
) -> tuple[dict[str, object], dict[str, object], list[str]]:
    """Label, meaning and names of one row: new field values, diff entries, and the names it adds.

    Names change by naming what comes first, what is added and what is removed,
    like the topics beside them, so no search word can get lost unnoticed. For
    the same reason a new label keeps the old one as a name.
    """
    fields: dict[str, object] = {}
    shown: dict[str, object] = {}
    added: list[str] = []
    text = item.get("description")
    if text is not None:
        if not isinstance(text, str) or not text.strip() or text != " ".join(text.split()):
            raise WriteRefused(f"{cid}: 'description' must be one non-empty line of text")
        if text == known.get("description"):
            raise WriteRefused(f"{cid}: this is already its description")
        fields["description"] = text
        shown |= {"description_before": known.get("description"), "description_after": text}

    label, first = item.get("label"), item.get("first_name")
    add, remove = item.get("add_names"), item.get("remove_names")
    if label is None and first is None and add is None and remove is None:
        return fields, shown, added
    for name in [one for one in (label, first) if one is not None] + list(add or []) + list(remove or []):
        if not isinstance(name, str) or not name.strip() or name != " ".join(name.split()):
            raise WriteRefused(f"{cid}: every name must be one non-empty line of text")
    before = [name for name in known.get("aliases") or []]
    names = list(before)
    if label is not None:
        old = str(known.get("label"))
        if label == old:
            raise WriteRefused(f"{cid}: this is already its label")
        fields["label"] = label
        shown |= {"label_before": old, "label_after": label}
        added.append(label)
        if _norm_term(old) not in {_norm_term(name) for name in [label, *names]}:
            names.append(old)
    for name in remove or []:
        if name not in names:
            raise WriteRefused(f"{cid}: '{name}' is not one of its names: {', '.join(before) or 'none'}")
        names.remove(name)
    for name in add or []:
        if _norm_term(name) in {_norm_term(have) for have in names}:
            raise WriteRefused(f"{cid}: '{name}' is one of its names already")
        names.append(name)
        added.append(name)
    if first is not None:
        rest = [have for have in names if _norm_term(have) != _norm_term(first)]  # a new spelling replaces the old one
        if rest == names:
            added.append(first)
        names = [first, *rest]
    if names != before:
        fields["aliases"] = names
        shown |= {"names_before": before, "names_after": names}
    elif label is None:
        raise WriteRefused(f"{cid}: no change to its names")
    return fields, shown, added


def _refuse_taken_names(
    repo, updates: dict[str, dict[str, object]], added: dict[str, list[str]],
) -> None:
    """A name leads to one topic. Checked on the state after the whole batch."""
    holders: dict[str, set[str]] = {}
    for cid, concept in repo.concepts.items():
        new = updates.get(cid, {})
        names = new.get("aliases", concept.get("aliases") or [])
        for name in [new.get("label", concept.get("label")), *names]:  # type: ignore[misc]
            if isinstance(name, str) and name.strip():
                holders.setdefault(_norm_term(name), set()).add(cid)
    for cid, names in added.items():
        for name in names:
            others = holders.get(_norm_term(name), set()) - {cid}
            if others:
                raise WriteRefused(
                    f"{cid}: '{name}' already leads to {min(others)}; remove it there first"
                )


def _plan_concept_topic_one(
    root: Path,
    repo,
    item: object,
    position: int,
) -> tuple[str, dict[str, object], dict[str, object], Path, list[str]]:
    """Validate one concept's delta row and compute its updated fields."""
    if not isinstance(item, dict):
        raise WriteRefused(f"record {position}: must be an object")
    cid = item.get("id")
    if not isinstance(cid, str) or not cid or not _CONCEPT_ID_RE.match(cid):
        raise WriteRefused(f"record {position}: 'id' must match concept-<slug>")
    extra = sorted(set(item) - _CONCEPT_TOPIC_REVISE_FIELDS)
    if extra:
        raise WriteRefused(f"{cid}: unsupported field(s): {', '.join(extra)}")
    known = repo.concepts.get(cid)
    if known is None:
        raise WriteRefused(f"{cid}: unknown concept id")

    raw_add = item.get("add")
    raw_remove = item.get("remove")
    raw_primary = item.get("primary")
    add_list = [] if raw_add is None else raw_add
    remove_list = [] if raw_remove is None else raw_remove
    if not isinstance(add_list, list) or any(
        not isinstance(tid, str) or not tid for tid in add_list
    ):
        raise WriteRefused(f"{cid}: 'add' must be a list of topic ids")
    if not isinstance(remove_list, list) or any(
        not isinstance(tid, str) or not tid for tid in remove_list
    ):
        raise WriteRefused(f"{cid}: 'remove' must be a list of topic ids")
    if raw_primary is not None and (not isinstance(raw_primary, str) or not raw_primary):
        raise WriteRefused(f"{cid}: 'primary' must be a non-empty topic id")
    words, words_shown, names_added = _plan_concept_words(cid, item, known)
    if not add_list and not remove_list and raw_primary is None and not words:
        raise WriteRefused(
            f"{cid}: at least one of 'add', 'remove', 'primary', 'label', 'description', "
            "'first_name', 'add_names' or 'remove_names' is required"
        )
    if len(set(add_list)) != len(add_list):
        raise WriteRefused(f"{cid}: 'add' contains duplicate topic ids")
    if len(set(remove_list)) != len(remove_list):
        raise WriteRefused(f"{cid}: 'remove' contains duplicate topic ids")

    overlap = sorted(set(add_list) & set(remove_list))
    if overlap:
        raise WriteRefused(
            f"{cid}: topic(s) cannot be both added and removed: {', '.join(overlap)}"
        )
    referenced_topics = [*add_list, *remove_list]
    if raw_primary is not None:
        referenced_topics.append(raw_primary)
    unknown_topics = sorted({tid for tid in referenced_topics if tid not in repo.topics})
    if unknown_topics:
        raise WriteRefused(
            f"{cid}: unknown topic id(s): {', '.join(unknown_topics)}"
        )

    raw_existing = known.get("topics")
    if raw_existing is not None and (
        not isinstance(raw_existing, list)
        or any(not isinstance(tid, str) for tid in raw_existing)
    ):
        raise WriteRefused(f"{cid}: existing 'topics' is not a list of topic ids")
    before = list(raw_existing or [])
    before_set = set(before)

    already = [tid for tid in add_list if tid in before_set]
    if already:
        raise WriteRefused(
            f"{cid}: topic(s) already assigned: {', '.join(already)}"
        )
    missing = [tid for tid in remove_list if tid not in before_set]
    if missing:
        raise WriteRefused(
            f"{cid}: topic(s) not currently assigned: {', '.join(missing)}"
        )

    remove_set = set(remove_list)
    after = [tid for tid in before if tid not in remove_set] + list(add_list)

    # C1: allow atomic primary-topic promotion without dropping memberships.
    if raw_primary is not None:
        if raw_primary not in after:
            raise WriteRefused(
                f"{cid}: 'primary' topic '{raw_primary}' must be in the resulting topic memberships"
            )
        after = [raw_primary] + [tid for tid in after if tid != raw_primary]
        if after == before:
            raise WriteRefused(
                f"{cid}: no change to topics ('{raw_primary}' is already the primary topic)"
            )

    updates: dict[str, object] = dict(words)
    if after != before:
        updates["topics"] = after
    record = copy.deepcopy(known)
    for field, value in updates.items():
        if value:
            record[field] = value
        else:
            record.pop(field, None)
    _schema(root, "concepts", {"concepts": [record]})

    origin = repo.concept_origins.get(cid)
    destination = _safe(
        root,
        Path(origin) if origin else root / "knowledge" / "concepts.yaml",
    )
    rel = destination.relative_to(root).as_posix()
    diff_row: dict[str, object] = {
        "id": cid,
        "path": rel,
        "before": before,
        "after": after,
        "added": list(add_list),
        "removed": list(remove_list),
    }
    if raw_primary is not None:
        diff_row["primary"] = raw_primary
    diff_row |= words_shown
    return cid, updates, diff_row, destination, names_added


def _plan_concept_topics_revise(root: Path, repo, data: object) -> dict[str, object]:
    """Validate a concept topic revision batch and render in-place file writes."""
    if not isinstance(data, dict) or set(data) != {"records"}:
        raise WriteRefused(
            "concept topic revision payload must be an object with only a 'records' list"
        )
    items = data.get("records")
    if not isinstance(items, list) or not items:
        raise WriteRefused(
            "concept topic revision payload needs a non-empty 'records' list"
        )
    if len(items) > MAX_CONCEPT_BATCH:
        raise WriteRefused(
            f"batch of {len(items)} exceeds the {MAX_CONCEPT_BATCH}-record bound "
            "(one transaction and one receipt stay reviewable)"
        )

    diff: list[dict[str, object]] = []
    per_file: dict[Path, dict[str, dict[str, object]]] = {}
    seen: set[str] = set()
    updates: dict[str, dict[str, object]] = {}
    added: dict[str, list[str]] = {}
    for position, item in enumerate(items):
        cid, fields, row, destination, names_added = _plan_concept_topic_one(
            root, repo, item, position
        )
        if cid in seen:
            raise WriteRefused(f"{cid}: named twice in one batch")
        seen.add(cid)
        diff.append(row)
        updates[cid], added[cid] = fields, names_added
        per_file.setdefault(destination, {})[cid] = fields
    _refuse_taken_names(repo, updates, added)

    writes: dict[Path, str] = {}
    for destination, file_updates in per_file.items():
        rel = destination.relative_to(root).as_posix()
        try:
            raw = destination.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise WriteRefused(f"cannot read {rel}: {exc}") from exc
        writes[destination] = _edit_concept_fields_in_yaml(
            root, destination, raw, file_updates
        )

    paths = sorted({str(row["path"]) for row in diff})
    return {
        "diff": diff,
        "diff_sha256": _canonical_diff_sha256(diff),
        "writes": writes,
        "paths": paths,
        "artifact_ids": [CONCEPT_ARTIFACT],
        "expected_revisions": {
            CONCEPT_ARTIFACT: artifact_revision(root, CONCEPT_ARTIFACT)
        },
        "revised": [str(row["id"]) for row in diff],
    }


@register("concept.topics.revise", kind="command", effects=OperationEffects.CANONICAL_WRITE)
def concept_topics_revise(ctx: OpContext, req: dict) -> Result:
    """Add or remove topic memberships on 1 to 20 existing concepts, atomically."""
    root = ctx.root
    repo = ctx.repo()
    try:
        data = _input_record(req, "concept topic revision records")
        plan = _plan_concept_topics_revise(root, repo, data)
    except WriteRefused as exc:
        message = str(exc)
        raise WriteRefused(
            message,
            site="concept.topics.revise.bad-records",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        ) from exc
    if req.get("check") is True:
        return _diff_check_result(
            plan,
            expected_snapshot=ctx.snapshot_id(),
            extra={"paths": plan["paths"]},
        )
    if not req.get("approve"):
        message = "concept topic revision requires explicit approval"
        raise WriteRefused(
            message,
            site="concept.topics.revise.needs-approval",
            gateway_message=json.dumps({"ok": False, "error": message}),
            exit_code=2,
        )
    _require_gateway_v2()
    expected_revisions = _apply_diff_revisions(
        ctx, req, plan,
        mismatch_message="concept topic revision diff changed since check; re-run --check",
    )
    return Result(
        {"ok": True, "revised": plan["revised"]},
        proposal=TransactionProposal(
            capability="concept.topics.revise",
            writes=plan["writes"],  # type: ignore[arg-type]
            artifact_ids=(CONCEPT_ARTIFACT,),
            expected_revisions=expected_revisions,
        ),
    )
