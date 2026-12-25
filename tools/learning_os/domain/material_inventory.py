"""Canonical byte rendering for the external-material inventory record.

The executable inventory tool and the preserved Job-collapse planner both need
this one serialization rule. Keeping it in a dependency-light Core leaf avoids
making a package module import a command-line entrypoint.
"""

from __future__ import annotations

import datetime as _dt
import re
from collections.abc import Iterable, Mapping
from functools import cache
from pathlib import Path

import yaml

MANIFEST_WIDTH = 100

_HEADER = """\
# Generated — do not hand-edit. Rebuild with:
#     python tools/materials_manifest.py --build
#
# The repository's durable record of the external materials/ tree, which is
# tracked by no Git repository. `make check` uses it to tell "the drive is
# offline" apart from "a referenced file is actually gone", and
# `--against <path>` uses it to prove a restored backup is complete.
#
# Excludes symlinks (.flat/), .DS_Store, the generated catalogue
# (README.md, FILES.txt, INDEX.html) and the per-folder SOURCES.md indexes.
"""


def render_manifest(manifest: dict) -> str:
    """Render the inventory to the one byte form shared by every writer."""
    ordered = dict(manifest)
    files = ordered.get("files")
    if isinstance(files, dict):
        ordered["files"] = dict(sorted(files.items()))
    return _HEADER + yaml.safe_dump(
        ordered,
        sort_keys=False,
        allow_unicode=True,
        width=MANIFEST_WIDTH,
    )


_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_YYYY_MM_DD = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PAGE_KEY = re.compile(r"^[1-9][0-9]*$")
_EARLIER_KEYS = frozenset({"sha256", "date", "pages"})
_ENTRY_KEYS = frozenset({"size", "sha256"})
_ENTRY_KEYS_WITH_EARLIER = frozenset({"size", "sha256", "earlier"})


def earlier_problems(earlier: object) -> list[str]:
    """Validate one file entry's ``earlier`` relocation list (STEP-3 decision 17).

    An entry is a list of old versions: ``[{sha256, date, pages}]`` where
    ``pages`` maps an old page number (a positive decimal string) to the new
    page number, or ``null`` when the old page's stored words were not found.
    """
    if not isinstance(earlier, list):
        return ["earlier must be a list"]
    problems: list[str] = []
    for index, row in enumerate(earlier):
        where = f"earlier[{index}]"
        if not isinstance(row, dict) or set(row) != _EARLIER_KEYS:
            problems.append(f"{where} must map exactly sha256, date and pages")
            continue
        digest = row["sha256"]
        if not isinstance(digest, str) or not _HEX_SHA256.fullmatch(digest):
            problems.append(f"{where}.sha256 must be 64 lowercase hex")
        date = row["date"]
        if not isinstance(date, str) or not _YYYY_MM_DD.fullmatch(date):
            problems.append(f"{where}.date must be a YYYY-MM-DD date")
        else:
            try:
                _dt.date.fromisoformat(date)
            except ValueError:
                problems.append(f"{where}.date is not a valid date")
        pages = row["pages"]
        if not isinstance(pages, dict):
            problems.append(f"{where}.pages must be a mapping")
            continue
        for old, new in pages.items():
            if not isinstance(old, str) or not _PAGE_KEY.fullmatch(old):
                problems.append(f"{where}.pages key {old!r} must be a positive page number")
            if new is not None and (
                isinstance(new, bool) or not isinstance(new, int) or new < 1
            ):
                problems.append(
                    f"{where}.pages[{old!r}] must be a positive page number or null"
                )
    return problems


def moved_pages(old: Mapping[int, str], new: Mapping[int, str], wanted: Iterable[int]) -> dict[int, int]:
    """Where pages of a replaced file stand in the new one; a page that is gone is left out.

    A page is found by its like: the new page that shares at least half of all words the
    two hold. When several are alike (a slide that builds up in steps), the one nearest to
    where its neighbours went is taken, because pages keep their order from one edition to
    the next. A page with hardly any words is found if both neighbours moved equally far.
    """
    was, now = ({page: set(re.findall(r"\w+", text.lower())) for page, text in side.items()}
                for side in (old, new))

    def share(page: int, there: int) -> float:
        both = was.get(page, set()), now.get(there, set())
        return len(both[0] & both[1]) / (len(both[0] | both[1]) or 1)

    @cache
    def alike(page: int) -> list[int]:
        shares = {there: share(page, there) for there in now}
        least = max(0.5, max(shares.values(), default=0) - 0.1)
        return [there for there, value in shares.items() if value >= least]

    def neighbour(pages: Iterable[int]) -> list[int]:
        """How far the nearest page that is found beyond doubt has moved."""
        return next(([alike(page)[0] - page] for page in pages if len(alike(page)) == 1), [])

    found: dict[int, int] = {}
    for page in wanted:
        likely = alike(page)
        if len(likely) != 1:
            before = neighbour(range(page - 1, 0, -1)) or [0]
            after = neighbour(range(page + 1, max(was, default=0) + 1))
            likely = sorted(likely, key=lambda there: min(abs(there - page - far) for far in before + after))
            if not likely and before == after and share(page, page + before[0]) >= 0.25:
                likely = [page + before[0]]
        if likely:
            found[page] = likely[0]
    return found


def manifest_handle_lookup(root: Path, prefix: str) -> dict[str, object] | None:
    """Resolve a 12-hex file handle from the manifest, including old ``earlier`` versions.

    Current fingerprints are considered before earlier ones, and file paths are
    visited in sorted order so a duplicate digest resolves deterministically.
    The caller still opens and verifies the bytes; this only reads the record.
    """
    if not isinstance(prefix, str) or not re.fullmatch(r"[0-9a-f]{12}", prefix):
        return None
    path = Path(root) / "records" / "materials-manifest.yaml"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return None
    current: dict[str, object] | None = None
    earlier: dict[str, object] | None = None
    for rel in sorted(str(key) for key in files):
        entry = files.get(rel)
        if not isinstance(entry, dict):
            continue
        current_sha = entry.get("sha256")
        if not isinstance(current_sha, str) or not _HEX_SHA256.fullmatch(current_sha):
            continue
        if current is None and current_sha.startswith(prefix):
            current = {
                "rel": rel, "current_sha256": current_sha, "earlier": False,
                "date": None, "pages": {},
            }
        rows = entry.get("earlier")
        if earlier is None and isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                old_sha = row.get("sha256")
                if not isinstance(old_sha, str) or not old_sha.startswith(prefix):
                    continue
                pages = row.get("pages")
                earlier = {
                    "rel": rel,
                    "current_sha256": current_sha,
                    "old_sha256": old_sha,
                    "earlier": True,
                    "date": row.get("date") if isinstance(row.get("date"), str) else "",
                    "pages": dict(pages) if isinstance(pages, dict) else {},
                }
                break
    return current if current is not None else earlier


def manifest_entry_problems(entry: object, *, allow_earlier: bool = True) -> list[str]:
    """Validate one materials-manifest file entry, with or without ``earlier``."""
    allowed = _ENTRY_KEYS_WITH_EARLIER if allow_earlier else _ENTRY_KEYS
    if not isinstance(entry, dict):
        return ["entry must be a mapping"]
    problems: list[str] = []
    extra = sorted(set(entry) - allowed)
    missing = sorted(_ENTRY_KEYS - set(entry))
    if extra:
        problems.append("unknown entry fields: " + ", ".join(extra))
    if missing:
        problems.append("missing entry fields: " + ", ".join(missing))
    if "size" in entry:
        size = entry["size"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            problems.append("size must be a non-negative integer")
    if "sha256" in entry:
        digest = entry["sha256"]
        if not isinstance(digest, str) or not _HEX_SHA256.fullmatch(digest):
            problems.append("sha256 must be 64 lowercase hex")
    if "earlier" in entry:
        problems.extend(earlier_problems(entry["earlier"]))
    return problems
