"""Tests for Obsidian chat turn-view lifecycle, scope resolution, and sandbox confinement."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import conftest
import pytest
import test_research_memory as trm
import yaml

from learning_os.adapters import obsidian_chat, obsidian_chat_provider, obsidian_chat_research
from learning_os.adapters.obsidian_chat import ChatRequest, handle_chat, resolve_scope
from learning_os.adapters.obsidian_chat_core import ChatContext
from learning_os.store.materials.research_store import DELEGATION_RELPATH, ResearchStore
from learning_os.store.materials.research_view import RESEARCH_VIEW_ENV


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

    def _failing_turn(root, cmd, env, prompt, stderr_path, on_thread, *, provider=None):  # type: ignore[no-untyped-def]
        del root, cmd, prompt, on_thread, provider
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
    codex_bin = shutil.which("codex")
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
