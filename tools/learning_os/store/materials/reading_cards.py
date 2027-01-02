"""Private reading memory: cards, reading debts and their settlement (Plan C).

The store sits beside the repository, never inside it::

    <LearningOS>/reading-memory/
        cards/<sha256>/p<start>-<end>/v<N>.json   immutable card versions
        pages/records/<sha256>/p<N>/v<N>.json             unverified interpretation of one page
        pending/<entry>.json                     open or overdue reading debts
        settled/<entry>.json                     settled debts (a dismissal covers its session)
        sessions/<session>.json                  last call, recorded end, Stop asks
        log/<session>.jsonl                      one line per save, dismissal, adoption
        .journal/  .lock                         crash-safe multi-file updates

Nothing here is canonical Core data: it is private, owner-only (directories
0700, files 0600), outside Core Git, outside the materials inventory and outside
the published manifest. Records keep the ``material_analysis`` binding concepts
(materials-relative ``material``, bare-hex ``recorded_source_digest``, physical
PDF ``inspected_range``) and validate against
``system/schema/material-reading-card.schema.json`` (version 1, kept readable)
or ``system/schema/material-reading-card-v2.schema.json`` (version 2, additive
enhanced fields; new saves write version 2) before they are written.

A card is keyed by file digest and page range; the path is only where the
bytes were last seen, so moving a file keeps its cards. A range is covered when
every page lies inside one current card for the same digest, or inside one
settled dismissal of the caller's own session — another session's dismissal
never covers a later read, it is surfaced as prior-dismissal memory instead.
Every write runs under one ``flock`` and goes through a journal, so a
settlement writes the card version, closes the entry and appends the log line
as one update even across a crash; an append first repairs a torn journal
tail left by a crash.

This module decides; it never raises a gateway refusal. Callers turn the
returned decisions into typed refusals with their own sites.

Rollback reader compatibility: once a version-2 card record has been written,
an older binary whose card validator only accepts the version-1 schema cannot
read the store.  Do not roll back to such a binary; keep a reader that accepts
both schemas (this module reads v1 and v2) or restore a pre-v2 backup before
downgrading.  Immutable older card versions are never rewritten or deleted by
this module.  Inline claim ``source_sha256`` values are admitted only as
SHA-256 digests and remain unreviewed provenance, never a verified claim.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard, cast

if TYPE_CHECKING:
    from referencing import Registry

from learning_os.store import observations
from learning_os.store.contracts.write_scopes import path_segment
from learning_os.store.derived.cache_registry import (
    register_cache_clear as _register_cache_clear,
)
from learning_os.store.materials.record_sections import ENHANCED_CARD_FIELDS
from learning_os.store.private_journal import (
    PrivateJournalError,
    PrivateJournalStore,
)
from learning_os.store.study_fence import READING_MEMORY_DIRNAME as STORE_DIRNAME

_VALIDATED_CARD_LOCK = threading.Lock()
_VALIDATED_CARD_CACHE: OrderedDict[tuple[object, ...], str] = OrderedDict()
_VALIDATED_CARD_MAX_ENTRIES = 4096


def clear_validated_card_cache() -> None:
    """Clear the content-addressed in-memory validated reading-card cache."""
    with _VALIDATED_CARD_LOCK:
        _VALIDATED_CARD_CACHE.clear()


_register_cache_clear("reading_cards_validated", clear_validated_card_cache)

#: The stored-data schema every record validates against before it is written (C6).
SCHEMA_NAME = "material-reading-card.schema.json"
#: Additive version-2 card record schema (v1 cards remain readable unchanged).
SCHEMA_V2_NAME = "material-reading-card-v2.schema.json"

#: A session may hold this many open entries within one turn (C1.2).
MAX_OPEN_ENTRIES = 4

#: A session with no gateway call for this long may be adopted from (C7).
ADOPT_IDLE = dt.timedelta(hours=2)

#: The Stop hook asks the agent to settle at most this many times per turn (C1.3).
STOP_ASKS = 2

#: The fixed treatment kinds a card may name (agent-first research, section 4.5).
TREATMENT_KINDS = (
    "intuition", "visual", "statement", "derivation", "proof",
    "worked-example", "exercises", "solutions", "application", "overview",
)

DISMISS_REASONS = ("irrelevant", "redundant")

SESSION_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ENTRY_RE = re.compile(r"^rd-[0-9a-f]{16}$")
CARD_RE = re.compile(r"^card-([0-9a-f]{16})-p([1-9][0-9]*)-([1-9][0-9]*)$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
CONCEPT_RE = re.compile(r"^concept-[a-z0-9]+(?:-[a-z0-9]+)*$")
_VERSION_RE = re.compile(r"^v([1-9][0-9]*)\.json$")
_RANGE_DIR_RE = re.compile(r"^p([1-9][0-9]*)-([1-9][0-9]*)$")
CLAIM_SOURCE_SHA256_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")

PARAPHRASE_MIN, PARAPHRASE_MAX = 20, 800
LABEL_MAX = 160
REASON_MIN, REASON_MAX = 5, 300
MAX_POINTERS = 20
MAX_CONCEPTS = 12
ENHANCED_LINE_MAX = 700
ENHANCED_ARRAY_MAX = 8
MAX_CLAIMS = 5
_ENHANCED_LINE_FIELDS = ("when_useful", "logical_direction")
_ENHANCED_ARRAY_FIELDS = (
    "mechanisms", "assumptions", "distinctions", "common_traps", "equation_sketches",
)


class ReadingStoreError(Exception):
    """The private store cannot be read or written as required.

    Capture fails closed: a study read that cannot persist its entry refuses,
    naming this error, rather than returning text without a debt.
    """


class AmbiguousReadingCardError(ReadingStoreError):
    """A card handle matched multiple stored digests without a pinning sha256."""


def store_root(core_root: Path) -> Path:
    """The private store for one Core checkout: ``<LearningOS>/reading-memory``."""
    return Path(core_root).resolve().parent / STORE_DIRNAME


def valid_session(value: object) -> TypeGuard[str]:
    """A Claude Code session id: a lowercase canonical UUID (narrows to str)."""
    return isinstance(value, str) and SESSION_RE.fullmatch(value) is not None


def card_name(digest: str, start: int, end: int) -> str:
    """The stable card handle for one digest and page range (C3)."""
    return f"card-{digest[:16]}-p{start}-{end}"


def pages_label(start: int, end: int) -> str:
    """The locator house style for one inclusive physical page range."""
    return f"pdf p. {start}" if start == end else f"pdf pp. {start}-{end}"


def _iso(moment: dt.datetime) -> str:
    return moment.replace(microsecond=0).isoformat()


def _parse_time(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def record_bytes(value: dict[str, object]) -> bytes:
    """The canonical stored bytes of one record (the digest a note binds)."""
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1) + "\n").encode("utf-8")


def _record_bytes(value: dict[str, object]) -> bytes:
    return record_bytes(value)


def _contains(outer: dict[str, int], start: int, end: int) -> bool:
    return outer["start"] <= start and end <= outer["end"]


def _overlaps(outer: dict[str, int], start: int, end: int) -> bool:
    return outer["start"] <= end and start <= outer["end"]


def _contiguous_runs(pages: Iterable[int]) -> list[tuple[int, int]]:
    """Inclusive (start, end) runs for a set or sequence of physical page numbers."""
    ordered = sorted(set(pages))
    if not ordered:
        return []
    runs: list[tuple[int, int]] = []
    start = prev = ordered[0]
    for page in ordered[1:]:
        if page == prev + 1:
            prev = page
        else:
            runs.append((start, prev))
            start = prev = page
    runs.append((start, prev))
    return runs


def _row_range(row: dict[str, object]) -> dict[str, int]:
    """The inspected_range of a loaded record: a JSON object with start and end."""
    return cast("dict[str, int]", row["inspected_range"])


LOS_COMMAND = ".venv/bin/python tools/los.py"
COMPACT_PARAPHRASE_LIMIT = 300
COMPACT_POINTER_LABELS_LIMIT = 3


def _compact_pointer_labels(
    pointers: list[dict[str, object]],
    query_terms: Iterable[str],
) -> list[str]:
    """Select up to three bounded pointer labels, prioritizing query-term matches."""
    terms = [str(term).casefold() for term in query_terms if str(term).strip()]
    ranked: list[tuple[int, int, int, str]] = []
    for idx, ptr in enumerate(pointers):
        label = cast(str, ptr["label"])
        kind = cast(str, ptr.get("kind") or "")
        page = int(cast(int, ptr["page"]))
        haystack = f"{label} {kind}".casefold()
        score = sum(1 for term in terms if term in haystack) if terms else 0
        ranked.append((-score, page, idx, label))
    ranked.sort()
    return [row[3] for row in ranked[:COMPACT_POINTER_LABELS_LIMIT]]

CARD_JSON_TEMPLATE = (
    '{"paraphrase": "<what these pages do, in your words>", '
    '"kinds": ["<kind>"], "pointers": [{"page": <page>, '
    '"kind": "<kind>", "label": "<what is there>"}]}'
)


def treatment_kinds_hint() -> str:
    """Allowed card treatment kinds and shape constraints as prose without shell operators."""
    return (
        "Allowed card kinds: " + ", ".join(TREATMENT_KINDS) + ". "
        f"Card rules: paraphrase {PARAPHRASE_MIN}-{PARAPHRASE_MAX} chars, "
        "every listed kind must appear in pointers[].kind and every pointer's kind "
        "must appear in kinds (matched sets), page within range, and "
        f"label 1-{LABEL_MAX} chars."
    )


def settle_command(entry: str) -> str:
    """The exact save and dismiss commands for one entry, separated without shell operators (C1.6)."""
    save = (
        f"{LOS_COMMAND} material-card-settle {entry} --card "
        f"'{CARD_JSON_TEMPLATE}'"
    )
    dismiss = (
        f"{LOS_COMMAND} material-card-settle {entry} --dismiss irrelevant "
        "--reason '<why>'"
    )
    return f"{save}\nOr dismiss that entry:\n{dismiss}"


def join_settle_commands(entries: Iterable[str]) -> str:
    """Format settle commands for one or more entries without shell operators."""
    entry_list = list(entries)
    if not entry_list:
        return ""
    if len(entry_list) == 1:
        return settle_command(entry_list[0])
    return "\n".join(f"Entry {entry}:\n{settle_command(entry)}" for entry in entry_list)


def adopt_command(session: str) -> str:
    """The exact adoption form for one ended or idle session (C7)."""
    return f"{LOS_COMMAND} material-card-settle --adopt {session}"


def join_adopt_commands(sessions: Iterable[str]) -> str:
    """Format adopt commands for one or more sessions without shell operators."""
    return "\n".join(adopt_command(session) for session in sessions)


@dataclass(frozen=True)
class Read:
    """One extracted PDF span a study read is about to return."""

    digest: str          # bare hex of the bytes the text came from
    material: str        # materials-relative path, where the bytes were seen
    start: int
    end: int
    text_sha256: str     # bare hex of the returned excerpt


@dataclass
class Admission:
    """The gate's answer for one study read (C1).

    ``refusal`` is None when the read may return its text; otherwise one of
    ``overdue``, ``adoptable`` or ``limit`` and nothing was opened.
    """

    refusal: str | None
    states: list[dict[str, object]] = field(default_factory=list)
    opened: list[dict[str, object]] = field(default_factory=list)
    blocking: list[dict[str, object]] = field(default_factory=list)
    adoptable: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    open_entries: list[dict[str, object]] = field(default_factory=list)
    overlapping_cards: dict[str, list[dict[str, object]]] = field(default_factory=dict)


@dataclass
class Settlement:
    """One settlement or adoption, as written or as replayed."""

    outcome: str
    entries: list[dict[str, object]]
    card: dict[str, object] | None = None
    replayed: bool = False
    remaining: list[dict[str, object]] = field(default_factory=list)


@dataclass
class SettleRefusal(Exception):
    """A settlement rule refuses the request; nothing was written."""

    slug: str
    message: str
    remedy: str | None = None

    def __str__(self) -> str:
        return self.message


@dataclass
class StopDecision:
    """What the Stop hook does at turn end (C1.3)."""

    block: bool
    entries: list[dict[str, object]]
    asked: int
    overdue: list[dict[str, object]] = field(default_factory=list)


class ReadingStore:
    """The private reading memory of one LearningOS folder."""

    def __init__(self, core_root: Path, *, root: Path | None = None) -> None:
        self.core_root = Path(core_root).resolve()
        try:
            self._journal = PrivateJournalStore(
                self.core_root,
                allowed_subtrees=("cards", "pending", "settled", "sessions", "log"),
                root=root,
                is_private_authority_root=(root is not None),
                recover_on_read=True,
            )
        except PrivateJournalError as exc:
            raise ReadingStoreError(f"the reading store root is refused: {exc}") from exc
        self.root = self._journal.root
        self._explicit_root = root
        self._locked = False
        self._read_registry: Registry[object] | None = None

    # ------------------------------------------------------------------ files

    def _check_root(self) -> None:
        try:
            self._journal.check_root()
        except PrivateJournalError as exc:
            raise ReadingStoreError(str(exc)) from exc

    def _ensure_dirs(self) -> None:
        try:
            self._journal.ensure_dirs()
        except PrivateJournalError as exc:
            raise ReadingStoreError(str(exc)) from exc

    def exists(self) -> bool:
        self._check_root()
        return self.root.is_dir()

    @contextlib.contextmanager
    def locked(
        self,
        *,
        create: bool = True,
        shared: bool = False,
        recover: bool = True,
    ) -> Iterator[bool]:
        """Hold the store lock and optionally recover any journal; yields whether the store exists."""
        if shared and recover:
            raise ReadingStoreError("cannot run journal recovery under a shared read lock")
        if self._locked:
            yield True
            return
        try:
            with self._journal.locked(create=create, shared=shared, recover=False) as present:
                if not present:
                    yield False
                    return
                self._locked = True
                try:
                    if recover:
                        self._recover()
                    yield True
                finally:
                    self._read_registry = None
                    self._locked = False
        except PrivateJournalError as exc:
            raise ReadingStoreError(str(exc)) from exc

    def has_pending_journal(self) -> bool:
        """Read-only check for uncommitted ReadingStore journals."""
        try:
            return self._journal.has_pending_journal()
        except PrivateJournalError as exc:
            raise ReadingStoreError(str(exc)) from exc

    def _page_journal(self) -> PrivateJournalStore:
        return PrivateJournalStore(
            self.core_root, subtree="pages", allowed_subtrees=("records",),
            root=self._explicit_root, is_private_authority_root=self._explicit_root is not None,
        )

    def has_pending_page_journal(self) -> bool:
        """Read-only check for uncommitted page-store journals."""
        try:
            return self._page_journal().has_pending_journal()
        except PrivateJournalError as exc:
            raise ReadingStoreError(f"the page store is unavailable: {exc}") from exc

    def _write_file(self, path: Path, data: bytes) -> None:
        try:
            rel = path.relative_to(self.root).as_posix()
            self._journal.write_file_bytes(rel, data)
        except (ValueError, PrivateJournalError) as exc:
            raise ReadingStoreError(f"the reading store cannot be written: {exc}") from exc

    def _repair_log_tail(self, path: Path) -> None:
        """Truncate a torn JSONL tail to its last complete newline (fsync)."""
        try:
            rel = path.relative_to(self.root).as_posix()
            self._journal.repair_log_tail(rel)
        except (ValueError, PrivateJournalError) as exc:
            raise ReadingStoreError(f"the reading log is unreadable: {path}: {exc}") from exc

    def _append_line(self, path: Path, line: dict[str, object], key: str) -> None:
        try:
            rel = path.relative_to(self.root).as_posix()
            self._journal.append_jsonl_line(rel, line, key, strict_existing=False)
        except (ValueError, PrivateJournalError) as exc:
            raise ReadingStoreError(f"the reading log is unreadable: {path}: {exc}") from exc

    def _apply(self, operations: Sequence[Mapping[str, object]]) -> None:
        try:
            self._journal.apply_operations(operations)
        except PrivateJournalError as exc:
            raise ReadingStoreError(f"the reading store cannot be written: {exc}") from exc

    def _commit(self, operations: Sequence[dict[str, object]]) -> None:
        """Apply several file changes as one update (journal, then apply, then drop)."""
        if not operations:
            return
        if not self._locked:
            raise ReadingStoreError("store writes need the store lock")
        try:
            self._journal.commit(operations, apply_fn=self._apply)
        except PrivateJournalError as exc:
            raise ReadingStoreError(f"the reading store cannot be written: {exc}") from exc

    def _recover(self) -> None:
        try:
            self._journal.recover_pending(apply_fn=self._apply)
        except PrivateJournalError as exc:
            raise ReadingStoreError(str(exc)) from exc

    def _stored_bytes(self, path: Path) -> bytes:
        """The exact bytes of one stored record, refusing a symlink first."""
        try:
            return self._journal.read_file_bytes(path)
        except PrivateJournalError as exc:
            raise ReadingStoreError(str(exc)) from exc

    def _parse_stored(self, path: Path, raw: bytes) -> dict[str, object]:
        no_cache = os.environ.get("LOS_NO_CACHE") == "1"
        cache_key: tuple[object, ...] | None = None
        if not no_cache:
            from learning_os.store.contracts.json_schema import (
                ContractValidationError,
                schema_dir_stat_key,
            )

            try:
                schema_stat = schema_dir_stat_key(self.core_root, strict=True)
            except ContractValidationError:
                schema_stat = ()
            if schema_stat:
                raw_sha256 = hashlib.sha256(raw).hexdigest()
                cache_key = (
                    str(self.core_root),
                    str(self.root),
                    str(path),
                    raw_sha256,
                    schema_stat,
                )
                with _VALIDATED_CARD_LOCK:
                    cached_text = _VALIDATED_CARD_CACHE.get(cache_key)
                    if cached_text is not None:
                        _VALIDATED_CARD_CACHE.move_to_end(cache_key)
                if cached_text is not None:
                    # Parse fresh isolated dict so caller mutations never alias cache state.
                    return cast(dict[str, object], json.loads(cached_text))
        try:
            decoded_text = raw.decode("utf-8")
            value = json.loads(decoded_text)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ReadingStoreError(f"unreadable reading-store record {path}: {exc}") from exc
        if not isinstance(value, dict):
            raise ReadingStoreError(f"reading-store record is not an object: {path}")
        self._validate_record(value, reading=True)
        if cache_key is not None:
            with _VALIDATED_CARD_LOCK:
                _VALIDATED_CARD_CACHE[cache_key] = decoded_text
                _VALIDATED_CARD_CACHE.move_to_end(cache_key)
                while len(_VALIDATED_CARD_CACHE) > _VALIDATED_CARD_MAX_ENTRIES:
                    _VALIDATED_CARD_CACHE.popitem(last=False)
        return value

    def _load(self, path: Path) -> dict[str, object]:
        return self._parse_stored(path, self._stored_bytes(path))

    def _validate_record(self, record: dict[str, object], *, reading: bool = False) -> None:
        from learning_os.store.contracts.json_schema import validate_contract

        schema = (
            SCHEMA_V2_NAME
            if record.get("record") == "card" and record.get("schema_version") == 2
            else SCHEMA_NAME
        )
        try:
            # Stat-fingerprinted compiled validator cache eliminates repeated
            # schema directory reads and validator recompilation across cards.
            validate_contract(self.core_root, schema, record)
        except ValueError as exc:
            # JSON Schema messages can contain the entire private instance.
            raise ReadingStoreError(f"invalid reading-store record ({schema})") from exc

    def _write_op(self, relative: str, record: dict[str, object]) -> dict[str, object]:
        self._validate_record(record)
        return {"op": "write", "path": relative, "data": _record_bytes(record).decode("utf-8")}

    # ----------------------------------------------------------- whole pages

    @contextlib.contextmanager
    def page_lock(
        self,
        *,
        create: bool,
        shared: bool = False,
        recover: bool = True,
    ) -> Iterator[PrivateJournalStore]:
        """A study worker must never see or replay the journal of unrelated records."""
        if shared and recover:
            raise ReadingStoreError("cannot run page-store recovery under a shared read lock")
        try:
            journal = self._page_journal()
            with journal.locked(create=create, shared=shared, recover=False) as present:
                if present and recover:
                    def replay(ops: Sequence[Mapping[str, object]]) -> None:
                        if len(ops) != 1 or not isinstance(ops[0], Mapping):
                            raise PrivateJournalError("invalid page journal")
                        op = ops[0]
                        if op.get("create_only") is not True or not re.fullmatch(
                            r"records/[0-9a-f]{64}/p[1-9][0-9]*/v[1-9][0-9]*\.json", str(op.get("path"))
                        ):
                            raise PrivateJournalError("invalid page version target")
                        journal.apply_operations(ops, allowed_ops=frozenset({"write"}))
                    journal.recover_pending(apply_fn=replay)
                yield journal
        except (OSError, PrivateJournalError) as exc:
            raise ReadingStoreError(f"the page store is unavailable: {exc}") from exc

    def page_cards(self, digest: str, pages: Iterable[int]) -> dict[int, dict[str, object]]:
        """The newest card of each page somebody looked at. No lock: every version is a whole file."""
        from learning_os.store.strict_json import loads_strict

        found: dict[int, dict[str, object]] = {}
        for page in pages:
            if versions := self._page_versions(digest, page):
                try:
                    record = loads_strict(self._stored_bytes(versions[-1]).decode("utf-8"))
                except ValueError as exc:
                    raise ReadingStoreError(f"the page card is unreadable: {versions[-1]}") from exc
                if not (
                    isinstance(record, dict)
                    and set(record) == {"schema_version", "file_sha256", "page", "version", "reader", "saved_at", "text"}
                    and all(type(record[k]) is int for k in ("schema_version", "page", "version"))
                    and record.get("schema_version") == 1
                    and record.get("file_sha256") == digest and record.get("page") == page
                    and record.get("version") == int(versions[-1].stem[1:])
                    and _parse_time(record.get("saved_at")) is not None
                    and isinstance(record.get("reader"), str) and record["reader"].strip()
                    and isinstance(record.get("text"), str) and record["text"].strip() and len(record["text"]) <= 12_000
                ):
                    raise ReadingStoreError("the page card does not match this page")
                found[page] = record
        return found

    def _page_versions(self, digest: str, page: int) -> list[Path]:
        if not DIGEST_RE.fullmatch(digest) or type(page) is not int or page < 1:
            raise ReadingStoreError("invalid page identity")
        folder = self.root / "pages" / "records" / digest / f"p{page}"
        self._check_root()
        for parent in (folder.parents[2], folder.parent.parent, folder.parent, folder):
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                raise ReadingStoreError("a page card directory cannot be a link")
        if not folder.is_dir():
            return []
        numbered = []
        for path in folder.iterdir():
            match = _VERSION_RE.fullmatch(path.name)
            if path.name == ".DS_Store":
                continue
            if (not match or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1
                    or path.stat().st_mode & 0o077 or path.stat().st_size > 160_000):
                raise ReadingStoreError("invalid page version")
            numbered.append((int(match[1]), path))
        return [path for _, path in sorted(numbered)]

    def save_page(
        self, digest: str, page: int, text: str, *, reader: str, now: dt.datetime | None = None,
    ) -> tuple[dict[str, object], bool]:
        """Keep unverified text with its extractor version. Earlier versions stay. True when nothing new was said."""
        if not DIGEST_RE.fullmatch(digest) or page < 1:
            raise ReadingStoreError("a page card needs the whole file digest and a page")
        if type(page) is not int or not text.strip() or len(text) > 12_000 or not reader.strip():
            raise ReadingStoreError("invalid page card")
        with self.page_lock(create=True) as journal:
            newest = self.page_cards(digest, [page]).get(page)
            if newest is not None and newest["text"] == text and newest.get("reader") == reader:
                return newest, True
            versions = self._page_versions(digest, page)
            version = int(versions[-1].stem[1:]) + 1 if versions else 1
            record: dict[str, object] = {
                "schema_version": 1, "file_sha256": digest, "page": page, "version": version, "text": text,
                "reader": reader, "saved_at": _iso(now or observations.now())}
            journal.commit([{"op": "write", "path": f"records/{digest}/p{page}/v{version}.json",
                             "create_only": True, "data": _record_bytes(record).decode("utf-8")}])
            return record, False

    # ----------------------------------------------------------------- reads

    def entries(self, *, session: str | None = None, settled: bool = False) -> list[dict[str, object]]:
        from learning_os.store.contracts.json_schema import request_schema_stat_cache

        directory = self.root / ("settled" if settled else "pending")
        if not directory.is_dir():
            return []
        with request_schema_stat_cache():
            rows = [self._load(path) for path in sorted(directory.glob("rd-*.json"))]
        if session is not None:
            rows = [row for row in rows if row.get("session") == session]
        return sorted(rows, key=lambda row: (cast(str, row.get("opened_at") or ""),
                                             cast(str, row["entry"])))

    def entry(self, name: str) -> tuple[dict[str, object] | None, bool]:
        """The entry and whether it is settled, or (None, False)."""
        if ENTRY_RE.fullmatch(name) is None:
            return None, False
        for settled in (False, True):
            path = self.root / ("settled" if settled else "pending") / f"{name}.json"
            if path.is_file():
                return self._load(path), settled
        return None, False

    def cards(self, digest: str) -> list[dict[str, object]]:
        """The newest version of every card for one digest."""
        directory = self.root / "cards" / digest
        if directory.is_symlink():
            raise ReadingStoreError(f"reading-store card directory is a symlink: {directory}")
        if DIGEST_RE.fullmatch(digest) is None or not directory.is_dir():
            return []
        found: list[dict[str, object]] = []
        for range_dir in sorted(directory.iterdir()):
            if range_dir.is_symlink():
                raise ReadingStoreError(f"reading-store range directory is a symlink: {range_dir}")
            if _RANGE_DIR_RE.fullmatch(range_dir.name) is None or not range_dir.is_dir():
                continue
            versions = sorted((int(match.group(1)), path) for path in range_dir.iterdir()
                              if (match := _VERSION_RE.fullmatch(path.name)))
            if versions:
                found.append(self._load(versions[-1][1]))
        return found

    def all_cards(self) -> list[dict[str, object]]:
        from learning_os.store.contracts.json_schema import request_schema_stat_cache

        directory = self.root / "cards"
        if directory.is_symlink():
            raise ReadingStoreError(f"reading-store cards root is a symlink: {directory}")
        if not directory.is_dir():
            return []
        rows: list[dict[str, object]] = []
        with request_schema_stat_cache():
            for digest_dir in sorted(directory.iterdir()):
                if digest_dir.is_symlink():
                    raise ReadingStoreError(f"reading-store digest directory is a symlink: {digest_dir}")
                rows.extend(self.cards(digest_dir.name))
        return rows

    def card(self, name: str) -> dict[str, object] | None:
        """The newest version of one card, by its handle."""
        match = CARD_RE.fullmatch(name or "")
        directory = self.root / "cards"
        if match is None or not directory.is_dir():
            return None
        prefix, start, end = match.group(1), int(match.group(2)), int(match.group(3))
        for digest_dir in sorted(directory.glob(f"{prefix}*")):
            for row in self.cards(digest_dir.name):
                if row["inspected_range"] == {"start": start, "end": end}:
                    return row
        return None

    def all_card_version_entries(
        self,
    ) -> list[tuple[str, dict[str, object], bytes]]:
        """Every stored card version as ``(stored digest, validated record, bytes)``.

        The stored digest is the authoritative digest directory name a card
        handle resolves against; it is kept separate from the record's declared
        material digest so a hand-copied mismatch cannot collapse distinct
        stored handles in the prepared index.
        """
        directory = self.root / "cards"
        if directory.is_symlink():
            raise ReadingStoreError(f"reading-store cards root is a symlink: {directory}")
        if not directory.is_dir():
            return []
        rows: list[tuple[str, dict[str, object], bytes]] = []
        for digest_dir in sorted(directory.iterdir()):
            if digest_dir.is_symlink():
                raise ReadingStoreError(
                    f"reading-store card directory is a symlink: {digest_dir}")
            if DIGEST_RE.fullmatch(digest_dir.name) is None or not digest_dir.is_dir():
                continue
            for range_dir in sorted(digest_dir.iterdir()):
                if range_dir.is_symlink():
                    raise ReadingStoreError(
                        f"reading-store range directory is a symlink: {range_dir}")
                if _RANGE_DIR_RE.fullmatch(range_dir.name) is None or not range_dir.is_dir():
                    continue
                versions = sorted(
                    (int(match.group(1)), path)
                    for path in range_dir.iterdir()
                    if (match := _VERSION_RE.fullmatch(path.name))
                )
                for _number, path in versions:
                    raw = self._stored_bytes(path)
                    rows.append((digest_dir.name, self._parse_stored(path, raw), raw))
        return rows

    def all_card_version_records(
        self,
    ) -> list[tuple[dict[str, object], bytes]]:
        """Every stored card version as ``(validated record, exact bytes)``."""
        return [(row, raw) for _digest, row, raw in self.all_card_version_entries()]

    def prepared_index_payload(self) -> dict[str, object]:
        """Prose-free metadata index of every stored card version and settlement.

        Built once from authoritative files under the store lock; served only
        from the owner-only prepared state after content-fingerprint validation.
        """
        entries: list[dict[str, object]] = []
        newest: dict[tuple[str, str], tuple[int, str]] = {}
        for digest, row, raw in self.all_card_version_entries():
            rng = cast("dict[str, object]", row["inspected_range"])
            start, end = int(cast(int, rng["start"])), int(cast(int, rng["end"]))
            card = str(row["card"])
            version = int(cast(int, row["version"]))
            range_dir = f"p{start}-{end}"
            entries.append({
                "card": card,
                "version": version,
                "digest": digest,
                "start": start,
                "end": end,
                "range_dir": range_dir,
                "material": str(row.get("material") or ""),
                "file": f"cards/{digest}/{range_dir}/v{version}.json",
                "record_sha256": hashlib.sha256(raw).hexdigest(),
            })
            key = (digest, range_dir)
            previous = newest.get(key)
            if previous is None or version > previous[0]:
                newest[key] = (version, card)
        entries.sort(key=lambda item: (
            str(item["digest"]), str(item["range_dir"]), int(cast(int, item["version"])),
        ))
        settlements: dict[str, str] = {}
        for entry in self.entries(settled=True):
            settlement = entry.get("settlement") or {}
            if not isinstance(settlement, dict):
                continue
            card_ref = settlement.get("card") or {}
            if (isinstance(card_ref, dict) and isinstance(card_ref.get("card"), str)
                    and isinstance(card_ref.get("version"), int)
                    and not isinstance(card_ref.get("version"), bool)):
                # Canonical settlement_map uses setdefault; prepared data must
                # carry the identical authoritative association.
                settlements.setdefault(
                    f"{card_ref['card']}#{card_ref['version']}",
                    str(entry["entry"]),
                )
        return {
            "schema": 1,
            "cards": entries,
            "candidate_cards": sorted({card for _version, card in newest.values()}),
            "settlements": settlements,
        }

    @staticmethod
    def _prepared_entries(
        index: Mapping[str, object],
    ) -> list[dict[str, object]]:
        raw_cards = index.get("cards")
        if not isinstance(raw_cards, list):
            raise ReadingStoreError("prepared reading index has no card list")
        entries: list[dict[str, object]] = []
        for raw in raw_cards:
            if not isinstance(raw, dict):
                raise ReadingStoreError("prepared reading index has a malformed card row")
            row = cast("dict[str, object]", raw)
            try:
                digest = row["digest"]
                start = row["start"]
                end = row["end"]
                version = row["version"]
                card = row["card"]
                record_sha = row.get("record_sha256")
            except (KeyError, TypeError, ValueError) as exc:
                raise ReadingStoreError(
                    "prepared reading index has a malformed card row") from exc
            if (not isinstance(digest, str) or DIGEST_RE.fullmatch(digest) is None):
                raise ReadingStoreError("prepared reading index has an invalid digest")
            if (not isinstance(start, int) or isinstance(start, bool)
                    or not isinstance(end, int) or isinstance(end, bool)
                    or start < 1 or end < start):
                raise ReadingStoreError("prepared reading index has an invalid range")
            if (not isinstance(version, int) or isinstance(version, bool)
                    or version < 1):
                raise ReadingStoreError("prepared reading index has an invalid version")
            if not isinstance(card, str) or CARD_RE.fullmatch(card) is None:
                raise ReadingStoreError("prepared reading index has an invalid card handle")
            if (not isinstance(record_sha, str)
                    or DIGEST_RE.fullmatch(record_sha) is None):
                raise ReadingStoreError(
                    "prepared reading index has an invalid record digest")
            entries.append({
                "card": card, "version": version, "digest": digest,
                "start": start, "end": end,
                "range_dir": f"p{start}-{end}",
                "record_sha256": record_sha,
            })
        return entries

    def _load_prepared_entry(
        self, entry: Mapping[str, object],
    ) -> tuple[dict[str, object], bytes]:
        digest = str(entry["digest"])
        range_dir = str(entry["range_dir"])
        version = int(cast(int, entry["version"]))
        path = self.root / "cards" / digest / range_dir / f"v{version}.json"
        raw = self._stored_bytes(path)
        expected_sha = entry.get("record_sha256")
        if (not isinstance(expected_sha, str)
                or DIGEST_RE.fullmatch(expected_sha) is None
                or hashlib.sha256(raw).hexdigest() != expected_sha):
            raise ReadingStoreError(
                "prepared reading index record digest does not match stored bytes")
        row = self._parse_stored(path, raw)
        rng = row.get("inspected_range")
        if (
            str(row.get("card")) != str(entry["card"])
            or row.get("version") != version
            or not isinstance(rng, Mapping)
            or rng.get("start") != entry["start"]
            or rng.get("end") != entry["end"]
        ):
            raise ReadingStoreError(
                "prepared reading index entry does not match the stored record")
        return row, raw

    def resolve_card_from_prepared_newest(
        self,
        index: Mapping[str, object],
        name: str,
    ) -> tuple[dict[str, object], bytes] | None:
        """Mirror ``card(name)`` against a prepared metadata index."""
        match = CARD_RE.fullmatch(name or "")
        if match is None:
            return None
        prefix, start, end = match.group(1), int(match.group(2)), int(match.group(3))
        entries = self._prepared_entries(index)
        digests = sorted({
            str(entry["digest"]) for entry in entries
            if str(entry["digest"]).startswith(prefix)
            and entry["start"] == start and entry["end"] == end
        })
        if not digests:
            return None
        chosen_digest = digests[0]
        candidates = [
            entry for entry in entries
            if entry["digest"] == chosen_digest
            and entry["start"] == start and entry["end"] == end
        ]
        if not candidates:
            return None
        newest = max(candidates, key=lambda entry: int(cast(int, entry["version"])))
        return self._load_prepared_entry(newest)

    def resolve_card_from_prepared(
        self,
        index: Mapping[str, object],
        name: str,
        *,
        version: int | None = None,
        digest: str | None = None,
    ) -> tuple[dict[str, object], bytes] | None:
        """Mirror ``card_version_stored`` exact-version semantics from prepared data."""
        match = CARD_RE.fullmatch(name or "")
        if match is None:
            return None
        prefix, start, end = match.group(1), int(match.group(2)), int(match.group(3))
        entries = self._prepared_entries(index)
        if digest is not None:
            if DIGEST_RE.fullmatch(digest) is None:
                raise ReadingStoreError(
                    f"not a material digest: {digest!r} (expected 64 hex characters)")
            if not digest.startswith(prefix):
                raise ReadingStoreError(
                    f"card handle {name} names digest prefix {prefix!r}, "
                    f"not {digest[:16]!r}")
            candidate_digests = [digest]
        else:
            candidate_digests = sorted({
                str(entry["digest"]) for entry in entries
                if str(entry["digest"]).startswith(prefix)
            })
        matching: list[str] = []
        for candidate in candidate_digests:
            if any(
                entry["digest"] == candidate
                and entry["start"] == start and entry["end"] == end
                for entry in entries
            ):
                matching.append(candidate)
        if not matching:
            return None
        if len(matching) > 1:
            raise AmbiguousReadingCardError(
                f"card handle {name} matches {len(matching)} stored digests "
                f"({', '.join(candidate[:16] for candidate in matching)}); "
                "pass --file-sha256 to name the exact material")
        chosen_digest = matching[0]
        range_entries = [
            entry for entry in entries
            if entry["digest"] == chosen_digest
            and entry["start"] == start and entry["end"] == end
        ]
        versions = sorted(int(cast(int, entry["version"])) for entry in range_entries)
        if version is None:
            selected_version = versions[-1]
        elif version not in versions:
            raise ReadingStoreError(
                f"card {name} has no stored version {version} for digest "
                f"{chosen_digest[:16]} (stored: "
                f"{', '.join(str(number) for number in versions)})")
        else:
            selected_version = version
        selected = next(
            entry for entry in range_entries
            if int(cast(int, entry["version"])) == selected_version
        )
        return self._load_prepared_entry(selected)

    def card_version_path(self, name: str, *, version: int | None = None,
                          digest: str | None = None) -> Path | None:
        """The stored file of one exact card version, never a newer substitute.

        ``digest`` names the material's full sha256, so a handle whose 16-hex
        prefix was reused by two materials resolves to the one asked for;
        without it a prefix matching several stored digests is ambiguous and
        raises rather than picking one. ``version`` names the stored version;
        without it the newest version of that exact directory is returned. A
        requested version that is not stored raises instead of degrading to a
        neighbour — a promotion that asks for version 2 and silently reads
        version 3 would bind a claim to bytes nobody reviewed.

        The path is exposed separately from the parsed record so a caller that
        must hash the stored bytes reads the same file the version names,
        instead of re-deriving it from a handle and possibly arriving at a
        neighbour.
        """
        match = CARD_RE.fullmatch(name or "")
        directory = self.root / "cards"
        if match is None or not directory.is_dir():
            return None
        prefix, start, end = match.group(1), int(match.group(2)), int(match.group(3))
        wanted = {"start": start, "end": end}
        if digest is not None:
            if DIGEST_RE.fullmatch(digest) is None:
                raise ReadingStoreError(
                    f"not a material digest: {digest!r} (expected 64 hex characters)")
            if not digest.startswith(prefix):
                raise ReadingStoreError(
                    f"card handle {name} names digest prefix {prefix!r}, "
                    f"not {digest[:16]!r}")
            target = directory / digest
            candidates = [target] if target.is_dir() and not target.is_symlink() else []
        else:
            candidates = sorted(path for path in directory.glob(f"{prefix}*")
                                if path.is_dir() and not path.is_symlink())
        matching = [path for path in candidates
                    if any(row["inspected_range"] == wanted
                           for row in self.cards(path.name))]
        if not matching:
            return None
        if len(matching) > 1:
            raise AmbiguousReadingCardError(
                f"card handle {name} matches {len(matching)} stored digests "
                f"({', '.join(path.name[:16] for path in matching)}); "
                "pass --file-sha256 to name the exact material")
        range_dir = matching[0] / f"p{start}-{end}"
        versions = sorted(int(found.group(1)) for path in range_dir.iterdir()
                          if (found := _VERSION_RE.fullmatch(path.name)))
        if version is None:
            return range_dir / f"v{versions[-1]}.json"
        if version not in versions:
            raise ReadingStoreError(
                f"card {name} has no stored version {version} for digest "
                f"{matching[0].name[:16]} (stored: "
                f"{', '.join(str(number) for number in versions)})")
        return range_dir / f"v{version}.json"

    def card_version(self, name: str, *, version: int | None = None,
                     digest: str | None = None) -> dict[str, object] | None:
        """One exact stored card version's parsed record, or None."""
        path = self.card_version_path(name, version=version, digest=digest)
        return self._load(path) if path is not None else None

    def card_version_stored(self, name: str, *, version: int | None = None,
                            digest: str | None = None
                            ) -> tuple[dict[str, object], bytes] | None:
        """One exact card version's record and the bytes it was stored as.

        The pair comes from one read, so a digest computed over ``bytes``
        describes the same file the record was parsed from even if the file is
        replaced immediately after.
        """
        path = self.card_version_path(name, version=version, digest=digest)
        if path is None:
            return None
        raw = self._stored_bytes(path)
        return self._parse_stored(path, raw), raw

    def settlement(self, name: str, version: int) -> dict[str, object] | None:
        """The settlement that named this exact card version, or None.

        A card is served while its entry may still be pending (a newer
        version superseded it) or after the entry was settled with it; only
        the settled entry's own record carries the settlement, so this reads
        that record instead of inferring one.
        """
        return self.settlement_map().get((name, version))

    def settlement_map(self) -> dict[tuple[str, int], dict[str, object]]:
        """One pass over settled entries: ``(card, version) -> settlement``."""
        result: dict[tuple[str, int], dict[str, object]] = {}
        for entry in self.entries(settled=True):
            settlement = entry.get("settlement") or {}
            if not isinstance(settlement, dict):
                continue
            card = settlement.get("card") or {}
            if (isinstance(card, dict) and isinstance(card.get("card"), str)
                    and isinstance(card.get("version"), int)
                    and not isinstance(card.get("version"), bool)):
                key = (cast(str, card["card"]), cast(int, card["version"]))
                result.setdefault(key, dict(settlement))
        return result

    def covering(self, digest: str, start: int, end: int, *,
                 session: str,
                 cards: Iterable[dict[str, object]] | None = None,
                 settled_entries: Iterable[dict[str, object]] | None = None) -> list[dict[str, object]]:
        """Current cards and caller's settled dismissals whose union covers [start, end] (F1-A).

        A saved card is reusable coverage for every caller. A dismissal closes
        the obligation only for the session that dismissed it (ADR-021 decision
        4): another session's one-time judgement never suppresses this
        session's reading memory. Every page in ``[start, end]`` must be covered
        by at least one current card or eligible caller dismissal of the exact
        source digest; partial gaps still return ``[]``.
        """
        if start > end:
            return []
        card_source = self.cards(digest) if cards is None else cards
        overlapping_cards: list[dict[str, object]] = [
            card for card in card_source
            if card.get("recorded_source_digest", digest) == digest
            and _overlaps(_row_range(card), start, end)
        ]
        overlapping_cards.sort(key=lambda card: (
            0 if _contains(_row_range(card), start, end) else 1,
            _row_range(card)["start"],
            _row_range(card)["end"] - _row_range(card)["start"],
            cast(str, card["card"]),
        ))
        settled_source = self.entries(settled=True) if settled_entries is None else settled_entries
        overlapping_dismissals: list[dict[str, object]] = []
        for entry in settled_source:
            settlement = cast("dict[str, object]", entry.get("settlement") or {})
            if (entry["recorded_source_digest"] == digest
                    and entry.get("session") == session
                    and settlement.get("outcome") in ("dismissed-irrelevant", "dismissed-redundant")
                    and _overlaps(_row_range(entry), start, end)):
                overlapping_dismissals.append(entry)
        overlapping_dismissals.sort(key=lambda entry: (
            0 if _contains(_row_range(entry), start, end) else 1,
            _row_range(entry)["start"],
            _row_range(entry)["end"] - _row_range(entry)["start"],
            cast(str, entry["entry"]),
        ))
        covered_pages: set[int] = set()
        for row in overlapping_cards:
            rng = _row_range(row)
            covered_pages.update(range(max(start, rng["start"]), min(end, rng["end"]) + 1))
        for row in overlapping_dismissals:
            rng = _row_range(row)
            covered_pages.update(range(max(start, rng["start"]), min(end, rng["end"]) + 1))
        if len(covered_pages) < (end - start + 1):
            return []
        return [*overlapping_cards, *overlapping_dismissals]

    def prior_dismissals(self, digest: str, start: int, end: int, *,
                         settled_entries: Iterable[dict[str, object]] | None = None) -> list[dict[str, object]]:
        """Settled dismissals of this range from any session, for surfacing only.

        Informational, never coverage (ADR-021 decision 4): a study read of a
        range another session dismissed still opens its own entry, and the
        answer names the prior dismissal as ``prior-dismissal`` memory.
        """
        found: list[dict[str, object]] = []
        settled_source = self.entries(settled=True) if settled_entries is None else settled_entries
        for entry in settled_source:
            settlement = cast("dict[str, object]", entry.get("settlement") or {})
            if (entry["recorded_source_digest"] == digest
                    and settlement.get("outcome") in ("dismissed-irrelevant", "dismissed-redundant")
                    and _contains(_row_range(entry), start, end)):
                found.append(entry)
        return found

    def session(self, name: str) -> dict[str, object] | None:
        path = self.root / "sessions" / f"{name}.json"
        return self._load(path) if valid_session(name) and path.is_file() else None

    def _session_record(self, name: str) -> dict[str, object]:
        return self.session(name) or {
            "record": "session", "schema_version": 1, "session": name,
            "started_at": None, "last_call_at": None, "ended_at": None, "stop_blocks": 0}

    def _last_activity(self, name: str, entries: Iterable[dict[str, object]], *,
                       record: dict[str, object] | None = None) -> dt.datetime | None:
        session_record = (self.session(name) or {}) if record is None else record
        moments = [_parse_time(session_record.get("last_call_at")),
                   _parse_time(session_record.get("started_at"))]
        moments += [_parse_time(row.get("opened_at")) for row in entries]
        present = [moment for moment in moments if moment is not None]
        return max(present) if present else None

    def ended(self, name: str, now: dt.datetime, entries: Iterable[dict[str, object]] = ()) -> bool:
        """A recorded end with no later call, or no gateway call for two hours (C7)."""
        record = self.session(name) or {}
        ended_at = _parse_time(record.get("ended_at"))
        last_call = _parse_time(record.get("last_call_at"))
        if ended_at is not None and (last_call is None or last_call <= ended_at):
            return True
        last = self._last_activity(name, entries, record=record)
        return last is None or now - last >= ADOPT_IDLE

    def adoptable(self, caller: str | None, now: dt.datetime, *,
                  pending_entries: Iterable[dict[str, object]] | None = None) -> dict[str, list[dict[str, object]]]:
        """Unsettled entries of ended or idle sessions other than the caller."""
        by_session: dict[str, list[dict[str, object]]] = {}
        pending_source = self.entries() if pending_entries is None else pending_entries
        for row in pending_source:
            if row["session"] != caller:
                by_session.setdefault(cast(str, row["session"]), []).append(row)
        return {name: rows for name, rows in sorted(by_session.items())
                if self.ended(name, now, rows)}

    # ----------------------------------------------------------------- serve

    def served_card(self, card: dict[str, object], known_concepts: Iterable[str] | None,
                    *, compact: bool = False,
                    query_terms: Iterable[str] = ()) -> dict[str, object]:
        """One card as reads return it: visibly unreviewed, dangling concepts marked."""
        rng = _row_range(card)
        concepts = list(cast("list[str]", card.get("concepts") or []))
        known = set(known_concepts) if known_concepts is not None else None
        dangling = [name for name in concepts if known is not None and name not in known]
        paraphrase = cast(str, card["paraphrase"])
        pointers = cast("list[dict[str, object]]", card["pointers"])
        paraphrase_truncated = len(paraphrase) > COMPACT_PARAPHRASE_LIMIT
        value: dict[str, object] = {
            "card": card["card"], "version": card["version"],
            "pages": pages_label(rng["start"], rng["end"]),
            "material": card["material"],
            "file_sha256": f"sha256:{card['recorded_source_digest']}",
            "kinds": list(cast("list[str]", card["kinds"])),
            "paraphrase": (
                paraphrase if not compact or not paraphrase_truncated
                else paraphrase[: COMPACT_PARAPHRASE_LIMIT - 3].rstrip() + "..."
            ),
            "concepts": concepts, "dangling_concepts": dangling,
            "review": "unreviewed", "coverage_evidence": False,
        }
        for name in ENHANCED_CARD_FIELDS:
            if name in card and card[name] not in (None, "", [], {}):
                value[name] = card[name]
        if "supersedes" in card:
            value["supersedes"] = card["supersedes"]
        if compact:
            value["paraphrase_truncated"] = paraphrase_truncated
            value["pointers_total"] = len(pointers)
            value["pointer_labels"] = _compact_pointer_labels(pointers, query_terms)
        else:
            value["pointers"] = [dict(row) for row in pointers]
            value["written"] = dict(cast("dict[str, object]", card["written"]))
        return value

    # ------------------------------------------------------------------ gate

    def _touch_op(self, name: str, now: dt.datetime, *, start: bool = False) -> dict[str, object]:
        record = self._session_record(name)
        record["last_call_at"] = _iso(now)
        if start:
            # Only an explicit start/resume clears a recorded end within the same second;
            # passive touches keep ended_at so late hook/shutdown races cannot resurrect it.
            record["ended_at"] = None
            record["started_at"] = _iso(now)
        return self._write_op(f"sessions/{name}.json", record)

    def touch(self, name: str, *, start: bool = False, now: dt.datetime | None = None) -> None:
        """Record a gateway call (or a session start) for one session."""
        if not valid_session(name):
            raise ReadingStoreError(f"not a session id: {name!r}")
        moment = now or observations.now()
        with self.locked(create=True):
            self._commit([self._touch_op(name, moment, start=start)])

    def admit(self, session: str, reads: list[Read], *, now: dt.datetime | None = None) -> Admission:
        """Decide one study read and persist its new entries before any text returns."""
        moment = now or observations.now()
        with self.locked(create=True):
            all_pending = self.entries()
            mine = [row for row in all_pending if row.get("session") == session]
            cards_by_digest: dict[str, list[dict[str, object]]] = {
                digest: self.cards(digest)
                for digest in dict.fromkeys(read.digest for read in reads)
            }
            settled_entries: list[dict[str, object]] = self.entries(settled=True) if reads else []
            states: list[dict[str, object]] = []
            new: list[Read] = []
            for read in reads:
                covering = self.covering(
                    read.digest, read.start, read.end, session=session,
                    cards=cards_by_digest[read.digest], settled_entries=settled_entries,
                )
                if covering:
                    states.append({"read": read, "state": "covered", "covering": covering})
                    continue
                pending = next((row for row in mine
                                if row["recorded_source_digest"] == read.digest
                                and _contains(_row_range(row), read.start, read.end)), None)
                if pending is not None:
                    states.append({"read": read, "state": "pending", "entry": pending})
                    continue
                states.append({"read": read, "state": "opened",
                               "prior_dismissals": self.prior_dismissals(
                                   read.digest, read.start, read.end,
                                   settled_entries=settled_entries)})
                new.append(read)
            admission = Admission(refusal=None, states=states)
            open_rows = [row for row in mine if row["state"] == "open"]
            admission.open_entries = list(mine)
            operations = [self._touch_op(session, moment)]
            if new:
                overdue = [
                    row for row in mine
                    if row["state"] == "overdue"
                    and not (
                        row.get("adopted_from")
                        and any(
                            read.digest == row["recorded_source_digest"]
                            and _overlaps(_row_range(row), read.start, read.end)
                            for read in new
                        )
                    )
                ]
                adoptable = self.adoptable(session, moment, pending_entries=all_pending)
                if overdue:
                    admission.refusal, admission.blocking = "overdue", overdue
                elif adoptable:
                    admission.refusal, admission.adoptable = "adoptable", adoptable
                elif len(open_rows) + len(new) > MAX_OPEN_ENTRIES:
                    admission.refusal, admission.blocking = "limit", open_rows
            if admission.refusal is None:
                for read in new:
                    seed = f"{session}\0{read.digest}\0{read.start}\0{read.end}\0{_iso(moment)}"
                    name = "rd-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
                    record = {
                        "record": "entry", "schema_version": 1, "entry": name,
                        "session": session, "material": read.material,
                        "recorded_source_digest": read.digest,
                        "inspected_range": {"start": read.start, "end": read.end},
                        "text_sha256": read.text_sha256, "opened_at": _iso(moment),
                        "state": "open", "overdue_at": None, "adopted_from": [],
                        "settlement": None,
                    }
                    operations.append(self._write_op(f"pending/{name}.json", record))
                    admission.opened.append(record)
                for state in states:
                    if state["state"] == "opened":
                        read = cast(Read, state["read"])
                        state["entry"] = next(row for row in admission.opened
                                              if row["recorded_source_digest"] == read.digest
                                              and row["inspected_range"] == {"start": read.start,
                                                                             "end": read.end})
                admission.open_entries = list(mine) + admission.opened
            self._commit(operations)
            admission.overlapping_cards = cards_by_digest
            return admission

    # ------------------------------------------------------------ settlement

    def _owned(self, session: str, name: str, request_sha: str) -> tuple[dict[str, object] | None, Settlement | None]:
        """The caller's open entry, or a replay of an existing settlement."""
        if ENTRY_RE.fullmatch(name or "") is None:
            raise SettleRefusal("unknown-entry", f"not an entry handle: {name!r} (rd- and 16 hex)")
        row, settled = self.entry(name)
        if row is None:
            open_names = [cast(str, entry["entry"])
                          for entry in self.entries(session=session)]
            raise SettleRefusal(
                "unknown-entry", f"no reading entry {name}",
                remedy=("your unsettled entries: " + ", ".join(open_names)) if open_names
                else "you hold no unsettled entries")
        if settled:
            settlement = cast("dict[str, object]", row.get("settlement") or {})
            if (settlement.get("session") == session
                    and settlement.get("request_sha256") == request_sha):
                return None, Settlement(outcome=cast(str, settlement.get("outcome", "")),
                                        entries=[row], replayed=True)
            raise SettleRefusal(
                "already-settled",
                f"{name} is already settled as {settlement.get('outcome')} by session "
                f"{settlement.get('session')}; a different settlement would rewrite it")
        if row["session"] != session:
            raise SettleRefusal(
                "not-owner",
                f"{name} belongs to session {row['session']}, not this one "
                "(adopt only once that session has ended or made no call for two hours)",
                remedy=adopt_command(cast(str, row["session"])))
        return row, None

    def _close(self, session: str, row: dict[str, object], outcome: str, now: dt.datetime,
               request_sha: str, *, card: dict[str, object] | None = None, reason: str | None = None,
               covering_card: str | None = None, observed: str | None = None,
               ) -> tuple[list[dict[str, object]], dict[str, object]]:
        closed = dict(row, state="settled", settlement={
            "outcome": outcome, "at": _iso(now), "session": session,
            "request_sha256": request_sha,
            "card": ({"card": card["card"], "version": card["version"]} if card else None),
            "reason": reason, "covering_card": covering_card, "observed_sha256": observed,
        })
        line = {"record": "log", "schema_version": 1, "at": _iso(now), "session": session,
                "entry": row["entry"], "outcome": outcome,
                "card_version": card["version"] if card else None, "from_session": None}
        self._validate_record(dict(line, key="0" * 64))
        return [
            self._write_op(f"settled/{row['entry']}.json", closed),
            {"op": "delete", "path": f"pending/{row['entry']}.json"},
            {"op": "append", "path": f"log/{session}.jsonl", "line": line,
             "key": hashlib.sha256(f"{row['entry']}\0{outcome}\0{request_sha}".encode()).hexdigest()},
            self._touch_op(session, now),
        ], closed

    def _remaining(self, session: str) -> list[dict[str, object]]:
        return self.entries(session=session)

    def record_observations(
        self,
        session: str,
        observations_read: Iterable[tuple[str, int, int]],
        *,
        now: dt.datetime | None = None,
    ) -> list[str]:
        """Record actual PDF excerpt delivery in ``session`` for owned adopted pending entries."""
        if not valid_session(session):
            raise ReadingStoreError(f"not a session id: {session!r}")
        obs_list = list(observations_read)
        if not obs_list:
            return []
        moment = now or observations.now()
        with self.locked(create=True):
            adopted_entries = [
                row for row in self.entries(session=session)
                if row.get("adopted_from")
            ]
            if not adopted_entries:
                return []
            operations: list[dict[str, object]] = []
            recorded_entries: list[str] = []
            for digest, start, end in obs_list:
                for row in adopted_entries:
                    if row["recorded_source_digest"] != digest:
                        continue
                    rng = _row_range(row)
                    if not _overlaps(rng, start, end):
                        continue
                    obs_start = max(rng["start"], start)
                    obs_end = min(rng["end"], end)
                    hop = len(cast("list[str]", row["adopted_from"]))
                    entry_name = cast(str, row["entry"])
                    line: dict[str, object] = {
                        "record": "log",
                        "schema_version": 1,
                        "at": _iso(moment),
                        "session": session,
                        "entry": entry_name,
                        "outcome": "observed",
                        "card_version": None,
                        "from_session": None,
                        "recorded_source_digest": digest,
                        "inspected_range": {"start": obs_start, "end": obs_end},
                    }
                    self._validate_record(dict(line, key="0" * 64))
                    seed = f"{entry_name}\0observed\0{hop}\0{digest}\0{obs_start}\0{obs_end}"
                    operations.append({
                        "op": "append",
                        "path": f"log/{session}.jsonl",
                        "line": line,
                        "key": hashlib.sha256(seed.encode("utf-8")).hexdigest(),
                    })
                    if entry_name not in recorded_entries:
                        recorded_entries.append(entry_name)
            if operations:
                self._commit(operations)
            return recorded_entries

    def _unobserved_adopted_pages(
        self, session: str, name: str, digest: str, rng: dict[str, int]
    ) -> list[int]:
        """Pages of an adopted entry not yet observed in ``session`` since its latest adoption."""
        log_path = self.root / "log" / f"{path_segment(session)}.jsonl"
        observed_pages: set[int] = set()
        if log_path.is_file():
            self._repair_log_tail(log_path)
            for raw_line in log_path.read_text(encoding="utf-8").splitlines():
                if not raw_line.strip():
                    continue
                try:
                    event = json.loads(raw_line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("entry") != name:
                    continue
                outcome = event.get("outcome")
                if outcome == "adopted":
                    observed_pages.clear()
                elif (
                    outcome == "observed"
                    and event.get("session") == session
                    and event.get("recorded_source_digest") == digest
                    and isinstance(event.get("inspected_range"), dict)
                ):
                    ir = cast("dict[str, object]", event["inspected_range"])
                    start, end = ir.get("start"), ir.get("end")
                    if (
                        isinstance(start, int)
                        and not isinstance(start, bool)
                        and isinstance(end, int)
                        and not isinstance(end, bool)
                        and start <= end
                    ):
                        lo = max(rng["start"], start)
                        hi = min(rng["end"], end)
                        if lo <= hi:
                            observed_pages.update(range(lo, hi + 1))
        required = set(range(rng["start"], rng["end"] + 1))
        return sorted(required - observed_pages)

    def save(self, session: str, name: str, card_input: object, *,
             now: dt.datetime | None = None) -> Settlement:
        """Settle one entry with a card admitted by structure (step 3)."""
        moment = now or observations.now()
        request_sha = hashlib.sha256(_canonical({"save": card_input})).hexdigest()
        with self.locked(create=True):
            row, replay = self._owned(session, name, request_sha)
            if replay is not None:
                replay.remaining = self._remaining(session)
                replay.card = self._recorded_card(replay.entries[0])
                return replay
            assert row is not None
            digest = cast(str, row["recorded_source_digest"])
            rng = _row_range(row)
            if row.get("adopted_from"):
                missing = self._unobserved_adopted_pages(session, name, digest, rng)
                if missing:
                    runs = _contiguous_runs(missing)
                    missing_label = ", ".join(pages_label(s, e) for s, e in runs)
                    first_run = pages_label(*runs[0])
                    read_cmd = (
                        f'{LOS_COMMAND} material-study-span --material {row["material"]} '
                        f'--pages "{first_run}" --extract --session {session}'
                    )
                    dismiss_cmd = (
                        f"{LOS_COMMAND} material-card-settle {name} --dismiss irrelevant "
                        "--reason '<why>'"
                    )
                    raise SettleRefusal(
                        "adopted-unread",
                        f"{name} was adopted from an earlier session and cannot be settled with "
                        f"--card until this session observes {pages_label(rng['start'], rng['end'])} "
                        f"of {row['material']} via material-study-span (missing: {missing_label}); "
                        "read the missing pages first, or dismiss the entry as irrelevant or redundant",
                        remedy=f"{read_cmd}\nOr dismiss that entry:\n{dismiss_cmd}",
                    )
            card_fields = admit_card(card_input, rng)
            handle = card_name(digest, rng["start"], rng["end"])
            directory = f"cards/{digest}/p{rng['start']}-{rng['end']}"
            existing = sorted(int(match.group(1)) for path in (self.root / directory).glob("v*.json")
                              if (match := _VERSION_RE.fullmatch(path.name)))
            version = (existing[-1] + 1) if existing else 1
            card = {
                "record": "card", "schema_version": 2, "card": handle, "version": version,
                "material": row["material"], "recorded_source_digest": digest,
                "inspected_range": dict(rng), **card_fields, "review": "unreviewed",
                "written": {"session": session, "entry": name, "at": _iso(moment)},
                "supersedes": existing[-1] if existing else None,
            }
            closing, closed = self._close(session, row, "saved", moment, request_sha, card=card)
            self._commit([self._write_op(f"{directory}/v{version}.json", card), *closing])
            return Settlement(outcome="saved", entries=[closed], card=card,
                              remaining=self._remaining(session))

    def _recorded_card(self, row: dict[str, object]) -> dict[str, object] | None:
        settlement = cast("dict[str, object]", row.get("settlement") or {})
        reference = settlement.get("card")
        if not reference:
            return None
        rng = _row_range(row)
        card_ref = cast("dict[str, object]", reference)
        path = (self.root / "cards" / cast(str, row["recorded_source_digest"])
                / f"p{rng['start']}-{rng['end']}" / f"v{card_ref['version']}.json")
        return self._load(path) if path.is_file() else None

    def dismiss(self, session: str, name: str, reason_kind: str, *, reason: str | None = None,
                covering_card: str | None = None, now: dt.datetime | None = None) -> Settlement:
        """Settle one entry as ``irrelevant`` (with a reason) or ``redundant`` (with a card)."""
        moment = now or observations.now()
        request = {"dismiss": reason_kind, "reason": reason, "covering_card": covering_card}
        request_sha = hashlib.sha256(_canonical(request)).hexdigest()
        with self.locked(create=True):
            row, replay = self._owned(session, name, request_sha)
            if replay is not None:
                replay.remaining = self._remaining(session)
                return replay
            assert row is not None
            rng = _row_range(row)
            if reason_kind == "irrelevant":
                text = (reason or "").strip()
                if not REASON_MIN <= len(text) <= REASON_MAX or covering_card is not None:
                    raise SettleRefusal(
                        "bad-dismissal",
                        f"--dismiss irrelevant needs --reason of {REASON_MIN}-{REASON_MAX} "
                        "characters and no --covering-card")
                outcome, kept_reason, kept_card = "dismissed-irrelevant", text, None
            elif reason_kind == "redundant":
                if not covering_card or reason is not None:
                    raise SettleRefusal(
                        "bad-dismissal",
                        "--dismiss redundant needs --covering-card CARD (the card that already "
                        "holds these pages) and no --reason")
                card = self.card(covering_card)
                if (card is None or card["recorded_source_digest"] != row["recorded_source_digest"]
                        or not _contains(_row_range(card), rng["start"], rng["end"])):
                    candidates = [cast(str, row2["card"]) for row2 in self.covering(
                        cast(str, row["recorded_source_digest"]), rng["start"], rng["end"],
                        session=session)
                        if row2.get("record") == "card"
                        and _contains(_row_range(row2), rng["start"], rng["end"])]
                    raise SettleRefusal(
                        "not-covering",
                        f"{covering_card} does not hold {pages_label(rng['start'], rng['end'])} "
                        f"of this file (C4: every page inside one current card of the same digest)",
                        remedy=("covering cards: " + ", ".join(candidates)) if candidates
                        else "no current card holds these pages; save a card or dismiss as irrelevant")
                outcome, kept_reason, kept_card = "dismissed-redundant", None, covering_card
            else:
                raise SettleRefusal("bad-dismissal", f"--dismiss takes {' or '.join(DISMISS_REASONS)}")
            operations, closed = self._close(session, row, outcome, moment, request_sha,
                                             reason=kept_reason, covering_card=kept_card)
            self._commit(operations)
            return Settlement(outcome=outcome, entries=[closed], remaining=self._remaining(session))

    def close_source(self, session: str, name: str, *, gone: bool, observed: str | None,
                     materials_root: Path, now: dt.datetime | None = None) -> Settlement:
        """Close one entry whose source changed or vanished, after checking it (step 3)."""
        from learning_os.store.material_analysis import observe_local_material

        moment = now or observations.now()
        request = {"source": "gone" if gone else "changed", "observed": observed}
        request_sha = hashlib.sha256(_canonical(request)).hexdigest()
        with self.locked(create=True):
            row, replay = self._owned(session, name, request_sha)
            if replay is not None:
                replay.remaining = self._remaining(session)
                return replay
            assert row is not None
            seen = observe_local_material(materials_root, cast(str, row["material"]),
                                          cast(str, row["recorded_source_digest"]))
            status = seen["status"]
            if status == "outside-boundary":
                raise SettleRefusal("source-check",
                                    f"{row['material']} resolves outside the materials boundary")
            if gone:
                if status in ("current", "stale"):
                    raise SettleRefusal(
                        "source-check",
                        f"{row['material']} is still there (status {status}); --source-gone "
                        "closes only an entry whose file is absent")
                # The shared observer also reports unreadable paths as missing.
                # Closing a debt requires an observed absence.
                try:
                    (materials_root / cast(str, row["material"])).lstat()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise SettleRefusal(
                        "source-check",
                        f"cannot verify that {row['material']} is absent") from exc
                else:
                    raise SettleRefusal(
                        "source-check",
                        f"{row['material']} still exists; --source-gone requires an absent path")
                outcome, kept = "source-gone", None
            else:
                if status == "current":
                    raise SettleRefusal(
                        "source-check",
                        f"{row['material']} still hashes to the recorded digest; settle the "
                        "entry with a card or a dismissal")
                if status != "stale":
                    raise SettleRefusal(
                        "source-check",
                        f"{row['material']} is absent; close the entry with --source-gone")
                if observed is None:
                    raise SettleRefusal(
                        "source-check",
                        "--source-changed needs --observed-sha256 (the file's current bytes)")
                observed_digest = observed.removeprefix("sha256:")
                if DIGEST_RE.fullmatch(observed_digest) is None:
                    raise SettleRefusal(
                        "source-check",
                        "--observed-sha256 must be a SHA-256 digest "
                        "(bare hex or sha256: prefixed)")
                if observed_digest != seen["live_digest"]:
                    raise SettleRefusal(
                        "source-check",
                        f"--observed-sha256 must equal the file's current bytes "
                        f"(sha256:{seen['live_digest']})")
                outcome, kept = "source-changed", seen["live_digest"]
            operations, closed = self._close(session, row, outcome, moment, request_sha,
                                             observed=kept)
            self._commit(operations)
            return Settlement(outcome=outcome, entries=[closed], remaining=self._remaining(session))

    def adopt(self, session: str, other: str, *, now: dt.datetime | None = None) -> Settlement:
        """Move an ended or idle session's unsettled entries to the caller (C7)."""
        moment = now or observations.now()
        if not valid_session(other) or other == session:
            raise SettleRefusal("bad-adopt", "--adopt takes another session's id (a lowercase UUID)")
        with self.locked(create=True):
            theirs = self.entries(session=other)
            if not theirs:
                mine = [row for row in self.entries(session=session)
                        if other in cast("list[str]", row.get("adopted_from") or [])]
                done = [row for row in self.entries(session=session, settled=True)
                        if other in cast("list[str]", row.get("adopted_from") or [])]
                if mine or done:
                    return Settlement(outcome="adopted", entries=mine + done, replayed=True,
                                      remaining=self._remaining(session))
                raise SettleRefusal("nothing-to-adopt",
                                    f"session {other} holds no unsettled entries")
            if not self.ended(other, moment, theirs):
                raise SettleRefusal(
                    "adopt-live",
                    f"session {other} is still live: it has no recorded end and made a gateway "
                    "call within the last two hours; its entries are not yours to settle")
            operations: list[dict[str, object]] = []
            moved: list[dict[str, object]] = []
            for row in theirs:
                adopted_from = [*cast("list[str]", row.get("adopted_from") or []), other]
                record = dict(row, session=session, state="overdue",
                              overdue_at=row.get("overdue_at") or _iso(moment),
                              adopted_from=adopted_from)
                operations.append(self._write_op(f"pending/{row['entry']}.json", record))
                line = {"record": "log", "schema_version": 1, "at": _iso(moment),
                        "session": session, "entry": row["entry"], "outcome": "adopted",
                        "card_version": None, "from_session": other}
                self._validate_record(dict(line, key="0" * 64))
                hop = f"{row['entry']}\0adopted\0{other}\0{len(adopted_from)}"
                operations.append({
                    "op": "append", "path": f"log/{session}.jsonl", "line": line,
                    "key": hashlib.sha256(hop.encode()).hexdigest()})
                moved.append(record)
            operations.append(self._touch_op(session, moment))
            self._commit(operations)
            return Settlement(outcome="adopted", entries=moved, remaining=self._remaining(session))

    # ------------------------------------------------------------------ hooks

    def stop(self, session: str, *, continuing: bool, now: dt.datetime | None = None) -> StopDecision:
        """Turn end: ask twice, then mark open entries overdue (C1.3).

        Stop fires per turn, so it never records an end: only ``session_end``
        (the SessionEnd hook) or the two-hour idle threshold makes a session's
        unsettled entries adoptable (C7, ADR-021 decision 5).
        """
        moment = now or observations.now()
        with self.locked(create=True):
            record = self._session_record(session)
            asked = int(cast(int, record.get("stop_blocks") or 0)) if continuing else 0
            mine = self.entries(session=session)
            if mine and asked < STOP_ASKS:
                record["stop_blocks"] = asked + 1
                self._commit([self._write_op(f"sessions/{session}.json", record)])
                return StopDecision(block=True, entries=mine, asked=asked + 1)
            operations: list[dict[str, object]] = []
            overdue: list[dict[str, object]] = []
            for row in mine:
                if row["state"] == "open":
                    marked = dict(row, state="overdue", overdue_at=_iso(moment))
                    operations.append(self._write_op(f"pending/{row['entry']}.json", marked))
                    overdue.append(marked)
            record["stop_blocks"] = 0
            operations.append(self._write_op(f"sessions/{session}.json", record))
            self._commit(operations)
            return StopDecision(block=False, entries=mine, asked=asked, overdue=overdue)

    def session_end(self, name: str, *, now: dt.datetime | None = None) -> None:
        """Session termination: record the end and reset the Stop counter (C7).

        The SessionEnd hook calls this when a session terminates; with the
        two-hour idle threshold it is the only thing that makes a session's
        unsettled entries adoptable. The stored schema needs no change: a
        session record already carries ``ended_at``.
        """
        if not valid_session(name):
            raise ReadingStoreError(f"not a session id: {name!r}")
        moment = now or observations.now()
        with self.locked(create=True):
            record = self._session_record(name)
            record["ended_at"] = _iso(moment)
            record["stop_blocks"] = 0
            self._commit([self._write_op(f"sessions/{name}.json", record)])


def _admitted_line(bad: Callable[[str], SettleRefusal], value: object, label: str) -> str:
    if not isinstance(value, str):
        raise bad(f"{label} must be 1-{ENHANCED_LINE_MAX} characters")
    stripped = value.strip()
    if not 1 <= len(stripped) <= ENHANCED_LINE_MAX:
        raise bad(f"{label} must be 1-{ENHANCED_LINE_MAX} characters")
    return stripped


def _admitted_line_array(
    bad: Callable[[str], SettleRefusal], value: object, label: str,
) -> list[str]:
    if (not isinstance(value, list) or not 1 <= len(value) <= ENHANCED_ARRAY_MAX):
        raise bad(f"{label} must be a list of 1-{ENHANCED_ARRAY_MAX} strings")
    return [
        _admitted_line(bad, item, f"{label}[{index}]")
        for index, item in enumerate(value)
    ]


def _admitted_claim(
    bad: Callable[[str], SettleRefusal], value: object, index: int,
) -> dict[str, object]:
    if not isinstance(value, dict):
        raise bad(f"claims[{index}] must be one JSON object")
    required = {
        "claim_id", "note_id", "logical_direction", "conclusion",
        "equation_sketch", "objects", "assumptions", "quantifiers",
    }
    allowed = required | {"source_sha256"}
    extra = sorted(set(value) - allowed)
    if extra:
        raise bad(f"claims[{index}] has unknown fields {', '.join(extra)}")
    missing = sorted(required - set(value))
    if missing:
        raise bad(f"claims[{index}] is missing fields {', '.join(missing)}")
    out: dict[str, object] = {}
    for key in (
        "claim_id", "note_id", "logical_direction", "conclusion", "equation_sketch",
    ):
        out[key] = _admitted_line(bad, value[key], f"claims[{index}].{key}")
    for key in ("objects", "assumptions"):
        out[key] = _admitted_line_array(
            bad, value[key], f"claims[{index}].{key}")
    quantifiers = value["quantifiers"]
    if isinstance(quantifiers, str):
        out["quantifiers"] = _admitted_line(
            bad, quantifiers, f"claims[{index}].quantifiers")
    elif isinstance(quantifiers, list):
        out["quantifiers"] = _admitted_line_array(
            bad, quantifiers, f"claims[{index}].quantifiers")
    else:
        raise bad(
            f"claims[{index}].quantifiers must be a string or a list of 1-{ENHANCED_ARRAY_MAX} strings"
        )
    if "source_sha256" in value:
        source_value = value["source_sha256"]
        if (not isinstance(source_value, str)
                or CLAIM_SOURCE_SHA256_RE.fullmatch(source_value) is None):
            raise bad(
                f"claims[{index}].source_sha256 must be a SHA-256 digest "
                "(64 lowercase hex, optionally prefixed sha256:), not an arbitrary line"
            )
        out["source_sha256"] = source_value
    return out


def admit_card(value: object, rng: dict[str, int]) -> dict[str, object]:
    """The admitted card fields, or a refusal naming the first structural defect (step 3)."""
    def bad(message: str) -> SettleRefusal:
        return SettleRefusal("bad-card", f"card refused: {message}")

    if not isinstance(value, dict):
        raise bad("--card must be one JSON object")
    allowed = {"paraphrase", "kinds", "pointers", "concepts"} | set(ENHANCED_CARD_FIELDS)
    extra = sorted(set(value) - allowed)
    if extra:
        raise bad(f"unknown fields {', '.join(extra)}; allowed: {', '.join(sorted(allowed))}")
    paraphrase = value.get("paraphrase")
    if not isinstance(paraphrase, str) or not PARAPHRASE_MIN <= len(paraphrase.strip()) <= PARAPHRASE_MAX:
        raise bad(f"paraphrase must be {PARAPHRASE_MIN}-{PARAPHRASE_MAX} characters in your own words")
    kinds = value.get("kinds")
    if (not isinstance(kinds, list) or not kinds or len(set(map(str, kinds))) != len(kinds)
            or any(kind not in TREATMENT_KINDS for kind in kinds)):
        raise bad(f"kinds must be a non-empty list of distinct values from: {', '.join(TREATMENT_KINDS)}")
    pointers = value.get("pointers")
    if not isinstance(pointers, list) or not 1 <= len(pointers) <= MAX_POINTERS:
        raise bad(f"pointers must be a list of 1-{MAX_POINTERS} {{page, kind, label}} objects")
    kept: list[dict[str, object]] = []
    for index, pointer in enumerate(pointers):
        if not isinstance(pointer, dict) or set(pointer) != {"page", "kind", "label"}:
            raise bad(f"pointer {index} must be exactly {{page, kind, label}}")
        page, kind, label = pointer["page"], pointer["kind"], pointer["label"]
        if not isinstance(page, int) or isinstance(page, bool) or not rng["start"] <= page <= rng["end"]:
            raise bad(f"pointer {index} page {page!r} is outside the recorded range "
                      f"{pages_label(rng['start'], rng['end'])}")
        if kind not in kinds:
            raise bad(
                f"pointer {index} kind {kind!r} is not one of the card's kinds {kinds!r} "
                f"(add {kind!r} to kinds or use one of the listed kinds)"
            )
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= LABEL_MAX:
            raise bad(f"pointer {index} label must be 1-{LABEL_MAX} characters")
        kept.append({"page": page, "kind": kind, "label": label.strip()})
    unbacked = [kind for kind in kinds if not any(row["kind"] == kind for row in kept)]
    if unbacked:
        raise bad(
            f"kinds {', '.join(unbacked)} have no page pointer inside the range "
            "(add a pointer matching each listed kind, or remove unbacked kinds from kinds)"
        )
    concepts = value.get("concepts", [])
    if (not isinstance(concepts, list) or len(concepts) > MAX_CONCEPTS
            or any(not isinstance(name, str) or CONCEPT_RE.fullmatch(name) is None for name in concepts)
            or len(set(concepts)) != len(concepts)):
        raise bad(f"concepts must be a list of at most {MAX_CONCEPTS} distinct concept ids")
    admitted: dict[str, object] = {
        "paraphrase": paraphrase.strip(), "kinds": list(kinds), "pointers": kept,
        "concepts": list(concepts),
    }
    for name in _ENHANCED_LINE_FIELDS:
        if name in value:
            admitted[name] = _admitted_line(bad, value[name], name)
    for name in _ENHANCED_ARRAY_FIELDS:
        if name in value:
            admitted[name] = _admitted_line_array(bad, value[name], name)
    if "claims" in value:
        claims = value["claims"]
        if not isinstance(claims, list) or len(claims) > MAX_CLAIMS:
            raise bad(f"claims must be a list of at most {MAX_CLAIMS} claim objects")
        admitted["claims"] = [
            _admitted_claim(bad, claim, index) for index, claim in enumerate(claims)
        ]
    return admitted


def entry_view(row: dict[str, object]) -> dict[str, object]:
    """One entry as refusals and reads name it."""
    rng = _row_range(row)
    return {"entry": row["entry"], "state": row["state"], "material": row["material"],
            "file_sha256": f"sha256:{row['recorded_source_digest']}",
            "pages": pages_label(rng["start"], rng["end"]), "session": row["session"]}


__all__ = [
    "ADOPT_IDLE", "LOS_COMMAND", "MAX_OPEN_ENTRIES", "SCHEMA_V2_NAME", "STOP_ASKS",
    "STORE_DIRNAME", "TREATMENT_KINDS", "Admission", "Read", "ReadingStore",
    "ReadingStoreError",
    "SettleRefusal", "Settlement", "StopDecision", "adopt_command", "admit_card",
    "card_name", "entry_view", "join_adopt_commands", "join_settle_commands",
    "pages_label", "settle_command", "store_root", "treatment_kinds_hint", "valid_session",
]
