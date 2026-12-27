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


def internal_references(content: bytes, pages: list[int]) -> list[str]:
    """Navigate the exact observed bytes, never execute a PDF action or open another file.

    Look for links on up to four inspected pages and backlinks in the next 24.
    The invoking position and named destination are leads, not an interpretation.
    A broken optional annotation must not take away the primary extraction.
    """
    if not pages or len(content) > 64 * 1024 * 1024:
        return []
    outgoing: list[str] = []
    incoming: list[str] = []
    seen: set[tuple[int, int, str]] = set()
    try:
        from pypdf.generic import IndirectObject

        reader = pdf_reader(content)
        count = len(reader.pages)
        if count > 3000:
            return []
        numbers = {
            (ref.idnum, ref.generation): i for i, page in enumerate(reader.pages, 1)
            if (ref := page.indirect_reference) is not None
        }
        inspected = {n for n in pages[:4] if 1 <= n <= count}
        if not inspected:
            return []
        end = max(pages)
        following = range(end + 1, min(count, end + 24) + 1)
        for source in [*sorted(inspected), *following]:
            ahead = source > end
            if ahead and len(incoming) >= 3:
                break
            for annotation in (reader.pages[source - 1].annotations or [])[:80]:
                try:
                    link = annotation.get_object()
                    if link.get("/Subtype") != "/Link":
                        continue
                    dest = link.get("/Dest")
                    if dest is None:
                        action = link.get("/A")
                        if action is None or action.get_object().get("/S") != "/GoTo":
                            continue
                        dest = action.get_object().get("/D")
                    if hasattr(dest, "get_object"):
                        dest = dest.get_object()
                    if isinstance(dest, str):
                        named = reader.named_destinations.get(dest)
                        if named is None:
                            continue
                        target_ref = named.page
                        label = "".join(c for c in dest[:64] if c.isalnum() or c in ".:-_")
                    elif isinstance(dest, list) and dest:
                        target_ref = dest[0]
                        label = "direct"
                    else:
                        continue
                    if not isinstance(target_ref, IndirectObject):
                        continue
                    target = numbers.get((target_ref.idnum, target_ref.generation))
                    if target is None or target == source or (ahead and target not in inspected):
                        continue
                    rect = link.get("/Rect")
                    pos = ""
                    if isinstance(rect, list) and len(rect) == 4:
                        pos = f" at ({float(rect[0]):.0f},{float(rect[1]):.0f})"
                    text = f"p.{source}{pos} → p.{target} [{label}]"
                    rows = incoming if ahead else outgoing
                    if (source, target, label) not in seen:
                        rows.append(text)
                        seen.add((source, target, label))
                    if ahead and len(incoming) >= 3:
                        break
                except (KeyError, AttributeError, IndexError, TypeError, ValueError, OverflowError):
                    continue
    except Exception:  # noqa: BLE001 - malformed PDF navigation is optional
        return []
    # Bibliographies often monopolize the first annotations.
    outgoing.sort(key=lambda line: "[cite." in line)
    return outgoing[:8] + incoming[:3]
