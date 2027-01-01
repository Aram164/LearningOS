#!/usr/bin/env python3
"""Build and atomically publish the self-describing SQLite FTS5 material search index.

Usage:
    python tools/build_material_search_index.py [--force] [--check] [--root ROOT]

Architecture (ADR-020):
- Single self-describing file per text-cache identity:
  `generated/material-search/index-<F[:16]>.sqlite3`
- Pure text index (`material_fts(body, sha256 UNINDEXED, page_no UNINDEXED)`)
- Serialized by `fcntl.flock` on `generated/material-search/.build.lock` (exit 3 if busy)
- Validates every text-cache entry via `material_text.cache_index` and `_index_valid`
- Verifies SQLite and FTS5 integrity before atomic `os.replace` publication
"""

from __future__ import annotations

import argparse
import datetime as _dt
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from material_text import EXTRACTOR, _index_valid, cache_index  # noqa: E402
from materials_manifest import load_manifest  # noqa: E402

from learning_os.store.contracts.write_scopes import path_segment  # noqa: E402
from learning_os.store.fs import (  # noqa: E402
    exclusive_temp_path,
    iter_non_symlink_files,
    sync_directory,
    sync_fd,
)
from learning_os.store.materials import machine_read  # noqa: E402
from learning_os.store.materials.document_blocks import (  # noqa: E402
    BLOCK_PARSER,
    Block,
    parse_document_blocks,
)
from learning_os.store.materials.evidence_verify import pdf_layout_pages  # noqa: E402
from learning_os.store.materials.resolution import (  # noqa: E402
    MaterialPathError,
    open_material_relpath,
    sha256_file,
)
from learning_os.store.materials.search_index import (  # noqa: E402
    INDEX_TOKENIZER,
    LAYOUT_PARSED,
    LEXICAL_BUILDER,
    SCHEMA_VERSION,
    DocRecord,
    ExcludedRecord,
    FileStatSnapshot,
    GenerationError,
    check_index_integrity,
    compute_text_cache_fingerprint,
    get_search_base_dir,
    get_text_cache_dir,
    open_index,
)

BATCH_SIZE = 5000
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
# Layout parsing runs one pdftotext process per document; bound how many run
# at once (DEVELOPER.md rule on bounded concurrency).
LAYOUT_WORKERS = 4
LAYOUT_NO_FILE = "no-live-file"
LAYOUT_UNAVAILABLE = "layout-unavailable"
LAYOUT_PAGE_MISMATCH = "page-count-mismatch"


def _read_raw_material_path(idx_file: Path) -> str:
    try:
        raw = json.loads(idx_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("material"), str):
            return str(raw["material"])
    except (OSError, ValueError):
        pass
    return ""


def _file_snapshot_fields(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _inventory_pdf_paths(repo_root: Path) -> list[tuple[str, Path]]:
    """Return sorted (rel_posix_path, abs_path) for every inventory PDF present on disk."""
    materials_dir = repo_root.parent / "materials"
    if not materials_dir.is_dir():
        return []

    manifest_file = repo_root / "records" / "materials-manifest.yaml"
    manifest_data = load_manifest(manifest_file) if manifest_file.is_file() else None
    result: list[tuple[str, Path]] = []

    if isinstance(manifest_data, dict) and isinstance(manifest_data.get("files"), dict):
        for rel_path in sorted(manifest_data["files"].keys()):
            rel_str = str(rel_path)
            if not rel_str.lower().endswith(".pdf"):
                continue
            abs_path = materials_dir / rel_str
            if abs_path.is_file() and not abs_path.is_symlink():
                result.append((rel_str, abs_path))
    else:
        for abs_path in iter_non_symlink_files(materials_dir, allow_root_symlink=True):
            if abs_path.suffix.lower() != ".pdf":
                continue
            rel_str = abs_path.relative_to(materials_dir).as_posix()
            result.append((rel_str, abs_path))

    return result


def _is_already_current(
    repo_root: Path,
    target_path: Path,
    fingerprint: str,
    cache_stats: dict[str, tuple[int, int]],
    pdf_paths: list[tuple[str, Path]],
) -> tuple[bool, dict[str, str]]:
    """Check whether target_path exists, is valid, and every recorded stat is unchanged."""
    if not target_path.is_file():
        return False, {}
    try:
        reader = open_index(repo_root, index_path=target_path)
    except GenerationError:
        return False, {}

    try:
        if reader.meta.get("builder") != LEXICAL_BUILDER or reader.meta.get("extractor") != EXTRACTOR:
            return False, {}
        if reader.meta.get("fingerprint") != fingerprint:
            return False, {}
        if reader.cache_records != cache_stats:
            return False, {}
        if set(reader.files.keys()) != {rel for rel, _ in pdf_paths}:
            return False, {}
        for rel_str, abs_path in pdf_paths:
            snap = reader.files.get(rel_str)
            if snap is None:
                return False, {}
            try:
                st = abs_path.stat()
            except OSError:
                return False, {}
            if (
                st.st_size != snap.size
                or st.st_mtime_ns != snap.mtime_ns
                or st.st_ctime_ns != snap.ctime_ns
            ):
                return False, {}
        inventory = {(row.path, row.sha256) for row in reader.files.values()}
        covered = {sha for _, sha in inventory}
        if any((doc.material, sha) not in inventory if sha in covered else doc.material
               for sha, doc in reader.docs.items()):
            return False, {}
        return True, dict(reader.meta)
    finally:
        reader.close()


def _previous_layouts(repo_root: Path, base_dir: Path) -> dict[str, list[Block]]:
    """Parsed blocks of the newest published generation built by this block parser.

    Blocks are a function of a document's bytes, so a digest parsed before
    is reused instead of running pdftotext again; that includes the file a
    ``--force`` rebuild is about to replace, since the build writes a
    temporary file first. A generation that cannot be opened, or that another
    schema or parser built, contributes nothing.
    """
    candidates: list[tuple[int, str, Path]] = []
    for entry in base_dir.glob("index-*.sqlite3"):
        if entry.is_symlink() or not entry.is_file():
            continue
        try:
            candidates.append((entry.stat().st_mtime_ns, entry.name, entry))
        except OSError:
            continue
    for _mtime, _name, path in sorted(candidates, reverse=True):
        try:
            reader = open_index(repo_root, index_path=path)
        except GenerationError:
            continue
        try:
            if reader.meta.get("block_parser") != BLOCK_PARSER:
                continue
            parsed: dict[str, list[Block]] = {
                sha: [] for sha, status in reader.layout.items() if status == LAYOUT_PARSED
            }
            rows = reader.connect().execute(
                "SELECT sha256, page_no, block_id, block_kind, label, text_snippet "
                "FROM page_blocks ORDER BY sha256, page_no, block_id;"
            )
            for sha, page_no, block_id, kind, label, snippet in rows:
                if sha in parsed:
                    parsed[sha].append(
                        Block(int(page_no), str(block_id), str(kind), str(label), str(snippet))
                    )
            return parsed
        except sqlite3.Error:
            continue
        finally:
            reader.close()
    return {}


def _parse_layout(sha: str, pages_total: int, abs_path: Path) -> tuple[str, int, list[Block]]:
    """``(status, layout_pages, blocks)`` for one document's live bytes."""
    try:
        content = abs_path.read_bytes()
    except OSError:
        return LAYOUT_NO_FILE, 0, []
    if hashlib.sha256(content).hexdigest() != sha:
        return LAYOUT_NO_FILE, 0, []
    pages = pdf_layout_pages(content)
    if pages is None:
        return LAYOUT_UNAVAILABLE, 0, []
    if len(pages) != pages_total:
        return LAYOUT_PAGE_MISMATCH, len(pages), []
    return LAYOUT_PARSED, len(pages), parse_document_blocks(pages)


def _layout_pass(
    doc_records: list[DocRecord],
    file_snapshots: list[FileStatSnapshot],
    pdf_paths: list[tuple[str, Path]],
    previous: dict[str, list[Block]],
) -> tuple[dict[str, tuple[str, int]], list[tuple[str, Block]], int]:
    """Layout status per indexed digest, every block row, and the reuse count.

    A page count that differs from the text cache's is refused rather than
    realigned: a block's page number must name the page its text came from.
    """
    abs_by_rel = dict(pdf_paths)
    path_by_sha: dict[str, Path] = {}
    for snap in sorted(file_snapshots, key=lambda f: f.path):
        if snap.sha256 not in path_by_sha and snap.path in abs_by_rel:
            path_by_sha[snap.sha256] = abs_by_rel[snap.path]

    statuses: dict[str, tuple[str, int]] = {}
    blocks: dict[str, list[Block]] = {}
    todo: list[DocRecord] = []
    reused = 0
    for doc in doc_records:
        if doc.sha256 in previous:
            statuses[doc.sha256] = (LAYOUT_PARSED, doc.pages_total)
            blocks[doc.sha256] = previous[doc.sha256]
            reused += 1
        elif doc.sha256 not in path_by_sha:
            statuses[doc.sha256] = (LAYOUT_NO_FILE, 0)
        else:
            todo.append(doc)
    with ThreadPoolExecutor(max_workers=LAYOUT_WORKERS) as pool:
        results = list(
            pool.map(
                lambda d: _parse_layout(d.sha256, d.pages_total, path_by_sha[d.sha256]), todo
            )
        )
    for doc, (status, pages, parsed) in zip(todo, results, strict=True):
        statuses[doc.sha256] = (status, pages)
        blocks[doc.sha256] = parsed
    rows: list[tuple[str, Block]] = [
        (sha, block) for sha in sorted(blocks) for block in blocks[sha]
    ]
    return statuses, rows, reused


def _fsync_file(path: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags)
    try:
        sync_fd(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    sync_directory(path)


def build_index_generation(
    repo_root: Path, force: bool = False
) -> tuple[str, Path, dict[str, object]]:
    """Build a complete, verified self-describing index file and atomically publish it."""
    t0 = time.perf_counter()
    repo_root = repo_root.resolve()
    cache_dir = get_text_cache_dir(repo_root)
    if not cache_dir.is_dir():
        raise SystemExit(
            f"Text cache missing at {cache_dir}. Run `python tools/material_text.py --refresh` first."
        )

    base_dir = get_search_base_dir(repo_root)
    base_dir.mkdir(parents=True, exist_ok=True)
    lock_path = base_dir / ".build.lock"

    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                print(
                    f"Another material search index build is already holding {lock_path}.",
                    file=sys.stderr,
                )
                raise SystemExit(3) from exc
            raise

        # Step 4.4 (2): Remove stale .build-* files now that we hold the lock
        for pattern in (".build-*", ".*.sqlite3.tmp-*"):
            for stale_tmp in base_dir.glob(pattern):
                try:
                    if stale_tmp.is_symlink() or not stale_tmp.is_dir():
                        stale_tmp.unlink(missing_ok=True)
                    else:
                        shutil.rmtree(stale_tmp)
                except OSError:
                    pass

        # Step 4.3: Validate each 64-hex cache entry and collect pages
        cache_stats: dict[str, tuple[int, int]] = {}
        valid_fp_inputs: list[tuple[str, int, str, list[str]]] = []
        excluded_records: list[ExcludedRecord] = []
        valid_entries: list[tuple[str, str, int]] = []

        for entry in sorted(cache_dir.iterdir()):
            if not entry.is_dir() or _HEX64_RE.match(entry.name) is None:
                continue
            sha = entry.name
            idx_file = entry / "index.json"
            try:
                st = idx_file.stat()
                cache_stats[sha] = (st.st_size, st.st_mtime_ns)
            except OSError:
                cache_stats[sha] = (-1, -1)

            record = cache_index(cache_dir, sha)
            if record is None:
                excluded_records.append(
                    ExcludedRecord(
                        sha256=sha,
                        material=_read_raw_material_path(idx_file),
                        reason="cache-entry-invalid",
                    )
                )
                continue

            material_rel = str(record.get("material") or "")
            rec_extractor = str(record.get("extractor") or "")
            if rec_extractor != EXTRACTOR:
                excluded_records.append(
                    ExcludedRecord(
                        sha256=sha,
                        material=material_rel,
                        reason="extractor-mismatch",
                    )
                )
                continue

            pages_val = record.get("pages")
            pages_sha_val = record.get("pages_sha256")
            if not isinstance(pages_val, int) or isinstance(pages_val, bool) or pages_val < 0:
                excluded_records.append(
                    ExcludedRecord(
                        sha256=sha,
                        material=material_rel,
                        reason="cache-entry-invalid",
                    )
                )
                continue

            if pages_sha_val is None:
                excluded_records.append(
                    ExcludedRecord(
                        sha256=sha,
                        material=material_rel,
                        reason="legacy — run --refresh",
                    )
                )
                continue

            if (
                not isinstance(pages_sha_val, list)
                or not all(isinstance(x, str) for x in pages_sha_val)
                or not _index_valid(cache_dir, sha, pages_val)
            ):
                excluded_records.append(
                    ExcludedRecord(
                        sha256=sha,
                        material=material_rel,
                        reason="cache-entry-invalid",
                    )
                )
                continue

            valid_fp_inputs.append((sha, pages_val, rec_extractor, [str(x) for x in pages_sha_val]))
            valid_entries.append((sha, material_rel, pages_val))

        # Verify strict UTF-8 decoding and read page texts per valid entry
        doc_records: list[DocRecord] = []
        fts_rows: list[tuple[str, str, int]] = []
        still_valid_fp: list[tuple[str, int, str, list[str]]] = []
        fp_by_sha = {item[0]: item for item in valid_fp_inputs}

        machine_pages: dict[str, list[int]] = {}
        total_pages_indexed = 0
        total_pages_without_text = 0
        documents_indexed = 0
        documents_without_text = 0

        for sha, material_rel, pages_total in valid_entries:
            entry_dir = cache_dir / sha
            entry_rows: list[tuple[str, str, int]] = []
            read_by_machine = machine_read.readings(entry_dir)
            added: list[int] = []
            doc_indexed = 0
            doc_without_text = 0
            decode_failed = False

            for page_no in range(1, pages_total + 1):
                page_file = entry_dir / f"pp-{page_no:04d}.txt"
                try:
                    body_text = page_file.read_text(encoding="utf-8", errors="strict")
                except (OSError, UnicodeDecodeError):
                    decode_failed = True
                    break
                reading = read_by_machine.get(page_no, "")
                if len(reading.split()) > len(body_text.split()):
                    body_text = f"{body_text.strip()}\n{reading}".strip()
                    added.append(page_no)
                if body_text.strip():
                    entry_rows.append((body_text, sha, page_no))
                    doc_indexed += 1
                else:
                    doc_without_text += 1

            if decode_failed:
                excluded_records.append(
                    ExcludedRecord(
                        sha256=sha,
                        material=material_rel,
                        reason="cache-entry-invalid",
                    )
                )
                continue

            if added:
                machine_pages[sha] = added
                _, pages_total_fp, extractor_fp, hashes = fp_by_sha[sha]
                digest = hashlib.sha256((entry_dir / machine_read.FILE_NAME).read_bytes()).hexdigest()
                fp_by_sha[sha] = (sha, pages_total_fp, extractor_fp, [*hashes, digest])
            still_valid_fp.append(fp_by_sha[sha])
            fts_rows.extend(entry_rows)
            total_pages_indexed += doc_indexed
            total_pages_without_text += doc_without_text
            if doc_indexed > 0:
                documents_indexed += 1
            else:
                documents_without_text += 1

            doc_records.append(
                DocRecord(
                    sha256=sha,
                    material=material_rel,
                    pages_total=pages_total,
                    pages_indexed=doc_indexed,
                    pages_without_text=doc_without_text,
                )
            )

        excluded_records.sort(key=lambda r: r.sha256)
        if not doc_records:
            legacy_count = sum(
                1 for ex in excluded_records if ex.reason == "legacy — run --refresh"
            )
            detail = (
                f"{len(excluded_records)} excluded ({legacy_count} legacy — run --refresh)"
                if legacy_count
                else f"{len(excluded_records)} excluded"
            )
            raise SystemExit(
                f"Refusing to publish an empty material search index: no valid text-cache "
                f"records found ({detail}). Run `python tools/material_text.py --refresh` first."
            )

        fingerprint = compute_text_cache_fingerprint(
            still_valid_fp,
            [(ex.sha256, ex.reason) for ex in excluded_records],
        )
        f16 = fingerprint[:16]
        target_path = base_dir / f"index-{path_segment(f16)}.sqlite3"
        pdf_paths = _inventory_pdf_paths(repo_root)

        if not force:
            is_curr, existing_meta = _is_already_current(
                repo_root=repo_root,
                target_path=target_path,
                fingerprint=fingerprint,
                cache_stats=cache_stats,
                pdf_paths=pdf_paths,
            )
            if is_curr:
                print(f"Index {target_path.name} is already current and valid.")
                return f16, target_path, dict(existing_meta)

        # Build file stat snapshot table for inventory PDFs on disk (D7, Step 4.3)
        file_snapshots: list[FileStatSnapshot] = []
        materials_root = repo_root.parent / "materials"
        for relative, _ in pdf_paths:
            try:
                physical, fd = open_material_relpath(materials_root, relative)
                with os.fdopen(fd, "rb") as stream:
                    before = os.fstat(stream.fileno())
                    sha = hashlib.file_digest(stream, "sha256").hexdigest()
                    after = os.fstat(stream.fileno())
                if _file_snapshot_fields(before) != _file_snapshot_fields(after):
                    continue
                if _file_snapshot_fields(physical.lstat()) != _file_snapshot_fields(after):
                    continue
                file_snapshots.append(FileStatSnapshot(
                    relative, before.st_size, before.st_mtime_ns, before.st_ctime_ns, sha,
                ))
            except (MaterialPathError, OSError):
                continue

        # Extraction metadata describes a historical origin. Publish locations
        # only from the current inventory, while keeping the text fingerprint.
        paths_by_digest: dict[str, list[str]] = {}
        for snapshot in file_snapshots:
            paths_by_digest.setdefault(snapshot.sha256, []).append(snapshot.path)
        for index, doc in enumerate(doc_records):
            paths = paths_by_digest.get(doc.sha256, [])
            if doc.material not in paths:
                doc_records[index] = replace(doc, material=min(paths, default=""))

        # R3.1 layout pass (D-R3-6: the evidence verifier's pdftotext -layout).
        t_layout = time.perf_counter()
        layout_status, block_rows, layout_reused = _layout_pass(
            doc_records,
            file_snapshots,
            pdf_paths,
            _previous_layouts(repo_root, base_dir),
        )
        layout_seconds = time.perf_counter() - t_layout
        structured_pages = sum(
            d.pages_total for d in doc_records if layout_status[d.sha256][0] == LAYOUT_PARSED
        )
        fallback_pages = sum(d.pages_total for d in doc_records) - structured_pages

        if target_path.is_symlink():
            raise OSError(f"refusing symlink index target: {target_path}")
        tmp_fd, tmp_path = exclusive_temp_path(base_dir / f"build-{os.getpid()}.sqlite3")
        os.close(tmp_fd)

        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(str(tmp_path))
            cur = con.cursor()
            cur.execute("PRAGMA journal_mode = OFF;")
            cur.execute("PRAGMA synchronous = OFF;")

            cur.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);")
            cur.execute(
                """
                CREATE TABLE docs (
                    sha256 TEXT PRIMARY KEY,
                    material TEXT NOT NULL,
                    pages_total INTEGER NOT NULL,
                    pages_indexed INTEGER NOT NULL,
                    pages_without_text INTEGER NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE files (
                    path TEXT PRIMARY KEY,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER NOT NULL,
                    sha256 TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE cache_records (
                    sha256 TEXT PRIMARY KEY,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE excluded (
                    sha256 TEXT PRIMARY KEY,
                    material TEXT NOT NULL,
                    reason TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE doc_layout (
                    sha256 TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    pages INTEGER NOT NULL,
                    parser TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE page_blocks (
                    sha256 TEXT NOT NULL,
                    page_no INTEGER NOT NULL,
                    block_id TEXT NOT NULL,
                    block_kind TEXT NOT NULL,
                    label TEXT NOT NULL,
                    text_snippet TEXT NOT NULL,
                    PRIMARY KEY (sha256, page_no, block_id)
                ) WITHOUT ROWID;
                """
            )
            cur.execute(
                f"""
                CREATE VIRTUAL TABLE material_fts USING fts5(
                    body,
                    sha256 UNINDEXED,
                    page_no UNINDEXED,
                    tokenize = '{INDEX_TOKENIZER}'
                );
                """
            )

            cur.executemany(
                "INSERT INTO docs (sha256, material, pages_total, pages_indexed, pages_without_text) VALUES (?, ?, ?, ?, ?);",
                [
                    (
                        d.sha256,
                        d.material,
                        d.pages_total,
                        d.pages_indexed,
                        d.pages_without_text,
                    )
                    for d in doc_records
                ],
            )
            cur.executemany(
                "INSERT INTO files (path, size, mtime_ns, ctime_ns, sha256) VALUES (?, ?, ?, ?, ?);",
                [(f.path, f.size, f.mtime_ns, f.ctime_ns, f.sha256) for f in file_snapshots],
            )
            cur.executemany(
                "INSERT INTO cache_records (sha256, size, mtime_ns) VALUES (?, ?, ?);",
                [(sha, sz, mt) for sha, (sz, mt) in sorted(cache_stats.items())],
            )
            cur.executemany(
                "INSERT INTO excluded (sha256, material, reason) VALUES (?, ?, ?);",
                [(ex.sha256, ex.material, ex.reason) for ex in excluded_records],
            )
            cur.executemany(
                "INSERT INTO doc_layout (sha256, status, pages, parser) VALUES (?, ?, ?, ?);",
                [
                    (sha, status, pages, BLOCK_PARSER)
                    for sha, (status, pages) in sorted(layout_status.items())
                ],
            )
            cur.executemany(
                "INSERT INTO page_blocks (sha256, page_no, block_id, block_kind, label, "
                "text_snippet) VALUES (?, ?, ?, ?, ?, ?);",
                [
                    (sha, b.page_no, b.block_id, b.kind, b.label, b.snippet)
                    for sha, b in block_rows
                ],
            )

            insert_fts_sql = "INSERT INTO material_fts (body, sha256, page_no) VALUES (?, ?, ?);"
            for i in range(0, len(fts_rows), BATCH_SIZE):
                cur.executemany(insert_fts_sql, fts_rows[i : i + BATCH_SIZE])
                con.commit()

            # Step 4.4 (4): Run optimize
            cur.execute("INSERT INTO material_fts(material_fts) VALUES('optimize');")
            con.commit()

            # Step 4.4 (5): Require integrity_check == ok, FTS5 integrity-check, and exact row count
            integrity_rows = cur.execute("PRAGMA integrity_check;").fetchall()
            if integrity_rows != [("ok",)]:
                raise GenerationError(
                    "index_corrupt", f"Built index failed PRAGMA integrity_check: {integrity_rows}"
                )

            cur.execute(
                "INSERT INTO material_fts(material_fts, rank) VALUES('integrity-check', 1);"
            )
            count_row = cur.execute("SELECT count(*) FROM material_fts;").fetchone()
            actual_rows = int(count_row[0]) if count_row else -1
            if actual_rows != total_pages_indexed:
                raise GenerationError(
                    "index_corrupt",
                    f"Built FTS row count {actual_rows} != sum of text pages {total_pages_indexed}",
                )

            # Step 4.4 (6): Write meta, then close
            built_at = _dt.datetime.now(_dt.UTC).isoformat()
            total_pages_all = total_pages_indexed + total_pages_without_text
            meta_dict: dict[str, str] = {
                "schema_version": str(SCHEMA_VERSION),
                "tokenizer": INDEX_TOKENIZER,
                "fingerprint": fingerprint,
                "extractor": EXTRACTOR,
                "builder": LEXICAL_BUILDER,
                "built_at": built_at,
                "documents_indexed": str(documents_indexed),
                "documents_total": str(len(doc_records)),
                "documents_without_text": str(documents_without_text),
                "pages_indexed": str(total_pages_indexed),
                "pages_without_text": str(total_pages_without_text),
                "pages_total": str(total_pages_all),
                "block_parser": BLOCK_PARSER,
                "structured_pages": str(structured_pages),
                "fallback_pages": str(fallback_pages),
                "machine_read": json.dumps(machine_pages),
            }
            cur.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?);",
                sorted(meta_dict.items()),
            )
            con.commit()
            con.close()
            con = None

            # Step 4.4 (7): fsync the file, os.replace to index-<F16>.sqlite3, then fsync directory
            _fsync_file(tmp_path)
            os.replace(tmp_path, target_path)
            _fsync_dir(base_dir)

            # Step 4.4 (8): Prune older files (and any pre-redesign sidecars)
            for existing in base_dir.iterdir():
                if existing.name in (".build.lock", ".references.lock", "references.sqlite3",
                                     "refresh.log", "refresh.json", "pictures"):
                    continue
                if existing.name.startswith(".references.") and existing.name.endswith(".sqlite3"):
                    continue
                if existing.resolve() == target_path.resolve():
                    continue
                try:
                    if existing.is_dir():
                        shutil.rmtree(existing)
                    else:
                        existing.unlink(missing_ok=True)
                except OSError:
                    pass

            elapsed = time.perf_counter() - t0
            size_mb = target_path.stat().st_size / (1024 * 1024)
            print(
                f"Published {target_path.name} in {elapsed:.1f}s "
                f"({size_mb:.1f} MB, {total_pages_indexed:,} indexed pages, "
                f"{total_pages_without_text:,} pages without text, "
                f"{len(excluded_records)} excluded cache entries)."
            )
            parsed_docs = sum(1 for status, _ in layout_status.values() if status == LAYOUT_PARSED)
            print(
                f"Layout blocks: {parsed_docs}/{len(doc_records)} documents parsed "
                f"({layout_reused} reused), {len(block_rows):,} blocks, "
                f"{structured_pages:,} structured / {fallback_pages:,} fallback pages "
                f"in {layout_seconds:.1f}s."
            )
            return f16, target_path, dict(meta_dict)

        except BaseException:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


def read_scanned_pages(repo_root: Path) -> int:
    """Let the Mac read the pages no text can be taken from; each page once."""
    cache = get_text_cache_dir(repo_root)
    if not machine_read.available() or not cache.is_dir():
        return 0
    open_entries = {entry.name for entry in cache.iterdir()
                    if _HEX64_RE.match(entry.name) and machine_read.unread_pages(entry)}
    memo: dict[Path, str] = {}
    count = 0
    for _, pdf in _inventory_pdf_paths(repo_root) if open_entries else []:
        digest = sha256_file(pdf, memo).removeprefix("sha256:")
        if digest in open_entries:
            open_entries.remove(digest)
            count += machine_read.read_document(repo_root, digest, pdf)
    if count:
        print(f"Read {count:,} pages without text; the search marks them as read by machine.")
    return count


def build_parser() -> argparse.ArgumentParser:
    """The tool's CLI surface (SPEC §7.4, PLAN D11)."""
    parser = argparse.ArgumentParser(
        description="Build and atomically publish the SQLite FTS5 material search index."
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="force rebuild even if the current index matches the text cache and file stats",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="run full SQLite and FTS5 integrity checks on the active index without building",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="repository root (default: parent of tools/)",
    )
    parser.add_argument(
        "--skip-links",
        action="store_true",
        help="do not refresh generated/material-search/references.sqlite3 after the index build",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = Path(args.root).resolve()

    if args.check:
        try:
            fp, db_path, meta = check_index_integrity(repo_root)
            size_mb = db_path.stat().st_size / (1024 * 1024)
            print(
                f"Index OK: {db_path.name} (fingerprint={fp[:16]}, "
                f"{int(meta['pages_indexed']):,} pages, {size_mb:.1f} MB)"
            )
            return 0
        except GenerationError as err:
            print(f"Index unavailable: {err.reason} - {err.message}", file=sys.stderr)
            return 1

    try:
        # Minutes of work on a first run: never in the way of what he is doing.
        with suppress(PermissionError):  # it already runs at the lowest priority
            os.nice(15)
        read_scanned_pages(repo_root)
        build_index_generation(repo_root, force=args.force)
        if not args.skip_links:
            from learning_os.store.materials import pdf_links

            try:
                link_result = pdf_links.build_link_index(repo_root, force=args.force)
            except pdf_links.LinkIndexBusy as exc:
                print(f"Link index busy: {exc}", file=sys.stderr)
                return 3
            except pdf_links.LinkIndexError as exc:
                print(f"Link index unavailable: {exc.reason} - {exc.message}", file=sys.stderr)
                return 1
            if link_result.get("status") == "built":
                print(
                    f"Published references.sqlite3 "
                    f"({link_result.get('anchors')} anchors, {link_result.get('links')} links)."
                )
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        if exc.code:
            print(exc.code, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
