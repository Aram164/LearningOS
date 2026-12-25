#!/usr/bin/env python3
"""Compare two LearningOS knowledge states record-by-record by ID (H1), or inspect one record's Git history (H1b).

Reads two repository states — either two Git revisions via ``git archive`` into
a temporary directory (default ``--to WORKTREE`` reads the current working tree
directly) or two directory roots — and emits either a one-page grouped-by-kind
summary, a structured JSON report, or an invertible record-level patch.

With ``--record ID``, walks only commits touching the record's owning file(s)
over Git blobs, filtering out unrelated edits in shared YAML registries.

Read-only: never writes inside the repository and never modifies learner state.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import yaml

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from learning_os.domain.state_diff import (  # noqa: E402
    JsonObject,
    JsonValue,
    RepoState,
    apply_state_patch,
    diff_states,
    diff_value,
    format_one_page_report,
    invert_state_patch,
    report_as_dict,
    state_from_repo,
    states_equal,
    summarize_state_diff,
    values_equal,
)
from learning_os.store.contracts.write_scopes import path_segment  # noqa: E402
from learning_os.store.fingerprint import DATA_ROOTS  # noqa: E402
from learning_os.store.fs import clean_git_env, iter_files_and_top_symlinks  # noqa: E402
from learning_os.store.loading import load_repo  # noqa: E402

ARCHIVE_ROOTS: tuple[str, ...] = tuple(DATA_ROOTS) + ("archive",)
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_FRONTMATTER_RE = re.compile(r"\A---[^\S\r\n]*\r?\n(.*?)\r?\n---[^\S\r\n]*(?:\r?\n|$)", re.DOTALL)
_PREFIX_FAMILY: tuple[tuple[str, str], ...] = (
    ("concept-", "concepts"),
    ("note-", "notes"),
    ("study-map-", "study_maps"),
    ("unit-", "units"),
    ("source-", "sources"),
    ("module-", "modules"),
    ("workspace-", "workspaces"),
    ("program-", "programs"),
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="repository root (used for Git refs and WORKTREE)")
    parser.add_argument("--from", dest="from_ref", default=None,
                        help="baseline Git revision or directory path (required unless --record)")
    parser.add_argument("--to", dest="to_ref", default="WORKTREE",
                        help="target Git revision, directory path, or WORKTREE (default)")
    parser.add_argument("--record", dest="record_id", default=None,
                        help="inspect per-record Git history for one canonical ID (e.g. concept-bayes-theorem or A|type|B)")
    parser.add_argument("--family", default=None,
                        help="explicit record family for --record (concepts, relations, notes, sources, units, study_maps, modules, module_source_maps, workspaces, programs, collections)")
    parser.add_argument("--rev", default="HEAD",
                        help="Git revision to walk back from for --record (default: HEAD)")
    parser.add_argument("--limit", type=int, default=None,
                        help="maximum number of history entries for --record")
    parser.add_argument("--no-diff", action="store_true",
                        help="omit field-level diffs for --record")
    parser.add_argument("--json", action="store_true", help="print structured output as JSON")
    parser.add_argument("--patch", action="store_true", help="print the exact invertible state patch as JSON")
    parser.add_argument("--check-roundtrip", action="store_true",
                        help="verify old + patch == new and new + invert(patch) == old; exit 1 on mismatch")
    parser.add_argument("--include-extra-files", action="store_true",
                        help="also diff non-Repo canonical files under DATA_ROOTS (lecture notes, manifest, inbox)")
    return parser


def _fail(msg: str) -> int:
    print(f"compare_states: {msg}", file=sys.stderr)
    return 2


def _norm_yaml(val: object) -> JsonValue:
    if isinstance(val, (_dt.date, _dt.datetime)):
        return val.isoformat()
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, dict):
        return {str(k): _norm_yaml(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_norm_yaml(x) for x in val]
    return str(val)


def _infer_family(record_id: str) -> str | None:
    if "|" in record_id and record_id.count("|") == 2:
        return "relations"
    for prefix, fam in _PREFIX_FAMILY:
        if record_id.startswith(prefix):
            return fam
    return None


def _read_blobs_batch(repo_root: Path, specs: list[str]) -> dict[str, str | None]:
    if not specs:
        return {}
    env = clean_git_env(extra={"LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"})
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "--batch"],
        input=("\n".join(specs) + "\n").encode("utf-8"),
        capture_output=True,
        timeout=60,
        env=env,
    )
    if proc.returncode != 0:
        return {s: None for s in specs}
    buf = proc.stdout
    pos = 0
    out: dict[str, str | None] = {}
    for spec in specs:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            out[spec] = None
            break
        header = buf[pos:nl].decode("utf-8", "replace")
        pos = nl + 1
        if header.endswith(" missing") or header.endswith(" ambiguous"):
            out[spec] = None
            continue
        parts = header.split()
        if len(parts) >= 3 and parts[1] == "blob":
            size = int(parts[2])
            out[spec] = buf[pos : pos + size].decode("utf-8", "replace")
            pos += size + 1
        else:
            out[spec] = None
    return out


def _extract_record(family: str, record_id: str, relpath: str, blob: str | None) -> JsonObject | None:
    if blob is None:
        return None
    if family in ("notes", "workspaces"):
        m = _FRONTMATTER_RE.match(blob)
        meta_raw = yaml.load(m.group(1), Loader=_YAML_LOADER) if m else {}
        body = blob[m.end() :] if m else blob
        meta = _norm_yaml(meta_raw) if isinstance(meta_raw, dict) else {}
        assert isinstance(meta, dict)
        return {"relpath": relpath, "meta": meta, "body": body}
    loaded = _norm_yaml(yaml.load(blob, Loader=_YAML_LOADER) or {})
    if not isinstance(loaded, dict):
        return None
    if family == "concepts":
        rows = loaded.get("concepts")
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("id") == record_id:
                    return row
        return None
    if family == "relations":
        rows = loaded.get("relations")
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and f"{row.get('from', '')}|{row.get('type', '')}|{row.get('to', '')}" == record_id:
                    return row
        return None
    if family == "sources":
        rows = loaded.get("sources")
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("id") == record_id:
                    return row
        return None
    return loaded


def _resolve_paths(repo_root: Path, family: str, record_id: str) -> list[str]:
    if family == "relations":
        return ["knowledge/concept-relations.yaml"]
    if family == "concepts":
        return ["knowledge/concepts.yaml"]
    repo = load_repo(repo_root)
    if family == "sources":
        p = repo.source_origins.get(record_id)
        return [p.relative_to(repo_root).as_posix()] if isinstance(p, Path) else ["sources/sources.yaml"]
    if family == "notes" and record_id in repo.notes:
        return [repo.notes[record_id].path.relative_to(repo_root).as_posix()]
    if family == "units" and record_id in repo.units:
        return [repo.units[record_id].path.relative_to(repo_root).as_posix()]
    if family == "study_maps" and record_id in repo.study_maps:
        return [repo.study_maps[record_id].path.relative_to(repo_root).as_posix()]
    if family == "modules" and record_id in repo.module_origins:
        return [repo.module_origins[record_id].relative_to(repo_root).as_posix()]
    if family == "module_source_maps" and record_id in repo.module_source_map_origins:
        return [repo.module_source_map_origins[record_id].relative_to(repo_root).as_posix()]
    if family == "workspaces" and record_id in repo.workspaces:
        return [repo.workspaces[record_id].path.relative_to(repo_root).as_posix()]
    if family == "programs" and record_id in repo.programs:
        return [repo.programs[record_id].path.relative_to(repo_root).as_posix()]
    if family == "collections" and record_id in repo.collection_origins:
        return [repo.collection_origins[record_id].relative_to(repo_root).as_posix()]
    return []


def record_history(
    repo_root: Path,
    family: str,
    record_id: str,
    relpaths: list[str],
    *,
    rev: str = "HEAD",
    limit: int | None = None,
    include_diff: bool = True,
) -> list[JsonObject]:
    """Return newest-first commits that actually changed ``family/record_id``."""
    if not relpaths:
        return []
    env = clean_git_env(extra={"LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"})
    if len(relpaths) == 1:
        proc = subprocess.run(
            [
                "git", "-C", str(repo_root), "log", "--follow",
                "--name-status", "--reverse",
                "--format=COMMIT\t%H\t%at\t%an\t%s",
                rev, "--", relpaths[0],
            ],
            capture_output=True, text=True, timeout=60, env=env,
        )
    else:
        proc = subprocess.run(
            [
                "git", "-C", str(repo_root), "log", "--first-parent",
                "--name-status", "--reverse",
                "--format=COMMIT\t%H\t%at\t%an\t%s",
                rev, "--", *relpaths,
            ],
            capture_output=True, text=True, timeout=60, env=env,
        )
    if proc.returncode != 0:
        return []

    commits: list[tuple[str, int, str, str, list[str]]] = []
    cur: tuple[str, int, str, str] | None = None
    cur_paths: list[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith("COMMIT\t"):
            if cur is not None:
                commits.append((*cur, cur_paths or list(relpaths)))
            p = line.split("\t", 4)
            cur = (p[1], int(p[2]), p[3], p[4])
            cur_paths = []
        elif line.strip():
            cols = line.split("\t")
            if len(cols) >= 2:
                cur_paths.append(cols[-1])
    if cur is not None:
        commits.append((*cur, cur_paths or list(relpaths)))

    specs = [f"{sha}:{rel}" for sha, _ts, _a, _m, sp in commits for rel in sp]
    blobs = _read_blobs_batch(repo_root, specs)

    prev_doc: JsonObject | None = None
    entries: list[JsonObject] = []
    for sha, ts, author, message, step_paths in commits:
        cur_doc: JsonObject | None = None
        for rel in step_paths:
            cur_doc = _extract_record(family, record_id, rel, blobs.get(f"{sha}:{rel}"))
            if cur_doc is not None:
                break
        if prev_doc is None and cur_doc is None:
            continue
        if prev_doc is not None and cur_doc is not None and values_equal(prev_doc, cur_doc):
            continue
        entry: JsonObject = {
            "identifier": sha,
            "timestamp": ts,
            "date": _dt.datetime.fromtimestamp(ts, tz=_dt.UTC).strftime("%Y-%m-%d"),
            "author": author,
            "message": message,
        }
        if include_diff:
            if prev_doc is None and cur_doc is not None:
                entry["diff"] = {"@op": "Insert", "@insert": cur_doc}
            elif cur_doc is None and prev_doc is not None:
                entry["diff"] = {"@op": "Delete", "@delete": prev_doc}
            else:
                assert prev_doc is not None and cur_doc is not None
                d = diff_value(prev_doc, cur_doc)
                if d is not None:
                    entry["diff"] = d
        entries.append(entry)
        prev_doc = cur_doc

    newest = list(reversed(entries))
    return newest[:limit] if limit is not None else newest


def _extra_data_files(root: Path, loaded_paths: set[Path]) -> dict[str, JsonObject]:
    """Capture any canonical files under DATA_ROOTS outside load_repo's model."""
    extra: dict[str, JsonObject] = {}
    for rel_root in DATA_ROOTS:
        base = root / rel_root
        if not base.exists() or base.is_symlink():
            continue
        files, syms = iter_files_and_top_symlinks(base)
        for path in sorted([*files, *syms]):
            rel = path.relative_to(root)
            if any(part.startswith(".") for part in rel.parts):
                continue
            if path.resolve() in loaded_paths:
                continue
            key = rel.as_posix()
            if path.is_symlink():
                extra[key] = {"symlink": os.readlink(path)}
            else:
                raw = path.read_bytes()
                extra[key] = {
                    "size": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
    return extra


def _repo_loaded_paths(root: Path, repo: object) -> set[Path]:
    """Collect the resolved paths already represented by state_from_repo."""
    paths: set[Path] = set()
    for attr in ("concept_origins", "ability_origins", "source_origins", "collection_origins",
                 "module_origins", "module_source_map_origins", "unit_material_synthesis_origins"):
        mapping = getattr(repo, attr, {})
        if isinstance(mapping, dict):
            for p in mapping.values():
                if isinstance(p, Path):
                    paths.add(p.resolve())
    for attr in ("thematic_groups_path", "topics_path", "project_aliases_path", "resume_pointer_path"):
        p = getattr(repo, attr, None)
        if isinstance(p, Path):
            paths.add(p.resolve())
    for attr in ("programs", "units", "study_maps", "notes", "workspaces"):
        mapping = getattr(repo, attr, {})
        if isinstance(mapping, dict):
            for item in mapping.values():
                p = getattr(item, "path", None)
                if isinstance(p, Path):
                    paths.add(p.resolve())
    for item in getattr(repo, "garden_notes", ()):
        p = getattr(item, "path", None)
        if isinstance(p, Path):
            paths.add(p.resolve())
    coord = getattr(repo, "coordination", None)
    if coord is not None and isinstance(getattr(coord, "path", None), Path):
        paths.add(coord.path.resolve())
    for rel in ("knowledge/concept-relations.yaml", "curriculum/quarantine/index.yaml"):
        candidate = root / rel
        if candidate.exists():
            paths.add(candidate.resolve())
    rel_dir = root / "knowledge" / "concept-relations"
    if rel_dir.is_dir():
        for p in rel_dir.glob("*.yaml"):
            paths.add(p.resolve())
    return paths


def _load_state_from_dir(root: Path, *, include_extra: bool) -> RepoState:
    repo = load_repo(root)
    extra: dict[str, dict[str, JsonObject]] | None = None
    if include_extra:
        extra = {"other_data_files": _extra_data_files(root, _repo_loaded_paths(root, repo))}
    return state_from_repo(repo, extra_families=extra)


def _archive_ref_chunks(repo_root: Path, ref: str) -> tuple[list[bytes] | None, str | None]:
    env = clean_git_env(extra={"LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"})
    ls = subprocess.run(
        ["git", "-C", str(repo_root), "ls-tree", "--name-only", ref],
        capture_output=True, text=True, timeout=60, env=env,
    )
    if ls.returncode != 0:
        return None, f"cannot resolve Git revision {ref!r}: {ls.stderr.strip()}"
    top = set(ls.stdout.split())
    wanted = [name for name in ARCHIVE_ROOTS if name in top]
    if not wanted:
        return None, f"revision {ref!r} contains no canonical data roots"
    chunks: list[bytes] = []
    for root_name in wanted:
        archived = subprocess.run(
            ["git", "-C", str(repo_root), "archive", "--format=tar", ref, root_name],
            capture_output=True, timeout=180, env=env,
        )
        if archived.returncode != 0:
            return None, f"git archive failed for {ref!r} ({root_name}): {archived.stderr.decode('utf-8', 'replace').strip()}"
        chunks.append(archived.stdout)
    return chunks, None


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = args.root.resolve()
    if not repo_root.is_dir():
        return _fail(f"repository root does not exist: {repo_root}")

    if args.record_id is not None:
        family = args.family or _infer_family(args.record_id)
        if not family:
            return _fail(f"cannot infer family for {args.record_id!r}; pass --family")
        relpaths = _resolve_paths(repo_root, family, args.record_id)
        if not relpaths:
            return _fail(f"no owning file found for {family}/{args.record_id}")
        entries = record_history(
            repo_root, family, args.record_id, relpaths,
            rev=args.rev, limit=args.limit, include_diff=not args.no_diff,
        )
        if args.json:
            print(json.dumps({"family": family, "id": args.record_id, "entries": entries}, indent=2, sort_keys=True, ensure_ascii=False))
            return 0
        if not entries:
            print(f"{family}/{args.record_id}: no history found")
            return 0
        print(f"{family}/{args.record_id}: {len(entries)} change(s)")
        for e in entries:
            sha = str(e["identifier"])[:8]
            d = e.get("diff")
            if isinstance(d, dict) and "@op" in d:
                summary = str(d["@op"])
            elif isinstance(d, dict):
                summary = "changed: " + ", ".join(sorted(d.keys()))
            else:
                summary = ""
            suffix = f"  [{summary}]" if summary else ""
            print(f"  {e['date']}  {sha}  {e['message']}{suffix}")
        return 0

    if not args.from_ref:
        return _fail("--from is required (Git revision or directory path), or pass --record ID")

    with tempfile.TemporaryDirectory(prefix="los-compare-states-") as tmp:
        tmp_root = Path(tmp)
        loaded: dict[str, RepoState] = {}
        for slot, spec in (("before", args.from_ref), ("after", args.to_ref)):
            if spec == "WORKTREE":
                loaded[slot] = _load_state_from_dir(repo_root, include_extra=args.include_extra_files)
                continue
            candidate = Path(spec)
            if candidate.is_dir():
                loaded[slot] = _load_state_from_dir(candidate.resolve(), include_extra=args.include_extra_files)
                continue
            chunks, err = _archive_ref_chunks(repo_root, spec)
            if err is not None or chunks is None:
                return _fail(err or f"failed to load {slot} state")
            dest = tmp_root / path_segment(slot)
            dest.mkdir(parents=True, exist_ok=True)
            for chunk in chunks:
                with tarfile.open(fileobj=io.BytesIO(chunk)) as tar:
                    tar.extractall(path=dest, filter="data")
            loaded[slot] = _load_state_from_dir(dest, include_extra=args.include_extra_files)
        before_state = loaded["before"]
        after_state = loaded["after"]

    patch = diff_states(before_state, after_state)

    if args.check_roundtrip:
        patched, fwd_conflicts = apply_state_patch(before_state, patch)
        fwd_ok = (not fwd_conflicts) and states_equal(patched, after_state)
        inv = invert_state_patch(patch)
        restored, rev_conflicts = apply_state_patch(after_state, inv)
        rev_ok = (not rev_conflicts) and states_equal(restored, before_state)
        if not (fwd_ok and rev_ok):
            print(json.dumps({
                "ok": False,
                "forward_ok": fwd_ok,
                "forward_conflicts": len(fwd_conflicts),
                "reverse_ok": rev_ok,
                "reverse_conflicts": len(rev_conflicts),
            }, indent=2), file=sys.stderr)
            return 1

    if args.patch:
        print(json.dumps(patch, indent=2, sort_keys=True, ensure_ascii=False))
        return 0

    report = summarize_state_diff(before_state, after_state, patch)
    if args.json:
        print(json.dumps(report_as_dict(report), indent=2, sort_keys=True, ensure_ascii=False))
        return 0

    print(format_one_page_report(report, before_label=args.from_ref, after_label=args.to_ref))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
