"""Read Aram's dedicated Claude Code token, failing closed (study launcher and Obsidian chat).

One owner for the token file's checks: ``tools/study_launch.py`` hands it to a sandboxed study
launch, and the Obsidian chat's Claude provider hands it to its confined ``claude -p`` turns.
Both pass it as ``CLAUDE_CODE_OAUTH_TOKEN``; neither ever prints its contents.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

#: Where the dedicated token lives (2026-11-21): Aram mints it with
#: ``claude setup-token`` and saves it here, mode 0600, in a 0700 folder.
STUDY_SECRETS_REL = Path(".config") / "learningos"
CLAUDE_STUDY_TOKEN_REL = STUDY_SECRETS_REL / "claude_study_token"
CLAUDE_STUDY_TOKEN_MAX_BYTES = 4096


def read_claude_study_token(home_dir: Path, *, refusal: str = "refusing --runtime claude") -> str:
    """Read Aram's dedicated Claude Code study token, failing closed.

    The token lives at ``~/.config/learningos/claude_study_token`` (minted with
    ``claude setup-token`` outside the sandbox). Error messages never include
    file contents, and ``O_NOFOLLOW | O_NONBLOCK`` refuses symlinks and keeps a
    FIFO from hanging the launcher.
    """
    real_home = Path(os.path.realpath(home_dir))
    secrets_dir = real_home / STUDY_SECRETS_REL
    token_path = real_home / CLAUDE_STUDY_TOKEN_REL
    remediation = (
        f"run `claude setup-token` outside the sandbox and save it to {token_path} (mode 0600)"
    )
    try:
        parent_stat = os.lstat(secrets_dir)
    except FileNotFoundError as exc:
        raise ValueError(
            f"{refusal}: missing study token at {token_path}; {remediation}"
        ) from exc
    except OSError as exc:
        raise ValueError(
            f"{refusal}: cannot inspect {secrets_dir}: "
            f"{exc.strerror or exc}; {remediation}"
        ) from exc
    if stat.S_ISLNK(parent_stat.st_mode) or not stat.S_ISDIR(parent_stat.st_mode):
        raise ValueError(
            f"{refusal}: {secrets_dir} must be a real directory; {remediation}"
        )
    if parent_stat.st_uid != os.geteuid():
        raise ValueError(
            f"{refusal}: {secrets_dir} must be owned by current user; {remediation}"
        )
    if (parent_stat.st_mode & 0o077) != 0:
        raise ValueError(
            f"{refusal}: {secrets_dir} has unsafe permissions "
            f"({oct(stat.S_IMODE(parent_stat.st_mode))}); run chmod 0700 {secrets_dir}"
        )
    try:
        lstat = os.lstat(token_path)
    except FileNotFoundError as exc:
        raise ValueError(
            f"{refusal}: missing study token at {token_path}; {remediation}"
        ) from exc
    except OSError as exc:
        raise ValueError(
            f"{refusal}: cannot inspect {token_path}: "
            f"{exc.strerror or exc}; {remediation}"
        ) from exc
    if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISREG(lstat.st_mode):
        raise ValueError(
            f"{refusal}: study token at {token_path} must be a regular file, "
            f"not a symlink or special file; {remediation}"
        )
    try:
        fd = os.open(token_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(
            f"{refusal}: cannot open study token at {token_path}: "
            f"{exc.strerror or exc}; {remediation}"
        ) from exc
    try:
        with os.fdopen(fd, "rb") as handle:
            fstat = os.fstat(handle.fileno())
            if not stat.S_ISREG(fstat.st_mode):
                raise ValueError(
                    f"{refusal}: study token at {token_path} must be a regular "
                    f"file; {remediation}"
                )
            if fstat.st_uid != os.geteuid():
                raise ValueError(
                    f"{refusal}: study token at {token_path} must be owned by "
                    f"current user; {remediation}"
                )
            if (fstat.st_mode & 0o077) != 0:
                raise ValueError(
                    f"{refusal}: study token at {token_path} has unsafe "
                    f"permissions ({oct(stat.S_IMODE(fstat.st_mode))}); run chmod 0600 "
                    f"{token_path}; {remediation}"
                )
            raw = handle.read(CLAUDE_STUDY_TOKEN_MAX_BYTES + 1)
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError(
            f"{refusal}: cannot read study token at {token_path}: "
            f"{exc.strerror or exc}; {remediation}"
        ) from exc
    if len(raw) > CLAUDE_STUDY_TOKEN_MAX_BYTES:
        raise ValueError(
            f"{refusal}: study token at {token_path} exceeds "
            f"{CLAUDE_STUDY_TOKEN_MAX_BYTES} bytes; {remediation}"
        )
    try:
        token = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"{refusal}: study token at {token_path} is not valid UTF-8; "
            f"{remediation}"
        ) from exc
    if not token:
        raise ValueError(
            f"{refusal}: study token at {token_path} is empty; {remediation}"
        )
    if any(ch in token for ch in ("\n", "\r", "\x00")):
        raise ValueError(
            f"{refusal}: study token at {token_path} must be a single line; "
            f"{remediation}"
        )
    return token
