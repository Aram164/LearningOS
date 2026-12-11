"""Durable private research observation memory store (R1).

Sits outside canonical Core data beside ``ReadingStore``::

    <LearningOS>/reading-memory/research/
        anchors/anchor-<24hex>.json        immutable content-addressed evidence anchors
        observations/obs-<24hex>.json      immutable content-addressed observations
        lifecycle/obs-<24hex>.jsonl        append-only lifecycle & usage events
        occurrences/YYYY-MM.jsonl          append-only capture/rediscovery log
        idempotency/<key>.json             bounded exact-request replay records
        sessions/<session_id>.json         per-session new observation & occurrence counts
        .journal/  .lock                   crash-safe journal & advisory flock

Key guarantees:
- Bound strictly by ``PrivateAuthority`` + ``PrivateJournalStore(recover_on_read=False)``.
- Nominal reads (``research.search``, ``research.inspect``) acquire shared locks
  with ``recover=False`` and fail closed with ``recovery_pending=True`` if any
  uncommitted ``.journal/*.json`` exists (never mutating disk on ``READ``).
- Every record validates against its ``system/schema/research-*.schema.json`` contract
  before commit and verifies ``record_sha256`` + canonical identity hash on read.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import os
import re
import secrets
import stat
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Literal, cast

from learning_os.domain.relations import normalize_quote
from learning_os.store.contracts.json_schema import validate_contract
from learning_os.store.contracts.write_scopes import relative_path
from learning_os.store.fs import iter_non_symlink_files
from learning_os.store.private_journal import (
    PrivateJournalError,
    PrivateJournalStore,
    canonical_json_bytes,
    parse_strict_json_object,
    record_json_bytes,
)

RESEARCH_SUBDIR = "research"
ALLOWED_SUBTREES = (
    "anchors",
    "observations",
    "lifecycle",
    "occurrences",
    "idempotency",
    "sessions",
)

ANCHOR_SCHEMA = "research-anchor.schema.json"
OBSERVATION_SCHEMA = "research-observation.schema.json"
LIFECYCLE_SCHEMA = "research-lifecycle-event.schema.json"
RUNTIME_SCHEMA = "research-runtime-record.schema.json"
NORMALIZATION_VERSION = "nfc-ws-v1"

ANCHOR_ID_RE = re.compile(r"^anchor-[0-9a-f]{24}$")
OBS_ID_RE = re.compile(r"^obs-[0-9a-f]{24}$")
EVT_ID_RE = re.compile(r"^evt-[0-9a-f]{24}$")
OCC_ID_RE = re.compile(r"^occ-[0-9a-f]{24}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$")
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,95}$")
SOURCE_ID_RE = re.compile(r"^source-[a-z0-9]+(?:-[a-z0-9]+)*$")
WORKSPACE_ID_RE = re.compile(r"^workspace-[a-z0-9]+(?:-[a-z0-9]+)*$")
CONCEPT_ID_RE = re.compile(r"^concept-[a-z0-9]+(?:-[a-z0-9]+)*$")

LIFECYCLE_STATE_EVENTS = frozenset({
    "consolidation-candidate",
    "superseded",
    "archived",
    "rejected",
})
DEFAULT_EXCLUDED_STATES = frozenset({"archived", "rejected"})
VALID_EVIDENCE_TYPES = frozenset({
    "text-quote",
    "numerical-observation",
    "table-observation",
})


class ResearchStoreError(Exception):
    """Base failure for research observation storage operations."""


class ResearchCollisionError(ResearchStoreError):
    """Raised when two distinct semantic identities hash to the same 24-hex ID."""


class ResearchCorruptRecordError(ResearchStoreError):
    """Raised when a stored record fails schema, JSON, or digest integrity checks."""


class ResearchIdempotencyConflictError(ResearchStoreError):
    """Raised when an idempotency key is reused with different canonical payload."""


class ResearchQuotaExceededError(ResearchStoreError):
    """Raised when session new-observation or occurrence quota would be exceeded."""


class ResearchRecoveryRequiredError(ResearchStoreError):
    """Raised when an uncommitted journal blocks a nominal read or backup."""


def normalize_ws(text: str) -> str:
    """Normalize Unicode NFC and collapse internal/outer whitespace."""
    return normalize_quote(text)


def valid_session_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and ".." not in value
        and SESSION_ID_RE.fullmatch(value) is not None
    )


def valid_idempotency_key(value: object) -> bool:
    return (
        isinstance(value, str)
        and ".." not in value
        and IDEMPOTENCY_KEY_RE.fullmatch(value) is not None
    )


def canonical_conditions(raw: Mapping[str, object] | None) -> dict[str, object]:
    """Normalize optional observation conditions into canonical sorted dict."""
    if not raw:
        return {}
    out: dict[str, object] = {}
    for field_name in ("dataset", "split", "model", "budget", "notes"):
        value = raw.get(field_name)
        if isinstance(value, str):
            cleaned = normalize_ws(value)
            if cleaned:
                out[field_name] = cleaned
    assumptions_raw = raw.get("assumptions")
    if isinstance(assumptions_raw, Sequence) and not isinstance(
        assumptions_raw, (str, bytes)
    ):
        cleaned_list = [
            normalize_ws(item)
            for item in assumptions_raw
            if isinstance(item, str) and normalize_ws(item)
        ]
        if cleaned_list:
            out["assumptions"] = cleaned_list
    return out


def canonical_caller_metadata(raw: Mapping[str, object] | None) -> dict[str, str]:
    """Normalize optional untrusted caller metadata."""
    if not raw:
        return {}
    out: dict[str, str] = {}
    for key in ("agent_label", "task_ref"):
        val = raw.get(key)
        if isinstance(val, str):
            cleaned = normalize_ws(val)
            if cleaned:
                out[key] = cleaned
    return out


def canonical_anchor_payload(
    *,
    evidence_type: str,
    spec: Mapping[str, object],
) -> tuple[dict[str, object], dict[str, object]]:
    """Build canonical ``(locator, evidence)`` objects for one anchor item."""
    if evidence_type == "text-quote":
        p_start = int(cast(int, spec["page_start"]))
        p_end = int(cast(int, spec.get("page_end") or p_start))
        exact_quote = normalize_ws(cast(str, spec["exact_quote"]))
        quote_sha = hashlib.sha256(exact_quote.encode("utf-8")).hexdigest()
        return (
            {"kind": "pdf-pages", "page_start": p_start, "page_end": p_end},
            {"exact_quote": exact_quote, "quote_sha256": quote_sha},
        )
    if evidence_type == "numerical-observation":
        page = int(cast(int, spec["page"]))
        metric = normalize_ws(cast(str, spec["metric"]))
        value_text = normalize_ws(cast(str, spec["value_text"]))
        unit = normalize_ws(cast(str, spec.get("unit") or ""))
        condition = normalize_ws(cast(str, spec.get("condition") or ""))
        return (
            {"kind": "pdf-page", "page": page},
            {
                "metric": metric,
                "value_text": value_text,
                "unit": unit,
                "condition": condition,
            },
        )
    if evidence_type == "table-observation":
        page = int(cast(int, spec["page"]))
        table_label = normalize_ws(cast(str, spec["table_label"]))
        caption = normalize_ws(cast(str, spec.get("caption") or ""))
        row_key = normalize_ws(cast(str, spec["row_key"]))
        column_key = normalize_ws(cast(str, spec["column_key"]))
        value_text = normalize_ws(cast(str, spec["value_text"]))
        unit = normalize_ws(cast(str, spec.get("unit") or ""))
        dataset = normalize_ws(cast(str, spec.get("dataset") or ""))
        condition = normalize_ws(cast(str, spec.get("condition") or ""))
        return (
            {"kind": "pdf-table-cell", "page": page, "table_label": table_label},
            {
                "table_label": table_label,
                "caption": caption,
                "row_key": row_key,
                "column_key": column_key,
                "value_text": value_text,
                "unit": unit,
                "dataset": dataset,
                "condition": condition,
            },
        )
    raise ResearchStoreError(f"unsupported evidence_type: {evidence_type!r}")


def anchor_identity_dict(
    *,
    source_id: str,
    material_sha256: str,
    evidence_type: str,
    normalization_version: str,
    locator: Mapping[str, object],
    evidence: Mapping[str, object],
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "source_id": source_id,
        "material_sha256": material_sha256,
        "evidence_type": evidence_type,
        "normalization_version": normalization_version,
        "locator": dict(locator),
        "evidence": dict(evidence),
    }


def compute_anchor_id(
    *,
    source_id: str,
    material_sha256: str,
    evidence_type: str,
    normalization_version: str,
    locator: Mapping[str, object],
    evidence: Mapping[str, object],
) -> str:
    payload = anchor_identity_dict(
        source_id=source_id,
        material_sha256=material_sha256,
        evidence_type=evidence_type,
        normalization_version=normalization_version,
        locator=locator,
        evidence=evidence,
    )
    return "anchor-" + hashlib.sha256(canonical_json_bytes(payload)).hexdigest()[:24]


def observation_identity_dict(
    *,
    anchor_ids: Sequence[str],
    workspace_id: str,
    statement: str,
    conditions: Mapping[str, object],
    limitations: str,
    concept_ids: Sequence[str],
    supersedes: str | None,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "anchor_ids": sorted(set(anchor_ids)),
        "workspace_id": workspace_id,
        "statement": normalize_ws(statement),
        "conditions": canonical_conditions(conditions),
        "limitations": normalize_ws(limitations),
        "concept_ids": sorted(set(concept_ids)),
        "supersedes": supersedes,
    }


def compute_observation_id(
    *,
    anchor_ids: Sequence[str],
    workspace_id: str,
    statement: str,
    conditions: Mapping[str, object],
    limitations: str,
    concept_ids: Sequence[str],
    supersedes: str | None,
) -> str:
    payload = observation_identity_dict(
        anchor_ids=anchor_ids,
        workspace_id=workspace_id,
        statement=statement,
        conditions=conditions,
        limitations=limitations,
        concept_ids=concept_ids,
        supersedes=supersedes,
    )
    return "obs-" + hashlib.sha256(canonical_json_bytes(payload)).hexdigest()[:24]


def record_body_sha256(record: Mapping[str, object]) -> str:
    without = {key: val for key, val in record.items() if key != "record_sha256"}
    return hashlib.sha256(canonical_json_bytes(without)).hexdigest()


def stamp_record_sha256(record: Mapping[str, object]) -> dict[str, object]:
    stamped = {key: val for key, val in record.items() if key != "record_sha256"}
    stamped["record_sha256"] = record_body_sha256(stamped)
    return stamped


def verify_record_integrity(
    record: Mapping[str, object],
    *,
    kind: Literal["anchor", "observation"],
) -> None:
    expected_digest = record.get("record_sha256")
    actual_digest = record_body_sha256(record)
    if not isinstance(expected_digest, str) or expected_digest != actual_digest:
        raise ResearchCorruptRecordError(
            f"{kind} record_sha256 mismatch: expected {expected_digest!r}, computed {actual_digest!r}"
        )
    if kind == "anchor":
        computed_id = compute_anchor_id(
            source_id=cast(str, record["source_id"]),
            material_sha256=cast(str, record["material_sha256"]),
            evidence_type=cast(str, record["evidence_type"]),
            normalization_version=cast(str, record["normalization_version"]),
            locator=cast("Mapping[str, object]", record["locator"]),
            evidence=cast("Mapping[str, object]", record["evidence"]),
        )
        if record.get("anchor_id") != computed_id:
            raise ResearchCorruptRecordError(
                f"anchor_id mismatch: record has {record.get('anchor_id')!r}, expected {computed_id!r}"
            )
    else:
        computed_id = compute_observation_id(
            anchor_ids=cast("Sequence[str]", record["anchor_ids"]),
            workspace_id=cast(str, record["workspace_id"]),
            statement=cast(str, record["statement"]),
            conditions=cast("Mapping[str, object]", record["conditions"]),
            limitations=cast(str, record["limitations"]),
            concept_ids=cast("Sequence[str]", record["concept_ids"]),
            supersedes=cast("str | None", record["supersedes"]),
        )
        if record.get("observation_id") != computed_id:
            raise ResearchCorruptRecordError(
                f"observation_id mismatch: record has {record.get('observation_id')!r}, expected {computed_id!r}"
            )


def _iso_utc(moment: dt.datetime) -> str:
    utc = moment.astimezone(dt.UTC) if moment.tzinfo else moment.replace(tzinfo=dt.UTC)
    return utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def derive_lifecycle_state(
    events: Sequence[Mapping[str, object]],
) -> tuple[str, str]:
    """Derive ``(lifecycle_state, semantic_review)`` from append-only events."""
    state = "active"
    review = "unreviewed"
    for event in events:
        etype = event.get("event_type")
        if etype == "reviewed-private":
            review = "reviewed-private"
        elif isinstance(etype, str) and etype in LIFECYCLE_STATE_EVENTS:
            state = etype
    return state, review


def _format_locator_snippet(anchor: Mapping[str, object]) -> str:
    locator = cast("Mapping[str, object]", anchor.get("locator") or {})
    etype = anchor.get("evidence_type")
    if etype == "text-quote":
        start = locator.get("page_start")
        end = locator.get("page_end")
        if end and end != start:
            return f"physical pp. {start}-{end}"
        return f"physical p. {start}"
    if etype == "table-observation":
        return f"physical p. {locator.get('page')} · {locator.get('table_label')}"
    return f"physical p. {locator.get('page')}"


class ResearchStore:
    """Persistent research observation store under ``reading-memory/research/``."""

    def __init__(
        self,
        core_root: Path,
        *,
        root: Path | None = None,
        is_private_authority_root: bool = False,
    ) -> None:
        self.core_root = Path(core_root).resolve()
        try:
            self._journal = PrivateJournalStore(
                self.core_root,
                allowed_subtrees=ALLOWED_SUBTREES,
                subtree=RESEARCH_SUBDIR,
                root=root,
                is_private_authority_root=is_private_authority_root,
                recover_on_read=False,
            )
        except PrivateJournalError as exc:
            raise ResearchStoreError(f"research store authority refused: {exc}") from exc
        self.authority = self._journal.authority
        self.root = self._journal.root

    def exists(self) -> bool:
        try:
            return self._journal.exists()
        except PrivateJournalError as exc:
            raise ResearchStoreError(str(exc)) from exc

    @contextlib.contextmanager
    def locked(
        self,
        *,
        create: bool = False,
        shared: bool = False,
        recover: bool = False,
    ) -> Iterator[bool]:
        """Acquire flock on ``research/.lock``. Reads use ``shared=True, recover=False``."""
        try:
            with self._journal.locked(create=create, shared=shared, recover=recover) as present:
                yield present
        except PrivateJournalError as exc:
            raise ResearchStoreError(str(exc)) from exc

    def has_pending_journal(self) -> bool:
        try:
            return self._journal.has_pending_journal()
        except PrivateJournalError as exc:
            raise ResearchStoreError(str(exc)) from exc

    def recover(self) -> tuple[list[str], list[str], list[str]]:
        """Replay pending journals under an exclusive lock and report recovered obs IDs."""
        recovered_obs: set[str] = set()
        journal_dir = self.root / ".journal"
        try:
            if journal_dir.is_dir():
                for path in sorted(journal_dir.iterdir()):
                    if path.is_symlink() or path.name.startswith(".") or not path.name.endswith(".json"):
                        continue
                    parsed = parse_strict_json_object(
                        self._journal.read_file_bytes(path),
                        source_label=f"journal {path.name}",
                    )
                    ops_raw = parsed.get("operations")
                    if isinstance(ops_raw, list):
                        for item in ops_raw:
                            if isinstance(item, Mapping):
                                rel = item.get("path")
                                if isinstance(rel, str) and rel.startswith("observations/obs-") and rel.endswith(".json"):
                                    name = rel[len("observations/"):-len(".json")]
                                    if OBS_ID_RE.fullmatch(name):
                                        recovered_obs.add(name)
            replayed, removed = self._journal.recover_pending()
        except PrivateJournalError as exc:
            raise ResearchStoreError(str(exc)) from exc
        return replayed, removed, sorted(recovered_obs)

    def _validate_schema(self, schema_name: str, payload: dict[str, object]) -> None:
        try:
            validate_contract(self.core_root, schema_name, payload)
        except ValueError as exc:
            raise ResearchCorruptRecordError(f"{schema_name}: {exc}") from exc

    def _read_verified_json(
        self,
        path: Path,
        *,
        schema_name: str,
        kind: Literal["anchor", "observation", "runtime"],
    ) -> dict[str, object]:
        try:
            raw = self._journal.read_file_bytes(path)
            parsed = parse_strict_json_object(raw, source_label=path.name)
        except PrivateJournalError as exc:
            raise ResearchCorruptRecordError(str(exc)) from exc
        self._validate_schema(schema_name, parsed)
        if kind != "runtime":
            verify_record_integrity(parsed, kind=kind)
        return parsed

    def read_anchor(self, anchor_id: str) -> dict[str, object]:
        if ANCHOR_ID_RE.fullmatch(anchor_id) is None:
            raise ResearchStoreError(f"invalid anchor_id: {anchor_id!r}")
        path = self.root / "anchors" / f"{anchor_id}.json"
        return self._read_verified_json(path, schema_name=ANCHOR_SCHEMA, kind="anchor")

    def read_observation(self, obs_id: str) -> dict[str, object]:
        if OBS_ID_RE.fullmatch(obs_id) is None:
            raise ResearchStoreError(f"invalid observation_id: {obs_id!r}")
        path = self.root / "observations" / f"{obs_id}.json"
        return self._read_verified_json(path, schema_name=OBSERVATION_SCHEMA, kind="observation")

    def read_lifecycle(self, obs_id: str) -> list[dict[str, object]]:
        if OBS_ID_RE.fullmatch(obs_id) is None:
            raise ResearchStoreError(f"invalid observation_id: {obs_id!r}")
        path = self.root / "lifecycle" / f"{obs_id}.jsonl"
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise ResearchCorruptRecordError(f"unreadable lifecycle file {path}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ResearchCorruptRecordError(f"lifecycle file must be a regular non-symlink file: {path}")
        try:
            raw = self._journal.read_file_bytes(path)
        except PrivateJournalError as exc:
            raise ResearchCorruptRecordError(str(exc)) from exc
        events: list[dict[str, object]] = []
        for idx, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                parsed = parse_strict_json_object(
                    line.encode("utf-8"), source_label=f"lifecycle {obs_id}:{idx}"
                )
            except PrivateJournalError as exc:
                raise ResearchCorruptRecordError(str(exc)) from exc
            self._validate_schema(LIFECYCLE_SCHEMA, parsed)
            if parsed.get("observation_id") != obs_id:
                raise ResearchCorruptRecordError(
                    f"lifecycle event observation_id mismatch in {path.name}:{idx}"
                )
            events.append(parsed)
        return events

    def count_occurrences(self, obs_id: str) -> int:
        if OBS_ID_RE.fullmatch(obs_id) is None:
            raise ResearchStoreError(f"invalid observation_id: {obs_id!r}")
        occ_dir = self.root / "occurrences"
        if occ_dir.is_symlink():
            raise ResearchCorruptRecordError(f"occurrences directory cannot be a symlink: {occ_dir}")
        if not occ_dir.is_dir():
            return 0
        count = 0
        for file_path in sorted(iter_non_symlink_files(occ_dir)):
            if file_path.name.startswith(".") or not file_path.name.endswith(".jsonl"):
                continue
            try:
                raw = self._journal.read_file_bytes(file_path)
            except PrivateJournalError as exc:
                raise ResearchCorruptRecordError(str(exc)) from exc
            for idx, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
                if not line.strip():
                    continue
                try:
                    parsed = parse_strict_json_object(
                        line.encode("utf-8"), source_label=f"{file_path.name}:{idx}"
                    )
                except PrivateJournalError as exc:
                    raise ResearchCorruptRecordError(str(exc)) from exc
                self._validate_schema(RUNTIME_SCHEMA, parsed)
                if parsed.get("record") == "occurrence" and parsed.get("observation_id") == obs_id:
                    count += 1
        return count

    def read_session_counters(self, session_id: str) -> dict[str, object]:
        if not valid_session_id(session_id):
            raise ResearchStoreError(f"invalid session_id: {session_id!r}")
        path = self.root / "sessions" / f"{session_id}.json"
        if not path.exists() and not path.is_symlink():
            return {
                "record": "session",
                "schema_version": 1,
                "session_id": session_id,
                "new_observations": 0,
                "occurrences": 0,
                "updated_at": _iso_utc(dt.datetime.fromtimestamp(0, tz=dt.UTC)),
            }
        parsed = self._read_verified_json(path, schema_name=RUNTIME_SCHEMA, kind="runtime")
        if parsed.get("record") != "session" or parsed.get("session_id") != session_id:
            raise ResearchCorruptRecordError(f"session file mismatch: {path.name}")
        return parsed

    def read_idempotency(self, key: str) -> dict[str, object] | None:
        if not valid_idempotency_key(key):
            raise ResearchStoreError(f"invalid idempotency_key: {key!r}")
        path = self.root / "idempotency" / f"{key}.json"
        if not path.exists() and not path.is_symlink():
            return None
        parsed = self._read_verified_json(path, schema_name=RUNTIME_SCHEMA, kind="runtime")
        if parsed.get("record") != "idempotency" or parsed.get("idempotency_key") != key:
            raise ResearchCorruptRecordError(f"idempotency record mismatch: {path.name}")
        return parsed

    def scan_observations(
        self,
    ) -> tuple[
        list[dict[str, object]],
        dict[str, dict[str, object]],
        dict[str, list[dict[str, object]]],
        int,
    ]:
        """Read all valid observations, referenced anchors, and lifecycles safely."""
        obs_dir = self.root / "observations"
        if obs_dir.is_symlink():
            raise ResearchStoreError(f"observations dir cannot be a symlink: {obs_dir}")
        if not obs_dir.is_dir():
            return [], {}, {}, 0

        observations_list: list[dict[str, object]] = []
        anchors_by_id: dict[str, dict[str, object]] = {}
        lifecycle_by_obs: dict[str, list[dict[str, object]]] = {}
        unreadable = 0

        for path in sorted(obs_dir.iterdir()):
            if path.name.startswith("."):
                continue
            if path.is_symlink() or not path.is_file() or not path.name.endswith(".json"):
                unreadable += 1
                continue
            try:
                obs = self._read_verified_json(
                    path, schema_name=OBSERVATION_SCHEMA, kind="observation"
                )
                expected_name = f"{obs['observation_id']}.json"
                if path.name != expected_name:
                    raise ResearchCorruptRecordError("observation filename mismatch")
                anchor_ids = cast("list[str]", obs["anchor_ids"])
                for anchor_id in anchor_ids:
                    if anchor_id not in anchors_by_id:
                        anchors_by_id[anchor_id] = self.read_anchor(anchor_id)
                events = self.read_lifecycle(cast(str, obs["observation_id"]))
                lifecycle_by_obs[cast(str, obs["observation_id"])] = events
                observations_list.append(obs)
            except ResearchStoreError:
                unreadable += 1

        return observations_list, anchors_by_id, lifecycle_by_obs, unreadable

    def format_locator_snippet(self, anchors: Sequence[Mapping[str, object]]) -> str:
        if not anchors:
            return ""
        return _format_locator_snippet(anchors[0])

    def capture_batch(
        self,
        *,
        prepared_items: Sequence[Mapping[str, object]],
        runtime_provenance: Mapping[str, object],
        session_id: str,
        max_per_session: int,
        max_occurrences_per_session: int,
        now: dt.datetime,
        idempotency_key: str | None = None,
        payload_sha256: str | None = None,
    ) -> dict[str, object]:
        """Atomically persist one or more verified observation items under LOCK_EX."""
        if self._journal._lock_depth <= 0 or self._journal._lock_shared:
            raise ResearchStoreError("capture_batch requires exclusive lock")
        if not valid_session_id(session_id):
            raise ResearchStoreError(f"invalid session_id: {session_id!r}")
        if not prepared_items:
            raise ResearchStoreError("capture_batch requires at least one item")

        if idempotency_key is not None:
            if not valid_idempotency_key(idempotency_key):
                raise ResearchStoreError(f"invalid idempotency_key: {idempotency_key!r}")
            if not isinstance(payload_sha256, str) or DIGEST_RE.fullmatch(payload_sha256) is None:
                raise ResearchStoreError("idempotency_key requires valid payload_sha256")
            existing_idem = self.read_idempotency(idempotency_key)
            if existing_idem is not None:
                if existing_idem.get("payload_sha256") != payload_sha256:
                    raise ResearchIdempotencyConflictError(
                        f"idempotency key {idempotency_key!r} reused with different request payload"
                    )
                stored_resp = dict(cast("Mapping[str, object]", existing_idem["response"]))
                stored_resp["replayed"] = True
                stored_resp["duplicate"] = False
                return stored_resp

        moment_iso = _iso_utc(now)
        month_stem = moment_iso[:7]
        staged_anchors: dict[str, dict[str, object]] = {}
        staged_observations: dict[str, dict[str, object]] = {}
        seen_obs_in_batch: set[str] = set()
        results: list[dict[str, object]] = []
        journal_ops: list[dict[str, object]] = []

        net_new = 0
        occ_appended = 0

        for idx, item in enumerate(prepared_items):
            anchors_raw = cast("Sequence[Mapping[str, object]]", item["anchors"])
            item_anchor_ids: list[str] = []
            primary_source_id = cast(str, anchors_raw[0]["source_id"])
            primary_anchor_status = cast(
                str,
                cast("Mapping[str, object]", anchors_raw[0]["capture_verification"])["status"],
            )
            item_relpaths: list[str] = []

            for a_spec in anchors_raw:
                source_id = cast(str, a_spec["source_id"])
                material_sha256 = cast(str, a_spec["material_sha256"])
                material_relpath = relative_path(cast(str, a_spec["material_relpath"]))
                item_relpaths.append(material_relpath)
                evidence_type = cast(str, a_spec["evidence_type"])
                locator = cast("Mapping[str, object]", a_spec["locator"])
                evidence = cast("Mapping[str, object]", a_spec["evidence"])
                capture_verification = dict(
                    cast("Mapping[str, object]", a_spec["capture_verification"])
                )
                capture_verification["verified_at"] = moment_iso
                anchor_id = compute_anchor_id(
                    source_id=source_id,
                    material_sha256=material_sha256,
                    evidence_type=evidence_type,
                    normalization_version=NORMALIZATION_VERSION,
                    locator=locator,
                    evidence=evidence,
                )
                item_anchor_ids.append(anchor_id)
                anchor_candidate = stamp_record_sha256({
                    "schema_version": 1,
                    "anchor_id": anchor_id,
                    "source_id": source_id,
                    "material_relpath": material_relpath,
                    "material_sha256": material_sha256,
                    "evidence_type": evidence_type,
                    "normalization_version": NORMALIZATION_VERSION,
                    "locator": dict(locator),
                    "evidence": dict(evidence),
                    "capture_verification": capture_verification,
                })
                self._validate_schema(ANCHOR_SCHEMA, anchor_candidate)
                new_ident = anchor_identity_dict(
                    source_id=source_id,
                    material_sha256=material_sha256,
                    evidence_type=evidence_type,
                    normalization_version=NORMALIZATION_VERSION,
                    locator=locator,
                    evidence=evidence,
                )

                anchor_path = self.root / "anchors" / f"{anchor_id}.json"
                if anchor_id in staged_anchors:
                    staged = staged_anchors[anchor_id]
                    staged_ident = anchor_identity_dict(
                        source_id=cast(str, staged["source_id"]),
                        material_sha256=cast(str, staged["material_sha256"]),
                        evidence_type=cast(str, staged["evidence_type"]),
                        normalization_version=cast(str, staged["normalization_version"]),
                        locator=cast("Mapping[str, object]", staged["locator"]),
                        evidence=cast("Mapping[str, object]", staged["evidence"]),
                    )
                    if staged_ident != new_ident:
                        raise ResearchCollisionError(
                            f"anchor identity hash collision for {anchor_id}"
                        )
                elif anchor_path.exists() or anchor_path.is_symlink():
                    existing_anchor = self.read_anchor(anchor_id)
                    existing_ident = anchor_identity_dict(
                        source_id=cast(str, existing_anchor["source_id"]),
                        material_sha256=cast(str, existing_anchor["material_sha256"]),
                        evidence_type=cast(str, existing_anchor["evidence_type"]),
                        normalization_version=cast(str, existing_anchor["normalization_version"]),
                        locator=cast("Mapping[str, object]", existing_anchor["locator"]),
                        evidence=cast("Mapping[str, object]", existing_anchor["evidence"]),
                    )
                    if existing_ident != new_ident:
                        raise ResearchCollisionError(
                            f"anchor identity hash collision for {anchor_id}"
                        )
                else:
                    staged_anchors[anchor_id] = anchor_candidate

            workspace_id = cast(str, item["workspace_id"])
            statement = normalize_ws(cast(str, item["statement"]))
            conditions = canonical_conditions(
                cast("Mapping[str, object] | None", item.get("conditions"))
            )
            limitations = normalize_ws(cast(str, item.get("limitations") or ""))
            concept_ids = sorted(set(cast("Sequence[str]", item.get("concept_ids") or [])))
            supersedes = cast("str | None", item.get("supersedes"))
            caller_meta = canonical_caller_metadata(
                cast("Mapping[str, object] | None", item.get("caller_metadata"))
            )

            if supersedes is not None and supersedes not in staged_observations:
                sup_path = self.root / "observations" / f"{supersedes}.json"
                if not sup_path.exists():
                    raise ResearchStoreError(
                        f"supersedes targets unknown observation {supersedes!r}"
                    )
                self.read_observation(supersedes)

            sorted_anchors = sorted(set(item_anchor_ids))
            obs_id = compute_observation_id(
                anchor_ids=sorted_anchors,
                workspace_id=workspace_id,
                statement=statement,
                conditions=conditions,
                limitations=limitations,
                concept_ids=concept_ids,
                supersedes=supersedes,
            )
            obs_ident = observation_identity_dict(
                anchor_ids=sorted_anchors,
                workspace_id=workspace_id,
                statement=statement,
                conditions=conditions,
                limitations=limitations,
                concept_ids=concept_ids,
                supersedes=supersedes,
            )

            obs_path = self.root / "observations" / f"{obs_id}.json"
            existed_on_disk = obs_path.exists() or obs_path.is_symlink()
            deduped_in_batch = obs_id in seen_obs_in_batch

            if existed_on_disk:
                existing_obs = self.read_observation(obs_id)
                existing_obs_ident = observation_identity_dict(
                    anchor_ids=cast("Sequence[str]", existing_obs["anchor_ids"]),
                    workspace_id=cast(str, existing_obs["workspace_id"]),
                    statement=cast(str, existing_obs["statement"]),
                    conditions=cast("Mapping[str, object]", existing_obs["conditions"]),
                    limitations=cast(str, existing_obs["limitations"]),
                    concept_ids=cast("Sequence[str]", existing_obs["concept_ids"]),
                    supersedes=cast("str | None", existing_obs["supersedes"]),
                )
                if existing_obs_ident != obs_ident:
                    raise ResearchCollisionError(
                        f"observation identity hash collision for {obs_id}"
                    )
                record_sha256 = cast(str, existing_obs["record_sha256"])
                is_duplicate = True
            elif obs_id in staged_observations:
                staged_obs = staged_observations[obs_id]
                staged_obs_ident = observation_identity_dict(
                    anchor_ids=cast("Sequence[str]", staged_obs["anchor_ids"]),
                    workspace_id=cast(str, staged_obs["workspace_id"]),
                    statement=cast(str, staged_obs["statement"]),
                    conditions=cast("Mapping[str, object]", staged_obs["conditions"]),
                    limitations=cast(str, staged_obs["limitations"]),
                    concept_ids=cast("Sequence[str]", staged_obs["concept_ids"]),
                    supersedes=cast("str | None", staged_obs["supersedes"]),
                )
                if staged_obs_ident != obs_ident:
                    raise ResearchCollisionError(
                        f"observation identity hash collision for {obs_id}"
                    )
                record_sha256 = cast(str, staged_obs["record_sha256"])
                is_duplicate = True
            else:
                prov = dict(runtime_provenance)
                prov["recorded_at"] = moment_iso
                obs_candidate = stamp_record_sha256({
                    "schema_version": 1,
                    "observation_id": obs_id,
                    "anchor_ids": sorted_anchors,
                    "workspace_id": workspace_id,
                    "statement": statement,
                    "conditions": conditions,
                    "limitations": limitations,
                    "concept_ids": concept_ids,
                    "supersedes": supersedes,
                    "created_at": moment_iso,
                    "runtime_provenance": prov,
                    "caller_metadata": caller_meta,
                })
                self._validate_schema(OBSERVATION_SCHEMA, obs_candidate)
                staged_observations[obs_id] = obs_candidate
                record_sha256 = cast(str, obs_candidate["record_sha256"])
                is_duplicate = False
                net_new += 1

            seen_obs_in_batch.add(obs_id)

            if not deduped_in_batch:
                occ_appended += 1
                occ_nonce = secrets.token_hex(12)
                occ_id = f"occ-{occ_nonce}"
                prov_occ = dict(runtime_provenance)
                prov_occ["recorded_at"] = moment_iso
                occ_line: dict[str, object] = {
                    "record": "occurrence",
                    "schema_version": 1,
                    "occurrence_id": occ_id,
                    "observation_id": obs_id,
                    "anchor_ids": sorted_anchors,
                    "workspace_id": workspace_id,
                    "seen_at": moment_iso,
                    "session_id": session_id,
                    "duplicate_of_existing": is_duplicate,
                    "material_relpaths": sorted(set(item_relpaths)),
                    "runtime_provenance": prov_occ,
                    "key": occ_id,
                }
                self._validate_schema(RUNTIME_SCHEMA, occ_line)
                journal_ops.append({
                    "op": "append",
                    "path": f"occurrences/{month_stem}.jsonl",
                    "line": occ_line,
                    "key": occ_id,
                    "strict_existing": True,
                })

            results.append({
                "index": idx,
                "observation_id": obs_id,
                "record_sha256": record_sha256,
                "anchor_ids": sorted_anchors,
                "source_id": primary_source_id,
                "anchor_status": primary_anchor_status,
                "duplicate": is_duplicate,
                "deduped_in_batch": deduped_in_batch,
                "resolved_concepts": concept_ids,
            })

        session_counter = dict(self.read_session_counters(session_id))
        cur_new = int(cast(int, session_counter["new_observations"]))
        cur_occ = int(cast(int, session_counter["occurrences"]))
        if cur_new + net_new > max_per_session:
            raise ResearchQuotaExceededError(
                f"research session quota exceeded ({cur_new} + {net_new} > {max_per_session})"
            )
        if cur_occ + occ_appended > max_occurrences_per_session:
            raise ResearchQuotaExceededError(
                f"research occurrence quota exceeded ({cur_occ} + {occ_appended} > {max_occurrences_per_session})"
            )

        pre_commit_ops: list[dict[str, object]] = []
        # 1) Write immutable anchors FIRST so observations can never dangle.
        for anchor_id, anchor_doc in sorted(staged_anchors.items()):
            pre_commit_ops.append({
                "op": "write",
                "path": f"anchors/{anchor_id}.json",
                "data": record_json_bytes(anchor_doc).decode("utf-8"),
                "create_only": True,
            })
        # 2) Write immutable observations SECOND.
        for obs_id, obs_doc in sorted(staged_observations.items()):
            pre_commit_ops.append({
                "op": "write",
                "path": f"observations/{obs_id}.json",
                "data": record_json_bytes(obs_doc).decode("utf-8"),
                "create_only": True,
            })
            evt_id = "evt-" + hashlib.sha256(
                f"created\0{obs_id}".encode()
            ).hexdigest()[:24]
            prov_evt = dict(runtime_provenance)
            prov_evt["recorded_at"] = moment_iso
            evt_line: dict[str, object] = {
                "schema_version": 1,
                "event_id": evt_id,
                "observation_id": obs_id,
                "event_type": "created",
                "occurred_at": moment_iso,
                "actor_kind": "agent" if runtime_provenance.get("broker_profile") == "research" else "human",
                "note": None,
                "target_obs_id": None,
                "runtime_provenance": prov_evt,
                "key": evt_id,
            }
            self._validate_schema(LIFECYCLE_SCHEMA, evt_line)
            pre_commit_ops.append({
                "op": "append",
                "path": f"lifecycle/{obs_id}.jsonl",
                "line": evt_line,
                "key": evt_id,
                "strict_existing": True,
            })

        session_updated: dict[str, object] = {
            "record": "session",
            "schema_version": 1,
            "session_id": session_id,
            "new_observations": cur_new + net_new,
            "occurrences": cur_occ + occ_appended,
            "updated_at": moment_iso,
        }
        self._validate_schema(RUNTIME_SCHEMA, session_updated)

        first = results[0]
        response: dict[str, object] = {
            "schema_version": 1,
            "contract": "research-capture-v1",
            "status": "captured",
            "replayed": False,
            "observation_id": first["observation_id"],
            "record_sha256": first["record_sha256"],
            "anchor_ids": first["anchor_ids"],
            "source_id": first["source_id"],
            "anchor_status": first["anchor_status"],
            "claim_support": "unchecked",
            "semantic_review": "unreviewed",
            "duplicate": first["duplicate"],
            "resolved_concepts": first["resolved_concepts"],
            "results": results,
        }

        all_ops = pre_commit_ops + journal_ops + [
            {
                "op": "write",
                "path": f"sessions/{session_id}.json",
                "data": record_json_bytes(session_updated).decode("utf-8"),
                "create_only": False,
            }
        ]
        if idempotency_key is not None and payload_sha256 is not None:
            idem_doc: dict[str, object] = {
                "record": "idempotency",
                "schema_version": 1,
                "idempotency_key": idempotency_key,
                "payload_sha256": payload_sha256,
                "created_at": moment_iso,
                "response": response,
            }
            self._validate_schema(RUNTIME_SCHEMA, idem_doc)
            all_ops.append({
                "op": "write",
                "path": f"idempotency/{idempotency_key}.json",
                "data": record_json_bytes(idem_doc).decode("utf-8"),
                "create_only": True,
            })

        try:
            self._journal.commit(all_ops)
        except PrivateJournalError as exc:
            raise ResearchStoreError(f"cannot commit research capture: {exc}") from exc

        return response
