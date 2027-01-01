#!/usr/bin/env python3
"""Refresh the local library. Preview with --check. Rehash every source with --deep."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import time
import traceback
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report pending work without writes")
    parser.add_argument("--deep", action="store_true", help="verify every source and cached page")
    return parser


def _stat(path: Path) -> list[int]:
    st = path.lstat()
    if path.is_symlink():
        raise ValueError(f"redirected path: {path}")
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def scan(base: Path, previous: dict, deep: bool) -> dict:
    if base.is_symlink() or not base.is_dir():
        raise ValueError("materials directory unavailable")
    files = {}
    if not isinstance(previous, dict):
        previous = {}
    for rel, path in inventory.iter_material_files(base):
        pin = _stat(path)
        old = previous.get(rel, {})
        if (not deep and isinstance(old, dict) and old.get("stat") == pin
                and re.fullmatch("[a-f0-9]{64}", str(old.get("sha256")))):
            digest = old["sha256"]
        else:
            digest = inventory.sha256(path)
            if _stat(path) != pin:
                raise ValueError(f"changed while reading {rel}")
        files[rel] = {"stat": pin, "sha256": digest}
    return files


def delta(before: dict, files: dict) -> dict:
    removed = set(before) - set(files)
    by_digest: dict[str, list[str]] = {}
    for rel in sorted(removed):
        by_digest.setdefault(before[rel]["sha256"], []).append(rel)
    new, renamed = [], {}
    for rel in sorted(set(files) - set(before)):
        matches = by_digest.get(files[rel]["sha256"])
        if matches:
            source = matches.pop()
            renamed[source] = rel
            removed.remove(source)
        else:
            new.append(rel)
    return {"new": new, "renamed": renamed,
            "changed": sorted(r for r in files.keys() & before.keys() if files[r]["sha256"] != before[r]["sha256"]),
            "missing": sorted(removed)}


def _versions() -> list[str]:
    return [text.EXTRACTOR, lexical.LEXICAL_BUILDER, dense.SEMANTIC_BUILDER,
            dense.index_identity([]).sha256, machine_read.READER]


def _outputs(root: Path, digests: set[str]) -> dict:
    """Cheap invalidation hints only. Builders still prove their inputs on reuse."""
    cache = lexical.get_text_cache_dir(root)
    outlines = lexical.get_outline_base_dir(root)
    index = lexical.get_search_base_dir(root)
    semantic = dense.get_semantic_base_dir(root)
    if any(p.is_symlink() for p in (cache, outlines, semantic, index)):
        raise ValueError("redirected index directory")
    pins = {}
    for sha in digests:
        entry = cache / sha
        if entry.is_symlink():
            raise ValueError("redirected text cache")
        for path in (entry, entry / "index.json", outlines / f"{sha}.json"):
            pins[str(path.relative_to(root))] = _stat(path)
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
        if "pages" not in result:
            raise ValueError(str(result))
    except Exception:  # one damaged file must not keep every other file out of search
        print(rel, file=sys.stderr)
        traceback.print_exc()
        return digest, rel, UNREADABLE
    return digest, rel, pages


def _valid_entry(cache: Path, digest: str, record: dict | None) -> bool:
    if not record or type(record.get("pages")) is not int or record["pages"] < 1:
        return False
    if not isinstance(record.get("pages_sha256"), list) or len(record["pages_sha256"]) != record["pages"]:
        return False
    return text._index_valid(cache, digest, record["pages"])


def refresh_text(base: Path, pdfs: dict[str, str], unreadable: list[str]) -> int:
    cache = lexical.get_text_cache_dir(ROOT)
    jobs = []
    for digest, rel in pdfs.items():
        record = text.cache_index(cache, digest)
        if record and _valid_entry(cache, digest, record):
            if record.get("material") != rel:
                record["material"] = rel
                atomic_write_text_exclusive(cache / digest / "index.json", json.dumps(record, indent=2, sort_keys=True) + "\n",
                                            boundary=cache, error_factory=OSError)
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


def _run(script: str, *args: str) -> None:
    print(script, flush=True)
    subprocess.run([sys.executable, "-B", str(ROOT / "tools" / script), *args],
                   stdout=sys.stdout, stderr=sys.stdout, check=True, cwd=ROOT)


def refresh(*, check: bool, deep: bool) -> tuple[int, str]:
    base = inventory.materials_root(ROOT)
    directory = lexical.get_search_base_dir(ROOT)
    if directory.resolve() != directory:
        raise ValueError("redirected refresh directory")
    stamp = directory / "refresh.json"
    if stamp.is_symlink():
        raise ValueError("redirected stamp")
    try:
        last = json.loads(stamp.read_text())
        if not isinstance(last, dict):
            last = {}
    except (FileNotFoundError, ValueError):
        last = {}
    manifest = ROOT / "records/materials-manifest.yaml"
    if manifest.resolve() != manifest:
        raise ValueError("redirected inventory")
    saved = inventory.load_manifest(manifest)
    if manifest.exists() and (not isinstance(saved, dict) or not isinstance(saved.get("files"), dict)):
        raise ValueError("invalid inventory")
    before = saved["files"] if saved else {}
    files = scan(base, last.get("files", {}), deep)
    changes = delta(before, files)
    pdfs = {row["sha256"]: rel for rel, row in files.items() if rel.lower().endswith(".pdf")}
    summary = ", ".join(f"{len(items)} {kind}" for kind, items in changes.items())
    if changes["missing"]:
        summary += " (" + ", ".join(json.dumps(r, ensure_ascii=False) for r in changes["missing"][:4]) + ")"
    cache = lexical.get_text_cache_dir(ROOT)
    for path in (cache, lexical.get_outline_base_dir(ROOT), dense.get_semantic_base_dir(ROOT)):
        if path.resolve() != path:
            raise ValueError("redirected cache or index")
    for sha in pdfs:
        if (cache / sha).is_symlink() or (cache / sha / "index.json").is_symlink():
            raise ValueError("redirected cache entry")
    exclusions = last.get("encrypted")
    if not isinstance(exclusions, list) or not all(isinstance(d, str) for d in exclusions):
        exclusions = []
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
    with os.fdopen(fd, "a") as out:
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
                    _run("materials_manifest.py", "--build")
                stage = "text"
                original = dict(pdfs)
                unreadable: list[str] = []
                pages = refresh_text(base, pdfs, unreadable)
                encrypted = sorted(d for d in set(original) - set(pdfs) if original[d] not in unreadable)
                stage = "outlines"
                _run("material_outline.py", "--refresh")
                stage = "word index"
                _run("build_material_search_index.py")
                stage = "meaning index"
                _run("build_material_semantic_index.py", "--threads", "4")
                stage = "verification"
                if scan(base, files, False) != files or any(delta(inventory.load_manifest(manifest)["files"], files).values()):
                    raise ValueError("inventory changed during refresh")
                outputs = _outputs(ROOT, set(pdfs))
                if not outputs:
                    raise ValueError("incomplete index generation")
                # A damaged file stays off the stamp, so the next run tries it again and search names it.
                done = {rel: row for rel, row in files.items() if rel not in unreadable}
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
