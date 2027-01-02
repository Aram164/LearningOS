#!/usr/bin/env python3
"""Report, verify, calibrate or publish the local semantic index."""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import random
import resource
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Container, Iterator, Sequence
from contextlib import ExitStack, closing
from dataclasses import asdict, replace
from itertools import batched, groupby
from pathlib import Path

from learning_os.store.contracts.write_scopes import path_segment, scoped_write_target
from learning_os.store.fs import (
    atomic_write_text_exclusive,
    clean_git_env,
    exclusive_temp_path,
    sync_directory,
    sync_fd,
)
from learning_os.store.materials import semantic_model as model
from learning_os.store.materials.pdf_text import CACHE_EXTRACTOR
from learning_os.store.materials.resolution import sha256_file
from learning_os.store.materials.semantic_chunks import Chunk, TokenCounter
from learning_os.store.materials.semantic_index import (
    MMAP_BUNDLE_VERSION,
    SEMANTIC_BUILDER,
    VECTOR_BYTES,
    VERIFIER_POLICY_VERSION,
    CacheDocument,
    Embedder,
    GenerationStat,
    IndexIdentity,
    MmapBundleError,
    cache_documents,
    cache_stats,
    generation_files,
    generation_metadata,
    get_semantic_base_dir,
    index_identity,
    offline_verification,
    open_semantic_index,
    read_generation,
    same_page_files,
    text_cache_dir,
    verification_path,
    verify_mmap_bundle,
)
from learning_os.store.materials.semantic_runtime import (
    E5TokenCounter,
    OnnxE5Embedder,
    RuntimeUnavailable,
)
from learning_os.store.materials.semantic_verify import (
    VerificationReport,
    document_chunks,
    reusable_rows,
    verify_generation,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BATCH_SIZE = 32
DEFAULT_THREADS = 8
MIB = 1024**2
_GENERATED_HEADER = {
    "warning": (
        "GENERATED file - do not edit; "
        "rebuilt by python tools/build_material_semantic_index.py --verify"
    ),
    "generator": "tools/build_material_semantic_index.py",
}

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
    cache_dir: Path, doc: CacheDocument, embedder: Embedder, without: Container[int] = (),
) -> Iterator[tuple[str, int, Chunk]]:
    for page, chunk in document_chunks(cache_dir, doc, embedder, without):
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


def _remove_readonly_tree(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    for name in ("vectors.npy", "positions.npy", "slices.json"):
        child = path / name
        if child.exists() and not child.is_symlink():
            try:
                os.chmod(child, 0o600)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def _file_sha256_and_size(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            block = fh.read(65536)
            if not block:
                break
            hasher.update(block)
            size += len(block)
        sync_fd(fh.fileno())
    return hasher.hexdigest(), size


def _write_mmap_bundle(
    con: sqlite3.Connection,
    temp_bundle_dir: Path,
    identity: IndexIdentity,
    chunk_count: int,
) -> dict[str, str]:
    """Write read-only vectors.npy, positions.npy, and slices.json bound to SQLite meta."""
    import numpy as np

    _remove_readonly_tree(temp_bundle_dir)
    temp_bundle_dir.mkdir(mode=0o700, parents=True, exist_ok=False)

    vectors = np.empty((chunk_count, model.DIM), dtype="<f4")
    positions = np.empty((chunk_count, 3), dtype="<i4")
    doc_slices: list[list[object]] = []
    offset = 0
    rows = con.execute(
        "SELECT sha256, page_no, char_start, char_end, vec FROM chunks "
        "ORDER BY sha256, page_no, chunk_id"
    )
    for sha, group in groupby(rows, key=lambda row: str(row[0])):
        start = offset
        pos_list: list[tuple[int, int, int]] = []
        vec_blobs: list[bytes] = []
        for _, page_no, char_start, char_end, blob in group:
            pos_list.append((int(page_no), int(char_start), int(char_end)))
            vec_blobs.append(bytes(blob))
        count = len(pos_list)
        if count:
            end = start + count
            positions[start:end] = np.asarray(pos_list, dtype="<i4")
            vectors[start:end] = np.frombuffer(b"".join(vec_blobs), dtype="<f4").reshape(
                count, model.DIM
            )
            doc_slices.append([sha, start, end])
            offset = end
    if offset != chunk_count:
        raise ValueError(f"mmap bundle chunk count mismatch: {offset} != {chunk_count}")

    vec_path = temp_bundle_dir / "vectors.npy"
    pos_path = temp_bundle_dir / "positions.npy"
    slices_path = temp_bundle_dir / "slices.json"
    np.save(vec_path, vectors, allow_pickle=False)
    np.save(pos_path, positions, allow_pickle=False)
    slices_payload = {
        "_generated": _GENERATED_HEADER,
        "schema_version": 1,
        "identity": identity.sha256,
        "chunk_count": chunk_count,
        "dim": model.DIM,
        "docs": doc_slices,
    }
    slices_path.write_text(
        json.dumps(slices_payload, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    vec_sha, vec_size = _file_sha256_and_size(vec_path)
    pos_sha, pos_size = _file_sha256_and_size(pos_path)
    slices_sha, slices_size = _file_sha256_and_size(slices_path)

    for fp in (vec_path, pos_path, slices_path):
        os.chmod(fp, 0o444)
    os.chmod(temp_bundle_dir, 0o555)
    sync_directory(temp_bundle_dir)

    build_nonce = secrets.token_hex(4)
    bundle_name = f"{identity.filename.removesuffix('.sqlite3')}.{build_nonce}.bundle"
    return {
        "mmap_bundle_version": MMAP_BUNDLE_VERSION,
        "mmap_bundle_name": bundle_name,
        "mmap_vectors_sha256": vec_sha,
        "mmap_vectors_bytes": str(vec_size),
        "mmap_positions_sha256": pos_sha,
        "mmap_positions_bytes": str(pos_size),
        "mmap_slices_sha256": slices_sha,
        "mmap_slices_bytes": str(slices_size),
    }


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
    *,
    temp_bundle_dir: Path,
) -> tuple[dict[str, int], str]:
    chunks = reused_docs = reused_chunks = reuse_rejected_docs = 0
    with closing(sqlite3.connect(temp_path)) as con:
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        con.executescript(_TABLES)
        con.executemany("INSERT INTO cache_records VALUES (?,?,?)",
                        [(sha, *values) for sha, values in sorted(stats.items())])
        for doc in docs:
            con.execute("INSERT INTO docs VALUES (?,?)", (doc.sha256, doc.pages_sha256_digest))
            recorded, kept = previous_docs.get(doc.sha256, ""), set[int]()
            if previous is not None and same_page_files(recorded, doc.pages_sha256_digest):
                rows = reusable_rows(previous, cache_dir, doc, embedder, recorded)
                if rows is not None:
                    con.executemany(_INSERT_CHUNK, rows)
                    chunks += len(rows)
                    reused_chunks += len(rows)
                    if recorded == doc.pages_sha256_digest:
                        reused_docs += 1
                        continue
                    kept = {row[1] for row in rows}
                else:
                    reuse_rejected_docs += 1
            stream = _document_chunks(cache_dir, doc, embedder, kept)
            for batch in batched(stream, batch_size):
                con.executemany(_INSERT_CHUNK, _embed_batch(batch, embedder))
                chunks += len(batch)
        con.execute(_CHUNKS_INDEX)
        bundle_meta = _write_mmap_bundle(con, temp_bundle_dir, identity, chunks)
        metrics = {
            "chunks": chunks, "documents": len(docs), "reused_docs": reused_docs,
            "reused_chunks": reused_chunks, "reuse_rejected_docs": reuse_rejected_docs,
        }
        meta = {
            **metrics,
            **bundle_meta,
            "identity": identity.sha256,
            "model_chunk_identity": identity.model_chunk_sha256,
            "builder": SEMANTIC_BUILDER, "reader": CACHE_EXTRACTOR,
        }
        con.executemany("INSERT INTO meta VALUES (?,?)", [(key, str(value)) for key, value in meta.items()])
        con.commit()
    return metrics, bundle_meta["mmap_bundle_name"]


def _failed_checks(report: VerificationReport) -> list[str]:
    return [name for name, result in report["checks"].items() if not result["ok"]]


def _acquire_generation_lock(repo_root: Path, base_dir: Path) -> int:
    lock_path = scoped_write_target(repo_root, base_dir / ".build.lock", ("generated/material-semantic/**",))
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException as exc:
        os.close(lock_fd)
        if isinstance(exc, OSError) and exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES}:
            raise BuildBusy(f"another semantic index operation holds {lock_path}") from exc
        raise
    return lock_fd


def _verify_database(
    path: Path,
    cache_dir: Path,
    counter: TokenCounter,
    *,
    published_name: str | None = None,
    bundle_dir: Path | None = None,
) -> tuple[VerificationReport, GenerationStat, str]:
    before = GenerationStat.read(path)
    report = verify_generation(
        path, cache_dir, counter, published_name=published_name, bundle_dir=bundle_dir
    )
    digest = sha256_file(path).removeprefix("sha256:")
    if GenerationStat.read(path) != before:
        raise ValueError("semantic generation changed during verification; retry")
    return report, before, digest


def _record_verification(
    repo_root: Path, path: Path, stat: GenerationStat, report: VerificationReport, digest: str,
) -> dict[str, object]:
    core_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, env=clean_git_env(),
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    sidecar = scoped_write_target(repo_root, verification_path(path), ("generated/material-semantic/**",))
    payload = {
        "_generated": _GENERATED_HEADER,
        **report, **asdict(stat), "core_sha": core_sha, "generation_sha256": digest,
        "verifier_policy_version": VERIFIER_POLICY_VERSION,
    }
    if GenerationStat.read(path) != stat:
        raise ValueError("semantic generation changed before recording verification; retry")
    atomic_write_text_exclusive(
        sidecar, json.dumps(payload, indent=2, sort_keys=True) + "\n",
        boundary=repo_root, error_factory=OSError,
    )
    return payload


def _status(repo_root: Path) -> tuple[int, dict[str, object]]:
    status, index = open_semantic_index(repo_root)
    paths = generation_files(get_semantic_base_dir(repo_root))
    if not paths:
        return 2, {"semantic_index_status": "missing", "offline": "unverified"}
    path = paths[0]
    result: dict[str, object] = {
        "semantic_index_status": status, "path": str(path), "offline": "unverified",
    }
    try:
        stat = GenerationStat.read(path)
        result["size_bytes"] = stat.generation_size
        if status == "current" and (index is None or index.path != path or index.generation_stat != stat):
            status = "stale"
            result["semantic_index_status"] = status
        meta = generation_metadata(path)
        identity = meta["identity"]
        result.update(
            identity=identity,
            documents=int(meta["documents"]), chunks=int(meta["chunks"]),
            offline=offline_verification(path, identity, stat),
        )
    except (OSError, sqlite3.Error, KeyError, ValueError):
        result["semantic_index_status"] = "stale"
        return 1, result
    return (0 if status == "current" and result["offline"] == "verified" else 1), result


def _verify(repo_root: Path, directory: Path) -> tuple[int, dict[str, object]]:
    base_dir = get_semantic_base_dir(repo_root)
    if not base_dir.is_dir():
        return 2, {"semantic_index_status": "missing"}
    lock_fd = _acquire_generation_lock(repo_root, base_dir)
    try:
        paths = generation_files(base_dir)
        if not paths:
            return 2, {"semantic_index_status": "missing"}
        path = paths[0]
        counter = E5TokenCounter(directory)
        report, stat, digest = _verify_database(path, text_cache_dir(repo_root), counter)
        payload = _record_verification(repo_root, path, stat, report, digest)
    finally:
        os.close(lock_fd)
    return (0 if report["all_ok"] else 1), {"path": str(path), **payload, "failed_checks": _failed_checks(report)}


def build_index(
    repo_root: Path,
    embedder: Embedder,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    force: bool = False,
    clean: bool = False,
) -> tuple[Path, dict[str, object]]:
    """Verify inputs, reuse exact document chunks and atomically publish a generation."""
    started = time.perf_counter()
    repo_root = repo_root.resolve()
    base_dir = scoped_write_target(
        repo_root, get_semantic_base_dir(repo_root), ("generated/material-semantic/**",)
    )
    base_dir.mkdir(parents=True, exist_ok=True)
    lock_fd = _acquire_generation_lock(repo_root, base_dir)
    try:
        cache_dir, stats, docs = _corpus(repo_root)
        identity = index_identity(docs)
        target = base_dir / path_segment(identity.filename)
        if target.is_symlink():
            raise ValueError(f"semantic index target is a symlink: {target}")
        offline = offline_verification(target, identity.sha256)
        if target.is_file() and not (force or clean) and offline != "failed":
            try:
                with read_generation(target) as con:
                    meta = dict(con.execute("SELECT key, value FROM meta"))
                if meta.get("identity") == identity.sha256:
                    has_verified_bundle = False
                    if (
                        meta.get("mmap_bundle_version") == MMAP_BUNDLE_VERSION
                        and "mmap_bundle_name" in meta
                    ):
                        try:
                            verify_mmap_bundle(target)
                            has_verified_bundle = True
                        except (MmapBundleError, OSError, sqlite3.Error, ValueError):
                            has_verified_bundle = False
                    if has_verified_bundle:
                        verified_on_reuse = False
                        if offline == "unverified":
                            # #121: an unverified generation is proved before it is reused, never
                            # accepted on the strength of its rows alone. A failed proof falls
                            # through to the rebuild, which re-embeds only the rejected documents.
                            report, stat, digest = _verify_database(
                                target, cache_dir, embedder, published_name=target.name,
                            )
                            _record_verification(repo_root, target, stat, report, digest)
                            offline = "verified" if report["all_ok"] else "failed"
                            verified_on_reuse = report["all_ok"]
                        if offline == "verified":
                            return target, {
                                "identity": identity.sha256, "unchanged": True,
                                "chunks": int(meta["chunks"]), "offline": offline,
                                "verified_on_reuse": verified_on_reuse,
                                "documents": len(docs), "seconds": round(time.perf_counter() - started, 2),
                                "size_mib": round(target.stat().st_size / MIB, 2),
                                "peak_rss_mib": round(_peak_rss_mib(), 2),
                            }
            except (sqlite3.Error, KeyError, ValueError):
                pass

        fd, temp_path = exclusive_temp_path(base_dir / f"build-{os.getpid()}.sqlite3")
        os.close(fd)
        temp_bundle_dir = base_dir / f".bundle-build-{os.getpid()}"
        bundle_target: Path | None = None
        published_sqlite = False
        try:
            with ExitStack() as previous_files:
                previous, previous_docs = (None, {}) if clean else _previous_generation(
                    base_dir, identity, previous_files,
                )
                metrics, bundle_name = _create_database(
                    temp_path,
                    cache_dir,
                    stats,
                    docs,
                    identity,
                    embedder,
                    batch_size,
                    previous,
                    previous_docs,
                    temp_bundle_dir=temp_bundle_dir,
                )
            bundle_target = base_dir / path_segment(bundle_name)
            report, stat, digest = _verify_database(
                temp_path,
                cache_dir,
                embedder,
                published_name=target.name,
                bundle_dir=temp_bundle_dir,
            )
            if not report["all_ok"]:
                raise ValueError(f"new semantic index failed verification: {', '.join(_failed_checks(report))}")
            if cache_stats(cache_dir) != stats:
                raise ValueError("text cache changed during the semantic build")
            with temp_path.open("rb") as stream:
                sync_fd(stream.fileno())
            if GenerationStat.read(temp_path) != stat:
                raise ValueError("temporary generation changed before publication")
            # Crash-consistent atomic multi-file publication:
            # 1. Publish the build-unique immutable read-only bundle FIRST
            #    (never touching any bundle referenced by the previous SQLite).
            # 2. Atomically replace the SQLite file referencing this new bundle.
            # 3. Sweep unreferenced older bundles ONLY AFTER SQLite publication.
            os.rename(temp_bundle_dir, bundle_target)
            sync_directory(base_dir)
            os.replace(temp_path, target)
            published_sqlite = True
            sync_directory(base_dir)
            published = GenerationStat.read(target)
            # Rename may update ctime. The verified inode and other stat fields must survive publication.
            if replace(published, generation_ctime_ns=stat.generation_ctime_ns) != stat:
                raise ValueError("verified generation changed during publication")
            _record_verification(repo_root, target, published, report, digest)
        finally:
            temp_path.unlink(missing_ok=True)
            _remove_readonly_tree(temp_bundle_dir)
            if not published_sqlite and bundle_target is not None:
                _remove_readonly_tree(bundle_target)

        for older in generation_files(base_dir):
            if older != target:
                (base_dir / path_segment(older.name)).unlink(missing_ok=True)
                (base_dir / path_segment(verification_path(older).name)).unlink(missing_ok=True)
        # Sweep all unreferenced *.bundle directories safely after atomic switch.
        for candidate in list(base_dir.iterdir()):
            if (
                candidate.name.endswith(".bundle")
                and bundle_target is not None
                and candidate.name != bundle_target.name
            ):
                _remove_readonly_tree(base_dir / path_segment(candidate.name))
        return target, {
            **metrics, "identity": identity.sha256,
            "mmap_bundle_name": bundle_name,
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
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--force", action="store_true", help="republish even if current, reusing verified rows")
    action.add_argument("--clean", action="store_true", help="rebuild without reusing any previous generation rows")
    action.add_argument("--status", action="store_true", help="read generation identity, counts and prior verification")
    action.add_argument("--verify", action="store_true", help="verify the newest generation offline and record the result")
    action.add_argument("--calibrate", type=_positive, metavar="N", help="measure N chunks without publishing")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.status:
            code, result = _status(args.root.resolve())
            print(json.dumps({"action": "status", **result}, sort_keys=True))
            return code
        directory = (args.model_dir or model.model_dir()).resolve()
        if args.verify:
            code, result = _verify(args.root.resolve(), directory)
            print(json.dumps({"action": "verify", **result}, sort_keys=True))
            return code
        model.verify_model_dir(directory, full=True)
        embedder = OnnxE5Embedder(directory, threads=args.threads)
        if args.calibrate is not None:
            result = calibrate(args.root, embedder, sample_size=args.calibrate, batch_size=args.batch_size)
            print(json.dumps({"action": "calibrate", **result}, sort_keys=True))
        else:
            path, result = build_index(
                args.root, embedder, batch_size=args.batch_size, force=args.force, clean=args.clean,
            )
            print(json.dumps({"action": "build", "path": str(path), **result}, sort_keys=True))
    except BuildBusy as exc:
        print(f"semantic index: {exc}", file=sys.stderr)
        return 3
    except (OSError, sqlite3.Error, RuntimeUnavailable, subprocess.CalledProcessError, ValueError) as exc:
        print(f"semantic index: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
