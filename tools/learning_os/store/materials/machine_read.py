"""Pages without text, read by the recogniser that ships with macOS.

A scanned page, or a slide that is one picture, holds no words, so no search can
find it. This reads such pages once per file and keeps the words beside the cached
page texts, in ``machine-read.json``. Both indexes take them from ``searchable``. The
words are a way to find the page and never its wording: ``material-span`` does not deliver them, so no quote can rest on them.

Nothing is installed and nothing leaves the Mac. Where the recogniser or Poppler is
missing, no page is read and the search stays as it was.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from learning_os.store.contracts.write_scopes import scoped_write_target
from learning_os.store.fs import atomic_write_text_exclusive

FILE_NAME = "machine-read.json"
_TOOL = "tools/build_material_search_index.py"
_GENERATED = {"warning": f"GENERATED file - do not edit; rebuilt by python {_TOOL}", "generator": _TOOL}
#: Changing the script or the picture size changes this name, and every page is read again.
READER = "macos-vision-1"
#: A page with fewer words than this is a scan, a picture or a divider slide.
FEW_WORDS = 8
#: Pages per run of the recogniser; each run is saved, so a stopped reading goes on where it was.
BATCH = 20
#: Seconds for one run, which takes 1 to 10. Now and then a run stands still inside
#: macOS; the same pages go through on the second try.
_PATIENCE = 60
#: Longest side of the picture the recogniser gets: an A4 page at 144 dots per inch.
_SIDE = 1684
_RECOGNISE = """
ObjC.import("Vision")
function run() {
  const input = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile
  const pages = JSON.parse($.NSString.alloc.initWithDataEncoding(input, $.NSUTF8StringEncoding).js)
  return JSON.stringify(pages.map(page => {
    const request = $.VNRecognizeTextRequest.alloc.init
    request.recognitionLevel = 0
    request.usesLanguageCorrection = true
    request.recognitionLanguages = $(["de-DE", "en-US"])
    const picture = $.NSData.alloc.initWithBase64EncodedStringOptions(page, 0)
    const reader = $.VNImageRequestHandler.alloc.initWithDataOptions(picture, $({}))
    if (!reader.performRequestsError($([request]), null)) return null
    const lines = []
    for (let i = 0; i < request.results.count; i++)
      lines.push(request.results.objectAtIndex(i).topCandidates(1).objectAtIndex(0).string.js)
    return lines.join("\\n")
  }))
}
"""


def available() -> bool:
    return shutil.which("osascript") is not None and shutil.which("pdftoppm") is not None


def _checksum(pages: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(pages, sort_keys=True).encode()).hexdigest()


def readings(entry: Path) -> dict[int, str]:
    """Only accept successful readings for this exact PDF and reader."""
    path = entry / FILE_NAME
    try:
        if path.is_symlink() or entry.is_symlink() or not re.fullmatch("[0-9a-f]{64}", entry.name):
            return {}
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["reader"] != READER or record["sha256"] != entry.name:
            return {}
        pages = record["pages"]
        if not isinstance(pages, dict) or any(
            not re.fullmatch("[1-9][0-9]*", key) or not isinstance(text, str)
            for key, text in pages.items()
        ):
            return {}
        # The old writer used "" for failed renders too. Retry just those pages once.
        if "failed" not in record and "pages_checksum" not in record:
            return {int(key): text for key, text in pages.items() if text}
        if record.get("pages_checksum") != _checksum(pages):
            return {}
        return {int(key): text for key, text in pages.items()}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def searchable(own: str, reading: str) -> str:
    """The words a page is found by: its own, joined by its reading where that holds more."""
    return f"{own.strip()}\n{reading}".strip() if len(reading.split()) > len(own.split()) else own


def unread_pages(entry: Path) -> list[int]:
    """The cached pages with almost no text that no reading covers yet."""
    done = readings(entry)
    return [page for path in sorted(entry.glob("pp-*.txt"))
            if (page := int(path.stem[3:])) not in done
            and len(path.read_text(encoding="utf-8").split()) < FEW_WORDS]


def _recognise(pictures: Sequence[bytes]) -> list[str | None] | None:
    """The text of each picture, top to bottom; None when the recogniser cannot run."""
    pages = json.dumps([base64.b64encode(picture).decode("ascii") for picture in pictures])
    for _ in range(2):
        try:
            done = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", _RECOGNISE],
                input=pages, capture_output=True, text=True, check=False, timeout=_PATIENCE)
            texts = json.loads(done.stdout)
        except subprocess.TimeoutExpired:
            continue
        except (OSError, ValueError):
            return None
        if done.returncode or not isinstance(texts, list) or len(texts) != len(pictures):
            return None
        return [text if isinstance(text, str) else None for text in texts]
    return None


def read_document(repo_root: Path, digest: str, pdf: Path) -> int:
    """Read the unread pages of one cached document, batch by batch; returns how many."""
    # Every search loads this module for the words already read; only reading draws pages.
    from learning_os.store.materials.evidence_verify import pdf_page_picture

    entry = f"generated/.text-cache/{digest}"
    target = scoped_write_target(
        repo_root, f"{entry}/{FILE_NAME}", ("generated/.text-cache/*/machine-read.json",))
    todo, content, count = unread_pages(target.parent), pdf.read_bytes(), 0
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError("PDF changed before machine reading")
    pages = readings(target.parent)
    failed: list[int] = []
    for start in range(0, len(todo), BATCH):
        batch = todo[start : start + BATCH]
        drawn = {page: picture for page in batch
                 if (picture := pdf_page_picture(content, page, _SIDE)) is not None}
        texts = _recognise(list(drawn.values())) if drawn else []
        successes = {page: value for page, value in zip(drawn, texts or (), strict=False) if value is not None}
        pages.update(successes)
        failed.extend(page for page in batch if page not in successes)
        stored = {str(page): pages[page] for page in sorted(pages)}
        record = {"_generated": _GENERATED, "reader": READER, "sha256": digest,
                  "pages": stored, "pages_checksum": _checksum(stored), "failed": failed}
        atomic_write_text_exclusive(
            target, json.dumps(record, ensure_ascii=False, indent=1) + "\n",
            boundary=target.parent.resolve(), durable=False, error_factory=OSError)
        count += len(successes)
        if texts is None:
            break
    if failed:
        # Keep the last published indexes. A retry skips every successful page, including blanks.
        raise OSError(f"Machine reading failed for {digest} on pages {failed[:10]}. Retry make materials.")
    return count
