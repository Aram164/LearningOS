"""Default-deny study broker for Sandboxed LearningOS sessions (PLAN-D D2).

The broker runs unsandboxed on the host behind an AF_UNIX socket
(``LOS_GATE_SOCK``). Sandboxed runtimes (Claude, Codex, Gemini, ``--cmd``)
call ``tools/los.py`` and ``tools/seal_envelope.py`` as usual; pre-dispatch
shims forward the call here, where a strict allowlist, session/root pinning,
and external path firewall inspect every request before spawning Core with
``python -I``.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import re
import selectors
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from learning_os.adapters import study_read_worker
from learning_os.adapters.broker_client import (
    client_needs_parser as _client_needs_parser,  # noqa: F401
)
from learning_os.adapters.broker_client import (
    dispatch_los_via_socket as _dispatch_los_via_socket,
)
from learning_os.adapters.broker_client import (
    find_subcommand as _find_subcommand,
)
from learning_os.adapters.broker_client import (
    parse_quiet as _parse_quiet,
)
from learning_os.adapters.broker_client import (
    send_broker_request as send_broker_request,
)
from learning_os.adapters.broker_protocol import (
    DEFAULT_CLIENT_DEADLINE_S as DEFAULT_CLIENT_DEADLINE_S,
)
from learning_os.adapters.broker_protocol import (
    DEFAULT_CORE_TIMEOUT_S as DEFAULT_CORE_TIMEOUT_S,
)
from learning_os.adapters.broker_protocol import (
    DEFAULT_LOCK_WAIT_S as DEFAULT_LOCK_WAIT_S,
)
from learning_os.adapters.broker_protocol import (
    DEFAULT_MAX_REQUEST_BYTES as DEFAULT_MAX_REQUEST_BYTES,
)
from learning_os.adapters.broker_protocol import (
    DEFAULT_MAX_RESPONSE_BYTES as DEFAULT_MAX_RESPONSE_BYTES,
)
from learning_os.adapters.broker_protocol import (
    DEFAULT_MAX_WORKERS as DEFAULT_MAX_WORKERS,
)
from learning_os.adapters.broker_protocol import (
    DEFAULT_READ_TIMEOUT_S as DEFAULT_READ_TIMEOUT_S,
)
from learning_os.adapters.broker_protocol import (
    DEFAULT_WRITE_TIMEOUT_S as DEFAULT_WRITE_TIMEOUT_S,
)
from learning_os.adapters.broker_protocol import (
    EXPECTED_CORE_ROOT_ENV as EXPECTED_CORE_ROOT_ENV,
)
from learning_os.adapters.broker_protocol import (
    GATE_SOCK_ENV as GATE_SOCK_ENV,
)
from learning_os.adapters.evidence_assembly import (
    assemble_evidence_and_utilization as assemble_evidence_and_utilization,
)
from learning_os.adapters.evidence_assembly import (
    load_receipts_from_trial_dir as load_receipts_from_trial_dir,
)
from learning_os.adapters.evidence_assembly import (
    render_study_tool_guidance as render_study_tool_guidance,
)
from learning_os.adapters.process_group import (
    OutputLimitExceeded,
    communicate_bounded,
    terminate_process_group,
)
from learning_os.adapters.session_evidence_ledger import (
    SessionEvidenceLedger as SessionEvidenceLedger,
)
from learning_os.adapters.study_policies import (
    KEEPER_ALLOWED_COMMANDS,
    KEEPER_WRITE_CAPABILITIES,
    RESEARCH_ALLOWED_COMMANDS,
    RESEARCH_INGRESS_COMMANDS,
    RESEARCH_WRITE_CAPABILITIES,
    STUDY_ALLOWED_COMMANDS,
    STUDY_COMMANDS,
    STUDY_PREFLIGHT_COMMANDS,
    STUDY_READ_COMMANDS,
    STUDY_WRITE_CAPABILITIES,
)
from learning_os.adapters.study_policies import (
    SESSION_COMMANDS as _SESSION_COMMANDS,
)
from learning_os.domain.failures import WriteRefused
from learning_os.store.contracts.gateway import KEEPER_CHANNEL
from learning_os.store.derived.cache_registry import code_tree_generation
from learning_os.store.strict_json import loads_strict
from learning_os.store.study_fence import (
    MAX_STUDY_JSON_BYTES,
    STUDY_FENCE_CORE_ENV,
    STUDY_FENCE_SCRATCH_ENV,
    STUDY_STAGED_MANIFEST_ENV,
    RequestInputStager,
    check_study_new_output_path,
    check_study_path,
    is_within,
    protected_read_targets,
    read_study_json_file,
)
from learning_os.store.study_fence import (
    write_local_output_file as write_local_output_file,
)

if TYPE_CHECKING:
    from learning_os.adapters import cli_parser as _cli_parser_mod  # noqa: F401

DISABLE_STUDY_WORKER_ENV = "LOS_DISABLE_STUDY_WORKER"
WORKER_IDLE_TTL_ENV = "LOS_WORKER_IDLE_TTL_S"
WORKER_HARD_RSS_ENV = "LOS_WORKER_HARD_RSS_MIB"
WORKER_SOFT_RSS_ENV = "LOS_WORKER_SOFT_RSS_MIB"

DEFAULT_WORKER_IDLE_TTL_S = 180.0
DEFAULT_ML_HARD_RSS_MIB = 4096.0
DEFAULT_ML_SOFT_RSS_MIB = 3072.0
DEFAULT_META_HARD_RSS_MIB = 512.0
DEFAULT_META_SOFT_RSS_MIB = 256.0
_WORKER_POLL_S = 0.1
_WORKER_MONITOR_INTERVAL_S = 0.25
_WORKER_HANDSHAKE_TIMEOUT_S = 15.0
_MAX_WORKER_FRAME_BYTES = 10 * 1024 * 1024
_TERMINAL_SESSION_STATUSES: frozenset[str] = frozenset({
    "ended",
    "revoked",
    "closed",
    "cancelled",
    "terminated",
})

#: Per-stream budgets for one Core child's pipes (#122 RT-02). Stdout carries
#: the JSON a client receives, so it shares the response budget; stderr is
#: diagnostics only.
MAX_CORE_STDOUT_BYTES = DEFAULT_MAX_RESPONSE_BYTES
MAX_CORE_STDERR_BYTES = 1024 * 1024


def _require_private_socket_dir(sock_path: Path) -> None:
    """Refuse a broker socket outside a private directory.

    The production launcher creates the socket directory with ``mkdtemp``
    (owner-only ``0700``); the broker makes that assumption explicit before
    binding: the parent must be a real directory (never a symlink or file),
    owned by this user, granting nothing to group or others. The check is
    deliberately not a umask change, which would leak into unrelated threads.
    """
    parent = sock_path.parent
    try:
        st = os.lstat(parent)
    except OSError as exc:
        raise ValueError(
            f"study broker: socket directory is unusable: {parent}: {exc}"
        ) from exc
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(
            f"study broker: socket parent is not a directory: {parent}"
        )
    if st.st_uid != os.geteuid():
        raise ValueError(
            f"study broker: socket directory is not owned by this user: {parent}"
        )
    if st.st_mode & 0o077:
        raise ValueError(
            f"study broker: socket directory must not grant group/other "
            f"access: {parent}"
        )

ALLOWED_LOS_READ_COMMANDS = STUDY_READ_COMMANDS
ALLOWED_STUDY_COMMANDS = STUDY_COMMANDS
ALLOWED_PREFLIGHT_COMMANDS = STUDY_PREFLIGHT_COMMANDS
ALLOWED_LOS_COMMANDS = STUDY_ALLOWED_COMMANDS
SESSION_COMMANDS = _SESSION_COMMANDS
ALLOWED_CAPABILITIES = STUDY_WRITE_CAPABILITIES


def _validate_study_envelope_origin(
    *,
    channel: object,
    approval_kind: object,
    label: str,
) -> BrokerResult | None:
    """Reject app, Keeper or non-operator-approved envelopes on both study write paths.

    Study writes keep their own provenance (`operator` or `codex`): the app's
    `ui` and the Keeper's `system-task` are refused whatever the envelope
    claims (2B: the broker derives authority from its launch profile).
    """
    if not isinstance(channel, str) or not channel.strip():
        return _refuse(f"study broker: {label} requires a non-empty channel")
    if channel == "ui":
        return _refuse(f"study broker: apply this request from the LearningOS app ({label})")
    if channel == KEEPER_CHANNEL:
        return _refuse(
            f"study broker: 'system-task' is the Atlas Keeper's channel; a study "
            f"session cannot claim it ({label})"
        )
    if approval_kind != "operator-approval":
        return _refuse(
            f"study broker: {label} requires approval.kind == 'operator-approval', got {approval_kind!r}"
        )
    return None


def _validate_keeper_envelope_origin(
    *,
    channel: object,
    approval_kind: object,
    label: str,
) -> BrokerResult | None:
    """A Keeper envelope carries exactly the Keeper's provenance (2B)."""
    if channel != KEEPER_CHANNEL:
        return _refuse(
            f"study broker: a Keeper run writes only as {KEEPER_CHANNEL!r}, got {channel!r} ({label})"
        )
    if approval_kind != "operator-approval":
        return _refuse(
            f"study broker: {label} requires approval.kind == 'operator-approval', got {approval_kind!r}"
        )
    return None


ALLOWED_HOOK_EVENTS: frozenset[str] = frozenset({"session-start", "stop"})

#: Launch profiles (2B / R1): `study` is a learner session; `keeper` is a
#: confined Atlas Keeper run (ADR-024); `research` is a confined R1 observer run.
PROFILES = frozenset({"study", "keeper", "research"})


@dataclass(frozen=True)
class BrokerResult:
    """Result returned by the study broker over LOS_GATE_SOCK."""

    exit_code: int
    stdout: str
    stderr: str
    check_out_text: str | None = None
    report_out_text: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "check_out_text": self.check_out_text,
            "report_out_text": self.report_out_text,
        }


Runner = Callable[
    [list[str], Path, dict[str, str], str | None],
    tuple[int, str, str],
]


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    """Terminate an isolated Core process group (shared with the launcher)."""
    terminate_process_group(proc)


def _run_subprocess_bounded(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    stdin_data: str | None,
    *,
    timeout_s: float,
    proc_lock: threading.Lock | None = None,
    active_procs: set[subprocess.Popen[bytes]] | None = None,
    cancelled_event: threading.Event | None = None,
    max_stdout: int = MAX_CORE_STDOUT_BYTES,
    max_stderr: int = MAX_CORE_STDERR_BYTES,
) -> tuple[int, str, str]:
    """Run one Core child under a deadline *and* per-stream byte budgets.

    Output is drained as it arrives (``communicate_bounded``), so an
    oversized stdout or stderr ends the child's whole process group as soon
    as it crosses its budget, before the host has buffered it (#122 RT-02).
    """

    def _spawn() -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

    if proc_lock is not None:
        with proc_lock:
            if cancelled_event is not None and cancelled_event.is_set():
                return 2, "", "study broker: cancelled\n"
            proc = _spawn()
            if active_procs is not None:
                active_procs.add(proc)
    else:
        proc = _spawn()
    try:
        try:
            raw_out, raw_err = communicate_bounded(
                proc,
                stdin_data.encode("utf-8") if stdin_data is not None else None,
                timeout_s=timeout_s,
                max_stdout=max_stdout,
                max_stderr=max_stderr,
            )
        except subprocess.TimeoutExpired:
            _terminate_process_group(proc)
            if cancelled_event is not None and cancelled_event.is_set():
                return 2, "", "study broker: cancelled\n"
            return (
                2,
                "",
                f"study broker: core subprocess timed out after {timeout_s:g}s\n",
            )
        except OutputLimitExceeded as exc:
            _terminate_process_group(proc)
            return (
                2,
                "",
                f"study broker: core subprocess {exc.stream} exceeded {exc.limit} bytes; "
                "the command was stopped\n",
            )
        out = raw_out.decode("utf-8", errors="replace")
        err = raw_err.decode("utf-8", errors="replace")
        if cancelled_event is not None and cancelled_event.is_set():
            return 2, out, err + "study broker: cancelled\n"
        return proc.returncode, out, err
    finally:
        if proc_lock is not None and active_procs is not None:
            with proc_lock:
                active_procs.discard(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


def _read_capped_text(path: Path) -> str | None:
    """Read a broker-produced JSON text file, refusing oversized output."""
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_STUDY_JSON_BYTES:
            raise WriteRefused(
                f"study broker: output exceeds size limit "
                f"({MAX_STUDY_JSON_BYTES} bytes): {path}"
            )
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise WriteRefused(f"study broker: cannot read output {path}: {exc}") from exc


def _refuse(reason: str) -> BrokerResult:
    line = reason if reason.endswith("\n") else reason + "\n"
    return BrokerResult(exit_code=2, stdout="", stderr=line)


def _real(path: Path | str, *, cwd: Path | None = None) -> Path:
    expanded = Path(path).expanduser()
    if not expanded.is_absolute() and cwd is not None:
        expanded = cwd / expanded
    return Path(os.path.realpath(expanded))


def _matches_option(token: str, canonical: str, parser: argparse.ArgumentParser) -> bool:
    head = token.partition("=")[0]
    if head == canonical:
        return True
    if not head.startswith("--") or not canonical.startswith(head):
        return False
    matches = [opt for opt in parser._option_string_actions if opt.startswith(head)]
    return matches == [canonical]


def _rewrite_value_option(
    argv: list[str],
    canonical: str,
    parser: argparse.ArgumentParser,
    replacement: str | None,
) -> list[str]:
    """Strip (``replacement=None``) or replace a single-value flag across spellings."""
    out: list[str] = []
    idx = 0
    while idx < len(argv):
        token = argv[idx]
        if token == "--":
            out.extend(argv[idx:])
            break
        if _matches_option(token, canonical, parser):
            if "=" in token:
                if replacement is not None:
                    out.append(f"{canonical}={replacement}")
                idx += 1
                continue
            if idx + 1 >= len(argv):
                raise WriteRefused(f"missing value for {canonical}")
            if replacement is not None:
                out.extend([canonical, replacement])
            idx += 2
            continue
        out.append(token)
        idx += 1
    return out


def _parse_json_dict(raw_json: str, *, label: str) -> dict[str, object]:
    try:
        parsed = loads_strict(raw_json)
    except ValueError as exc:
        raise WriteRefused(f"study broker: invalid JSON for {label}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise WriteRefused(f"study broker: {label} must be a JSON object")
    return {str(k): v for k, v in parsed.items()}


def run_study_chat_tool(
    root: Path,
    tool: str,
    argv: list[str],
    stdin_text: str | None = None,
    *,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Run one study-chat ingress tool as the chat controller's parent side.

    Mirrors ``_run_keeper``'s handshake, but is callable by the unsandboxed
    chat controller (outside a broker launch profile). The child is started
    with ``python -I -m learning_os.adapters.study_ingress`` and carries the
    one-time handshake digest in ``LOS_STUDY_INGRESS_SHA256``; the root is
    passed explicitly so the tool acts on the caller's repository.
    """
    from learning_os.adapters import study_ingress

    python = Path(root) / ".venv" / "bin" / "python"
    executable = str(python) if python.is_file() else sys.executable
    token, digest = study_ingress.new_handshake()
    env = {
        "HOME": os.environ.get("HOME", ""),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "TMPDIR": tempfile.gettempdir(),
        "USER": os.environ.get("USER", ""),
        "LOGNAME": os.environ.get("LOGNAME", os.environ.get("USER", "")),
        study_ingress.HANDSHAKE_ENV: digest,
    }
    request = study_ingress.request_text(
        token, tool, ["--root", str(root), *argv], stdin_text,
    )
    cmd = [executable, "-I", "-m", study_ingress.MODULE]
    code, out, err = _run_subprocess_bounded(
        cmd, Path(root), env, request, timeout_s=float(timeout),
    )
    return subprocess.CompletedProcess(cmd, code, out, err)


class _DarwinProcTaskInfo(ctypes.Structure):
    _fields_ = [
        ("pti_virtual_size", ctypes.c_uint64),
        ("pti_resident_size", ctypes.c_uint64),
        ("pti_total_user", ctypes.c_uint64),
        ("pti_total_system", ctypes.c_uint64),
        ("pti_threads_user", ctypes.c_uint64),
        ("pti_threads_system", ctypes.c_uint64),
        ("pti_policy", ctypes.c_int32),
        ("pti_faults", ctypes.c_int32),
        ("pti_pageins", ctypes.c_int32),
        ("pti_cow_faults", ctypes.c_int32),
        ("pti_messages_sent", ctypes.c_int32),
        ("pti_messages_received", ctypes.c_int32),
        ("pti_syscalls_mach", ctypes.c_int32),
        ("pti_syscalls_unix", ctypes.c_int32),
        ("pti_csw", ctypes.c_int32),
        ("pti_threadnum", ctypes.c_int32),
        ("pti_numrunning", ctypes.c_int32),
        ("pti_priority", ctypes.c_int32),
    ]


_DARWIN_LIBPROC: ctypes.CDLL | None = None
if sys.platform == "darwin":
    with contextlib.suppress(OSError):
        _DARWIN_LIBPROC = ctypes.CDLL("/usr/lib/libSystem.B.dylib")


def _process_rss_mib(pid: int) -> float | None:
    """Return live resident set size in MiB for *pid* without spawning a subprocess."""
    if pid <= 0:
        return None
    if _DARWIN_LIBPROC is not None:
        info = _DarwinProcTaskInfo()
        size = ctypes.sizeof(info)
        try:
            ret = int(_DARWIN_LIBPROC.proc_pidinfo(pid, 4, 0, ctypes.byref(info), size))
        except (OSError, ValueError, TypeError):
            return None
        if ret == size:
            return float(info.pti_resident_size) / (1024.0 * 1024.0)
        return None
    statm = Path(f"/proc/{pid}/statm")
    try:
        parts = statm.read_text(encoding="ascii").split()
        if len(parts) >= 2:
            pages = int(parts[1])
            page_size = os.sysconf("SC_PAGE_SIZE")
            return float(pages * page_size) / (1024.0 * 1024.0)
    except (OSError, ValueError):
        return None
    return None


def _parse_positive_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _read_worker_line(
    proc: subprocess.Popen[bytes],
    *,
    timeout_s: float,
    max_bytes: int,
    on_tick: Callable[[], str | None] | None = None,
) -> tuple[bytes | None, str | None]:
    """Read one newline-delimited frame from ``proc.stdout`` with active polling hooks."""
    stdout = proc.stdout
    if stdout is None:
        return None, "worker stdout pipe closed"
    fd = stdout.fileno()
    deadline = time.monotonic() + timeout_s
    last_monitor = time.monotonic()
    chunks: list[bytes] = []
    total = 0
    sel = selectors.DefaultSelector()
    sel.register(fd, selectors.EVENT_READ)
    try:
        while True:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                return None, f"worker timed out after {timeout_s:g}s"
            if on_tick is not None and (now - last_monitor) >= _WORKER_MONITOR_INTERVAL_S:
                last_monitor = now
                abort_reason = on_tick()
                if abort_reason is not None:
                    return None, abort_reason
            wait_s = min(_WORKER_POLL_S, remaining)
            events = sel.select(timeout=wait_s)
            if not events:
                if on_tick is not None:
                    now_after = time.monotonic()
                    if (now_after - last_monitor) >= _WORKER_MONITOR_INTERVAL_S:
                        last_monitor = now_after
                        abort_reason = on_tick()
                        if abort_reason is not None:
                            return None, abort_reason
                if proc.poll() is not None:
                    # Drain any trailing buffered bytes before declaring EOF.
                    try:
                        tail = os.read(fd, 65536)
                    except OSError:
                        tail = b""
                    if tail:
                        nl = tail.find(b"\n")
                        if nl != -1:
                            part = tail[:nl]
                            if total + len(part) > max_bytes:
                                return None, f"worker response exceeded {max_bytes} bytes"
                            chunks.append(part)
                            return b"".join(chunks), None
                        chunks.append(tail)
                    return None, "worker exited unexpectedly"
                continue
            try:
                data = os.read(fd, 65536)
            except OSError as exc:
                return None, f"worker pipe read error: {exc}"
            if not data:
                return None, "worker exited unexpectedly"
            nl = data.find(b"\n")
            if nl != -1:
                part = data[:nl]
                if total + len(part) > max_bytes:
                    return None, f"worker response exceeded {max_bytes} bytes"
                chunks.append(part)
                return b"".join(chunks), None
            total += len(data)
            if total > max_bytes:
                return None, f"worker response exceeded {max_bytes} bytes"
            chunks.append(data)
    finally:
        sel.close()


class _StudyWorkerLane:
    """One persistent single-threaded read worker lane (``meta`` or ``ml``)."""

    def __init__(self, lane: str) -> None:
        self.lane = lane
        self.lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.proc: subprocess.Popen[bytes] | None = None
        self.last_used: float = 0.0
        self.busy: bool = False
        self.spawn_count: int = 0
        self.request_count: int = 0
        self.last_trace_id: str = ""

    def _spawn(
        self,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
    ) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

    def start(
        self,
        *,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
        handshake_payload: Mapping[str, object],
    ) -> subprocess.Popen[bytes]:
        proc = self._spawn(cmd, cwd, env)
        try:
            assert proc.stdin is not None
            wire = (json.dumps(dict(handshake_payload), ensure_ascii=False) + "\n").encode("utf-8")
            proc.stdin.write(wire)
            proc.stdin.flush()
            raw_ack, err = _read_worker_line(
                proc,
                timeout_s=_WORKER_HANDSHAKE_TIMEOUT_S,
                max_bytes=65536,
            )
            if err is not None or raw_ack is None:
                raise RuntimeError(f"worker handshake failed: {err or 'empty ack'}")
            ack = loads_strict(raw_ack.decode("utf-8", errors="replace"))
            if (
                not isinstance(ack, dict)
                or ack.get("ok") is not True
                or ack.get("lane") != self.lane
            ):
                raise RuntimeError(f"worker handshake rejected: {ack!r}")
        except BaseException:
            self._terminate_proc(proc)
            raise
        with self.state_lock:
            self.proc = proc
            self.last_used = time.monotonic()
            self.spawn_count += 1
        return proc

    @staticmethod
    def _close_pipes(proc: subprocess.Popen[bytes]) -> None:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    @classmethod
    def _terminate_proc(cls, proc: subprocess.Popen[bytes]) -> None:
        _terminate_process_group(proc)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=2.0)
        cls._close_pipes(proc)

    def kill_now(self) -> None:
        with self.state_lock:
            proc = self.proc
            self.proc = None
            self.busy = False
        if proc is not None:
            self._terminate_proc(proc)

    def shutdown_graceful(self, timeout_s: float = 1.0) -> None:
        with self.state_lock:
            proc = self.proc
            self.proc = None
            self.busy = False
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write(b'{"op":"shutdown"}\n')
                proc.stdin.flush()
                proc.wait(timeout=timeout_s)
                self._close_pipes(proc)
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        self._terminate_proc(proc)


def _cleanup_worker_lanes(
    lanes: Mapping[str, _StudyWorkerLane],
    watchdog_wake: threading.Event,
    cancelled_event: threading.Event,
) -> None:
    cancelled_event.set()
    watchdog_wake.set()
    for lane in lanes.values():
        lane.kill_now()


#: Known non-LearningOS venv/packaging .pth shims that use `import` lines in
#: standard Python installations. Even these are NEVER executed under `-I -S`
#: worker startup; any other executable `.pth` line is rejected fail-closed.
_BENIGN_SYSTEM_EXEC_PTH_NAMES: frozenset[str] = frozenset({
    "_virtualenv.pth",
    "distutils-precedence.pth",
})

#: Stdlib-only worker bootstrap executed under ``python -I -S`` so ZERO ``.pth``
#: files run during interpreter startup.  Verifies ``learning_os`` resolves
#: strictly inside ``LOS_EXPECTED_CORE_ROOT/tools/learning_os`` before importing
#: any package code.
_WORKER_BOOTSTRAP_CODE = (
    "import importlib.util, json, os, pathlib, runpy, sys; "
    "core = pathlib.Path(os.environ['LOS_EXPECTED_CORE_ROOT']).resolve(); "
    "expected_pkg = (core / 'tools' / 'learning_os').resolve(); "
    "raw_paths = os.environ.pop('LOS_WORKER_SITE_PATHS', '[]'); "
    "paths = json.loads(raw_paths); "
    "assert expected_pkg.is_dir(), f'missing expected package {expected_pkg}'; "
    "assert isinstance(paths, list) and all(isinstance(p, str) for p in paths); "
    "sys.path.extend(paths); "
    "spec = importlib.util.find_spec('learning_os'); "
    "origin = pathlib.Path(spec.origin).resolve() if (spec and spec.origin) else None; "
    "assert origin is not None and origin.parent == expected_pkg, "
    "f'worker pre-import identity mismatch: expected {expected_pkg}, got {origin}'; "
    "runpy.run_module('learning_os.adapters.study_read_worker', run_name='__main__')"
)

#: Stdlib-only subprocess bootstrap executed under ``python -I -S`` for fresh
#: Core / Keeper / Research subprocess launches (Issue 3), preventing any
#: automatic ``.pth`` startup execution while preserving exact ``sys.argv`` and
#: verifying ``learning_os`` resolves inside ``LOS_EXPECTED_CORE_ROOT``.
_SUBPROCESS_BOOTSTRAP_CODE = (
    "import importlib.util, json, os, pathlib, runpy, sys; "
    "mode, target = sys.argv[1], sys.argv[2]; "
    "core = pathlib.Path(os.environ['LOS_EXPECTED_CORE_ROOT']).resolve(); "
    "expected_pkg = (core / 'tools' / 'learning_os').resolve(); "
    "raw_paths = os.environ.pop('LOS_WORKER_SITE_PATHS', '[]'); "
    "paths = json.loads(raw_paths); "
    "assert expected_pkg.is_dir(), f'missing expected package {expected_pkg}'; "
    "assert isinstance(paths, list) and all(isinstance(p, str) for p in paths); "
    "sys.path.extend(paths); "
    "spec = importlib.util.find_spec('learning_os'); "
    "origin = pathlib.Path(spec.origin).resolve() if (spec and spec.origin) else None; "
    "assert origin is not None and origin.parent == expected_pkg, "
    "f'subprocess pre-import identity mismatch: expected {expected_pkg}, got {origin}'; "
    "sys.argv = [target, *sys.argv[3:]]; "
    "runpy.run_path(target, run_name='__main__') if mode == 'script' "
    "else runpy.run_module(target, run_name='__main__', alter_sys=True)"
)

_CODE_GEN_REFUSAL_MSG = (
    "study broker: code generation changed since broker startup; "
    "start a new broker session"
)


def _audit_site_packages_pth(
    root_site_dirs: Sequence[Path],
    *,
    expected_pkg: Path,
) -> tuple[Path | None, tuple[str, ...]]:
    """Audit ``*.pth`` files without executing them and resolve ``learning_os`` origin.

    Distinguishes adversarial executable ``.pth`` startup modifications from
    accidental path-only package misconfiguration.  Returns
    ``(resolved_learning_os_origin, ordered_verified_sys_paths)``.
    """
    ordered: list[str] = []
    seen_dirs: set[Path] = set()
    queue: list[tuple[Path, int]] = []
    for raw_dir in root_site_dirs:
        if raw_dir.is_dir():
            resolved = raw_dir.resolve()
            if resolved not in seen_dirs:
                seen_dirs.add(resolved)
                ordered.append(str(resolved))
                queue.append((resolved, 0))

    max_depth = 4
    while queue:
        site_dir, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        try:
            with os.scandir(site_dir) as scan:
                pth_files = sorted(
                    (entry for entry in scan if entry.name.endswith(".pth")),
                    key=lambda entry: entry.name,
                )
        except OSError as exc:
            raise RuntimeError(
                f"study broker: cannot scan site-packages directory {site_dir}: {exc}"
            ) from exc
        for entry in pth_files:
            pth_path = Path(entry.path)
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise RuntimeError(
                    f"study broker: unreadable .pth file {pth_path}: {exc}"
                ) from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise RuntimeError(
                    f"study broker: unsafe non-regular or symlink .pth file rejected: {pth_path}"
                )
            if stat.S_IMODE(st.st_mode) & 0o002:
                raise RuntimeError(
                    f"study broker: world-writable .pth file rejected: {pth_path}"
                )
            try:
                raw_text = pth_path.read_text(encoding="utf-8", errors="strict")
            except (OSError, UnicodeError) as exc:
                raise RuntimeError(
                    f"study broker: unreadable .pth file {pth_path}: {exc}"
                ) from exc
            for line_no, raw_line in enumerate(raw_text.splitlines(), 1):
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith(("import ", "import\t")):
                    if (
                        entry.name in _BENIGN_SYSTEM_EXEC_PTH_NAMES
                        and "learning_os" not in stripped
                    ):
                        continue
                    raise RuntimeError(
                        f"study broker: adversarial executable .pth file rejected "
                        f"({entry.name}:{line_no}): executable import statements in "
                        ".pth startup files are forbidden"
                    )
                candidate = Path(stripped)
                if not candidate.is_absolute():
                    candidate = site_dir / candidate
                if candidate.is_dir():
                    resolved_cand = candidate.resolve()
                    cand_str = str(resolved_cand)
                    if cand_str not in ordered:
                        ordered.append(cand_str)
                    if (
                        resolved_cand.name in ("site-packages", "dist-packages")
                        and resolved_cand not in seen_dirs
                    ):
                        seen_dirs.add(resolved_cand)
                        queue.append((resolved_cand, depth + 1))

    # Resolve the exact first learning_os origin under this ordered path list.
    resolved_origin: Path | None = None
    for dir_str in ordered:
        base = Path(dir_str)
        pkg_init = base / "learning_os" / "__init__.py"
        mod_file = base / "learning_os.py"
        if pkg_init.is_file():
            resolved_origin = pkg_init.resolve()
            break
        if mod_file.is_file():
            resolved_origin = mod_file.resolve()
            break
    del expected_pkg
    return resolved_origin, tuple(ordered)


def _audit_python_site_packages_and_origin(
    python_executable: Path,
    core_root: Path,
) -> tuple[Path, tuple[str, ...]] | None:
    """Verify ``python_executable`` via ``-I -S`` without executing any ``.pth`` file.

    Returns ``(resolved_learning_os_origin, verified_site_paths)`` or ``None``
    when ``core_root`` has no ``tools/learning_os`` package and no local venv.
    Raises ``RuntimeError`` fail-closed on adversarial executable ``.pth`` files
    or path-only package misconfiguration.
    """
    expected_pkg = (core_root / "tools" / "learning_os").resolve()
    if not expected_pkg.is_dir():
        if os.environ.get(EXPECTED_CORE_ROOT_ENV) or (core_root / ".venv").exists():
            raise RuntimeError(
                f"study broker: expected package directory missing ({expected_pkg}); "
                "refusing to start"
            )
        return None

    probe_code = (
        "import json, sys, sysconfig; "
        "dirs = []; "
        "[dirs.append(p) for p in (sysconfig.get_path('purelib'), sysconfig.get_path('platlib')) "
        "if isinstance(p, str) and p and p not in dirs]; "
        "sys.stdout.write(json.dumps({'site_dirs': dirs}))"
    )
    probe_env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "TMPDIR", "LANG")
        if key in os.environ
    }
    try:
        rc, out, err = _run_subprocess_bounded(
            [str(python_executable), "-I", "-S", "-c", probe_code],
            core_root,
            probe_env,
            None,
            timeout_s=15.0,
            max_stdout=65536,
            max_stderr=65536,
        )
    except OSError as exc:
        raise RuntimeError(
            f"study broker: execution identity probe failed to run "
            f"{python_executable} -I -S: {exc}"
        ) from exc
    if rc != 0:
        raise RuntimeError(
            f"study broker: execution identity probe failed (rc={rc}): "
            f"{err.strip()}"
        )
    try:
        parsed = loads_strict(out)
    except ValueError as exc:
        raise RuntimeError(
            f"study broker: execution identity probe returned invalid output: {out!r}"
        ) from exc
    raw_dirs = parsed.get("site_dirs") if isinstance(parsed, dict) else None
    if not isinstance(raw_dirs, list) or not all(isinstance(d, str) for d in raw_dirs):
        raise RuntimeError(
            f"study broker: execution identity probe returned invalid site_dirs: {raw_dirs!r}"
        )
    site_dirs = [Path(d) for d in raw_dirs]
    resolved_origin, verified_paths = _audit_site_packages_pth(
        site_dirs, expected_pkg=expected_pkg
    )
    if resolved_origin is None or resolved_origin.parent != expected_pkg:
        raise RuntimeError(
            f"study broker: execution identity mismatch (package misconfiguration) "
            f"under {python_executable} -I: expected {expected_pkg}, "
            f"resolved {resolved_origin}; refusing to start"
        )
    return resolved_origin, verified_paths


def _verify_python_learning_os_origin(
    python_executable: Path,
    core_root: Path,
) -> Path | None:
    """Verify ``python_executable`` resolves ``learning_os`` inside ``core_root/tools/learning_os``."""
    audited = _audit_python_site_packages_and_origin(python_executable, core_root)
    return audited[0] if audited is not None else None


class StudyBroker:
    """Authorizing host gateway mediating study requests over LOS_GATE_SOCK."""

    def __init__(
        self,
        core_root: Path,
        session_id: str,
        *,
        scratch_dir: Path | None = None,
        stage_root: Path | None = None,
        observations_path: str | None = None,
        python_executable: Path | None = None,
        execution_root: Path | None = None,
        runner: Runner | None = None,
        core_timeout_s: float = DEFAULT_CORE_TIMEOUT_S,
        lock_wait_s: float = DEFAULT_LOCK_WAIT_S,
        profile: str = "study",
        course: str | None = None,
        session_dedup: bool | None = None,
        dedup_reanchor_turns: int = 10,
    ) -> None:
        from learning_os.adapters import cli_parser
        from learning_os.adapters.seal_parser import build_seal_parser
        from learning_os.store.contracts.write_scopes import guard_tool_output_path
        from learning_os.store.materials.reading_cards import valid_session

        if not valid_session(session_id):
            raise ValueError(f"invalid study session UUID: {session_id!r}")
        if profile not in PROFILES:
            raise ValueError(f"unknown broker profile: {profile!r}")
        self.profile = profile
        if profile == "keeper":
            self._allowed_commands = KEEPER_ALLOWED_COMMANDS
            self._allowed_capabilities = KEEPER_WRITE_CAPABILITIES
            self._preflight_commands: dict[str, str] = {}
            self._session_commands: frozenset[str] = frozenset()
            self._validate_origin = _validate_keeper_envelope_origin
        elif profile == "research":
            self._allowed_commands = RESEARCH_ALLOWED_COMMANDS
            self._allowed_capabilities = RESEARCH_WRITE_CAPABILITIES
            self._preflight_commands = {}
            self._session_commands = frozenset({"research-capture"})
            self._validate_origin = _validate_keeper_envelope_origin
        else:
            self._allowed_commands = ALLOWED_LOS_COMMANDS
            self._allowed_capabilities = ALLOWED_CAPABILITIES
            self._preflight_commands = ALLOWED_PREFLIGHT_COMMANDS
            self._session_commands = SESSION_COMMANDS
            self._validate_origin = _validate_study_envelope_origin
        if core_timeout_s <= 0:
            raise ValueError(f"core_timeout_s must be positive, got {core_timeout_s!r}")
        self.core_root = Path(os.path.realpath(Path(core_root).resolve()))
        # Only the trusted host can bind a separate Keeper executable. Requests,
        # delegation, staging and the study fence remain bound to the data root.
        # Study workers and hooks require a single checkout.
        self.execution_root = self.core_root if execution_root is None else execution_root.resolve()
        if self.execution_root != self.core_root and profile != "keeper":
            raise ValueError("separate execution root requires the keeper profile")
        if execution_root is not None and not (self.execution_root / "tools" / "learning_os").is_dir():
            raise RuntimeError(f"study broker: expected package directory missing under {self.execution_root}")
        self.session_id = session_id
        self.scratch_dir = (
            Path(os.path.realpath(Path(scratch_dir).resolve()))
            if scratch_dir is not None
            else None
        )
        self.stage_root: Path | None = (
            guard_tool_output_path(stage_root, repo_root=self.core_root, allow_existing_dir=True).resolve()
            if stage_root is not None
            else None
        )
        if self.stage_root is not None:
            for base in (self.core_root, self.scratch_dir):
                if base is not None and (
                    self.stage_root == base or base in self.stage_root.parents
                ):
                    raise ValueError(
                        f"stage_root must sit outside study core and scratch: {self.stage_root}"
                    )
        self.observations_path = observations_path
        #: The one course whose private memory this session may see and change.
        self.course = course
        if python_executable is not None:
            self.python_executable = Path(python_executable)
        else:
            venv_py = self.execution_root / ".venv" / "bin" / "python"
            self.python_executable = venv_py if venv_py.is_file() else Path(sys.executable)
        self.core_timeout_s = float(core_timeout_s)
        if lock_wait_s <= 0:
            raise ValueError(f"lock_wait_s must be positive, got {lock_wait_s!r}")
        self.lock_wait_s = float(lock_wait_s)
        self._custom_runner = runner
        self._lock = threading.Lock()
        self._catalogue_lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._active_procs: set[subprocess.Popen[bytes]] = set()
        self._cancelled_event = threading.Event()
        self._worker_lanes: dict[str, _StudyWorkerLane] = {
            "meta": _StudyWorkerLane("meta"),
            "ml": _StudyWorkerLane("ml"),
        }
        self._watchdog_wake = threading.Event()
        self._watchdog_lock = threading.Lock()
        self._watchdog_thread: threading.Thread | None = None
        self._finalizer = weakref.finalize(
            self,
            _cleanup_worker_lanes,
            self._worker_lanes,
            self._watchdog_wake,
            self._cancelled_event,
        )
        self._generation_lock = threading.Lock()
        self._code_generation: str | None = (
            code_tree_generation(self.execution_root)
            if (self.execution_root / "tools" / "learning_os").is_dir()
            else None
        )
        self._code_generation_invalidated = False
        if self._custom_runner is None:
            _verify_python_learning_os_origin(self.python_executable, self.execution_root)
        self._los_parser = cli_parser.build_parser()
        self._seal_parser = build_seal_parser()
        # Opt-in Phase 4 in-memory session evidence deduplication (disabled by default).
        # A caller must own the display and signal compaction. Ambient flags
        # cannot establish that contract for native clients.
        enable_dedup = session_dedup is True
        self._evidence_ledger: SessionEvidenceLedger | None = (
            SessionEvidenceLedger(
                session_id=self.session_id,
                data_root=self.core_root,
                reanchor_turns=dedup_reanchor_turns,
            )
            if enable_dedup
            else None
        )
        self._dedup_call_seq = 0

    def _worker_idle_ttl_s(self) -> float:
        return _parse_positive_float_env(WORKER_IDLE_TTL_ENV, DEFAULT_WORKER_IDLE_TTL_S)

    def _worker_rss_limits_mib(self, lane_name: str) -> tuple[float, float]:
        default_hard = DEFAULT_ML_HARD_RSS_MIB if lane_name == "ml" else DEFAULT_META_HARD_RSS_MIB
        default_soft = DEFAULT_ML_SOFT_RSS_MIB if lane_name == "ml" else DEFAULT_META_SOFT_RSS_MIB
        hard = _parse_positive_float_env(WORKER_HARD_RSS_ENV, default_hard)
        soft = _parse_positive_float_env(WORKER_SOFT_RSS_ENV, default_soft)
        return max(1.0, hard), max(1.0, soft)

    def _ensure_watchdog_started(self) -> None:
        with self._watchdog_lock:
            if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
                return
            thread = threading.Thread(
                target=self._idle_watchdog_loop,
                name=f"los-worker-watchdog-{self.session_id[:8]}",
                daemon=True,
            )
            self._watchdog_thread = thread
            thread.start()

    def _idle_watchdog_loop(self) -> None:
        """Event-driven idle TTL watchdog that reaps idle workers to 0 MB RSS."""
        while not self._cancelled_event.is_set():
            self._watchdog_wake.clear()
            ttl_s = self._worker_idle_ttl_s()
            now = time.monotonic()
            min_remaining: float | None = None
            for lane in self._worker_lanes.values():
                with lane.state_lock:
                    proc = lane.proc
                    busy = lane.busy
                    last_used = lane.last_used
                if proc is None:
                    continue
                if proc.poll() is not None:
                    if lane.lock.acquire(blocking=False):
                        try:
                            lane.kill_now()
                        finally:
                            lane.lock.release()
                    continue
                if busy:
                    continue
                remaining = (last_used + ttl_s) - now
                if remaining <= 0.0:
                    if lane.lock.acquire(blocking=False):
                        try:
                            with lane.state_lock:
                                still_idle = (
                                    lane.proc is not None
                                    and not lane.busy
                                    and (lane.last_used + self._worker_idle_ttl_s()) <= time.monotonic()
                                )
                            if still_idle:
                                lane.shutdown_graceful(timeout_s=1.0)
                        finally:
                            lane.lock.release()
                else:
                    if min_remaining is None or remaining < min_remaining:
                        min_remaining = remaining
            if self._cancelled_event.is_set():
                break
            if min_remaining is None:
                self._watchdog_wake.wait()
            else:
                self._watchdog_wake.wait(timeout=max(0.02, min_remaining))

    def _terminate_all_workers(self) -> None:
        self._watchdog_wake.set()
        for lane in self._worker_lanes.values():
            lane.kill_now()

    def _session_revocation_reason(self) -> str | None:
        """Fail-closed validation of cancellation and live reading-memory session authority."""
        if self._cancelled_event.is_set():
            return "cancelled"
        if self.profile != "study":
            return None
        session_file = (
            self.core_root.parent / "reading-memory" / "sessions" / f"{self.session_id}.json"
        )
        try:
            st = os.lstat(session_file)
        except FileNotFoundError:
            return "session record missing"
        except OSError:
            return "session record unreadable"
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return "session record is not a regular file"
        if st.st_uid != os.getuid() or st.st_nlink != 1:
            return "session record ownership or link count invalid"
        if stat.S_IMODE(st.st_mode) & 0o077:
            return "session record is not owner-only"
        try:
            fd = os.open(session_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            return "session record cannot be opened"
        try:
            fst = os.fstat(fd)
            if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
                return "session record changed during read"
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 16384)
                if not chunk:
                    break
                total += len(chunk)
                if total > 1024 * 1024:
                    return "session record oversized"
                chunks.append(chunk)
        finally:
            os.close(fd)
        try:
            parsed = loads_strict(b"".join(chunks).decode("utf-8"))
        except (UnicodeError, ValueError):
            return "session record corrupt"
        if not isinstance(parsed, dict) or not parsed:
            return "session record malformed"
        if parsed.get("record") != "session":
            return "session record type invalid"
        if parsed.get("schema_version") != 1:
            return "session record schema unsupported"
        if parsed.get("session") != self.session_id:
            return "session record identity mismatch"
        started_at = parsed.get("started_at")
        last_call_at = parsed.get("last_call_at")
        has_timestamp = (
            (isinstance(started_at, str) and bool(started_at.strip()))
            or (isinstance(last_call_at, str) and bool(last_call_at.strip()))
        )
        if not has_timestamp:
            return "session record missing active timestamp"
        if parsed.get("ended_at") is not None:
            return "session ended"
        if parsed.get("revoked_at") is not None:
            return "session revoked"
        if parsed.get("revoked") is True:
            return "session revoked"
        status = parsed.get("status")
        if status is not None:
            if not isinstance(status, str) or status.strip().lower() in _TERMINAL_SESSION_STATUSES:
                return f"session {status!r}"
            if status.strip().lower() != "active":
                return f"session status {status!r} not active"
        return None

    def _check_code_generation_coherent(self) -> bool:
        """Ensure broker and all workers still share the startup code generation.

        On any change to ``tools/learning_os/**/*.py`` or CLI entrypoints,
        coherently terminate every worker lane and latch worker bypass for the
        remainder of this broker instance so mixed code generations cannot arise.
        """
        # Concurrent tree walks contend on hundreds of stat calls. Serialize
        # only the scan and latch, never lane execution or worker shutdown.
        # Every admission and dispatch still gets its own fresh observation.
        with self._generation_lock:
            if self._code_generation_invalidated:
                return False
            if self._code_generation is None:
                return True
            if code_tree_generation(self.execution_root) == self._code_generation:
                return True
            self._code_generation_invalidated = True
        self._terminate_all_workers()
        return False

    def _worker_lane_for(self, target_cmd: str, ns: argparse.Namespace) -> str | None:
        """Return ``'meta'``, ``'ml'``, or ``None`` (fresh isolated subprocess)."""
        if self.profile != "study" or self._custom_runner is not None:
            return None
        if self._code_generation_invalidated:
            return None
        if not (self.core_root / "tools" / "learning_os").is_dir():
            return None
        if os.environ.get(DISABLE_STUDY_WORKER_ENV) == "1":
            return None
        if os.environ.get("LOS_NO_CACHE") == "1":
            return None
        if self._worker_idle_ttl_s() <= 0.0:
            return None
        if getattr(ns, "as_of", None):
            return None
        if target_cmd in study_read_worker.ML_WORKER_COMMANDS:
            if target_cmd == "material-search" and study_read_worker.is_non_ml_material_search(ns):
                return "meta"
            return "ml"
        if target_cmd in study_read_worker.META_WORKER_COMMANDS:
            if target_cmd == "material-span" and (
                getattr(ns, "extract", False) is True
                or getattr(ns, "picture", False) is True
            ):
                return None
            return "meta"
        return None

    def _worker_command(self, lane_name: str) -> list[str]:
        del lane_name
        return [str(self.python_executable), "-I", "-S", "-c", _WORKER_BOOTSTRAP_CODE]

    def _per_request_worker_env(self) -> dict[str, str]:
        full = self._child_env()
        return {
            key: value
            for key, value in full.items()
            if key in study_read_worker.PER_REQUEST_ENV_KEYS
        }

    def _run_in_worker(
        self,
        lane_name: str,
        argv: list[str],
        *,
        cwd: Path,
    ) -> BrokerResult:
        """Execute one read-only command on the pinned study worker lane."""
        # Point 0: Coherent code-generation check across broker and all workers.
        if not self._check_code_generation_coherent():
            return _refuse(_CODE_GEN_REFUSAL_MSG)

        # Point 1: Pre-dispatch revocation check.
        revoked = self._session_revocation_reason()
        if revoked is not None:
            self._terminate_all_workers()
            return _refuse(f"study broker: {revoked} before dispatch")

        lane = self._worker_lanes[lane_name]
        if not lane.lock.acquire(timeout=self.lock_wait_s):
            return _refuse(
                f"study broker: busy — {lane_name} worker did not start within "
                f"{self.lock_wait_s:g}s; retry the request"
            )
        try:
            if not self._check_code_generation_coherent():
                return _refuse(_CODE_GEN_REFUSAL_MSG)

            revoked = self._session_revocation_reason()
            if revoked is not None:
                self._terminate_all_workers()
                return _refuse(f"study broker: {revoked} before dispatch")

            with lane.state_lock:
                proc = lane.proc
            if proc is not None and proc.poll() is not None:
                lane.kill_now()
                proc = None

            if proc is None:
                # Re-audit site-packages .pth files and package origin immediately
                # before every worker spawn or respawn (zero .pth execution).
                try:
                    audited = _audit_python_site_packages_and_origin(
                        self.python_executable, self.execution_root
                    )
                except RuntimeError as exc:
                    return _refuse(str(exc))
                if audited is None:
                    return _refuse(
                        "study broker: cannot verify worker package origin before spawn"
                    )
                _, verified_site_paths = audited
                token, digest = study_read_worker.new_handshake()
                spawn_env = self._child_env(
                    extra={
                        study_read_worker.HANDSHAKE_ENV: digest,
                        study_read_worker.LANE_ENV: lane_name,
                        study_read_worker.CORE_ROOT_ENV: str(self.core_root),
                        study_read_worker.SESSION_ID_ENV: self.session_id,
                        study_read_worker.PROFILE_ENV: self.profile,
                        study_read_worker.SITE_PATHS_ENV: json.dumps(list(verified_site_paths)),
                    }
                )
                handshake: dict[str, object] = {
                    "op": "handshake",
                    "token": token,
                    "lane": lane_name,
                    "core_root": str(self.core_root),
                    "session_id": self.session_id,
                    "profile": self.profile,
                    "code_generation": self._code_generation,
                }
                try:
                    proc = lane.start(
                        cmd=self._worker_command(lane_name),
                        cwd=self.core_root,
                        env=spawn_env,
                        handshake_payload=handshake,
                    )
                except Exception as exc:
                    return _refuse(f"study broker: cannot start {lane_name} worker: {exc}")
                self._ensure_watchdog_started()

            hard_rss_mib, soft_rss_mib = self._worker_rss_limits_mib(lane_name)
            with lane.state_lock:
                lane.busy = True
            try:
                assert proc.stdin is not None
                req_frame = {
                    "op": "run",
                    "argv": argv,
                    "cwd": str(cwd),
                    "env": self._per_request_worker_env(),
                }
                try:
                    proc.stdin.write(
                        (json.dumps(req_frame, ensure_ascii=False) + "\n").encode("utf-8")
                    )
                    proc.stdin.flush()
                except OSError as exc:
                    lane.kill_now()
                    return _refuse(f"study broker: {lane_name} worker pipe broken: {exc}")

                # Point 2: Active in-flight revocation, cancellation, and RSS monitoring.
                revoke_hit: list[str] = []

                def _monitor_inflight() -> str | None:
                    reason = self._session_revocation_reason()
                    if reason is not None:
                        revoke_hit.append(reason)
                        return f"{reason} during request"
                    rss = _process_rss_mib(proc.pid)
                    if rss is not None and rss > hard_rss_mib:
                        return (
                            f"{lane_name} worker exceeded hard RSS limit "
                            f"({rss:.1f} MiB > {hard_rss_mib:g} MiB)"
                        )
                    return None

                raw_reply, read_err = _read_worker_line(
                    proc,
                    timeout_s=self.core_timeout_s,
                    max_bytes=_MAX_WORKER_FRAME_BYTES,
                    on_tick=_monitor_inflight,
                )
                if read_err is not None or raw_reply is None:
                    if revoke_hit:
                        self._terminate_all_workers()
                    else:
                        lane.kill_now()
                    return _refuse(f"study broker: {read_err or 'worker returned no reply'}")

                try:
                    reply = loads_strict(raw_reply.decode("utf-8", errors="replace"))
                except ValueError as exc:
                    lane.kill_now()
                    return _refuse(f"study broker: malformed {lane_name} worker reply: {exc}")
                if not isinstance(reply, dict) or reply.get("ok") is not True:
                    if isinstance(reply, dict) and reply.get("code_generation_changed") is True:
                        self._code_generation_invalidated = True
                        self._terminate_all_workers()
                        return _refuse(_CODE_GEN_REFUSAL_MSG)
                    lane.kill_now()
                    err_msg = (
                        str(reply.get("error"))
                        if isinstance(reply, dict) and reply.get("error")
                        else "invalid worker reply"
                    )
                    return _refuse(f"study broker: {lane_name} worker error: {err_msg}")

                exit_code_obj = reply.get("exit_code")
                out_obj = reply.get("stdout")
                err_obj = reply.get("stderr")
                overflow_obj = reply.get("overflow")
                exit_code = int(exit_code_obj) if isinstance(exit_code_obj, int) else 2
                out_text = out_obj if isinstance(out_obj, str) else ""
                err_text = err_obj if isinstance(err_obj, str) else ""

                with lane.state_lock:
                    lane.last_used = time.monotonic()
                    lane.request_count += 1
                    trace_val = reply.get("trace_id")
                    lane.last_trace_id = trace_val if isinstance(trace_val, str) else ""
                    lane.busy = False
                self._watchdog_wake.set()

                if overflow_obj is not None:
                    lane.kill_now()
                else:
                    post_rss = _process_rss_mib(proc.pid)
                    if post_rss is not None and post_rss > soft_rss_mib:
                        lane.shutdown_graceful(timeout_s=1.0)
            finally:
                with lane.state_lock:
                    lane.busy = False
                self._watchdog_wake.set()
        finally:
            lane.lock.release()

        # Point 3: Pre-delivery revalidation gate before returning response.
        revoked_after = self._session_revocation_reason()
        if revoked_after is not None:
            self._terminate_all_workers()
            return _refuse(f"study broker: {revoked_after} before response delivery")

        return BrokerResult(exit_code=exit_code, stdout=out_text, stderr=err_text)

    def cancel(self) -> None:
        """Terminate any active Core child and worker process groups without acquiring _lock."""
        with self._proc_lock:
            self._cancelled_event.set()
            procs = list(self._active_procs)
        self._watchdog_wake.set()
        for proc in procs:
            _terminate_process_group(proc)
        for lane in self._worker_lanes.values():
            lane.kill_now()

    def close(self) -> None:
        """Cancel active children/workers and join the idle watchdog thread cleanly."""
        self.cancel()
        if self._evidence_ledger is not None:
            self._evidence_ledger.clear()
        with self._watchdog_lock:
            thread = self._watchdog_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    @property
    def evidence_ledger(self) -> SessionEvidenceLedger | None:
        """Active in-memory session evidence ledger when ``session_dedup`` is enabled."""
        return self._evidence_ledger

    def notify_context_compaction(self) -> int:
        """Invalidate all session-dedup references after client context compaction."""
        if self._evidence_ledger is None:
            return 0
        return self._evidence_ledger.on_compaction()

    def _apply_session_dedup(
        self,
        command: str,
        result: BrokerResult,
        *,
        bypass_dedup: bool = False,
        max_chars: int | None = None,
    ) -> BrokerResult:
        if (
            self._evidence_ledger is None
            or result.exit_code != 0
            or command not in {"material-search", "material-card", "material-cards", "note-read", "dossier"}
            or not result.stdout.lstrip().startswith("{")
        ):
            return result
        with self._lock:
            self._dedup_call_seq += 1
            cid = f"C{self._dedup_call_seq:02d}"
        outcome = self._evidence_ledger.apply_to_json_text(
            call_id=cid,
            command=command,
            raw_json_text=result.stdout,
            max_chars=max_chars,
            bypass_dedup=bypass_dedup or os.environ.get("LOS_NO_DEDUP") == "1",
        )
        if outcome is None:
            return result
        return BrokerResult(
            exit_code=result.exit_code,
            stdout=outcome.displayed_text + "\n",
            stderr=result.stderr,
            check_out_text=result.check_out_text,
            report_out_text=result.report_out_text,
        )

    def _stage_base(self) -> str | None:
        if self.stage_root is not None:
            self.stage_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            return str(self.stage_root)
        default_tmp = Path(os.path.realpath(tempfile.gettempdir()))
        for base in (self.core_root, self.scratch_dir):
            if base is not None and is_within(default_tmp, base):
                from learning_os.store.contracts.write_scopes import guard_tool_output_path

                return str(guard_tool_output_path("/tmp", allow_existing_dir=True).resolve())
        return None

    def _validate_cwd(self, raw_cwd: object) -> Path:
        if raw_cwd is None:
            return self.core_root
        if not isinstance(raw_cwd, str) or not raw_cwd.strip():
            raise WriteRefused("study broker: invalid client cwd")
        try:
            resolved = Path(os.path.realpath(raw_cwd))
        except (RuntimeError, ValueError, OSError) as exc:
            raise WriteRefused(f"study broker: cannot resolve cwd {raw_cwd!r}: {exc}") from exc
        if not resolved.is_dir():
            raise WriteRefused(f"study broker: client cwd does not exist: {resolved}")
        for closed in protected_read_targets(self.core_root):
            if is_within(resolved, closed):
                raise WriteRefused(
                    f"study broker: client cwd inside protected tree: {resolved}"
                )
        return resolved

    # The Core child gets an explicit environment, not the host's whole
    # environment: POSIX/runtime basics plus LearningOS's own LOS_* inputs
    # (minus the broker-only gate socket and staged manifest, set below).
    _CHILD_ENV_EXACT: frozenset[str] = frozenset({
        "PATH", "HOME", "LANG", "LANGUAGE", "TMPDIR", "USER", "LOGNAME",
        "SHELL", "TERM", "TZ",
    })
    _CHILD_ENV_PREFIXES: tuple[str, ...] = ("LC_", "LOS_")

    def _child_env(self, *, extra: dict[str, str] | None = None) -> dict[str, str]:
        from learning_os.adapters import keeper_ingress, research_ingress, study_ingress

        env = {
            key: value
            for key, value in os.environ.items()
            if key in self._CHILD_ENV_EXACT
            or key.startswith(self._CHILD_ENV_PREFIXES)
        }
        env.pop(GATE_SOCK_ENV, None)
        env.pop(STUDY_STAGED_MANIFEST_ENV, None)
        # Only per-call ingress helpers set handshake env vars.
        env.pop(keeper_ingress.HANDSHAKE_ENV, None)
        env.pop(research_ingress.HANDSHAKE_ENV, None)
        env.pop(study_ingress.HANDSHAKE_ENV, None)
        for obs_key in [k for k in env if k.startswith("LOS_OBSERVATIONS")]:
            env.pop(obs_key, None)
        env["LOS_SESSION_ID"] = self.session_id
        env["LOS_BROKER_PROFILE"] = self.profile
        if self.course is not None:
            env["LOS_STUDY_SCOPE_COURSE"] = self.course
        env[EXPECTED_CORE_ROOT_ENV] = str(self.execution_root)
        env[STUDY_FENCE_CORE_ENV] = str(self.core_root)
        if self.scratch_dir is not None:
            env[STUDY_FENCE_SCRATCH_ENV] = str(self.scratch_dir)
        else:
            env.pop(STUDY_FENCE_SCRATCH_ENV, None)
        if self.observations_path is not None:
            env["LOS_OBSERVATIONS"] = self.observations_path
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        if extra:
            env.update(extra)
        return env

    def _prepare_hardened_python_cmd(
        self,
        mode: str,
        target: str,
        argv: list[str],
        extra_env: dict[str, str] | None,
    ) -> tuple[list[str], dict[str, str] | None] | BrokerResult:
        """Audit ``*.pth`` files and wrap real subprocesses under ``python -I -S``."""
        if self._custom_runner is not None:
            if mode == "script":
                return [str(self.python_executable), "-I", target, *argv], extra_env
            return [str(self.python_executable), "-I", "-m", target, *argv], extra_env
        try:
            audited = _audit_python_site_packages_and_origin(
                self.python_executable, self.execution_root
            )
        except RuntimeError as exc:
            return _refuse(str(exc))
        if audited is None:
            if self.profile == "keeper" or self._code_generation is not None:
                return _refuse("study broker: expected package directory missing before dispatch")
            if mode == "script":
                return [str(self.python_executable), "-I", target, *argv], extra_env
            return [str(self.python_executable), "-I", "-m", target, *argv], extra_env
        _, verified_site_paths = audited
        merged_env = dict(extra_env or {})
        merged_env[study_read_worker.SITE_PATHS_ENV] = json.dumps(list(verified_site_paths))
        cmd = [
            str(self.python_executable),
            "-I",
            "-S",
            "-c",
            _SUBPROCESS_BOOTSTRAP_CODE,
            mode,
            target,
            *argv,
        ]
        return cmd, merged_env

    def _run_core(
        self,
        script: Path,
        argv: list[str],
        *,
        cwd: Path,
        stdin_data: str | None = None,
        extra_env: dict[str, str] | None = None,
        catalogue: bool = False,
    ) -> BrokerResult:
        prepared = self._prepare_hardened_python_cmd("script", str(script), argv, extra_env)
        if isinstance(prepared, BrokerResult):
            return prepared
        cmd, merged_env = prepared
        return self._run_command(
            cmd, cwd=cwd, stdin_data=stdin_data, extra_env=merged_env, catalogue=catalogue
        )

    def _run_keeper(
        self,
        tool: str,
        argv: list[str],
        *,
        cwd: Path,
        stdin_data: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> BrokerResult:
        """Run one Keeper write through the broker-internal ingress (2B)."""
        from learning_os.adapters import keeper_ingress

        token, digest = keeper_ingress.new_handshake()
        prepared = self._prepare_hardened_python_cmd(
            "module",
            keeper_ingress.MODULE,
            [],
            {**(extra_env or {}), keeper_ingress.HANDSHAKE_ENV: digest},
        )
        if isinstance(prepared, BrokerResult):
            return prepared
        cmd, merged_env = prepared
        return self._run_command(
            cmd,
            cwd=cwd,
            stdin_data=keeper_ingress.request_text(token, tool, argv, stdin_data),
            extra_env=merged_env,
        )

    def _run_research(
        self,
        argv: list[str],
        *,
        cwd: Path,
        stdin_data: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> BrokerResult:
        """Run one research operation through the confined research ingress (R1-F01)."""
        from learning_os.adapters import research_ingress

        token, digest = research_ingress.new_handshake()
        prepared = self._prepare_hardened_python_cmd(
            "module",
            research_ingress.MODULE,
            [],
            {**(extra_env or {}), research_ingress.HANDSHAKE_ENV: digest},
        )
        if isinstance(prepared, BrokerResult):
            return prepared
        cmd, merged_env = prepared
        return self._run_command(
            cmd,
            cwd=cwd,
            stdin_data=research_ingress.request_text(
                token, argv, stdin_data, session_id=self.session_id
            ),
            extra_env=merged_env,
        )

    def _run_command(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        stdin_data: str | None,
        extra_env: dict[str, str] | None,
        catalogue: bool = False,
    ) -> BrokerResult:
        env = self._child_env(extra=extra_env)
        # Only the parser-admitted parallel-safe capabilities.read bypasses
        # the serialized study lane. Both lanes retain cancellation and bounds.
        lock = self._catalogue_lock if catalogue else self._lock
        if not lock.acquire(timeout=self.lock_wait_s):
            return _refuse(
                f"study broker: busy — core request did not start within "
                f"{self.lock_wait_s:g}s; retry the request"
            )
        try:
            if self._custom_runner is not None:
                if self._cancelled_event.is_set():
                    return _refuse("study broker: cancelled")
                code, out, err = self._custom_runner(cmd, cwd, env, stdin_data)
            else:
                code, out, err = _run_subprocess_bounded(
                    cmd,
                    cwd,
                    env,
                    stdin_data,
                    timeout_s=self.core_timeout_s,
                    proc_lock=self._proc_lock,
                    active_procs=self._active_procs,
                    cancelled_event=self._cancelled_event,
                )
        finally:
            lock.release()
        return BrokerResult(exit_code=code, stdout=out, stderr=err)

    def _check_root_flag(self, raw_root: object, *, cwd: Path) -> None:
        if raw_root is None:
            return
        if not isinstance(raw_root, str):
            raise WriteRefused("study broker: invalid --root")
        try:
            resolved = _real(raw_root, cwd=cwd)
        except (RuntimeError, ValueError, OSError) as exc:
            raise WriteRefused(f"study broker: cannot resolve --root {raw_root!r}: {exc}") from exc
        if resolved != self.core_root:
            raise WriteRefused(
                f"study broker: --root must match study core root ({self.core_root}), got {resolved}"
            )

    def _handle_los(self, req: dict[str, object]) -> BrokerResult:
        raw_argv = req.get("argv")
        if not isinstance(raw_argv, list) or not all(isinstance(x, str) for x in raw_argv):
            return _refuse("study broker: argv must be a list of strings")
        argv = list(raw_argv)
        stdin_text = req.get("stdin_text")
        if stdin_text is not None and not isinstance(stdin_text, str):
            return _refuse("study broker: stdin_text must be a string")
        try:
            cwd = self._validate_cwd(req.get("cwd"))
            idx, subcmd = _find_subcommand(argv, self._los_parser)
            if subcmd is None:
                from learning_os.adapters import cli_parser

                ns, code, out, err = _parse_quiet(self._los_parser, argv)
                if code == 0:
                    return BrokerResult(exit_code=0, stdout=cli_parser.agent_help(self._allowed_commands), stderr=err)
                return _refuse(err or "study broker: missing or invalid los subcommand")
            assert idx is not None
            if subcmd == "ui-capability":
                return _refuse("study broker: apply this request from the LearningOS app")
            if subcmd not in self._allowed_commands:
                hint = ""
                if subcmd == "session-end":
                    hint = (
                        " (seal_envelope.py --submit already validates canonical "
                        "writes; commit or run .venv/bin/python tools/los.py session-end "
                        "outside study mode)"
                    )
                return _refuse(
                    f"study broker: command {subcmd!r} is not allowed in {self.profile} mode{hint}"
                )
            rewritten = list(argv)
            target_cmd = subcmd
            ns = None
            code = None
            out = ""
            err = ""
            probe_err = ""
            if subcmd == "material-span" and self.profile == "study":
                # Private reading memory belongs to learner study sessions
                # (ADR-021); a Keeper run quotes through the plain read.
                probe = list(argv)
                probe[idx] = "material-study-span"
                probe_ns, probe_code, probe_out, probe_err = _parse_quiet(
                    self._los_parser, probe
                )
                if probe_ns is not None and getattr(probe_ns, "extract", False) is True:
                    rewritten = probe
                    target_cmd = "material-study-span"
                    ns, code, out, err = probe_ns, probe_code, probe_out, probe_err
            if ns is None:
                ns, code, out, err = _parse_quiet(self._los_parser, rewritten)
            if ns is None:
                if code == 0:
                    return BrokerResult(exit_code=0, stdout=out, stderr=err)
                return _refuse(err or f"study broker: invalid arguments for {target_cmd}")
            # Neither the research observer nor private claim/draft inspection
            # belongs to ordinary study. Check the same parser namespace used
            # by Core, including repeated, comma-separated and = options.
            if self.profile == "study" and target_cmd == "research-context":
                if ns._operation != "research.context" or ns.include != ["claims"]:
                    return _refuse("study broker: only research-context --include claims is allowed in study mode")
            if self.profile == "study" and target_cmd == "claim-check":
                if (ns._operation != "claim.check" or not re.fullmatch(r"note-[a-z0-9]+(?:-[a-z0-9]+)*", ns.note or "")
                        or ns.draft or ns.draft_sha256 or ns.workspace or ns.cards or ns.session
                        or ns.advisory_stance or ns.editions):
                    return _refuse("study broker: this scope is not allowed in study mode. Use claim-check --note NOTE")
            if self.profile == "study" and target_cmd == "material-span" and getattr(ns, "extract", False) is True:
                return _refuse(
                    probe_err or "study broker: invalid arguments for material-study-span"
                )
            self._check_root_flag(getattr(ns, "root", None), cwd=cwd)
            if getattr(ns, "root", None) is None:
                rewritten = ["--root", str(self.core_root), *rewritten]
            given_session = getattr(ns, "session", None)
            if (given_session is not None and self.profile != "study"
                    and target_cmd not in self._session_commands):
                return _refuse("study broker: reading-memory sessions are only available in study mode")
            if getattr(ns, "explore", None) is not None and self.profile != "study":
                return _refuse("study broker: --explore memory is only available in study mode")
            if given_session is not None and given_session != self.session_id:
                return _refuse(
                    f"study broker: --session cannot differ from active session {self.session_id}"
                )
            if target_cmd in self._session_commands and given_session is None:
                # Keep the broker-owned option ahead of a literal query
                # separator. Anything following -- belongs to the query.
                pos = rewritten.index("--") if "--" in rewritten else len(rewritten)
                rewritten[pos:pos] = ["--session", self.session_id]

            child_stdin: str | None = None
            if target_cmd == "capability":
                cap_name = getattr(ns, "name", None)
                if not isinstance(cap_name, str) or cap_name not in self._allowed_capabilities:
                    return _refuse(
                        f"study broker: capability {cap_name!r} is not allowed in {self.profile} mode"
                    )
                pfile = getattr(ns, "payload_file", None)
                if not isinstance(pfile, str) or not pfile:
                    return _refuse("study broker: capability requires --payload-file")
                if pfile == "-":
                    if stdin_text is None:
                        return _refuse("study broker: --payload-file - requires envelope input")
                    raw_env = stdin_text
                else:
                    raw_env = read_study_json_file(
                        pfile,
                        core_root=self.core_root,
                        scratch_dir=self.scratch_dir,
                        cwd=cwd,
                        label="--payload-file",
                    )
                    rewritten = _rewrite_value_option(
                        rewritten, "--payload-file", self._los_parser, "-"
                    )
                env_dict = _parse_json_dict(raw_env, label="capability envelope")
                env_cap = env_dict.get("capability")
                if env_cap != cap_name or env_cap not in self._allowed_capabilities:
                    return _refuse(
                        f"study broker: envelope capability {env_cap!r} does not match allowed {cap_name!r}"
                    )
                env_session = env_dict.get("session_id")
                if env_session is not None and env_session != self.session_id:
                    return _refuse(
                        "study broker: envelope session_id cannot differ from active study session"
                    )
                approval_obj = env_dict.get("approval")
                origin_refusal = self._validate_origin(
                    channel=env_dict.get("channel"),
                    approval_kind=(
                        approval_obj.get("kind") if isinstance(approval_obj, dict) else None
                    ),
                    label="capability envelope",
                )
                if origin_refusal is not None:
                    return origin_refusal
                with tempfile.TemporaryDirectory(
                    prefix="los-req-", dir=self._stage_base(),
                ) as stage_tmp:
                    stage_dir = Path(os.path.realpath(stage_tmp))
                    stager = RequestInputStager(
                        core_root=self.core_root,
                        scratch_dir=self.scratch_dir,
                        cwd=cwd,
                        stage_dir=stage_dir,
                    )
                    stager.stage_payload_paths(env_dict.get("payload"))
                    manifest_env = stager.manifest_env()
                    if self.profile == "keeper":
                        return self._run_keeper(
                            "capability",
                            rewritten,
                            cwd=cwd,
                            stdin_data=raw_env,
                            extra_env=manifest_env or None,
                        )
                    return self._run_core(
                        self.execution_root / "tools" / "los.py",
                        rewritten,
                        cwd=cwd,
                        stdin_data=raw_env,
                        extra_env=manifest_env or None,
                    )
            elif target_cmd in self._preflight_commands:
                # Preflights are strictly read-only diagnostics (`--check`), so they stay
                # decoupled from `ALLOWED_CAPABILITIES` (e.g. `unit-plan-revise --check`
                # supports `--report-out` mediation even though canonical plan writes refuse).
                if getattr(ns, "check", False) is not True:
                    return _refuse(
                        f"study broker: {target_cmd!r} is only permitted with --check preflight"
                    )
                if getattr(ns, "approve", False) or getattr(
                    ns, "apply_reviewed_sha256", None
                ) is not None:
                    return _refuse(
                        f"study broker: {target_cmd!r} preflight refuses apply/approve flags"
                    )
                report_out = getattr(ns, "report_out", None)
                anchored_report_out: Path | None = None
                if isinstance(report_out, str):
                    draft_val = getattr(ns, "file", None)
                    anchored_report_out = check_study_new_output_path(
                        report_out,
                        core_root=self.core_root,
                        scratch_dir=self.scratch_dir,
                        cwd=cwd,
                        label="--report-out",
                        draft_path=draft_val if isinstance(draft_val, str) else None,
                    )
                with tempfile.TemporaryDirectory(
                    prefix="los-req-", dir=self._stage_base(),
                ) as stage_tmp:
                    stage_dir = Path(os.path.realpath(stage_tmp))
                    stager = RequestInputStager(
                        core_root=self.core_root,
                        scratch_dir=self.scratch_dir,
                        cwd=cwd,
                        stage_dir=stage_dir,
                    )
                    for attr in ("file", "review_report"):
                        val = getattr(ns, attr, None)
                        if isinstance(val, str):
                            stager.stage_path(
                                val,
                                label=f"--{attr.replace('_', '-')}",
                                allow_core=True,
                            )
                    rec = getattr(ns, "record", None)
                    if rec is not None:
                        stager.stage_payload_paths(rec)
                    manifest_env = stager.manifest_env()

                    host_report: Path | None = None
                    if anchored_report_out is not None:
                        host_report = stage_dir / "report.json"
                        rewritten = _rewrite_value_option(
                            rewritten,
                            "--report-out",
                            self._los_parser,
                            str(host_report),
                        )
                    res = self._run_core(
                        self.execution_root / "tools" / "los.py",
                        rewritten,
                        cwd=cwd,
                        stdin_data=child_stdin,
                        extra_env=manifest_env or None,
                    )
                    if host_report is None:
                        return res
                    report_out_text = _read_capped_text(host_report)
                    stdout_text = res.stdout
                    if report_out_text is not None and anchored_report_out is not None:
                        stdout_text = _rewrite_saved_report_stdout(
                            stdout_text,
                            client_report_path=anchored_report_out,
                        )
                    return BrokerResult(
                        exit_code=res.exit_code,
                        stdout=stdout_text,
                        stderr=res.stderr,
                        report_out_text=report_out_text,
                    )
        except WriteRefused as exc:
            return _refuse(str(exc))

        if self.profile == "research" and target_cmd in RESEARCH_INGRESS_COMMANDS:
            if target_cmd == "research-capture":
                if getattr(ns, "record_json", None) == "-":
                    if stdin_text is None:
                        return _refuse("study broker: --record-json - requires draft JSON input")
                    child_stdin = stdin_text
                draft_val = getattr(ns, "draft", None)
                if isinstance(draft_val, str):
                    with tempfile.TemporaryDirectory(
                        prefix="los-req-", dir=self._stage_base(),
                    ) as stage_tmp:
                        stage_dir = Path(os.path.realpath(stage_tmp))
                        stager = RequestInputStager(
                            core_root=self.core_root,
                            scratch_dir=self.scratch_dir,
                            cwd=cwd,
                            stage_dir=stage_dir,
                        )
                        try:
                            stager.stage_path(
                                draft_val, label="--draft", allow_core=True
                            )
                        except WriteRefused as exc:
                            return _refuse(str(exc))
                        manifest_env = stager.manifest_env()
                        return self._run_research(
                            rewritten,
                            cwd=cwd,
                            stdin_data=child_stdin,
                            extra_env=manifest_env or None,
                        )
            return self._run_research(
                rewritten,
                cwd=cwd,
                stdin_data=child_stdin,
            )

        bypass_dedup = bool(req.get("bypass_dedup", False))
        max_chars_raw = req.get("max_chars")
        max_chars = (
            max_chars_raw
            if isinstance(max_chars_raw, int) and not isinstance(max_chars_raw, bool) and max_chars_raw > 0
            else None
        )
        if child_stdin is None:
            worker_lane = self._worker_lane_for(target_cmd, ns)
            if worker_lane is not None:
                res = self._run_in_worker(worker_lane, rewritten, cwd=cwd)
                return self._apply_session_dedup(
                    target_cmd, res, bypass_dedup=bypass_dedup, max_chars=max_chars,
                )

        if target_cmd == "capabilities":
            return self._run_core(
                self.execution_root / "tools" / "los.py",
                rewritten,
                cwd=cwd,
                stdin_data=None,
                catalogue=True,
            )
        res = self._run_core(
            self.execution_root / "tools" / "los.py",
            rewritten,
            cwd=cwd,
            stdin_data=child_stdin,
        )
        return self._apply_session_dedup(
            target_cmd, res, bypass_dedup=bypass_dedup, max_chars=max_chars,
        )

    def _handle_seal(self, req: dict[str, object]) -> BrokerResult:
        if self.profile == "research":
            return _refuse("study broker: seal_envelope is not allowed in research mode")
        raw_argv = req.get("argv")
        if not isinstance(raw_argv, list) or not all(isinstance(x, str) for x in raw_argv):
            return _refuse("study broker: argv must be a list of strings")
        argv = list(raw_argv)
        guards_from_text = req.get("guards_from_text")
        if guards_from_text is not None and not isinstance(guards_from_text, str):
            return _refuse("study broker: guards_from_text must be a string")
        payload_at_text = req.get("payload_at_text")
        if payload_at_text is not None and not isinstance(payload_at_text, str):
            return _refuse("study broker: payload_at_text must be a string")
        try:
            cwd = self._validate_cwd(req.get("cwd"))
            ns, code, out, err = _parse_quiet(self._seal_parser, argv)
            if ns is None:
                if code == 0:
                    return BrokerResult(exit_code=0, stdout=out, stderr=err)
                return _refuse(err or "study broker: invalid seal_envelope arguments")
            self._check_root_flag(ns.root, cwd=cwd)
            if ns.session_id is not None:
                stripped = ns.session_id.strip() if isinstance(ns.session_id, str) else ""
                if stripped != self.session_id:
                    return _refuse(
                        f"study broker: --session-id cannot differ from active session {self.session_id}"
                    )
            if self.profile == "keeper":
                # The broker stamps the Keeper's provenance from its launch
                # profile (2B): a caller may omit both flags or repeat these
                # exact values, and any other claim is refused.
                for flag, wanted, value in (
                    ("--channel", KEEPER_CHANNEL, getattr(ns, "channel", None)),
                    ("--approval-kind", "operator-approval", getattr(ns, "approval_kind", None)),
                ):
                    given = any(_matches_option(token, flag, self._seal_parser) for token in argv)
                    if given and value != wanted:
                        return _refuse(
                            f"study broker: a Keeper run seals {flag} {wanted} only, got {value!r}"
                        )
                rewritten = list(argv)
                for flag in ("--channel", "--approval-kind"):
                    rewritten = _rewrite_value_option(rewritten, flag, self._seal_parser, None)
                rewritten.extend(["--channel", KEEPER_CHANNEL,
                                  "--approval-kind", "operator-approval"])
            else:
                origin_refusal = self._validate_origin(
                    channel=getattr(ns, "channel", None),
                    approval_kind=getattr(ns, "approval_kind", None),
                    label="seal_envelope",
                )
                if origin_refusal is not None:
                    return origin_refusal
                rewritten = list(argv)
            if ns.root is None:
                rewritten = ["--root", str(self.core_root), *rewritten]
            if ns.out is not None:
                check_study_path(
                    ns.out,
                    core_root=self.core_root,
                    scratch_dir=self.scratch_dir,
                    cwd=cwd,
                    label="--out",
                    allow_core=False,
                )
                rewritten = _rewrite_value_option(
                    rewritten, "--out", self._seal_parser, None
                )

            if ns.check_out is not None:
                check_study_path(
                    ns.check_out,
                    core_root=self.core_root,
                    scratch_dir=self.scratch_dir,
                    cwd=cwd,
                    label="--check-out",
                    allow_core=False,
                )

            with tempfile.TemporaryDirectory(
                prefix="seal-req-", dir=self._stage_base(),
            ) as stage_tmp:
                stage_dir = Path(os.path.realpath(stage_tmp))
                stager = RequestInputStager(
                    core_root=self.core_root,
                    scratch_dir=self.scratch_dir,
                    cwd=cwd,
                    stage_dir=stage_dir,
                )

                record_cap: str | None = None
                child_stdin: str | None = None
                extra_env: dict[str, str] = {}
                if ns.guards_from is not None:
                    from learning_os.adapters.seal_parser import (
                        SEAL_GUARDS_STDIN_ENV,
                        normalize_check_record,
                    )

                    raw_guards = (
                        guards_from_text
                        if guards_from_text is not None
                        else read_study_json_file(
                            ns.guards_from,
                            core_root=self.core_root,
                            scratch_dir=self.scratch_dir,
                            cwd=cwd,
                            label="--guards-from",
                        )
                    )
                    normalized = normalize_check_record(
                        _parse_json_dict(raw_guards, label="--guards-from record")
                    )
                    if not isinstance(normalized, dict):
                        return _refuse("study broker: invalid --guards-from record")
                    rec_cap_obj = normalized.get("capability")
                    if not isinstance(rec_cap_obj, str) or rec_cap_obj not in self._allowed_capabilities:
                        return _refuse(
                            f"study broker: --guards-from capability {rec_cap_obj!r} is not allowed"
                        )
                    record_cap = rec_cap_obj
                    stager.stage_payload_paths(normalized.get("payload"))
                    rewritten = _rewrite_value_option(
                        rewritten, "--guards-from", self._seal_parser, "-"
                    )
                    child_stdin = raw_guards
                    extra_env[SEAL_GUARDS_STDIN_ENV] = "1"

                effective_cap = ns.capability or record_cap
                if not isinstance(effective_cap, str) or effective_cap not in self._allowed_capabilities:
                    return _refuse(
                        f"study broker: capability {effective_cap!r} is not allowed in {self.profile} mode"
                    )

                if ns.payload is not None:
                    if ns.payload.startswith("@"):
                        raw_payload = (
                            payload_at_text
                            if payload_at_text is not None
                            else read_study_json_file(
                                ns.payload[1:],
                                core_root=self.core_root,
                                scratch_dir=self.scratch_dir,
                                cwd=cwd,
                                label="--payload @PATH",
                            )
                        )
                    else:
                        raw_payload = ns.payload
                    payload_obj = _parse_json_dict(raw_payload, label="--payload")
                    stager.stage_payload_paths(payload_obj)
                    # Never expand payload JSON into a subprocess argument
                    # (E2BIG on large payloads): stage it host-only and pass
                    # an @PATH the host child reads back.
                    staged_payload = stage_dir / "payload.json"
                    pfd = os.open(
                        staged_payload,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o400,
                    )
                    with os.fdopen(pfd, "w", encoding="utf-8") as phandle:
                        phandle.write(raw_payload)
                    rewritten = _rewrite_value_option(
                        rewritten, "--payload", self._seal_parser,
                        f"@{staged_payload}",
                    )

                extra_env.update(stager.manifest_env())
                run_env = extra_env or None

                if ns.check_out is not None:
                    check_target = stage_dir / "check.json"
                    run_argv = _rewrite_value_option(
                        rewritten, "--check-out", self._seal_parser, str(check_target)
                    )
                    res = self._run_seal(run_argv, cwd=cwd, stdin_data=child_stdin,
                                         extra_env=run_env)
                    captured = _read_capped_text(check_target)
                    return BrokerResult(
                        exit_code=res.exit_code,
                        stdout=res.stdout,
                        stderr=res.stderr,
                        check_out_text=captured,
                    )

                return self._run_seal(rewritten, cwd=cwd, stdin_data=child_stdin,
                                      extra_env=run_env)
        except WriteRefused as exc:
            return _refuse(str(exc))

    def _run_seal(
        self,
        argv: list[str],
        *,
        cwd: Path,
        stdin_data: str | None,
        extra_env: dict[str, str] | None,
    ) -> BrokerResult:
        if self.profile == "keeper":
            return self._run_keeper("seal", argv, cwd=cwd, stdin_data=stdin_data,
                                    extra_env=extra_env)
        return self._run_core(
            self.execution_root / "tools" / "seal_envelope.py",
            argv,
            cwd=cwd,
            stdin_data=stdin_data,
            extra_env=extra_env,
        )

    def _handle_study_hook(self, req: dict[str, object]) -> BrokerResult:
        event = req.get("event")
        if not isinstance(event, str) or event not in ALLOWED_HOOK_EVENTS:
            return _refuse(f"study broker: hook event {event!r} is not allowed")
        hook_payload = json.dumps({
            "session_id": self.session_id,
            "stop_hook_active": bool(req.get("stop_hook_active", False)),
        })
        return self._run_core(
            self.core_root / "tools" / "study_hooks.py",
            [event],
            cwd=self.core_root,
            stdin_data=hook_payload,
        )

    def handle_request(self, req: dict[str, object]) -> BrokerResult:
        """Validate and execute one study broker request."""
        if self._custom_runner is None and not self._check_code_generation_coherent():
            return _refuse(_CODE_GEN_REFUSAL_MSG)
        tool = req.get("tool")
        if tool == "reopen" and self._evidence_ledger is not None:
            call_id, pin = req.get("call_id"), req.get("sha256")
            if isinstance(call_id, str) and isinstance(pin, str):
                encoded = self._evidence_ledger.reopen(call_id, pin)
                if encoded is not None:
                    return BrokerResult(exit_code=0, stdout=encoded + "\n", stderr="")
            return _refuse("study broker: evidence expired or mismatched, repeat the read with bypass_dedup")
        if tool == "los" and req.get("context_compacted") is True:
            self.notify_context_compaction()
        if tool == "los":
            return self._handle_los(req)
        if tool == "seal_envelope":
            return self._handle_seal(req)
        if tool == "study_hook":
            if self.profile in ("keeper", "research"):
                return _refuse("study broker: reading-memory hooks are only available in study mode")
            return self._handle_study_hook(req)
        return _refuse(f"study broker: unsupported tool {tool!r}")


def _rewrite_saved_report_stdout(
    stdout_text: str,
    *,
    client_report_path: Path,
) -> str:
    try:
        parsed = loads_strict(stdout_text)
    except ValueError:
        return stdout_text
    if isinstance(parsed, dict) and isinstance(parsed.get("saved_report"), dict):
        parsed["saved_report"]["path"] = str(client_report_path)
        return json.dumps(parsed, ensure_ascii=False, separators=(",", ":")) + "\n"
    return stdout_text


class BrokerServer:
    """Bounded concurrent AF_UNIX stream server wrapping StudyBroker."""

    def __init__(
        self,
        broker: StudyBroker,
        sock_path: Path,
        *,
        read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
        write_timeout_s: float = DEFAULT_WRITE_TIMEOUT_S,
        max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> None:
        if read_timeout_s <= 0:
            raise ValueError(f"read_timeout_s must be positive, got {read_timeout_s!r}")
        if write_timeout_s <= 0:
            raise ValueError(f"write_timeout_s must be positive, got {write_timeout_s!r}")
        if max_request_bytes <= 0:
            raise ValueError(f"max_request_bytes must be positive, got {max_request_bytes!r}")
        if max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers!r}")
        from learning_os.store.contracts.write_scopes import guard_tool_output_path

        self.broker = broker
        self.sock_path = guard_tool_output_path(sock_path)
        _require_private_socket_dir(self.sock_path)
        self.read_timeout_s = float(read_timeout_s)
        self.write_timeout_s = float(write_timeout_s)
        self.max_request_bytes = int(max_request_bytes)
        self.max_workers = int(max_workers)
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.sock_path))
        with contextlib.suppress(OSError):
            os.chmod(self.sock_path, 0o600)
        self._sock.listen(max(16, self.max_workers))
        self._sock.settimeout(0.2)
        self._stop_event = threading.Event()
        self._worker_semaphore = threading.BoundedSemaphore(self.max_workers)
        self._workers_lock = threading.Lock()
        self._workers: set[threading.Thread] = set()
        self._conns: set[socket.socket] = set()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop_event.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not self._worker_semaphore.acquire(blocking=False):
                try:
                    conn.settimeout(min(self.write_timeout_s, 1.0))
                    self._send_result(
                        conn,
                        _refuse("study broker: too many concurrent requests"),
                    )
                except OSError:
                    pass
                finally:
                    with contextlib.suppress(OSError):
                        conn.close()
                continue
            worker = threading.Thread(
                target=self._worker_entry,
                args=(conn,),
                daemon=True,
            )
            with self._workers_lock:
                if self._stop_event.is_set():
                    self._worker_semaphore.release()
                    with contextlib.suppress(OSError):
                        conn.close()
                    break
                self._workers.add(worker)
                self._conns.add(conn)
                worker.start()

    def _worker_entry(self, conn: socket.socket) -> None:
        try:
            with conn:
                self._serve_conn(conn)
        finally:
            with self._workers_lock:
                self._conns.discard(conn)
                self._workers.discard(threading.current_thread())
            self._worker_semaphore.release()

    def _read_request_bytes(self, conn: socket.socket) -> bytes:
        deadline = time.monotonic() + self.read_timeout_s
        chunks: list[bytes] = []
        total = 0
        while True:
            if self._stop_event.is_set():
                raise TimeoutError("study broker: server closed before request completed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"study broker: request timed out after {self.read_timeout_s:g}s"
                )
            conn.settimeout(min(remaining, 0.25))
            try:
                data = conn.recv(65536)
            except TimeoutError:
                continue
            if not data:
                break
            nl = data.find(b"\n")
            if nl != -1:
                part = data[:nl]
                if total + len(part) > self.max_request_bytes:
                    raise ValueError(
                        f"study broker: request exceeds max size ({self.max_request_bytes} bytes)"
                    )
                chunks.append(part)
                break
            total += len(data)
            if total > self.max_request_bytes:
                raise ValueError(
                    f"study broker: request exceeds max size ({self.max_request_bytes} bytes)"
                )
            chunks.append(data)
        return b"".join(chunks)

    def _send_result(self, conn: socket.socket, res: BrokerResult) -> None:
        conn.settimeout(self.write_timeout_s)
        wire = (json.dumps(res.to_dict(), ensure_ascii=False) + "\n").encode("utf-8")
        conn.sendall(wire)

    def _serve_conn(self, conn: socket.socket) -> None:
        try:
            raw_bytes = self._read_request_bytes(conn)
        except (TimeoutError, ValueError) as exc:
            with contextlib.suppress(OSError):
                self._send_result(conn, _refuse(str(exc)))
            return
        except OSError:
            return

        raw = raw_bytes.decode("utf-8", errors="replace").strip()
        if not raw:
            res = _refuse("study broker: empty request")
        else:
            try:
                parsed = loads_strict(raw)
            except ValueError as exc:
                res = _refuse(f"study broker: malformed request JSON: {exc}")
            else:
                if not isinstance(parsed, dict):
                    res = _refuse("study broker: request must be a JSON object")
                else:
                    res = self.broker.handle_request(
                        {str(k): v for k, v in parsed.items()}
                    )
        # Pre-delivery revalidation gate over LOS_GATE_SOCK for real study brokers.
        if self.broker._custom_runner is None:
            revoked_before_send = self.broker._session_revocation_reason()
            if revoked_before_send is not None:
                self.broker._terminate_all_workers()
                res = _refuse(f"study broker: {revoked_before_send} before response delivery")
        with contextlib.suppress(OSError):
            self._send_result(conn, res)

    def close(self) -> None:
        self._stop_event.set()
        with contextlib.suppress(OSError):
            self._sock.close()
        self.broker.close()
        with self._workers_lock:
            conns = list(self._conns)
            workers = list(self._workers)
        for conn in conns:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                conn.close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        for worker in workers:
            worker.join(timeout=2.0)


def dispatch_los_via_socket(sock_path: str, argv: list[str]) -> int:
    """Client shim for ``tools/los.py`` when ``LOS_GATE_SOCK`` is set."""
    return _dispatch_los_via_socket(
        sock_path,
        argv,
        send_request=send_broker_request,
    )
