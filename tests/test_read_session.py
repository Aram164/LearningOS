"""ReadSession epoch, memo eligibility, and parallel-wave proof."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from learning_os.adapters.agent_workers import parallel_reads  # noqa: E402
from learning_os.app.read_session import ReadSession  # noqa: E402


def _root(tmp_path):
    gen = tmp_path / "generated"
    gen.mkdir(exist_ok=True)
    (gen / "manifest.json").write_text('{"_generated":{"snapshot_id":"s1"}}')
    (gen / "manifest.identity.json").write_text('{"snapshot_id":"s1"}')
    return tmp_path


def test_memo_hits_once_per_epoch_and_pin_change_misses(mini_repo):
    tmp_path = mini_repo
    s = ReadSession(_root(tmp_path))
    s.put(("inspect", "x"), {"ok": True})
    assert s.get(("inspect", "x")) == {"ok": True}
    assert s.hits == 1
    (_root(tmp_path) / "generated/manifest.json").write_text('{"_generated":{"snapshot_id":"s2"}}')
    assert s.get(("inspect", "x")) is None  # pin changed: no stale hit


def test_close_ends_epoch(mini_repo):
    tmp_path = mini_repo
    s = ReadSession(_root(tmp_path))
    s.put(("a",), 1)
    s.close()
    assert s.get(("a",)) is None


def test_parallel_reads_overlap_and_preserve_order(tmp_path):
    barrier = threading.Barrier(2)

    def slow(argv):
        barrier.wait(timeout=10)
        return 0, argv[0], ""

    out = parallel_reads(tmp_path, [["a"], ["b"]], 2, executor=slow)
    assert [r[1] for r in out] == ["a", "b"]  # overlap proved by barrier


def _failed(code):
    return (3, json.dumps({"ok": False, "error": {"code": code}}), "")


def _drain(connections, owned, count, **kwargs):
    from learning_os.adapters.agent_workers import _drain_workers
    from learning_os.domain.codes import DEADLINE_EXPIRED

    result = [_failed(DEADLINE_EXPIRED) for _ in range(count)]
    seen: set[int] = set()
    params = {"result": result, "seen": seen, "started": time.monotonic(),
              "timeout_s": 5.0}
    params.update(kwargs)
    _drain_workers(connections, owned, **params)
    return result


def _pipe_pair():
    import multiprocessing

    return multiprocessing.get_context("spawn").Pipe(duplex=False)


def test_worker_results_validate_ownership_and_shape():
    from learning_os.adapters.agent_workers import _valid_worker_rows

    seen: set[int] = set()
    rows = _valid_worker_rows(
        [(0, (0, "out", ""), 7), (1, (1, "err", "e"), 9)], {0, 1}, seen)
    assert [(ordinal, outcome) for ordinal, outcome, _ in rows] == [
        (0, (0, "out", "")), (1, (1, "err", "e"))]
    assert seen == {0, 1}
    # Forged, duplicate and out-of-range ordinals are rejected, not written.
    assert _valid_worker_rows([(2, (0, "x", ""), 1)], {0, 1}, set()) == []
    assert _valid_worker_rows(
        [(0, (0, "a", ""), 1), (0, (0, "b", ""), 2)], {0}, set()) == [
        (0, (0, "a", ""), 1)]
    assert _valid_worker_rows("garbage", {0}, set()) is None
    assert _valid_worker_rows([(0, "not-a-triple", 1)], {0}, set()) is None
    assert _valid_worker_rows([(True, (0, "", ""), 1)], {0}, set()) is None
    assert _valid_worker_rows([(0, (0, "", ""), True)], {0}, set()) is None
    assert _valid_worker_rows([(0, (0, "", 5), 1)], {0}, set()) is None


def test_drain_accepts_owned_results_and_rejects_forged_ordinals():
    from learning_os.domain.codes import DEADLINE_EXPIRED

    parent, child = _pipe_pair()
    child.send(([(0, (0, "a-out", ""), 3)], 100, 1))
    child.close()
    result = _drain([parent], [{0, 1}], 3)
    assert result[0] == (0, "a-out", "")
    # The worker spoke once with a short answer: its unreported task failed,
    # it did not merely run out of time. Slot 2 belongs to no worker.
    assert json.loads(result[1][1])["error"]["code"] == "READ_WAVE_FAILED"
    assert json.loads(result[2][1])["error"]["code"] == DEADLINE_EXPIRED

    parent, child = _pipe_pair()
    child.send(([(5, (0, "forged", ""), 1)], 100, 1))
    child.close()
    forged = _drain([parent], [{0}], 1)
    assert json.loads(forged[0][1])["error"]["code"] == "READ_WAVE_FAILED"


def test_drain_marks_crash_and_garbage_as_failed_not_expired():
    parent, child = _pipe_pair()
    child.close()  # crashed worker: closed pipe, no answer
    crashed = _drain([parent], [{0}], 1)
    assert json.loads(crashed[0][1])["error"]["code"] == "READ_WAVE_FAILED"

    parent, child = _pipe_pair()
    child.send("not-a-message")
    child.close()
    garbage = _drain([parent], [{0}], 1)
    assert json.loads(garbage[0][1])["error"]["code"] == "READ_WAVE_FAILED"

    parent, child = _pipe_pair()
    child.send(([(0, (0, "ok", ""), 1)], "peak", 1))
    child.close()
    bad_stats = _drain([parent], [{0}], 1)
    assert json.loads(bad_stats[0][1])["error"]["code"] == "READ_WAVE_FAILED"


def test_drain_keeps_deadline_for_silent_workers():
    parent, child = _pipe_pair()
    try:
        silent = _drain([parent], [{0}], 1, timeout_s=0.2,
                        started=time.monotonic())
        assert json.loads(silent[0][1])["error"]["code"] == "DEADLINE_EXPIRED"
    finally:
        child.close()
        parent.close()


def test_teardown_terminates_together_and_reports_survivors():
    from learning_os.adapters.agent_workers import _teardown_workers

    events: list = []

    class _Fake:
        def __init__(self, pid, ignore_term=False, unkillable=False):
            self.pid = pid
            self._alive = True
            self._ignore_term = ignore_term
            self._unkillable = unkillable
            self.terminated = 0
            self.killed = 0
            self.closed = False

        def is_alive(self):
            return self._alive

        def terminate(self):
            self.terminated += 1
            events.append(("terminate", self.pid, time.monotonic()))
            if not self._ignore_term:
                self._alive = False

        def kill(self):
            self.killed += 1
            events.append(("kill", self.pid, time.monotonic()))
            if not self._unkillable:
                self._alive = False

        def join(self, timeout=None):
            return None

        def close(self):
            self.closed = True

    workers = [_Fake(101), _Fake(102, ignore_term=True), _Fake(103, ignore_term=True)]
    started = time.monotonic()
    _teardown_workers(workers, list(workers))
    elapsed = time.monotonic() - started
    # One shared grace deadline for all survivors, not one serial wait each:
    # three TERM-ignorers settle in ~5s, never ~15s.
    assert elapsed < 12, elapsed
    assert all(not worker.is_alive() for worker in workers)
    assert [worker.terminated for worker in workers] == [1, 1, 1]
    # Every terminate precedes every kill: escalation is phased, not interleaved.
    last_terminate = max(t for kind, _, t in events if kind == "terminate")
    first_kill = min(t for kind, _, t in events if kind == "kill")
    assert last_terminate <= first_kill
    assert all(worker.closed for worker in workers)

    import pytest as _pytest

    with _pytest.raises(RuntimeError, match="cannot be confirmed terminated"):
        _teardown_workers([_Fake(104, ignore_term=True, unkillable=True)], [])


def test_cancellable_worker_never_recovers_or_escalates(mini_repo, monkeypatch):
    import pytest

    from learning_os.app import lock
    from learning_os.domain.failures import WriteRefused

    calls = []
    monkeypatch.setenv(lock.LOS_DEFER_RECOVERY_ENV, '1')
    monkeypatch.setattr(lock, 'reconcile_inflight_transactions', lambda *_: calls.append('recover'))
    with pytest.raises(WriteRefused, match='deferred'):
        with lock.operator_lock(mini_repo):
            pass
    with lock.operator_lock(mini_repo, shared=True):
        before = lock._HELD_OPERATOR_LOCKS.get()
        with pytest.raises(WriteRefused, match='deferred'):
            lock.escalate_operator_lock(mini_repo)
        assert lock._HELD_OPERATOR_LOCKS.get() == before
        with pytest.raises(WriteRefused, match='deferred'):
            with lock.operator_lock(mini_repo):
                pass
        with lock.operator_lock(mini_repo, shared=True):
            assert lock._HELD_OPERATOR_LOCKS.get() == before
    journal = mini_repo / 'operations/transactions/.inflight/armed'
    journal.mkdir(parents=True)
    with pytest.raises(WriteRefused, match='foreground recovery'):
        with lock.operator_lock(mini_repo, shared=True):
            pass
    assert journal.is_dir() and calls == []


def test_ranked_scan_loads_one_model_and_reuses_active_epoch(mini_repo):
    from learning_os.app.ranking import ranked_scan
    from learning_os.store.loading import count_repo_loads

    with count_repo_loads() as standalone:
        expected = ranked_scan(mini_repo)
    assert standalone == [1]
    session = ReadSession(mini_repo)
    with count_repo_loads() as bounded:
        with session.activate():
            assert ranked_scan(mini_repo) == expected
            assert ranked_scan(mini_repo) == expected
    assert bounded == [1]
    assert session.loads == 1


def test_lazy_resolver_loads_once_through_the_session(mini_repo):
    """#130 F03: the resolver never counts or stores itself in the session."""
    from learning_os.app.projection import _LazyRepo

    session = ReadSession(mini_repo)
    lazy = _LazyRepo(session.root)
    session.model = lazy
    assert lazy.root == session.root, "direct attribute access still loads the repo"
    assert session.loads == 0, "the resolver must not count its own load"
    repo = session.repository()
    assert session.loads == 1
    assert session.model is repo, "the session owns the resolved model slot"
    assert session.repository() is repo
    assert session.loads == 1, "a resolved model is not counted twice"


def test_one_epoch_shares_the_repo_and_reveals_a_reader_mutation(mini_repo):
    """#131 F04 negative control: sharing is real, so a mutation would leak."""
    session = ReadSession(mini_repo)
    with session.activate():
        first = session.repository()
        first.concepts["concept-mutated"] = {"id": "concept-mutated"}
        second = session.repository()
        assert second is first
        assert "concept-mutated" in second.concepts
        assert session.loads == 1
