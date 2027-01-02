"""The question log kept in the chat's own private ``log.jsonl`` (Step 4.4).

One more kind of line: ``event: "question"`` with the date, chat key, topic
(concept ID or ``point:<unit_id>:<point_id>`` key), optional page, at most 200
characters of Aram's question, the recognised topic IDs and — only when it is
true — how the turn ended (``trying`` or ``no-page``). It states facts, never
whether a question is open or answered. Question lines older than 180 days are
dropped at every question write and ignored at every read; other event lines
never age and stay byte-for-byte as they were. All writes to the log share one
lock under ``state_dir/locks/log.lock`` so two chats never lose a line.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import fcntl
import json
import os
import re
import stat
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from learning_os.store import observations
from learning_os.store.contracts.write_scopes import guard_tool_output_path
from learning_os.store.fs import sync_directory

QUESTION_EVENT = "question"
QUESTION_KEEP_DAYS = 180
MAX_QUESTION_TEXT = 200
LOG_NAME = "log.jsonl"
_ENDED_VALUES = frozenset({"trying", "no-page"})
_MATERIAL_PAGE_RE = re.compile(
    r"obsidian://learningos-material\?[^\s)\]]*?(?:&|&amp;|\?)page=(\d+)"
)
_PDF_PAGE_RE = re.compile(r"\bpdf\s+pp?\.\s*(\d+)")


def first_page_mention(text: str) -> str | None:
    """The first material page link or pdf page in an answer, retaining a supplied document digest."""
    if not isinstance(text, str) or not text:
        return None
    for url in re.findall(r"obsidian://learningos-material\?[^\s)\]]+", text):
        params = parse_qs(urlsplit(url.replace("&amp;", "&")).query)
        digests, pages = params.get("sha256", []), params.get("page", [])
        if (len(digests) == len(pages) == 1 and re.fullmatch("[a-f0-9]{64}", digests[0])
                and re.fullmatch("[1-9][0-9]{0,7}", pages[0])):
            return f"pdf p. {pages[0]} ({digests[0]}:{pages[0]})"
    match = _MATERIAL_PAGE_RE.search(text)
    if match is None:
        match = _PDF_PAGE_RE.search(text)
    if match is None:
        return None
    return f"pdf p. {int(match.group(1))}"


def question_log_path(state_dir: Path) -> Path:
    return state_dir / LOG_NAME


def default_state_dir() -> Path:
    raw = os.environ.get("LEARNINGOS_CHAT_STATE_DIR")
    return Path(raw) if raw else Path.home() / ".local/state/learningos/obsidian-chat"


def _private_directory(path: Path) -> Path:
    target = guard_tool_output_path(path, allow_existing_dir=True)
    if not target.exists():
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(target)
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise OSError(f"chat state directory must be owner-only 0700: {target}")
    return target


@contextlib.contextmanager
def _log_lock(state_dir: Path) -> Iterator[None]:
    state = _private_directory(state_dir)
    locks = _private_directory(state / "locks")
    lock_path = guard_tool_output_path(locks / "log.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b", buffering=0) as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _utc_now() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat()


def _parse_at(value: object) -> _dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _question_date(record: Mapping[str, object]) -> _dt.date | None:
    moment = _parse_at(record.get("at"))
    return moment.astimezone().date() if moment is not None else None


def _is_old_question(parsed: object, *, cutoff: _dt.date) -> bool:
    if not isinstance(parsed, dict) or parsed.get("event") != QUESTION_EVENT:
        return False
    day = _question_date(parsed)
    return day is not None and day < cutoff


def _question_text(message: str) -> str:
    cleaned = " ".join(str(message or "").split())
    if len(cleaned) <= MAX_QUESTION_TEXT:
        return cleaned
    return cleaned[: MAX_QUESTION_TEXT - 1].rstrip() + "…"


def question_record(
    *,
    key: str,
    message: str,
    topic: str | None,
    found: Sequence[str] = (),
    page: str | None = None,
    ended: str | None = None,
    at: str | None = None,
) -> dict[str, object]:
    """One question-log line, with the optional facts left out when absent."""
    data: dict[str, object] = {
        "at": at or _utc_now(),
        "chat_key": key,
        "event": QUESTION_EVENT,
        "topic": topic,
        "text": _question_text(message),
        "found": [str(item) for item in found if isinstance(item, str) and item],
    }
    if page:
        data["page"] = str(page)
    if ended in _ENDED_VALUES:
        data["ended"] = ended
    return data


TECHNICAL_BYTES = 1_000_000


def _write_line(state_dir: Path, data: Mapping[str, object], *, prune_questions: bool) -> None:
    line = (json.dumps(dict(data), sort_keys=True) + "\n").encode("utf-8")
    with _log_lock(state_dir):
        state = _private_directory(state_dir)
        log_path = guard_tool_output_path(question_log_path(state))
        if not prune_questions and len(line) > TECHNICAL_BYTES // 2:
            return
        if prune_questions or (log_path.exists() and log_path.stat().st_size + len(line) > TECHNICAL_BYTES):
            try:
                existing = log_path.read_bytes()
            except FileNotFoundError:
                existing = b""
            except OSError as exc:
                raise OSError(f"chat log could not be read: {exc}") from exc
            today = observations.today()
            cutoff = today - _dt.timedelta(days=QUESTION_KEEP_DAYS)
            kept: list[bytes] = []
            technical: list[int] = []
            size = 0
            for raw_line in (existing + (b"\n" if existing and existing[-1:] != b"\n" else b"") + line).splitlines(keepends=True):
                stripped = raw_line.rstrip(b"\r\n")
                try:
                    parsed = json.loads(stripped.decode("utf-8")) if stripped else None
                except (UnicodeDecodeError, ValueError):
                    parsed = None
                if parsed is not None and _is_old_question(parsed, cutoff=cutoff):
                    continue
                if stripped:
                    if not (isinstance(parsed, dict) and parsed.get("event") == QUESTION_EVENT
                            and _question_date(parsed) is not None):
                        technical.append(len(kept))
                        size += len(raw_line)
                    kept.append(
                        raw_line if raw_line.endswith(b"\n") else raw_line + b"\n"
                    )
            if size > TECHNICAL_BYTES:
                for index in technical:
                    size -= len(kept[index])
                    kept[index] = b""
                    if size <= TECHNICAL_BYTES // 2:
                        break
            body = b"".join(kept)
            directory = guard_tool_output_path(log_path.parent, allow_existing_dir=True)
            fd, name = tempfile.mkstemp(dir=directory, prefix=f".{log_path.name}.")
            temporary = Path(name)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, log_path)
                sync_directory(directory)
            finally:
                temporary.unlink(missing_ok=True)
            return
        fd = os.open(
            log_path,
            os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, "ab") as stream:
            stream.write(line)


def append_event(state_dir: Path, data: Mapping[str, object]) -> None:
    """Append one ordinary chat event line under the shared log lock."""
    _write_line(state_dir, data, prune_questions=False)


def append_question(
    state_dir: Path,
    *,
    key: str,
    message: str,
    topic: str | None,
    found: Sequence[str] = (),
    page: str | None = None,
    ended: str | None = None,
    at: str | None = None,
) -> None:
    """Append one question line and drop question lines older than 180 days."""
    data = question_record(
        key=key, message=message, topic=topic, found=found,
        page=page, ended=ended, at=at,
    )
    _write_line(state_dir, data, prune_questions=True)


def read_questions(
    state_dir: Path | None = None,
    *,
    today: _dt.date | None = None,
    chat_key: str | None = None,
    limit: int | None = None,
) -> list[dict[str, object]]:
    """Question lines still inside the 180-day window, newest first."""
    state = state_dir if state_dir is not None else default_state_dir()
    log_path = question_log_path(state)
    try:
        if log_path.is_symlink() or not log_path.is_file():
            return []
        raw = log_path.read_bytes()
    except OSError:
        return []
    day = today if today is not None else observations.today()
    cutoff = day - _dt.timedelta(days=QUESTION_KEEP_DAYS)
    rows: list[tuple[float, int, dict[str, object]]] = []
    for index, raw_line in enumerate(raw.splitlines()):
        try:
            parsed = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(parsed, dict) or parsed.get("event") != QUESTION_EVENT:
            continue
        question_day = _question_date(parsed)
        if question_day is not None and question_day < cutoff:
            continue
        if chat_key is not None and parsed.get("chat_key") != chat_key:
            continue
        moment = _parse_at(parsed.get("at"))
        stamp = moment.timestamp() if moment is not None else 0.0
        rows.append((stamp, index, parsed))
    rows.sort(key=lambda row: (row[0], row[1]), reverse=True)
    out = [row[2] for row in rows]
    if limit is not None:
        out = out[: max(limit, 0)]
    return out


def question_signals(
    records: Sequence[Mapping[str, object]],
) -> list[tuple[str, int, int]]:
    """Topics from question lines with (without page, topic not in found)."""
    counts: dict[str, list[int]] = {}
    for record in records:
        topic = record.get("topic")
        if not isinstance(topic, str) or not topic:
            continue
        bucket = counts.setdefault(topic, [0, 0])
        if not record.get("page"):
            bucket[0] += 1
        found = record.get("found")
        found_ids = (
            [str(item) for item in found if isinstance(item, str)]
            if isinstance(found, list) else []
        )
        if topic not in found_ids:
            bucket[1] += 1
    return [
        (topic, values[0], values[1])
        for topic, values in sorted(counts.items())
    ]


def question_log_report(
    *,
    state_dir: Path | None = None,
    today: _dt.date | None = None,
    limit: int | None = None,
) -> str:
    """Topics and two numbers only, never Aram's words (FILING 8)."""
    records = read_questions(state_dir, today=today, limit=limit)
    signals = question_signals(records)
    lines = [f"Question log: {len(records)} question(s) in the last {QUESTION_KEEP_DAYS} days."]
    if not signals:
        lines.append("No topic signals yet.")
        return "\n".join(lines)
    for topic, without_page, not_found in signals:
        lines.append(
            f"{topic}: {without_page} without a page, "
            f"{not_found} whose topic was not recognised in the question"
        )
    return "\n".join(lines)
