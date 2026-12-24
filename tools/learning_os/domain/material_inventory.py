"""Canonical byte rendering for the external-material inventory record.

The executable inventory tool and the preserved Job-collapse planner both need
this one serialization rule. Keeping it in a dependency-light Core leaf avoids
making a package module import a command-line entrypoint.
"""

from __future__ import annotations

import datetime as _dt
import re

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
