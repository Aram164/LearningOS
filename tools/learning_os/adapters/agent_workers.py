"""Persistent spawn workers for contiguous, explicitly safe read waves."""
from __future__ import annotations

import contextlib
import json
import multiprocessing
import os
import resource
import sys
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from multiprocessing.connection import Connection, wait
from pathlib import Path
from typing import Protocol

from learning_os.app.read_session import ReadSession, dependency_pin
from learning_os.domain.codes import DEADLINE_EXPIRED, READ_WAVE_FAILED, SNAPSHOT_CONFLICT

Raw = tuple[int, str, str]


class Channel(Protocol):
    def send(self, value: object) -> None: ...
    def recv(self) -> object: ...
    def close(self) -> None: ...


class _WorkerProcess(Protocol):
    @property
    def pid(self) -> int | None: ...
    def is_alive(self) -> bool: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def join(self, timeout: float | None = None) -> None: ...


class _Closable(Protocol):
    def close(self) -> None: ...


def _worker_run(connection: Channel, root_text: str, tasks: list[tuple[int, list[str]]],
            session_id: str | None, expected: str, deadline: float, load_counter: list[int]) -> None:
    from learning_os.adapters.cli import invoke_outcome
    from learning_os.adapters.cli_parser import build_parser
    from learning_os.app.projection import fresh_manifest_and_repo
    from learning_os.app.registry import REGISTRY

    os.environ["LOS_WORKER_DEFER_RECOVERY"] = "1"
    if session_id is not None:
        os.environ["LOS_SESSION_ID"] = session_id
    root = Path(root_text)
    results: list[tuple[int, Raw, int]] = []
    parser = build_parser()
    try:
        if dependency_pin(root) != expected:
            raise ValueError("inputs changed before worker admission")
        session = ReadSession(root)
        with session.activate(lambda: fresh_manifest_and_repo(root)):
            for ordinal, argv in tasks:
                if time.monotonic() >= deadline:
                    results.append((ordinal, (3, json.dumps({"ok": False, "error": {
                        "code": DEADLINE_EXPIRED, "retryable": False}}), ""), 0))
                    continue
                begin = time.monotonic()
                args = parser.parse_args(["--root", root_text, *argv])
                operation_name = getattr(args, "_operation", "")
                from learning_os.app.handlers import ensure_registered

                ensure_registered(operation_name)
                entry = REGISTRY.get(operation_name)
                if Path(args.root).resolve() != root or entry is None or not entry.parallel_safe or entry.kind not in ("query", "tool") or getattr(args, "feed", None):
                    raise ValueError("operation is not admitted as a parallel read")
                outcome = invoke_outcome(args)
                results.append((ordinal, (outcome.exit_code, outcome.stdout, outcome.stderr), round((time.monotonic() - begin) * 1000)))
            if not session.unchanged():
                raise ValueError("inputs changed during read wave")
        connection.send((results, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024), load_counter[0]))
    except BaseException as exc:
        connection.send(([(ordinal, (3, json.dumps({"ok": False, "error": {
            "code": READ_WAVE_FAILED, "message": str(exc), "retryable": True}}), ""), 0)
            for ordinal, _ in tasks], 0, load_counter[0]))
    finally:
        connection.close()


def _worker(connection: Channel, root_text: str, tasks: list[tuple[int, list[str]]],
            session_id: str | None, expected: str, deadline: float) -> None:
    from learning_os.store.loading import count_repo_loads

    with count_repo_loads() as counter:
        _worker_run(connection, root_text, tasks, session_id, expected, deadline, counter)


def _fail_owned(owned: set[int], seen: set[int], result: list[Raw], code: str) -> None:
    for ordinal in sorted(owned - seen):
        result[ordinal] = _failed_result(code)
        seen.add(ordinal)


def _drain_workers[SendT, RecvT](
    connections: Sequence[Connection[SendT, RecvT]],
    owned: list[set[int]],
    *,
    result: list[Raw],
    seen: set[int],
    started: float,
    timeout_s: float,
    resource_stats: dict[str, int] | None = None,
    elapsed_times: dict[int, int] | None = None,
) -> None:
    """Collect one answer per worker connection, validating ownership.

    A closed pipe is abnormal termination (``READ_WAVE_FAILED``), never a
    silent pass; a structurally broken envelope or row set fails only the
    sending worker's unfilled tasks. Tasks still unanswered at the deadline
    keep their ``DEADLINE_EXPIRED`` default. A snapshot conflict is decided
    by the caller after the drain.
    """
    pending = set(connections)
    while pending:
        remaining = timeout_s - (time.monotonic() - started)
        if remaining <= 0:
            break
        ready = wait(list(pending), timeout=remaining)
        if not ready:
            break
        for connection in list(pending):
            if connection not in ready:
                continue
            worker = connections.index(connection)
            try:
                envelope = connection.recv()
            except (EOFError, OSError, ValueError, TypeError):
                _fail_owned(owned[worker], seen, result, READ_WAVE_FAILED)
                pending.remove(connection)
                continue
            if not isinstance(envelope, tuple) or len(envelope) != 3:
                _fail_owned(owned[worker], seen, result, READ_WAVE_FAILED)
                pending.remove(connection)
                continue
            values, peak, loads = envelope
            if (not isinstance(peak, int) or isinstance(peak, bool)
                    or not isinstance(loads, int) or isinstance(loads, bool)):
                _fail_owned(owned[worker], seen, result, READ_WAVE_FAILED)
                pending.remove(connection)
                continue
            rows = _valid_worker_rows(values, owned[worker], seen)
            if rows is None:
                _fail_owned(owned[worker], seen, result, READ_WAVE_FAILED)
                pending.remove(connection)
                continue
            if resource_stats is not None:
                resource_stats["worker_model_loads"] = resource_stats.get("worker_model_loads", 0) + loads
                resource_stats["worker_peak_rss_sum_upper_bound_bytes"] = resource_stats.get("worker_peak_rss_sum_upper_bound_bytes", 0) + peak
                resource_stats["worker_peak_rss_max_bytes"] = max(resource_stats.get("worker_peak_rss_max_bytes", 0), peak)
            for ordinal, outcome, elapsed in rows:
                result[ordinal] = outcome
                if elapsed_times is not None:
                    elapsed_times[ordinal] = elapsed
            # The worker speaks once: tasks it did not report did not
            # merely run out of time.
            _fail_owned(owned[worker], seen, result, READ_WAVE_FAILED)
            pending.remove(connection)


def _teardown_workers(
    children: Sequence[_WorkerProcess],
    connections: Sequence[_Closable],
) -> None:
    """Phased teardown: terminate every survivor at once, share one grace
    deadline, then kill what remains and join bounded.

    Only the enforced defer-recovery workers can be terminated here. A
    worker that cannot be confirmed terminated is reported, never claimed
    as cleaned up.
    """
    for process in children:
        if process.is_alive():
            process.terminate()
    grace_deadline = time.monotonic() + 5.0
    while time.monotonic() < grace_deadline and any(process.is_alive() for process in children):
        time.sleep(0.02)
    for process in children:
        if process.is_alive():
            process.kill()
    unreaped: list[int | None] = []
    for process in children:
        process.join(timeout=5.0)
        if process.is_alive():
            unreaped.append(process.pid)
    for connection in connections:
        with contextlib.suppress(OSError):
            connection.close()
    if unreaped:
        raise RuntimeError(
            f"parallel read workers survived SIGKILL and cannot be "
            f"confirmed terminated: {unreaped}"
        )


def _failed_result(code: str) -> Raw:
    return (3, json.dumps({"ok": False, "error": {
        "code": code, "retryable": code != DEADLINE_EXPIRED}}), "")


def _valid_worker_rows(values: object, owned: set[int], seen: set[int],
                       ) -> list[tuple[int, Raw, int]] | None:
    """Validated ``(ordinal, outcome, elapsed)`` rows, or ``None`` when malformed.

    Every row must name an ordinal assigned to this worker that no earlier
    row already filled, and carry a well-shaped outcome. Unexpected or
    duplicate ordinals are rejected row by row — never written over another
    worker's result — while a structurally broken message is rejected whole.
    """
    if not isinstance(values, list):
        return None
    rows: list[tuple[int, Raw, int]] = []
    fresh: set[int] = set()
    for item in values:
        if not isinstance(item, tuple) or len(item) != 3:
            return None
        ordinal, outcome, elapsed = item
        if not isinstance(ordinal, int) or isinstance(ordinal, bool):
            return None
        if ordinal not in owned or ordinal in seen or ordinal in fresh:
            continue
        if (not isinstance(outcome, tuple) or len(outcome) != 3
                or not isinstance(outcome[0], int)
                or isinstance(outcome[0], bool)
                or not isinstance(outcome[1], str)
                or not isinstance(outcome[2], str)):
            return None
        if not isinstance(elapsed, int) or isinstance(elapsed, bool):
            return None
        fresh.add(ordinal)
        rows.append((ordinal, outcome, elapsed))
    seen.update(fresh)
    return rows


def parallel_reads(root: Path, argvs: list[list[str]], workers: int,
                   executor: Callable[[list[str]], Raw] | None = None, *,
                   timeout_s: float = 120, session_id: str | None = None,
                   process_counter: list[int] | None = None,
                   resource_stats: dict[str, int] | None = None,
                   elapsed_times: dict[int, int] | None = None) -> list[Raw]:
    # The injected API is only a test seam; production never threads CLI execution.
    if executor is not None:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(executor, argvs))
    from learning_os.app.lock import operator_lock
    from learning_os.app.projection import publish
    from learning_os.app.projection_readiness import observe

    started = time.monotonic()
    with operator_lock(root):
        if not observe(root)["published"]:
            publish(root)
    expected = dependency_pin(root)
    context = multiprocessing.get_context("spawn")
    children = []
    connections = []
    owned: list[set[int]] = []
    tasks = list(enumerate(argvs))
    count = min(workers, len(tasks))
    result: list[Raw] = [_failed_result(DEADLINE_EXPIRED) for _ in tasks]
    seen: set[int] = set()
    try:
        for number in range(count):
            if time.monotonic() - started >= timeout_s:
                break
            parent, child = context.Pipe(duplex=False)
            assigned = tasks[number::count]
            process = context.Process(target=_worker, args=(
                child, str(root.resolve()), assigned, session_id, expected, started + timeout_s))
            process.start()
            if process_counter is not None:
                process_counter[0] += 1
            child.close()
            children.append(process)
            connections.append(parent)
            # Explicit ownership: this connection may only fill its own
            # assigned task ordinals; anything else is rejected below.
            owned.append({ordinal for ordinal, _ in assigned})
        _drain_workers(
            connections,
            owned,
            result=result,
            seen=seen,
            started=started,
            timeout_s=timeout_s,
            resource_stats=resource_stats,
            elapsed_times=elapsed_times,
        )
        if dependency_pin(root) != expected:
            return [_failed_result(SNAPSHOT_CONFLICT) for _ in tasks]
        return result
    finally:
        _teardown_workers(children, connections)
