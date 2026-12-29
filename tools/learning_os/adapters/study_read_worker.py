"""Single-threaded read-only study worker hosted by StudyBroker (Stage 3).

Runs under ``python -I -m learning_os.adapters.study_read_worker`` over private
unnamed pipes with a one-time SHA-256 handshake secret.  Two strict lanes are
supported:

* ``meta`` (~24 MB RSS, zero ML): ``capabilities``, ``status``,
  ``material-card``, ``material-cards``, ``search``, ``inspect``,
  ``bootstrap``, and plain ``material-span`` (strictly ``extract=False`` and
  ``picture=False``).
* ``ml`` (lazy-spawned on first search): ``material-search`` running the real
  unmodified CLI -> ``pipeline.run_cli()`` path with full SHA-256 verified ONNX
  and Stage 1G-2 mmap bundle.

Every request executes inside a genuinely empty ``contextvars.Context()``
(never ``copy_context()``) with complete module-global hygiene before and after
execution (``tracer``, ``digests``, ``observations``, ``os.environ``, ``cwd``,
capped stdout/stderr streams, and post-request outer-context verification).
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import hmac
import io
import json
import os
import secrets
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TextIO

from learning_os.store.derived.cache_registry import (
    clear_all_caches,
    code_tree_generation,
)
from learning_os.store.strict_json import loads_strict

MODULE = "learning_os.adapters.study_read_worker"
HANDSHAKE_ENV = "LOS_WORKER_HANDSHAKE_SHA256"
LANE_ENV = "LOS_WORKER_LANE"
CORE_ROOT_ENV = "LOS_WORKER_CORE_ROOT"
SESSION_ID_ENV = "LOS_WORKER_SESSION_ID"
PROFILE_ENV = "LOS_WORKER_PROFILE"
EXPECTED_CORE_ROOT_ENV = "LOS_EXPECTED_CORE_ROOT"
SITE_PATHS_ENV = "LOS_WORKER_SITE_PATHS"

MAX_STDOUT_BYTES = 8 * 1024 * 1024
MAX_STDERR_BYTES = 1024 * 1024

META_WORKER_COMMANDS: frozenset[str] = frozenset({
    "capabilities",
    "status",
    "material-card",
    "material-cards",
    "search",
    "inspect",
    "bootstrap",
    "material-span",
})

ML_WORKER_COMMANDS: frozenset[str] = frozenset({
    "material-search",
})


def is_non_ml_material_search(ns: object) -> bool:
    """Return True only for material-search forms provably free of ONNX/tokenizer work.

    Shared by StudyBroker dispatch and the meta worker admission check so broker
    and worker always agree on parsed forms; ambiguous or ML-capable forms stay
    on the ``ml`` lane.
    """
    mode = getattr(ns, "mode", None)
    if mode == "lexical":
        return True
    if getattr(ns, "navigation", None) and mode in (None, "lexical"):
        return True
    return getattr(ns, "pages_only", False) is True and mode in (None, "lexical")

PER_REQUEST_ENV_KEYS: frozenset[str] = frozenset({
    "LOS_NO_CACHE",
    "LOS_NO_PREPARED_STATE",
    "LOS_TRACE_DEBUG_FILE",
    "LOS_REPLY",
    "LOS_OPEN_LECTURE",
    "LOS_DISABLE_SEMANTIC_MMAP",
    "LOS_SEMANTIC_MMAP_VERIFY",
    "LOS_OBSERVATIONS",
    "LOS_PREPARED_STATE_ROOT",
    "LOS_EMBEDDING_CACHE_MAX_ENTRIES",
    "LOS_EMBEDDING_CACHE_MAX_BYTES",
    "LOS_EMBEDDING_CACHE_MAX_DB_BYTES",
    "LOS_CHAT_MANAGED_PDF",
})


def new_handshake() -> tuple[str, str]:
    """Create a one-time random token and its SHA-256 hex digest."""
    token = secrets.token_hex(32)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    return token, digest


class _WorkerOutputLimitExceeded(Exception):
    def __init__(self, stream: str, limit: int) -> None:
        super().__init__(f"{stream} exceeded {limit} bytes")
        self.stream = stream
        self.limit = limit


class _CappedTextWriter(io.TextIOBase):
    """In-memory text buffer enforcing an immediate hard UTF-8 byte ceiling."""

    encoding = "utf-8"

    def __init__(self, limit_bytes: int, stream_name: str) -> None:
        self._limit = limit_bytes
        self._stream_name = stream_name
        self._chunks: list[str] = []
        self._bytes = 0

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        if not isinstance(s, str):
            raise TypeError(f"write() argument must be str, not {type(s).__name__}")
        nbytes = len(s.encode("utf-8", errors="replace"))
        if self._bytes + nbytes > self._limit:
            raise _WorkerOutputLimitExceeded(self._stream_name, self._limit)
        self._chunks.append(s)
        self._bytes += nbytes
        return len(s)

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        return "".join(self._chunks)


def _verify_worker_execution_identity(core_root: Path) -> None:
    """Verify every loaded learning_os module resolves strictly inside core_root/tools."""
    expected_pkg = (core_root / "tools" / "learning_os").resolve()
    if not expected_pkg.is_dir():
        raise RuntimeError(
            f"study worker identity check failed: expected package directory missing ({expected_pkg})"
        )
    pkg = sys.modules.get("learning_os")
    pkg_file = getattr(pkg, "__file__", None) if pkg is not None else None
    if not isinstance(pkg_file, str) or Path(pkg_file).resolve().parent != expected_pkg:
        raise RuntimeError(
            f"study worker identity mismatch: expected {expected_pkg}, loaded {pkg_file!r}"
        )
    for name, module in list(sys.modules.items()):
        if name != "learning_os" and not name.startswith("learning_os."):
            continue
        mod_file = getattr(module, "__file__", None)
        if mod_file is None:
            continue
        resolved = Path(mod_file).resolve()
        if resolved != expected_pkg and expected_pkg not in resolved.parents:
            raise RuntimeError(
                f"study worker split-module mismatch: {name} loaded from {resolved}"
            )


def _reset_module_globals(*, clear_caches: bool = False) -> None:
    """Reset per-request module globals cleanly before and after every request."""
    from learning_os.store import digests, observations
    from learning_os.store.diagnostics import tracer

    digests.clear()
    tracer.reset_operation()
    observations.reset_override_cache()
    if "learning_os.store.materials.semantic_runtime" in sys.modules:
        from learning_os.store.materials import semantic_runtime

        # Never retain public/transient embedding partitions across requests.
        semantic_runtime.clear_public_embedding_caches()

    if clear_caches:
        # Clear every registered process-local cache uniformly (including ONNX
        # _runtime, pinned model digests, embedding LRUs, semantic_index caches
        # + _changed_identity, json_schema validators, cli_parser schemas,
        # remembered tables, and any incremental representation caches).
        clear_all_caches()
        if "learning_os.store.materials.semantic_runtime" in sys.modules:
            from learning_os.store.materials import semantic_runtime

            semantic_runtime.invalidate_runtime_caches()


def _restore_environment(
    baseline_env: Mapping[str, str],
    overrides: Mapping[str, str] | None = None,
) -> None:
    """Restore exact baseline os.environ and apply only allowlisted per-request overrides."""
    for key in list(os.environ.keys()):
        if key not in baseline_env:
            os.environ.pop(key, None)
    for key, value in baseline_env.items():
        if os.environ.get(key) != value:
            os.environ[key] = value
    if overrides:
        for key, value in overrides.items():
            if key in PER_REQUEST_ENV_KEYS and isinstance(value, str):
                os.environ[key] = value


_TRACKED_CONTEXTVARS: tuple[tuple[str, str, object], ...] = (
    ("learning_os.app.read_session", "_CURRENT", None),
    ("learning_os.store.contracts.gateway", "_CURRENT_REQUEST", None),
    ("learning_os.store.contracts.gateway", "_VERIFIED_SNAPSHOT", None),
    ("learning_os.store.contracts.gateway", "_CURRENT_RESEARCH_BROKER", None),
    ("learning_os.store.materials.retrieval_contract", "_ACTIVE_LIFECYCLE", None),
    ("learning_os.app.lock", "_HELD_OPERATOR_LOCKS", ()),
    ("learning_os.app.lock", "_SCOPED_LOCK_TIMEOUT", None),
    ("learning_os.app.lock", "_SILENT_WAIT", False),
    ("learning_os.app.handlers.materials", "_ALLOW_CACHED_FALLBACK", True),
    ("learning_os.store.observations", "_PINNED_NOW", None),
    ("learning_os.store.contracts.json_schema", "_REQUEST_SCHEMA_STAT_MEMO", None),
    ("learning_os.app.context", "_GATEWAY_REFUSAL", None),
    ("learning_os.app.render", "_RENDER", None),
    ("learning_os.app.commit", "LAST_VALIDATION", None),
    ("learning_os.store.transactions", "_ENGINE_PHASE", None),
    ("learning_os.store.materials.semantic_runtime", "_REQUEST_QUERY_CACHE", None),
)


def _assert_outer_context_clean() -> None:
    """Fail closed if any ContextVar leaked into the outer worker loop."""
    outer = contextvars.copy_context()
    if len(outer) != 0:
        raise RuntimeError(
            f"study worker context leak: outer ContextVar mapping has {len(outer)} entries"
        )
    for mod_name, attr_name, expected in _TRACKED_CONTEXTVARS:
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        var = getattr(mod, attr_name, None)
        if isinstance(var, contextvars.ContextVar):
            current = var.get()
            if current != expected:
                raise RuntimeError(
                    f"study worker ContextVar leak: {mod_name}.{attr_name}="
                    f"{current!r} (expected {expected!r})"
                )


def _dispatch_one(
    argv: list[str],
    lane: str,
    core_root: Path,
) -> tuple[int, str, str, str | None]:
    """Execute one CLI invocation through the real cli_parser + cli_entry + pipeline path."""
    from learning_os.adapters import cli_entry, cli_parser
    from learning_os.app.handlers import ensure_registered

    cap_out = _CappedTextWriter(MAX_STDOUT_BYTES, "stdout")
    cap_err = _CappedTextWriter(MAX_STDERR_BYTES, "stderr")
    overflow: str | None = None
    exit_code = 2
    try:
        query_scope = (
            _request_query_cache_ctx()
            if lane == "ml"
            else contextlib.nullcontext()
        )
        with (
            contextlib.redirect_stdout(cap_out),
            contextlib.redirect_stderr(cap_err),
            query_scope,
        ):
            parser = cli_parser.invocation_parser(argv)
            try:
                args = parser.parse_args(argv)
            except SystemExit as exc:
                raw_code = exc.code
                exit_code = raw_code if isinstance(raw_code, int) else 2
                return exit_code, cap_out.getvalue(), cap_err.getvalue(), None

            command = getattr(args, "command", None)
            if getattr(args, "as_of", None):
                cap_err.write("study worker: --as-of is not allowed in worker mode\n")
                return 2, cap_out.getvalue(), cap_err.getvalue(), None
            if lane == "meta":
                if command == "material-search":
                    if not is_non_ml_material_search(args):
                        cap_err.write(
                            "study worker: ML-capable material-search is not allowed in meta lane\n"
                        )
                        return 2, cap_out.getvalue(), cap_err.getvalue(), None
                elif command not in META_WORKER_COMMANDS:
                    cap_err.write(
                        f"study worker: command {command!r} is not allowed in meta lane\n"
                    )
                    return 2, cap_out.getvalue(), cap_err.getvalue(), None
                if command == "material-span" and (
                    getattr(args, "extract", False) or getattr(args, "picture", False)
                ):
                    cap_err.write(
                        "study worker: material-span --extract/--picture is not allowed in meta lane\n"
                    )
                    return 2, cap_out.getvalue(), cap_err.getvalue(), None
            elif lane == "ml":
                if command not in ML_WORKER_COMMANDS:
                    cap_err.write(
                        f"study worker: command {command!r} is not allowed in ml lane\n"
                    )
                    return 2, cap_out.getvalue(), cap_err.getvalue(), None
            else:
                cap_err.write(f"study worker: unknown lane {lane!r}\n")
                return 2, cap_out.getvalue(), cap_err.getvalue(), None

            operation = getattr(args, "_operation", None)
            if isinstance(operation, str):
                ensure_registered(operation)
            _verify_worker_execution_identity(core_root)
            try:
                exit_code = int(cli_entry.run(args))
            except SystemExit as exc:
                raw_code = exc.code
                exit_code = raw_code if isinstance(raw_code, int) else 2
    except _WorkerOutputLimitExceeded as exc:
        overflow = exc.stream
        return (
            2,
            "",
            f"study broker: core subprocess {exc.stream} exceeded {exc.limit} bytes; "
            "the command was stopped\n",
            overflow,
        )
    except Exception as exc:  # pragma: no cover - defensive fail-closed
        return 2, "", f"study worker: internal error: {exc}\n", None
    return exit_code, cap_out.getvalue(), cap_err.getvalue(), overflow


def _request_query_cache_ctx() -> contextlib.AbstractContextManager[None]:
    from learning_os.store.materials import semantic_runtime

    return semantic_runtime.request_query_cache()


def _write_frame(stream: TextIO, payload: Mapping[str, object]) -> None:
    stream.write(json.dumps(dict(payload), ensure_ascii=False) + "\n")
    stream.flush()


def _serve_stdio() -> int:
    expected_digest = os.environ.get(HANDSHAKE_ENV, "").strip()
    lane = os.environ.get(LANE_ENV, "").strip()
    raw_core_root = os.environ.get(CORE_ROOT_ENV, "").strip()
    session_id = os.environ.get(SESSION_ID_ENV, "").strip()
    profile = os.environ.get(PROFILE_ENV, "").strip()

    if (
        not expected_digest
        or lane not in ("meta", "ml")
        or not raw_core_root
        or not session_id
        or profile != "study"
    ):
        sys.stderr.write("study worker: missing or invalid spawn configuration\n")
        return 2

    core_root = Path(os.path.realpath(raw_core_root))
    _verify_worker_execution_identity(core_root)

    proto_in = sys.stdin
    proto_out = sys.stdout

    raw_handshake = proto_in.readline()
    if not raw_handshake:
        return 2
    try:
        hs = loads_strict(raw_handshake)
    except ValueError:
        return 2
    if not isinstance(hs, dict) or hs.get("op") != "handshake":
        return 2
    token = hs.get("token")
    if not isinstance(token, str) or not token:
        return 2
    actual_digest = hashlib.sha256(token.encode("ascii", errors="ignore")).hexdigest()
    if not hmac.compare_digest(actual_digest, expected_digest):
        return 2
    if (
        hs.get("lane") != lane
        or hs.get("core_root") != str(core_root)
        or hs.get("session_id") != session_id
        or hs.get("profile") != profile
    ):
        return 2
    expected_code_gen = hs.get("code_generation")
    if expected_code_gen is not None:
        if not isinstance(expected_code_gen, str) or not expected_code_gen:
            return 2
        if code_tree_generation(core_root) != expected_code_gen:
            _write_frame(
                proto_out,
                {
                    "ok": False,
                    "code_generation_changed": True,
                    "error": "code generation mismatch during worker handshake",
                },
            )
            return 2

    # Strip spawn-only handshake markers before snapshotting baseline env.
    for key in (
        HANDSHAKE_ENV,
        LANE_ENV,
        CORE_ROOT_ENV,
        SESSION_ID_ENV,
        PROFILE_ENV,
        SITE_PATHS_ENV,
    ):
        os.environ.pop(key, None)
    if lane == "ml":
        # Stage 1G-2 / Stage 3 mandatory invariant: ml_worker ALWAYS enforces full
        # cryptographic SHA-256 verification once on first mmap bundle load; an
        # inherited host env value (e.g. "stat") MUST NOT downgrade verification.
        os.environ["LOS_SEMANTIC_MMAP_VERIFY"] = "full"
    baseline_env = dict(os.environ)

    os.chdir(core_root)
    _write_frame(proto_out, {"ok": True, "pid": os.getpid(), "lane": lane})

    while True:
        line = proto_in.readline()
        if not line:
            break
        try:
            req = loads_strict(line)
        except ValueError:
            _write_frame(proto_out, {"ok": False, "error": "malformed request JSON"})
            return 2
        if not isinstance(req, dict):
            _write_frame(proto_out, {"ok": False, "error": "request must be JSON object"})
            return 2
        op = req.get("op")
        if op == "shutdown":
            _reset_module_globals(clear_caches=True)
            _write_frame(proto_out, {"ok": True, "shutdown": True})
            return 0
        if op != "run":
            _write_frame(proto_out, {"ok": False, "error": f"unknown op {op!r}"})
            return 2
        if expected_code_gen is not None and code_tree_generation(core_root) != expected_code_gen:
            _reset_module_globals(clear_caches=True)
            _write_frame(
                proto_out,
                {
                    "ok": False,
                    "code_generation_changed": True,
                    "error": "code generation changed during computational session",
                },
            )
            return 0

        raw_argv = req.get("argv")
        raw_cwd = req.get("cwd")
        raw_env = req.get("env")
        if (
            not isinstance(raw_argv, list)
            or not all(isinstance(x, str) for x in raw_argv)
            or not isinstance(raw_cwd, str)
            or not raw_cwd
            or (raw_env is not None and not isinstance(raw_env, dict))
        ):
            _write_frame(proto_out, {"ok": False, "error": "invalid run request"})
            continue

        overrides: dict[str, str] = {}
        if isinstance(raw_env, dict):
            for k, v in raw_env.items():
                if isinstance(k, str) and isinstance(v, str) and k in PER_REQUEST_ENV_KEYS:
                    if lane == "ml" and k == "LOS_SEMANTIC_MMAP_VERIFY":
                        continue
                    overrides[k] = v

        no_cache_req = overrides.get("LOS_NO_CACHE") == "1" or baseline_env.get("LOS_NO_CACHE") == "1"
        from learning_os.store.diagnostics import tracer

        req_trace_id = ""
        _restore_environment(baseline_env, overrides)
        _reset_module_globals(clear_caches=no_cache_req)
        try:
            os.chdir(raw_cwd)
            # Genuinely empty Context per request (NEVER copy_context()).
            req_ctx = contextvars.Context()
            exit_code, stdout_text, stderr_text, overflow = req_ctx.run(
                _dispatch_one, list(raw_argv), lane, core_root
            )
            req_trace_id = tracer.operation().trace_id
        finally:
            _reset_module_globals(clear_caches=no_cache_req)
            _restore_environment(baseline_env)
            with contextlib.suppress(OSError):
                os.chdir(core_root)

        _assert_outer_context_clean()
        if lane == "meta" and "onnxruntime" in sys.modules:
            _write_frame(
                proto_out,
                {"ok": False, "error": "meta worker unexpectedly imported onnxruntime"},
            )
            return 2

        _write_frame(
            proto_out,
            {
                "ok": True,
                "exit_code": exit_code,
                "stdout": stdout_text,
                "stderr": stderr_text,
                "overflow": overflow,
                "context_clean": True,
                "trace_id": req_trace_id,
            },
        )
        if overflow is not None:
            return 0
    _reset_module_globals(clear_caches=True)
    return 0


def main() -> int:
    return _serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
