"""U7: the confined Claude Code chat provider (Phase B P7), registered but not yet verified.

Levels 1-2 of the plan's ladder: argv and settings, environment and token handling, the stream
reader, and full controller turns against a stand-in `claude`. The sandbox's effect on the real
binary is `test_obsidian_chat_claude_sandbox.py`.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import codex_obsidian
import pytest
from conftest import build_mini_repo
from repo_builders import add_curriculum

from learning_os.adapters import (
    obsidian_chat,
    obsidian_chat_provider,
    obsidian_chat_provider_claude,
)
from learning_os.adapters.obsidian_chat import ChatRequest, handle_chat
from learning_os.adapters.obsidian_chat_core import ChatContext
from learning_os.adapters.obsidian_chat_provider import (
    TURN_USAGE,
    ProviderConfig,
    ProviderConfigError,
    get_provider,
)
from learning_os.adapters.obsidian_chat_provider_claude import (
    CLAUDE_PROVIDER,
    CLAUDE_VERIFIED_VERSIONS,
    claude_argv,
    claude_env,
    claude_settings,
    read_claude_events,
)

SESSION = "33333333-3333-4333-8333-333333333333"
TOKEN = "sk-ant-oat01-FIXTURE-TOKEN-NOT-REAL"
FAKE_CLAUDE = Path(__file__).resolve().parent / "fixtures" / "fake_claude.py"


def _settings(argv: list[str]) -> dict[str, object]:
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert isinstance(settings, dict)
    return settings


def _sandbox(argv: list[str]) -> dict[str, object]:
    sandbox = _settings(argv)["sandbox"]
    assert isinstance(sandbox, dict)
    return sandbox


def _fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, token: str | None = TOKEN) -> Path:
    home = tmp_path / "home"
    secrets = home / ".config" / "learningos"
    secrets.mkdir(parents=True)
    secrets.chmod(0o700)
    if token is not None:
        path = secrets / "claude_study_token"
        path.write_text(token + "\n")
        path.chmod(0o600)
    monkeypatch.setattr(obsidian_chat_provider_claude, "_account_home", lambda: home)
    return home


def _fake_binary(tmp_path: Path) -> Path:
    """The stand-in `claude`; the provider's clean environment reaches it, so its controls live in a file."""
    binary = tmp_path / "bin" / "claude"
    binary.parent.mkdir()
    control = tmp_path / "fake-claude-control.json"
    _control(tmp_path, FAKE_CLAUDE_LOG=str(tmp_path / "launches.jsonl"))
    prelude = f"import json, os\nos.environ.update(json.load(open({str(control)!r})))\n"
    binary.write_text(f"#!{sys.executable}\n" + prelude + FAKE_CLAUDE.read_text())
    binary.chmod(0o700)
    return binary


def _control(tmp_path: Path, **values: str) -> None:
    control = tmp_path / "fake-claude-control.json"
    current = json.loads(control.read_text()) if control.exists() else {}
    control.write_text(json.dumps(current | values))


def _argv(tmp_path: Path, session: str | None = None, **kwargs: object) -> list[str]:
    root = tmp_path / "LearningOS" / "repository"
    root.mkdir(parents=True, exist_ok=True)
    schema = tmp_path / "answer.schema.json"
    schema.write_text('{"type": "object"}')
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    options: dict[str, object] = {"turn_scratch": scratch}
    options.update(kwargs)
    return claude_argv("/usr/bin/true", root, session, schema, **options)  # type: ignore[arg-type]


def test_claude_is_registered_and_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "claude" in obsidian_chat_provider.VERIFIED_PROVIDERS
    assert get_provider("claude") is CLAUDE_PROVIDER
    assert obsidian_chat_provider.lookup_registered_provider("claude") is CLAUDE_PROVIDER
    assert CLAUDE_PROVIDER.gateway_channel == "codex"
    assert obsidian_chat_provider.provider_request_id_prefix(CLAUDE_PROVIDER) == "claude-"
    assert CLAUDE_VERIFIED_VERSIONS == frozenset({"2.1.283"})
    # Registration alone never makes a backend selectable: the verified set decides.
    monkeypatch.setattr(obsidian_chat_provider, "VERIFIED_PROVIDERS", frozenset({"codex"}))
    with pytest.raises(ProviderConfigError, match="Claude is not verified for this chat yet"):
        get_provider("claude")
    assert obsidian_chat_provider.lookup_registered_provider("claude") is None


def test_first_turn_argv_offers_only_bash_and_the_sandbox(tmp_path: Path) -> None:
    leaf = tmp_path / "views" / "leaf"
    leaf.mkdir(parents=True)
    argv = _argv(tmp_path, config=ProviderConfig("claude-opus-5-5", "xhigh"), extra_read_roots=(leaf,))
    assert argv[1:13] == ["-p", "--output-format", "stream-json", "--verbose", "--tools", "Bash",
                          "--permission-mode", "dontAsk", "--strict-mcp-config", "--setting-sources", "",
                          "--settings"]
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert argv[argv.index("--effort") + 1] == "xhigh"
    assert argv[argv.index("--json-schema") + 1] == '{"type": "object"}'
    for flag in ("--resume", "--session-id", "--bare", "--add-dir", "--mcp-config", "--allowedTools",
                 "--dangerously-skip-permissions", "--continue", "--fork-session"):
        assert flag not in argv
    settings = _settings(argv)
    assert settings["permissions"] == {"allow": ["Bash"], "defaultMode": "dontAsk"}
    assert settings["autoMemoryEnabled"] is False
    sandbox = _sandbox(argv)
    assert sandbox["enabled"] is True and sandbox["failIfUnavailable"] is True
    assert sandbox["autoAllowBashIfSandboxed"] is True and sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["network"] == {"allowedDomains": []}
    assert sandbox["credentials"] == {"envVars": [
        {"name": "CLAUDE_CODE_OAUTH_TOKEN", "mode": "deny"},
        {"name": "ANTHROPIC_API_KEY", "mode": "deny"},
        {"name": "ANTHROPIC_AUTH_TOKEN", "mode": "deny"},
    ]}
    files = sandbox["filesystem"]
    assert isinstance(files, dict)
    root = str((tmp_path / "LearningOS" / "repository").resolve())
    materials = str((tmp_path / "LearningOS" / "materials").resolve())
    scratch = str((tmp_path / "scratch").resolve())
    assert files["denyRead"] == ["/"]
    assert files["allowRead"] == [root, materials, "/opt/homebrew", "/usr", "/System", "/Library", "/bin",
                                  "/dev", str(leaf.resolve()), scratch]
    assert files["allowWrite"] == [scratch]
    assert files["denyWrite"] == [root, materials]
    # D-14: no temp root, home or the chat's own home is readable.
    home = str(Path.home().resolve())
    for path in files["allowRead"]:
        assert path not in {"/", "/private", "/private/tmp", "/tmp", "/private/var", "/private/var/tmp", home}
        assert "chat-runtimes" not in path and ".config/learningos" not in path


def test_resumed_turn_names_the_saved_session(tmp_path: Path) -> None:
    argv = _argv(tmp_path, SESSION)
    assert argv[-2:] == ["--resume", SESSION]
    assert "--session-id" not in argv


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"web": True}, "Web search is not available with Claude"),
    ({"turn_scratch": None}, "needs a private turn folder"),
    ({"config": ProviderConfig("claude-opus-5-5", "minimal")}, "model configuration is invalid"),
    ({"config": ProviderConfig("", "high")}, "model configuration is invalid"),
    ({"extra_read_roots": (Path("/private/tmp"),)}, "Refusing broad read root"),
    ({"extra_read_roots": (Path.home(),)}, "Refusing broad read root"),
])
def test_claude_argv_refuses_unsafe_requests(tmp_path: Path, kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(ProviderConfigError, match=message):
        _argv(tmp_path, **kwargs)


def test_claude_argv_refuses_a_bad_session_id_and_a_missing_schema(tmp_path: Path) -> None:
    with pytest.raises(ProviderConfigError, match="conversation id is invalid"):
        _argv(tmp_path, "--dangerously-skip-permissions")
    with pytest.raises(ProviderConfigError, match="structured answer schema"):
        claude_argv("/usr/bin/true", tmp_path, None, None, turn_scratch=tmp_path)


def test_settings_without_scratch_allow_no_write(tmp_path: Path) -> None:
    files = claude_settings(tmp_path, (), None)["sandbox"]["filesystem"]  # type: ignore[index]
    assert files["allowWrite"] == []  # type: ignore[index]


def test_env_carries_no_token_and_refuses_unverified_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = _fake_home(tmp_path, monkeypatch)
    binary = _fake_binary(tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "host-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-key")
    env = claude_env(str(binary))
    assert env["CLAUDE_CONFIG_DIR"] == str(home / ".local/state/learningos/chat-runtimes/claude")
    assert stat.S_IMODE(os.stat(env["CLAUDE_CONFIG_DIR"]).st_mode) == 0o700
    assert env["HOME"] == str(home)
    assert not {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                "ANTHROPIC_BASE_URL", "CLAUDE_CODE_TMPDIR"} & set(env)
    for name in ("DISABLE_AUTOUPDATER", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                 "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "CLAUDE_CODE_DISABLE_CLAUDE_MDS", "GIT_CONFIG_NOSYSTEM"):
        assert env[name] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"

    other = tmp_path / "bin2" / "claude"
    other.parent.mkdir()
    other.write_text(f"#!{sys.executable}\nprint('2.1.999 (Claude Code)')\n")
    other.chmod(0o700)
    with pytest.raises(ProviderConfigError, match=r"Claude Code 2\.1\.999 is not verified"):
        claude_env(str(other))
    broken = tmp_path / "bin3" / "claude"
    broken.parent.mkdir()
    broken.write_text(f"#!{sys.executable}\nprint('claude')\n")
    broken.chmod(0o700)
    with pytest.raises(ProviderConfigError, match="did not report its version"):
        claude_env(str(broken))


def test_chat_home_must_be_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _fake_home(tmp_path, monkeypatch)
    chat_home = home / ".local/state/learningos/chat-runtimes/claude"
    chat_home.mkdir(parents=True)
    chat_home.chmod(0o755)
    with pytest.raises(ProviderConfigError, match="mode 0700"):
        obsidian_chat_provider_claude.claude_home()


def test_prepare_turn_reads_the_token_and_makes_a_short_private_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_home(tmp_path, monkeypatch)
    scratch, extra = CLAUDE_PROVIDER.prepare_turn()
    try:
        # #125: only a descriptor number travels in the environment; the pipe holds the token.
        assert set(extra) == {"CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "CLAUDE_CODE_TMPDIR"}
        assert TOKEN not in "".join(extra.values()) and extra["CLAUDE_CODE_TMPDIR"] == str(scratch)
        token_fd = int(extra["CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"])
        assert not os.get_inheritable(token_fd)
        assert os.read(token_fd, 8192) == TOKEN.encode() and os.read(token_fd, 1) == b""
        assert scratch.is_dir() and stat.S_IMODE(scratch.stat().st_mode) == 0o700
        assert scratch.name.startswith("los-c-") and scratch.parent in {Path("/private/tmp"), Path("/tmp")}
        assert len(os.fsencode(scratch / f"claude-{os.getuid()}")) <= 44
    finally:
        CLAUDE_PROVIDER.finish_turn(scratch)
    assert not scratch.exists()
    with pytest.raises(OSError):
        os.fstat(token_fd)

    monkeypatch.setattr(obsidian_chat_provider_claude, "_PER_UID_TMP_LIMIT", 10)
    before = set(Path(scratch.parent).glob("los-c-*"))
    with pytest.raises(ProviderConfigError, match="too long for Claude Code"):
        CLAUDE_PROVIDER.prepare_turn()
    assert set(Path(scratch.parent).glob("los-c-*")) == before


def test_prepare_turn_refuses_without_a_safe_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _fake_home(tmp_path, monkeypatch, token=None)
    with pytest.raises(ProviderConfigError, match="Claude chat refused: missing study token"):
        CLAUDE_PROVIDER.prepare_turn()
    path = home / ".config/learningos/claude_study_token"
    path.write_text(TOKEN)
    path.chmod(0o644)
    with pytest.raises(ProviderConfigError, match="unsafe permissions") as refused:
        CLAUDE_PROVIDER.prepare_turn()
    assert TOKEN not in str(refused.value)


def _read(events: list[object], seen: list[object]) -> tuple[str, dict[str, int] | None]:
    read_fd, write_fd = os.pipe()
    os.write(write_fd, "".join((json.dumps(e) if not isinstance(e, str) else e) + "\n" for e in events).encode())
    os.close(write_fd)
    token = TURN_USAGE.set(None)
    try:
        with os.fdopen(read_fd, "rb", buffering=0) as stream:
            answer = read_claude_events(stream, time.monotonic() + 5, seen.append)
        return answer, TURN_USAGE.get()
    finally:
        TURN_USAGE.reset(token)


def test_reader_takes_the_session_answer_and_usage_from_the_stream() -> None:
    answer = {"answer_markdown": "**Hi**", "proposal": None}
    seen: list[object] = []
    text, usage = _read([
        "not json",
        {"type": "system", "subtype": "init", "session_id": SESSION, "tools": ["Bash", "StructuredOutput"]},
        {"type": "assistant", "session_id": SESSION, "message": {"content": [{"type": "text", "text": "x"}]}},
        {"type": "rate_limit_event", "session_id": SESSION},
        {"type": "result", "subtype": "success", "is_error": False, "session_id": SESSION,
         "result": "ignored", "structured_output": answer,
         "usage": {"input_tokens": 300, "output_tokens": 60, "cache_read_input_tokens": 0,
                   "service_tier": "standard", "server_tool_use": {"web_search_requests": 0}}},
    ], seen)
    assert seen == [SESSION]
    assert json.loads(text) == answer
    assert CLAUDE_PROVIDER.normalize_answer(text) == ("**Hi**", None)
    assert usage == {"cache_read_input_tokens": 0, "input_tokens": 300, "output_tokens": 60}


def test_reader_reports_a_session_change_and_an_answerless_turn() -> None:
    seen: list[object] = []
    text, _usage = _read([
        {"type": "system", "subtype": "init", "session_id": SESSION},
        {"type": "assistant", "session_id": "44444444-4444-4444-8444-444444444444"},
        {"type": "result", "subtype": "error_max_structured_output_retries", "is_error": True,
         "session_id": SESSION, "structured_output": None},
    ], seen)
    assert seen == [SESSION, "44444444-4444-4444-8444-444444444444"]
    assert text == ""
    seen.clear()
    text, _usage = _read([
        {"type": "system", "subtype": "init", "session_id": SESSION},
        {"type": "result", "subtype": "success", "is_error": False, "session_id": SESSION,
         "result": "plain text, no structured output"},
    ], seen)
    assert text == ""


def test_reader_times_out() -> None:
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(read_fd, "rb", buffering=0) as stream, pytest.raises(subprocess.TimeoutExpired):
            read_claude_events(stream, time.monotonic() + 0.2, lambda _value: None)
    finally:
        os.close(write_fd)


def _world(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    add_curriculum(mini_repo)
    world = mini_repo.resolve()
    for command in (["git", "init", "-q"], ["git", "config", "user.email", "test@example.invalid"],
                    ["git", "config", "user.name", "Test"], ["git", "add", "."],
                    ["git", "commit", "-q", "-m", "baseline"]):
        subprocess.run(command, cwd=world, check=True)
    state_dir = tmp_path / "chat-state"
    state_dir.mkdir(mode=0o700)
    (state_dir / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2", "provider": "claude",
        "providers": {"claude": {"model": "claude-opus-5-5", "effort": "high"}},
    }))
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state_dir))
    return world, state_dir


def _request(root: Path, message: str, *, resume: bool = False) -> ChatRequest:
    return ChatRequest("chat-u7-claude", resume, "0" * 16, message, ChatContext(root, None, None, None, None))


def test_controller_runs_confined_claude_turns_and_keeps_the_token_out_of_its_preflight(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    world, state_dir = _world(mini_repo, tmp_path, monkeypatch)
    _fake_home(tmp_path, monkeypatch)
    binary = _fake_binary(tmp_path)
    log = tmp_path / "launches.jsonl"
    preflight_envs: list[dict[str, str]] = []

    def preflight(_root: Path, _scope: object, env: dict[str, str]) -> str:
        preflight_envs.append(dict(env))
        return ""

    monkeypatch.setattr(obsidian_chat, "projection_preflight", preflight)

    def find() -> str:
        return str(binary)

    assert handle_chat(world, _request(world, "Explain this"), find) == 0
    first_out = capsys.readouterr().out
    assert "Answer from Claude" in first_out
    assert handle_chat(world, _request(world, "And this?", resume=True), find) == 0
    assert "Answer from Claude" in capsys.readouterr().out

    launches = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(launches) == 2
    first, second = launches
    assert "--resume" not in first["argv"]
    assert first["argv"][first["argv"].index("--model") + 1] == "claude-opus-5-5"
    assert second["argv"][-2:] == ["--resume", SESSION]
    for launch in launches:
        assert launch["token_in_env"] is False and launch["piped_token"] == TOKEN
        assert launch["scratch_mode"] == "0o700"
        assert launch["config_dir"].endswith(".local/state/learningos/chat-runtimes/claude")
        assert not Path(launch["scratch"]).exists(), "the turn folder is removed after the turn"
        files = json.loads(launch["argv"][launch["argv"].index("--settings") + 1])["sandbox"]["filesystem"]
        assert files["allowWrite"] == [str(Path(launch["scratch"]).resolve())]
        assert files["denyWrite"][0] == str(world)
        assert "## Aram's message" in launch["stdin"]
    assert first["scratch"] != second["scratch"]
    assert preflight_envs and all("CLAUDE_CODE_OAUTH_TOKEN" not in env for env in preflight_envs)
    for path in state_dir.rglob("*"):
        if path.is_file():
            assert TOKEN not in path.read_text(errors="replace"), path

    assert handle_chat(world, _request(world, "/status", resume=True), find) == 0
    status = capsys.readouterr().out
    assert len(log.read_text().splitlines()) == 2, "/status must not launch the model"
    assert f"- Provider: claude; conversation {SESSION[:8]}, 2 turn(s)" in status
    assert ("as reported by claude for the last turn, summed over all its calls: "
            "cache_read_input_tokens 64, input_tokens 120, output_tokens 9") in status
    assert "cumulative" not in status


def test_controller_withholds_an_answer_from_a_different_claude_session(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    world, _state_dir = _world(mini_repo, tmp_path, monkeypatch)
    _fake_home(tmp_path, monkeypatch)
    binary = _fake_binary(tmp_path)
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    assert handle_chat(world, _request(world, "Explain this"), lambda: str(binary)) == 0
    capsys.readouterr()
    _control(tmp_path, FAKE_CLAUDE_REPORT_SESSION="55555555-5555-4555-8555-555555555555",
             FAKE_CLAUDE_ANSWER="SHOULD-NOT-APPEAR")
    assert handle_chat(world, _request(world, "And this?", resume=True), lambda: str(binary)) == 0
    out = capsys.readouterr().out
    assert "returned a different conversation" in out
    assert "SHOULD-NOT-APPEAR" not in out
    for line in (tmp_path / "launches.jsonl").read_text().splitlines():
        assert not Path(json.loads(line)["scratch"]).exists()


def test_use_claude_switches_a_new_chat_without_launching(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    world, state_dir = _world(mini_repo, tmp_path, monkeypatch)
    (state_dir / "config.json").write_text(json.dumps({"schema": "learningos-chat-config/2", "provider": "codex"}))
    assert handle_chat(world, _request(world, "/use claude"), lambda: pytest.fail("/use must not launch")) == 0
    assert "Using claude for this chat." in capsys.readouterr().out


def test_unpatched_prompt_path_refuses_claude_without_launching(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The no-plugin-patch path has no answer schema or turn folder, so Claude is refused before launch."""
    world, _state_dir = _world(mini_repo, tmp_path, monkeypatch)
    _fake_home(tmp_path, monkeypatch)
    binary = _fake_binary(tmp_path)
    monkeypatch.setattr(codex_obsidian, "ROOT", world)
    monkeypatch.setattr(type(CLAUDE_PROVIDER), "discover_binary", lambda self: str(binary))
    assert codex_obsidian.main(["Explain"]) == 2
    assert "structured answer schema" in capsys.readouterr().err
    assert not (tmp_path / "launches.jsonl").exists()


def test_controller_refuses_claude_with_web_search_on(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    world, state_dir = _world(mini_repo, tmp_path, monkeypatch)
    config = json.loads((state_dir / "config.json").read_text())
    (state_dir / "config.json").write_text(json.dumps(config | {"web_search": True}))
    _fake_home(tmp_path, monkeypatch)
    binary = _fake_binary(tmp_path)
    log = tmp_path / "launches.jsonl"
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    assert handle_chat(world, _request(world, "Explain this"), lambda: str(binary)) == 0
    assert "Web search is not available with Claude" in capsys.readouterr().out
    assert not log.exists()


def test_u7f01_normalizes_os_symlink_paths_and_refuses_user_symlink_state(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """U7-F01: canonicalize trusted /var or /tmp paths without broadening allowRead; refuse user symlinks."""
    world, state_dir = _world(mini_repo, tmp_path, monkeypatch)
    _fake_home(tmp_path, monkeypatch)
    binary = _fake_binary(tmp_path)
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")

    # 1. A user-created symlink for LEARNINGOS_CHAT_STATE_DIR is refused before launching Claude.
    real_state = tmp_path / "real-state"
    real_state.mkdir(mode=0o700)
    link_state = tmp_path / "link-state"
    link_state.symlink_to(real_state, target_is_directory=True)
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(link_state))
    assert handle_chat(world, _request(world, "Explain this"), lambda: str(binary)) == 2
    assert "cannot keep chat state" in capsys.readouterr().err
    assert not (tmp_path / "launches.jsonl").exists()

    # 2. A symlinked repository root resolves materials relative to the real repository parent.
    real_parent = tmp_path / "real-los"
    real_repo = real_parent / "repository"
    real_repo.mkdir(parents=True)
    (real_parent / "materials").mkdir()
    link_repo = tmp_path / "repo-link"
    link_repo.symlink_to(real_repo, target_is_directory=True)
    scratch = tmp_path / "scratch-u7f01"
    scratch.mkdir()
    files = claude_settings(link_repo, (), scratch)["sandbox"]["filesystem"]  # type: ignore[index]
    assert files["allowRead"][:2] == [str(real_repo.resolve()), str((real_parent / "materials").resolve())]  # type: ignore[index]

    # 3. On macOS, /var (or /tmp) OS top-level symlinks in state_dir/root normalize to canonical paths.
    if sys.platform == "darwin" and Path("/var").is_symlink():
        var_base = Path(tempfile.mkdtemp(prefix="u7f01-unit-"))
        try:
            assert var_base != var_base.resolve()
            var_world = build_mini_repo(var_base)
            add_curriculum(var_world)
            for cmd in (["git", "init", "-q"], ["git", "config", "user.email", "test@example.invalid"],
                        ["git", "config", "user.name", "Test"], ["git", "add", "."],
                        ["git", "commit", "-q", "-m", "baseline"]):
                subprocess.run(cmd, cwd=var_world, check=True)
            var_state = var_base / "chat-state"
            var_state.mkdir(mode=0o700)
            (var_state / "config.json").write_text(json.dumps({
                "schema": "learningos-chat-config/2", "provider": "claude",
                "providers": {"claude": {"model": "claude-opus-5-5", "effort": "high"}},
            }))
            monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(var_state))
            seen: list[tuple[Path, list[str], dict[str, str], str]] = []

            def spy_turn(r: Path, c: list[str], e: dict[str, str], p: str, sp: Path, cb: object, *, provider: object = None) -> tuple[int, str]:
                del provider
                sp.parent.mkdir(parents=True, exist_ok=True)
                sp.touch()
                seen.append((r, c, dict(e), p))
                cb(SESSION)  # type: ignore[operator]
                return 0, json.dumps({"answer_markdown": "Normalized ok", "proposal": None})

            monkeypatch.setattr(obsidian_chat, "run_session_turn", spy_turn)
            assert handle_chat(var_world, _request(var_world.resolve(), "Explain this"), lambda: str(binary)) == 0
            assert "Normalized ok" in capsys.readouterr().out
            [(call_root, call_argv, call_env, call_prompt)] = seen
            resolved_view = call_env["LOS_RESEARCH_VIEW"]
            assert call_root == var_world.resolve()
            assert resolved_view == str(Path(resolved_view).resolve())
            assert not resolved_view.startswith("/var/")
            assert f"`{var_world.resolve() / '.venv/bin/los'}" in call_prompt
            assert f"`{var_world / '.venv/bin/los'}" not in call_prompt
            allow_read = json.loads(call_argv[call_argv.index("--settings") + 1])["sandbox"]["filesystem"]["allowRead"]
            assert resolved_view in allow_read
            assert str(var_world.resolve()) in allow_read
            assert not any(entry in {"/", "/var", "/tmp", "/private/var", "/private/tmp"} for entry in allow_read)
        finally:
            shutil.rmtree(var_base, ignore_errors=True)
