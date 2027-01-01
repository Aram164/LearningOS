"""Shared single-read material evidence verification primitive (R1/R2).

Consolidates source-membership resolution, ``O_NOFOLLOW`` single-read byte
pinning with pre/post ``fstat`` stability checks, ``records/materials-manifest.yaml``
freshness inspection, physical PDF bounds checking, and narrow mechanical
evidence checks (``text-quote``, ``numerical-observation``, ``table-observation``).

This module decides; handlers turn ``EvidenceVerifyError`` into typed
gateway refusals with their own site codes.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

import yaml

from learning_os.domain.material_refs import unit_routes
from learning_os.domain.relations import normalize_quote
from learning_os.domain.snapshot import Repo
from learning_os.store.layout import PathBoundaryError, resolve_symlinks_inside
from learning_os.store.loading.yamlio import UniqueKeySafeLoader
from learning_os.store.materials.page_drawing import page_jpeg, region_pixels
from learning_os.store.materials.pdf_text import (
    PDFTextError,
    pdf_page_plain,
    pdf_page_text,
    pdf_reader,
)
from learning_os.store.materials.resolution import (
    material_uri_authority,
    resolve_material_target,
    resolve_route_material_files,
)

if TYPE_CHECKING:
    from pypdf import PdfReader

DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_QUOTE_SPAN_PAGES = 3
_ARROW_SPLIT_RE = re.compile(r"(?:\s+|→|->|⇒|−>)+")
_PDF_SUFFIX = ".pdf"


class EvidenceVerifyError(Exception):
    """Typed verification failure mapped by callers onto operation refusal sites."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class PinnedMaterial:
    """Immutable single-read snapshot of one physical material file."""

    physical_path: Path
    canonical_relpath: str
    content: bytes
    sha256: str
    manifest_status: Literal["current", "stale", "uninventoried"]


def resolve_material_in_tree(
    materials_root: Path,
    relpath: object,
) -> tuple[Path, str]:
    """Resolve ``relpath`` (including legitimate ``.flat/`` aliases) inside ``materials_root``.

    Returns ``(resolved_physical_path, canonical_materials_relpath)`` where
    ``canonical_materials_relpath`` never contains ``.flat/`` or traversal segments.
    """
    if (
        not isinstance(relpath, str)
        or not relpath
        or "\\" in relpath
        or "\x00" in relpath
    ):
        raise EvidenceVerifyError(
            "material-unsafe-path",
            f"material path must be a relative path below materials/: {relpath!r}",
        )
    pure = PurePosixPath(relpath)
    if (
        pure.is_absolute()
        or pure.as_posix() != relpath
        or any(part in {"", ".", ".."} for part in pure.parts)
        or pure.parts[0] == "materials"
    ):
        raise EvidenceVerifyError(
            "material-unsafe-path",
            f"material path must stay inside materials/ without traversal: {relpath!r}",
        )
    try:
        boundary = materials_root.resolve(strict=True)
    except OSError as exc:
        raise EvidenceVerifyError(
            "material-missing",
            f"materials root is unavailable ({materials_root}): {exc}",
        ) from exc

    try:
        resolved = resolve_symlinks_inside(
            boundary, boundary.joinpath(*pure.parts), strict=False
        )
    except PathBoundaryError as exc:
        raise EvidenceVerifyError(
            "material-unsafe-path",
            f"material path failed symlink boundary check: {exc}",
        ) from exc

    if not resolved.exists() and not resolved.is_symlink():
        raise EvidenceVerifyError(
            "material-missing",
            f"material file does not exist: {relpath!r}",
        )
    try:
        canonical = resolved.relative_to(boundary).as_posix()
    except ValueError as exc:
        raise EvidenceVerifyError(
            "material-unsafe-path",
            f"resolved material escapes materials/: {resolved}",
        ) from exc
    return resolved, canonical


def read_pinned_bytes_at_path(
    physical_path: Path,
    *,
    expected_sha256: str | None = None,
) -> tuple[bytes, str]:
    """Open ``physical_path`` once with ``O_NOFOLLOW``, verify pre/post fstat, and return ``(bytes, sha256)``."""
    if not isinstance(physical_path, (Path, str, bytes, os.PathLike)):
        # Unit-test path doubles without os.PathLike supply single-read read_bytes().
        try:
            content = physical_path.read_bytes()
        except OSError as exc:
            raise EvidenceVerifyError(
                "material-missing", f"failed reading material {physical_path}: {exc}"
            ) from exc
        digest = hashlib.sha256(content).hexdigest()
        if expected_sha256 is not None:
            if DIGEST_RE.fullmatch(expected_sha256) is None or digest != expected_sha256:
                raise EvidenceVerifyError(
                    "material-sha-mismatch",
                    f"material digest mismatch: expected {expected_sha256}, observed {digest}",
                )
        return content, digest
    try:
        st_link = os.lstat(physical_path)
    except FileNotFoundError as exc:
        raise EvidenceVerifyError(
            "material-missing", f"material file is missing: {physical_path}"
        ) from exc
    except OSError as exc:
        raise EvidenceVerifyError(
            "material-missing", f"cannot stat material file {physical_path}: {exc}"
        ) from exc
    if stat.S_ISLNK(st_link.st_mode):
        raise EvidenceVerifyError(
            "material-unsafe-path",
            f"physical material target cannot be a symlink: {physical_path}",
        )
    if not stat.S_ISREG(st_link.st_mode):
        raise EvidenceVerifyError(
            "material-unsafe-path",
            f"material target is not a regular file: {physical_path}",
        )

    try:
        # O_NONBLOCK: a path swapped for a FIFO after the lstat must not hang
        # the read; the fstat checks below then refuse the non-regular file.
        fd = os.open(physical_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        raise EvidenceVerifyError(
            "material-missing", f"material file is missing: {physical_path}"
        ) from exc
    except OSError as exc:
        raise EvidenceVerifyError(
            "material-unsafe-path",
            f"cannot open physical material {physical_path}: {exc}",
        ) from exc

    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise EvidenceVerifyError(
                "material-unsafe-path",
                f"material descriptor is not a regular file: {physical_path}",
            )
        if (before.st_dev, before.st_ino) != (st_link.st_dev, st_link.st_ino):
            raise EvidenceVerifyError(
                "material-unsafe-path",
                f"material file was replaced between check and open: {physical_path}",
            )
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        content = b"".join(chunks)
        after = os.fstat(fd)
    except OSError as exc:
        raise EvidenceVerifyError(
            "material-missing", f"failed reading material {physical_path}: {exc}"
        ) from exc
    finally:
        os.close(fd)

    if (
        before.st_dev != after.st_dev
        or before.st_ino != after.st_ino
        or before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
        or len(content) != after.st_size
    ):
        raise EvidenceVerifyError(
            "material-sha-mismatch",
            f"material file mutated concurrently during single-read pinning: {physical_path}",
        )

    digest = hashlib.sha256(content).hexdigest()
    if expected_sha256 is not None:
        if DIGEST_RE.fullmatch(expected_sha256) is None:
            raise EvidenceVerifyError(
                "material-sha-mismatch",
                "expected_material_sha256 must be a full 64-character lowercase hex digest",
            )
        if digest != expected_sha256:
            raise EvidenceVerifyError(
                "material-sha-mismatch",
                f"material digest mismatch: expected {expected_sha256}, observed {digest}",
            )
    return content, digest


def verify_source_membership(
    repo: Repo,
    source_id: str,
    physical_path: Path,
) -> None:
    """Confirm ``physical_path`` is legitimately owned by registered ``source_id``."""
    if not isinstance(source_id, str) or source_id not in repo.sources:
        raise EvidenceVerifyError(
            "source-unknown", f"unknown source_id: {source_id!r}"
        )
    materials = (repo.learningos_root / "materials").resolve()
    resolved_target = physical_path.resolve()
    try:
        resolved_target.relative_to(materials)
    except ValueError as exc:
        raise EvidenceVerifyError(
            "material-unsafe-path",
            f"resolved file escapes materials tree: {resolved_target}",
        ) from exc

    registered = (repo.sources.get(source_id) or {}).get("material")
    if material_uri_authority(registered):
        try:
            base = resolve_material_target(
                str(registered),
                resolution_root=repo.materials_root,
                boundary_root=materials,
            )
        except (OSError, PathBoundaryError):
            base = None
        if base is not None and (
            resolved_target == base or base in resolved_target.parents
        ):
            return

    location_cache: dict[str, object] = {}
    for unit in repo.units.values():
        source_map = repo.module_source_maps.get(unit.module_id, {})
        for route in unit_routes(source_map, unit.module_id, unit.id):
            if route.get("source_id") != source_id:
                continue
            for file in resolve_route_material_files(
                repo, route, location_cache=location_cache
            ):
                if file.path.resolve() == resolved_target:
                    return

    raise EvidenceVerifyError(
        "source-membership-mismatch",
        f"material {resolved_target} is not registered to source {source_id!r} "
        "or referenced by one of its routes",
    )


def check_promotion_material(
    root: Path,
    repo: Repo,
    source_id: str,
    card_material: str,
    binding_material: str,
) -> None:
    """Bind a promoted reading card to live bytes and source membership (shared by note_analysis)."""
    materials = (root.parent / "materials").resolve()
    try:
        card_path = resolve_symlinks_inside(materials, Path(card_material))
        binding_path = resolve_symlinks_inside(materials, Path(binding_material))
    except (OSError, PathBoundaryError) as exc:
        raise EvidenceVerifyError(
            "material-unsafe-path",
            "the card and binding must resolve to the same physical file",
        ) from exc
    if card_path != binding_path:
        raise EvidenceVerifyError(
            "material-unsafe-path",
            "the card and binding must resolve to the same physical file",
        )
    verify_source_membership(repo, source_id, card_path)


def manifest_freshness_status(
    repo: Repo,
    canonical_relpath: str,
    observed_sha256: str,
) -> Literal["current", "stale", "uninventoried"]:
    """Compare ``observed_sha256`` at ``canonical_relpath`` against ``records/materials-manifest.yaml``."""
    manifest_path = repo.root / "records" / "materials-manifest.yaml"
    try:
        st = os.lstat(manifest_path)
    except FileNotFoundError:
        return "uninventoried"
    except OSError:
        return "uninventoried"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "uninventoried"
    try:
        fd = os.open(manifest_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return "uninventoried"
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        text = b"".join(chunks).decode("utf-8")
        data = yaml.load(text, Loader=UniqueKeySafeLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return "uninventoried"
    finally:
        os.close(fd)
    if not isinstance(data, Mapping):
        return "uninventoried"
    files = data.get("files")
    if not isinstance(files, Mapping):
        return "uninventoried"
    entry = files.get(canonical_relpath)
    if not isinstance(entry, Mapping):
        return "uninventoried"
    recorded = entry.get("sha256")
    if not isinstance(recorded, str):
        return "uninventoried"
    return "current" if recorded == observed_sha256 else "stale"


def read_pinned_material(
    repo: Repo,
    *,
    source_id: str,
    material_relpath: str,
    expected_sha256: str | None = None,
) -> PinnedMaterial:
    """Resolve, check source membership, read once via ``O_NOFOLLOW``, and inspect manifest freshness."""
    materials_dir = repo.learningos_root / "materials"
    physical_path, canonical_relpath = resolve_material_in_tree(
        materials_dir, material_relpath
    )
    if PurePosixPath(canonical_relpath).suffix.lower() != _PDF_SUFFIX:
        raise EvidenceVerifyError(
            "material-unsafe-path",
            f"material evidence requires a PDF file, got {canonical_relpath!r}",
        )
    verify_source_membership(repo, source_id, physical_path)
    content, sha256 = read_pinned_bytes_at_path(
        physical_path, expected_sha256=expected_sha256
    )
    manifest_status = manifest_freshness_status(repo, canonical_relpath, sha256)
    return PinnedMaterial(
        physical_path=physical_path,
        canonical_relpath=canonical_relpath,
        content=content,
        sha256=sha256,
        manifest_status=manifest_status,
    )


def _pdftotext_range(
    content: bytes, first: int, last: int, *, keep_layout: bool = False
) -> str | None:
    """Run the optional extractor on pinned bytes for one physical range."""
    try:
        proc = subprocess.run(
            ["pdftotext", *(["-layout"] if keep_layout else []),
             "-f", str(first), "-l", str(last), "-", "-"],
            input=content,
            capture_output=True,
            timeout=15 * (last - first + 1),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


#: Longest side of a page picture in pixels. Formulas stay readable, and one
#: page costs a model about as much as 1,000 tokens of text.
PICTURE_SIDE = 1000


def parse_picture_region(spec: object) -> tuple[float, float, float, float] | None:
    """Normalized ``x0,y0,x1,y1`` within [0, 1]; None means the whole page."""
    if spec is None:
        return None
    try:
        x0, y0, x1, y1 = (float(part) for part in str(spec).split(","))
    except ValueError:
        raise ValueError("region needs x0,y0,x1,y1: 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1") from None
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise ValueError("region needs x0,y0,x1,y1: 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1")
    return x0, y0, x1, y1


def pdf_page_picture(
    content: bytes, page: int, side: int = PICTURE_SIDE, region: object = None
) -> bytes | None:
    """One physical page of pinned bytes as a JPEG; None when it cannot be drawn.

    Where Poppler may not start, as in the Codex page tool, macOS draws it.
    """
    normalized = parse_picture_region(region)
    # Poppler's own defaults: a cut of width and height 0 is the whole page.
    target, left, top, width, height = side, 0, 0, 0, 0
    if normalized is not None:
        if page < 1:
            return None
        try:
            sheet = pdf_reader(content).pages[page - 1]
            wide, high = float(sheet.mediabox.width), float(sheet.mediabox.height)
            if int(sheet.get("/Rotate", 0) or 0) % 180:
                wide, high = high, wide
            target, left, top, width, height = region_pixels(wide, high, side, normalized)
        except (PDFTextError, IndexError, TypeError, ValueError, ArithmeticError):
            return None
    try:
        proc = subprocess.run(
            ["pdftoppm", "-f", str(page), "-l", str(page), "-scale-to", str(target),
             "-x", str(left), "-y", str(top), "-W", str(width), "-H", str(height),
             "-jpeg", "-jpegopt", "quality=75", "-"],
            input=content,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except OSError:
        return page_jpeg(content, page, side, normalized)
    except subprocess.TimeoutExpired:
        return None
    drawn = proc.returncode == 0 and proc.stdout.startswith(b"\xff\xd8")
    return proc.stdout if drawn else None


def _extract_page_layout_fallback(content: bytes, page: int) -> str | None:
    """Optional single-page fallback for flattened evidence checks."""
    return _pdftotext_range(content, page, page)


def _contiguous_runs(ordered: Sequence[int]) -> list[tuple[int, int]]:
    """Coalesce sorted page numbers into inclusive ``(first, last)`` runs."""
    runs: list[tuple[int, int]] = []
    for page in ordered:
        if runs and page == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], page)
        else:
            runs.append((page, page))
    return runs


def _layout_run(content: bytes, first: int, last: int) -> list[str] | None:
    """Attribute a layout run only if each requested page has its own form feed."""
    text = _pdftotext_range(content, first, last, keep_layout=True)
    if text is None:
        return None
    rendered = text.split("\f")
    if rendered[-1] == "" and len(rendered) == last - first + 2:
        return [page + "\f" for page in rendered[:-1]]
    if first == last:
        return None

    # Retry a malformed run one page at a time under the same attribution rule.
    pages = []
    for page in range(first, last + 1):
        rendered_page = _layout_run(content, page, page)
        if rendered_page is None:
            return None
        pages.extend(rendered_page)
    return pages


def pdf_layout_renderings(
    content: bytes, pages: Sequence[int]
) -> tuple[tuple[int, str], ...] | None:
    """Layout pages from pinned bytes, in physical order with their form feeds.

    Contiguous selections share one subprocess. If any page fails to render
    or cannot be attributed, the entire layout view is unavailable.
    """
    ordered = sorted({int(page) for page in pages if int(page) >= 1})
    if not ordered:
        return None
    rendered: list[tuple[int, str]] = []
    for first, last in _contiguous_runs(ordered):
        chunks = _layout_run(content, first, last)
        if chunks is None:
            return None
        rendered.extend(zip(range(first, last + 1), chunks, strict=True))
    return tuple(rendered)


def pdf_layout_text(content: bytes, pages: Sequence[int]) -> str | None:
    """Join the attributed layout renderings without changing their bytes."""
    rendered = pdf_layout_renderings(content, pages)
    return "".join(text for _, text in rendered) if rendered is not None else None


def pdf_layout_pages(content: bytes, *, timeout: float = 600.0) -> list[str] | None:
    """Layout-preserving text of every physical page, from one pdftotext run.

    The same extractor and flags as :func:`pdf_layout_renderings`, read from stdin,
    but one process for the whole document: the per-page form pipes the whole
    file once per page, which is quadratic over a corpus. Pages are split on
    pdftotext's form feeds; ``pages[0]`` is physical page 1. None when
    pdftotext is absent, fails or times out.
    """
    try:
        proc = subprocess.run(
            ["pdftotext", "-layout", "-", "-"],
            input=content,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    pages = proc.stdout.decode("utf-8", errors="replace").split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    return pages


def _contains_token_sequence(haystack: str, needle: str) -> bool:
    """Check token-bounded presence after NFC/whitespace normalization."""
    norm_haystack = normalize_quote(haystack)
    norm_needle = normalize_quote(needle)
    if not norm_needle:
        return False
    tokens = [tok for tok in _ARROW_SPLIT_RE.split(norm_needle) if tok]
    if not tokens:
        return False
    for token in tokens:
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])"
        )
        if pattern.search(norm_haystack) is None:
            return False
    return True


def _extract_pdf_page(reader: PdfReader, content: bytes, page: int) -> str:
    text = pdf_page_text(reader, page)
    if not text.strip():
        alt = _extract_page_layout_fallback(content, page)
        if alt:
            return alt
        return text
    # A page can be read in two ways; words found in one of them stand on it.
    return f"{text}\n{pdf_page_plain(reader, page)}"


def verify_pdf_evidence(
    content: bytes,
    *,
    evidence_type: str,
    spec: Mapping[str, object],
) -> tuple[str, dict[str, object], dict[str, object], str]:
    """Verify narrow mechanical alignment of ``spec`` against already-pinned PDF ``content``.

    Returns ``(anchor_status, canonical_locator, canonical_evidence, extractor)``.
    """
    try:
        reader = pdf_reader(content)
    except PDFTextError as exc:
        raise EvidenceVerifyError("pdf-unreadable", str(exc)) from exc
    pages_total = len(reader.pages)
    extractor = "pypdf"

    if evidence_type == "text-quote":
        raw_start = spec.get("page_start")
        raw_end = spec.get("page_end")
        p_start = raw_start if isinstance(raw_start, int) and not isinstance(raw_start, bool) else 0
        p_end = (
            raw_end
            if isinstance(raw_end, int) and not isinstance(raw_end, bool)
            else p_start
        )
        if p_start < 1 or p_end < p_start or p_end > pages_total:
            raise EvidenceVerifyError(
                "page-out-of-bounds",
                f"text-quote pages {p_start}-{p_end} outside 1..{pages_total}",
            )
        if (p_end - p_start + 1) > MAX_QUOTE_SPAN_PAGES:
            raise EvidenceVerifyError(
                "page-out-of-bounds",
                f"text-quote span exceeds {MAX_QUOTE_SPAN_PAGES} physical pages",
            )
        quote_raw = spec.get("exact_quote")
        if not isinstance(quote_raw, str) or not normalize_quote(quote_raw):
            raise EvidenceVerifyError(
                "quote-mismatch", "text-quote requires non-empty exact_quote"
            )
        norm_quote = normalize_quote(quote_raw)
        pages_text: list[str] = []
        for p in range(p_start, p_end + 1):
            pages_text.append(_extract_pdf_page(reader, content, p))
        joined = normalize_quote(" ".join(pages_text))
        if norm_quote not in joined:
            alt_texts: list[str] = []
            for p in range(p_start, p_end + 1):
                alt = _extract_page_layout_fallback(content, p)
                if alt:
                    alt_texts.append(alt)
            alt_joined = normalize_quote(" ".join(alt_texts)) if alt_texts else ""
            if not alt_joined or norm_quote not in alt_joined:
                raise EvidenceVerifyError(
                    "quote-mismatch",
                    f"exact quote does not appear on physical page(s) {p_start}-{p_end}",
                )
            extractor = "pdftotext"
        quote_sha = hashlib.sha256(norm_quote.encode("utf-8")).hexdigest()
        return (
            "text-matched",
            {"kind": "pdf-pages", "page_start": p_start, "page_end": p_end},
            {"exact_quote": norm_quote, "quote_sha256": quote_sha},
            extractor,
        )

    if evidence_type == "numerical-observation":
        raw_page = spec.get("page")
        page = raw_page if isinstance(raw_page, int) and not isinstance(raw_page, bool) else 0
        if page < 1 or page > pages_total:
            raise EvidenceVerifyError(
                "page-out-of-bounds",
                f"numerical-observation page {page} outside 1..{pages_total}",
            )
        metric_raw = spec.get("metric")
        value_raw = spec.get("value_text")
        if not isinstance(metric_raw, str) or not normalize_quote(metric_raw):
            raise EvidenceVerifyError(
                "value-not-found", "numerical-observation requires non-empty metric"
            )
        if not isinstance(value_raw, str) or not normalize_quote(value_raw):
            raise EvidenceVerifyError(
                "value-not-found", "numerical-observation requires non-empty value_text"
            )
        page_text = _extract_pdf_page(reader, content, page)
        if not _contains_token_sequence(page_text, value_raw):
            alt = _extract_page_layout_fallback(content, page)
            if not alt or not _contains_token_sequence(alt, value_raw):
                raise EvidenceVerifyError(
                    "value-not-found",
                    f"value_text {value_raw!r} tokens not found on physical page {page}",
                )
            extractor = "pdftotext"
        return (
            "page-token-matched",
            {"kind": "pdf-page", "page": page},
            {
                "metric": normalize_quote(metric_raw),
                "value_text": normalize_quote(value_raw),
                "unit": normalize_quote(str(spec.get("unit") or "")),
                "condition": normalize_quote(str(spec.get("condition") or "")),
            },
            extractor,
        )

    if evidence_type == "table-observation":
        raw_page = spec.get("page")
        page = raw_page if isinstance(raw_page, int) and not isinstance(raw_page, bool) else 0
        if page < 1 or page > pages_total:
            raise EvidenceVerifyError(
                "page-out-of-bounds",
                f"table-observation page {page} outside 1..{pages_total}",
            )
        table_label = normalize_quote(str(spec.get("table_label") or ""))
        row_key = normalize_quote(str(spec.get("row_key") or ""))
        column_key = normalize_quote(str(spec.get("column_key") or ""))
        value_text = normalize_quote(str(spec.get("value_text") or ""))
        if not table_label or not row_key or not column_key or not value_text:
            raise EvidenceVerifyError(
                "table-token-mismatch",
                "table-observation requires non-empty table_label, row_key, column_key, and value_text",
            )
        page_text = _extract_pdf_page(reader, content, page)
        label_ok = _contains_token_sequence(page_text.casefold(), table_label.casefold())
        value_ok = _contains_token_sequence(page_text, value_text)
        if not (label_ok and value_ok):
            alt = _extract_page_layout_fallback(content, page)
            if alt:
                alt_label_ok = _contains_token_sequence(alt.casefold(), table_label.casefold())
                alt_value_ok = _contains_token_sequence(alt, value_text)
                if alt_label_ok and alt_value_ok:
                    extractor = "pdftotext"
                    label_ok = True
                    value_ok = True
        if not (label_ok and value_ok):
            raise EvidenceVerifyError(
                "table-token-mismatch",
                f"table tokens ({table_label!r}, {value_text!r}) not matched on physical page {page}",
            )
        return (
            "table-tokens-matched",
            {"kind": "pdf-table-cell", "page": page, "table_label": table_label},
            {
                "table_label": table_label,
                "caption": normalize_quote(str(spec.get("caption") or "")),
                "row_key": row_key,
                "column_key": column_key,
                "value_text": value_text,
                "unit": normalize_quote(str(spec.get("unit") or "")),
                "dataset": normalize_quote(str(spec.get("dataset") or "")),
                "condition": normalize_quote(str(spec.get("condition") or "")),
            },
            extractor,
        )

    raise EvidenceVerifyError(
        "material-unsafe-path", f"unsupported evidence_type: {evidence_type!r}"
    )
