"""Turn-scoped research view lifecycle and scope resolution for Obsidian chat."""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
from pathlib import Path
from typing import cast

from learning_os.adapters.obsidian_chat_core import (
    ChatRefusal,
    Scope,
    private_directory,
    utc_now,
    write_private,
)
from learning_os.store import observations
from learning_os.store.contracts.write_scopes import guard_tool_output_path, path_segment
from learning_os.store.diary import DiaryError
from learning_os.store.materials.research_store import read_research_delegation
from learning_os.store.materials.research_view import ResearchView, materialize_view
from learning_os.store.personal import TURN_PART, part_for_turn

WORKSPACE_PATH_RE = re.compile(r"^work/active/(workspace-[a-z0-9-]+)(?:/|$)")
WORKSPACE_MSG_RE = re.compile(r"\b(workspace-[a-z0-9]+(?:-[a-z0-9]+)*)\b")
WORKSPACE_CONFLICT_PREFIX = "Multiple research workspaces named:"


def _require_private_step(path: Path) -> None:
    st = os.lstat(path)
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISDIR(st.st_mode)
        or st.st_uid != os.getuid()
        or stat.S_IMODE(st.st_mode) != 0o700
    ):
        raise ChatRefusal(f"Research view directory must be an owner-only 0700 directory: {path}")


def _ensure_private_step(path: Path) -> None:
    if path.exists() or path.is_symlink():
        _require_private_step(path)
        return
    os.mkdir(path, 0o700)
    _require_private_step(path)


def create_research_view_leaf(state_dir: Path, chat_key: str) -> tuple[Path, int]:
    """Create a locked turn-private directory under ``state_dir/research-view/<chat_key>/``.

    Holds an exclusive non-blocking ``flock`` on a sibling ``turn-<hex>.owner`` file
    so stale-view sweeps never delete a live turn's directory.
    """
    guarded_state = guard_tool_output_path(state_dir, allow_existing_dir=True)
    base = private_directory(guarded_state)
    _require_private_step(base)
    view_root = base / "research-view"
    _ensure_private_step(view_root)
    chat_root = view_root / path_segment(chat_key)
    _ensure_private_step(chat_root)

    for _ in range(8):
        name = f"turn-{secrets.token_hex(16)}"
        owner_path = chat_root / f"{name}.owner"
        leaf = chat_root / name
        if leaf.exists() or leaf.is_symlink() or owner_path.exists() or owner_path.is_symlink():
            continue
        owner_fd = os.open(owner_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(owner_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            payload = json.dumps({"pid": os.getpid(), "started_at": utc_now()}, sort_keys=True).encode("utf-8")
            os.write(owner_fd, payload)
            os.mkdir(leaf, 0o700)
            _require_private_step(leaf)
            return leaf, owner_fd
        except BaseException:
            with contextlib.suppress(OSError):
                if leaf.is_symlink():
                    leaf.unlink()
                elif leaf.exists():
                    shutil.rmtree(leaf)
            with contextlib.suppress(OSError):
                owner_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                os.close(owner_fd)
            raise
    raise ChatRefusal("Could not allocate a unique research view directory for this turn.")


def cleanup_research_view_leaf(leaf: Path, owner_fd: int | None) -> None:
    """Best-effort cleanup of a turn research-view directory and its owner lock file."""
    safe_chat_root = guard_tool_output_path(leaf.parent, allow_existing_dir=True)
    leaf_name = path_segment(leaf.name)
    safe_leaf = safe_chat_root / leaf_name
    owner_path = safe_chat_root / f"{leaf_name}.owner"
    if safe_leaf.is_symlink():
        with contextlib.suppress(OSError):
            safe_leaf.unlink()
    elif safe_leaf.exists():
        with contextlib.suppress(OSError):
            shutil.rmtree(safe_leaf)
    if owner_fd is not None:
        with contextlib.suppress(OSError):
            owner_path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            fcntl.flock(owner_fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(owner_fd)
    else:
        with contextlib.suppress(OSError):
            owner_path.unlink(missing_ok=True)


def _flock_try_exclusive(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return False
        raise


def sweep_stale_research_views(state_dir: Path) -> int:
    """Remove leftover ``turn-*`` views whose owner lock is not held by a live process."""
    guarded_state = guard_tool_output_path(state_dir, allow_existing_dir=True)
    view_root = guarded_state / "research-view"
    try:
        root_st = os.lstat(view_root)
    except FileNotFoundError:
        return 0
    except OSError:
        return 0
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return 0

    removed = 0
    for chat_dir in sorted(view_root.iterdir()):
        try:
            chat_st = os.lstat(chat_dir)
        except OSError:
            continue
        if stat.S_ISLNK(chat_st.st_mode) or not stat.S_ISDIR(chat_st.st_mode):
            continue
        safe_chat_dir = view_root / path_segment(chat_dir.name)
        for entry in sorted(safe_chat_dir.iterdir()):
            name = path_segment(entry.name)
            if not name.startswith("turn-"):
                continue
            safe_entry = safe_chat_dir / name
            if name.endswith(".owner"):
                stem = name[: -len(".owner")]
                safe_stem = safe_chat_dir / path_segment(stem)
                if not safe_stem.exists() and not safe_stem.is_symlink():
                    try:
                        fd = os.open(safe_entry, os.O_RDONLY | os.O_NOFOLLOW)
                    except OSError:
                        continue
                    try:
                        if _flock_try_exclusive(fd):
                            with contextlib.suppress(OSError):
                                safe_entry.unlink(missing_ok=True)
                    finally:
                        with contextlib.suppress(OSError):
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        with contextlib.suppress(OSError):
                            os.close(fd)
                continue

            owner_path = safe_chat_dir / f"{name}.owner"
            owner_fd: int | None = None
            try:
                owner_fd = os.open(owner_path, os.O_RDONLY | os.O_NOFOLLOW)
            except FileNotFoundError:
                owner_fd = None
            except OSError:
                continue

            if owner_fd is not None:
                try:
                    if not _flock_try_exclusive(owner_fd):
                        continue
                    if safe_entry.is_symlink():
                        safe_entry.unlink()
                    elif safe_entry.is_dir():
                        shutil.rmtree(safe_entry)
                    else:
                        safe_entry.unlink()
                    removed += 1
                    with contextlib.suppress(OSError):
                        owner_path.unlink(missing_ok=True)
                except OSError:
                    continue
                finally:
                    with contextlib.suppress(OSError):
                        fcntl.flock(owner_fd, fcntl.LOCK_UN)
                    with contextlib.suppress(OSError):
                        os.close(owner_fd)
            else:
                try:
                    if safe_entry.is_symlink():
                        safe_entry.unlink()
                    elif safe_entry.is_dir():
                        shutil.rmtree(safe_entry)
                    else:
                        safe_entry.unlink()
                    removed += 1
                except OSError:
                    continue
    return removed


def resolve_workspace_scope(
    root: Path,
    active_file_path: str | None,
    user_message: str = "",
) -> tuple[str | None, str | None]:
    """Resolve explicit or delegated workspace ID and any conflicting-workspace ambiguity."""
    msg_workspaces = sorted({m.group(1) for m in WORKSPACE_MSG_RE.finditer(user_message)})
    if len(msg_workspaces) > 1:
        return None, f"{WORKSPACE_CONFLICT_PREFIX} {', '.join(msg_workspaces)}."
    if len(msg_workspaces) == 1:
        return msg_workspaces[0], None
    path_match = WORKSPACE_PATH_RE.match(active_file_path or "")
    if path_match is not None:
        return path_match.group(1), None
    delegation, _, err_kind, _ = read_research_delegation(
        root,
        channel="operator",
        now=observations.now(),
    )
    if err_kind is None and delegation is not None:
        allowed = sorted(set(cast("list[str]", delegation["allowed_workspaces"])))
        if len(allowed) == 1:
            return allowed[0], None
    return None, None


def scope_conflict_reason(scope: Scope) -> str | None:
    """Extract a workspace conflict message recorded on ``Scope.ambiguities``, if any."""
    for item in scope.ambiguities:
        if item.startswith(WORKSPACE_CONFLICT_PREFIX):
            return item
    return None


#: A question about exams, grades or terms: only then does a turn see those records (M2-R07).
ABOUT_EXAMS = re.compile(
    r"\b(?:exams?|examinations?|klausur\w*|prüfung\w*|grades?|gpa|notenschnitt|bestanden|semesters?"
    r"|(?:this|next|last|current|which)\s+term|enrol\w*|registration|an(?:ge)?meld\w*|ab(?:ge)?meld\w*"
    r"|sittings?|termin\w*|deadlines?|frist(?:en)?|ects|credits|credit\s+points)\b", re.IGNORECASE)


def _asks_for_records(question: str) -> bool:
    return ABOUT_EXAMS.search(question) is not None


def prepare_turn_research_view(
    root: Path,
    state_dir: Path,
    chat_key: str,
    *,
    scope: Scope,
    message: str = "",
    now: dt.datetime | None = None,
) -> tuple[Path, int, ResearchView]:
    """Allocate a locked turn leaf under ``state_dir``: the scoped research view and his part."""
    leaf, owner_fd = create_research_view_leaf(state_dir, chat_key)
    try:
        view = materialize_view(
            root,
            leaf,
            channel="operator",
            scope_workspace=scope.workspace_id,
            scope_conflict=scope_conflict_reason(scope),
            now=now,
        )
        with contextlib.suppress(DiaryError):  # unreadable: the model's reads say so themselves
            write_private(leaf / TURN_PART, part_for_turn(
                root, scope.module_id, exams=_asks_for_records(message)))
    except BaseException:
        cleanup_research_view_leaf(leaf, owner_fd)
        raise
    return leaf, owner_fd, view
