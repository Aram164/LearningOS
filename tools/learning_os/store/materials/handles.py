"""One material handle resolution contract (independent review #13/#14/#17).

Navigation and evidence admission share this resolver but not a policy:
``allow_earlier=True`` resolves a historical fingerprint to the current file
and its recorded page map (a useful navigation hint, never evidence);
``allow_earlier=False`` resolves only current bytes and a unique registered
owner.  The resolver caches its per-request reads so one save does not hash or
extract the same PDF again for each item.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

import yaml

from learning_os.domain.material_inventory import manifest_handle_lookup
from learning_os.store.materials.pdf_text import PDFTextError, pdf_page_text, pdf_reader
from learning_os.store.materials.resolution import (
    MaterialPathError,
    open_material_relpath,
    parse_material_uri,
    resolve_material_target,
)
from learning_os.store.materials.search_index import GenerationError, open_index

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pypdf import PdfReader

    from learning_os.domain.snapshot import Repo

_HEX_PREFIX_RE = re.compile(r"^[0-9a-f]{12}$")


@dataclass(frozen=True)
class MaterialHandle:
    prefix: str
    #: The current file's digest (bare 64 hex).
    sha256: str
    #: Materials-root-relative canonical path (the manifest key).
    material_path: str
    pages_total: int
    content: bytes
    live_path: Path
    owners: tuple[str, ...]
    #: Set only when the prefix named an earlier fingerprint (navigation).
    earlier: bool = False
    earlier_sha256: str | None = None
    date: str | None = None
    pages_map: dict[str, int | None] = field(default_factory=dict)

    @property
    def digest(self) -> str:
        return "sha256:" + self.sha256


def source_relative_material_path(
    repo: Repo, material_path: str, owner: str | None,
) -> str:
    """The source-relative path ``verified_binding`` expects, or material_path."""
    if owner is None or owner not in repo.sources:
        return material_path
    uri = repo.sources[owner].get("material")
    parsed = parse_material_uri(uri)
    if parsed is None:
        return material_path
    box = repo.learningos_root / "materials"
    try:
        physical = (box / material_path).resolve()
    except (OSError, RuntimeError):
        return parsed.path if parsed.path.lower().endswith(".pdf") else material_path
    try:
        target = resolve_material_target(
            str(uri), resolution_root=repo.materials_root,
            boundary_root=box,
        ).resolve()
    except (OSError, ValueError, RuntimeError):
        target = None
    if parsed.path.lower().endswith(".pdf"):
        if target is None or physical == target:
            return parsed.path
    elif target is not None:
        try:
            rel = physical.relative_to(target).as_posix()
            return f"{parsed.path.rstrip('/')}/{rel}"
        except ValueError:
            pass
    try:
        owner_root = resolve_material_target(
            f"material://{owner}", resolution_root=repo.materials_root,
            boundary_root=box,
        ).resolve()
        rel = physical.relative_to(owner_root).as_posix()
        return f"{owner}/{rel}"
    except (OSError, ValueError, RuntimeError):
        return material_path


def material_owners(repo: Repo) -> dict[str, tuple[str, ...]]:
    """Canonical path -> sorted unique registered owners (all ambiguity kept)."""
    from learning_os.store.materials.search_index import material_source_index

    return {
        path: tuple(sorted(set(owners)))
        for path, owners in material_source_index(repo).items()
    }


def _read_materials_file(repo: Repo, relative: str) -> tuple[Path, bytes]:
    """Open ``relative`` below materials/ with the shared one-descriptor reader."""
    box = repo.learningos_root / "materials"
    try:
        physical, handle = open_material_relpath(box, relative)
    except MaterialPathError as exc:
        if exc.reason == "bad-form":
            raise MaterialPathError("bad-form", exc.message) from exc
        raise
    try:
        before = os.fstat(handle)
        if not stat.S_ISREG(before.st_mode):
            raise MaterialPathError("not-regular", f"not a regular file: {relative!r}")
        chunks: list[bytes] = []
        while chunk := os.read(handle, 1 << 20):
            chunks.append(chunk)
        after = os.fstat(handle)
    finally:
        os.close(handle)
    if (
        (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    ):
        raise MaterialPathError("io-error", f"material changed while reading: {relative!r}")
    return physical, b"".join(chunks)


class MaterialResolver:
    """Request-local cached resolver over one repository snapshot."""

    def __init__(self, root: Path, repo: Repo) -> None:
        self.root = root
        self.repo = repo
        self._docs_loaded = False
        self._docs: dict[str, tuple[str, int]] = {}
        self._manifest_loaded = False
        self._manifest_files: dict[str, object] = {}
        self._owners: dict[str, tuple[str, ...]] | None = None
        self._resolved: dict[tuple[str, bool], tuple[MaterialHandle | None, str | None, dict[str, object]]] = {}
        self._by_sha: dict[str, MaterialHandle] = {}
        self._readers: dict[str, PdfReader] = {}
        self._page_texts: dict[tuple[str, int], str] = {}
        self._all_texts: dict[str, dict[int, str]] = {}

    # -- loading ---------------------------------------------------------
    def _load_docs(self) -> None:
        if self._docs_loaded:
            return
        self._docs_loaded = True
        try:
            reader = open_index(self.root)
        except GenerationError:
            return
        try:
            self._docs = {
                sha: (doc.material, doc.pages_total)
                for sha, doc in reader.docs.items()
            }
        finally:
            reader.close()

    def _load_manifest(self) -> None:
        if self._manifest_loaded:
            return
        self._manifest_loaded = True
        path = self.root / "records" / "materials-manifest.yaml"
        if path.is_symlink() or not path.is_file():
            return
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            return
        files = data.get("files") if isinstance(data, dict) else None
        if isinstance(files, dict):
            self._manifest_files = files

    def _current_from_manifest(self, prefix: str) -> tuple[str, str, int | None] | None:
        self._load_manifest()
        matches = sorted(
            (str(row.get("sha256")), rel)
            for rel, row in self._manifest_files.items()
            if isinstance(row, dict) and str(row.get("sha256", "")).startswith(prefix)
        )
        if not matches:
            return None
        shas = {sha for sha, _ in matches}
        if len(shas) != 1:
            return None
        sha, rel = matches[0]
        return sha, rel, None

    def _owners_for(self, material_path: str) -> tuple[str, ...]:
        if self._owners is None:
            self._owners = material_owners(self.repo)
        return self._owners.get(material_path, ())

    # -- handle resolution ----------------------------------------------
    def resolve_detail(
        self, prefix: str, *, allow_earlier: bool = False,
    ) -> tuple[MaterialHandle | None, str | None, dict[str, object]]:
        """The handle, or why not: ``missing``/``ambiguous`` name no file at all,
        ``boundary``/``unreadable``/``file-changed``/``bad-material`` name one
        that may not serve as evidence."""
        key = (prefix, allow_earlier)
        cached = self._resolved.get(key)
        if cached is not None:
            return cached
        result = self._resolve_detail(prefix, allow_earlier=allow_earlier)
        self._resolved[key] = result
        return result

    def _resolve_detail(
        self, prefix: str, *, allow_earlier: bool,
    ) -> tuple[MaterialHandle | None, str | None, dict[str, object]]:
        if not isinstance(prefix, str) or _HEX_PREFIX_RE.fullmatch(prefix) is None:
            return None, "missing", {}
        self._load_docs()
        index_matches = sorted(
            (sha, material, pages)
            for sha, (material, pages) in self._docs.items()
            if sha.startswith(prefix)
        )
        sha: str | None = None
        material_path: str | None = None
        index_pages: int | None = None
        if len(index_matches) == 1:
            sha, material_path, index_pages = index_matches[0]
        elif len(index_matches) > 1:
            return None, "ambiguous", {}
        else:
            manifest_match = self._current_from_manifest(prefix)
            if manifest_match is not None:
                sha, material_path, _ = manifest_match
        earlier_info: dict[str, object] | None = None
        earlier = False
        if sha is None and allow_earlier:
            earlier_info = manifest_handle_lookup(self.root, prefix)
            if earlier_info is None:
                return None, "missing", {}
            material_path = str(earlier_info["rel"])
            sha = str(earlier_info["current_sha256"])
            earlier = bool(earlier_info.get("earlier"))
        if sha is None or material_path is None:
            return None, "missing", {}
        try:
            live_path, content = _read_materials_file(self.repo, material_path)
        except MaterialPathError as exc:
            why = "boundary" if exc.reason in {"bad-form", "symlink"} else "unreadable"
            return None, why, {
                "rel": material_path, "recorded": sha, "error": exc.message,
            }
        observed = hashlib.sha256(content).hexdigest()
        if observed != sha:
            return None, "file-changed", {
                "rel": material_path, "recorded": sha, "observed": observed,
            }
        try:
            reader = pdf_reader(content)
            pages_total = len(reader.pages)
        except PDFTextError as exc:
            return None, "bad-material", {
                "rel": material_path, "error": str(exc),
            }
        if index_pages is not None and index_pages != pages_total:
            return None, "bad-material", {
                "rel": material_path, "error": "indexed page count differs from file",
            }
        handle = MaterialHandle(
            prefix=prefix,
            sha256=sha,
            material_path=material_path,
            pages_total=pages_total,
            content=content,
            live_path=live_path,
            owners=self._owners_for(material_path),
            earlier=earlier,
            earlier_sha256=(
                str(earlier_info.get("old_sha256"))
                if earlier_info is not None and earlier_info.get("earlier") else None
            ),
            date=(
                str(earlier_info.get("date") or "")
                if earlier_info is not None and earlier_info.get("earlier") else None
            ),
            pages_map=(
                dict(cast(dict[str, int | None], earlier_info.get("pages") or {}))
                if earlier_info is not None and earlier_info.get("earlier") else {}
            ),
        )
        self._by_sha.setdefault(sha, handle)
        return handle, None, {}

    # -- text access -----------------------------------------------------
    def _reader_for(self, sha: str) -> PdfReader:
        reader = self._readers.get(sha)
        if reader is None:
            handle = self._by_sha.get(sha)
            content = handle.content if handle is not None else b""
            reader = pdf_reader(content)
            self._readers[sha] = reader
        return reader

    def register_content(self, sha: str, content: bytes, live_path: Path | None = None) -> None:
        if sha in self._by_sha:
            return
        self._by_sha[sha] = MaterialHandle(
            prefix=sha[:12], sha256=sha, material_path="", pages_total=len(pdf_reader(content).pages),
            content=content, live_path=live_path or Path(), owners=(),
        )

    def page_text(self, sha: str, page: int) -> str:
        key = (sha, page)
        if key in self._page_texts:
            return self._page_texts[key]
        cached = self.root / "generated" / ".text-cache" / sha / f"pp-{page:04d}.txt"
        if cached.is_file():
            try:
                text = cached.read_text(encoding="utf-8")
                self._page_texts[key] = text
                return text
            except OSError:
                pass
        try:
            reader = open_index(self.root)
            try:
                rows = reader.connect().execute(
                    "select body from material_fts where sha256 = ? and page_no = ?",
                    (sha, page),
                ).fetchall()
            finally:
                reader.close()
            if rows:
                text = str(rows[0][0] or "")
                self._page_texts[key] = text
                return text
        except (GenerationError, Exception):
            pass
        try:
            text = pdf_page_text(self._reader_for(sha), page)
        except PDFTextError:
            text = ""
        self._page_texts[key] = text
        return text

    def all_page_texts(self, sha: str) -> dict[int, str]:
        if sha in self._all_texts:
            return self._all_texts[sha]
        cache_dir = self.root / "generated" / ".text-cache" / sha
        if cache_dir.is_dir():
            texts: dict[int, str] = {}
            for path in sorted(cache_dir.glob("pp-*.txt")):
                match = re.fullmatch(r"pp-(\d+)\.txt", path.name)
                if match:
                    try:
                        texts[int(match.group(1))] = path.read_text(encoding="utf-8")
                    except OSError:
                        pass
            if texts:
                self._all_texts[sha] = texts
                return texts
        try:
            reader = open_index(self.root)
            try:
                rows = reader.connect().execute(
                    "select page_no, body from material_fts where sha256 = ?", (sha,),
                ).fetchall()
            finally:
                reader.close()
            if rows:
                texts = {int(page): str(body or "") for page, body in rows}
                self._all_texts[sha] = texts
                return texts
        except (GenerationError, Exception):
            pass
        try:
            pdf = self._reader_for(sha)
            texts = {
                number: pdf_page_text(pdf, number)
                for number in range(1, len(pdf.pages) + 1)
            }
        except PDFTextError:
            texts = {}
        self._all_texts[sha] = texts
        return texts
