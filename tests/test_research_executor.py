"""Managed research executor: typed requests, bounded execution, terminal outcomes."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import pytest
import yaml
from repo_builders import (
    _add_material_overview,
    add_curriculum,
    write_minimal_pdf,
    write_yaml,
)

from learning_os.adapters.research_executor import (
    ExecutionBudget,
    ExecutionLimits,
    FailureKind,
    MaterialSpanRequest,
    OutcomeState,
    ResearchExecutor,
    managed_child_env,
    material_span_argv,
    parse_material_span_request,
)
from learning_os.domain.material_refs import unit_routes
from learning_os.store.loader import load_repo

REPO_ROOT = Path(__file__).resolve().parent.parent
VALID_COMPACT = {
    "schema_version": 1,
    "snapshot_id": "sha256:" + "a" * 64,
    "contract": "material-span-compact-v1",
    "unit_id": None,
    "module_id": None,
    "route_id": None,
    "source_id": None,
    "material": "x.pdf",
    "locator": None,
    "url": None,
    "availability": "local-observed",
    "next_action": None,
    "spans": [
        {
            "material": "x.pdf",
            "format": "pdf",
            "file_sha256": "sha256:" + "b" * 64,
            "extraction": "complete",
            "pages": [1],
            "page_total": 3,
        }
    ],
}


def _write_fake_cli(tmp_path: Path) -> Path:
    script = tmp_path / "fake_los.py"
    script.write_text(
        "import json, os, subprocess, sys, time\n"
        f"VALID = {VALID_COMPACT!r}\n"
        "mode = sys.argv[1]\n"
        "VALID['material'] = VALID['spans'][0]['material'] = mode + '.pdf'\n"
        "if mode == 'bounded':\n"
        "    time.sleep(0.12)\n"
        "    sys.stdout.write(json.dumps(VALID)); sys.stdout.flush()\n"
        "elif mode == 'ok':\n"
        "    sys.stdout.write(json.dumps(VALID)); sys.stdout.flush()\n"
        "elif mode == 'fragmented':\n"
        "    data = json.dumps(VALID).encode()\n"
        "    for i in range(0, len(data), 19):\n"
        "        sys.stdout.buffer.write(data[i:i + 19]); sys.stdout.buffer.flush()\n"
        "        time.sleep(0.002)\n"
        "elif mode == 'nonzero':\n"
        "    sys.stderr.write('boom-diagnostic\\n'); sys.stderr.flush()\n"
        "    raise SystemExit(7)\n"
        "elif mode == 'sleep':\n"
        "    time.sleep(60)\n"
        "elif mode == 'flood_out':\n"
        "    sys.stdout.write('x' * 200000); sys.stdout.flush(); time.sleep(60)\n"
        "elif mode == 'flood_err':\n"
        "    sys.stderr.write('x' * 200000); sys.stderr.flush(); time.sleep(60)\n"
        "elif mode == 'bad_json':\n"
        "    sys.stdout.write('{not-json'); sys.stdout.flush()\n"
        "elif mode == 'duplicate':\n"
        "    sys.stdout.write('{\"a\":1,\"a\":2}'); sys.stdout.flush()\n"
        "elif mode == 'array':\n"
        "    sys.stdout.write('[]'); sys.stdout.flush()\n"
        "elif mode == 'wrong_contract':\n"
        "    bad = dict(VALID); bad['contract'] = 'material-span-v1'\n"
        "    sys.stdout.write(json.dumps(bad)); sys.stdout.flush()\n"
        "elif mode == 'grandchild':\n"
        "    ready, pid_file = sys.argv[2], sys.argv[3]\n"
        "    code = 'import signal, time\\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\\ntime.sleep(60)\\n'\n"
        "    gc = subprocess.Popen([sys.executable, '-c', code])\n"
        "    open(ready, 'w').write(str(os.getpid()))\n"
        "    open(pid_file, 'w').write(str(gc.pid))\n"
        "    time.sleep(60)\n"
        "elif mode == 'stubborn':\n"
        "    ready, pid_file = sys.argv[2], sys.argv[3]\n"
        "    import signal\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    code = 'import signal, time\\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\\ntime.sleep(60)\\n'\n"
        "    gc = subprocess.Popen([sys.executable, '-c', code])\n"
        "    open(ready, 'w').write(str(os.getpid()))\n"
        "    open(pid_file, 'w').write(str(gc.pid))\n"
        "    time.sleep(60)\n"
        "else:\n"
        "    raise SystemExit('unknown mode')\n",
        encoding="utf-8",
    )
    return script


class _ScriptedExecutor(ResearchExecutor):
    def __init__(
        self,
        tmp_path: Path,
        *,
        extra_args: list[str] | None = None,
        **kwargs: object,
    ) -> None:
        self._script = _write_fake_cli(tmp_path)
        self._extra_args = extra_args or []
        super().__init__(
            tmp_path / "unused-data-root",
            core_root=REPO_ROOT,
            python=Path(sys.executable),
            **kwargs,  # type: ignore[arg-type]
        )

    def build_argv(self, request: MaterialSpanRequest) -> list[str]:
        return [
            str(self.python),
            "-I",
            str(self._script),
            Path(request.material or "ok.pdf").stem,
            *self._extra_args,
        ]


def _request(mode: str) -> dict[str, object]:
    return {"material": mode + ".pdf", "pages": "pdf p. 1"}


def _wait_dead(pid: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        assert time.monotonic() < deadline, f"process {pid} survived cleanup"
        time.sleep(0.05)


def _setup_demo_material(root: Path) -> Path:
    add_curriculum(root)
    _add_material_overview(root)
    sources_path = root / "sources/sources.yaml"
    sources = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(sources_path, sources)
    material = root.parent / "materials/demo/lecture-01.pdf"
    write_minimal_pdf(material, ["Managed research span evidence"])
    return material


def _route(root: Path) -> str:
    repo = load_repo(root)
    routes = unit_routes(
        repo.module_source_maps["module-demo"], "module-demo", "unit-demo-l01"
    )
    assert len(routes) == 1
    return str(routes[0]["id"])


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ([], "request:not_an_object"),
        ({"material": "x.pdf", "pages": "pdf p. 1", "shell": "ls"},
         "shell:unknown_field"),
        ({"material": "/etc/passwd", "pages": "pdf p. 1"},
         "material:not_relative_materials_path"),
        ({"material": "../secret.pdf", "pages": "pdf p. 1"},
         "material:not_relative_materials_path"),
        ({"material": "a\\b.pdf", "pages": "pdf p. 1"},
         "material:not_relative_materials_path"),
        ({"material": "-x.pdf", "pages": "pdf p. 1"},
         "material:leading_dash"),
        ({"material": "x.pdf"}, "pages:required_with_material"),
        ({"material": "x.pdf", "unit": "u"}, "material:conflicting_form"),
        ({"material": "x.pdf", "pages": "pdf p. 1\n"},
         "pages:control_character"),
        ({"material": "x.pdf", "pages": "p" * 257},
         "pages:empty_or_too_long"),
        ({"material": "x.pdf", "pages": "pdf p. 1", "file_sha256": "abc"},
         "file_sha256:invalid_digest"),
        ({"material": "x.pdf", "pages": "pdf p. 1", "compact": "yes"},
         "compact:not_a_boolean"),
        ({"route": "r"}, "unit:required"),
        ({"unit": "u"}, "route:required"),
    ],
)
def test_invalid_requests_fail_before_any_spawn(
    tmp_path: Path, payload: object, reason: str
) -> None:
    class _Exploding(ResearchExecutor):
        def build_argv(self, request: MaterialSpanRequest) -> list[str]:
            raise AssertionError("must not build a command for an invalid request")

    executor = _Exploding(
        tmp_path / "unused-data-root",
        core_root=REPO_ROOT,
        python=Path(sys.executable),
        budget=ExecutionBudget(1),
    )
    outcome = executor.execute(payload)
    assert outcome.state is OutcomeState.FAILED
    assert outcome.failure is FailureKind.INVALID_REQUEST
    assert outcome.reason == reason
    assert outcome.exit_code is None
    assert outcome.result is None
    assert outcome.stdout_bytes == 0 and outcome.stderr_bytes == 0
    assert outcome.cleanup_ok is True
    assert executor.budget.active == 0 and executor.budget.peak_active == 0


def test_argv_construction_and_child_environment_are_explicit() -> None:
    digest = "sha256:" + "b" * 64
    material_request = parse_material_span_request({
        "material": "papers/a.pdf",
        "pages": "pdf p. 14",
        "file_sha256": digest,
    })
    assert material_request.compact is True
    argv = material_span_argv(
        Path("/venv/python"),
        Path("/repo/tools/los.py"),
        Path("/data"),
        material_request,
    )
    assert argv == [
        "/venv/python", "-I", "-B", "/repo/tools/los.py", "--root", "/data",
        "material-span", "--material", "papers/a.pdf", "--extract",
        "--pages", "pdf p. 14", "--file-sha256", digest, "--compact",
    ]

    route_request = parse_material_span_request({
        "unit": "unit-demo-l01",
        "route": "route-1",
        "pages": "pdf pp. 2-3",
        "compact": False,
    })
    route_argv = material_span_argv(
        Path("/venv/python"), Path("/repo/tools/los.py"), Path("/data"), route_request
    )
    assert route_argv == [
        "/venv/python", "-I", "-B", "/repo/tools/los.py", "--root", "/data",
        "material-span", "unit-demo-l01", "route-1", "--extract",
        "--pages", "pdf pp. 2-3",
    ]

    env = managed_child_env({
        "PATH": "/usr/bin",
        "LOS_TRACE_STORE_DENY": "1",
        "LOS_GATE_SOCK": "/tmp/broker.sock",
        "LOS_STUDY_STAGED_MANIFEST": "/tmp/staged",
        "LOS_STUDY_FENCE_CORE": "/repo",
        "LOS_STUDY_FENCE_SCRATCH": "/scratch",
        "LOS_KEEPER_INGRESS_SHA256": "x",
        "LOS_RESEARCH_INGRESS_SHA256": "y",
        "LOS_TRACE_DEBUG_FILE": "/tmp/debug.jsonl",
        "LOS_TRACE_OWNED": "owned",
        "LOS_RESEARCH_VIEW": "/tmp/view",
        "LOS_SEAL_GUARDS_STDIN": "1",
        "LOS_SOME_FUTURE_CAPABILITY": "yes",
        "LOS_OBSERVATIONS": "/tmp/obs",
        "LOS_OBSERVATIONS_PATH": "/tmp/obs2",
        "AWS_SECRET_ACCESS_KEY": "secret",
        "PYTHONPATH": "/evil",
    })
    assert env["PATH"] == "/usr/bin"
    assert env["LOS_TRACE_STORE_DENY"] == "1"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    for dropped in (
        "LOS_GATE_SOCK", "LOS_STUDY_STAGED_MANIFEST", "LOS_STUDY_FENCE_CORE",
        "LOS_STUDY_FENCE_SCRATCH", "LOS_KEEPER_INGRESS_SHA256",
        "LOS_RESEARCH_INGRESS_SHA256", "LOS_TRACE_DEBUG_FILE",
        "LOS_TRACE_OWNED", "LOS_RESEARCH_VIEW", "LOS_SEAL_GUARDS_STDIN",
        "LOS_SOME_FUTURE_CAPABILITY", "LOS_OBSERVATIONS",
        "LOS_OBSERVATIONS_PATH", "AWS_SECRET_ACCESS_KEY", "PYTHONPATH",
    ):
        assert dropped not in env


def test_executor_enforces_trace_store_denial_and_child_writes_no_diagnostics(
    mini_repo: Path, tmp_path: Path
) -> None:
    _setup_demo_material(mini_repo)
    debug_sink = tmp_path / "debug.jsonl"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "LOS_TRACE_DEBUG_FILE": str(debug_sink),
        "LOS_TRACE_STORE_DENY": "1",
    }
    executor = ResearchExecutor(
        mini_repo,
        core_root=REPO_ROOT,
        python=Path(sys.executable),
        env=env,
        limits=ExecutionLimits(timeout_s=30.0),
    )
    assert str(mini_repo.resolve()) in executor._env["LOS_TRACE_STORE_DENY"].split(os.pathsep)
    outcome = executor.execute({
        "material": "demo/lecture-01.pdf",
        "pages": "pdf p. 1",
    })
    assert outcome.state is OutcomeState.COMPLETED, outcome.to_dict()
    assert not (mini_repo / "operations" / "diagnostics").exists()
    assert not debug_sink.exists()


def test_real_material_span_completes_compact_and_full_schemas(mini_repo: Path) -> None:
    _setup_demo_material(mini_repo)
    executor = ResearchExecutor(
        mini_repo,
        core_root=REPO_ROOT,
        python=Path(sys.executable),
        limits=ExecutionLimits(timeout_s=30.0),
        budget=ExecutionBudget(2),
    )
    compact = executor.execute({
        "material": "demo/lecture-01.pdf",
        "pages": "pdf p. 1",
    })
    assert compact.state is OutcomeState.COMPLETED, compact.to_dict()
    assert compact.failure is None
    assert compact.exit_code == 0
    assert compact.cleanup_ok is True
    assert compact.result is not None
    assert compact.result["contract"] == "material-span-compact-v1"
    spans = compact.result["spans"]
    assert isinstance(spans, list)
    assert "Managed research span evidence" in spans[0]["excerpt"]
    assert spans[0]["material"] == "demo/lecture-01.pdf"

    full = executor.execute({
        "unit": "unit-demo-l01",
        "route": _route(mini_repo),
        "compact": False,
    })
    assert full.state is OutcomeState.COMPLETED, full.to_dict()
    assert full.failure is None
    assert full.result is not None
    assert full.result["contract"] == "material-span-v1"
    assert full.result["unit_id"] == "unit-demo-l01"
    assert executor.budget.active == 0


def test_fragmented_valid_output_is_collected_and_checked(tmp_path: Path) -> None:
    executor = _ScriptedExecutor(tmp_path, limits=ExecutionLimits(timeout_s=5.0))
    outcome = executor.execute(_request("fragmented"))
    assert outcome.state is OutcomeState.COMPLETED
    assert outcome.failure is None
    assert outcome.result is not None
    assert outcome.result["contract"] == "material-span-compact-v1"
    assert outcome.cleanup_ok is True
    assert executor.budget.active == 0


@pytest.mark.parametrize(
    ("mode", "failure", "reason", "exit_code"),
    [
        ("nonzero", FailureKind.EXIT_NONZERO, None, 7),
        ("bad_json", FailureKind.MALFORMED_RESULT, "json", 0),
        ("duplicate", FailureKind.MALFORMED_RESULT, "json", 0),
        ("array", FailureKind.MALFORMED_RESULT, "not_an_object", 0),
        (
            "wrong_contract",
            FailureKind.CONTRACT_MISMATCH,
            "material-span-compact.schema.json",
            0,
        ),
    ],
)
def test_terminal_failures_are_classified_without_leaking_budget(
    tmp_path: Path,
    mode: str,
    failure: FailureKind,
    reason: str | None,
    exit_code: int,
) -> None:
    executor = _ScriptedExecutor(tmp_path, limits=ExecutionLimits(timeout_s=5.0))
    outcome = executor.execute(_request(mode))
    assert outcome.state is OutcomeState.FAILED
    assert outcome.failure is failure
    if reason is not None:
        assert outcome.reason == reason
    assert outcome.exit_code == exit_code
    assert outcome.result is None
    assert outcome.cleanup_ok is True
    assert executor.budget.active == 0
    if mode == "nonzero":
        assert outcome.stderr_excerpt == "boom-diagnostic\n"
        assert outcome.stderr_bytes == len("boom-diagnostic\n")


def test_spawn_failure_is_terminal_and_releases_the_budget(tmp_path: Path) -> None:
    class _MissingInterpreter(ResearchExecutor):
        def build_argv(self, request: MaterialSpanRequest) -> list[str]:
            return [str(tmp_path / "no-such-python"), "fake-script"]

    executor = _MissingInterpreter(
        tmp_path / "unused-data-root",
        core_root=REPO_ROOT,
        python=Path(sys.executable),
        budget=ExecutionBudget(1),
    )
    outcome = executor.execute(_request("ok"))
    assert outcome.state is OutcomeState.FAILED
    assert outcome.failure is FailureKind.SPAWN_FAILED
    assert outcome.reason == "oserror"
    assert outcome.exit_code is None
    assert outcome.result is None
    assert outcome.cleanup_ok is True
    assert executor.budget.active == 0


@pytest.mark.parametrize(
    ("mode", "limits", "stream"),
    [
        ("flood_out", ExecutionLimits(timeout_s=5.0, max_stdout=64, max_stderr=4096),
         "stdout"),
        ("flood_err", ExecutionLimits(timeout_s=5.0, max_stdout=4096, max_stderr=64),
         "stderr"),
    ],
)
def test_output_overflow_is_bounded_and_cleaned(
    tmp_path: Path, mode: str, limits: ExecutionLimits, stream: str
) -> None:
    executor = _ScriptedExecutor(tmp_path, limits=limits)
    outcome = executor.execute(_request(mode))
    assert outcome.state is OutcomeState.FAILED
    assert outcome.failure is FailureKind.OUTPUT_LIMIT
    assert outcome.reason == stream
    assert outcome.result is None
    assert outcome.cleanup_ok is True
    assert executor.budget.active == 0


def test_timeout_is_terminal_and_cleans_the_child(tmp_path: Path) -> None:
    executor = _ScriptedExecutor(
        tmp_path, limits=ExecutionLimits(timeout_s=0.3)
    )
    started = time.monotonic()
    outcome = executor.execute(_request("sleep"))
    elapsed = time.monotonic() - started
    assert outcome.state is OutcomeState.FAILED
    assert outcome.failure is FailureKind.TIMEOUT
    assert outcome.result is None
    assert outcome.cleanup_ok is True
    assert elapsed < 5.0
    assert executor.budget.active == 0


def test_cancelled_while_queued_never_spawns(tmp_path: Path) -> None:
    executor = _ScriptedExecutor(tmp_path, budget=ExecutionBudget(1))
    cancel_event = threading.Event()
    cancel_event.set()
    outcome = executor.execute(_request("ok"), cancel_event=cancel_event)
    assert outcome.state is OutcomeState.CANCELLED
    assert outcome.failure is FailureKind.CANCELLED
    assert outcome.reason == "queued"
    assert outcome.exit_code is None
    assert outcome.result is None
    assert outcome.cleanup_ok is True
    assert executor.budget.active == 0 and executor.budget.peak_active == 0


def test_inflight_cancellation_kills_process_group_including_grandchild(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "ready"
    pid_file = tmp_path / "grandchild.pid"
    executor = _ScriptedExecutor(
        tmp_path,
        extra_args=[str(ready), str(pid_file)],
        limits=ExecutionLimits(timeout_s=30.0),
    )
    cancel_event = threading.Event()
    result: list[object] = []

    def run() -> None:
        result.append(executor.execute(_request("grandchild"), cancel_event=cancel_event))

    worker = threading.Thread(target=run)
    worker.start()
    deadline = time.monotonic() + 10
    while not (ready.exists() and pid_file.exists()):
        assert time.monotonic() < deadline, "fake child never became ready"
        time.sleep(0.02)
    leader_pid = int(ready.read_text(encoding="utf-8").strip())
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    cancel_event.set()
    worker.join(timeout=10)
    assert not worker.is_alive(), "cancellation did not return a terminal outcome"
    assert len(result) == 1
    outcome = result[0]
    assert outcome.state is OutcomeState.CANCELLED
    assert outcome.failure is FailureKind.CANCELLED
    assert outcome.result is None
    assert outcome.cleanup_ok is True
    assert executor.budget.active == 0
    _wait_dead(leader_pid)
    _wait_dead(grandchild_pid)


def test_52_concurrent_requests_all_terminal_bounded_and_zero_abandoned(
    tmp_path: Path,
) -> None:
    modes = (
        ["bounded"] * 40
        + ["nonzero"] * 2
        + ["bad_json"] * 2
        + ["wrong_contract"] * 2
        + ["flood_out"] * 2
        + ["sleep"] * 2
        + ["cancelled"] * 2
    )
    assert len(modes) == 52
    executor = _ScriptedExecutor(
        tmp_path,
        # Includes all seven queue waves now, as well as each child.
        limits=ExecutionLimits(timeout_s=4.0, max_stdout=2048, max_stderr=2048),
        budget=ExecutionBudget(8),
    )
    barrier = threading.Barrier(len(modes))
    outcomes: list[object] = [None] * len(modes)
    errors: list[BaseException] = []

    def run(index: int, mode: str) -> None:
        cancel_event = threading.Event()
        payload_mode = "sleep" if mode == "sleep" else mode
        if mode == "cancelled":
            cancel_event.set()
        try:
            barrier.wait(timeout=10)
            outcomes[index] = executor.execute(
                _request(payload_mode), cancel_event=cancel_event
            )
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(index, mode))
        for index, mode in enumerate(modes)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors
    assert all(not thread.is_alive() for thread in threads)
    assert all(outcome is not None for outcome in outcomes)
    assert len(outcomes) == len(modes) == 52
    assert executor.budget.active == 0
    assert 2 <= executor.budget.peak_active <= 8

    expected = {
        (OutcomeState.COMPLETED.value, None): 40,
        (OutcomeState.FAILED.value, FailureKind.EXIT_NONZERO.value): 2,
        (OutcomeState.FAILED.value, FailureKind.MALFORMED_RESULT.value): 2,
        (OutcomeState.FAILED.value, FailureKind.CONTRACT_MISMATCH.value): 2,
        (OutcomeState.FAILED.value, FailureKind.OUTPUT_LIMIT.value): 2,
        (OutcomeState.FAILED.value, FailureKind.TIMEOUT.value): 2,
        (OutcomeState.CANCELLED.value, FailureKind.CANCELLED.value): 2,
    }
    counts: Counter[tuple[str, str | None]] = Counter()
    accounted_by_mode: Counter[str] = Counter()
    for outcome in outcomes:
        assert outcome.cleanup_ok is True
        assert (outcome.state.value, outcome.failure.value if outcome.failure else None) in expected
        counts[(outcome.state.value, outcome.failure.value if outcome.failure else None)] += 1
        accounted_by_mode[Path(outcome.request["material"]).stem] += 1
        if outcome.state is OutcomeState.COMPLETED:
            assert outcome.result is not None
            assert outcome.result["contract"] == "material-span-compact-v1"
        else:
            assert outcome.result is None
    assert dict(counts) == expected
    assert sum(accounted_by_mode.values()) == 52
    assert accounted_by_mode["bounded"] == 40
    assert accounted_by_mode["sleep"] == 2
    assert accounted_by_mode["cancelled"] == 2
    assert executor.budget.active == 0


def test_real_argv_uses_isolated_no_bytecode_and_writes_nothing_to_core(tmp_path: Path) -> None:
    core = tmp_path / "core"
    (core / "tools").mkdir(parents=True)
    (core / "system").mkdir(parents=True)
    (core / "system" / "schema").symlink_to(REPO_ROOT / "system" / "schema")
    (core / "tools" / "helper.py").write_text(
        f"VALID = {VALID_COMPACT!r}\n", encoding="utf-8"
    )
    (core / "tools" / "los.py").write_text(
        "import json, os, sys\n"
        "sys.path.insert(0, os.path.dirname(__file__))\n"
        "from helper import VALID\n"
        "sys.stdout.write(json.dumps(VALID)); sys.stdout.flush()\n",
        encoding="utf-8",
    )
    data = tmp_path / "data"
    data.mkdir()
    executor = ResearchExecutor(
        data,
        core_root=core,
        python=Path(sys.executable),
        limits=ExecutionLimits(timeout_s=10.0),
    )
    outcome = executor.execute({"material": "x.pdf", "pages": "pdf p. 1"})
    assert outcome.state is OutcomeState.COMPLETED, outcome.to_dict()
    assert not list((core / "tools").glob("__pycache__"))
    assert not list(data.rglob("__pycache__"))


def test_cancel_all_deadline_kills_sigterm_ignoring_group_within_bound(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "ready"
    pid_file = tmp_path / "grandchild.pid"
    executor = _ScriptedExecutor(
        tmp_path,
        extra_args=[str(ready), str(pid_file)],
        limits=ExecutionLimits(timeout_s=30.0),
    )
    outcomes: list[object] = []
    worker = threading.Thread(
        target=lambda: outcomes.append(executor.execute(_request("stubborn"))),
        daemon=True,
    )
    worker.start()
    deadline = time.monotonic() + 10
    while not (ready.exists() and pid_file.exists()):
        assert time.monotonic() < deadline, "stubborn child never became ready"
        time.sleep(0.02)
    leader_pid = int(ready.read_text(encoding="utf-8").strip())
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    started = time.monotonic()
    assert executor.cancel_all(deadline_s=0.5) is True
    elapsed = time.monotonic() - started
    assert elapsed < 1.0
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert len(outcomes) == 1
    outcome = outcomes[0]
    # cancel_all is the server's termination primitive; the server's worker
    # cancellation event (set alongside it) is what classifies the outcome as
    # CANCELLED. Without that event the SIGKILL is reported as a terminal
    # failure, never silently as success.
    assert outcome.state is OutcomeState.FAILED
    assert outcome.failure is FailureKind.EXIT_NONZERO
    assert outcome.cleanup_ok is True
    assert executor.budget.active == 0
    _wait_dead(leader_pid)
    _wait_dead(grandchild_pid)


def test_uncertain_cleanup_stops_admission_for_the_shared_budget(tmp_path, monkeypatch):
    budget = ExecutionBudget(2)
    executor = _ScriptedExecutor(tmp_path, budget=budget)
    terminate = executor._terminate

    def uncertain(*args, **kwargs):
        assert terminate(*args, **kwargs)
        return False

    monkeypatch.setattr(executor, "_terminate", uncertain)
    outcome = executor.execute(_request("ok"))
    assert not outcome.cleanup_ok and outcome.failure == FailureKind.UNCERTAIN_TERMINATION
    assert budget.active == 1 and len(executor._active) == 1
    other = _ScriptedExecutor(tmp_path, budget=budget)
    monkeypatch.setattr(other, "build_argv", lambda _: pytest.fail("admitted after quarantine"))
    denied = other.execute(_request("ok"))
    assert denied.failure == FailureKind.UNCERTAIN_TERMINATION and denied.exit_code is None


def test_queue_deadline_never_launches_expired_work(tmp_path, monkeypatch):
    budget = ExecutionBudget(1)
    assert budget.acquire(deadline=time.monotonic() + 1) is None
    executor = _ScriptedExecutor(tmp_path, budget=budget, limits=ExecutionLimits(timeout_s=0.05))
    monkeypatch.setattr(executor, "build_argv", lambda _: pytest.fail("spawned after deadline"))
    result = executor.execute(_request("ok"))
    assert result.failure == FailureKind.TIMEOUT and result.exit_code is None
    assert result.duration_s >= 0.05 and budget.active == 1
    budget.release()


def test_eperm_cannot_confirm_cleanup(monkeypatch):
    from learning_os.adapters.process_group import _group_alive

    def denied(pgid, sig):
        raise PermissionError()

    monkeypatch.setattr(os, "killpg", denied)
    assert _group_alive(23)


@pytest.mark.parametrize(
    "change", ["material", "span", "digest", "page", "delivery", "link", "route"]
)
def test_schema_valid_but_unrelated_span_is_refused(tmp_path, change):
    executor = _ScriptedExecutor(tmp_path)
    payload = {"material": "x.pdf", "pages": "pdf p. 1", "file_sha256": "sha256:" + "b" * 64}
    span = dict(VALID_COMPACT["spans"][0])
    result = dict(VALID_COMPACT, spans=[span])
    if change == "material":
        result["material"] = "elsewhere.pdf"
    elif change == "span":
        span["material"] = "elsewhere.pdf"
    elif change == "digest":
        span["file_sha256"] = "sha256:" + "c" * 64
    elif change == "page":
        span["pages"] = [2]
    elif change == "delivery":
        span["pages_delivered"] = [3]
    elif change == "link":
        span["open_url"] = "obsidian://learningos-material?sha256=" + "b" * 64 + "&page=3"
    else:
        payload = {"unit": "unit-a", "route": "route-a"}
        result.pop("material")
        result.update(
            unit_id="unit-a", route_id="route-b", module_id="module-a", source_id="source-a"
        )
    from learning_os.store.contracts.json_schema import validate_contract

    validate_contract(REPO_ROOT, "material-span-compact.schema.json", result)
    parsed, failure, _ = executor._validate_result(
        json.dumps(result).encode(), parse_material_span_request(payload)
    )
    assert parsed is None and failure == FailureKind.CONTRACT_MISMATCH


def test_managed_place_handle_pins_index_digest_in_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from learning_os.adapters import research_executor

    digest = "abc123" + "0" * 58
    monkeypatch.setattr(
        research_executor,
        "resolve_doc_prefix",
        lambda _root, prefix: (digest, "course/book.pdf", 20) if prefix == "0123456789ab" else None,
    )
    executor = ResearchExecutor(tmp_path, core_root=Path("/repo"), python=Path("/venv/python"))
    request = parse_material_span_request({"place": "0123456789ab:14"})
    argv = executor.build_argv(request)
    assert "--file-sha256" in argv
    assert argv[argv.index("--file-sha256") + 1] == f"sha256:{digest}"
    # Already-pinned requests keep their own digest instead of replacing it.
    pinned = parse_material_span_request({
        "place": "0123456789ab:14", "file_sha256": "sha256:" + "f" * 64,
    })
    assert executor.resolve_place_handle(pinned) is pinned
