"""Deterministic managed execution for one registered read-only research capability.

Managed Research Executor (MRE) prototype. A caller submits a typed
``material.span`` request, never a shell string. The executor validates the
request, runs the existing LearningOS CLI as its own process group under a
shared concurrency budget, collects output with byte budgets and owns the
process group until a terminal outcome exists.

It never returns a session handle or an intermediate "still running" state.
The caller receives one terminal outcome: ``completed`` with a contract-checked
result, ``failed`` with an explicit failure kind, or ``cancelled``. This is the
property the reasoning model must not have to reconstruct.
"""

from __future__ import annotations

import base64
import contextlib
import math
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import cast

from learning_os.adapters.process_group import (
    OutputLimitExceeded,
    communicate_bounded,
    terminate_process_group,
)
from learning_os.domain.material_inventory import manifest_handle_lookup
from learning_os.store.contracts.json_schema import (
    ContractValidationError,
    validate_contract,
)
from learning_os.store.materials.presentation import material_open_url
from learning_os.store.materials.search_index import resolve_doc_prefix
from learning_os.store.materials.slices import (
    describe_page_request,
    parse_explicit_page_ranges,
    select_pages,
)
from learning_os.store.strict_json import StrictJSONError, loads_strict

#: Default active-process budget: the eight-worker balance measured for dense
#: PDF extraction on the development machine. Requests above it wait, they are
#: not refused and they do not each spawn a process.
DEFAULT_MAX_CONCURRENT = 8
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_MAX_STDOUT = 256 * 1024
DEFAULT_MAX_STDERR = 32 * 1024

#: A page picture is 50 to 150 KB as a data URI, a photographed page more.
MAX_PICTURE_STDOUT = 512 * 1024
PICTURE_PREFIX = "data:image/jpeg;base64,"

MATERIAL_SPAN_COMPACT_SCHEMA = "material-span-compact.schema.json"
MATERIAL_SPAN_SCHEMA = "material-span.schema.json"

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_PLACE_HANDLE_RE = re.compile(r"([0-9a-f]{12}):(\d+)(?:-(\d+))?")
_PLACE_ROUTE_RE = re.compile(r"^route-[a-z0-9]+(?:-[a-z0-9]+)*$")
_ALLOWED_FIELDS = frozenset(
    {"place", "material", "unit", "route", "pages", "file_sha256", "compact", "picture"}
)
_ENV_EXACT = frozenset({
    "PATH", "HOME", "LANG", "LANGUAGE", "TMPDIR", "USER", "LOGNAME", "SHELL", "TERM", "TZ",
})
_ENV_PREFIXES = ("LC_",)
#: ``LOS_*`` variables are capabilities or runtime switches, not ambient
#: configuration. Only the trace denial and checked lock paths are carried; every
#: other LOS_* variable is dropped by the allowlist rather than by name.
_ENV_ALLOWED_LOS = frozenset({"LOS_PAGE_READINGS", "LOS_TRACE_STORE_DENY", "LOS_MRE_GIT_DIR", "LOS_MRE_STATE_DIR"})
#: Delegated-capability variables must not reach a managed child. The executor
#: runs the ordinary read-only CLI directly, never through the study broker,
#: a keeper/research ingress handshake, or a session observation writer; those
#: capabilities stay with their owners.
_DROPPED_ENV = (
    "LOS_GATE_SOCK",
    "LOS_STUDY_STAGED_MANIFEST",
    "LOS_STUDY_FENCE_CORE",
    "LOS_STUDY_FENCE_SCRATCH",
    "LOS_KEEPER_INGRESS_SHA256",
    "LOS_RESEARCH_INGRESS_SHA256",
    "LOS_TRACE_DEBUG_FILE",
    "LOS_RESEARCH_VIEW",
    "LOS_SEAL_GUARDS_STDIN",
)
_DROPPED_ENV_PREFIXES = ("LOS_OBSERVATIONS",)


class OutcomeState(StrEnum):
    """Terminal states of one managed execution."""

    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class FailureKind(StrEnum):
    """Why a managed execution did not complete with a verified result."""

    INVALID_REQUEST = "invalid_request"
    SPAWN_FAILED = "spawn_failed"
    EXIT_NONZERO = "exit_nonzero"
    TIMEOUT = "timeout"
    OUTPUT_LIMIT = "output_limit"
    MALFORMED_RESULT = "malformed_result"
    CONTRACT_MISMATCH = "contract_mismatch"
    UNCERTAIN_TERMINATION = "uncertain_termination"
    CANCELLED = "cancelled"


class RequestRefused(ValueError):
    """A typed request shape refusal carrying the field and a machine reason code."""

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(f"{field}: {reason}")
        self.field = field
        self.reason = reason


@dataclass(frozen=True)
class MaterialSpanRequest:
    """One validated ``material.span`` request, in either CLI form."""

    place: str | None = None
    material: str | None = None
    unit: str | None = None
    route: str | None = None
    pages: str | None = None
    file_sha256: str | None = None
    compact: bool = True
    picture: bool = False

    def as_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "material": self.material,
            "unit": self.unit,
            "route": self.route,
            "pages": self.pages,
            "file_sha256": self.file_sha256,
            "compact": self.compact,
        }
        if self.place is not None:
            out["place"] = self.place
        if self.picture:
            out["picture"] = True
        return out


def _string_field(payload: Mapping[str, object], name: str, *, limit: int) -> str | None:
    value = payload.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise RequestRefused(name, "not_a_string")
    if not value or len(value) > limit:
        raise RequestRefused(name, "empty_or_too_long")
    if any(ord(character) < 32 for character in value):
        raise RequestRefused(name, "control_character")
    if value.startswith("-"):
        raise RequestRefused(name, "leading_dash")
    return value


def _validate_material_path(value: str) -> None:
    path = PurePosixPath(value)
    if path.is_absolute() or "\\" in value or ".." in path.parts or value.startswith("~"):
        raise RequestRefused("material", "not_relative_materials_path")


def parse_material_span_request(payload: object) -> MaterialSpanRequest:
    """Validate one JSON-shaped request; raise :class:`RequestRefused` on refusal."""
    if not isinstance(payload, dict):
        raise RequestRefused("request", "not_an_object")
    unknown = sorted(key for key in payload if key not in _ALLOWED_FIELDS)
    if unknown:
        raise RequestRefused(str(unknown[0]), "unknown_field")
    known = cast("dict[str, object]", payload)
    place = _string_field(known, "place", limit=256)
    material = _string_field(known, "material", limit=1024)
    unit = _string_field(known, "unit", limit=256)
    route = _string_field(known, "route", limit=256)
    pages = _string_field(known, "pages", limit=256)
    digest = _string_field(known, "file_sha256", limit=71)
    compact = known.get("compact", True)
    if not isinstance(compact, bool):
        raise RequestRefused("compact", "not_a_boolean")
    picture = known.get("picture", False)
    if not isinstance(picture, bool):
        raise RequestRefused("picture", "not_a_boolean")
    if digest is not None and _DIGEST_RE.fullmatch(digest) is None:
        raise RequestRefused("file_sha256", "invalid_digest")
    one_page = False
    if place is not None:
        if material is not None or unit is not None or route is not None:
            raise RequestRefused("place", "conflicting_form")
        handle_m = _PLACE_HANDLE_RE.fullmatch(place)
        if handle_m is not None:
            if pages is not None:
                raise RequestRefused("pages", "conflicting_form")
            a, b = int(handle_m.group(2)), int(handle_m.group(3) or handle_m.group(2))
            if not 1 <= a <= b:
                raise RequestRefused("place", "invalid_format")
            one_page = a == b
        elif _PLACE_ROUTE_RE.fullmatch(place) is None:
            raise RequestRefused("place", "invalid_format")
    elif material is not None:
        if unit is not None or route is not None:
            raise RequestRefused("material", "conflicting_form")
        if pages is None:
            raise RequestRefused("pages", "required_with_material")
        _validate_material_path(material)
    else:
        if unit is None:
            raise RequestRefused("unit", "required")
        if route is None:
            raise RequestRefused("route", "required")
    if picture and not one_page:
        raise RequestRefused("picture", "needs_one_page")
    return MaterialSpanRequest(
        place=place,
        material=material,
        unit=unit,
        route=route,
        pages=pages,
        file_sha256=digest,
        compact=compact,
        picture=picture,
    )


def material_span_argv(
    python: Path,
    los_script: Path,
    data_root: Path,
    request: MaterialSpanRequest,
) -> list[str]:
    """Build the exact argv for one validated request; never a shell string."""
    # ``-I`` implies ``-E``, so the inherited PYTHONDONTWRITEBYTECODE=1 is
    # ignored; ``-B`` is therefore explicit or the child would write
    # __pycache__ into the checkout it is supposed to only read.
    argv = [
        str(python), "-I", "-B", str(los_script),
        "--root", str(data_root), "material-span",
    ]
    if request.place is not None:
        argv.extend((request.place, "--extract"))
        if request.pages is not None:
            argv.extend(("--pages", request.pages))
    elif request.material is not None:
        argv.extend(("--material", request.material, "--extract"))
        if request.pages is not None:
            argv.extend(("--pages", request.pages))
    else:
        assert request.unit is not None and request.route is not None
        argv.extend((request.unit, request.route, "--extract"))
        if request.pages is not None:
            argv.extend(("--pages", request.pages))
    if request.file_sha256 is not None:
        argv.extend(("--file-sha256", request.file_sha256))
    if request.picture:
        argv.extend(("--picture", "--text"))
    elif request.compact:
        argv.append("--compact")
    return argv


def managed_child_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Explicit allowlisted environment for a managed child, never the host's whole env."""
    source = os.environ if base is None else base
    env = {
        key: value
        for key, value in source.items()
        if key in _ENV_EXACT or key in _ENV_ALLOWED_LOS or key.startswith(_ENV_PREFIXES)
    }
    for key in _DROPPED_ENV:
        env.pop(key, None)
    for key in [name for name in env if name.startswith(_DROPPED_ENV_PREFIXES)]:
        env.pop(key, None)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env["LOS_PICTURE_FORMAT"] = "data-uri"
    env["LOS_REPLY"] = "json"  # the executor reads the machine form; a picture asks for --text itself
    return env


@dataclass(frozen=True)
class ExecutionLimits:
    """Per-execution resource bounds; one request never exceeds these."""

    timeout_s: float = DEFAULT_TIMEOUT_S
    max_stdout: int = DEFAULT_MAX_STDOUT
    max_stderr: int = DEFAULT_MAX_STDERR

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_s) or self.timeout_s <= 0:
            raise ValueError("timeout_s must be finite and positive")
        if type(self.max_stdout) is not int or self.max_stdout < 1:
            raise ValueError("max_stdout must be a positive integer")
        if type(self.max_stderr) is not int or self.max_stderr < 1:
            raise ValueError("max_stderr must be a positive integer")


class ExecutionBudget:
    """Shared bounded concurrency for every request in one executor scope."""

    def __init__(self, max_concurrent: int = DEFAULT_MAX_CONCURRENT) -> None:
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise ValueError("max_concurrent must be a positive integer")
        self.max_concurrent = max_concurrent
        self._lock = threading.Condition()
        self._quarantined = False
        self._active = 0
        self._peak_active = 0

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    @property
    def peak_active(self) -> int:
        with self._lock:
            return self._peak_active

    def acquire(
        self, cancel_event: threading.Event | None = None, *, deadline: float
    ) -> FailureKind | None:
        """Atomically admit one child, or return the reason admission stopped."""
        with self._lock:
            while True:
                if self._quarantined:
                    return FailureKind.UNCERTAIN_TERMINATION
                if cancel_event is not None and cancel_event.is_set():
                    return FailureKind.CANCELLED
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return FailureKind.TIMEOUT
                if self._active < self.max_concurrent:
                    self._active += 1
                    self._peak_active = max(self._peak_active, self._active)
                    return None
                self._lock.wait(timeout=min(remaining, 0.05))

    def release(self, *, cleanup_ok: bool = True) -> None:
        with self._lock:
            if cleanup_ok:
                self._active -= 1
            else:
                # The unresolved group still occupies its slot. Wake and refuse all waiters.
                self._quarantined = True
            self._lock.notify_all()


@dataclass(frozen=True)
class ExecutionOutcome:
    """One terminal outcome; JSON-ready through :meth:`to_dict`."""

    state: OutcomeState
    failure: FailureKind | None
    reason: str | None
    request: dict[str, object]
    exit_code: int | None
    result: dict[str, object] | None
    stdout_bytes: int
    stderr_bytes: int
    stderr_excerpt: str
    duration_s: float
    cleanup_ok: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "state": self.state.value,
            "failure": self.failure.value if self.failure is not None else None,
            "reason": self.reason,
            "request": dict(self.request),
            "exit_code": self.exit_code,
            "result": self.result,
            "stdout_bytes": self.stdout_bytes,
            "stderr_bytes": self.stderr_bytes,
            "stderr_excerpt": self.stderr_excerpt,
            "duration_s": round(self.duration_s, 6),
            "cleanup_ok": self.cleanup_ok,
        }


def result_corresponds(result: dict[str, object], request: MaterialSpanRequest) -> bool:
    """Check identity and selection, preserving legitimate unreadable or clipped PDFs.

    The chat's citation evidence reuses this check on the result a Codex event
    carries, so it asks the same questions the executor asked before replying.
    It does not establish delivery: clipped and unreadable pages still pass.
    """
    place_handle_prefix: str | None = None
    place_ranges: list[tuple[int, int]] = []
    if request.place is not None:
        handle_m = _PLACE_HANDLE_RE.fullmatch(request.place)
        if handle_m is not None:
            if (
                result.get("material") is None
                or result.get("unit_id") is not None
                or result.get("route_id") is not None
            ):
                return False
            place_handle_prefix = handle_m.group(1)
            a, b = int(handle_m.group(2)), int(handle_m.group(3) or handle_m.group(2))
            if not 1 <= a <= b:
                return False
            place_ranges = [(a, b)]
        else:
            if (
                result.get("material") is not None
                or not result.get("unit_id")
                or result.get("route_id") != request.place
            ):
                return False
    elif (result.get("material"), result.get("unit_id"), result.get("route_id")) != (
        request.material,
        request.unit,
        request.route,
    ):
        return False
    spans = result.get("spans")
    if not isinstance(spans, list):
        return False
    if (request.material or request.file_sha256 or place_handle_prefix) and len(spans) != 1:
        return False
    ranges = (
        place_ranges
        if place_ranges
        else (parse_explicit_page_ranges(request.pages.strip()) if request.pages else [])
    )
    if request.pages and not ranges:
        return False
    for span in spans:
        if not isinstance(span, dict):
            return False
        digest = span.get("file_sha256")
        if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
            return False
        if place_handle_prefix is not None and not digest.removeprefix("sha256:").startswith(
            place_handle_prefix
        ):
            return False
        if request.file_sha256 and digest != request.file_sha256:
            return False
        binding = span.get("binding")
        if isinstance(binding, dict):
            if binding.get("live_source_digest") != digest.removeprefix("sha256:"):
                return False
            if request.material and binding.get("material") != request.material:
                return False
        if request.material and (
            span.get("material") != request.material or span.get("format") != "pdf"
        ):
            return False
        pages = span.get("pages", [])
        if not isinstance(pages, list) or any(type(page) is not int or page < 1 for page in pages):
            return False
        if "open_url" in span and (
            not pages or span["open_url"] != material_open_url(digest, pages[0])
        ):
            return False
        for key in (
            "pages_delivered",
            "pages_partially_delivered",
            "pages_unreadable",
            "pages_undecoded",
        ):
            values = span.get(key, [])
            if not isinstance(values, list) or any(
                type(page) is not int or page not in pages for page in values
            ):
                return False
        fallback = span.get("cached_text_fallback")
        if fallback is not None:
            if not isinstance(fallback, dict) or fallback.get("file_sha256") != digest:
                return False
            cached = fallback.get("pages")
            if not isinstance(cached, list) or any(page not in pages for page in cached):
                return False
        if ranges and span.get("format") == "pdf":
            total = span.get("page_total")
            if (
                total is None
                and not pages
                and span.get("extraction") == "unreadable"
                and "excerpt" not in span
            ):
                continue
            if type(total) is not int or total < 0:
                return False
            selected, _ = select_pages(total, ranges)
            if pages != list(selected):
                return False
            expected = describe_page_request(ranges, total, selected)
            if any(key in span and span[key] != value for key, value in expected.items()):
                return False
    return True


def _excerpt(raw: bytes, limit: int = 2048) -> str:
    return raw[-limit:].decode("utf-8", errors="replace")


class ResearchExecutor:
    """Own one managed execution from spawn to terminal outcome and cleanup."""

    def __init__(
        self,
        data_root: Path,
        *,
        core_root: Path | None = None,
        python: Path | None = None,
        limits: ExecutionLimits | None = None,
        budget: ExecutionBudget | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.data_root = Path(data_root)
        self.core_root = (
            Path(core_root) if core_root is not None else Path(__file__).resolve().parents[3]
        )
        self.los_script = self.core_root / "tools" / "los.py"
        if python is None:
            venv_python = self.core_root / ".venv" / "bin" / "python"
            python = venv_python if venv_python.is_file() else Path(sys.executable)
        self.python = Path(python)
        self.limits = limits if limits is not None else ExecutionLimits()
        self.budget = budget if budget is not None else ExecutionBudget()
        self._env = managed_child_env(env)
        # The managed child is read-only and must never persist diagnostics into
        # the repository it reads. Deny the resolved data root explicitly even
        # when the server was launched without the test harness's denylist.
        denied = [
            entry.strip()
            for entry in self._env.get("LOS_TRACE_STORE_DENY", "").split(os.pathsep)
            if entry.strip()
        ]
        resolved_root = str(self.data_root.resolve())
        if resolved_root not in denied:
            denied.append(resolved_root)
        self._env["LOS_TRACE_STORE_DENY"] = os.pathsep.join(denied)
        self._proc_lock = threading.Lock()
        # One lock per active process so two threads ending the same group
        # (watcher and owner, or shutdown and owner) serialize, while distinct
        # groups terminate independently instead of queueing behind one global
        # grace period.
        self._active: dict[subprocess.Popen[bytes], threading.Lock] = {}

    def resolve_place_handle(self, request: MaterialSpanRequest) -> MaterialSpanRequest:
        """Pin the current digest for a FILE:PAGE place handle from the search index."""
        if (
            request.place is not None
            and request.file_sha256 is None
            and _PLACE_HANDLE_RE.fullmatch(request.place) is not None
        ):
            prefix = request.place.split(":", 1)[0]
            found = resolve_doc_prefix(self.data_root, prefix)
            if found is not None:
                digest = found[0] if found[0].startswith("sha256:") else f"sha256:{found[0]}"
                request = replace(request, file_sha256=digest)
            else:
                manifest_info = manifest_handle_lookup(self.data_root, prefix)
                if manifest_info is not None:
                    request = replace(
                        request, file_sha256=f"sha256:{manifest_info['current_sha256']}",
                    )
        return request

    def build_argv(self, request: MaterialSpanRequest) -> list[str]:
        """Build the child argv for one validated request (a test seam)."""
        request = self.resolve_place_handle(request)
        return material_span_argv(self.python, self.los_script, self.data_root, request)

    @staticmethod
    def _terminate(
        proc: subprocess.Popen[bytes],
        pgid: int,
        lock: threading.Lock,
        *,
        grace_s: float = 1.0,
        kill_wait_s: float = 2.0,
    ) -> bool:
        with lock:
            return terminate_process_group(
                proc, pgid=pgid, grace_s=grace_s, kill_wait_s=kill_wait_s
            )

    def _watch_cancel(
        self,
        proc: subprocess.Popen[bytes],
        pgid: int,
        terminate_lock: threading.Lock,
        cancel_event: threading.Event,
        done: threading.Event,
    ) -> None:
        while not done.is_set():
            if cancel_event.wait(0.05):
                if not done.is_set():
                    self._terminate(proc, pgid, terminate_lock)
                return

    def cancel_all(self, *, deadline_s: float | None = None) -> bool:
        """Terminate every active managed process group (server shutdown).

        Distinct groups are terminated in parallel so the shutdown cost is one
        grace period, not one per active process. With ``deadline_s`` the whole
        operation is bounded: termination budgets shrink to fit, and a group
        whose termination cannot be established before the deadline makes the
        result False.
        """
        with self._proc_lock:
            active = list(self._active.items())
        if not active:
            return True
        start = time.monotonic()
        end = None if deadline_s is None else start + max(0.0, deadline_s)
        if end is None:
            grace_s, kill_wait_s = 1.0, 2.0
        else:
            budget = max(0.0, end - start)
            grace_s = min(1.0, budget * 0.25)
            kill_wait_s = min(2.0, budget * 0.5)
        results: list[bool] = []
        results_lock = threading.Lock()

        def cancel_one(proc: subprocess.Popen[bytes], lock: threading.Lock) -> None:
            ok = self._terminate(
                proc, proc.pid, lock, grace_s=grace_s, kill_wait_s=kill_wait_s
            )
            with results_lock:
                results.append(ok)

        cancellers = [
            threading.Thread(
                target=cancel_one,
                args=(proc, lock),
                name=f"terminate-{proc.pid}",
                daemon=True,
            )
            for proc, lock in active
        ]
        for canceller in cancellers:
            canceller.start()
        for canceller in cancellers:
            if end is None:
                canceller.join()
            else:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                canceller.join(timeout=remaining)
        with results_lock:
            all_finished = not any(canceller.is_alive() for canceller in cancellers)
            return all_finished and len(results) == len(active) and all(results)

    def _validate_result(
        self,
        raw: bytes,
        request: MaterialSpanRequest,
    ) -> tuple[dict[str, object] | None, FailureKind | None, str | None]:
        if request.picture:
            # The reply is the picture and nothing else; it delivers no page text.
            data = raw.decode("ascii", "replace").strip().removeprefix(PICTURE_PREFIX)
            try:
                drawn = base64.b64decode(data, validate=True).startswith(b"\xff\xd8")
            except ValueError:
                drawn = False
            return ({"picture": data}, None, None) if drawn else (None, FailureKind.MALFORMED_RESULT, "picture")
        try:
            parsed = loads_strict(raw)
        except StrictJSONError:
            return None, FailureKind.MALFORMED_RESULT, "json"
        if not isinstance(parsed, dict):
            return None, FailureKind.MALFORMED_RESULT, "not_an_object"
        schema_name = MATERIAL_SPAN_COMPACT_SCHEMA if request.compact else MATERIAL_SPAN_SCHEMA
        try:
            validate_contract(self.core_root, schema_name, parsed)
        except ContractValidationError:
            return None, FailureKind.CONTRACT_MISMATCH, schema_name
        if not result_corresponds(parsed, request):
            return None, FailureKind.CONTRACT_MISMATCH, schema_name
        return cast("dict[str, object]", parsed), None, None

    def execute(
        self,
        payload: object,
        *,
        cancel_event: threading.Event | None = None,
    ) -> ExecutionOutcome:
        """Run one typed request to a terminal outcome, owning its whole lifecycle."""
        started = time.monotonic()
        try:
            request = parse_material_span_request(payload)
        except RequestRefused as exc:
            return ExecutionOutcome(
                state=OutcomeState.FAILED,
                failure=FailureKind.INVALID_REQUEST,
                reason=f"{exc.field}:{exc.reason}",
                request={},
                exit_code=None,
                result=None,
                stdout_bytes=0,
                stderr_bytes=0,
                stderr_excerpt="",
                duration_s=time.monotonic() - started,
                cleanup_ok=True,
            )
        request = self.resolve_place_handle(request)
        request_dict = request.as_dict()
        deadline = started + self.limits.timeout_s
        denied = self.budget.acquire(cancel_event, deadline=deadline)
        if denied is not None:
            return self._denied(request_dict, time.monotonic() - started, denied)

        proc: subprocess.Popen[bytes] | None = None
        pgid = 0
        done = threading.Event()
        terminate_lock = threading.Lock()
        out_bytes = b""
        err_bytes = b""
        failure: FailureKind | None = None
        reason: str | None = None
        exit_code: int | None = None
        result: dict[str, object] | None = None
        cleanup_ok = True
        try:
            argv = self.build_argv(request)
            if time.monotonic() >= deadline:
                return self._denied(request_dict, time.monotonic() - started, FailureKind.TIMEOUT)
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=str(self.core_root),
                    env=self._env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            except OSError:
                return self._spawn_failed(request_dict, time.monotonic() - started)
            pgid = proc.pid
            with self._proc_lock:
                self._active[proc] = terminate_lock
            if cancel_event is not None:
                threading.Thread(
                    target=self._watch_cancel,
                    args=(proc, pgid, terminate_lock, cancel_event, done),
                    daemon=True,
                ).start()
            if cancel_event is not None and cancel_event.is_set():
                failure = FailureKind.CANCELLED
            else:
                try:
                    out_bytes, err_bytes = communicate_bounded(
                        proc,
                        None,
                        timeout_s=max(0.0, deadline - time.monotonic()),
                        max_stdout=max(self.limits.max_stdout, MAX_PICTURE_STDOUT if request.picture else 0),
                        max_stderr=self.limits.max_stderr,
                    )
                except subprocess.TimeoutExpired:
                    failure = FailureKind.TIMEOUT
                except OutputLimitExceeded as exc:
                    failure = FailureKind.OUTPUT_LIMIT
                    reason = exc.stream
                exit_code = proc.returncode
                if cancel_event is not None and cancel_event.is_set():
                    failure = FailureKind.CANCELLED
                    reason = None
                    result = None
                elif failure is None:
                    if exit_code != 0:
                        failure = FailureKind.EXIT_NONZERO
                    else:
                        result, failure, reason = self._validate_result(out_bytes, request)
        finally:
            done.set()
            try:
                if proc is not None:
                    cleanup_ok = False
                    cleanup_ok = self._terminate(proc, pgid, terminate_lock)
                    if exit_code is None:
                        exit_code = proc.returncode
                    if cleanup_ok:
                        with self._proc_lock:
                            self._active.pop(proc, None)
                    for stream in (proc.stdin, proc.stdout, proc.stderr):
                        if stream is not None:
                            with contextlib.suppress(OSError):
                                stream.close()
            finally:
                self.budget.release(cleanup_ok=cleanup_ok)

        elapsed = time.monotonic() - started
        diagnostic = _excerpt(err_bytes)
        if not cleanup_ok:
            return ExecutionOutcome(
                state=OutcomeState.FAILED,
                failure=FailureKind.UNCERTAIN_TERMINATION,
                reason="cleanup",
                request=request_dict,
                exit_code=exit_code,
                result=None,
                stdout_bytes=len(out_bytes),
                stderr_bytes=len(err_bytes),
                stderr_excerpt=diagnostic,
                duration_s=elapsed,
                cleanup_ok=False,
            )
        if failure is None:
            return ExecutionOutcome(
                state=OutcomeState.COMPLETED,
                failure=None,
                reason=None,
                request=request_dict,
                exit_code=exit_code,
                result=result,
                stdout_bytes=len(out_bytes),
                stderr_bytes=len(err_bytes),
                stderr_excerpt=diagnostic,
                duration_s=elapsed,
                cleanup_ok=True,
            )
        return ExecutionOutcome(
            state=OutcomeState.CANCELLED if failure is FailureKind.CANCELLED else OutcomeState.FAILED,
            failure=failure,
            reason=reason,
            request=request_dict,
            exit_code=exit_code,
            result=None,
            stdout_bytes=len(out_bytes),
            stderr_bytes=len(err_bytes),
            stderr_excerpt=diagnostic,
            duration_s=elapsed,
            cleanup_ok=True,
        )

    def _denied(
        self, request: dict[str, object], elapsed: float, failure: FailureKind
    ) -> ExecutionOutcome:
        cancelled = failure is FailureKind.CANCELLED
        uncertain = failure is FailureKind.UNCERTAIN_TERMINATION
        return ExecutionOutcome(
            state=OutcomeState.CANCELLED if cancelled else OutcomeState.FAILED,
            failure=failure,
            reason="queued" if cancelled else "cleanup" if uncertain else None,
            request=request,
            exit_code=None,
            result=None,
            stdout_bytes=0,
            stderr_bytes=0,
            stderr_excerpt="",
            duration_s=elapsed,
            cleanup_ok=not uncertain,
        )

    def _spawn_failed(self, request: dict[str, object], elapsed: float) -> ExecutionOutcome:
        return ExecutionOutcome(
            state=OutcomeState.FAILED,
            failure=FailureKind.SPAWN_FAILED,
            reason="oserror",
            request=request,
            exit_code=None,
            result=None,
            stdout_bytes=0,
            stderr_bytes=0,
            stderr_excerpt="",
            duration_s=elapsed,
            cleanup_ok=True,
        )
