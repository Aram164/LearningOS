"""Owned T4 indexed PDF links and deterministic navigation (II-2B).

One implementation owns the compact link index and its lifecycle:

* ``generated/material-search/references.sqlite3`` stores compact integer-keyed
  tables ``docs``, ``doc_anchors`` and ``page_links`` plus build metadata
  (schema version, active material-index name/fingerprint, files digest,
  status counts and build time).  No PDF prose or card prose is stored.
* Builds are incremental (unchanged document digests are reused), prune
  removed/failed documents, run each PDF under a bounded timeout, isolate PDFs
  above the configurable size threshold in a subprocess so the parent stays
  bounded, and publish atomically with temp file + ``os.replace``.  A failed
  build leaves the previous valid index untouched.
* Deterministic ``links``/``chapters``/``orientation`` navigation reads the
  index only when its build identity matches the active material index and
  source files digest; stale/missing/corrupt indexes fall back to the bounded
  24-page ``pdf_text.internal_references`` with an explicit non-exhaustive
  scope notice.  On-demand invoking-sentence extraction runs only for the
  inspected stored pages (outgoing page + up to six incoming citing pages).
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import fcntl
import gc
import hashlib
import io
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from learning_os.store.fs import sync_directory, sync_fd
from learning_os.store.material_observations import LiveMaterialObservations
from learning_os.store.materials.pdf_text import internal_references
from learning_os.store.materials.resolution import MaterialPathError, open_material_relpath
from learning_os.store.materials.search_index import (
    GenerationError,
    IndexReader,
    OutlineRecord,
    load_outline,
    open_index,
)
from learning_os.store.private_journal import canonical_json_bytes

if TYPE_CHECKING:
    from pypdf import PdfReader
    from pypdf.generic import PdfObject

LINK_SCHEMA_VERSION = 2
LINK_DB_NAME = "references.sqlite3"
LARGE_PDF_BYTES_ENV = "LOS_PDF_LINK_LARGE_BYTES"
DEFAULT_LARGE_PDF_BYTES = 30 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 5
MAX_PDF_BYTES = 80 * 1024 * 1024
MAX_PDF_PAGES = 3000
MAX_ANNOTATIONS_PER_PAGE = 200
INCOMING_SOURCE_LIMIT = 6
MAX_NAVIGATION_HANDLES = 8
FALLBACK_SCOPE_NOTE = (
    "bounded 24-page internal_references fallback; long-distance links may be missing"
)
_HANDLE_RE = re.compile(r"^([0-9a-f]{12}):([1-9][0-9]*)$")
class _BboxHTMLParser(HTMLParser):
    """Structured XHTML parser for ``pdftotext -bbox`` page and word coordinates."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.pages: list[tuple[float, list[tuple[float, float, float, float, str]]]] = []
        self._cur_words: list[tuple[float, float, float, float, str]] | None = None
        self._cur_word_box: tuple[float, float, float, float] | None = None
        self._cur_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "page":
            attr_map = dict(attrs)
            try:
                height = float(attr_map.get("height") or 0.0)
            except ValueError:
                height = 0.0
            words: list[tuple[float, float, float, float, str]] = []
            self.pages.append((height, words))
            self._cur_words = words
        elif tag == "word" and self._cur_words is not None:
            attr_map = dict(attrs)
            try:
                self._cur_word_box = (
                    float(attr_map.get("xmin") or 0.0),
                    float(attr_map.get("ymin") or 0.0),
                    float(attr_map.get("xmax") or 0.0),
                    float(attr_map.get("ymax") or 0.0),
                )
            except ValueError:
                self._cur_word_box = None
            self._cur_text = []

    def handle_data(self, data: str) -> None:
        if self._cur_word_box is not None:
            self._cur_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "word" and self._cur_word_box is not None and self._cur_words is not None:
            x0, y0, x1, y1 = self._cur_word_box
            self._cur_words.append((x0, y0, x1, y1, "".join(self._cur_text)))
            self._cur_word_box = None
            self._cur_text = []
        elif tag == "page":
            self._cur_words = None
_FALLBACK_LINK_RE = re.compile(
    r"^p\.(\d+)(?: at \(([^)]*)\))? → p\.(\d+) \[(.*?)\]$"
)
_TERMINAL_STATUSES = frozenset({
    "ok", "encrypted", "skipped_missing_or_huge", "skipped_page_count",
})
_RETRY_STATUSES = frozenset({"timeout", "error", "missing"})
_STATUS_COUNTS = (
    "ok", "encrypted", "skipped_missing_or_huge", "skipped_page_count",
    "timeout", "error", "missing",
)


class LinkIndexError(RuntimeError):
    """A link-index build or freshness failure with a stable reason."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class LinkIndexBusy(LinkIndexError):
    """Another build holds the links lock."""


class NavigationError(ValueError):
    """A navigation request refused before any result is served."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class PdfLinkData:
    anchors: tuple[tuple[str, int, float], ...]
    links: tuple[tuple[int, int, str, str, float, float, float, float, float], ...]
    status: str
    incomplete: bool = False
    incomplete_reason: str = ""


@dataclass(frozen=True)
class ResolvedPage:
    sha256: str
    material: str
    pages_total: int
    page: int
    pdf_path: Path


# --------------------------------------------------------------- extraction


class _PDFTimeout(Exception):
    pass


def _alarm_handler(_signum: int, _frame: object) -> None:
    raise _PDFTimeout("per-PDF timeout")


def _annotation_object(reader: PdfReader, ref: PdfObject) -> PdfObject | None:
    """Read only the requested member of an unusually large object stream.

    pypdf eagerly parses every sibling, which can turn one link into millions
    of numeric objects. Keep its normal parser and xref authority, but bound
    the slice supplied to it. Refuse ambiguous offsets as incomplete evidence.
    """
    from pypdf.generic import IndirectObject, StreamObject, read_object

    if not isinstance(ref, IndirectObject) or ref.generation != 0:
        return ref.get_object()
    location = reader.xref_objStm.get(ref.idnum)
    if location is None:
        return ref.get_object()
    stream_id, index = location
    stream = reader.get_object(stream_id)
    if not isinstance(stream, StreamObject) or stream.get("/Type") != "/ObjStm":
        raise ValueError("invalid annotation stream")
    data = stream.get_data()
    if len(data) <= 2 * 1024 * 1024:
        return ref.get_object()
    first, count = stream["/First"], stream["/N"]
    if not isinstance(first, int) or not isinstance(count, int):
        raise ValueError("non-integer annotation directory")
    if not 0 < first <= min(len(data), 256 * 1024) or not 0 <= index < count <= 16384:
        raise ValueError("invalid annotation directory")
    tokens = data[:first].split()
    if len(tokens) != count * 2 or not all(token.isdigit() for token in tokens):
        raise ValueError("invalid annotation offsets")
    numbers = list(map(int, tokens[::2]))
    offsets = [first + int(token) for token in tokens[1::2]] + [len(data)]
    if (numbers[index] != ref.idnum or len(set(numbers)) != count
            or any(a >= b for a, b in zip(offsets, offsets[1:], strict=False))):
        raise ValueError("ambiguous annotation directory")
    start, stop = offsets[index:index + 2]
    if stop - start > 2 * 1024 * 1024:
        raise ValueError("oversized annotation")
    return read_object(io.BytesIO(data[start:stop].lstrip()), reader)


def extract_pdf_links_and_anchors(
    pdf_path: Path,
    *,
    timeout_s: int = DEFAULT_TIMEOUT_SECONDS,
) -> PdfLinkData:
    """Extract named destinations and cross-page /Link annotations with a timeout."""
    anchors: list[tuple[str, int, float]] = []
    links: list[tuple[int, int, str, str, float, float, float, float, float]] = []
    incomplete_reasons: list[str] = []
    previous = None
    armed = False
    try:
        previous = signal.signal(signal.SIGALRM, _alarm_handler)
        signal.alarm(max(1, int(timeout_s)))
        armed = True
    except (ValueError, OSError):
        previous = None
    try:
        from pypdf import PdfReader
        from pypdf.generic import IndirectObject

        if not pdf_path.is_file() or pdf_path.stat().st_size > MAX_PDF_BYTES:
            return PdfLinkData((), (), "skipped_missing_or_huge")
        reader = PdfReader(str(pdf_path), strict=False)
        if reader.is_encrypted:
            return PdfLinkData((), (), "encrypted")
        n_pages = len(reader.pages)
        if n_pages == 0 or n_pages > MAX_PDF_PAGES:
            return PdfLinkData((), (), "skipped_page_count")
        page_nums: dict[tuple[int, int], int] = {}
        for index, page in enumerate(reader.pages, 1):
            ref = page.indirect_reference
            if ref is not None:
                page_nums[(ref.idnum, ref.generation)] = index
        named_map: dict[str, tuple[int, float]] = {}
        try:
            for dname, dest in (reader.named_destinations or {}).items():
                pref = getattr(dest, "page", None)
                if isinstance(pref, IndirectObject):
                    pno = page_nums.get((pref.idnum, pref.generation))
                    if pno is not None:
                        top_raw = getattr(dest, "top", None)
                        top_y = (
                            float(top_raw)
                            if isinstance(top_raw, (int, float))
                            else 0.0
                        )
                        clean_name = str(dname)[:120]
                        named_map[str(dname)] = (pno, top_y)
                        anchors.append((clean_name, pno, top_y))
        except _PDFTimeout:
            raise
        except Exception:
            incomplete_reasons.append("named-destinations-error")
        seen_links: set[tuple[int, int, str, int, int]] = set()
        for src_page, page in enumerate(reader.pages, 1):
            annots = page.get("/Annots")
            if not annots:
                continue
            try:
                ann_list = annots.get_object()
            except _PDFTimeout:
                raise
            except Exception:
                incomplete_reasons.append("annotation-list-error")
                continue
            if not isinstance(ann_list, list):
                continue
            if len(ann_list) > MAX_ANNOTATIONS_PER_PAGE:
                incomplete_reasons.append(
                    f"annotation-cap:{MAX_ANNOTATIONS_PER_PAGE}"
                )
            try:
                page_h = float(page.mediabox.height)
            except Exception:
                page_h = 792.0
            for ann_ref in ann_list[:MAX_ANNOTATIONS_PER_PAGE]:
                try:
                    link = _annotation_object(reader, ann_ref)
                    if not isinstance(link, dict) or link.get("/Subtype") != "/Link":
                        continue
                    dest = link.get("/Dest")
                    if dest is None:
                        action = link.get("/A")
                        if action is None:
                            continue
                        action_obj = _annotation_object(reader, action)
                        if not isinstance(action_obj, dict) or action_obj.get("/S") != "/GoTo":
                            continue
                        dest = action_obj.get("/D")
                    if hasattr(dest, "get_object"):
                        dest = dest.get_object()
                    kind = ""
                    dest_name = ""
                    dst_page: int | None = None
                    if isinstance(dest, str):
                        hit = named_map.get(dest)
                        if hit is None:
                            continue
                        dst_page = hit[0]
                        kind = "named"
                        dest_name = dest[:120]
                    elif isinstance(dest, list) and dest:
                        pref = dest[0]
                        if isinstance(pref, IndirectObject):
                            dst_page = page_nums.get((pref.idnum, pref.generation))
                            kind = "direct"
                            dest_name = "direct"
                    if dst_page is None or dst_page == src_page:
                        continue
                    rect = link.get("/Rect")
                    if not (isinstance(rect, list) and len(rect) == 4):
                        continue
                    x0 = float(rect[0])
                    y0 = float(rect[1])
                    x1 = float(rect[2])
                    y1 = float(rect[3])
                    dedup = (src_page, dst_page, dest_name, round(x0), round(y0))
                    if dedup in seen_links:
                        continue
                    seen_links.add(dedup)
                    links.append((
                        src_page, dst_page, kind, dest_name,
                        x0, y0, x1, y1, page_h,
                    ))
                except _PDFTimeout:
                    raise
                except Exception:
                    incomplete_reasons.append("annotation-parse-error")
                    continue
        incomplete = bool(incomplete_reasons)
        return PdfLinkData(
            tuple(anchors),
            tuple(links),
            "ok",
            incomplete=incomplete,
            incomplete_reason=",".join(sorted(set(incomplete_reasons)))[:200],
        )
    except _PDFTimeout:
        return PdfLinkData((), (), "timeout")
    except Exception:
        return PdfLinkData((), (), "error")
    finally:
        if armed:
            signal.alarm(0)
            if previous is not None:
                signal.signal(signal.SIGALRM, previous)


def _worker_env() -> dict[str, str]:
    env = dict(os.environ)
    tools_root = str(Path(__file__).resolve().parents[3])
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{tools_root}{os.pathsep}{existing}" if existing else tools_root
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _large_pdf_bytes(explicit: int | None = None) -> int:
    if explicit is not None:
        return explicit
    raw = os.environ.get(LARGE_PDF_BYTES_ENV)
    if raw is None:
        return DEFAULT_LARGE_PDF_BYTES
    try:
        return int(raw)
    except ValueError as exc:
        raise LinkIndexError(
            "bad-config", f"{LARGE_PDF_BYTES_ENV} must be an integer"
        ) from exc


def extract_for_build(
    pdf_path: Path,
    *,
    timeout_s: int = DEFAULT_TIMEOUT_SECONDS,
    large_pdf_bytes: int | None = None,
) -> PdfLinkData:
    """Extract one PDF, isolating large files in a subprocess for bounded RSS."""
    try:
        size = pdf_path.stat().st_size
    except OSError:
        return PdfLinkData((), (), "missing")
    if size > _large_pdf_bytes(large_pdf_bytes):
        try:
            proc = subprocess.run(
                [
                    sys.executable, "-B", "-m",
                    "learning_os.store.materials.pdf_links",
                    "--extract-one", str(pdf_path),
                    "--timeout", str(int(timeout_s)),
                ],
                capture_output=True,
                text=True,
                timeout=max(5, int(timeout_s) + 15),
                env=_worker_env(),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return PdfLinkData((), (), "timeout")
        if proc.returncode != 0:
            return PdfLinkData((), (), "error")
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            anchors = tuple(
                (str(row[0]), int(row[1]), float(row[2]))
                for row in payload["anchors"]
            )
            links = tuple(
                (
                    int(row[0]), int(row[1]), str(row[2]), str(row[3]),
                    float(row[4]), float(row[5]), float(row[6]), float(row[7]),
                    float(row[8]),
                )
                for row in payload["links"]
            )
            status = str(payload["status"])
            incomplete = bool(payload.get("incomplete", False))
            incomplete_reason = str(payload.get("incomplete_reason", ""))
        except (KeyError, TypeError, ValueError, IndexError):
            return PdfLinkData((), (), "error")
        return PdfLinkData(
            anchors, links, status,
            incomplete=incomplete, incomplete_reason=incomplete_reason,
        )
    return extract_pdf_links_and_anchors(pdf_path, timeout_s=timeout_s)


# ------------------------------------------------------------- active index


@dataclass(frozen=True)
class ActiveMaterialIndex:
    name: str
    fingerprint: str
    files_digest: str
    docs: Mapping[str, tuple[str, int]]
    db_path: Path


def _files_digest(reader: IndexReader) -> str:
    rows = sorted(
        [
            path, snapshot.size, snapshot.mtime_ns, snapshot.ctime_ns, snapshot.sha256,
        ]
        for path, snapshot in reader.files.items()
    )
    return hashlib.sha256(canonical_json_bytes(rows)).hexdigest()


def active_material_index(repo_root: Path, *, reader: IndexReader | None = None) -> ActiveMaterialIndex:
    owned = reader is None
    if reader is None:
        try:
            reader = open_index(repo_root)
        except GenerationError as exc:
            raise LinkIndexError(exc.reason, exc.message) from exc
    try:
        return ActiveMaterialIndex(
            name=reader.db_path.name,
            fingerprint=str(reader.meta["fingerprint"]),
            files_digest=_files_digest(reader),
            docs={
                sha: (doc.material, doc.pages_total)
                for sha, doc in sorted(reader.docs.items())
            },
            db_path=reader.db_path,
        )
    finally:
        if owned:
            reader.close()


def link_index_path(repo_root: Path) -> Path:
    return repo_root / "generated" / "material-search" / LINK_DB_NAME


def _connect_ro(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _read_link_meta_con(con: sqlite3.Connection) -> dict[str, str] | None:
    try:
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        rows = con.execute("SELECT key, value FROM meta").fetchall()
        return {str(key): str(value) for key, value in rows}
    except sqlite3.Error:
        return None


def _read_link_meta(path: Path) -> dict[str, str] | None:
    try:
        con = _connect_ro(path)
    except sqlite3.Error:
        return None
    try:
        return _read_link_meta_con(con)
    finally:
        con.close()


def _link_meta_matches(
    meta: Mapping[str, str], active: ActiveMaterialIndex,
) -> bool:
    return (
        meta.get("schema_version") == str(LINK_SCHEMA_VERSION)
        and meta.get("index_name") == active.name
        and meta.get("index_fingerprint") == active.fingerprint
        and meta.get("index_files_digest") == active.files_digest
    )


@dataclass
class LinkReader:
    path: Path
    meta: Mapping[str, str]
    _pinned: sqlite3.Connection | None = field(default=None, repr=False, compare=False)

    def connection(self) -> sqlite3.Connection:
        if self._pinned is not None:
            return self._pinned
        return _connect_ro(self.path)

    def close(self) -> None:
        if self._pinned is not None:
            with contextlib.suppress(sqlite3.Error):
                self._pinned.close()
            self._pinned = None

    def __enter__(self) -> LinkReader:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def document(self, sha256: str) -> dict[str, object] | None:
        con: sqlite3.Connection | None = None
        try:
            con = self.connection()
            row = con.execute(
                "SELECT doc_id, material, pages, status, anchor_count, link_count, "
                "incomplete, incomplete_reason FROM docs WHERE sha256=?", (sha256,),
            ).fetchone()
        except sqlite3.Error:
            return None
        finally:
            if con is not None and con is not self._pinned:
                con.close()
        if row is None:
            return None
        return {
            "doc_id": int(row[0]),
            "material": str(row[1]),
            "pages": int(row[2]),
            "status": str(row[3]),
            "anchors": int(row[4]),
            "links": int(row[5]),
            "incomplete": bool(row[6]),
            "incomplete_reason": str(row[7] or ""),
        }

    def links_for_page(
        self, sha256: str, page: int,
    ) -> tuple[str | None, list[tuple[int, int, str, str, float, float, float, float, float]]]:
        con: sqlite3.Connection | None = None
        try:
            con = self.connection()
            doc = con.execute(
                "SELECT doc_id, status FROM docs WHERE sha256=?", (sha256,),
            ).fetchone()
            if doc is None:
                return "missing-document", []
            doc_id, status = int(doc[0]), str(doc[1])
            if status != "ok":
                # Preserve the actual per-document status (encrypted, skipped,
                # timeout, error, ...): only an ok extraction returns links.
                return status, []
            rows = con.execute(
                "SELECT src_page, dst_page, link_kind, dest_name, "
                "rx0, ry0, rx1, ry1, page_h FROM page_links "
                "WHERE doc_id=? AND (src_page=? OR dst_page=?) "
                "ORDER BY src_page, dst_page, link_kind, dest_name, rx0, ry0",
                (doc_id, page, page),
            ).fetchall()
        except sqlite3.Error:
            return "unreadable", []
        finally:
            if con is not None and con is not self._pinned:
                con.close()
        return "ok", [
            (
                int(row[0]), int(row[1]), str(row[2]), str(row[3]),
                float(row[4]), float(row[5]), float(row[6]), float(row[7]),
                float(row[8]),
            )
            for row in rows
        ]


def open_link_reader(
    repo_root: Path, *, page_reader: IndexReader | None = None,
) -> tuple[str, LinkReader | None, str | None]:
    """Return ``(status, reader, diagnostic)`` with freshness checked live.

    The returned reader pins one SQLite generation (single read connection) so
    metadata and page links cannot come from an arbitrarily replaced file.
    """
    path = link_index_path(repo_root)
    if not path.is_file() or path.is_symlink():
        return "missing", None, None
    try:
        con = _connect_ro(path)
    except sqlite3.Error:
        return "corrupt", None, "link index cannot be read"
    meta = _read_link_meta_con(con)
    if meta is None:
        con.close()
        return "corrupt", None, "link index cannot be read"
    try:
        active = active_material_index(repo_root, reader=page_reader)
    except LinkIndexError:
        con.close()
        return "stale", None, "active material index is unavailable"
    if not _link_meta_matches(meta, active):
        con.close()
        return "stale", None, "link index does not match the active material index"
    return "current", LinkReader(path, meta, con), None


# ------------------------------------------------------------------- build


def _verified_pdf_path(
    materials_root: Path, material: str, expected_sha: str,
) -> Path | None:
    try:
        physical, descriptor = open_material_relpath(materials_root, material)
    except MaterialPathError:
        return None
    try:
        digest = hashlib.sha256()
        while True:
            block = os.read(descriptor, 1 << 20)
            if not block:
                break
            digest.update(block)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if digest.hexdigest() != expected_sha:
        return None
    return physical


def _acquire_build_lock(repo_root: Path) -> int:
    base = repo_root / "generated" / "material-search"
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / ".references.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(descriptor)
            raise LinkIndexBusy("busy", "another link-index build is running") from exc
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(descriptor)
        raise
    return descriptor


def _create_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS docs (
            doc_id INTEGER PRIMARY KEY,
            sha256 TEXT NOT NULL UNIQUE,
            material TEXT NOT NULL,
            pages INTEGER NOT NULL,
            status TEXT NOT NULL,
            anchor_count INTEGER NOT NULL DEFAULT 0,
            link_count INTEGER NOT NULL DEFAULT 0,
            incomplete INTEGER NOT NULL DEFAULT 0,
            incomplete_reason TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS doc_anchors (
            doc_id INTEGER NOT NULL,
            dest_name TEXT NOT NULL,
            target_page INTEGER NOT NULL,
            target_y REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS page_links (
            doc_id INTEGER NOT NULL,
            src_page INTEGER NOT NULL,
            dst_page INTEGER NOT NULL,
            link_kind TEXT NOT NULL,
            dest_name TEXT NOT NULL,
            rx0 REAL NOT NULL,
            ry0 REAL NOT NULL,
            rx1 REAL NOT NULL,
            ry1 REAL NOT NULL,
            page_h REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_anchors_doc_name
            ON doc_anchors(doc_id, dest_name);
        CREATE INDEX IF NOT EXISTS idx_links_src
            ON page_links(doc_id, src_page);
        CREATE INDEX IF NOT EXISTS idx_links_dst
            ON page_links(doc_id, dst_page);
        """
    )


def _existing_schema_version(con: sqlite3.Connection) -> str | None:
    try:
        row = con.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
    except sqlite3.Error:
        return None
    return str(row[0]) if row else None


def _link_index_ready(path: Path, active: ActiveMaterialIndex) -> bool:
    """Shared fast-path validator: matching meta, complete membership, no retryable rows."""
    if not path.is_file() or path.is_symlink():
        return False
    try:
        con = _connect_ro(path)
    except sqlite3.Error:
        return False
    try:
        meta = _read_link_meta_con(con)
        if meta is None or not _link_meta_matches(meta, active):
            return False
        rows = con.execute("SELECT sha256, status FROM docs").fetchall()
    except sqlite3.Error:
        return False
    finally:
        con.close()
    statuses = {str(row[0]): str(row[1]) for row in rows}
    if set(statuses) != set(active.docs):
        return False
    return all(status in _TERMINAL_STATUSES for status in statuses.values())


def _current_meta(target: Path, active: ActiveMaterialIndex) -> dict[str, str] | None:
    if not _link_index_ready(target, active):
        return None
    return _read_link_meta(target)


def build_link_index(
    repo_root: Path,
    *,
    force: bool = False,
    timeout_s: int = DEFAULT_TIMEOUT_SECONDS,
    large_pdf_bytes: int | None = None,
) -> dict[str, object]:
    """Build/refresh the compact indexed link database atomically.

    ``force=True`` is a full rebuild: no fast path, no copy of the previous
    database and no reuse of previous document rows.  Ordinary refresh reuses
    only successfully extracted rows and retries failed/missing/stale ones.
    """
    root = Path(repo_root).resolve()
    active = active_material_index(root)
    target = link_index_path(root)
    if not force:
        meta = _current_meta(target, active)
        if meta is not None:
            return {
                "status": "current", "path": str(target), "meta": dict(meta),
                "counts": {"reused": len(active.docs)},
            }
    base_dir = target.parent
    base_dir.mkdir(parents=True, exist_ok=True)
    lock_descriptor = _acquire_build_lock(root)
    try:
        # Re-read the active material generation now that the lock is held.
        active = active_material_index(root)
        if not force:
            meta = _current_meta(target, active)
            if meta is not None:
                return {
                    "status": "current", "path": str(target), "meta": dict(meta),
                    "counts": {"reused": len(active.docs)},
                }
        temp = target.with_name(f".references.{os.getpid()}.tmp.sqlite3")
        with contextlib.suppress(FileNotFoundError):
            temp.unlink()
        # Copy the previous database only when it is a readable, current-schema
        # SQLite file; a corrupt index is rebuilt from a clean temp file.
        can_copy = False
        if not force and target.is_file() and not target.is_symlink():
            try:
                probe = _connect_ro(target)
                try:
                    version = _existing_schema_version(probe)
                    can_copy = version == str(LINK_SCHEMA_VERSION)
                finally:
                    probe.close()
            except sqlite3.Error:
                can_copy = False
        if can_copy:
            try:
                with target.open("rb") as src, temp.open("wb") as dst:
                    while True:
                        block = src.read(1 << 20)
                        if not block:
                            break
                        dst.write(block)
            except OSError:
                with contextlib.suppress(OSError):
                    temp.unlink()
        con: sqlite3.Connection | None = None
        try:
            opened = False
            if temp.is_file():
                try:
                    con = sqlite3.connect(str(temp))
                    con.execute("PRAGMA journal_mode=OFF")
                    con.execute("PRAGMA synchronous=OFF")
                    if con.execute("PRAGMA quick_check").fetchone() != ("ok",):
                        raise sqlite3.DatabaseError("copied link index failed quick_check")
                    if _existing_schema_version(con) != str(LINK_SCHEMA_VERSION):
                        raise sqlite3.DatabaseError("copied link index schema mismatch")
                    opened = True
                except sqlite3.Error:
                    if con is not None:
                        with contextlib.suppress(sqlite3.Error):
                            con.close()
                    con = None
                    with contextlib.suppress(OSError):
                        temp.unlink()
            if not opened:
                if not temp.is_file():
                    con = sqlite3.connect(str(temp))
                    con.execute("PRAGMA journal_mode=OFF")
                    con.execute("PRAGMA synchronous=OFF")
            assert con is not None
            _create_schema(con)
            if force:
                with con:
                    con.execute("DELETE FROM page_links")
                    con.execute("DELETE FROM doc_anchors")
                    con.execute("DELETE FROM docs")
            # Prune stale/removed/retryable documents.
            existing_rows = con.execute(
                "SELECT doc_id, sha256, status FROM docs"
            ).fetchall()
            stale_ids = [
                int(row[0]) for row in existing_rows
                if str(row[1]) not in active.docs
                or str(row[2]) in _RETRY_STATUSES
                or str(row[2]) not in _TERMINAL_STATUSES
            ]
            if stale_ids:
                with con:
                    for doc_id in stale_ids:
                        con.execute("DELETE FROM page_links WHERE doc_id=?", (doc_id,))
                        con.execute("DELETE FROM doc_anchors WHERE doc_id=?", (doc_id,))
                        con.execute("DELETE FROM docs WHERE doc_id=?", (doc_id,))
            existing = {
                str(sha): int(doc_id)
                for doc_id, sha, _status in con.execute(
                    "SELECT doc_id, sha256, status FROM docs"
                ).fetchall()
            }
            materials_root = repo_root.parent / "materials"
            counts: Counter[str] = Counter()
            started = time.monotonic()
            for sha, (material, pages) in sorted(active.docs.items()):
                if sha in existing:
                    con.execute(
                        "UPDATE docs SET material=?, pages=? WHERE doc_id=?",
                        (material, pages, existing[sha]),
                    )
                    counts["reused"] += 1
                    continue
                pdf_path = _verified_pdf_path(materials_root, material, sha)
                if pdf_path is None:
                    data = PdfLinkData((), (), "missing")
                else:
                    data = extract_for_build(
                        pdf_path, timeout_s=timeout_s,
                        large_pdf_bytes=large_pdf_bytes,
                    )
                    # Revalidate the source bytes after extraction: changed
                    # bytes during extraction are never published as this digest.
                    if _verified_pdf_path(materials_root, material, sha) is None:
                        data = PdfLinkData((), (), "missing")
                with con:
                    inserted = con.execute(
                        "INSERT INTO docs(sha256, material, pages, status, "
                        "anchor_count, link_count, incomplete, incomplete_reason) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            sha, material, pages, data.status,
                            len(data.anchors), len(data.links),
                            1 if data.incomplete else 0,
                            data.incomplete_reason,
                        ),
                    ).lastrowid
                    if inserted is None:
                        raise LinkIndexError("corrupt", "document insert returned no id")
                    doc_id = int(inserted)
                    if data.anchors:
                        con.executemany(
                            "INSERT INTO doc_anchors(doc_id, dest_name, target_page, "
                            "target_y) VALUES (?, ?, ?, ?)",
                            [(doc_id, *row) for row in data.anchors],
                        )
                    if data.links:
                        con.executemany(
                            "INSERT INTO page_links(doc_id, src_page, dst_page, "
                            "link_kind, dest_name, rx0, ry0, rx1, ry1, page_h) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            [(doc_id, *row) for row in data.links],
                        )
                counts[data.status] += 1
                if (
                    (counts["ok"] + counts["encrypted"] + counts["skipped_missing_or_huge"]
                     + counts["skipped_page_count"] + counts["timeout"] + counts["error"]) % 10 == 0
                    or (pdf_path is not None and pdf_path.stat().st_size > _large_pdf_bytes(large_pdf_bytes))
                ):
                    gc.collect()
            anchor_total = int(con.execute("SELECT COUNT(*) FROM doc_anchors").fetchone()[0])
            link_total = int(con.execute("SELECT COUNT(*) FROM page_links").fetchone()[0])
            incomplete_total = int(
                con.execute("SELECT COUNT(*) FROM docs WHERE incomplete=1").fetchone()[0]
            )
            built_at = _dt.datetime.now(_dt.UTC).isoformat()
            meta = {
                "schema_version": str(LINK_SCHEMA_VERSION),
                "index_name": active.name,
                "index_fingerprint": active.fingerprint,
                "index_files_digest": active.files_digest,
                "doc_count": str(len(active.docs)),
                "anchor_count": str(anchor_total),
                "link_count": str(link_total),
                "incomplete_count": str(incomplete_total),
                "built_at": built_at,
                "build_seconds": f"{time.monotonic() - started:.3f}",
                "status_counts": json.dumps(dict(sorted(counts.items()))),
            }
            with con:
                con.executemany(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    sorted(meta.items()),
                )
            check = con.execute("PRAGMA integrity_check").fetchall()
            if check != [("ok",)]:
                raise LinkIndexError("corrupt", "built link index failed integrity_check")
            con.commit()
            con.close()
            con = None
            # Never publish links built against a generation that has changed.
            current_active = active_material_index(root)
            if (
                current_active.name != active.name
                or current_active.fingerprint != active.fingerprint
                or current_active.files_digest != active.files_digest
            ):
                raise LinkIndexError(
                    "stale-build",
                    "active material index changed during link-index build; "
                    "previous index left untouched",
                )
            with temp.open("rb") as handle:
                sync_fd(handle.fileno())
            os.replace(temp, target)
            sync_directory(base_dir)
            return {
                "status": "built", "path": str(target), "meta": meta,
                "counts": dict(sorted(counts.items())),
                "anchors": anchor_total, "links": link_total,
            }
        except BaseException:
            if con is not None:
                with contextlib.suppress(sqlite3.Error):
                    con.close()
            with contextlib.suppress(OSError):
                temp.unlink()
            raise
        finally:
            with contextlib.suppress(OSError):
                temp.unlink()
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
        os.close(lock_descriptor)


# ------------------------------------------------------- on-demand sentences


def extract_invoking_sentences_for_pages(
    pdf_path: Path,
    page_link_rects: Mapping[int, Sequence[tuple[int, float, float, float, float, float]]],
    *,
    timeout_s: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[int, tuple[str, str]]:
    """Map link rects on inspected pages to ``(anchor_text, invoking_sentence)``."""
    if not page_link_rects:
        return {}
    out: dict[int, tuple[str, str]] = {}
    pages_sorted = sorted(page_link_rects)
    chunks: list[tuple[int, int]] = []
    cur_s = cur_e = pages_sorted[0]
    for page in pages_sorted[1:]:
        if page <= cur_e + 15:
            cur_e = page
        else:
            chunks.append((cur_s, cur_e))
            cur_s = cur_e = page
    chunks.append((cur_s, cur_e))
    for p_from, p_to in chunks:
        try:
            proc = subprocess.run(
                ["pdftotext", "-f", str(p_from), "-l", str(p_to), "-bbox", str(pdf_path), "-"],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if proc.returncode != 0:
                continue
        except (subprocess.TimeoutExpired, OSError):
            continue
        bbox_parser = _BboxHTMLParser()
        bbox_parser.feed(proc.stdout)
        bbox_parser.close()
        for offset, (page_h_pop, words) in enumerate(bbox_parser.pages):
            pno = p_from + offset
            rects = page_link_rects.get(pno)
            if not rects:
                continue
            if not words:
                continue
            for link_idx, rx0, ry0, rx1, ry1, page_h_pdf in rects:
                ph = page_h_pop or page_h_pdf
                top = ph - max(ry0, ry1) - 3.0
                bot = ph - min(ry0, ry1) + 3.0
                left = min(rx0, rx1) - 3.0
                right = max(rx0, rx1) + 3.0
                hit_indices = [
                    wi for wi, (wx0, wy0, wx1, wy1, _t) in enumerate(words)
                    if wx1 >= left and wx0 <= right and wy1 >= top and wy0 <= bot
                ]
                if not hit_indices:
                    mid_y = (top + bot) / 2.0
                    mid_x = (left + right) / 2.0
                    best_wi = min(
                        range(len(words)),
                        key=lambda wi: abs((words[wi][1] + words[wi][3]) / 2.0 - mid_y) * 5.0
                        + abs((words[wi][0] + words[wi][2]) / 2.0 - mid_x),
                    )
                    hit_indices = [best_wi]
                anchor_txt = " ".join(words[wi][4] for wi in hit_indices)
                first_i = hit_indices[0]
                last_i = hit_indices[-1]
                s_start = first_i
                for j in range(first_i - 1, max(-1, first_i - 22), -1):
                    if re.search(r"[.!?]$", words[j][4]) and not re.match(
                        r"^(Fig|Eq|Sec|Def|Thm|Prop|Cor|Ex|p|pp|No|Dr|et|al|vs|Ch)\.$",
                        words[j][4], re.I,
                    ):
                        break
                    s_start = j
                s_end = last_i
                for j in range(last_i + 1, min(len(words), last_i + 22)):
                    s_end = j
                    if re.search(r"[.!?]$", words[j][4]) and not re.match(
                        r"^(Fig|Eq|Sec|Def|Thm|Prop|Cor|Ex|p|pp|No|Dr|et|al|vs|Ch)\.$",
                        words[j][4], re.I,
                    ):
                        break
                sentence = " ".join(
                    words[k][4] for k in range(s_start, s_end + 1)
                )[:260]
                out[link_idx] = (anchor_txt[:80], sentence)
    return out


# -------------------------------------------------------------- navigation


def resolve_target_hint(
    blocks_on_page: Sequence[tuple[str, str, str, str]],
    dest_name: str,
    anchor_text: str,
    outline_title: str,
) -> tuple[str, str, str]:
    """Resolve a link target to a best layout-block hint with its quality."""
    nums = re.findall(r"\d+(?:\.\d+)+|\(\d+(?:\.\d+)*\)", f"{dest_name} {anchor_text}")
    clean_nums = [num.strip("()") for num in nums]
    kind_hint = ""
    low = f"{dest_name} {anchor_text}".lower()
    for kind in (
        "theorem", "definition", "lemma", "proposition", "corollary", "example",
        "equation", "section", "subsection", "figure", "table", "algorithm",
        "chapter",
    ):
        if kind in low:
            kind_hint = kind
            break
    if blocks_on_page:
        for block_id, block_kind, label, snippet in blocks_on_page:
            hay = f"{block_kind} {label} {snippet}".lower()
            if clean_nums and any(num in hay for num in clean_nums):
                if not kind_hint or kind_hint[:3] in hay:
                    return block_id, f"{block_kind}: {label}"[:100], "exact_num_kind"
        for block_id, block_kind, label, snippet in blocks_on_page:
            hay = f"{label} {snippet}".lower()
            if clean_nums and any(num in hay for num in clean_nums):
                return block_id, f"{block_kind}: {label}"[:100], "exact_num"
        if kind_hint:
            for block_id, block_kind, label, _snippet in blocks_on_page:
                if kind_hint[:4] in block_kind.lower() or kind_hint[:4] in label.lower():
                    return block_id, f"{block_kind}: {label}"[:100], "fallback_kind"
        block_id, block_kind, label, _snippet = blocks_on_page[0]
        return block_id, f"{block_kind}: {label}"[:100], "fallback_first_block"
    if outline_title:
        return (
            f"outline:{outline_title[:60]}",
            f"section: {outline_title[:80]}",
            "outline",
        )
    return "page-level", "page-level", "page_level"


def _resolve_page(reader: IndexReader, handle: str, observations: LiveMaterialObservations) -> ResolvedPage:
    match = _HANDLE_RE.fullmatch(handle)
    if match is None:
        raise NavigationError(
            "bad-handle", f"navigation handle must be FILE12:PAGE, got {handle!r}")
    prefix, page = match.group(1), int(match.group(2))
    shas = [sha for sha in reader.docs if sha.startswith(prefix)]
    if len(shas) != 1:
        raise NavigationError(
            "unknown-handle",
            f"navigation handle {handle!r} matches {len(shas)} indexed documents")
    sha = shas[0]
    doc = reader.docs[sha]
    if not 1 <= page <= doc.pages_total:
        raise NavigationError(
            "page-out-of-range",
            f"page {page} is outside the {doc.pages_total} pages of {sha[:12]}")
    aliases = sorted(path for path, row in reader.files.items() if row.sha256 == sha)
    for material in dict.fromkeys((doc.material, *aliases)):
        if not material:
            continue
        try:
            proof = observations.observe_file(material)
        except (MaterialPathError, OSError):
            continue
        if proof.sha256 == sha:
            return ResolvedPage(sha, material, doc.pages_total, page, proof.physical)
    raise NavigationError(
        "source-stale",
        f"no verified live path for digest {sha[:12]}; no link or chapter is served",
    )


def _card_version(card: Mapping[str, object]) -> int:
    value = card.get("version")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _chapter_part(
    outline: OutlineRecord,
    sha: str,
    page: int,
    pages_total: int,
    cards: Sequence[Mapping[str, object]] | None,
) -> dict[str, object]:
    candidates = [
        section for section in outline.sections
        if section.start_page <= page <= section.end_page
    ]
    top = min(candidates, key=lambda section: section.level, default=None)
    if top is not None:
        lo, hi = top.start_page, top.end_page
        chapter = top.title
        chapter_level = top.level
        chapter_path = list(top.path)
        chapter_source = "outline"
    else:
        lo, hi = 1, pages_total
        chapter = None
        chapter_level = None
        chapter_path = []
        chapter_source = "unsectioned"
    result: dict[str, object] = {
        "chapter": chapter,
        "chapter_level": chapter_level,
        "chapter_path": chapter_path,
        "chapter_source": chapter_source,
        "span": [lo, hi],
        "section_pages_total": hi - lo + 1,
        "section_status": outline.status,
    }
    if cards is None:
        # Without authorized study access this answer inspected no private
        # card coverage; omit coverage fields rather than implying absence.
        return result
    overlapping = []
    for card in cards:
        digest = str(card.get("recorded_source_digest") or "")
        if digest != sha:
            continue
        span = card.get("inspected_range")
        if not isinstance(span, Mapping):
            continue
        start, end = span.get("start"), span.get("end")
        if type(start) is not int or type(end) is not int:
            continue
        if start <= hi and end >= lo:
            overlapping.append((card, start, end))
    overlapping.sort(key=lambda row: (
        str(row[0].get("card") or ""),
        _card_version(row[0]),
    ))
    clipped: set[int] = set()
    unclipped: set[int] = set()
    for _card, start, end in overlapping:
        unclipped.update(range(start, end + 1))
        clipped.update(range(max(lo, start), min(hi, end) + 1))
    covered = sorted(clipped)
    result.update({
        "covered": covered,
        "covered_in_section": covered,
        "covered_by_overlapping_cards": sorted(unclipped),
        "cards": [
            [str(card.get("card") or ""), _card_version(card)]
            for card, _start, _end in overlapping
        ],
        "gaps": [num for num in range(lo, hi + 1) if num not in clipped],
    })
    return result


def _target_blocks(
    reader: IndexReader, sha: str, page: int,
) -> list[tuple[str, str, str, str]]:
    return [
        (block.block_id, block.kind, block.label, block.snippet)
        for block in reader.page_blocks(sha, page)
    ]


def _outline_title(outline: OutlineRecord, page: int) -> str:
    index, _reason = outline.locate(page)
    if index is None:
        return ""
    return outline.sections[index].title


def _fallback_links(
    pdf_path: Path,
    sha: str,
    page: int,
    outline: OutlineRecord,
    reader: IndexReader,
) -> list[dict[str, object]]:
    try:
        content = pdf_path.read_bytes()
    except OSError:
        content = b""
    lines = internal_references(content, [page])
    links: list[dict[str, object]] = []
    for line in lines:
        match = _FALLBACK_LINK_RE.match(line.strip())
        if match is None:
            continue
        src = int(match.group(1))
        dst = int(match.group(3))
        label = match.group(4)
        direction = "outgoing" if src == page else "incoming"
        target_page = dst if direction == "outgoing" else src
        kind = "named" if label != "direct" else "direct"
        blocks = _target_blocks(reader, sha, target_page)
        hint, label_hint, quality = resolve_target_hint(
            blocks, label if kind == "named" else "", "", _outline_title(outline, target_page),
        )
        links.append({
            "direction": direction,
            "src_page": src,
            "dst_page": dst,
            "target_page": target_page,
            "kind": kind,
            "dest": label,
            "handle": f"{sha[:12]}:{target_page}",
            "sentence": "",
            "anchor": "",
            "unverified_target_hint": label_hint,
            "target_match_quality": quality,
        })
    return links


def _indexed_links(
    repo_root: Path,
    link_reader: LinkReader,
    index_reader: IndexReader,
    resolved: ResolvedPage,
    outline: OutlineRecord,
    *,
    timeout_s: int,
) -> tuple[list[dict[str, object]], str | None, bool, str]:
    status, rows = link_reader.links_for_page(resolved.sha256, resolved.page)
    if status == "unreadable":
        return [], "unreadable", False, ""
    if status != "ok":
        return [], status, False, ""
    doc = link_reader.document(resolved.sha256)
    doc_incomplete = bool(doc and doc.get("incomplete"))
    doc_reason = str(doc.get("incomplete_reason") or "") if doc else ""
    refs: dict[int, list[tuple[int, float, float, float, float, float]]] = defaultdict(list)
    incoming_sources: list[int] = []
    for row_index, (src, _dst, _kind, _dest, x0, y0, x1, y1, page_h) in enumerate(rows):
        if src == resolved.page:
            refs[resolved.page].append((row_index, x0, y0, x1, y1, page_h))
        else:
            if src not in incoming_sources and len(incoming_sources) < INCOMING_SOURCE_LIMIT:
                incoming_sources.append(src)
            if src in incoming_sources:
                refs[src].append((row_index, x0, y0, x1, y1, page_h))
    anchor_map: dict[int, tuple[str, str]] = {}
    if refs:
        materials_root = repo_root.parent / "materials"
        verified = _verified_pdf_path(materials_root, resolved.material, resolved.sha256)
        if verified is None:
            raise NavigationError(
                "source-stale",
                f"live bytes of {resolved.material!r} changed before sentence extraction",
            )
        anchor_map = extract_invoking_sentences_for_pages(
            verified, refs, timeout_s=timeout_s)
        if _verified_pdf_path(materials_root, resolved.material, resolved.sha256) is None:
            raise NavigationError(
                "source-stale",
                f"live bytes of {resolved.material!r} changed during sentence extraction",
            )
    links: list[dict[str, object]] = []
    for row_index, (src, dst, kind, dest_name, _x0, _y0, _x1, _y1, _page_h) in enumerate(rows):
        direction = "outgoing" if src == resolved.page else "incoming"
        target_page = dst if direction == "outgoing" else src
        anchor, sentence = anchor_map.get(row_index, ("", ""))
        blocks = _target_blocks(index_reader, resolved.sha256, target_page)
        outline_title = _outline_title(outline, target_page)
        if direction == "outgoing":
            hint, label_hint, quality = resolve_target_hint(
                blocks, dest_name or "", anchor, outline_title)
        else:
            hint, label_hint, quality = resolve_target_hint(
                blocks, "", anchor, outline_title)
        links.append({
            "direction": direction,
            "src_page": src,
            "dst_page": dst,
            "target_page": target_page,
            "kind": kind,
            "dest": dest_name,
            "handle": f"{resolved.sha256[:12]}:{target_page}",
            "sentence": sentence,
            "anchor": anchor,
            "unverified_target_hint": label_hint,
            "target_match_quality": quality,
        })
    return links, None, doc_incomplete, doc_reason


def _navigate_pinned(
    repo_root: Path, handle: str, mode: Literal["links", "chapters", "orientation"], *,
    reader: IndexReader, observations: LiveMaterialObservations,
    link_observation: tuple[str, LinkReader | None, str | None],
    cards: Sequence[Mapping[str, object]] | None, timeout_s: int,
) -> dict[str, object]:
    resolved = _resolve_page(reader, handle, observations)
    outline = load_outline(repo_root, resolved.sha256, observations=observations)
    result: dict[str, object] = {
        "handle": handle,
        "sha256": resolved.sha256,
        "material": resolved.material,
        "page": resolved.page,
        "page_total": resolved.pages_total,
        "cards_scope": "session" if cards is not None else "none",
    }
    if mode in ("chapters", "orientation"):
        result.update(_chapter_part(
            outline, resolved.sha256, resolved.page, resolved.pages_total, cards))
    if mode in ("links", "orientation"):
        status, link_reader, diagnostic = link_observation
        if status == "current" and link_reader is not None:
            links, doc_status, doc_incomplete, doc_reason = _indexed_links(
                repo_root, link_reader, reader, resolved, outline,
                timeout_s=timeout_s,
            )
            if doc_status == "unreadable":
                status, diagnostic = "corrupt", "link index cannot be queried"
                links = _fallback_links(
                    resolved.pdf_path, resolved.sha256, resolved.page, outline, reader)
                result["link_scope"] = {
                    "mode": "bounded-fallback",
                    "complete": False,
                    "link_index_status": "corrupt",
                    "note": FALLBACK_SCOPE_NOTE,
                    "bounded_window": 24,
                }
            elif doc_status is not None:
                # Actual per-document extraction status is preserved;
                # bounded fallback never claims full coverage.
                links = _fallback_links(
                    resolved.pdf_path, resolved.sha256, resolved.page, outline, reader)
                result["link_scope"] = {
                    "mode": "bounded-fallback",
                    "complete": False,
                    "link_index_status": "current",
                    "document_status": doc_status,
                    "diagnostic": f"document link extraction status: {doc_status}",
                    "note": f"{FALLBACK_SCOPE_NOTE}; document status: {doc_status}",
                    "bounded_window": 24,
                }
            else:
                result["link_scope"] = {
                    "mode": "indexed",
                    "complete": not doc_incomplete,
                    "link_index_status": "current",
                    "index_name": link_reader.meta.get("index_name"),
                    "schema_version": link_reader.meta.get("schema_version"),
                    "built_at": link_reader.meta.get("built_at"),
                    "document_status": "ok",
                    "document_incomplete": doc_incomplete,
                    "incomplete_reason": doc_reason or None,
                    "note": (
                        "incomplete link extraction "
                        f"({doc_reason or 'capped or partial'}); record set is not "
                        "exhaustive"
                        if doc_incomplete
                        else "internal PDF annotation link records; sentence and "
                        "anchor text is bounded heuristic extraction"
                    ),
                }
            result["links"] = links
            result["link_index_status"] = status
        else:
            result["links"] = _fallback_links(
                resolved.pdf_path, resolved.sha256, resolved.page, outline, reader)
            result["link_index_status"] = status
            result["link_scope"] = {
                "mode": "bounded-fallback",
                "complete": False,
                "link_index_status": status,
                "diagnostic": diagnostic,
                "note": FALLBACK_SCOPE_NOTE,
                "bounded_window": 24,
            }
    return result


def navigate_handle(
    repo_root: Path, handle: str, mode: Literal["links", "chapters", "orientation"], *,
    cards: Sequence[Mapping[str, object]] | None = None, timeout_s: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, object]:
    """Deterministic navigation for one handle from live verified bytes."""
    payload = navigation_payload(repo_root, (handle,), mode, cards=cards, timeout_s=timeout_s)
    return cast(list[dict[str, object]], payload["results"])[0]


def navigation_payload(
    repo_root: Path,
    handles: Sequence[str],
    mode: Literal["links", "chapters", "orientation"],
    *,
    cards: Sequence[Mapping[str, object]] | None = None,
    timeout_s: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, object]:
    """Wrap one or more deterministic navigation results in one envelope."""
    if not 1 <= len(handles) <= MAX_NAVIGATION_HANDLES:
        raise NavigationError(
            "too-many-handles",
            f"navigation accepts 1-{MAX_NAVIGATION_HANDLES} handles")
    repo_root = Path(repo_root).resolve()
    observations = LiveMaterialObservations(repo_root)
    try:
        reader = open_index(repo_root)
    except GenerationError as exc:
        raise NavigationError(exc.reason, exc.message) from exc
    with contextlib.closing(reader):
        links = (open_link_reader(repo_root, page_reader=reader) if mode != "chapters"
                 else ("not-requested", None, None))
        try:
            results = [
                _navigate_pinned(repo_root, handle, mode, reader=reader, observations=observations,
                                 link_observation=links, cards=cards, timeout_s=timeout_s)
                for handle in handles
            ]
        finally:
            if links[1] is not None:
                links[1].close()
        if not observations.validate():
            raise NavigationError("source-stale", "material observations changed during navigation")
    return {
        "schema_version": 1,
        "contract": "material-navigation-v1",
        "mode": mode,
        "results": results,
    }


def parse_navigation_handles(raw_query: str) -> list[str]:
    handles = [part for part in re.split(r"[\s,]+", raw_query.strip()) if part]
    if not 1 <= len(handles) <= MAX_NAVIGATION_HANDLES:
        raise NavigationError(
            "bad-handles",
            f"give 1-{MAX_NAVIGATION_HANDLES} navigation handles FILE12:PAGE")
    return handles


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 4 and args[0] == "--extract-one" and args[2] == "--timeout":
        pdf_path = Path(args[1])
        try:
            timeout_s = int(args[3])
        except ValueError:
            return 2
        data = extract_pdf_links_and_anchors(pdf_path, timeout_s=timeout_s)
        print(json.dumps({
            "anchors": [list(row) for row in data.anchors],
            "links": [list(row) for row in data.links],
            "status": data.status,
            "incomplete": data.incomplete,
            "incomplete_reason": data.incomplete_reason,
        }))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
