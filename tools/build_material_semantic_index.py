#!/usr/bin/env python3
"""Calibrate or publish the local semantic index for the page-text cache."""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import random
import resource
import sqlite3
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, closing
from itertools import batched
from pathlib import Path

from learning_os.store.contracts.write_scopes import path_segment, scoped_write_target
from learning_os.store.fs import exclusive_temp_path, sync_directory, sync_fd
from learning_os.store.materials import semantic_model as model
from learning_os.store.materials.pdf_text import cache_page_path
from learning_os.store.materials.semantic_chunks import Chunk, chunks_in_page
from learning_os.store.materials.semantic_index import (
    VECTOR_BYTES,
    CacheDocument,
    Embedder,
    IndexIdentity,
    cache_documents,
    cache_stats,
    generation_files,
    get_semantic_base_dir,
    index_identity,
    read_generation,
    text_cache_dir,
)
from learning_os.store.materials.semantic_runtime import OnnxE5Embedder, RuntimeUnavailable

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BATCH_SIZE = 32
DEFAULT_THREADS = 8
MIB = 1024**2

_TABLES = f"""
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE docs (sha256 TEXT PRIMARY KEY, pages_sha256_digest TEXT NOT NULL);
CREATE TABLE cache_records (sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL);
CREATE TABLE chunks (
    chunk_id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL REFERENCES docs (sha256),
    page_no INTEGER NOT NULL CHECK (page_no > 0),
    char_start INTEGER NOT NULL CHECK (char_start >= 0),
    char_end INTEGER NOT NULL CHECK (char_end > char_start),
    vec BLOB NOT NULL CHECK (length(vec) = {VECTOR_BYTES})
);
"""
_CHUNKS_INDEX = "CREATE INDEX chunks_by_document ON chunks (sha256, page_no, chunk_id)"
_INSERT_CHUNK = "INSERT INTO chunks (sha256, page_no, char_start, char_end, vec) VALUES (?,?,?,?,?)"


class BuildBusy(RuntimeError):
    """The one semantic build lock is already owned by another producer."""


def _peak_rss_mib() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (MIB if sys.platform == "darwin" else 1024)


def _corpus(repo_root: Path) -> tuple[Path, dict[str, tuple[int, int]], list[CacheDocument]]:
    cache_dir = text_cache_dir(repo_root)
    stats = cache_stats(cache_dir)
    docs = cache_documents(cache_dir, stats)
    if not docs:
        raise ValueError(f"no verified text-cache records at {cache_dir}")
    return cache_dir, stats, docs


def _document_chunks(
    cache_dir: Path, doc: CacheDocument, embedder: Embedder,
) -> Iterator[tuple[str, int, Chunk]]:
    for page in range(1, doc.page_count + 1):
        text = cache_page_path(cache_dir, doc.sha256, page).read_text(encoding="utf-8")
        for chunk in chunks_in_page(text, embedder):
            yield doc.sha256, page, chunk


def _embed_batch(
    batch: Sequence[tuple[str, int, Chunk]], embedder: Embedder,
) -> list[tuple[str, int, int, int, bytes]]:
    import numpy as np

    encoded = np.asarray(embedder.embed([model.PASSAGE_PREFIX + item[2].text for item in batch]),
                         dtype="<f4")
    if encoded.shape != (len(batch), model.DIM) or not np.isfinite(encoded).all():
        raise ValueError("the encoder returned invalid embeddings")
    return [
        (sha, page, chunk.char_start, chunk.char_end, vector.tobytes())
        for (sha, page, chunk), vector in zip(batch, encoded, strict=True)
    ]


def calibrate(
    repo_root: Path, embedder: Embedder, *, sample_size: int, batch_size: int,
) -> dict[str, object]:
    """Measure a deterministic uniform chunk sample over the full eligible corpus."""
    started = time.perf_counter()
    cache_dir, original_stats, docs = _corpus(repo_root)
    rng = random.Random(int(model.MODEL_REVISION[:8], 16))
    sample: list[tuple[int, tuple[str, int, Chunk]]] = []
    total = 0
    for doc in docs:
        for item in _document_chunks(cache_dir, doc, embedder):
            total += 1
            if len(sample) < sample_size:
                sample.append((total, item))
            else:
                slot = rng.randrange(total)
                if slot < sample_size:
                    sample[slot] = (total, item)
    if not sample:
        raise ValueError("no chunks in the verified text cache")
    scan_seconds = time.perf_counter() - started

    ordered = [item for _, item in sorted(sample)]
    embedding_seconds = 0.0
    with closing(sqlite3.connect(":memory:")) as con:
        con.execute("PRAGMA temp_store = MEMORY")
        con.executescript(_TABLES)
        for batch in batched(ordered, batch_size):
            embedding_started = time.perf_counter()
            rows = _embed_batch(batch, embedder)
            embedding_seconds += time.perf_counter() - embedding_started
            con.executemany(_INSERT_CHUNK, rows)
        con.execute(_CHUNKS_INDEX)
        [pages] = con.execute("PRAGMA page_count").fetchone()
        [page_size] = con.execute("PRAGMA page_size").fetchone()

    if cache_stats(cache_dir) != original_stats:
        raise ValueError("the text cache changed during calibration, so its estimate is invalid")
    throughput = len(sample) / embedding_seconds
    return {
        "sample_chunks": len(sample),
        "corpus_chunks": total,
        "documents": len(docs),
        "corpus_pages": sum(doc.page_count for doc in docs),
        "scan_seconds": round(scan_seconds, 2),
        "embedding_seconds": round(embedding_seconds, 2),
        "chunks_per_second": round(throughput, 2),
        "estimated_full_seconds": round(scan_seconds + total / throughput, 2),
        "estimated_vector_db_mib": round(pages * page_size * total / len(sample) / MIB, 2),
        "peak_rss_mib": round(_peak_rss_mib(), 2),
        "semantic_identity": index_identity(docs).sha256,
    }


def _previous_generation(
    base_dir: Path, identity: IndexIdentity, resources: ExitStack,
) -> tuple[sqlite3.Connection | None, dict[str, str]]:
    for candidate in generation_files(base_dir):
        try:
            with read_generation(candidate) as conn:
                row = conn.execute("SELECT value FROM meta WHERE key = 'model_chunk_identity'").fetchone()
                if row is None or row[0] != identity.model_chunk_sha256:
                    continue
                docs = dict(conn.execute("SELECT sha256, pages_sha256_digest FROM docs"))
            return resources.enter_context(read_generation(candidate)), docs
        except sqlite3.Error:
            continue
    return None, {}


def _create_database(
    temp_path: Path,
    cache_dir: Path,
    stats: dict[str, tuple[int, int]],
    docs: list[CacheDocument],
    identity: IndexIdentity,
    embedder: Embedder,
    batch_size: int,
    previous: sqlite3.Connection | None,
    previous_docs: dict[str, str],
) -> dict[str, int]:
    chunks = reused_docs = reused_chunks = 0
    with closing(sqlite3.connect(temp_path)) as con:
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        con.executescript(_TABLES)
        con.executemany("INSERT INTO cache_records VALUES (?,?,?)",
                        [(sha, *values) for sha, values in sorted(stats.items())])
        for doc in docs:
            con.execute("INSERT INTO docs VALUES (?,?)", (doc.sha256, doc.pages_sha256_digest))
            if previous is not None and previous_docs.get(doc.sha256) == doc.pages_sha256_digest:
                rows = previous.execute(
                    "SELECT sha256, page_no, char_start, char_end, vec FROM chunks "
                    "WHERE sha256 = ? ORDER BY page_no, chunk_id", (doc.sha256,)
                )
                copied = con.executemany(_INSERT_CHUNK, rows).rowcount
                chunks += copied
                reused_chunks += copied
                reused_docs += 1
                continue
            stream = _document_chunks(cache_dir, doc, embedder)
            for batch in batched(stream, batch_size):
                con.executemany(_INSERT_CHUNK, _embed_batch(batch, embedder))
                chunks += len(batch)
        con.execute(_CHUNKS_INDEX)
        metrics = {
            "chunks": chunks, "documents": len(docs), "reused_docs": reused_docs,
            "reused_chunks": reused_chunks,
        }
        meta = {**metrics, "identity": identity.sha256, "model_chunk_identity": identity.model_chunk_sha256}
        con.executemany("INSERT INTO meta VALUES (?,?)", [(key, str(value)) for key, value in meta.items()])
        con.commit()
        if con.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("new semantic index did not pass SQLite's integrity check")
    return metrics


def build_index(
    repo_root: Path,
    embedder: Embedder,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    force: bool = False,
) -> tuple[Path, dict[str, object]]:
    """Verify inputs, reuse exact document chunks and atomically publish a generation."""
    started = time.perf_counter()
    repo_root = repo_root.resolve()
    base_dir = scoped_write_target(
        repo_root, get_semantic_base_dir(repo_root), ("generated/material-semantic/**",)
    )
    base_dir.mkdir(parents=True, exist_ok=True)
    lock_path = base_dir / ".build.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES}:
                raise BuildBusy(f"another semantic index builder holds {lock_path}") from exc
            raise

        cache_dir, stats, docs = _corpus(repo_root)
        identity = index_identity(docs)
        target = base_dir / path_segment(identity.filename)
        if target.is_symlink():
            raise ValueError(f"semantic index target is a symlink: {target}")
        if target.is_file() and not force:
            try:
                with read_generation(target) as con:
                    meta = dict(con.execute("SELECT key, value FROM meta"))
                if meta.get("identity") == identity.sha256:
                    return target, {
                        "identity": identity.sha256, "unchanged": True, "chunks": int(meta["chunks"]),
                        "documents": len(docs), "seconds": round(time.perf_counter() - started, 2),
                        "size_mib": round(target.stat().st_size / MIB, 2),
                        "peak_rss_mib": round(_peak_rss_mib(), 2),
                    }
            except (sqlite3.Error, KeyError, ValueError):
                pass

        fd, temp_path = exclusive_temp_path(base_dir / f"build-{os.getpid()}.sqlite3")
        os.close(fd)
        try:
            with ExitStack() as previous_files:
                previous, previous_docs = _previous_generation(base_dir, identity, previous_files)
                metrics = _create_database(
                    temp_path, cache_dir, stats, docs, identity, embedder, batch_size, previous, previous_docs,
                )
            if cache_stats(cache_dir) != stats:
                raise ValueError("text cache changed during the semantic build")
            with temp_path.open("rb") as stream:
                sync_fd(stream.fileno())
            os.replace(temp_path, target)
            sync_directory(base_dir)
        finally:
            temp_path.unlink(missing_ok=True)

        for older in generation_files(base_dir):
            if older != target:
                (base_dir / path_segment(older.name)).unlink(missing_ok=True)
        return target, {
            **metrics, "identity": identity.sha256,
            "seconds": round(time.perf_counter() - started, 2),
            "size_mib": round(target.stat().st_size / MIB, 2),
            "peak_rss_mib": round(_peak_rss_mib(), 2),
        }
    finally:
        os.close(lock_fd)


def _positive(value: str) -> int:
    integer = int(value)
    if integer <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return integer


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--model-dir", type=Path, default=None)
    parser.add_argument("--batch-size", type=_positive, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--threads", type=_positive, default=DEFAULT_THREADS)
    parser.add_argument("--force", action="store_true", help="republish even if the current index matches")
    parser.add_argument("--calibrate", type=_positive, metavar="N", help="measure N chunks without publishing")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    directory = (args.model_dir or model.model_dir()).resolve()
    try:
        model.verify_model_dir(directory, full=True)
        embedder = OnnxE5Embedder(directory, threads=args.threads)
        if args.calibrate is not None:
            result = calibrate(args.root, embedder, sample_size=args.calibrate, batch_size=args.batch_size)
            print(json.dumps({"action": "calibrate", **result}, sort_keys=True))
        else:
            path, result = build_index(args.root, embedder, batch_size=args.batch_size, force=args.force)
            print(json.dumps({"action": "build", "path": str(path), **result}, sort_keys=True))
    except BuildBusy as exc:
        print(f"semantic index: {exc}", file=sys.stderr)
        return 3
    except (OSError, sqlite3.Error, RuntimeUnavailable, ValueError) as exc:
        print(f"semantic index: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
