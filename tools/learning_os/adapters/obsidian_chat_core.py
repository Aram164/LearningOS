"""Provider-independent state, lock, verification, and Core gateway primitives for Obsidian chat."""

from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal

from learning_os.app.lock import has_armed_inflight
from learning_os.store import chat_questions
from learning_os.store.contracts.write_scopes import guard_tool_output_path, path_segment
from learning_os.store.diagnostics.resolver import matching_receipt as _resolver_matching_receipt
from learning_os.store.diary import DiaryError, DiaryStore
from learning_os.store.fingerprint import DATA_ROOTS
from learning_os.store.fs import sync_directory
from learning_os.store.receipt_chain import last_writes, load_receipts, sha256_file
from learning_os.store.strict_json import loads_strict

PROTOCOL = "learningos-chat/1"
_PATCH = "learningos-chat-patch/1"
_MAP_SCHEMA = "learningos-chat-map/1"
_SHOWN_KEYS = frozenset({"lecture", "topics", "lines", "last", "note"})
_MAX_REQUEST_BYTES = 4 * 1024 * 1024
_CHAT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_NONCE = re.compile(r"[A-Za-z0-9_-]{43}")
_IDENTIFIER = re.compile(r"(?<![a-zA-Z0-9-])(?:module|unit|stage)-[a-z0-9-]+(?![a-zA-Z0-9-])")
_LOG_LINE = re.compile(r"\s*log:\s*(?P<text>.+)", re.IGNORECASE | re.DOTALL)
MARKER_RE = re.compile(
    r"\[LearningOS capability:(?P<action>[a-z-]+)\s+"
    r"module=(?P<module>module-[a-z0-9-]+)\s+"
    r"unit=(?P<unit>unit-[a-z0-9-]+)"
    r"(?:\s+stage=(?P<stage>stage-[a-z0-9-]+))?\]"
)


class ChatRequestError(ValueError):
    """The ingress object cannot be admitted as a chat message."""


class ChatRefusal(Exception):
    """A user-facing refusal from the chat controller."""


class SandboxCheckError(ChatRefusal):
    """Process sandbox status could not be established on this host."""


class GitStatusError(Exception):
    """Repository status could not be established.

    Every caller must treat this as a safety failure, not as "nothing is
    dirty" — unknown is never clean.
    """


@dataclass(frozen=True)
class ChatContext:
    vault_path: Path
    active_file_path: str | None
    active_file_text: str | None
    selection: str | None
    cursor: tuple[int, int] | None
    open_view: dict[str, str | None] | None = None
    #: False only when the request context omitted ``open_view`` entirely (old add-on).
    open_view_sent: bool = True


def mark_note_selection(prefix: str, selection: str | None) -> tuple[str, str | None]:
    """Mark a unique selection inside the delivered note, never across turns.

    Short, absent or ambiguous selections keep their own verbatim block.
    Search again one character later to catch overlapping occurrences.
    """
    if not selection or len(selection) < 256 or len(selection.split(None, 31)) < 32:
        return prefix, None
    start = prefix.find(selection)
    if start < 0 or prefix.find(selection, start + 1) >= 0:
        return prefix, None
    tag = f"selection_{secrets.token_hex(8)}"
    if tag in prefix:
        return prefix, None
    end = start + len(selection)
    return f"{prefix[:start]}<{tag}>{selection}</{tag}>{prefix[end:]}", tag


@dataclass(frozen=True)
class ChatRequest:
    chat_id: str
    resume: bool
    nonce: str
    user_message: str
    context: ChatContext

    @property
    def key(self) -> str:
        return hashlib.sha256(f"{self.context.vault_path}\0{self.chat_id}".encode()).hexdigest()


@dataclass(frozen=True)
class ChatMap:
    vault_path: str
    chat_id: str
    state: str
    created_at: str
    updated_at: str
    thread_id: str | None = None
    turns: int = 0
    brief_sha256: str | None = None
    last_brief_inputs: dict[str, str] | None = None
    pending_proposal_id: str | None = None
    provider: str | None = None
    pending_log: dict[str, object] | None = None
    #: Research workspaces any turn of this conversation was shown (#126). ``None`` only on maps
    #: written before the field existed; the next launched turn records them.
    research_workspaces: list[str] | None = None
    shown: dict[str, list[str]] | None = None
    schema: str = _MAP_SCHEMA
    study_feedback: str | None = None

    @classmethod
    def new(cls, request: ChatRequest, *, provider: str | None = None) -> ChatMap:
        now = utc_now()
        return cls(
            str(request.context.vault_path),
            request.chat_id,
            "creating",
            now,
            now,
            provider=provider,
        )


@dataclass(frozen=True)
class CapabilityHint:
    action: str
    module: str
    unit: str
    stage: str | None


@dataclass(frozen=True)
class Scope:
    kind: str = "none"
    module_id: str | None = None
    unit_id: str | None = None
    stage_id: str | None = None
    source: str = "default"
    ambiguities: tuple[str, ...] = ()
    workspace_id: str | None = None


TreeState = dict[str, str | None]


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


SandboxStatus = Literal["unsandboxed", "sandboxed", "unknown"]


def process_sandbox_status() -> tuple[SandboxStatus, str | None]:
    """Establish macOS process sandbox status via libsandbox without failing open."""
    if sys.platform != "darwin":
        return "unsandboxed", None
    try:
        libsandbox = ctypes.CDLL("/usr/lib/libsandbox.dylib", use_errno=True)
        proto = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int, use_errno=True)
        check = proto(("sandbox_check", libsandbox))
    except (OSError, AttributeError) as exc:
        return "unknown", f"libsandbox unavailable: {exc}"
    try:
        result: object = check(os.getpid(), None, 0)
    except (OSError, ctypes.ArgumentError, ValueError) as exc:
        return "unknown", f"sandbox_check call failed: {exc}"
    if type(result) is not int:
        return "unknown", f"sandbox_check returned unexpected value: {result!r}"
    if result == 0:
        return "unsandboxed", None
    if result == 1:
        return "sandboxed", None
    errno_val = ctypes.get_errno()
    return "unknown", f"sandbox_check returned status {result} (errno={errno_val})"


def _process_sandboxed() -> bool:
    status, detail = process_sandbox_status()
    if status == "unknown":
        raise SandboxCheckError(
            f"Cannot establish process sandbox status ({detail}). "
            "Refusing trusted controller operation."
        )
    return status == "sandboxed"


def sandbox_markers_present(env: dict[str, str]) -> bool:
    if "CODEX_SANDBOX" in env or "CODEX_SANDBOX_NETWORK_DISABLED" in env:
        return True
    return _process_sandboxed()


def chat_state_dir() -> Path:
    directory = os.environ.get("LEARNINGOS_CHAT_STATE_DIR")
    return (guard_tool_output_path(directory, allow_existing_dir=True) if directory
            else Path.home() / ".local/state/learningos/obsidian-chat")


def private_directory(path: Path) -> Path:
    directory = guard_tool_output_path(path, allow_existing_dir=True)
    if not directory.parent.exists():
        private_directory(directory.parent)
    directory.mkdir(mode=0o700, exist_ok=True)
    info = os.lstat(directory)
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ChatRefusal(f"The chat directory must be owned by this user with mode 0700: {directory}")
    return directory


def require_private_directory(path: Path) -> None:
    """Verify via lstat that ``path`` is an existing owner-only non-symlink 0700 directory."""
    info = os.lstat(path)
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ChatRefusal(f"The chat directory must be owned by this user with mode 0700: {path}")


def write_new_private(path: Path, data: bytes) -> None:
    """Atomically create a new owner-only 0600 file via O_CREAT|O_EXCL|O_NOFOLLOW."""
    target = guard_tool_output_path(path)
    directory = private_directory(path.parent)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    sync_directory(directory)


#: Largest controller-written private artifact a chat turn reads back (#127 H-06). Every
#: artifact is far smaller (proposals 64 KiB, requests 4 MiB); the bound turns a damaged or
#: replaced file into a refusal instead of an unbounded read.
MAX_PRIVATE_ARTIFACT_BYTES = 8 * 1024 * 1024


def read_verified_private_file(path: Path, *, max_bytes: int = MAX_PRIVATE_ARTIFACT_BYTES) -> bytes:
    """Read a regular non-symlink, single-link, owner-only 0600 file of at most ``max_bytes``."""
    st = os.lstat(path)
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISREG(st.st_mode)
        or st.st_uid != os.getuid()
        or st.st_nlink != 1
        or stat.S_IMODE(st.st_mode) != 0o600
    ):
        raise ValueError("private chat artifact failed integrity checks")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or fst.st_dev != st.st_dev
            or fst.st_ino != st.st_ino
            or fst.st_uid != os.getuid()
            or fst.st_nlink != 1
            or stat.S_IMODE(fst.st_mode) != 0o600
        ):
            raise ValueError("private chat artifact changed during open")
        if fst.st_size > max_bytes:
            raise ValueError(f"private chat artifact exceeds {max_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"private chat artifact exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def remove_private_file(path: Path) -> bool:
    """Best-effort unlink of a private artifact file or symlink inside guarded directory."""
    safe_dir = guard_tool_output_path(path.parent, allow_existing_dir=True)
    target = safe_dir / path_segment(path.name)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return False
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
        return False
    target.unlink(missing_ok=True)
    return True


def write_private(path: Path, data: bytes) -> None:
    target = guard_tool_output_path(path)
    directory = private_directory(path.parent)
    fd, name = tempfile.mkstemp(dir=directory, prefix=f".{target.name}.")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        sync_directory(directory)
    finally:
        temporary.unlink(missing_ok=True)


def save_map(state_dir: Path, key: str, chat: ChatMap) -> None:
    path = state_dir / "chats" / path_segment(f"{key}.json")
    write_private(path, (json.dumps(asdict(chat), sort_keys=True) + "\n").encode())


def chat_event(state_dir: Path, key: str, event: str, detail: str = "") -> None:
    data = {"at": utc_now(), "chat_key": key, "event": event, "detail": detail}
    chat_questions.append_event(state_dir, data)


def chat_question(
    state_dir: Path,
    key: str,
    message: str,
    *,
    topic: str | None,
    found: tuple[str, ...] = (),
    page: str | None = None,
    ended: str | None = None,
) -> None:
    """Write one question line when a turn ends, also after a failed turn."""
    chat_questions.append_question(
        state_dir, key=key, message=message, topic=topic,
        found=found, page=page, ended=ended, at=utc_now(),
    )


def load_map(state_dir: Path, request: ChatRequest) -> ChatMap | None:
    path = state_dir / "chats" / path_segment(f"{request.key}.json")
    try:
        data = loads_strict(path.read_bytes())
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        data = None
    try:
        if not isinstance(data, dict):
            raise TypeError("expected a chat map object")
        chat = ChatMap(**data)
        if (
            chat.schema != _MAP_SCHEMA or chat.vault_path != str(request.context.vault_path)
            or chat.chat_id != request.chat_id or chat.state not in ("creating", "ready", "reset")
            or type(chat.turns) is not int or chat.turns < 0
            or not isinstance(chat.created_at, str) or not isinstance(chat.updated_at, str)
        ):
            raise ValueError("invalid chat map")
        if chat.state == "ready":
            if not isinstance(chat.thread_id, str) or not chat.thread_id.strip():
                raise ValueError("invalid saved thread")
        elif chat.thread_id is not None:
            raise ValueError("unexpected saved thread")
        if chat.last_brief_inputs is not None and (
            not isinstance(chat.last_brief_inputs, dict)
            or any(not isinstance(value, str) for value in chat.last_brief_inputs.values())
        ):
            raise ValueError("invalid saved brief")
        if chat.study_feedback is not None and (
            not isinstance(chat.study_feedback, str) or len(chat.study_feedback) > 1024
        ):
            raise ValueError("invalid study feedback")
        if chat.pending_proposal_id is not None and (
            not isinstance(chat.pending_proposal_id, str)
            or not re.fullmatch(r"prop-[a-zA-Z0-9-]{1,100}", chat.pending_proposal_id)
        ):
            raise ValueError("invalid saved proposal")
        if chat.provider is not None and (not isinstance(chat.provider, str) or not chat.provider.strip()):
            raise ValueError("invalid saved provider")
        if chat.research_workspaces is not None and (
            not isinstance(chat.research_workspaces, list)
            or any(not isinstance(value, str) or not value for value in chat.research_workspaces)
        ):
            raise ValueError("invalid saved research workspaces")
        if chat.pending_log is not None:
            pending = chat.pending_log
            turn_val = pending.get("turn") if isinstance(pending, dict) else None
            if (
                not isinstance(pending, dict)
                or not isinstance(pending.get("key"), str)
                or not pending["key"]
                or not isinstance(pending.get("request_id"), str)
                or not pending["request_id"]
                or not isinstance(pending.get("text"), str)
                or not pending["text"]
                or not isinstance(turn_val, int)
                or isinstance(turn_val, bool)
                or turn_val <= 0
            ):
                raise ValueError("invalid pending log entry")
        if chat.shown is not None and (
            not isinstance(chat.shown, dict)
            or set(chat.shown) - _SHOWN_KEYS
            or any(
                not isinstance(value, list)
                or any(not isinstance(item, str) for item in value)
                for value in chat.shown.values()
            )
        ):
            raise ValueError("invalid saved shown state")
        return chat
    except (TypeError, ValueError):
        chat_event(state_dir, request.key, "map-corrupt")
        return None


@contextmanager
def chat_lock(state_dir: Path, key: str) -> Iterator[None]:
    # Keep one inode for the lock's lifetime. Unlinking or replacing it could
    # let another controller acquire a second lock before this turn finishes.
    directory = private_directory(state_dir)
    locks = private_directory(directory / "locks")
    path = locks / path_segment(f"{key}.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b", buffering=0) as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ChatRefusal("This chat is busy. Wait for its current message to finish.") from exc
        previous = lock.read(4096)
        if previous:
            write_private(path.with_suffix(f".lock.stale-{time.time_ns()}"), previous)
            chat_event(state_dir, key, "lock-takeover")
        lock.seek(0)
        lock.truncate()
        lock.write(json.dumps({"pid": os.getpid(), "started_at": utc_now()}).encode())
        try:
            yield
        finally:
            lock.seek(0)
            lock.truncate()


def named_ids(raw: str) -> set[str]:
    return set(_IDENTIFIER.findall(raw))


def parse_capability_hint(raw: str) -> CapabilityHint | None:
    """Read an optional scope hint from the protocol's user input."""
    match = MARKER_RE.search(raw)
    if match is None:
        return None
    action, module, unit, stage = match.groups()
    if action.startswith("stage-") and stage is None:
        return None
    return CapabilityHint(action, module, unit, stage)


def parse_log_line(raw: str) -> str | None:
    """Extract the verbatim capture body of a ``log:`` command, if present."""
    match = _LOG_LINE.fullmatch(raw)
    return match.group("text").rstrip() if match is not None else None


def normalize_user_message(raw: str) -> str:
    normalized = " ".join(unicodedata.normalize("NFKC", raw).casefold().split())
    if normalized.endswith((".", "!")):
        normalized = normalized[:-1]
    return normalized


def controller_message(raw: str) -> bool:
    """Keep controller commands on the trusted side of the process boundary."""
    normalized = normalize_user_message(raw)
    return (normalized.startswith("log:")
            or normalized == "/use" or normalized.startswith("/use ")
            or normalized in {"/reset", "/status", "yes", "ja", "approve", "apply", "no", "nein"}
            or re.fullmatch(r"(?:yes|ja|approve|apply) [a-z0-9]{4}", normalized) is not None)


def _read_open_view(raw: object) -> dict[str, str | None] | None:
    """Normalize optional ``context.open_view``; invalid values count as absent."""
    if not isinstance(raw, dict):
        return None
    view_type = raw.get("type")
    if not isinstance(view_type, str) or not view_type or "\0" in view_type or len(view_type) > 128:
        return None
    normalized: dict[str, str | None] = {"type": view_type}
    for key in ("unit", "stage", "concept"):
        val = raw.get(key)
        if val is None:
            normalized[key] = None
        elif isinstance(val, str) and "\0" not in val and len(val) <= 256:
            normalized[key] = val or None
        else:
            return None
    return normalized


def _read_context(value: object, root: Path) -> ChatContext:
    if not isinstance(value, dict):
        raise ChatRequestError("invalid open note context")
    vault = value.get("vault_path")
    if not isinstance(vault, str) or not Path(vault).is_absolute():
        raise ChatRequestError("this chat belongs to another vault")
    try:
        vault_path = Path(vault).resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise ChatRequestError("this chat belongs to another vault") from exc
    if vault_path != root.resolve():
        raise ChatRequestError("this chat belongs to another vault")

    path: object = value.get("active_file_path")
    if path is not None and (not isinstance(path, str) or not path or "\0" in path
                             or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts):
        raise ChatRequestError("invalid open note path")
    note: object = value.get("active_file_text")
    selection: object = value.get("selection")
    if (note is not None and not isinstance(note, str)) or (
            selection is not None and not isinstance(selection, str)):
        raise ChatRequestError("invalid open note context")

    cursor = value.get("cursor")
    position = None
    if cursor is not None:
        if not isinstance(cursor, dict):
            raise ChatRequestError("invalid open note cursor")
        line = cursor.get("line")
        ch = cursor.get("ch")
        if type(line) is not int or type(ch) is not int or line < 0 or ch < 0:
            raise ChatRequestError("invalid open note cursor")
        position = (line, ch)
    return ChatContext(
        vault_path, path, note, selection, position,
        _read_open_view(value.get("open_view")),
        "open_view" in value,
    )


def read_request(stdin: BinaryIO, *, root: Path) -> ChatRequest:
    raw = stdin.readline(_MAX_REQUEST_BYTES + 1)
    if len(raw) > _MAX_REQUEST_BYTES or stdin.read(1):
        raise ChatRequestError("message too large or malformed")
    try:
        value: object = loads_strict(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ChatRequestError("message too large or malformed") from exc
    if not isinstance(value, dict) or set(value) != {
        "protocol", "chat_id", "resume", "nonce", "user_message", "context", "plugin",
    }:
        raise ChatRequestError("invalid chat request fields")
    if value["protocol"] != PROTOCOL or value["plugin"] != {"version": "1.5.3", "patch": _PATCH}:
        raise ChatRequestError("unsupported LearningOS chat protocol or plugin patch")
    chat_id, resume, nonce, body = (value[k] for k in ("chat_id", "resume", "nonce", "user_message"))
    if not isinstance(chat_id, str) or not _CHAT_ID.fullmatch(chat_id):
        raise ChatRequestError("invalid chat id")
    if not isinstance(resume, bool):
        raise ChatRequestError("invalid chat resume flag")
    if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
        raise ChatRequestError("invalid chat nonce")
    if not isinstance(body, str) or not body.strip():
        raise ChatRequestError("expected a user message")
    return ChatRequest(chat_id, resume, nonce, body, _read_context(value["context"], root))


def dirty_paths(root: Path) -> set[str]:
    """Every path git considers dirty, including a rename's source and destination."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "."],
            cwd=root, capture_output=True, timeout=30,
            env={
                k: v for k, v in os.environ.items()
                if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
            } | {"GIT_OPTIONAL_LOCKS": "0"})
    except subprocess.TimeoutExpired as exc:
        raise GitStatusError(f"git status timed out: {exc}") from exc
    except OSError as exc:
        raise GitStatusError(f"git status could not be run: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip() or "no output"
        raise GitStatusError(f"git status exited {proc.returncode}: {detail}")

    raw = proc.stdout
    if raw.endswith(b"\0"):
        raw = raw[:-1]
    records = raw.split(b"\0") if raw else []

    def decoded(token: bytes) -> str:
        try:
            return token.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GitStatusError(
                f"git status produced an undecodable record: {token!r}"
            ) from exc

    paths: set[str] = set()
    index = 0
    while index < len(records):
        record = decoded(records[index])
        index += 1
        if len(record) < 4 or record[2] != " ":
            raise GitStatusError(f"git status produced a record this wrapper cannot parse: {record!r}")
        status, path = record[:2], record[3:]
        if not path:
            raise GitStatusError(f"git status produced a record this wrapper cannot parse: {record!r}")
        paths.add(path)
        if "R" in status or "C" in status:
            if index >= len(records):
                raise GitStatusError(
                    f"git status truncated the rename/copy source for: {record!r}"
                )
            source = decoded(records[index])
            index += 1
            if not source:
                raise GitStatusError(
                    f"git status produced an empty rename/copy source for: {record!r}"
                )
            paths.add(source)
    return paths


def file_digest(root: Path, relative: str) -> str | None:
    """sha256 of a checkout file, ``None`` when absent, a marker for a symlink."""
    path = root / relative
    try:
        if path.is_symlink():
            return f"symlink:{os.readlink(path)}"
        return sha256_file(path) if path.is_file() else None
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise GitStatusError(f"cannot read {relative}: {exc}") from exc


def receipt_index(root: Path) -> tuple[set[str], dict[str, tuple[str | None, str]]]:
    """Ids of every receipt, and each path's last committed write."""
    receipts, _malformed = load_receipts(root)
    last, _skipped = last_writes(receipts)
    return {str(receipt.get("id", "")) for receipt in receipts}, last


def unreceipted_changes(
    root: Path,
    changed: set[str],
    receipts_before: set[str],
    *,
    get_receipts: Callable[[Path], tuple[set[str], dict[str, tuple[str | None, str]]]] = receipt_index,
    get_digest: Callable[[Path, str], str | None] = file_digest,
) -> set[str]:
    """Changed canonical paths no receipt committed during the run accounts for."""
    _ids, last = get_receipts(root)
    missing: set[str] = set()
    for relative in changed:
        if relative.split("/", 1)[0] not in DATA_ROOTS:
            continue
        entry = last.get(relative)
        if entry is None or entry[1] in receipts_before or entry[0] != get_digest(root, relative):
            missing.add(relative)
    return missing


def snapshot_tree(root: Path) -> TreeState:
    return {path: file_digest(root, path) for path in dirty_paths(root)}


def tree_diff(before: TreeState, after: TreeState) -> set[str]:
    changed = {path for path in before.keys() & after.keys() if before[path] != after[path]}
    return (before.keys() ^ after.keys()) | changed


def run_core(
    root: Path, tool: str, args: list[str], *, timeout: int = 60,
    study_ingress: bool = False,
) -> subprocess.CompletedProcess[str]:
    if tool not in {"los.py", "seal_envelope.py"}:
        raise ValueError("unrecognized chat controller tool")
    if study_ingress:
        from learning_os.adapters.study_broker import run_study_chat_tool

        if tool == "seal_envelope.py":
            return run_study_chat_tool(root, "seal", list(args), timeout=timeout)
        if not args or args[0] != "capability":
            raise ValueError("the study chat ingress submits through capability only")
        return run_study_chat_tool(root, "capability", list(args), timeout=timeout)
    python = root / ".venv/bin/python"
    script = Path(__file__).resolve().parents[2] / path_segment(tool)
    cmd = [str(python) if python.is_file() else sys.executable, "-B", str(script),
           "--root", str(root), *args]
    account = pwd.getpwuid(os.getuid())
    return subprocess.run(
        cmd, cwd=root, env={
            "HOME": account.pw_dir, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "en_US.UTF-8", "TMPDIR": tempfile.gettempdir(),
            "USER": account.pw_name, "LOGNAME": account.pw_name,
        },
        capture_output=True, timeout=timeout, encoding="utf-8", errors="replace",
    )


def gateway_result(
    root: Path,
    tool: str,
    args: list[str],
    *,
    timeout: int = 60,
    get_snapshot: Callable[[Path], TreeState] = snapshot_tree,
    get_receipts: Callable[[Path], tuple[set[str], dict[str, tuple[str | None, str]]]] = receipt_index,
    get_unreceipted: Callable[[Path, set[str], set[str]], set[str]] = unreceipted_changes,
    study_ingress: bool = False,
) -> tuple[int, dict[str, object]]:
    if sandbox_markers_present(dict(os.environ)):
        raise ChatRefusal("The chat controller must run outside the model sandbox.")
    before = get_snapshot(root)
    receipts_before, _ = get_receipts(root)
    result: dict[str, object] = {}
    try:
        process = run_core(root, tool, args, timeout=timeout, study_ingress=study_ingress)
        try:
            data = loads_strict(process.stdout)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            result = data
        elif process.returncode:
            try:
                err_data = loads_strict(process.stderr) if process.stderr.strip() else None
            except (ValueError, RecursionError):
                err_data = None
            if isinstance(err_data, dict):
                result = err_data
            else:
                result = {"error": {"message": process.stderr.strip()[-1800:] or "Core refused the request."}}
    finally:
        changed = tree_diff(before, get_snapshot(root))
        missing = get_unreceipted(root, changed, receipts_before)
        if missing:
            raise GitStatusError("changes lack a matching receipt: " + ", ".join(sorted(missing)))
    return process.returncode, result


def result_error(result: dict[str, object]) -> str:
    error = result.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return str(error["message"])
    return "Core did not confirm the requested change."


def find_committed_receipt(
    root: Path, request_id: str, key: str,
) -> dict[str, object] | None:
    """Return the committed receipt matching ``(request_id, key)``, or None."""
    receipts, _malformed = load_receipts(root)
    return _resolver_matching_receipt(receipts, request_id, key)


def _kept_privately(root: Path, key: str) -> dict[str, object] | None:
    """The answer of a save about him that ended in his diary under this key, if there is one."""
    try:
        for entry in DiaryStore(root).read_batches():
            if entry["op_id"] == key:
                reply = entry.get("reply")
                return dict(reply) if isinstance(reply, dict) else {}
    except DiaryError:
        pass  # a diary that cannot be read proves nothing; the next submission says what is wrong
    return None


def core_settlement_state(
    root: Path, request_id: str, key: str,
) -> tuple[str, dict[str, object] | None]:
    """Consult authoritative Core receipts, his diary and crash journals before retry validation.

    Returns ``("committed", receipt_summary)`` when the transaction already committed,
    ``("uncertain", None)`` when armed in-flight journals or malformed receipts prevent
    proving non-commit, or ``("not-committed", None)`` otherwise.
    """
    receipts, malformed = load_receipts(root)
    matched = _resolver_matching_receipt(receipts, request_id, key)
    if matched is not None:
        matched_id = matched.get("id")
        if isinstance(matched_id, str) and matched_id:
            receipt_rel = f"operations/transactions/{path_segment(matched_id)}.yaml"
            if (root / receipt_rel).is_file():
                return "committed", {
                    "transaction_id": matched_id,
                    "receipt_path": receipt_rel,
                    "replayed": True,
                }
        return "uncertain", None
    kept = _kept_privately(root, key)
    if kept is not None:
        return "committed", {"private_only": True, "domain_result": kept, "replayed": True}
    if malformed or has_armed_inflight(root):
        return "uncertain", None
    return "not-committed", None


def matching_receipt(
    root: Path, result: dict[str, object], request_id: str, key: str,
) -> dict[str, object] | None:
    transaction = result.get("transaction_id")
    path = result.get("receipt_path")
    if (result.get("ok") is not True or result.get("request_id") != request_id
            or result.get("idempotency_key") != key or not isinstance(transaction, str)
            or not isinstance(path, str)):
        return None
    expected = (root / "operations" / "transactions" / f"{path_segment(transaction)}.yaml").resolve()
    try:
        reported = (root / path).resolve()
    except (OSError, ValueError):
        return None
    if reported != expected or not expected.is_file():
        return None
    matched = find_committed_receipt(root, request_id, key)
    if matched is None or matched.get("id") != transaction:
        return None
    return {"transaction_id": transaction, "receipt_path": path, "replayed": result.get("replayed") is True}


#: Variables whose values are credentials wherever they appear (#116).
CREDENTIAL_ENV_NAMES = (
    "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GITHUB_TOKEN", "GH_TOKEN",
)
_CREDENTIAL_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"(?i)\b((?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password)[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]{8,}"),
)


def redact_credentials(text: str, env: dict[str, str] | None = None) -> str:
    """Mask credential values before provider output is shown to anyone (#116).

    Exact values of the credential variables in ``env`` (the turn's own
    environment) are masked first, then common token shapes.
    """
    for name in CREDENTIAL_ENV_NAMES:
        value = (env or {}).get(name)
        if value and len(value) >= 8:
            text = text.replace(value, f"[{name} redacted]")
    for pattern in _CREDENTIAL_PATTERNS:
        text = pattern.sub(lambda m: (m.group(1) if m.groups() and m.group(1) else "") + "[redacted]", text)
    return text
