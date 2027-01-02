"""Verify semantic generation contents against the pinned text cache and chunk policy."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Container, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from learning_os.store.materials import machine_read
from learning_os.store.materials.semantic_chunks import Chunk, TokenCounter, chunks_in_page
from learning_os.store.materials.semantic_index import (
    GENERATION_PREFIX,
    VECTOR_BYTES,
    CacheDocument,
    MmapBundleError,
    bound_pages,
    cache_documents,
    cache_stats,
    index_identity,
    read_generation,
    verify_mmap_bundle,
)

NORM_TOLERANCE = 1e-3


class VerificationReport(TypedDict):
    identity: str
    all_ok: bool
    checks: dict[str, dict[str, object]]
    seconds: float


def document_chunks(
    cache_dir: Path, doc: CacheDocument, counter: TokenCounter, without: Container[int] = (),
) -> Iterator[tuple[int, Chunk]]:
    pages = bound_pages(cache_dir, doc.sha256, doc.pages_sha256_digest)
    if pages is None or len(pages.hashes) != doc.page_count:
        raise ValueError(f"text-cache record changed for {doc.sha256}")
    for page in range(1, doc.page_count + 1):
        if page in without:
            continue
        text = pages.text(page)
        if text is None:
            raise ValueError(f"text-cache page changed for {doc.sha256} page {page}")
        for chunk in chunks_in_page(text, counter):
            yield page, chunk


def _layout(
    cache_dir: Path, doc: CacheDocument, counter: TokenCounter, without: Container[int] = (),
) -> list[tuple[int, int, int]]:
    return [(page, chunk.char_start, chunk.char_end)
            for page, chunk in document_chunks(cache_dir, doc, counter, without)]


@dataclass
class _VectorChecks:
    wrong_length: int = 0
    nonfinite: int = 0
    max_norm_deviation: float = 0.0

    def observe(self, blobs: Iterable[object]) -> None:
        import numpy as np

        for blob in blobs:
            if not isinstance(blob, bytes) or len(blob) != VECTOR_BYTES:
                self.wrong_length += 1
                continue
            vector = np.frombuffer(blob, dtype="<f4")
            if not np.isfinite(vector).all():
                self.nonfinite += 1
                continue
            deviation = abs(float(np.linalg.norm(vector.astype(np.float64))) - 1.0)
            self.max_norm_deviation = max(self.max_norm_deviation, deviation)

    @property
    def ok(self) -> bool:
        return not (self.wrong_length or self.nonfinite) and self.max_norm_deviation < NORM_TOLERANCE


def reusable_rows(
    con: sqlite3.Connection, cache_dir: Path, doc: CacheDocument, counter: TokenCounter,
    recorded: str,
) -> list[tuple[str, int, int, int, bytes]] | None:
    """The rows of an earlier generation whose texts are unchanged, or None.

    The caller requires identical native page hashes. Current OCR pages are
    re-embedded on a reading change. On removal, searchable() loses only
    a suffix after whitespace collapse. Equal offsets therefore select the
    very same passage bytes. If OCR ever replaces or interleaves native text,
    this reuse rule must change with it.
    """
    read_anew: set[int] = set()
    if recorded != doc.pages_sha256_digest:
        readings = machine_read.readings(cache_dir / doc.sha256)
        read_anew = {page for page, reading in readings.items() if reading}
    try:
        rows = [row for row in con.execute(
            "SELECT sha256, page_no, char_start, char_end, vec FROM chunks "
            "WHERE sha256 = ? ORDER BY page_no, chunk_id", (doc.sha256,),
        ) if row[1] not in read_anew]
    except sqlite3.Error:
        return None
    if [(page, start, end) for _, page, start, end, _ in rows] != _layout(
            cache_dir, doc, counter, read_anew):
        return None
    vectors = _VectorChecks()
    vectors.observe(blob for _, _, _, _, blob in rows)
    return rows if vectors.ok else None


def verify_generation(
    generation: Path,
    cache_dir: Path,
    counter: TokenCounter,
    *,
    published_name: str | None = None,
    bundle_dir: Path | None = None,
) -> VerificationReport:
    """Read a completed database, including a temporary file awaiting publication."""
    started = time.perf_counter()
    checks: dict[str, dict[str, object]] = {}

    def check(name: str, ok: bool, **details: object) -> None:
        checks[name] = {"ok": ok, **details}

    identity = ""
    try:
        with read_generation(generation) as con:
            integrity = con.execute("PRAGMA integrity_check").fetchall()
            check("sqlite_integrity_check", integrity == [("ok",)], result=[row[0] for row in integrity[:5]])
            meta = dict(con.execute("SELECT key, value FROM meta"))
            identity = str(meta.get("identity", ""))
            stats = cache_stats(cache_dir)
            docs = cache_documents(cache_dir, stats)
            expected_identity = index_identity(docs)
            check("model_chunk_identity", meta.get("model_chunk_identity") == expected_identity.model_chunk_sha256)
            recorded_filename = f"{GENERATION_PREFIX}{identity[:16]}.sqlite3"
            check("filename_matches_identity", (published_name or generation.name) == recorded_filename)
            check("identity_recomputed", identity == expected_identity.sha256, expected=expected_identity.sha256)

            expected_docs = {doc.sha256: doc.pages_sha256_digest for doc in docs}
            actual_docs = dict(con.execute("SELECT sha256, pages_sha256_digest FROM docs"))
            check("document_membership", actual_docs == expected_docs,
                  documents=len(actual_docs), expected_documents=len(expected_docs),
                  missing=sorted(expected_docs.keys() - actual_docs.keys())[:10],
                  extra=sorted(actual_docs.keys() - expected_docs.keys())[:10],
                  digest_mismatch=sorted(sha for sha in actual_docs.keys() & expected_docs.keys()
                                         if actual_docs[sha] != expected_docs[sha])[:10])
            orphans = con.execute(
                "SELECT COUNT(*) FROM chunks WHERE sha256 NOT IN (SELECT sha256 FROM docs)"
            ).fetchone()[0]
            check("no_orphan_chunks", orphans == 0, orphans=orphans)

            expected_chunks = 0
            mismatches = []
            for doc in docs:
                expected = _layout(cache_dir, doc, counter)
                expected_chunks += len(expected)
                actual = con.execute(
                    "SELECT page_no, char_start, char_end FROM chunks "
                    "WHERE sha256 = ? ORDER BY page_no, chunk_id", (doc.sha256,),
                ).fetchall()
                if actual != expected:
                    mismatches.append(doc.sha256)
            chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            check("chunk_completeness_and_offsets", not mismatches and chunks == expected_chunks,
                  chunks=chunks, expected_chunks=expected_chunks,
                  documents_with_mismatch=len(mismatches), first_mismatches=mismatches[:10])
            check("meta_counts", meta.get("chunks") == str(chunks) and meta.get("documents") == str(len(actual_docs)))

            vectors = _VectorChecks()
            vectors.observe(blob for (blob,) in con.execute("SELECT vec FROM chunks"))
            check("vector_dimensions", vectors.wrong_length == 0, wrong_length=vectors.wrong_length)
            check("vector_finite", vectors.nonfinite == 0, nonfinite_rows=vectors.nonfinite)
            check("vector_normalized", vectors.max_norm_deviation < NORM_TOLERANCE,
                  max_abs_norm_deviation=vectors.max_norm_deviation, tolerance=NORM_TOLERANCE)
            if "mmap_bundle_name" in meta:
                try:
                    bundle_info = verify_mmap_bundle(generation, bundle_dir=bundle_dir)
                    check("mmap_bundle_integrity", True, **bundle_info)
                except MmapBundleError as exc:
                    check("mmap_bundle_integrity", False, reason=exc.reason, error=str(exc))
            check("cache_stable", cache_stats(cache_dir) == stats)
    except (OSError, sqlite3.Error, ValueError) as exc:
        check("read_generation_and_cache", False, error=str(exc))
    return {
        "identity": identity,
        "all_ok": all(check["ok"] for check in checks.values()),
        "checks": checks,
        "seconds": round(time.perf_counter() - started, 2),
    }
