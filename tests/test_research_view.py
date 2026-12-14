"""Tests for turn-scoped private research views (U2.1 / D-03 / D-15 / B-01 / B-02)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import secrets
import stat
from pathlib import Path

import conftest
import pytest
import test_research_memory as trm
import yaml

from learning_os.app.context import OpContext
from learning_os.app.handlers import research as R
from learning_os.app.handlers import research_context as RC
from learning_os.domain.failures import NotFound, OutOfScope
from learning_os.store import observations
from learning_os.store.materials import research_view as RV
from learning_os.store.materials.research_store import DELEGATION_RELPATH, ResearchStore


def _capture(core: Path, item: dict[str, object], key: str, *, session: str = trm.SESSION_1) -> dict[str, object]:
    proc = trm._los(
        core,
        "research-capture",
        "--record-json",
        "-",
        "--idempotency-key",
        key,
        "--session",
        session,
        "--json",
        stdin_text=json.dumps(item),
    )
    return trm._ok(proc)


def _append_lifecycle(core: Path, obs_id: str, event_type: str, target: str | None = None) -> None:
    store = ResearchStore(core)
    with store.locked(create=False, shared=False, recover=False):
        created = store.read_lifecycle(obs_id)[0]
        evt_id = "evt-" + secrets.token_hex(12)
        line = dict(
            created,
            event_id=evt_id,
            event_type=event_type,
            occurred_at="2026-12-12T10:00:00Z",
            actor_kind="human",
            note="test lifecycle event",
            target_obs_id=target,
            key=evt_id,
        )
        store._journal.append_jsonl_line(f"lifecycle/{obs_id}.jsonl", line, evt_id, strict_existing=True)


def _new_leaf(root: Path, chat_key: str = "chat_test") -> Path:
    root.mkdir(mode=0o700, exist_ok=True)
    view_root = root / "research-view"
    view_root.mkdir(mode=0o700, exist_ok=True)
    chat_dir = view_root / chat_key
    chat_dir.mkdir(mode=0o700, exist_ok=True)
    leaf = chat_dir / ("turn-" + secrets.token_hex(16))
    leaf.mkdir(mode=0o700)
    return leaf


def _set_delegation(core: Path, *, status: str | None = None, workspaces: list[str] | None = None, channels: list[str] | None = None, expires: dt.date | None = None) -> bytes:
    path = core / DELEGATION_RELPATH
    original = path.read_bytes()
    data = yaml.safe_load(original.decode("utf-8"))
    if status is not None:
        data["status"] = status
    if workspaces is not None:
        data["allowed_workspaces"] = workspaces
    if channels is not None:
        data["allowed_channels"] = channels
    if expires is not None:
        data["expires"] = expires
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return original


@pytest.fixture
def world(mini_repo: Path) -> Path:
    return trm._setup_world(mini_repo)


def test_view_fidelity_scoping_lifecycle_occurrences_and_zero_private_runtime_files(
    world: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """View preserves anchors, lifecycle, and occurrence counts while excluding un-delegated & runtime state."""
    view_base = tmp_path / "views"
    view_base.mkdir(mode=0o700)

    # Expand delegation temporarily to capture in WS_OTHER too, then restrict back to WS_DELEGATED.
    orig_del = _set_delegation(world, workspaces=[trm.WS_DELEGATED, trm.WS_OTHER])
    try:
        r_active = _capture(world, trm._quote_item(statement="Active A."), "key-view-active-0001")
        id_active = str(r_active["observation_id"])
        # Re-capture same statement/anchor twice -> 3 occurrences total in WS_DELEGATED for id_active.
        _capture(world, trm._quote_item(statement="Active A."), "key-view-active-0002")
        _capture(world, trm._quote_item(statement="Active A."), "key-view-active-0003")

        r_arch = _capture(world, trm._quote_item(statement="Archived B.", quote="Expected value weights outcomes by probabilities."), "key-view-arch-0001")
        id_arch = str(r_arch["observation_id"])
        _append_lifecycle(world, id_arch, "reviewed-private")
        _append_lifecycle(world, id_arch, "archived")

        r_other = _capture(
            world,
            trm._quote_item(workspace_id=trm.WS_OTHER, statement="Secret WS_OTHER finding."),
            "key-view-other-0001",
            session=trm.SESSION_2,
        )
        id_other = str(r_other["observation_id"])
    finally:
        (world / DELEGATION_RELPATH).write_bytes(orig_del)

    # First materialize with default single delegated workspace (WS_DELEGATED).
    leaf = _new_leaf(view_base, "chat_a")
    obs_time = dt.datetime(2026, 12, 12, 12, 0, tzinfo=dt.UTC)
    view = RV.materialize_view(world, leaf, now=obs_time)
    assert view.state == "available"
    assert view.allowed_workspaces == (trm.WS_DELEGATED,)
    assert view.observations == 2

    # Never copy .journal, idempotency, sessions, or un-delegated observations/occurrences.
    rdir = leaf / "research"
    assert sorted(p.name for p in rdir.iterdir()) == [
        ".lock", "anchors", "lifecycle", "observations", "occurrences",
    ]
    assert not (rdir / "observations" / f"{id_other}.json").exists()
    assert not (rdir / "lifecycle" / f"{id_other}.jsonl").exists()
    occ_bytes = b"".join(p.read_bytes() for p in (rdir / "occurrences").glob("*.jsonl"))
    assert id_other.encode() not in occ_bytes

    # Live host comparison vs confined view mode.
    host_rows = R.observation_rows(
        OpContext(root=world, operation="research.search", channel="operator", invocation="query", gateway=None),
        conftest.load_repo_fresh(world) if hasattr(conftest, "load_repo_fresh") else OpContext(root=world, operation="research.search", channel="operator", invocation="query", gateway=None).repo(),
        allowed_workspaces={trm.WS_DELEGATED},
        ws_filter=None,
        include_archived=True,
    )
    host_inspect = R.research_inspect(
        OpContext(root=world, operation="research.inspect", channel="operator", invocation="query", gateway=None),
        {"observation": id_active},
    ).payload
    host_arch = R.research_inspect(
        OpContext(root=world, operation="research.inspect", channel="operator", invocation="query", gateway=None),
        {"observation": id_arch},
    ).payload

    monkeypatch.setenv(RV.RESEARCH_VIEW_ENV, str(leaf))
    opened = RV.open_view(world)
    assert opened is not None and opened.state == "available"

    view_ctx = OpContext(root=world, operation="research.search", channel="operator", invocation="query", gateway=None)
    view_rows = R.observation_rows(
        view_ctx,
        view_ctx.repo(),
        allowed_workspaces=None,
        ws_filter=None,
        include_archived=True,
    )
    assert [r["observation_id"] for r in view_rows[1]] == [r["observation_id"] for r in host_rows[1]]

    view_inspect = R.research_inspect(
        OpContext(root=world, operation="research.inspect", channel="operator", invocation="query", gateway=None),
        {"observation": id_active},
    ).payload
    assert view_inspect["occurrence_count"] == host_inspect["occurrence_count"] == 3
    assert view_inspect["anchors"] == host_inspect["anchors"]

    view_arch = R.research_inspect(
        OpContext(root=world, operation="research.inspect", channel="operator", invocation="query", gateway=None),
        {"observation": id_arch},
    ).payload
    assert view_arch["lifecycle_state"] == host_arch["lifecycle_state"] == "archived"
    assert view_arch["semantic_review"] == host_arch["semantic_review"] == "reviewed-private"
    assert len(view_arch["lifecycle_events"]) == len(host_arch["lifecycle_events"])

    # Sibling un-delegated ID stays invisible in view mode (raises NotFound, never OutOfScope or leak).
    with pytest.raises(NotFound):
        R.research_inspect(
            OpContext(root=world, operation="research.inspect", channel="operator", invocation="query", gateway=None),
            {"observation": id_other},
        )

    # Mutations remain strictly forbidden in view mode.
    with pytest.raises(OutOfScope):
        R.research_capture(
            OpContext(root=world, operation="research.capture", channel="operator", invocation="command", gateway=None),
            {"record_json": json.dumps(trm._quote_item())},
        )
    with pytest.raises(OutOfScope):
        R.research_recover(
            OpContext(root=world, operation="research.recover", channel="operator", invocation="command", gateway=None),
            {},
        )


def test_view_workspace_intersection_and_conflict_deny_access(world: Path, tmp_path: Path) -> None:
    """When delegation permits 2 workspaces, scope_workspace projects only one; unrelated/conflicting denies."""
    view_base = tmp_path / "views"
    view_base.mkdir(mode=0o700)
    _set_delegation(world, workspaces=[trm.WS_DELEGATED, trm.WS_OTHER])
    r1 = _capture(world, trm._quote_item(workspace_id=trm.WS_DELEGATED, statement="WS1."), "key-ws1-0001")
    r2 = _capture(world, trm._quote_item(workspace_id=trm.WS_OTHER, statement="WS2."), "key-ws2-0001", session=trm.SESSION_2)
    id1, id2 = str(r1["observation_id"]), str(r2["observation_id"])

    obs_time = dt.datetime(2026, 12, 12, 12, 0, tzinfo=dt.UTC)
    leaf_ws1 = _new_leaf(view_base, "chat_ws1")
    v1 = RV.materialize_view(world, leaf_ws1, scope_workspace=trm.WS_DELEGATED, now=obs_time)
    assert v1.state == "available"
    assert v1.allowed_workspaces == (trm.WS_DELEGATED,)
    assert (leaf_ws1 / "research" / "observations" / f"{id1}.json").is_file()
    assert not (leaf_ws1 / "research" / "observations" / f"{id2}.json").exists()

    leaf_unrelated = _new_leaf(view_base, "chat_unrel")
    v_unrel = RV.materialize_view(world, leaf_unrelated, scope_workspace="workspace-unrelated", now=obs_time)
    assert v_unrel.state == "delegation-inactive"
    assert v_unrel.allowed_workspaces == ()
    assert not (leaf_unrelated / "research").exists()

    leaf_conflict = _new_leaf(view_base, "chat_conf")
    v_conf = RV.materialize_view(
        world,
        leaf_conflict,
        scope_conflict=f"Multiple research workspaces named: {trm.WS_DELEGATED}, {trm.WS_OTHER}.",
        now=obs_time,
    )
    assert v_conf.state == "delegation-inactive"
    assert v_conf.allowed_workspaces == ()
    assert not (leaf_conflict / "research").exists()


def test_all_seven_store_states_and_public_context_survival(
    world: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All seven canonical states stay distinct across view, research-context, research-search, and research-inspect."""
    view_base = tmp_path / "views"
    view_base.mkdir(mode=0o700)
    obs_time = dt.datetime(2026, 12, 12, 12, 0, tzinfo=dt.UTC)

    def _run_handlers(leaf: Path, obs_id: str | None = None) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
        monkeypatch.setenv(RV.RESEARCH_VIEW_ENV, str(leaf))
        try:
            c_res = RC.research_context(
                OpContext(root=world, operation="research.context", channel="operator", invocation="query", gateway=None),
                {"query": "Expected value"},
            ).payload
            s_res = R.research_search(
                OpContext(root=world, operation="research.search", channel="operator", invocation="query", gateway=None),
                {},
            ).payload
            state_now = c_res["private_research_observations"]["store_state"]
            if state_now in {"absent", "empty"} and obs_id is None:
                i_res: dict[str, object] = {"status": state_now}
            else:
                i_res = R.research_inspect(
                    OpContext(root=world, operation="research.inspect", channel="operator", invocation="query", gateway=None),
                    {"observation": obs_id or ("obs-" + "0" * 24)},
                ).payload
            return c_res, s_res, i_res
        finally:
            monkeypatch.delenv(RV.RESEARCH_VIEW_ENV, raising=False)

    # 1. absent
    leaf_absent = _new_leaf(view_base, "chat_s1")
    v_absent = RV.materialize_view(world, leaf_absent, now=obs_time)
    assert v_absent.state == "absent"
    c_abs, s_abs, _ = _run_handlers(leaf_absent)
    assert c_abs["private_research_observations"]["store_state"] == "absent"
    assert c_abs["private_research_observations"]["store_available"] is False
    assert s_abs["store_available"] is False and s_abs["status"] == "ok"

    # 2. empty (capture only in WS_OTHER while delegation allows WS_DELEGATED)
    orig_del = _set_delegation(world, workspaces=[trm.WS_DELEGATED, trm.WS_OTHER])
    _capture(world, trm._quote_item(workspace_id=trm.WS_OTHER, statement="Other only."), "key-empty-other-0001")
    (world / DELEGATION_RELPATH).write_bytes(orig_del)
    leaf_empty = _new_leaf(view_base, "chat_s2")
    v_empty = RV.materialize_view(world, leaf_empty, now=obs_time)
    assert v_empty.state == "empty"
    c_emp, s_emp, _ = _run_handlers(leaf_empty)
    assert c_emp["private_research_observations"]["store_state"] == "empty"
    assert c_emp["private_research_observations"]["store_available"] is True
    assert s_emp["store_available"] is True and s_emp["total_matched"] == 0

    # 3. available
    cap = _capture(world, trm._quote_item(statement="Expected value observation."), "key-avail-0001")
    avail_id = str(cap["observation_id"])
    leaf_avail = _new_leaf(view_base, "chat_s3")
    v_avail = RV.materialize_view(world, leaf_avail, now=obs_time)
    assert v_avail.state == "available"
    c_ava, s_ava, i_ava = _run_handlers(leaf_avail, avail_id)
    assert c_ava["private_research_observations"]["store_state"] == "available"
    assert c_ava["private_research_observations"]["store_available"] is True
    assert s_ava["status"] == "ok" and s_ava["total_matched"] == 1
    assert i_ava["status"] == "ok" and i_ava["observation"]["observation_id"] == avail_id  # type: ignore[index]

    # 4. delegation-inactive
    orig_susp = _set_delegation(world, status="suspended")
    leaf_inact = _new_leaf(view_base, "chat_s4")
    v_inact = RV.materialize_view(world, leaf_inact, now=obs_time)
    (world / DELEGATION_RELPATH).write_bytes(orig_susp)
    assert v_inact.state == "delegation-inactive"
    c_ina, s_ina, i_ina = _run_handlers(leaf_inact)
    assert c_ina["private_research_observations"]["store_state"] == "delegation-inactive"
    assert s_ina["status"] == "delegation-inactive"
    assert i_ina["status"] == "delegation-inactive"

    # 5. recovery-required (pending journal)
    trm._crash_capture(world, monkeypatch, trm._quote_item(statement="Crashed."), key="key-crash-u21-0001", session=trm.SESSION_1, applied=0)
    leaf_rec = _new_leaf(view_base, "chat_s5")
    v_rec = RV.materialize_view(world, leaf_rec, now=obs_time)
    assert v_rec.state == "recovery-required"
    c_rec, s_rec, i_rec = _run_handlers(leaf_rec)
    assert c_rec["private_research_observations"]["store_state"] == "recovery-required"
    assert c_rec["private_research_observations"]["recovery_pending"] is True
    assert s_rec["status"] == "recovery-required"
    assert i_rec["status"] == "recovery-required"
    # Clean recovery so remaining checks inspect clean store.
    trm._ok(trm._los(world, "research-recover", "--json"))

    # 6. unavailable (source dir chmod 000 AND missing VIEW.json) -> public passages still intact!
    obs_dir = ResearchStore(world).root / "observations"
    os.chmod(obs_dir, 0o000)
    try:
        leaf_unavail = _new_leaf(view_base, "chat_s6")
        v_unavail = RV.materialize_view(world, leaf_unavail, now=obs_time)
    finally:
        os.chmod(obs_dir, 0o700)
    assert v_unavail.state == "unavailable"
    c_una, s_una, i_una = _run_handlers(leaf_unavail)
    assert c_una["private_research_observations"]["store_state"] == "unavailable"
    assert c_una["private_research_observations"]["store_available"] is False
    assert "primary_material_passages" in c_una and c_una["canonical_notes_and_claims"] is not None
    assert s_una["status"] == "unavailable"
    assert i_una["status"] == "unavailable"

    # Missing VIEW.json -> open_view returns unavailable
    monkeypatch.setenv(RV.RESEARCH_VIEW_ENV, str(_new_leaf(view_base, "chat_missing_manifest")))
    assert RV.open_view(world).state == "unavailable"  # type: ignore[union-attr]

    # 7. corrupt (tampered view file digest OR unexpected file OR symlink OR bad perms OR unreadable-only store)
    leaf_corrupt = _new_leaf(view_base, "chat_s7")
    RV.materialize_view(world, leaf_corrupt, now=obs_time)
    target = leaf_corrupt / "research" / "observations" / f"{avail_id}.json"
    os.chmod(target, 0o600)
    target.write_bytes(target.read_bytes() + b" ")
    c_cor, s_cor, i_cor = _run_handlers(leaf_corrupt)
    assert c_cor["private_research_observations"]["store_state"] == "corrupt"
    assert c_cor["private_research_observations"]["store_available"] is False
    assert "primary_material_passages" in c_cor
    assert s_cor["status"] == "corrupt"
    assert i_cor["status"] == "corrupt"

    # Injected unlisted file inside leaf/research -> corrupt
    leaf_inj = _new_leaf(view_base, "chat_inj")
    RV.materialize_view(world, leaf_inj, now=obs_time)
    extra = leaf_inj / "research" / "observations" / ("obs-" + "f" * 24 + ".json")
    extra.write_bytes(b"{}")
    os.chmod(extra, 0o600)
    monkeypatch.setenv(RV.RESEARCH_VIEW_ENV, str(leaf_inj))
    assert RV.open_view(world).state == "corrupt"  # type: ignore[union-attr]

    # Non-private leaf permissions -> corrupt
    os.chmod(leaf_inj, 0o755)
    assert RV.open_view(world).state == "corrupt"  # type: ignore[union-attr]
    os.chmod(leaf_inj, 0o700)

    # Store containing ONLY tampered observation (unreadable > 0, keep == []) -> corrupt, never empty!
    for p in list(obs_dir.glob("obs-*.json")):
        if avail_id not in p.name:
            p.unlink()
    orig_obs_bytes = (obs_dir / f"{avail_id}.json").read_bytes()
    (obs_dir / f"{avail_id}.json").write_bytes(orig_obs_bytes.replace(b"Expected value", b"Corrupted val"))
    leaf_cor_store = _new_leaf(view_base, "chat_cor_store")
    v_cor_store = RV.materialize_view(world, leaf_cor_store, now=obs_time)
    assert v_cor_store.state == "corrupt"
    assert v_cor_store.unreadable_source_records >= 1


def test_view_bounds_and_no_parent_lstat(
    world: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounds failure yields unavailable (never empty), and open_view never lstats parent directories."""
    _capture(world, trm._quote_item(statement="Obs 1."), "key-bound-0001")
    _capture(world, trm._quote_item(statement="Obs 2.", page_start=1, page_end=1, quote="Expected value weights outcomes by probabilities."), "key-bound-0002")

    view_base = tmp_path / "views"
    obs_time = dt.datetime(2026, 12, 12, 12, 0, tzinfo=dt.UTC)

    monkeypatch.setattr(RV, "VIEW_MAX_OBSERVATIONS", 1)
    leaf_obs_bound = _new_leaf(view_base, "chat_b1")
    v_b1 = RV.materialize_view(world, leaf_obs_bound, now=obs_time)
    assert v_b1.state == "unavailable"
    assert "view-bound-exceeded" in (v_b1.reason or "")
    assert not (leaf_obs_bound / "research").exists()

    monkeypatch.undo()
    monkeypatch.setattr(RV, "VIEW_MAX_BYTES", 64)
    leaf_byte_bound = _new_leaf(view_base, "chat_b2")
    v_b2 = RV.materialize_view(world, leaf_byte_bound, now=obs_time)
    assert v_b2.state == "unavailable"
    assert "view-bound-exceeded" in (v_b2.reason or "")

    monkeypatch.undo()
    leaf_ok = _new_leaf(view_base, "chat_parent_check")
    RV.materialize_view(world, leaf_ok, now=obs_time)

    orig_lstat = os.lstat

    def _guarded_lstat(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> os.stat_result:
        resolved_str = str(path)
        assert resolved_str not in {str(leaf_ok.parent), str(leaf_ok.parent.parent)}, (
            f"open_view must not lstat parent directory {resolved_str}"
        )
        return orig_lstat(path)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "lstat", _guarded_lstat)
    monkeypatch.setenv(RV.RESEARCH_VIEW_ENV, str(leaf_ok))
    opened = RV.open_view(world)
    assert opened is not None and opened.state == "available"
    assert stat.S_IMODE(orig_lstat(leaf_ok).st_mode) == 0o700
    _ = hashlib.sha256(b"ok").hexdigest()
    assert observations.now() is not None


def test_view_excludes_unrelated_workspace_corrupt_record_and_sanitizes_reasons(
    world: Path, tmp_path: Path,
) -> None:
    """U2-F01: multi-delegation unresolved refuses with guidance; unrelated corrupt obs stays hidden."""
    view_base = tmp_path / "views"
    view_base.mkdir(mode=0o700)
    obs_time = dt.datetime(2026, 12, 12, 12, 0, tzinfo=dt.UTC)

    # Expand delegation to 2 workspaces, capture in WS_OTHER, then restore 1-workspace delegation.
    orig_del = _set_delegation(world, workspaces=[trm.WS_DELEGATED, trm.WS_OTHER])
    try:
        r_other = _capture(
            world,
            trm._quote_item(workspace_id=trm.WS_OTHER, statement="Other workspace item."),
            "key-unrel-corrupt-0001",
            session=trm.SESSION_2,
        )
        id_other = str(r_other["observation_id"])

        # Two delegated workspaces without scope_workspace must refuse explicitly (no silent union fallback).
        leaf_multi = _new_leaf(view_base, "chat_multi")
        v_multi = RV.materialize_view(world, leaf_multi, scope_workspace=None, now=obs_time)
        assert v_multi.state == "delegation-inactive"
        assert v_multi.allowed_workspaces == ()
        assert "name one workspace" in (v_multi.reason or "")
        assert "work/active/<workspace-id>/" in (v_multi.reason or "")
        assert not (leaf_multi / "research").exists()
    finally:
        (world / DELEGATION_RELPATH).write_bytes(orig_del)

    # Corrupt WS_OTHER's observation record digest while keeping its valid workspace_id JSON field.
    other_path = ResearchStore(world).root / "observations" / f"{id_other}.json"
    other_raw = other_path.read_text(encoding="utf-8")
    os.chmod(other_path, 0o600)
    other_path.write_text(other_raw.replace("Other workspace item.", "Tampered other item."), encoding="utf-8")

    # Scoped WS_DELEGATED view must stay empty with 0 unreadable records and zero WS_OTHER detail!
    leaf_clean = _new_leaf(view_base, "chat_clean")
    v_clean = RV.materialize_view(world, leaf_clean, scope_workspace=trm.WS_DELEGATED, now=obs_time)
    assert v_clean.state == "empty"
    assert v_clean.unreadable_source_records == 0
    assert trm.WS_OTHER not in (v_clean.reason or "")

    # Adding a valid WS_DELEGATED observation makes view available while keeping unreadable_source_records == 0.
    _capture(world, trm._quote_item(statement="Scoped delegated obs."), "key-scoped-ok-0001")
    leaf_avail = _new_leaf(view_base, "chat_avail")
    v_avail = RV.materialize_view(world, leaf_avail, scope_workspace=trm.WS_DELEGATED, now=obs_time)
    assert v_avail.state == "available"
    assert v_avail.observations == 1
    assert v_avail.unreadable_source_records == 0

    # Failure reason sanitization must not leak host filesystem paths.
    obs_dir = ResearchStore(world).root / "observations"
    os.chmod(obs_dir, 0o000)
    try:
        leaf_err = _new_leaf(view_base, "chat_err")
        v_err = RV.materialize_view(world, leaf_err, scope_workspace=trm.WS_DELEGATED, now=obs_time)
    finally:
        os.chmod(obs_dir, 0o700)
    assert v_err.state == "unavailable"
    assert str(world) not in (v_err.reason or "")
