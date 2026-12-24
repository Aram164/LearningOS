"""PDF extraction from immutable observed bytes, shared by slices and anchors."""

from __future__ import annotations

import hashlib
import io
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from pypdf import PdfReader

CACHE_EXTRACTOR = "pdftotext+pypdf"


@contextmanager
def _quiet_pypdf() -> Iterator[None]:
    """Suppress noisy ``pypdf`` warnings while reading malformed PDF objects."""
    logger = logging.getLogger("pypdf")
    prev_level = logger.level
    logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(prev_level)


def cache_page_path(cache_dir: Path, sha: str, page: int) -> Path:
    return cache_dir / sha / f"pp-{page:04d}.txt"


def cache_index_path(cache_dir: Path, sha: str) -> Path:
    return cache_dir / sha / "index.json"


def cache_index(cache_dir: Path, sha: str) -> dict[str, object] | None:
    """Read the index record for the requested cache digest."""
    try:
        record: object = json.loads(cache_index_path(Path(cache_dir), sha).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("sha256") != sha:
        return None
    return cast("dict[str, object]", record)


def page_hashes(
    cache_dir: Path, sha: str, pages: int, *, validate_utf8: bool = False,
) -> list[str] | None:
    """Hash the cached pages in physical order, or reject an unreadable entry."""
    hashes = []
    for page in range(1, pages + 1):
        path = cache_page_path(cache_dir, sha, page)
        try:
            data = path.read_bytes()
            if validate_utf8:
                data.decode("utf-8")
        except (OSError, UnicodeError):
            return None
        hashes.append(hashlib.sha256(data).hexdigest())
    return hashes


class PDFTextError(ValueError):
    """A dependency, parser, encryption, page or extraction failure."""


def pdf_reader(content: bytes) -> PdfReader:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise PDFTextError("pypdf is required: make setup") from exc
    try:
        with _quiet_pypdf():
            reader = PdfReader(io.BytesIO(content))
            encrypted = reader.is_encrypted
        if encrypted:
            raise PDFTextError("encrypted PDF requires an explicitly readable material")
        return reader
    except PDFTextError:
        raise
    except Exception as exc:
        raise PDFTextError(f"file cannot be parsed as PDF: {exc}") from exc


def pdf_page_text(reader: PdfReader, page: int) -> str:
    try:
        if type(page) is not int or not 1 <= page <= len(reader.pages):
            raise PDFTextError(f"PDF page {page} is outside this {len(reader.pages)}-page file")
        with _quiet_pypdf():
            text = reader.pages[page - 1].extract_text()
    except PDFTextError:
        raise
    except Exception as exc:
        raise PDFTextError(f"PDF page {page} extraction failed: {exc}") from exc
    if text is None:
        return ""
    return text
