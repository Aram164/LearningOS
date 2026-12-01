"""Derived evaluator: reuse, change pruning, and fail-closed misses.

Commit 2 of the incremental-computation plan. Pins the core guarantee —
a rebuilt dependency with an identical output does not invalidate its
dependents — plus the failure taxonomy: corrupt cache is a miss,
programming bugs (unknown nodes, cycles, missing producers) are loud.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import learning_os.store.derived.model as model_module
from learning_os.store.derived import (
    DerivedError,
    NodeSpec,
    Staging,
    commit_staging,
    evaluate,
    evaluate_many,
    read_state,
)


def _producer(root: Path, name: str = "producer.py") -> str:
    rel = f"tools/{name}"
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# v1\n", encoding="utf-8")
    return rel


def _spec(node_id: str, producer: str, **overrides) -> NodeSpec:
    args = {"id": node_id, "version": 1, "producer_files": (producer,)}
    args.update(overrides)
    return NodeSpec(**args)


def test_first_evaluation_builds_and_second_hits(tmp_path: Path):
    producer = _producer(tmp_path)
    calls: list[str] = []

    def build(ctx):
        calls.append(ctx.spec.id)
        return {"value": 1}

    registry = {"a": (_spec("a", producer), build)}
    first = evaluate(tmp_path, "a", registry=registry, inputs={})
    assert (first.status, first.value) == ("rebuilt", {"value": 1})
    second = evaluate(tmp_path, "a", registry=registry, inputs={})
    assert (second.status, second.value) == ("hit", {"value": 1})
    assert second.output_sha256 == first.output_sha256
    assert calls == ["a"]


def test_changed_input_rebuilds(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {"a": (
        _spec("a", producer, direct_inputs=("doc",)),
        lambda ctx: {"seen": ctx.inputs["doc"]},
    )}
    first = evaluate(tmp_path, "a", registry=registry, inputs={"doc": "d1"})
    assert first.status == "rebuilt"
    assert evaluate(tmp_path, "a", registry=registry, inputs={"doc": "d1"}).status == "hit"
    third = evaluate(tmp_path, "a", registry=registry, inputs={"doc": "d2"})
    assert third.status == "rebuilt"
    assert third.value == {"seen": "d2"}


def test_changed_dependency_output_rebuilds_dependent(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {
        "a": (_spec("a", producer, direct_inputs=("doc",)),
              lambda ctx: {"seen": ctx.inputs["doc"]}),
        "b": (_spec("b", producer, dependencies=("a",)),
              lambda ctx: {"up": ctx.dependencies["a"].value}),
    }
    assert evaluate(tmp_path, "b", registry=registry, inputs={"doc": "d1"}).status == "rebuilt"
    assert evaluate(tmp_path, "b", registry=registry, inputs={"doc": "d1"}).status == "hit"
    third = evaluate(tmp_path, "b", registry=registry, inputs={"doc": "d2"})
    assert third.status == "rebuilt"
    assert third.value == {"up": {"seen": "d2"}}


def test_identical_rebuild_prunes_downstream_invalidation(tmp_path: Path):
    """The change-pruning guarantee: B rebuilds, C never notices."""
    producer = _producer(tmp_path)
    calls: list[str] = []

    def build_a(ctx):
        calls.append("a")
        return {"seen": ctx.inputs["doc"]}

    def build_b(ctx):
        calls.append("b")
        # Normalizes its dependency away: same output whatever A says.
        return {"stable": True, "ignored": ctx.dependencies["a"].value["seen"][:0]}

    def build_c(ctx):
        calls.append("c")
        return {"up": ctx.dependencies["b"].value}

    registry = {
        "a": (_spec("a", producer, direct_inputs=("doc",)), build_a),
        "b": (_spec("b", producer, dependencies=("a",)), build_b),
        "c": (_spec("c", producer, dependencies=("b",)), build_c),
    }
    trace: list = []
    first = evaluate(tmp_path, "c", registry=registry, inputs={"doc": "d1"}, trace=trace)
    assert first.status == "rebuilt"
    assert [event.status for event in trace] == ["rebuilt", "rebuilt", "rebuilt"]
    assert calls == ["a", "b", "c"]

    trace.clear()
    calls.clear()
    second = evaluate(tmp_path, "c", registry=registry, inputs={"doc": "d2"}, trace=trace)
    assert second.status == "hit"
    assert second.value == first.value
    assert [(event.node, event.status) for event in trace] == [
        ("a", "rebuilt"), ("b", "rebuilt"), ("c", "hit")]
    assert [event.reason for event in trace] == [
        "node-key-changed-output-changed", "node-key-changed-output-same", "node-key-equal"]
    assert calls == ["a", "b"]


def test_rebuild_reasons_distinguish_changed_and_pruned(tmp_path: Path):
    """Refined reasons name the pruning verdict without affecting reuse."""
    producer = _producer(tmp_path)
    registry = {
        "same": (_spec("same", producer, direct_inputs=("doc",)), lambda ctx: {"fixed": 1}),
        "diff": (_spec("diff", producer, direct_inputs=("doc",)),
                 lambda ctx: {"seen": ctx.inputs["doc"]}),
    }
    for node in ("same", "diff"):
        assert evaluate(tmp_path, node, registry=registry, inputs={"doc": "d1"}).status == "rebuilt"
    trace: list = []
    assert evaluate(
        tmp_path, "same", registry=registry, inputs={"doc": "d2"}, trace=trace).status == "rebuilt"
    assert [(event.node, event.reason) for event in trace] == [
        ("same", "node-key-changed-output-same")]
    trace.clear()
    assert evaluate(
        tmp_path, "diff", registry=registry, inputs={"doc": "d2"}, trace=trace).status == "rebuilt"
    assert [(event.node, event.reason) for event in trace] == [
        ("diff", "node-key-changed-output-changed")]


def test_diamond_evaluates_shared_nodes_once(tmp_path: Path):
    producer = _producer(tmp_path)
    calls: list[str] = []

    def build(ctx):
        calls.append(ctx.spec.id)
        return {"id": ctx.spec.id}

    registry = {
        name: (_spec(name, producer,
                      dependencies=tuple(deps)), build)
        for name, deps in (("a", ()), ("b", ("a",)), ("c", ("a",)), ("d", ("b", "c")))}
    assert evaluate(tmp_path, "d", registry=registry, inputs={}).status == "rebuilt"
    assert sorted(calls) == ["a", "b", "c", "d"]


def test_producer_change_rebuilds(tmp_path: Path):
    producer = _producer(tmp_path)
    calls: list[str] = []

    def build(ctx):
        calls.append("a")
        return {"v": 1}

    registry = {"a": (_spec("a", producer), build)}
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "rebuilt"
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "hit"
    (tmp_path / producer).write_text("# v2\n", encoding="utf-8")
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "rebuilt"
    assert calls == ["a", "a"]


def test_engine_version_change_rebuilds(tmp_path: Path, monkeypatch):
    producer = _producer(tmp_path)
    registry = {"a": (_spec("a", producer), lambda ctx: {"v": 1})}
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "rebuilt"
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "hit"
    monkeypatch.setattr(model_module, "ENGINE_VERSION", 999)
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "rebuilt"


def test_corrupt_cache_rebuilds_quietly(tmp_path: Path):
    producer = _producer(tmp_path)
    calls: list[str] = []

    def build(ctx):
        calls.append("a")
        return {"v": 1}

    registry = {"a": (_spec("a", producer), build)}
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "rebuilt"
    state = tmp_path / "generated" / "derived-state" / "state-v1.json"
    state.write_text("{corrupt", encoding="utf-8")
    trace: list = []
    assert evaluate(tmp_path, "a", registry=registry, inputs={}, trace=trace).status == "rebuilt"
    assert [event.reason for event in trace] == ["cache-miss"]
    assert calls == ["a", "a"]


def test_missing_blob_rebuilds_quietly(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {"a": (_spec("a", producer), lambda ctx: {"v": 1})}
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "rebuilt"
    for blob in (tmp_path / "generated" / "derived-state" / "blobs").iterdir():
        blob.unlink()
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "rebuilt"


def test_unknown_node_is_loud(tmp_path: Path):
    with pytest.raises(DerivedError):
        evaluate(tmp_path, "nope", registry={}, inputs={})


def test_unknown_dependency_is_loud(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {"a": (_spec("a", producer, dependencies=("ghost",)), lambda ctx: {})}
    with pytest.raises(DerivedError):
        evaluate(tmp_path, "a", registry=registry, inputs={})


def test_cycle_is_loud(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {
        "a": (_spec("a", producer, dependencies=("b",)), lambda ctx: {}),
        "b": (_spec("b", producer, dependencies=("a",)), lambda ctx: {}),
    }
    with pytest.raises(DerivedError, match="cycle"):
        evaluate(tmp_path, "a", registry=registry, inputs={})


def test_registry_mismatch_is_loud(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {"a": (_spec("WRONG", producer), lambda ctx: {})}
    with pytest.raises(DerivedError, match="holds spec"):
        evaluate(tmp_path, "a", registry=registry, inputs={})


def test_missing_input_digest_is_loud(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {"a": (_spec("a", producer, direct_inputs=("doc",)), lambda ctx: {})}
    with pytest.raises(DerivedError, match="missing input"):
        evaluate(tmp_path, "a", registry=registry, inputs={})


def test_missing_producer_file_is_loud(tmp_path: Path):
    registry = {"a": (_spec("a", "tools/gone.py"), lambda ctx: {})}
    with pytest.raises(DerivedError, match="producer"):
        evaluate(tmp_path, "a", registry=registry, inputs={})


def test_non_serializable_value_is_loud(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {"a": (_spec("a", producer), lambda ctx: {"bad": object()})}
    with pytest.raises(DerivedError):
        evaluate(tmp_path, "a", registry=registry, inputs={})


def test_evaluate_many_shares_one_session(tmp_path: Path):
    producer = _producer(tmp_path)
    calls: list[str] = []

    def build(ctx):
        calls.append(ctx.spec.id)
        return {"id": ctx.spec.id}

    registry = {
        "shared": (_spec("shared", producer), build),
        "left": (_spec("left", producer, dependencies=("shared",)), build),
        "right": (_spec("right", producer, dependencies=("shared",)), build),
    }
    trace: list = []
    results = evaluate_many(tmp_path, ["left", "right"], registry=registry, inputs={}, trace=trace)
    assert sorted(results) == ["left", "right"]
    assert sorted(calls) == ["left", "right", "shared"]
    assert [(event.node, event.status) for event in trace] == [
        ("shared", "rebuilt"), ("left", "rebuilt"), ("right", "rebuilt")]


def test_trace_is_optional_and_diagnostic_only(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {"a": (_spec("a", producer), lambda ctx: {"v": 1})}
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "rebuilt"
    trace: list = []
    assert evaluate(tmp_path, "a", registry=registry, inputs={}, trace=trace).status == "hit"
    assert [(event.node, event.status, event.reason) for event in trace] == [
        ("a", "hit", "node-key-equal")]


def test_staging_defers_store_until_commit(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {"a": (_spec("a", producer), lambda ctx: {"v": 1})}
    staging = Staging()
    first = evaluate(tmp_path, "a", registry=registry, inputs={}, staging=staging)
    assert (first.status, first.value) == ("rebuilt", {"v": 1})
    assert read_state(tmp_path) == {}
    assert set(staging.pending) == {"a"}
    commit_staging(tmp_path, staging)
    assert staging.pending == {}
    second = evaluate(tmp_path, "a", registry=registry, inputs={})
    assert (second.status, second.value) == ("hit", {"v": 1})


def test_commit_staging_publishes_one_shared_index(tmp_path: Path, monkeypatch):
    import learning_os.store.derived.engine as engine_module

    producer = _producer(tmp_path)
    registry = {
        f"node-{i}": (_spec(f"node-{i}", producer),
                      lambda ctx: {"i": ctx.spec.id})
        for i in range(5)
    }
    staging = Staging()
    assert evaluate_many(
        tmp_path, [f"node-{i}" for i in range(5)],
        registry=registry, inputs={}, staging=staging)
    assert len(staging.pending) == 5
    published: list[dict] = []
    real_publish = engine_module.publish_staged_states

    def counted(root: Path, staged: dict):
        published.append(dict(staged))
        return real_publish(root, staged)

    monkeypatch.setattr(engine_module, "publish_staged_states", counted)
    commit_staging(tmp_path, staging)
    assert len(published) == 1
    assert sorted(published[0]) == [f"node-{i}" for i in range(5)]
    assert staging.pending == {}
    for i in range(5):
        assert evaluate(
            tmp_path, f"node-{i}", registry=registry, inputs={}).status == "hit"


def test_discarded_staging_leaves_the_store_empty(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {"a": (_spec("a", producer), lambda ctx: {"v": 1})}
    staging = Staging()
    assert evaluate(tmp_path, "a", registry=registry, inputs={}, staging=staging).status == "rebuilt"
    staging.discard()
    assert staging.pending == {}
    assert read_state(tmp_path) == {}
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "rebuilt"


def test_one_session_reads_the_state_index_once(tmp_path: Path, monkeypatch):
    import learning_os.store.derived.engine as engine_module

    producer = _producer(tmp_path)
    registry = {
        f"dep-{i}": (_spec(f"dep-{i}", producer), lambda ctx: {"i": ctx.spec.id})
        for i in range(5)
    }
    registry["root"] = (
        _spec("root", producer,
              dependencies=tuple(f"dep-{i}" for i in range(5))),
        lambda ctx: {"n": len(ctx.dependencies)},
    )
    assert evaluate(tmp_path, "root", registry=registry, inputs={}).status == "rebuilt"
    calls: list[Path] = []
    real_read_state = engine_module.read_state

    def counted(root: Path):
        calls.append(root)
        return real_read_state(root)

    monkeypatch.setattr(engine_module, "read_state", counted)
    assert evaluate(tmp_path, "root", registry=registry, inputs={}).status == "hit"
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# LOS_NO_CACHE=1 fresh-run bypass (SPEC §14, 4.3).
# ---------------------------------------------------------------------------

def test_no_cache_rebuilds_without_reading_or_persisting(tmp_path: Path, monkeypatch):
    producer = _producer(tmp_path)
    calls: list[str] = []

    def build(ctx):
        calls.append(ctx.spec.id)
        return {"value": len(calls)}

    registry = {"a": (_spec("a", producer), build)}
    first = evaluate(tmp_path, "a", registry=registry, inputs={})
    assert (first.status, first.value) == ("rebuilt", {"value": 1})
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "hit"
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    fresh = evaluate(tmp_path, "a", registry=registry, inputs={})
    assert fresh.status == "rebuilt"
    assert calls == ["a", "a"]
    # Nothing persisted: the bypassed value (2) never reached the store,
    # so unsetting the bypass hits the original value (1) again.
    monkeypatch.delenv("LOS_NO_CACHE")
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).value == {"value": 1}


def test_no_cache_evaluates_dependencies_and_skips_staging(tmp_path: Path, monkeypatch):
    producer = _producer(tmp_path)
    seen: list[str] = []
    calls: list[str] = []

    def build_dep(ctx):
        seen.append("dep")
        return {"d": 1}

    def build_root(ctx):
        seen.append("root")
        calls.append("root")
        assert ctx.dependencies["dep"].value == {"d": 1}
        return {"r": len(calls)}

    registry = {
        "dep": (_spec("dep", producer), build_dep),
        "root": (_spec("root", producer, dependencies=("dep",)), build_root),
    }
    assert evaluate(tmp_path, "root", registry=registry, inputs={}).value == {"r": 1}
    assert seen == ["dep", "root"]
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    staging = Staging()
    fresh = evaluate(tmp_path, "root", registry=registry, inputs={}, staging=staging)
    assert fresh.status == "rebuilt"
    assert fresh.value == {"r": 2}
    assert seen == ["dep", "root", "dep", "root"]
    assert staging.pending == {}
    # The bypassed rebuild neither stored nor staged: committing stages
    # nothing, and unsetting the bypass hits the original value again.
    commit_staging(tmp_path, staging)
    assert staging.pending == {}
    monkeypatch.delenv("LOS_NO_CACHE")
    assert evaluate(tmp_path, "root", registry=registry, inputs={}).value == {"r": 1}


def test_no_cache_other_values_still_hit(tmp_path: Path, monkeypatch):
    producer = _producer(tmp_path)
    registry = {"a": (_spec("a", producer), lambda ctx: {"v": 1})}
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "rebuilt"
    monkeypatch.setenv("LOS_NO_CACHE", "0")
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "hit"
    monkeypatch.setenv("LOS_NO_CACHE", "")
    assert evaluate(tmp_path, "a", registry=registry, inputs={}).status == "hit"


# ---------------------------------------------------------------------------
# Session producer memo and evaluate_many batch publication (4.3 repair).
# ---------------------------------------------------------------------------

def test_session_memoizes_identical_producer_hashes(tmp_path: Path, monkeypatch):
    import learning_os.store.derived.engine as engine_module

    first = _producer(tmp_path, "one.py")
    second = _producer(tmp_path, "two.py")
    registry = {
        "a": (_spec("a", first, producer_files=(first, second)),
              lambda ctx: {"id": "a"}),
        "b": (_spec("b", first, producer_files=(second, first)),
              lambda ctx: {"id": "b"}),
        "c": (_spec("c", first), lambda ctx: {"id": "c"}),
    }
    calls: list[tuple] = []
    real_digest = engine_module.digest_producer_files

    def counted(root: Path, paths) -> str:
        calls.append(tuple(paths))
        return real_digest(root, paths)

    monkeypatch.setattr(engine_module, "digest_producer_files", counted)
    results = evaluate_many(tmp_path, ["a", "b", "c"], registry=registry, inputs={})
    assert [results[name].status for name in ("a", "b", "c")] == ["rebuilt"] * 3
    # One hash for the shared pair (either declaration order), one more
    # for the single; the memoized values still key and hit exactly.
    assert len(calls) == 2
    warm = evaluate_many(tmp_path, ["a", "b", "c"], registry=registry, inputs={})
    assert [warm[name].status for name in ("a", "b", "c")] == ["hit"] * 3
    assert len(calls) == 4


def test_distinct_producers_invalidate_independently(tmp_path: Path):
    producer_a = _producer(tmp_path, "pa.py")
    producer_b = _producer(tmp_path, "pb.py")
    calls: list[str] = []

    def build(ctx):
        calls.append(ctx.spec.id)
        return {"id": ctx.spec.id}

    registry = {
        "a": (_spec("a", producer_a), build),
        "b": (_spec("b", producer_b), build),
    }
    first = evaluate_many(tmp_path, ["a", "b"], registry=registry, inputs={})
    assert (first["a"].status, first["b"].status) == ("rebuilt", "rebuilt")
    assert sorted(calls) == ["a", "b"]
    (tmp_path / producer_b).write_text("# v2\n", encoding="utf-8")
    second = evaluate_many(tmp_path, ["a", "b"], registry=registry, inputs={})
    assert (second["a"].status, second["b"].status) == ("hit", "rebuilt")
    assert sorted(calls) == ["a", "b", "b"]


def test_evaluate_many_publishes_one_index_write(tmp_path: Path, monkeypatch):
    import learning_os.store.derived.store as store_module

    producer = _producer(tmp_path)
    registry = {
        f"n-{i}": (_spec(f"n-{i}", producer), lambda ctx: {"id": ctx.spec.id})
        for i in range(4)
    }
    writes: list[str] = []
    real_atomic_write = store_module._atomic_write

    def counted(target: Path, content: bytes) -> None:
        writes.append(target.name)
        real_atomic_write(target, content)

    monkeypatch.setattr(store_module, "_atomic_write", counted)
    results = evaluate_many(
        tmp_path, [f"n-{i}" for i in range(4)], registry=registry, inputs={})
    assert all(item.status == "rebuilt" for item in results.values())
    assert writes.count("state-v1.json") == 1
    assert len(read_state(tmp_path)) == 4
    # The single-node path still publishes per store, unchanged.
    writes.clear()
    solo_registry = {"solo": (_spec("solo", producer), lambda ctx: {"id": "solo"})}
    evaluate(tmp_path, "solo", registry=solo_registry, inputs={})
    assert writes.count("state-v1.json") == 1


def test_evaluate_many_all_hits_writes_nothing(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {
        f"n-{i}": (_spec(f"n-{i}", producer), lambda ctx: {"id": ctx.spec.id})
        for i in range(3)
    }
    evaluate_many(tmp_path, [f"n-{i}" for i in range(3)], registry=registry, inputs={})
    state_file = tmp_path / "generated" / "derived-state" / "state-v1.json"
    before = state_file.read_bytes()
    blobs_before = sorted(path.name for path in (state_file.parent / "blobs").iterdir())
    results = evaluate_many(
        tmp_path, [f"n-{i}" for i in range(3)], registry=registry, inputs={})
    assert all(item.status == "hit" for item in results.values())
    assert state_file.read_bytes() == before
    assert sorted(path.name for path in (state_file.parent / "blobs").iterdir()) == blobs_before


def test_evaluate_many_batch_merges_concurrent_entries(tmp_path: Path):
    from learning_os.store.derived import store_node

    producer = _producer(tmp_path)

    def build_first(ctx):
        # Another evaluation commits while this session runs: the batch
        # publishes over the current index, so the entry survives.
        store_node(tmp_path, "external", node_key="k-ext", value={"v": "ext"})
        return {"id": "first"}

    registry = {
        "first": (_spec("first", producer), build_first),
        "second": (_spec("second", producer), lambda ctx: {"id": "second"}),
    }
    results = evaluate_many(tmp_path, ["first", "second"], registry=registry, inputs={})
    assert [results[name].status for name in ("first", "second")] == ["rebuilt"] * 2
    assert set(read_state(tmp_path)) == {"external", "first", "second"}


def test_evaluate_many_failure_publishes_nothing_new(tmp_path: Path):
    from learning_os.store.derived import lookup

    producer = _producer(tmp_path)

    def fail(ctx):
        raise DerivedError("boom")

    registry = {
        "first": (_spec("first", producer), lambda ctx: {"id": "first"}),
        "second": (_spec("second", producer), fail),
    }
    with pytest.raises(DerivedError, match="boom"):
        evaluate_many(tmp_path, ["first", "second"], registry=registry, inputs={})
    assert read_state(tmp_path) == {}
    # Every staged blob is an unreferenced orphan: no entry, no service.
    assert lookup(tmp_path, "first") is None
    # And the next session rebuilds cleanly from scratch.
    registry["second"] = (_spec("second", producer), lambda ctx: {"id": "second"})
    results = evaluate_many(tmp_path, ["first", "second"], registry=registry, inputs={})
    assert [results[name].status for name in ("first", "second")] == ["rebuilt"] * 2
    assert set(read_state(tmp_path)) == {"first", "second"}


def test_evaluate_many_no_cache_publishes_nothing(tmp_path: Path, monkeypatch):
    producer = _producer(tmp_path)
    registry = {
        f"n-{i}": (_spec(f"n-{i}", producer), lambda ctx: {"id": ctx.spec.id})
        for i in range(2)
    }
    evaluate_many(tmp_path, ["n-0", "n-1"], registry=registry, inputs={})
    state_file = tmp_path / "generated" / "derived-state" / "state-v1.json"
    before = state_file.read_bytes()
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    results = evaluate_many(tmp_path, ["n-0", "n-1"], registry=registry, inputs={})
    assert [results[name].status for name in ("n-0", "n-1")] == ["rebuilt"] * 2
    assert state_file.read_bytes() == before


def test_evaluate_many_staging_still_defers_until_commit(tmp_path: Path):
    producer = _producer(tmp_path)
    registry = {
        f"n-{i}": (_spec(f"n-{i}", producer), lambda ctx: {"id": ctx.spec.id})
        for i in range(2)
    }
    staging = Staging()
    results = evaluate_many(
        tmp_path, ["n-0", "n-1"], registry=registry, inputs={}, staging=staging)
    assert [results[name].status for name in ("n-0", "n-1")] == ["rebuilt"] * 2
    assert read_state(tmp_path) == {}
    assert set(staging.pending) == {"n-0", "n-1"}
    commit_staging(tmp_path, staging)
    assert set(read_state(tmp_path)) == {"n-0", "n-1"}
