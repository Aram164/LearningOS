"""Read-only historical state reconstruction from Git history and receipts (H4).

Rebuilds past repository states purely from existing Git commits/blobs and
committed transaction receipts under ``operations/transactions/`` — zero new
database, zero second store, zero repository writes.

Datomic's lesson: an older state is a value queried through the exact same read
commands as today. Where exact reconstruction cannot be proven from Git and
receipt cryptographic fingerprints, this module fails closed with a named
``AsOfError`` and never guesses.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import io
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo

import yaml

from learning_os.store.contracts.write_scopes import relative_path
from learning_os.store.fingerprint import (
    CANONICAL_ROOTS,
    CONTRACT_ROOTS,
    DATA_ROOTS,
    FINGERPRINT_DEFINITION_VERSION,
)
from learning_os.store.fs import clean_git_env
from learning_os.store.receipt_chain import ID_PATTERN, RECEIPT_DIR, receipt_shape_ok

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_ISO_TS_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-][0-9]{2}:[0-9]{2})?$")
_LOCAL_TZ = ZoneInfo("Europe/Berlin")


class AsOfError(ValueError):
    """Fail-closed error when a historical state cannot be reconstructed honestly."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AsOfResolution:
    """Verified instructions to materialize a historical repository snapshot."""

    target: str
    kind: str  # "date" | "timestamp" | "receipt"
    as_of_iso: str
    method: str  # "git-commit" | "git-commit-receipt-verified" | "receipt-spliced-forward" | "receipt-spliced-backward"
    base_commit: str
    receipt_id: str | None
    verified_fingerprint: str | None  # "canonical" | "data_roots" | None
    expected_fingerprint: str | None
    patch_blobs: tuple[tuple[str, str | None], ...]  # (relpath, git_blob_oid_or_None_for_delete)
    note: str


@dataclass(frozen=True)
class ReceiptAuditRow:
    """Outcome of exact reconstruction verification for one committed receipt."""

    receipt_id: str
    committed_at: str
    rebuilt: bool
    method: str | None  # "direct_git_commit" | "blob_spliced_forward" | "blob_spliced_backward" | None
    verified_on: str | None  # "canonical" | "data_roots" | None
    commit: str | None
    gap_reason: str | None  # "pre_git_history" | "overwritten_before_git_commit" | "untracked_or_unreceipted_divergence" | "not_in_git"


@dataclass(frozen=True)
class DayAuditRow:
    """Outcome of daily end-of-day reconstruction check."""

    day: str
    rebuilt: bool
    method: str | None  # "git_commit" | "receipt_spliced" | None
    commit: str | None
    receipt_id: str | None
    gap_reason: str | None


@dataclass(frozen=True)
class AsOfAudit:
    """Complete cryptographic audit of all receipts and daily history."""

    base_ref: str
    total_transaction_dir_yaml: int
    ledger_yaml_files: tuple[str, ...]
    committed_receipts: int
    rebuilt_receipts: int
    rebuilt_direct_git: int
    rebuilt_blob_spliced: int
    receipt_gap_counts: dict[str, int]
    receipt_rows: tuple[ReceiptAuditRow, ...]
    days_since: str
    days_until: str
    total_days: int
    rebuilt_days: int
    naive_git_only_days: int
    day_rows: tuple[DayAuditRow, ...]

    def summary_dict(self) -> dict[str, object]:
        return {
            "base_ref": self.base_ref,
            "total_transaction_dir_yaml": self.total_transaction_dir_yaml,
            "ledger_yaml_files": list(self.ledger_yaml_files),
            "committed_receipts": self.committed_receipts,
            "rebuilt_receipts": self.rebuilt_receipts,
            "rebuilt_direct_git": self.rebuilt_direct_git,
            "rebuilt_blob_spliced": self.rebuilt_blob_spliced,
            "unrebuildable_receipts": self.committed_receipts - self.rebuilt_receipts,
            "receipt_gap_counts": dict(self.receipt_gap_counts),
            "days_since": self.days_since,
            "days_until": self.days_until,
            "total_days": self.total_days,
            "rebuilt_days": self.rebuilt_days,
            "rebuilt_days_pct": round(100.0 * self.rebuilt_days / self.total_days, 2) if self.total_days else 0.0,
            "naive_git_only_days": self.naive_git_only_days,
            "naive_git_only_pct": round(100.0 * self.naive_git_only_days / self.total_days, 2) if self.total_days else 0.0,
            "gap_days": [
                {
                    "day": row.day,
                    "receipt_id": row.receipt_id,
                    "gap_reason": row.gap_reason,
                }
                for row in self.day_rows
                if not row.rebuilt
            ],
        }


def _git_env() -> dict[str, str]:
    return clean_git_env(extra={"LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"})


def _git(repo_root: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_git_env(),
    )


def _git_bytes(
    repo_root: Path, *args: str, stdin_bytes: bytes | None = None, timeout: int = 120,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        input=stdin_bytes,
        capture_output=True,
        timeout=timeout,
        env=_git_env(),
    )


def _ensure_git_repo(repo_root: Path) -> None:
    proc = _git(repo_root, "rev-parse", "--is-inside-work-tree")
    if proc.returncode != 0 or proc.stdout.strip() != "true":
        raise AsOfError("not_a_git_repo", f"{repo_root} is not a Git repository")


def _cat_blobs_batch(repo_root: Path, specs: list[str]) -> dict[str, bytes]:
    if not specs:
        return {}
    proc = _git_bytes(
        repo_root, "cat-file", "--batch", stdin_bytes=("\n".join(specs) + "\n").encode("utf-8"),
    )
    if proc.returncode != 0:
        return {}
    buf = proc.stdout
    pos = 0
    out: dict[str, bytes] = {}
    for spec in specs:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            break
        header = buf[pos:nl].decode("utf-8", "replace")
        pos = nl + 1
        if header.endswith(" missing") or header.endswith(" ambiguous"):
            continue
        parts = header.split()
        if len(parts) >= 3:
            size = int(parts[2])
            data = buf[pos : pos + size]
            pos += size + 1
            if parts[1] == "blob":
                out[spec] = data
    return out


def _tree_canonical_blobs(repo_root: Path, commit: str) -> dict[str, str]:
    """Return relpath -> git blob oid for all canonical files in ``commit``."""
    proc = _git(repo_root, "ls-tree", "-r", commit)
    if proc.returncode != 0:
        return {}
    roots_top = {r.split("/", 1)[0] for r in CANONICAL_ROOTS}
    result: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "\t" not in line:
            continue
        meta, rel = line.split("\t", 1)
        if rel.split("/", 1)[0] not in roots_top:
            continue
        if not any(rel == r or rel.startswith(r + "/") for r in CANONICAL_ROOTS):
            continue
        parts = meta.split(" ", 2)
        if len(parts) == 3 and parts[1] == "blob":
            if rel.startswith(".") or "/." in rel:
                continue
            result[rel] = parts[2]
    return result


def _excluded_local_paths_from_bytes(raw: bytes | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    try:
        loaded: object = yaml.load(raw.decode("utf-8"), Loader=_YAML_LOADER)
    except (UnicodeDecodeError, yaml.YAMLError):
        return frozenset()
    if not isinstance(loaded, dict):
        return frozenset()
    files = loaded.get("files")
    if not isinstance(files, dict):
        return frozenset()
    return frozenset(str(k) for k in files if isinstance(k, str))


def _is_canonical_path(rel: str) -> bool:
    return any(rel == root_name or rel.startswith(root_name + "/") for root_name in CANONICAL_ROOTS)


def _receipt_writes(receipt: dict[str, object]) -> list[dict[str, object]]:
    raw = receipt.get("writes")
    if not isinstance(raw, list):
        return []
    return [{str(k): v for k, v in item.items()} for item in raw if isinstance(item, dict)]


def _compute_tree_fingerprints(
    file_bytes: dict[str, bytes], *, definition: int = FINGERPRINT_DEFINITION_VERSION,
) -> tuple[str, str]:
    """Compute exact (canonical_fingerprint, data_roots_fingerprint) over an in-memory tree.

    Matches ``learning_os.store.fingerprint._fingerprint_roots`` byte for byte,
    including ``PurePosixPath`` component sort order and ``local-attachments.yaml``
    exclusion under definition 2.
    """
    excluded = (
        _excluded_local_paths_from_bytes(file_bytes.get("system/contracts/local-attachments.yaml"))
        if definition >= 2
        else frozenset()
    )
    by_root: dict[str, list[str]] = defaultdict(list)
    for rel in file_bytes:
        if rel in excluded or rel.startswith(".") or "/." in rel:
            continue
        for root_name in CANONICAL_ROOTS:
            if rel == root_name or rel.startswith(root_name + "/"):
                by_root[root_name].append(rel)
                break
    data_set = set(DATA_ROOTS)
    canon = hashlib.sha256()
    data = hashlib.sha256()
    for root_name in CANONICAL_ROOTS:
        in_data = root_name in data_set
        for rel in sorted(by_root[root_name], key=PurePosixPath):
            rel_bytes = rel.encode("utf-8")
            content = file_bytes[rel]
            canon.update(rel_bytes)
            canon.update(b"\0")
            canon.update(content)
            canon.update(b"\0")
            if in_data:
                data.update(rel_bytes)
                data.update(b"\0")
                data.update(content)
                data.update(b"\0")
    return f"sha256:{canon.hexdigest()}", f"sha256:{data.hexdigest()}"


def _receipt_matches_tree(
    receipt: dict[str, object], file_bytes: dict[str, bytes],
) -> tuple[str | None, str | None]:
    """Return (match_kind, digest) if ``file_bytes`` cryptographically matches ``receipt``."""
    snap_after = receipt.get("snapshot_after")
    meta = receipt.get("metadata")
    data_sha = meta.get("data_roots_sha256") if isinstance(meta, dict) else None
    raw_def = meta.get("fingerprint_definition") if isinstance(meta, dict) else None
    definitions = [int(raw_def)] if isinstance(raw_def, int) and raw_def in (1, 2) else [1, 2]
    for defn in definitions:
        c_fp, d_fp = _compute_tree_fingerprints(file_bytes, definition=defn)
        if isinstance(snap_after, str) and snap_after == c_fp:
            return "canonical", snap_after
        if isinstance(data_sha, str) and data_sha == d_fp:
            return "data_roots", data_sha
    return None, None


def _load_receipt_from_disk_or_ref(
    repo_root: Path, receipt_id: str, base_ref: str,
) -> dict[str, object] | None:
    rel = f"{RECEIPT_DIR.as_posix()}/{receipt_id}.yaml"
    raw_text: str | None = None
    if base_ref == "HEAD":
        disk_path = repo_root / rel
        if disk_path.is_file() and not disk_path.is_symlink():
            raw_text = disk_path.read_text(encoding="utf-8")
    if raw_text is None:
        proc = _git(repo_root, "show", f"{base_ref}:{rel}")
        if proc.returncode != 0:
            return None
        raw_text = proc.stdout
    try:
        parsed: object = yaml.load(raw_text, Loader=_YAML_LOADER)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, dict) or parsed.get("type") != "transaction-receipt" or not receipt_shape_ok(parsed):
        return None
    return {str(k): v for k, v in parsed.items()}


def _list_receipt_ids(repo_root: Path, base_ref: str) -> tuple[list[str], list[str]]:
    """Return (sorted transaction receipt ids, sorted non-transaction ledger yaml filenames)."""
    if base_ref == "HEAD" and (repo_root / RECEIPT_DIR).is_dir():
        all_names = sorted(p.name for p in (repo_root / RECEIPT_DIR).glob("*.yaml") if p.is_file() and not p.is_symlink())
    else:
        proc = _git(repo_root, "ls-tree", "--name-only", base_ref, f"{RECEIPT_DIR.as_posix()}/")
        if proc.returncode != 0:
            return [], []
        all_names = sorted(PurePosixPath(line).name for line in proc.stdout.splitlines() if line.endswith(".yaml"))
    tx_ids = [name[:-5] for name in all_names if ID_PATTERN.match(name[:-5])]
    ledgers = [name for name in all_names if not ID_PATTERN.match(name[:-5])]
    return tx_ids, ledgers


def _first_parent_commits(repo_root: Path, base_ref: str) -> list[tuple[str, int, str]]:
    """Return chronological (sha, commit_unix_ts, commit_iso) along first-parent history."""
    proc = _git(repo_root, "log", "--first-parent", "--reverse", "--format=%H\t%ct\t%cI", base_ref)
    if proc.returncode != 0:
        raise AsOfError("not_a_git_repo", f"cannot read Git history for {base_ref!r}: {proc.stderr.strip()}")
    rows: list[tuple[str, int, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            rows.append((parts[0], int(parts[1]), parts[2]))
    return rows


def _commit_parents(repo_root: Path, commit: str) -> list[str]:
    proc = _git(repo_root, "show", "-s", "--format=%P", commit)
    if proc.returncode != 0:
        return []
    return proc.stdout.strip().split()


def _commit_iso(repo_root: Path, commit: str) -> str:
    proc = _git(repo_root, "show", "-s", "--format=%cI", commit)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _parse_cutoff(target: str) -> tuple[str, _dt.datetime, str]:
    """Parse YYYY-MM-DD or ISO timestamp into (kind, tz_aware_dt, iso_str)."""
    if _DATE_RE.match(target):
        day = _dt.date.fromisoformat(target)
        dt = _dt.datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=_LOCAL_TZ)
        return "date", dt, dt.isoformat()
    if _ISO_TS_RE.match(target):
        norm = target.replace(" ", "T")
        if norm.endswith("Z"):
            norm = norm[:-1] + "+00:00"
        dt = _dt.datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_LOCAL_TZ)
        return "timestamp", dt, dt.isoformat()
    raise AsOfError(
        "invalid_target",
        f"invalid --as-of target {target!r}; expected YYYY-MM-DD, ISO timestamp, or transaction-YYYYMMDD-HHMMSS-NNN",
    )


def _receipt_committed_ts(receipt: dict[str, object]) -> int:
    raw = str(receipt.get("committed_at") or "")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = _dt.datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_LOCAL_TZ)
    return int(dt.timestamp())


def _batch_receipts_in_commit(
    repo_root: Path, commit: str, *, base_ref: str,
) -> list[dict[str, object]]:
    """Return sorted committed receipts introduced in ``commit``."""
    parents = _commit_parents(repo_root, commit)
    if parents:
        proc = _git(
            repo_root,
            "diff-tree", "--no-commit-id", "--name-only", "--diff-filter=A", "-r",
            parents[0], commit, "--", RECEIPT_DIR.as_posix(),
        )
    else:
        proc = _git(repo_root, "ls-tree", "-r", "--name-only", commit, "--", RECEIPT_DIR.as_posix())
    if proc.returncode != 0:
        return []
    relpaths = sorted(
        line for line in proc.stdout.splitlines()
        if ID_PATTERN.match(PurePosixPath(line).stem) and line.endswith(".yaml")
    )
    specs = [f"{commit}:{rel}" for rel in relpaths]
    blobs = _cat_blobs_batch(repo_root, specs)
    out: list[dict[str, object]] = []
    for rel in relpaths:
        raw = blobs.get(f"{commit}:{rel}")
        if raw is None:
            continue
        try:
            parsed: object = yaml.load(raw.decode("utf-8"), Loader=_YAML_LOADER)
        except (UnicodeDecodeError, yaml.YAMLError):
            continue
        if isinstance(parsed, dict) and parsed.get("type") == "transaction-receipt" and receipt_shape_ok(parsed) and parsed.get("status") == "committed":
            out.append({str(k): v for k, v in parsed.items()})
    out.sort(key=lambda r: str(r.get("id", "")))
    return out


def _load_blob_index_for_paths(
    repo_root: Path, base_ref: str, paths: list[str],
) -> tuple[dict[str, bytes], dict[str, tuple[str, bytes]]]:
    """Return (oid -> bytes, sha256_hex -> (oid, bytes)) for Git blobs touching ``paths``."""
    if not paths:
        return {}, {}
    oids_set: set[str] = set()
    for path in paths:
        proc = _git(repo_root, "rev-list", "--objects", base_ref, "--", path)
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            if " " in line and line.split(" ", 1)[1]:
                oids_set.add(line.split(" ", 1)[0])
    oids = sorted(oids_set)
    oid_bytes = _cat_blobs_batch(repo_root, oids)
    sha_map: dict[str, tuple[str, bytes]] = {}
    for oid, data in oid_bytes.items():
        sha_map[hashlib.sha256(data).hexdigest()] = (oid, data)
    return oid_bytes, sha_map


def _apply_receipt_step(
    receipt: dict[str, object],
    cur_bytes: dict[str, bytes],
    cur_overrides: dict[str, str | None],
    sha_map: dict[str, tuple[str, bytes]],
    *,
    field: str,
) -> bool:
    """Apply one receipt's canonical writes (forward ``sha256_after`` or backward ``sha256_before``)."""
    ok = True
    for w in _receipt_writes(receipt):
        rel_raw = w.get("path")
        if not isinstance(rel_raw, str) or not _is_canonical_path(rel_raw):
            continue
        digest = w.get(field)
        if digest is None:
            cur_bytes.pop(rel_raw, None)
            cur_overrides[rel_raw] = None
        elif isinstance(digest, str) and digest in sha_map:
            oid, data = sha_map[digest]
            cur_bytes[rel_raw] = data
            cur_overrides[rel_raw] = oid
        else:
            ok = False
    return ok


def _splice_commit_batch(
    batch: list[dict[str, object]],
    after_bytes: dict[str, bytes],
    parent_bytes: dict[str, bytes] | None,
    sha_map: dict[str, tuple[str, bytes]],
) -> tuple[
    dict[str, tuple[str, str, tuple[tuple[str, str | None], ...]]],
    dict[str, tuple[str, str, str, tuple[tuple[str, str | None], ...]]],
]:
    """Compute forward- and backward-spliced verified receipt matches for one commit's batch."""
    fwd_matched: dict[str, tuple[str, str, tuple[tuple[str, str | None], ...]]] = {}
    if parent_bytes is not None:
        cur_b = dict(parent_bytes)
        cur_ov: dict[str, str | None] = {}
        ok_step = True
        for r in batch:
            ok_step = _apply_receipt_step(r, cur_b, cur_ov, sha_map, field="sha256_after") and ok_step
            if ok_step:
                mk, mfp = _receipt_matches_tree(r, cur_b)
                if mk is not None and mfp is not None:
                    fwd_matched[str(r["id"])] = (mk, mfp, tuple(sorted(cur_ov.items())))

    bwd_matched: dict[str, tuple[str, str, str, tuple[tuple[str, str | None], ...]]] = {}
    cur_b = dict(after_bytes)
    cur_ov = {}
    ok_bwd = True
    for idx, r in enumerate(reversed(batch)):
        if ok_bwd:
            mk, mfp = _receipt_matches_tree(r, cur_b)
            if mk is not None and mfp is not None:
                how = "direct_git_commit" if idx == 0 else "blob_spliced_backward"
                bwd_matched[str(r["id"])] = (how, mk, mfp, tuple(sorted(cur_ov.items())))
        if not _apply_receipt_step(r, cur_b, cur_ov, sha_map, field="sha256_before"):
            ok_bwd = False
            break
    return fwd_matched, bwd_matched


def _gap_reason_for_receipt(
    receipt: dict[str, object],
    *,
    has_parent: bool,
    sha_map: dict[str, tuple[str, bytes]],
) -> str:
    if not has_parent:
        return "pre_git_history"
    missing_blob = any(
        isinstance(w.get("path"), str)
        and _is_canonical_path(str(w["path"]))
        and isinstance(w.get("sha256_after"), str)
        and str(w["sha256_after"]) not in sha_map
        for w in _receipt_writes(receipt)
    )
    return "overwritten_before_git_commit" if missing_blob else "untracked_or_unreceipted_divergence"


def _resolve_receipt_in_commit(
    repo_root: Path,
    receipt_id: str,
    commit: str,
    batch: list[dict[str, object]],
    *,
    base_ref: str,
) -> tuple[AsOfResolution | None, str]:
    """Attempt exact cryptographic reconstruction of ``receipt_id`` within ``commit``'s batch."""
    target_receipt = next((r for r in batch if str(r.get("id")) == receipt_id), None)
    if target_receipt is None:
        return None, "not_in_git"

    after_tree = _tree_canonical_blobs(repo_root, commit)
    parents = _commit_parents(repo_root, commit)
    parent_commit = parents[0] if parents else None
    parent_tree = _tree_canonical_blobs(repo_root, parent_commit) if parent_commit else None

    needed_oids = sorted(set(after_tree.values()) | (set(parent_tree.values()) if parent_tree else set()))
    oid_bytes = _cat_blobs_batch(repo_root, needed_oids)
    sha_map = {hashlib.sha256(data).hexdigest(): (oid, data) for oid, data in oid_bytes.items()}
    touched_paths = sorted({
        str(w["path"])
        for r in batch
        for w in _receipt_writes(r)
        if isinstance(w.get("path"), str)
    })
    extra_oid, extra_sha = _load_blob_index_for_paths(repo_root, base_ref, touched_paths)
    oid_bytes.update(extra_oid)
    sha_map.update(extra_sha)

    after_bytes = {p: oid_bytes[o] for p, o in after_tree.items() if o in oid_bytes}
    parent_bytes = (
        {p: oid_bytes[o] for p, o in parent_tree.items() if o in oid_bytes}
        if parent_tree is not None
        else None
    )
    fwd_matched, bwd_matched = _splice_commit_batch(batch, after_bytes, parent_bytes, sha_map)
    when_iso = str(target_receipt.get("committed_at") or _commit_iso(repo_root, commit))

    if receipt_id in bwd_matched and bwd_matched[receipt_id][0] == "direct_git_commit":
        _how, mk, mfp, _ov = bwd_matched[receipt_id]
        return (
            AsOfResolution(
                receipt_id, "receipt", when_iso, "git-commit-receipt-verified",
                commit, receipt_id, mk, mfp, (),
                f"commit {commit[:8]} cryptographically matches {receipt_id} ({mk})",
            ),
            "",
        )
    if receipt_id in fwd_matched and parent_commit is not None:
        mk, mfp, ov = fwd_matched[receipt_id]
        return (
            AsOfResolution(
                receipt_id, "receipt", when_iso, "receipt-spliced-forward",
                parent_commit, receipt_id, mk, mfp, ov,
                f"spliced forward from {parent_commit[:8]} with {len(ov)} verified Git blob(s), matching {receipt_id} ({mk})",
            ),
            "",
        )
    if receipt_id in bwd_matched:
        _how, mk, mfp, ov = bwd_matched[receipt_id]
        return (
            AsOfResolution(
                receipt_id, "receipt", when_iso, "receipt-spliced-backward",
                commit, receipt_id, mk, mfp, ov,
                f"spliced backward from {commit[:8]} with {len(ov)} verified Git blob(s), matching {receipt_id} ({mk})",
            ),
            "",
        )
    return None, _gap_reason_for_receipt(target_receipt, has_parent=parent_commit is not None, sha_map=sha_map)


def resolve_as_of(repo_root: Path, target: str, *, base_ref: str = "HEAD") -> AsOfResolution:
    """Resolve a date, ISO timestamp, or committed receipt ID to a verifiable snapshot.

    Never guesses: raises ``AsOfError`` whenever the target precedes Git history,
    lies in the future, falls in an unverifiable uncommitted-receipt gap, or names
    a receipt whose post-state fingerprint cannot be cryptographically verified.
    """
    repo_root = repo_root.resolve()
    _ensure_git_repo(repo_root)
    cleaned = target.strip()
    if not cleaned:
        raise AsOfError("invalid_target", "--as-of target cannot be empty")

    # 1. Exact receipt lookup
    if ID_PATTERN.match(cleaned):
        receipt = _load_receipt_from_disk_or_ref(repo_root, cleaned, base_ref)
        if receipt is None:
            raise AsOfError("unknown_receipt", f"no committed receipt named {cleaned!r}")
        if receipt.get("status") != "committed":
            raise AsOfError("unverifiable_receipt", f"receipt {cleaned!r} has status {receipt.get('status')!r}, not committed")
        rel = f"{RECEIPT_DIR.as_posix()}/{cleaned}.yaml"
        add_proc = _git(repo_root, "log", "--diff-filter=A", "--format=%H", base_ref, "--", rel)
        commits = [c.strip() for c in add_proc.stdout.splitlines() if c.strip()]
        if not commits:
            raise AsOfError(
                "unverifiable_receipt",
                f"receipt {cleaned} has never been committed to Git under {base_ref}; cannot reconstruct past state",
            )
        # Try the original introducing commit first, then any other commit that added it
        last_reason = "unverifiable_receipt"
        for commit in reversed(commits):
            batch = _batch_receipts_in_commit(repo_root, commit, base_ref=base_ref)
            res, reason = _resolve_receipt_in_commit(repo_root, cleaned, commit, batch, base_ref=base_ref)
            if res is not None:
                return res
            last_reason = reason
        raise AsOfError(
            "unverifiable_receipt",
            f"receipt {cleaned} cannot be rebuilt cryptographically ({last_reason}); refusing to guess",
        )

    # 2. Date or ISO timestamp lookup
    kind, cutoff_dt, cutoff_iso = _parse_cutoff(cleaned)
    cutoff_ts = int(cutoff_dt.timestamp())
    fp_commits = _first_parent_commits(repo_root, base_ref)
    if not fp_commits:
        raise AsOfError("not_a_git_repo", f"no commits reachable from {base_ref!r}")
    earliest_sha, earliest_ts, earliest_iso = fp_commits[0]
    latest_sha, latest_ts, latest_iso = fp_commits[-1]

    if cutoff_ts < earliest_ts:
        raise AsOfError(
            "pre_history",
            f"{cleaned} precedes the earliest Git commit ({earliest_sha[:8]} at {earliest_iso}); cannot reconstruct without guessing",
        )

    # Check future dates strictly beyond latest recorded commit/receipt day
    latest_day = _dt.datetime.fromisoformat(latest_iso).astimezone(_LOCAL_TZ).date()
    if kind == "date" and cutoff_dt.date() > latest_day:
        raise AsOfError(
            "future_date",
            f"{cleaned} is after the latest recorded repository date ({latest_day.isoformat()})",
        )
    if kind == "timestamp" and cutoff_ts > latest_ts and cutoff_dt.date() > latest_day:
        raise AsOfError(
            "future_date",
            f"{cleaned} is after the latest recorded commit ({latest_iso})",
        )

    # Latest first-parent Git commit <= cutoff_ts
    g_sha, _g_ts, g_iso = [row for row in fp_commits if row[1] <= cutoff_ts][-1]

    # Latest committed receipt <= cutoff_ts (fast binary/reverse scan by filename date)
    tx_ids, _ledgers = _list_receipt_ids(repo_root, base_ref)
    latest_receipt: dict[str, object] | None = None
    for rid in reversed(tx_ids):
        # Quick prefix filter: transaction-YYYYMMDD-HHMMSS-NNN
        y, mo, da = int(rid[12:16]), int(rid[16:18]), int(rid[18:20])
        # Allow +-1 day timezone buffer before parsing YAML
        approx_day = _dt.date(y, mo, da)
        if approx_day > cutoff_dt.date() + _dt.timedelta(days=1):
            continue
        parsed = _load_receipt_from_disk_or_ref(repo_root, rid, base_ref)
        if parsed is None or parsed.get("status") != "committed":
            continue
        if _receipt_committed_ts(parsed) <= cutoff_ts:
            latest_receipt = parsed
            break

    if latest_receipt is None:
        return AsOfResolution(
            target=cleaned,
            kind=kind,
            as_of_iso=cutoff_iso,
            method="git-commit",
            base_commit=g_sha,
            receipt_id=None,
            verified_fingerprint=None,
            expected_fingerprint=None,
            patch_blobs=(),
            note=f"Git commit {g_sha[:8]} ({g_iso}); no committed receipt at or before {cleaned}",
        )

    last_rid = str(latest_receipt["id"])
    last_rat = str(latest_receipt.get("committed_at") or "")
    # Check whether g_sha already contains last_rid
    present = _git(repo_root, "cat-file", "-e", f"{g_sha}:{RECEIPT_DIR.as_posix()}/{last_rid}.yaml")
    if present.returncode == 0:
        return AsOfResolution(
            target=cleaned,
            kind=kind,
            as_of_iso=cutoff_iso,
            method="git-commit",
            base_commit=g_sha,
            receipt_id=last_rid,
            verified_fingerprint=None,
            expected_fingerprint=None,
            patch_blobs=(),
            note=f"Git commit {g_sha[:8]} ({g_iso}), containing all committed receipts through {last_rid}",
        )

    # Receipt was committed locally <= cutoff_ts but landed in Git AFTER cutoff_ts.
    # Reconstruct the receipt cryptographically and verify zero unreceipted DATA_ROOTS edits intervened.
    try:
        r_res = resolve_as_of(repo_root, last_rid, base_ref=base_ref)
    except AsOfError as exc:
        raise AsOfError(
            "uncommitted_gap",
            f"on {cleaned}, receipt {last_rid} ({last_rat}) was written after Git commit {g_sha[:8]} ({g_iso}) "
            f"and could not be verified from Git blobs ({exc}); refusing to guess",
        ) from exc

    return AsOfResolution(
        target=cleaned,
        kind=kind,
        as_of_iso=cutoff_iso,
        method=r_res.method,
        base_commit=r_res.base_commit,
        receipt_id=last_rid,
        verified_fingerprint=r_res.verified_fingerprint,
        expected_fingerprint=r_res.expected_fingerprint,
        patch_blobs=r_res.patch_blobs,
        note=(
            f"reconstructed from receipt {last_rid} ({last_rat}) via {r_res.method} on "
            f"{r_res.base_commit[:8]} ({r_res.verified_fingerprint} verified; committed to Git after {cleaned})"
        ),
    )


@contextlib.contextmanager
def materialized_as_of(
    repo_root: Path,
    resolution: AsOfResolution,
    *,
    overlay_current_contracts: bool = True,
) -> Iterator[Path]:
    """Materialize a verified historical snapshot inside an ephemeral temporary directory.

    Extracts ``DATA_ROOTS`` from ``resolution.base_commit`` using ``git archive``,
    applies any spliced verified Git blobs, and (when ``overlay_current_contracts`` is
    True) copies current ``system/schema`` and ``system/contracts`` so today's read
    engine can query older data through the exact same read commands.
    """
    repo_root = repo_root.resolve()

    # Inspect which DATA_ROOTS (plus CONTRACT_ROOTS when not overlaid) exist in base_commit
    ls = _git(repo_root, "ls-tree", "--name-only", resolution.base_commit)
    if ls.returncode != 0:
        raise AsOfError("missing_blobs", f"cannot list tree for {resolution.base_commit}: {ls.stderr.strip()}")
    top_entries = set(ls.stdout.split())
    roots_to_archive = [name for name in DATA_ROOTS if name in top_entries]
    if not overlay_current_contracts and "system" in top_entries:
        roots_to_archive.extend(CONTRACT_ROOTS)
    if not roots_to_archive:
        raise AsOfError("missing_blobs", f"commit {resolution.base_commit[:8]} has no canonical data roots")

    env = _git_env()
    tar_chunks: list[bytes] = []
    for root_name in roots_to_archive:
        archived = subprocess.run(
            ["git", "-C", str(repo_root), "archive", "--format=tar", resolution.base_commit, root_name],
            capture_output=True,
            timeout=120,
            env=env,
        )
        if archived.returncode != 0:
            raise AsOfError(
                "missing_blobs",
                f"failed to extract {resolution.base_commit[:8]} ({root_name}): "
                f"{archived.stderr.decode('utf-8', 'replace').strip()}",
            )
        tar_chunks.append(archived.stdout)

    oid_bytes: dict[str, bytes] = {}
    if resolution.patch_blobs:
        oids = sorted({oid for _rel, oid in resolution.patch_blobs if oid is not None})
        oid_bytes = _cat_blobs_batch(repo_root, oids)

    with tempfile.TemporaryDirectory(prefix="los-as-of-") as tmp:
        dest = Path(tmp).resolve() / "repository"
        dest.mkdir(parents=True, exist_ok=True)
        for chunk in tar_chunks:
            with tarfile.open(fileobj=io.BytesIO(chunk)) as tar:
                tar.extractall(path=dest, filter="data")

        # Apply any spliced receipt blob overrides
        for rel, oid in resolution.patch_blobs:
            target_path = dest / relative_path(rel)
            if oid is None:
                if target_path.exists():
                    target_path.unlink()
            else:
                if oid not in oid_bytes:
                    raise AsOfError("missing_blobs", f"missing Git blob {oid} for {rel}")
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(oid_bytes[oid])

        # Overlay current schema & contracts so today's read engine reads historical data
        if overlay_current_contracts:
            src_schema = repo_root / "system" / "schema"
            if src_schema.is_dir():
                dst_schema = dest / "system" / "schema"
                if dst_schema.exists():
                    shutil.rmtree(dst_schema)
                (dest / "system").mkdir(parents=True, exist_ok=True)
                shutil.copytree(src_schema, dst_schema)
            src_contracts = repo_root / "system" / "contracts"
            if src_contracts.is_dir():
                dst_contracts = dest / "system" / "contracts"
                if dst_contracts.exists():
                    shutil.rmtree(dst_contracts)
                (dest / "system").mkdir(parents=True, exist_ok=True)
                shutil.copytree(src_contracts, dst_contracts)

        yield dest


def audit_receipts_and_days(
    repo_root: Path,
    *,
    since: str = "2026-11-01",
    until: str | None = None,
    base_ref: str = "HEAD",
) -> AsOfAudit:
    """Run the complete cryptographic audit across all receipts and daily snapshots."""
    repo_root = repo_root.resolve()
    _ensure_git_repo(repo_root)

    tx_ids, ledgers = _list_receipt_ids(repo_root, base_ref)
    # Bulk-load all receipts
    receipts: list[dict[str, object]] = []
    for rid in tx_ids:
        r = _load_receipt_from_disk_or_ref(repo_root, rid, base_ref)
        if r is not None and r.get("status") == "committed":
            receipts.append(r)

    # Bulk-load ALL canonical blobs reachable from base_ref ONCE (~0.4 s)
    oid_bytes, sha_map = _load_blob_index_for_paths(repo_root, base_ref, list(CANONICAL_ROOTS))

    # Map each receipt to its original introducing commit
    add_proc = _git(
        repo_root,
        "log", "--diff-filter=A", "--name-only", "--format=COMMIT %H",
        base_ref, "--", RECEIPT_DIR.as_posix(),
    )
    tx_to_commit: dict[str, str] = {}
    cur_commit: str | None = None
    for line in add_proc.stdout.splitlines():
        if line.startswith("COMMIT "):
            cur_commit = line.split(" ", 1)[1].strip()
        elif cur_commit and line.endswith(".yaml"):
            stem = PurePosixPath(line).stem
            if ID_PATTERN.match(stem):
                # Oldest commit introducing this receipt wins (git log prints newest first)
                tx_to_commit[stem] = cur_commit

    by_commit: dict[str, list[dict[str, object]]] = defaultdict(list)
    uncommitted: list[dict[str, object]] = []
    for r in receipts:
        rid = str(r["id"])
        c = tx_to_commit.get(rid)
        if c is None:
            uncommitted.append(r)
        else:
            by_commit[c].append(r)

    # Evaluate every receipt batch once using shared in-memory blob store
    audit_by_id: dict[str, ReceiptAuditRow] = {}
    rebuilt_resolutions: dict[str, AsOfResolution] = {}
    for r in uncommitted:
        rid = str(r["id"])
        audit_by_id[rid] = ReceiptAuditRow(
            receipt_id=rid,
            committed_at=str(r.get("committed_at") or ""),
            rebuilt=False,
            method=None,
            verified_on=None,
            commit=None,
            gap_reason="not_in_git",
        )

    for commit, batch in by_commit.items():
        batch.sort(key=lambda row: str(row.get("id", "")))
        after_tree = _tree_canonical_blobs(repo_root, commit)
        after_bytes = {p: oid_bytes[o] for p, o in after_tree.items() if o in oid_bytes}
        parents = _commit_parents(repo_root, commit)
        parent_commit = parents[0] if parents else None
        parent_tree = _tree_canonical_blobs(repo_root, parent_commit) if parent_commit else None
        parent_bytes = (
            {p: oid_bytes[o] for p, o in parent_tree.items() if o in oid_bytes}
            if parent_tree is not None
            else None
        )
        fwd_matched, bwd_matched = _splice_commit_batch(batch, after_bytes, parent_bytes, sha_map)

        for r in batch:
            rid = str(r["id"])
            cat = str(r.get("committed_at") or "")
            if rid in bwd_matched and bwd_matched[rid][0] == "direct_git_commit":
                how, mk, mfp, ov = bwd_matched[rid]
                audit_by_id[rid] = ReceiptAuditRow(rid, cat, True, how, mk, commit, None)
                rebuilt_resolutions[rid] = AsOfResolution(
                    rid, "receipt", cat, "git-commit-receipt-verified", commit, rid, mk, mfp, ov, ""
                )
            elif rid in fwd_matched and parent_commit is not None:
                mk, mfp, ov = fwd_matched[rid]
                audit_by_id[rid] = ReceiptAuditRow(rid, cat, True, "blob_spliced_forward", mk, parent_commit, None)
                rebuilt_resolutions[rid] = AsOfResolution(
                    rid, "receipt", cat, "receipt-spliced-forward", parent_commit, rid, mk, mfp, ov, ""
                )
            elif rid in bwd_matched:
                how, mk, mfp, ov = bwd_matched[rid]
                audit_by_id[rid] = ReceiptAuditRow(rid, cat, True, how, mk, commit, None)
                rebuilt_resolutions[rid] = AsOfResolution(
                    rid, "receipt", cat, "receipt-spliced-backward", commit, rid, mk, mfp, ov, ""
                )
            else:
                reason = _gap_reason_for_receipt(r, has_parent=parent_commit is not None, sha_map=sha_map)
                audit_by_id[rid] = ReceiptAuditRow(rid, cat, False, None, None, commit, reason)

    ordered_receipt_rows = tuple(audit_by_id[str(r["id"])] for r in receipts)
    gap_counts: dict[str, int] = defaultdict(int)
    rebuilt_direct = 0
    rebuilt_spliced = 0
    for row in ordered_receipt_rows:
        if row.rebuilt:
            if row.method == "direct_git_commit":
                rebuilt_direct += 1
            else:
                rebuilt_spliced += 1
        elif row.gap_reason:
            gap_counts[row.gap_reason] += 1

    # Audit every calendar day from `since` through `until` (default: latest commit date)
    fp_commits = _first_parent_commits(repo_root, base_ref)
    latest_day = _dt.datetime.fromisoformat(fp_commits[-1][2]).astimezone(_LOCAL_TZ).date()
    start_day = _dt.date.fromisoformat(since)
    end_day = _dt.date.fromisoformat(until) if until is not None else latest_day

    # Precompute receipt timestamps once
    receipt_ts_pairs = [(_receipt_committed_ts(r), str(r["id"])) for r in receipts]
    # Also compute which commit first landed each receipt on first-parent history for O(1) day checks
    fp_add_proc = _git(
        repo_root,
        "log", "--first-parent", "--diff-filter=A", "--name-only", "--format=COMMIT %H %ct",
        base_ref, "--", RECEIPT_DIR.as_posix(),
    )
    tx_fp_commit_ts: dict[str, int] = {}
    cur_fp_ts: int | None = None
    for line in fp_add_proc.stdout.splitlines():
        if line.startswith("COMMIT "):
            parts = line.split(" ", 2)
            cur_fp_ts = int(parts[2])
        elif cur_fp_ts is not None and line.endswith(".yaml"):
            stem = PurePosixPath(line).stem
            if ID_PATTERN.match(stem):
                tx_fp_commit_ts[stem] = cur_fp_ts

    day_rows: list[DayAuditRow] = []
    naive_git_days = 0
    rebuilt_days = 0
    cur_day = start_day
    while cur_day <= end_day:
        eod = _dt.datetime(cur_day.year, cur_day.month, cur_day.day, 23, 59, 59, tzinfo=_LOCAL_TZ)
        eod_ts = int(eod.timestamp())
        eligible_commits = [c for c in fp_commits if c[1] <= eod_ts]
        if not eligible_commits:
            day_rows.append(DayAuditRow(cur_day.isoformat(), False, None, None, None, "pre_git_history"))
            cur_day += _dt.timedelta(days=1)
            continue
        g_sha, g_ts, _g_iso = eligible_commits[-1]
        eligible_r = [rid for ts, rid in receipt_ts_pairs if ts <= eod_ts]
        last_rid = eligible_r[-1] if eligible_r else None
        if last_rid is None or tx_fp_commit_ts.get(last_rid, 10**18) <= g_ts:
            naive_git_days += 1
            rebuilt_days += 1
            day_rows.append(DayAuditRow(cur_day.isoformat(), True, "git_commit", g_sha, last_rid, None))
        elif last_rid in rebuilt_resolutions:
            res = rebuilt_resolutions[last_rid]
            rebuilt_days += 1
            day_rows.append(DayAuditRow(cur_day.isoformat(), True, "receipt_spliced", res.base_commit, last_rid, None))
        else:
            r_row = audit_by_id.get(last_rid)
            reason = f"uncommitted_receipt:{r_row.gap_reason if r_row else 'unknown'}"
            day_rows.append(DayAuditRow(cur_day.isoformat(), False, None, g_sha, last_rid, reason))
        cur_day += _dt.timedelta(days=1)

    return AsOfAudit(
        base_ref=base_ref,
        total_transaction_dir_yaml=len(tx_ids) + len(ledgers),
        ledger_yaml_files=tuple(ledgers),
        committed_receipts=len(receipts),
        rebuilt_receipts=rebuilt_direct + rebuilt_spliced,
        rebuilt_direct_git=rebuilt_direct,
        rebuilt_blob_spliced=rebuilt_spliced,
        receipt_gap_counts=dict(sorted(gap_counts.items())),
        receipt_rows=ordered_receipt_rows,
        days_since=start_day.isoformat(),
        days_until=end_day.isoformat(),
        total_days=len(day_rows),
        rebuilt_days=rebuilt_days,
        naive_git_only_days=naive_git_days,
        day_rows=tuple(day_rows),
    )
