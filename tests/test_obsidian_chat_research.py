"""Tests for Obsidian chat turn-view lifecycle, scope resolution, and sandbox confinement."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import build_material_search_index
import conftest
import material_text
import pytest
import test_research_memory as trm
import yaml

from learning_os.adapters import obsidian_chat, obsidian_chat_provider, obsidian_chat_research
from learning_os.adapters.obsidian_chat import ChatRequest, handle_chat, resolve_scope
from learning_os.adapters.obsidian_chat_core import ChatContext
from learning_os.store.materials import semantic_model
from learning_os.store.materials.research_store import DELEGATION_RELPATH, ResearchStore
from learning_os.store.materials.research_view import RESEARCH_VIEW_ENV
from learning_os.store.materials.semantic_index import (
    GENERATION_PREFIX,
    get_semantic_base_dir,
    text_cache_dir,
)


def _request(root: Path, message: str = "What observations exist?", *, active_file: str | None = None, chat_id: str = "chat-u21-test") -> ChatRequest:
    return ChatRequest(
        chat_id=chat_id,
        resume=False,
        nonce="0" * 16,
        user_message=message,
        context=ChatContext(
            vault_path=root,
            active_file_path=active_file,
            active_file_text=None,
            selection=None,
            cursor=None,
        ),
    )


def test_leaf_owner_lock_and_stale_sweep(tmp_path: Path) -> None:
    """sweep_stale_research_views leaves locked live turns untouched and cleans crashed stale leaves."""
    state_dir = tmp_path / "state"
    live_leaf, live_fd = obsidian_chat_research.create_research_view_leaf(state_dir, "chat_live")
    stale_leaf, stale_fd = obsidian_chat_research.create_research_view_leaf(state_dir, "chat_stale")
    # Simulate crashed turn: release/close lock without calling cleanup_research_view_leaf.
    os.close(stale_fd)
    # Also simulate an orphaned turn directory with no .owner file.
    orphan = state_dir / "research-view" / "chat_orphan" / "turn-0123456789abcdef0123456789abcdef"
    orphan.parent.mkdir(mode=0o700, exist_ok=True)
    orphan.mkdir(mode=0o700)

    try:
        removed = obsidian_chat_research.sweep_stale_research_views(state_dir)
        assert removed == 2
        assert live_leaf.is_dir()
        assert (live_leaf.parent / f"{live_leaf.name}.owner").is_file()
        assert not stale_leaf.exists()
        assert not (stale_leaf.parent / f"{stale_leaf.name}.owner").exists()
        assert not orphan.exists()
    finally:
        obsidian_chat_research.cleanup_research_view_leaf(live_leaf, live_fd)
    assert not live_leaf.exists()
    assert not (live_leaf.parent / f"{live_leaf.name}.owner").exists()


def test_resolve_scope_workspace_precedence_and_conflicts(mini_repo: Path) -> None:
    """D-13 resolves workspace by message > work/active/<ws>/ > single delegation; conflicts mark ambiguity."""
    world = trm._setup_world(mini_repo)
    # 1. Default without message or workspace note falls back to single delegated workspace.
    s_default = resolve_scope(world, None, "Summarize recent observations")
    assert s_default.workspace_id == trm.WS_DELEGATED
    assert s_default.ambiguities == ()

    # 2. Active work/active/<ws>/ note selects that workspace (even when unrelated to delegation).
    s_note = resolve_scope(world, f"work/active/{trm.WS_OTHER}/notes.md", "What did we observe?")
    assert s_note.workspace_id == trm.WS_OTHER

    # 3. Explicit message workspace overrides active note workspace.
    s_msg = resolve_scope(world, f"work/active/{trm.WS_OTHER}/notes.md", f"Check {trm.WS_DELEGATED}")
    assert s_msg.workspace_id == trm.WS_DELEGATED
    assert s_msg.ambiguities == ()

    # 4. Conflicting workspaces in message mark ambiguity and deny workspace scope.
    s_conf = resolve_scope(world, None, f"Compare {trm.WS_DELEGATED} with {trm.WS_OTHER}")
    assert s_conf.workspace_id is None
    assert any("Multiple research workspaces named:" in a for a in s_conf.ambiguities)

    # 5. Multiple delegated workspaces with no explicit workspace leave workspace_id None.
    del_path = world / DELEGATION_RELPATH
    del_data = yaml.safe_load(del_path.read_text(encoding="utf-8"))
    del_data["allowed_workspaces"] = [trm.WS_DELEGATED, trm.WS_OTHER]
    del_path.write_text(yaml.safe_dump(del_data, sort_keys=False), encoding="utf-8")
    s_multi_del = resolve_scope(world, None, "Summarize observations")
    assert s_multi_del.workspace_id is None


def _install_codex_config(repo: Path) -> None:
    cfg = repo / ".codex" / "config.toml"
    cfg.parent.mkdir(mode=0o755, exist_ok=True)
    src = Path(__file__).resolve().parents[1] / ".codex" / "config.toml"
    cfg.write_bytes(src.read_bytes())


def test_handle_chat_cleans_up_view_on_turn_failure(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turn research-view leaves and locks are removed even when the provider turn exits non-zero."""
    world = trm._setup_world(mini_repo)
    _install_codex_config(world)
    state_dir = tmp_path / "state"
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    captured_leaves: list[Path] = []

    def _failing_turn(root, cmd, env, prompt, stderr_path, on_thread, *, provider=None, recorder=None):  # type: ignore[no-untyped-def]
        del root, cmd, prompt, on_thread, provider, recorder
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("simulated failure", encoding="utf-8")
        leaf = Path(env[RESEARCH_VIEW_ENV])
        captured_leaves.append(leaf)
        assert (leaf / "VIEW.json").is_file()
        return 1, ""

    monkeypatch.setattr(obsidian_chat, "run_session_turn", _failing_turn)
    rc = handle_chat(world, _request(world), lambda: "/fake/codex")
    assert rc == 1
    assert len(captured_leaves) == 1
    assert not captured_leaves[0].exists()
    assert not (captured_leaves[0].parent / f"{captured_leaves[0].name}.owner").exists()


def test_codex_sandbox_research_view_confinement(tmp_path: Path) -> None:
    """Production codex sandbox allows reading the materialized view leaf while blocking live store & siblings."""
    codex_bin = obsidian_chat_provider.codex_binary()
    if codex_bin is None or sys.platform != "darwin":
        pytest.skip("requires macOS codex CLI for live Seatbelt sandbox effect check")

    repo = conftest.build_mini_repo(tmp_path / "sandbox_world")
    world = trm._setup_world(repo)
    _install_codex_config(world)
    cap = trm._ok(
        trm._los(
            world,
            "research-capture",
            "--record-json",
            json.dumps(trm._quote_item(statement="Confined sandbox view test.")),
            "--idempotency-key",
            "key-sandbox-u21-0001",
            "--session",
            trm.SESSION_1,
            "--json",
        )
    )
    obs_id = str(cap["observation_id"])
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    proposals_dir = state_dir / "proposals"
    proposals_dir.mkdir(mode=0o700)
    secret_prop = proposals_dir / "prop-secret.json"
    secret_prop.write_text('{"secret":"prop"}', encoding="utf-8")

    scope = resolve_scope(world, None, "Read my observation")
    leaf_a, fd_a, view_a = obsidian_chat_research.prepare_turn_research_view(world, state_dir, "chat_a", scope=scope)
    leaf_b, fd_b, _ = obsidian_chat_research.prepare_turn_research_view(world, state_dir, "chat_b", scope=scope)
    assert view_a.state == "available"

    rm_store = ResearchStore(world).root
    live_obs = rm_store / "observations" / f"{obs_id}.json"
    sibling_view_json = leaf_b / "VIEW.json"
    parent_dir = leaf_a.parent

    try:
        repo_root = Path(__file__).resolve().parents[1]
        argv = obsidian_chat_provider.codex_argv(
            codex_bin,
            world,
            None,
            tmp_path / "schema.json",
            False,
            extra_read_roots=(leaf_a, repo_root / ".venv", repo_root / "tools", repo_root / "system"),
        )
        cmd_cfg: list[str] = []
        for idx, token in enumerate(argv):
            if token == "-c":
                val = argv[idx + 1]
                if val.startswith("permissions.") or val.startswith("default_permissions="):
                    cmd_cfg.extend(("-c", val))

        probe = f"""
import json, os, sys
from pathlib import Path
sys.path.insert(0, {str(repo_root / "tools")!r})
from learning_os.store.materials.research_view import open_view
from learning_os.app.context import OpContext
from learning_os.app.handlers.research import research_inspect, research_search

out = {{}}
for label, target in [
    ("leaf_view_json", {str(leaf_a / "VIEW.json")!r}),
    ("live_obs", {str(live_obs)!r}),
    ("live_store_dir", {str(rm_store)!r}),
    ("sibling_view", {str(sibling_view_json)!r}),
    ("proposal_secret", {str(secret_prop)!r}),
]:
    try:
        data = Path(target).read_bytes()
        out[label] = f"ALLOWED:{{len(data)}}"
    except BaseException as exc:
        out[label] = f"DENIED:{{type(exc).__name__}}"

try:
    os.listdir({str(parent_dir)!r})
    out["parent_dir"] = "ALLOWED"
except BaseException as exc:
    out["parent_dir"] = f"DENIED:{{type(exc).__name__}}"

v = open_view(Path({str(world)!r}))
out["open_view_state"] = v.state if v else None
s = research_search(OpContext(root=Path({str(world)!r}), operation="research.search", channel="operator", invocation="query", gateway=None), {{}}).payload
i = research_inspect(OpContext(root=Path({str(world)!r}), operation="research.inspect", channel="operator", invocation="query", gateway=None), {{"observation": {obs_id!r}}}).payload
out["search_total"] = s["total_matched"]
out["inspect_id"] = i["observation"]["observation_id"] if i["observation"] else None
print(json.dumps(out, sort_keys=True))
"""
        codex_home = tmp_path / "codex-home"
        codex_home.mkdir(mode=0o700)
        env = dict(os.environ, **{RESEARCH_VIEW_ENV: str(leaf_a), "CODEX_HOME": str(codex_home)})
        proc = subprocess.run(
            [codex_bin, "sandbox", *cmd_cfg, "-P", "phase-a", "-C", str(world), "--", sys.executable, "-B", "-c", probe],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
        assert parsed["leaf_view_json"].startswith("ALLOWED:")
        assert parsed["live_obs"].startswith("DENIED:")
        assert parsed["live_store_dir"].startswith("DENIED:")
        assert parsed["sibling_view"].startswith("DENIED:")
        assert parsed["proposal_secret"].startswith("DENIED:")
        assert parsed["parent_dir"].startswith("DENIED:")
        assert parsed["open_view_state"] == "available"
        assert parsed["search_total"] == 1
        assert parsed["inspect_id"] == obs_id
    finally:
        obsidian_chat_research.cleanup_research_view_leaf(leaf_a, fd_a)
        obsidian_chat_research.cleanup_research_view_leaf(leaf_b, fd_b)


def test_codex_sandbox_git_repo_and_semantic_fallback(mini_repo: Path, tmp_path: Path) -> None:
    """Confined codex sandbox runs los.py on a git-backed repo without reading ~/.gitconfig and falls back explicitly."""
    codex_bin = obsidian_chat_provider.codex_binary()
    if codex_bin is None or sys.platform != "darwin" or shutil.which("pdftotext") is None:
        pytest.skip("requires macOS codex CLI and pdftotext for live Seatbelt sandbox effect check")

    repo_root = Path(__file__).resolve().parents[1]
    world = trm._setup_world(mini_repo)
    assert material_text.main([
        "--cache-dir", str(text_cache_dir(world)),
        "--manifest", str(world / "records/materials-manifest.yaml"),
        "--materials-root", str(world.parent / "materials"),
    ]) == 0
    build_material_search_index.build_index_generation(world)
    _install_codex_config(world)
    subprocess.run(["git", "init", "-q", str(world)], check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=world, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=world, check=True)
    subprocess.run(["git", "add", "."], cwd=world, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "baseline"], cwd=world, check=True)

    pre_ms = subprocess.run(
        [sys.executable, str(repo_root / "tools/los.py"), "--root", str(world), "material-search", "expected value", "--json"],
        capture_output=True, text=True, check=True,
    )
    assert json.loads(pre_ms.stdout)["hits"]

    leaf = tmp_path / "leaf"
    leaf.mkdir(mode=0o755)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(mode=0o700)

    def _run_confined(extra_roots: tuple[Path, ...]) -> dict[str, object]:
        argv = obsidian_chat_provider.codex_argv(
            codex_bin,
            world,
            None,
            tmp_path / "schema.json",
            False,
            extra_read_roots=extra_roots,
        )
        cmd_cfg: list[str] = []
        for idx, token in enumerate(argv):
            if token == "-c":
                val = argv[idx + 1]
                if val.startswith("permissions.") or val.startswith("default_permissions="):
                    cmd_cfg.extend(("-c", val))
        probe = f"""
import json, subprocess, sys
def _run(args):
    p = subprocess.run([sys.executable, {str(repo_root / "tools/los.py")!r}, "--root", {str(world)!r}, *args],
                       capture_output=True, text=True, timeout=60)
    return {{"rc": p.returncode, "stderr": p.stderr, "data": json.loads(p.stdout) if p.stdout.strip().startswith("{{") else {{}}}}
print(json.dumps({{
    "lexical": _run(["material-search", "expected value", "--mode", "lexical", "--json"]),
    "hybrid_ms": _run(["material-search", "expected value", "--mode", "hybrid", "--json"]),
    "hybrid_rc": _run(["research-context", "expected value", "--mode", "hybrid", "--json"]),
}}, sort_keys=True))
"""
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("GIT_", "LEARNINGOS_RESEARCH")) and k != RESEARCH_VIEW_ENV
        }
        env["CODEX_HOME"] = str(codex_home)
        proc = subprocess.run(
            [codex_bin, "sandbox", *cmd_cfg, "-P", "phase-a", "-C", str(world), "--", sys.executable, "-B", "-c", probe],
            capture_output=True, text=True, env=env, timeout=90,
        )
        assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        return json.loads(proc.stdout.strip().splitlines()[-1])

    base_roots = (leaf, repo_root / ".venv", repo_root / "tools", repo_root / "system")

    # 1. Missing semantic generation: git-backed los.py succeeds and falls back explicitly to lexical-fallback.
    miss = _run_confined(base_roots)
    assert miss["lexical"]["rc"] == 0, miss["lexical"]["stderr"]
    assert miss["lexical"]["data"]["retrieval_mode"] == "lexical"
    assert miss["lexical"]["data"]["semantic_index_status"] == "not-requested"
    assert miss["hybrid_ms"]["rc"] == 0, miss["hybrid_ms"]["stderr"]
    assert miss["hybrid_ms"]["data"]["retrieval_mode"] == "lexical-fallback"
    assert miss["hybrid_ms"]["data"]["semantic_index_status"] == "missing"
    assert miss["hybrid_rc"]["rc"] == 0, miss["hybrid_rc"]["stderr"]
    prim_miss = miss["hybrid_rc"]["data"]["primary_material_passages"]
    assert prim_miss["retrieval_mode"] == "lexical-fallback"
    assert prim_miss["semantic_index_status"] == "missing"

    # 2. Corrupt/stale semantic generation falls back explicitly to stale + lexical-fallback.
    sem_dir = get_semantic_base_dir(world)
    sem_dir.mkdir(parents=True, exist_ok=True)
    stale_db = sem_dir / f"{GENERATION_PREFIX}{'0' * 16}.sqlite3"
    stale_db.write_bytes(b"corrupt")
    stale = _run_confined(base_roots)
    assert stale["hybrid_ms"]["rc"] == 0
    assert stale["hybrid_ms"]["data"]["retrieval_mode"] == "lexical-fallback"
    assert stale["hybrid_ms"]["data"]["semantic_index_status"] == "stale"
    stale_db.unlink()

    # 3. When [semantic] runtime and verified model_dir() are installed locally, verify D-14b hybrid vs blocked model.
    mdir = semantic_model.model_dir()
    if (
        importlib.util.find_spec("onnxruntime") is not None
        and importlib.util.find_spec("tokenizers") is not None
        and (mdir / "model.onnx").is_file()
        and (mdir / "tokenizer.json").is_file()
    ):
        subprocess.run(
            [sys.executable, str(repo_root / "tools/build_material_semantic_index.py"), "--root", str(world)],
            check=True, capture_output=True, text=True, timeout=60,
        )
        ok = _run_confined((*base_roots, mdir))
        assert ok["hybrid_ms"]["data"]["retrieval_mode"] == "hybrid"
        assert ok["hybrid_ms"]["data"]["semantic_index_status"] == "current"
        assert "fallback_reason" not in (ok["hybrid_ms"]["data"].get("semantic") or {})
        assert ok["hybrid_rc"]["data"]["primary_material_passages"]["retrieval_mode"] == "hybrid"

        blocked = _run_confined(base_roots)
        assert blocked["hybrid_ms"]["data"]["retrieval_mode"] == "lexical-fallback"
        assert blocked["hybrid_ms"]["data"]["semantic_index_status"] == "model-missing"


def test_two_delegated_workspaces_scope_resolution_and_refusal_guidance(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """U2-F01: two-delegated-workspace retrieval refuses unresolved/conflicting scope and works when scoped."""
    world = trm._setup_world(mini_repo)
    cap = trm._ok(
        trm._los(
            world,
            "research-capture",
            "--record-json",
            json.dumps(trm._quote_item(statement="First workspace finding.")),
            "--idempotency-key",
            "key-u2f01-ret-0001",
            "--session",
            trm.SESSION_1,
            "--json",
        )
    )
    obs_id = str(cap["observation_id"])
    del_path = world / DELEGATION_RELPATH
    orig_del = del_path.read_bytes()
    del_data = yaml.safe_load(orig_del.decode("utf-8"))
    del_data["allowed_workspaces"] = [trm.WS_DELEGATED, trm.WS_OTHER]
    del_path.write_text(yaml.safe_dump(del_data, sort_keys=False), encoding="utf-8")

    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)

    def _inspect_view(scope) -> tuple[str, str | None, dict[str, object], dict[str, object]]:
        leaf, fd, view = obsidian_chat_research.prepare_turn_research_view(world, state_dir, "chat_u2f01", scope=scope)
        try:
            monkeypatch.setenv(RESEARCH_VIEW_ENV, str(leaf))
            from learning_os.app.context import OpContext
            from learning_os.app.handlers.research import research_search
            from learning_os.app.handlers.research_context import research_context

            c_res = research_context(
                OpContext(root=world, operation="research.context", channel="operator", invocation="query", gateway=None),
                {"query": "Expected value"},
            ).payload
            s_res = research_search(
                OpContext(root=world, operation="research.search", channel="operator", invocation="query", gateway=None),
                {},
            ).payload
            return view.state, view.reason, c_res, s_res
        finally:
            monkeypatch.delenv(RESEARCH_VIEW_ENV, raising=False)
            obsidian_chat_research.cleanup_research_view_leaf(leaf, fd)

    # 1. Unresolved scope refuses private retrieval with explicit scope guidance.
    s_unres = resolve_scope(world, None, "Summarize our research observations")
    assert s_unres.workspace_id is None
    st_u, reason_u, ctx_u, srch_u = _inspect_view(s_unres)
    assert st_u == "delegation-inactive"
    assert "name one workspace" in (reason_u or "")
    assert "work/active/<workspace-id>/" in (reason_u or "")
    assert ctx_u["private_research_observations"]["store_state"] == "delegation-inactive"
    assert srch_u["status"] == "delegation-inactive"

    # 2. Explicit workspace in message resolves cleanly.
    s_msg = resolve_scope(world, None, f"Check {trm.WS_DELEGATED} observations")
    st_m, _, ctx_m, srch_m = _inspect_view(s_msg)
    assert st_m == "available"
    assert ctx_m["private_research_observations"]["store_state"] == "available"
    assert srch_m["total_matched"] == 1
    assert srch_m["hits"][0]["observation_id"] == obs_id

    # 3. Explicit active workspace note path selects only WS_OTHER (isolated from WS_DELEGATED).
    s_note = resolve_scope(world, f"work/active/{trm.WS_OTHER}/notes.md", "What did we observe?")
    st_n, _, _, srch_n = _inspect_view(s_note)
    assert st_n == "empty"
    assert srch_n["total_matched"] == 0

    # 4. Conflicting workspaces in message refuse access cleanly.
    s_conf = resolve_scope(world, None, f"Compare {trm.WS_DELEGATED} with {trm.WS_OTHER}")
    st_c, reason_c, _, _ = _inspect_view(s_conf)
    assert st_c == "delegation-inactive"
    assert "Multiple research workspaces named:" in (reason_c or "")

    # 5. Single-workspace delegation restored -> fallback works seamlessly.
    del_path.write_bytes(orig_del)
    s_single = resolve_scope(world, None, "Summarize our research observations")
    assert s_single.workspace_id == trm.WS_DELEGATED
    st_s, _, _, srch_s = _inspect_view(s_single)
    assert st_s == "available" and srch_s["total_matched"] == 1


def test_resumed_chat_refuses_when_research_scope_narrows(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """#126: a resumed conversation carries its earlier turns' research in the
    vendor's history. Widening the scope continues; a turn whose view no longer
    includes a workspace the conversation already saw is refused before any
    model starts, and /reset starts afresh."""
    from dataclasses import replace

    from learning_os.adapters.obsidian_chat_core import load_map
    from learning_os.adapters.obsidian_chat_provider import TURN_COMPLETED

    world = trm._setup_world(mini_repo)
    _install_codex_config(world)
    del_path = world / DELEGATION_RELPATH
    delegation = yaml.safe_load(del_path.read_text(encoding="utf-8"))
    delegation["allowed_workspaces"] = [trm.WS_DELEGATED, trm.WS_OTHER]
    del_path.write_text(yaml.safe_dump(delegation, sort_keys=False), encoding="utf-8")
    state_dir = tmp_path / "state"
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    thread = "33333333-3333-4333-8333-333333333333"
    launched: list[str] = []

    def _turn(root, cmd, env, prompt, stderr_path, on_thread, *, provider=None, recorder=None):  # type: ignore[no-untyped-def]
        del root, cmd, env, stderr_path, provider
        launched.append(prompt)
        on_thread(thread)
        assert recorder is not None
        recorder.outcome = TURN_COMPLETED
        return 0, '{"answer_markdown": "ok", "proposal": null}'

    monkeypatch.setattr(obsidian_chat, "run_session_turn", _turn)
    chat_id = "chat-h02-scope"
    first = _request(world, "Summarize research in general", chat_id=chat_id)
    assert handle_chat(world, first, lambda: "/fake/codex") == 0  # two delegated, none named: view shows none
    assert load_map(state_dir, first).research_workspaces == []
    widen = replace(_request(world, f"Check {trm.WS_DELEGATED} observations", chat_id=chat_id), resume=True)
    assert handle_chat(world, widen, lambda: "/fake/codex") == 0
    assert load_map(state_dir, widen).research_workspaces == [trm.WS_DELEGATED]
    assert len(launched) == 2
    capsys.readouterr()

    switch = replace(_request(world, f"Check {trm.WS_OTHER} observations", chat_id=chat_id), resume=True)
    assert handle_chat(world, switch, lambda: "/fake/codex") == 0
    out = capsys.readouterr().out
    assert len(launched) == 2, "no model may start once the scope narrowed"
    assert f"already used private research from {trm.WS_DELEGATED}" in out and "/reset" in out
    assert not list((state_dir / "research-views").glob("*/*")) if (state_dir / "research-views").exists() else True

    assert handle_chat(world, replace(_request(world, "/reset", chat_id=chat_id), resume=True)) == 0
    assert handle_chat(world, switch, lambda: "/fake/codex") == 0
    assert len(launched) == 3
    assert load_map(state_dir, switch).research_workspaces == [trm.WS_OTHER]


@pytest.mark.parametrize("variant", ["null-field", "absent-key"])
def test_legacy_conversation_with_unknown_research_exposure_refuses_to_resume(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], variant: str,
) -> None:
    """R03: a map whose research_workspaces is None (written before the field
    existed, or with the key absent) holds unknown exposure and is never resumed
    silently: the turn is refused before any provider launch until /reset."""
    from dataclasses import replace

    from learning_os.adapters.obsidian_chat_core import load_map
    from learning_os.adapters.obsidian_chat_provider import TURN_COMPLETED

    world = trm._setup_world(mini_repo)
    _install_codex_config(world)
    del_path = world / DELEGATION_RELPATH
    delegation = yaml.safe_load(del_path.read_text(encoding="utf-8"))
    delegation["allowed_workspaces"] = [trm.WS_DELEGATED, trm.WS_OTHER]
    del_path.write_text(yaml.safe_dump(delegation, sort_keys=False), encoding="utf-8")
    state_dir = tmp_path / "state"
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    thread = "44444444-4444-4444-8444-444444444444"
    launched: list[str] = []

    def _turn(root, cmd, env, prompt, stderr_path, on_thread, *, provider=None, recorder=None):  # type: ignore[no-untyped-def]
        del root, cmd, env, stderr_path, provider
        launched.append(prompt)
        on_thread(thread)
        assert recorder is not None
        recorder.outcome = TURN_COMPLETED
        return 0, '{"answer_markdown": "ok", "proposal": null}'

    monkeypatch.setattr(obsidian_chat, "run_session_turn", _turn)
    chat_id = "chat-h02-legacy"
    scope_message = f"Check {trm.WS_DELEGATED} observations"
    first = _request(world, scope_message, chat_id=chat_id)
    assert handle_chat(world, first, lambda: "/fake/codex") == 0
    before = load_map(state_dir, first)
    assert before is not None and before.thread_id == thread and before.turns == 1
    assert before.research_workspaces == [trm.WS_DELEGATED]
    capsys.readouterr()

    saved = json.loads((state_dir / "chats" / f"{first.key}.json").read_bytes())
    saved.pop("research_workspaces", None)
    if variant == "null-field":
        saved["research_workspaces"] = None
    (state_dir / "chats" / f"{first.key}.json").write_text(
        json.dumps(saved, sort_keys=True) + "\n", encoding="utf-8")
    legacy = load_map(state_dir, first)
    assert legacy is not None and legacy.research_workspaces is None

    resume = replace(_request(world, scope_message, chat_id=chat_id), resume=True)
    assert handle_chat(world, resume, lambda: "/fake/codex") == 0
    out = capsys.readouterr().out
    assert len(launched) == 1, "no model may start for a legacy conversation"
    assert "predates research-scope tracking" in out and "/reset" in out
    unchanged = load_map(state_dir, resume)
    assert unchanged is not None
    assert (unchanged.thread_id, unchanged.turns) == (thread, 1)
    events = [json.loads(line) for line in (state_dir / "log.jsonl").read_text().splitlines()]
    assert any(entry["event"] == "resume-legacy-scope-unknown" for entry in events)

    assert handle_chat(world, replace(_request(world, "/reset", chat_id=chat_id), resume=True)) == 0
    resumed = replace(_request(world, scope_message, chat_id=chat_id), resume=True)
    assert handle_chat(world, resumed, lambda: "/fake/codex") == 0
    assert len(launched) == 2
    assert load_map(state_dir, resumed).research_workspaces == [trm.WS_DELEGATED]
