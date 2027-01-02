#!/usr/bin/env python3
"""Refresh the local library. Preview with --check. Rehash every source with --deep."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
import time
import traceback
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import material_text as text
import materials_manifest as inventory
import yaml

from learning_os.store.contracts.write_scopes import scoped_write_target
from learning_os.store.fs import atomic_write_text_exclusive
from learning_os.store.materials import machine_read
from learning_os.store.materials import search_index as lexical
from learning_os.store.materials import semantic_index as dense

ROOT = Path(__file__).resolve().parents[1]
ENCRYPTED, UNREADABLE = -1, -2

_REFRESH_STEPS: dict[str, tuple[str, ...]] = {
    "inventory": ("materials_manifest.py", "--build"),
    "outlines": ("material_outline.py", "--refresh"),
    "word index": ("build_material_search_index.py",),
    "meaning index": ("build_material_semantic_index.py", "--threads", "4"),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report pending work without writes")
    parser.add_argument("--deep", action="store_true", help="verify every source and cached page")
    return parser


def _stat(path: Path) -> list[int]:
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"redirected path: {path}")
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def scan(base: Path, previous: object, deep: bool) -> dict[str, dict[str, object]]:
    if base.is_symlink() or not base.is_dir():
        raise ValueError("materials directory unavailable")
    files: dict[str, dict[str, object]] = {}
    prev_map = previous if isinstance(previous, Mapping) else {}
    for rel, path in inventory.iter_material_files(base):
        pin = _stat(path)
        old = prev_map.get(rel)
        if (not deep and isinstance(old, Mapping) and old.get("stat") == pin
                and isinstance(old.get("sha256"), str)
                and re.fullmatch("[a-f0-9]{64}", old["sha256"])):
            digest = old["sha256"]
        else:
            digest = str(inventory.sha256(path))
            if _stat(path) != pin:
                raise ValueError(f"changed while reading {rel}")
        files[rel] = {"stat": pin, "sha256": digest}
    return files


def delta(
    before: Mapping[str, Mapping[str, object]],
    files: Mapping[str, Mapping[str, object]],
) -> dict[str, object]:
    removed = set(before) - set(files)
    by_digest: dict[str, list[str]] = {}
    for rel in sorted(removed):
        by_digest.setdefault(str(before[rel]["sha256"]), []).append(rel)
    new: list[str] = []
    renamed: dict[str, str] = {}
    for rel in sorted(set(files) - set(before)):
        matches = by_digest.get(str(files[rel]["sha256"]))
        if matches:
            source = matches.pop()
            renamed[source] = rel
            removed.remove(source)
        else:
            new.append(rel)
    changed = sorted(
        r for r in files.keys() & before.keys()
        if files[r]["sha256"] != before[r]["sha256"]
    )
    return {"new": new, "renamed": renamed, "changed": changed, "missing": sorted(removed)}


def _versions() -> list[str]:
    return [text.EXTRACTOR, lexical.LEXICAL_BUILDER, dense.SEMANTIC_BUILDER,
            dense.index_identity([]).sha256, machine_read.READER, str(machine_read.available())]


def _page_pin(entry: Path) -> int:
    """Bind the names and lstat metadata of every native page, without reading its contents."""
    fingerprint = hashlib.sha256()
    with os.scandir(entry) as files:
        for page in sorted(files, key=lambda item: item.name):
            if not (page.name.startswith("pp-") and page.name.endswith(".txt")):
                continue
            st = page.stat(follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("invalid cached page")
            fingerprint.update(repr((page.name, st.st_dev, st.st_ino, st.st_size,
                                     st.st_mtime_ns, st.st_ctime_ns)).encode())
    return int.from_bytes(fingerprint.digest(), "big")


def _cache_pins(root: Path, digests: set[str]) -> dict[str, list[int]]:
    cache = lexical.get_text_cache_dir(root)
    outlines = lexical.get_outline_base_dir(root)
    if any(p.is_symlink() for p in (cache, outlines)):
        raise ValueError("redirected index directory")
    pins: dict[str, list[int]] = {}
    for sha in digests:
        entry = cache / sha
        if entry.is_symlink():
            raise ValueError("redirected text cache")
        for path in (entry, entry / "index.json", outlines / f"{sha}.json"):
            pins[str(path.relative_to(root))] = _stat(path)
        pins[str(entry.relative_to(root))].append(_page_pin(entry))
        sidecar = entry / machine_read.FILE_NAME
        try:
            pin = _stat(sidecar)
        except FileNotFoundError:
            continue
        if not sidecar.is_file():
            raise ValueError("invalid machine reading")
        pin.append(int.from_bytes(hashlib.sha256(sidecar.read_bytes()).digest(), "big"))
        pins[str(sidecar.relative_to(root))] = pin
    return pins


def _outputs(root: Path, digests: set[str]) -> dict[str, list[int]]:
    """Cheap invalidation hints only. Builders still prove their inputs on reuse."""
    index = lexical.get_search_base_dir(root)
    semantic = dense.get_semantic_base_dir(root)
    if index.is_symlink() or semantic.is_symlink():
        raise ValueError("redirected index directory")
    pins = _cache_pins(root, digests)
    paths = [*index.glob("index-*.sqlite3"), index / "references.sqlite3"]
    generations = dense.generation_files(semantic)
    if len(paths) < 2 or not generations:
        return {}
    db = generations[0]
    bundle = dense.bundle_dir_path(db)
    if bundle.is_symlink():
        raise ValueError("redirected vector bundle")
    if not bundle.is_dir():
        return {}
    for path in (*paths, db, dense.verification_path(db), bundle, *bundle.iterdir()):
        pins[str(path.relative_to(root))] = _stat(path)
    return pins


def _extract(job: tuple[Path, str, str]) -> tuple[str, str, int]:
    path, digest, rel = job
    cache = lexical.get_text_cache_dir(ROOT)
    import pypdf

    logging.disable(logging.WARNING)
    # Spawned workers inherit file descriptors, not contextlib redirects.
    try:
        reader = pypdf.PdfReader(str(path))
        if reader.is_encrypted:
            return digest, rel, ENCRYPTED
        pages = len(reader.pages)
        del reader
        result = text._extract(path, digest, rel, cache, pages)
        if not isinstance(result, Mapping) or "pages" not in result:
            raise ValueError(str(result))
    except Exception:  # one damaged file must not keep every other file out of search
        print(rel, file=sys.stderr)
        traceback.print_exc()
        return digest, rel, UNREADABLE
    return digest, rel, pages


def _valid_entry(cache: Path, digest: str, record: Mapping[str, object] | None) -> bool:
    if not record or type(record.get("pages")) is not int:
        return False
    pages = record["pages"]
    assert isinstance(pages, int)
    if pages < 1:
        return False
    page_hashes = record.get("pages_sha256")
    if not isinstance(page_hashes, list) or len(page_hashes) != pages:
        return False
    return bool(text._index_valid(cache, digest, pages))


def refresh_text(base: Path, pdfs: dict[str, str], unreadable: list[str]) -> int:
    cache = lexical.get_text_cache_dir(ROOT)
    jobs: list[tuple[Path, str, str]] = []
    for digest, rel in pdfs.items():
        record = text.cache_index(cache, digest)
        if isinstance(record, dict) and _valid_entry(cache, digest, record):
            if record.get("material") != rel:
                updated = dict(record)
                updated["material"] = rel
                atomic_write_text_exclusive(
                    cache / digest / "index.json",
                    json.dumps(updated, indent=2, sort_keys=True) + "\n",
                    boundary=cache, error_factory=OSError,
                )
            continue
        jobs.append((base / rel, digest, rel))
    pages_read = 0
    if jobs:
        with ProcessPoolExecutor(max_workers=min(len(jobs), 6, os.cpu_count() or 1)) as workers:
            for digest, rel, pages in workers.map(_extract, jobs):
                if pages < 0:
                    print(f"{rel}: {'encrypted' if pages == ENCRYPTED else 'unreadable'}, excluded", flush=True)
                    if pages == UNREADABLE:
                        unreadable.append(rel)
                    del pdfs[digest]
                    continue
                text._persist_text_node(digest, rel, cache, pages)
                pages_read += pages
                print(f"{rel}: {pages} pages", flush=True)
    text._prune(cache, set(pdfs))
    return pages_read


def _run(step: str) -> None:
    spec = _REFRESH_STEPS.get(step)
    if spec is None:
        raise ValueError(f"unsupported refresh step: {step!r}")
    script, *args = spec
    print(script, flush=True)
    subprocess.run(
        [sys.executable, "-B", str(ROOT / "tools" / script), *args],
        stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stdout,
        check=True, cwd=ROOT,
    )


def _count_items(changes: Mapping[str, object]) -> str:
    parts: list[str] = []
    for kind, items in changes.items():
        if isinstance(items, (list, dict)):
            parts.append(f"{len(items)} {kind}")
    summary = ", ".join(parts)
    missing = changes.get("missing")
    if isinstance(missing, list) and missing:
        summary += " (" + ", ".join(json.dumps(str(r), ensure_ascii=False) for r in missing[:4]) + ")"
    return summary


def refresh(*, check: bool, deep: bool) -> tuple[int, str]:
    base = Path(inventory.materials_root(ROOT))
    directory = lexical.get_search_base_dir(ROOT)
    if directory.resolve() != directory:
        raise ValueError("redirected refresh directory")
    stamp = directory / "refresh.json"
    if stamp.is_symlink():
        raise ValueError("redirected stamp")
    try:
        loaded = json.loads(stamp.read_text(encoding="utf-8"))
        last: dict[str, object] = loaded if isinstance(loaded, dict) else {}
    except (FileNotFoundError, ValueError):
        last = {}
    manifest = ROOT / "records/materials-manifest.yaml"
    if manifest.resolve() != manifest:
        raise ValueError("redirected inventory")
    saved = inventory.load_manifest(manifest)
    if manifest.exists() and (not isinstance(saved, dict) or not isinstance(saved.get("files"), dict)):
        raise ValueError("invalid inventory")
    before: dict[str, dict[str, object]] = saved["files"] if isinstance(saved, dict) else {}
    files = scan(base, last.get("files", {}), deep)
    changes = delta(before, files)
    pdfs = {str(row["sha256"]): rel for rel, row in files.items() if rel.lower().endswith(".pdf")}
    summary = _count_items(changes)
    cache = lexical.get_text_cache_dir(ROOT)
    for path in (cache, lexical.get_outline_base_dir(ROOT), dense.get_semantic_base_dir(ROOT)):
        if path.resolve() != path:
            raise ValueError("redirected cache or index")
    for sha in pdfs:
        if (cache / sha).is_symlink() or (cache / sha / "index.json").is_symlink():
            raise ValueError("redirected cache entry")
    raw_exclusions = last.get("encrypted")
    exclusions = (
        [item for item in raw_exclusions if isinstance(item, str)]
        if isinstance(raw_exclusions, list) and all(isinstance(d, str) for d in raw_exclusions)
        else []
    )
    active = set(pdfs) - set(exclusions)
    try:
        outputs = _outputs(ROOT, active)
    except FileNotFoundError:
        outputs = {}
    if (not any(changes.values()) and outputs and outputs == last.get("outputs")
            and files == last.get("files") and _versions() == last.get("versions")
            and (not deep or all(_valid_entry(cache, d, text.cache_index(cache, d)) for d in active))):
        excluded = f" {len(exclusions)} encrypted PDFs excluded." if exclusions else ""
        return 0, f"Up to date.{excluded}"
    if check:
        return 1, f"Refresh due. {summary}."
    if not pdfs:
        raise ValueError(f"No PDFs available. Inventory retained. {summary}")
    log = scoped_write_target(ROOT, directory / "refresh.log", ("generated/material-search/**",))
    stage = "inventory"
    fd = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as out:
        if os.fstat(fd).st_nlink != 1:
            raise ValueError("linked diagnostic log")
        os.fchmod(fd, 0o600)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            # Child interpreters write warnings directly to fd 2.
            saved_fd = os.dup(2)
            try:
                print(time.ctime(), changes, flush=True)
                os.dup2(out.fileno(), 2)
                if any(changes.values()):
                    _run("inventory")
                stage = "text"
                original = dict(pdfs)
                unreadable: list[str] = []
                pages = refresh_text(base, pdfs, unreadable)
                unreadable_set = set(unreadable)
                unreadable_shas = {d for d, r in original.items() if r in unreadable_set}
                encrypted = sorted(d for d in set(original) - set(pdfs) if d not in unreadable_shas)
                stage = "outlines"
                _run("outlines")
                stage = "word index"
                native = {sha: _page_pin(cache / sha) for sha in pdfs}
                _run("word index")
                # Only the word builder can extend the readings. Neither builder
                # may replace page text or certify a different input generation.
                inputs = _cache_pins(ROOT, set(pdfs))
                if any(inputs[str((cache / sha).relative_to(ROOT))][-1] != pin for sha, pin in native.items()):
                    raise ValueError("page files changed while indexing words")
                stage = "meaning index"
                _run("meaning index")
                stage = "verification"
                saved_after = inventory.load_manifest(manifest)
                after_files = saved_after["files"] if isinstance(saved_after, dict) else {}
                if scan(base, files, False) != files or any(delta(after_files, files).values()):
                    raise ValueError("inventory changed during refresh")
                outputs = _outputs(ROOT, set(pdfs))
                if any(outputs.get(name) != pin for name, pin in inputs.items()):
                    raise ValueError("cache changed while indexing meaning")
                if not outputs:
                    raise ValueError("incomplete index generation")
                # Damaged files (and any duplicate path with the same digest) stay off the stamp,
                # so the next run retries them and search names them.
                done = {rel: row for rel, row in files.items() if str(row["sha256"]) not in unreadable_shas}
                payload = {"_generated": text._generated_header("tools/refresh_materials.py"),
                           "encrypted": encrypted, "files": done, "outputs": outputs, "versions": _versions()}
                atomic_write_text_exclusive(stamp, json.dumps(payload) + "\n", boundary=directory, error_factory=OSError)
            except Exception:
                traceback.print_exc()
                return 1, f"Stopped at {stage}. {summary}. Retry make materials. See {log.relative_to(ROOT)}."
            finally:
                os.dup2(saved_fd, 2)
                os.close(saved_fd)
    excluded = f" {len(encrypted)} encrypted PDFs excluded." if encrypted else ""
    if unreadable:
        names = ", ".join(json.dumps(r, ensure_ascii=False) for r in unreadable[:4])
        return 1, (f"{summary}. {pages} pages read. Search ready without {len(unreadable)} unreadable: "
                   f"{names}.{excluded} See {log.relative_to(ROOT)}.")
    return 0, f"{summary}. {pages} pages read. Search ready.{excluded}"


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    start = time.monotonic()
    try:
        # The repository directory is stable, including across projection swaps.
        with contextlib.ExitStack() as stack:
            fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, fd)
            fcntl.flock(fd, (fcntl.LOCK_SH if args.check else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            if not args.check:
                directory = lexical.get_search_base_dir(ROOT)
                if directory.resolve() != directory:
                    raise ValueError("redirected refresh directory")
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            code, line = refresh(check=args.check, deep=args.deep)
    except BlockingIOError:
        code, line = 3, "Materials refresh already running."
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as exc:
        code, line = 1, "Refresh stopped. " + " ".join(str(exc).splitlines())
    print(f"{line} {time.monotonic() - start:.2f}s")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
