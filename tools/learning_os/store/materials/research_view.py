"""Turn-scoped read-only projection of delegated private research observations.

The controller materializes a snapshot of the delegated portion of the private
R1 research store (``../reading-memory/research``) into a turn-private leaf
directory before invoking a confined provider runtime. Confined handlers inspect
only that materialized leaf via ``LOS_RESEARCH_VIEW`` and never touch the
live private authority root.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import shutil
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import cast

from learning_os.store import observations
from learning_os.store.contracts.write_scopes import guard_tool_output_path, path_segment
from learning_os.store.materials.research_store import (
    DIGEST_RE,
    OBSERVATION_SCHEMA,
    RESEARCH_SUBDIR,
    ResearchCorruptRecordError,
    ResearchStore,
    ResearchStoreError,
    read_research_delegation,
    verify_record_integrity,
)
from learning_os.store.private_journal import (
    PrivateJournalError,
    canonical_json_bytes,
    parse_strict_json_object,
)

RESEARCH_VIEW_ENV = "LOS_RESEARCH_VIEW"
VIEW_CONTRACT = "research-view-v1"
VIEW_MAX_OBSERVATIONS = 2000
VIEW_MAX_BYTES = 8 * 1024 * 1024
VIEW_MANIFEST_MAX_BYTES = 1024 * 1024
VIEW_SUBTREES = ("anchors", "observations", "lifecycle", "occurrences")
STORE_STATES = (
    "absent",
    "empty",
    "available",
    "delegation-inactive",
    "recovery-required",
    "unavailable",
    "corrupt",
)
_TURN_LEAF_RE = re.compile(r"^turn-[A-Za-z0-9_-]{8,64}$")
_MANIFEST_KEYS = frozenset({
    "schema_version",
    "contract",
    "state",
    "reason",
    "snapshot_at",
    "allowed_workspaces",
    "delegation_sha256",
    "observations",
    "unreadable_source_records",
    "files",
})


class ViewBoundExceeded(RuntimeError):
    """The scoped snapshot is larger than the view's observation or byte bound."""


@dataclass(frozen=True)
class ResearchView:
    """Verified manifest and handle for a turn-scoped private research view."""

    leaf: Path
    state: str
    reason: str | None
    allowed_workspaces: tuple[str, ...]
    delegation_sha256: str | None
    observations: int
    unreadable_source_records: int
    snapshot_at: str | None
    files: Mapping[str, str]

    @property
    def store_root(self) -> Path:
        """Parent root passed to ``ResearchStore(core_root, root=..., is_private_authority_root=True)``."""
        return self.leaf

    def open_store(self, core_root: Path) -> ResearchStore:
        """Open a confined ``ResearchStore`` bound strictly to this view's ``research/`` tree."""
        return ResearchStore(core_root, root=self.leaf, is_private_authority_root=True)


def _require_private_dir(path: Path) -> None:
    st = os.lstat(path)
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISDIR(st.st_mode)
        or st.st_uid != os.getuid()
        or stat.S_IMODE(st.st_mode) != 0o700
    ):
        raise RuntimeError(f"view directory must be an owner-only 0700 directory: {path}")


def _ensure_private_dir(path: Path) -> None:
    if path.exists() or path.is_symlink():
        _require_private_dir(path)
        return
    os.mkdir(path, 0o700)
    _require_private_dir(path)


def _write_new_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_private_regular_bytes(path: Path, *, max_bytes: int) -> tuple[bytes, int]:
    """Read a regular non-symlink owner-owned file without following symlinks."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"view entry must be a regular non-symlink file: {path}")
    if st.st_uid != os.getuid() or st.st_nlink > 1 or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        raise RuntimeError(f"view entry has unsafe ownership or permissions: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_dev != st.st_dev or fst.st_ino != st.st_ino:
            raise RuntimeError(f"view entry changed during open: {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError(f"view entry exceeds bound ({max_bytes} bytes): {path}")
            chunks.append(chunk)
        return b"".join(chunks), stat.S_IMODE(fst.st_mode)
    finally:
        os.close(fd)


def _iso_utc(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _materialize_failure_view(
    leaf: Path,
    state: str,
    reason: str | None,
    *,
    allowed_workspaces: tuple[str, ...] = (),
    delegation_sha256: str | None = None,
    snapshot_at: str | None = None,
) -> ResearchView:
    return ResearchView(
        leaf=leaf,
        state=state,
        reason=reason,
        allowed_workspaces=allowed_workspaces,
        delegation_sha256=delegation_sha256,
        observations=0,
        unreadable_source_records=0,
        snapshot_at=snapshot_at,
        files={},
    )


def _valid_view_relpath(rel: str) -> bool:
    if not rel or "\\" in rel or rel.startswith("/"):
        return False
    posix = PurePosixPath(rel)
    if ".." in posix.parts or "." in posix.parts:
        return False
    return len(posix.parts) == 2 and posix.parts[0] in VIEW_SUBTREES and bool(posix.parts[1])


def materialize_view(
    core_root: Path,
    leaf: Path,
    *,
    channel: str = "operator",
    scope_workspace: str | None = None,
    scope_conflict: str | None = None,
    now: dt.datetime | None = None,
) -> ResearchView:
    """Materialize an immutable turn-scoped view under ``leaf``.

    Reads from the live R1 store under a single shared lock with ``recover=False``
    and writes a self-verifying snapshot plus ``VIEW.json`` under ``leaf``. Any
    materialization error produces an explicit ``unavailable`` (or ``corrupt`` /
    ``delegation-inactive``) manifest rather than collapsing to ``empty`` or ``absent``.
    """
    current_now = now if now is not None else observations.now()
    snapshot_iso = _iso_utc(current_now)
    safe_leaf = guard_tool_output_path(leaf, allow_existing_dir=True)
    _ensure_private_dir(safe_leaf)
    if (safe_leaf / "VIEW.json").exists() or (safe_leaf / "VIEW.json").is_symlink():
        raise RuntimeError(f"research view leaf already contains VIEW.json: {safe_leaf}")

    manifest: dict[str, object] = {
        "schema_version": 1,
        "contract": VIEW_CONTRACT,
        "state": "unavailable",
        "reason": None,
        "snapshot_at": snapshot_iso,
        "allowed_workspaces": [],
        "delegation_sha256": None,
        "observations": 0,
        "unreadable_source_records": 0,
        "files": {},
    }
    files: dict[str, bytes] = {}
    state = "unavailable"
    reason: str | None = None

    try:
        delegation, dsha, err_kind, err_msg = read_research_delegation(
            core_root,
            channel=channel,
            now=current_now,
        )
        if err_kind is not None or delegation is None:
            state = "delegation-inactive" if err_kind == "inactive" else "unavailable"
            reason = err_msg or "research delegation unavailable"
        else:
            delegated = sorted(set(cast("list[str]", delegation["allowed_workspaces"])))
            manifest["delegation_sha256"] = dsha
            allowed: list[str]
            if scope_conflict is not None:
                allowed = []
                state = "delegation-inactive"
                reason = scope_conflict
            elif scope_workspace is not None:
                if scope_workspace not in delegated:
                    allowed = []
                    state = "delegation-inactive"
                    reason = (
                        f"workspace {scope_workspace!r} is outside active research delegation"
                    )
                else:
                    allowed = [scope_workspace]
            elif not delegated:
                allowed = []
                state = "delegation-inactive"
                reason = "research delegation permits no workspaces"
            elif len(delegated) == 1:
                allowed = delegated
            else:
                allowed = []
                state = "delegation-inactive"
                reason = (
                    "Multiple research workspaces are delegated; name one workspace in your message "
                    "or open a file under work/active/<workspace-id>/."
                )

            if allowed:
                manifest["allowed_workspaces"] = allowed
                allowed_set = set(allowed)
                store = ResearchStore(core_root)
                with store.locked(create=False, shared=True, recover=False) as present:
                    if not present:
                        state = "absent"
                    elif store.has_pending_journal():
                        state = "recovery-required"
                        reason = "pending uncommitted research journal requires recovery"
                    else:
                        obs_dir = store.root / "observations"
                        if obs_dir.is_symlink():
                            raise ResearchStoreError("observations dir cannot be a symlink")
                        keep: list[tuple[dict[str, object], bytes]] = []
                        unreadable = 0
                        if obs_dir.is_dir():
                            for path in sorted(obs_dir.iterdir()):
                                if path.name.startswith("."):
                                    continue
                                if path.is_symlink() or not path.is_file() or not path.name.endswith(".json"):
                                    unreadable += 1
                                    continue
                                try:
                                    obs_raw = store._journal.read_file_bytes(path)
                                    raw_obj = parse_strict_json_object(obs_raw, source_label=path.name)
                                except (PrivateJournalError, OSError):
                                    unreadable += 1
                                    continue
                                raw_ws = raw_obj.get("workspace_id")
                                if isinstance(raw_ws, str) and raw_ws not in allowed_set:
                                    continue
                                try:
                                    store._validate_schema(OBSERVATION_SCHEMA, raw_obj)
                                    verify_record_integrity(raw_obj, kind="observation")
                                    if (
                                        raw_obj.get("observation_id") != path.stem
                                        or path.name != f"{raw_obj['observation_id']}.json"
                                    ):
                                        raise ResearchCorruptRecordError("observation filename mismatch")
                                except ResearchStoreError:
                                    unreadable += 1
                                    continue
                                keep.append((raw_obj, obs_raw))
                        elif obs_dir.exists():
                            raise ResearchStoreError("observations path is not a directory")

                        if len(keep) > VIEW_MAX_OBSERVATIONS:
                            raise ViewBoundExceeded(
                                f"view-bound-exceeded: {len(keep)} observations > {VIEW_MAX_OBSERVATIONS}"
                            )
                        keep_ids: set[str] = set()
                        verified_anchors: set[str] = set()
                        for obs, obs_raw in keep:
                            oid = str(obs["observation_id"])
                            keep_ids.add(oid)
                            files[f"observations/{oid}.json"] = obs_raw

                            for aid in cast("list[str]", obs["anchor_ids"]):
                                a_rel = f"anchors/{aid}.json"
                                if aid not in verified_anchors:
                                    a_raw = store._journal.read_file_bytes(store.root / a_rel)
                                    a_obj = parse_strict_json_object(a_raw, source_label=a_rel)
                                    verify_record_integrity(a_obj, kind="anchor")
                                    store.read_anchor(aid)
                                    files[a_rel] = a_raw
                                    verified_anchors.add(aid)

                            life_rel = f"lifecycle/{oid}.jsonl"
                            life_path = store.root / life_rel
                            if life_path.exists() or life_path.is_symlink():
                                life_raw = store._journal.read_file_bytes(life_path)
                                store.read_lifecycle(oid)
                                files[life_rel] = life_raw

                        occ_dir = store.root / "occurrences"
                        if occ_dir.is_symlink():
                            raise RuntimeError("research occurrences directory must not be a symlink")
                        if occ_dir.exists():
                            if not occ_dir.is_dir():
                                raise RuntimeError("research occurrences path is not a directory")
                            for month in sorted(occ_dir.iterdir()):
                                if month.name.startswith("."):
                                    continue
                                if month.is_symlink():
                                    raise RuntimeError(
                                        f"research occurrences file must not be a symlink: {month.name}"
                                    )
                                if not month.name.endswith(".jsonl"):
                                    continue
                                occ_raw = store._journal.read_file_bytes(month)
                                kept_lines: list[bytes] = []
                                for raw_line in occ_raw.splitlines(keepends=True):
                                    if not raw_line.strip():
                                        continue
                                    row = parse_strict_json_object(
                                        raw_line.strip(),
                                        source_label=month.name,
                                    )
                                    if (
                                        row.get("observation_id") in keep_ids
                                        and row.get("workspace_id") in allowed_set
                                    ):
                                        kept_lines.append(
                                            raw_line if raw_line.endswith(b"\n") else raw_line + b"\n"
                                        )
                                if kept_lines:
                                    files[f"occurrences/{month.name}"] = b"".join(kept_lines)

                        total_bytes = sum(len(b) for b in files.values())
                        if total_bytes > VIEW_MAX_BYTES:
                            raise ViewBoundExceeded(
                                f"view-bound-exceeded: {total_bytes} bytes > {VIEW_MAX_BYTES}"
                            )
                        manifest["observations"] = len(keep)
                        manifest["unreadable_source_records"] = unreadable
                        if keep:
                            state = "available"
                        elif unreadable > 0:
                            state = "corrupt"
                            reason = f"{unreadable} corrupt or unreadable source record(s)"
                        else:
                            state = "empty"

        if state in {"available", "empty"}:
            rdir = safe_leaf / RESEARCH_SUBDIR
            _ensure_private_dir(rdir)
            for sub in VIEW_SUBTREES:
                _ensure_private_dir(rdir / path_segment(sub))
            for rel, data in sorted(files.items()):
                sub, fname = rel.split("/", 1)
                _write_new_private(rdir / path_segment(sub) / path_segment(fname), data)
            _write_new_private(rdir / ".lock", b"")
            digests: dict[str, str] = {}
            for rel, data in sorted(files.items()):
                sub, fname = rel.split("/", 1)
                on_disk, _ = _read_private_regular_bytes(
                    rdir / path_segment(sub) / path_segment(fname),
                    max_bytes=VIEW_MAX_BYTES,
                )
                expected_digest = hashlib.sha256(data).hexdigest()
                if hashlib.sha256(on_disk).hexdigest() != expected_digest:
                    raise RuntimeError(f"view read-back mismatch: {rel}")
                digests[rel] = expected_digest
            manifest["files"] = digests

        manifest["state"] = state
        manifest["reason"] = reason
    except Exception as exc:  # noqa: BLE001 - failed projection is unavailable, never empty
        state = "unavailable"
        if isinstance(exc, ViewBoundExceeded):
            reason = "view-bound-exceeded: materialized research view exceeds snapshot bounds"
        elif isinstance(exc, PermissionError):
            reason = "research view unavailable: source store permission denied"
        elif isinstance(exc, (PrivateJournalError, ResearchStoreError)):
            reason = "research view unavailable: source record unreadable"
        else:
            reason = "research view unavailable: source store could not be projected"
        manifest.update(
            state=state,
            reason=reason,
            observations=0,
            unreadable_source_records=0,
            files={},
        )
        rdir = safe_leaf / RESEARCH_SUBDIR
        if rdir.is_symlink():
            rdir.unlink()
        elif rdir.exists():
            shutil.rmtree(rdir)

    manifest_bytes = canonical_json_bytes(manifest)
    manifest_path = safe_leaf / "VIEW.json"
    _write_new_private(manifest_path, manifest_bytes)
    read_back, _ = _read_private_regular_bytes(
        manifest_path, max_bytes=max(VIEW_MAX_BYTES, VIEW_MANIFEST_MAX_BYTES),
    )
    if hashlib.sha256(read_back).digest() != hashlib.sha256(manifest_bytes).digest():
        raise RuntimeError("VIEW.json read-back verification failed")

    return ResearchView(
        leaf=safe_leaf,
        state=str(manifest["state"]),
        reason=cast("str | None", manifest["reason"]),
        allowed_workspaces=tuple(cast("list[str]", manifest["allowed_workspaces"])),
        delegation_sha256=cast("str | None", manifest["delegation_sha256"]),
        observations=cast(int, manifest["observations"]),
        unreadable_source_records=cast(int, manifest["unreadable_source_records"]),
        snapshot_at=cast("str | None", manifest["snapshot_at"]),
        files=dict(cast("Mapping[str, str]", manifest["files"])),
    )


def _check_view_tree(rdir: Path, files: Mapping[str, str]) -> str | None:
    """Verify integrity and completeness of ``leaf/research/``. Return failure detail or None."""
    try:
        _require_private_dir(rdir)
    except (OSError, RuntimeError) as exc:
        return str(exc)

    seen_files: set[str] = set()
    allowed_entries = set(VIEW_SUBTREES) | {".lock"}
    try:
        entries = list(rdir.iterdir())
    except OSError as exc:
        return f"cannot list {rdir}: {exc}"
    for entry in entries:
        if entry.name not in allowed_entries:
            return f"unexpected entry inside research view: {entry.name}"
        if entry.name == ".lock":
            try:
                _read_private_regular_bytes(entry, max_bytes=4096)
            except (OSError, RuntimeError) as exc:
                return str(exc)
            continue
        subdir = entry
        try:
            _require_private_dir(subdir)
            sub_entries = list(subdir.iterdir())
        except (OSError, RuntimeError) as exc:
            return str(exc)
        for child in sub_entries:
            rel = f"{entry.name}/{child.name}"
            if rel not in files:
                return f"unlisted file inside research view: {rel}"
            seen_files.add(rel)

    if seen_files != set(files):
        missing = sorted(set(files) - seen_files)
        return f"missing research view file(s): {', '.join(missing[:5])}"

    total_bytes = 0
    for rel, digest in sorted(files.items()):
        if not _valid_view_relpath(rel) or DIGEST_RE.fullmatch(digest) is None:
            return f"invalid view file manifest entry: {rel}"
        try:
            raw, _ = _read_private_regular_bytes(rdir / rel, max_bytes=VIEW_MAX_BYTES)
        except (OSError, RuntimeError) as exc:
            return str(exc)
        total_bytes += len(raw)
        if total_bytes > VIEW_MAX_BYTES:
            return f"research view exceeds {VIEW_MAX_BYTES} bytes"
        if hashlib.sha256(raw).hexdigest() != digest:
            return f"view digest mismatch: {rel}"
    return None


def open_view(
    core_root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> ResearchView | None:
    """Open and verify the turn-scoped research view named by ``LOS_RESEARCH_VIEW``.

    Returns ``None`` only when ``LOS_RESEARCH_VIEW`` is unset or empty.
    Never calls ``lstat`` or ``resolve`` on parent directories of ``leaf`` because
    the confined sandbox permits read access only to the leaf directory itself.
    """
    _ = core_root
    source_env = os.environ if env is None else env
    raw = source_env.get(RESEARCH_VIEW_ENV, "").strip()
    if not raw:
        return None

    leaf = Path(raw)
    if (
        not leaf.is_absolute()
        or ".." in leaf.parts
        or _TURN_LEAF_RE.fullmatch(leaf.name) is None
        or leaf.parent.name in ("", ".", "..")
        or leaf.parent.parent.name != "research-view"
    ):
        return _materialize_failure_view(
            leaf,
            "unavailable",
            f"invalid {RESEARCH_VIEW_ENV} path layout",
        )

    try:
        st = os.lstat(leaf)
    except OSError as exc:
        return _materialize_failure_view(
            leaf,
            "unavailable",
            f"research view unavailable: {type(exc).__name__}",
        )
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISDIR(st.st_mode)
        or st.st_uid != os.getuid()
        or stat.S_IMODE(st.st_mode) != 0o700
    ):
        return _materialize_failure_view(
            leaf,
            "corrupt",
            "research view leaf failed private directory check",
        )

    manifest_path = leaf / "VIEW.json"
    try:
        manifest_raw, mode = _read_private_regular_bytes(
            manifest_path, max_bytes=max(VIEW_MAX_BYTES, VIEW_MANIFEST_MAX_BYTES),
        )
    except FileNotFoundError:
        return _materialize_failure_view(leaf, "unavailable", "research view manifest missing")
    except PermissionError as exc:
        return _materialize_failure_view(
            leaf,
            "unavailable",
            f"research view manifest unreadable: {type(exc).__name__}",
        )
    except (OSError, RuntimeError) as exc:
        return _materialize_failure_view(
            leaf,
            "corrupt",
            f"research view manifest invalid: {type(exc).__name__}",
        )
    if mode != 0o600:
        return _materialize_failure_view(
            leaf,
            "corrupt",
            f"VIEW.json permissions must be 0600, got {oct(mode)}",
        )

    try:
        manifest = parse_strict_json_object(manifest_raw, source_label="VIEW.json")
    except PrivateJournalError as exc:
        return _materialize_failure_view(leaf, "corrupt", f"VIEW.json malformed: {exc}")

    if set(manifest) != _MANIFEST_KEYS:
        return _materialize_failure_view(leaf, "corrupt", "VIEW.json missing required fields")
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1:
        return _materialize_failure_view(leaf, "unavailable", "unsupported VIEW.json schema_version")
    if manifest.get("contract") != VIEW_CONTRACT:
        return _materialize_failure_view(leaf, "unavailable", "unsupported VIEW.json contract")

    state = manifest.get("state")
    reason = manifest.get("reason")
    snapshot_at = manifest.get("snapshot_at")
    dsha = manifest.get("delegation_sha256")
    allowed = manifest.get("allowed_workspaces")
    obs_count = manifest.get("observations")
    unreadable = manifest.get("unreadable_source_records")
    files_obj = manifest.get("files")

    if (
        not isinstance(state, str)
        or state not in STORE_STATES
        or (reason is not None and not isinstance(reason, str))
        or (snapshot_at is not None and not isinstance(snapshot_at, str))
        or (dsha is not None and (not isinstance(dsha, str) or DIGEST_RE.fullmatch(dsha) is None))
        or not isinstance(allowed, list)
        or not all(isinstance(w, str) and w for w in allowed)
        or type(obs_count) is not int
        or obs_count < 0
        or type(unreadable) is not int
        or unreadable < 0
        or not isinstance(files_obj, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in files_obj.items())
    ):
        return _materialize_failure_view(leaf, "corrupt", "VIEW.json carries invalid metadata")

    files = {str(k): str(v) for k, v in files_obj.items()}
    allowed_tuple = tuple(str(w) for w in allowed)

    if state in {"available", "empty"}:
        if state == "empty" and files:
            return _materialize_failure_view(
                leaf,
                "corrupt",
                "VIEW.json claims empty state with non-empty file manifest",
                allowed_workspaces=allowed_tuple,
                delegation_sha256=dsha,
                snapshot_at=snapshot_at,
            )
        err = _check_view_tree(leaf / RESEARCH_SUBDIR, files)
        if err is not None:
            return _materialize_failure_view(
                leaf,
                "corrupt",
                f"research view integrity failure: {err}",
                allowed_workspaces=allowed_tuple,
                delegation_sha256=dsha,
                snapshot_at=snapshot_at,
            )
    elif (leaf / RESEARCH_SUBDIR).exists() or (leaf / RESEARCH_SUBDIR).is_symlink():
        return _materialize_failure_view(
            leaf,
            "corrupt",
            f"non-materialized view state {state!r} unexpectedly contains research/",
            allowed_workspaces=allowed_tuple,
            delegation_sha256=dsha,
            snapshot_at=snapshot_at,
        )

    return ResearchView(
        leaf=leaf,
        state=state,
        reason=reason,
        allowed_workspaces=allowed_tuple,
        delegation_sha256=dsha,
        observations=obs_count,
        unreadable_source_records=unreadable,
        snapshot_at=snapshot_at,
        files=files,
    )
