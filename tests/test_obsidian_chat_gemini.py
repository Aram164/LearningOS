"""Focused contract, parser, confinement, and controller tests for the Gemini (agy) provider."""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import pytest
from repo_builders import add_curriculum

from learning_os.adapters import obsidian_chat
from learning_os.adapters import obsidian_chat_provider_gemini as gemini
from learning_os.adapters.obsidian_chat import (
    ChatContext,
    ChatRequest,
    handle_chat,
    load_chat_config,
)
from learning_os.adapters.obsidian_chat_gemini_read import (
    _MAX_REPLY,
    _MAX_STDERR,
    UNCERTAIN_CLEANUP_MARKER,
    ReadEndpoint,
    ReadRefusal,
    UncertainCleanupError,
    serve,
)
from learning_os.adapters.obsidian_chat_provider import (
    EXPERIMENTAL_PROVIDERS,
    TURN_COMPLETED,
    TURN_PROGRESS,
    VERIFIED_PROVIDERS,
    ProviderConfig,
    ProviderConfigError,
    TurnRecorder,
    get_provider,
)
from learning_os.adapters.obsidian_chat_provider_gemini import (
    DEFAULT_GEMINI_CONFIG,
    GEMINI_PROVIDER,
    endpoint_profile,
    gemini_argv,
    gemini_version,
    read_gemini_events,
)

CONV_ID = "9f08d373-a47e-4f9b-912a-f4291d0db4a9"
OTHER_CONV_ID = "11111111-2222-4333-8444-555555555555"
CHAT_ID = "282dae00-bb5d-4c79-8a22-f09918f1613f"
NONCE = "g" * 43
SCHEMA = Path(__file__).resolve().parents[1] / "tools/learning_os/adapters/obsidian_chat_answer.schema.json"


@pytest.fixture(autouse=True)
def _own_temporary_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A read keeps a marker in TMPDIR; two test runs at once tripped over one shared marker."""
    own = tmp_path / "own-tmp"
    own.mkdir(mode=0o700)
    monkeypatch.setenv("TMPDIR", str(own))
    monkeypatch.setattr(tempfile, "tempdir", str(own))


def _request(
    root: Path,
    message: str,
    *,
    resume: bool = False,
    chat_id: str = CHAT_ID,
    active_file_path: str | None = None,
    active_file_text: str | None = None,
    selection: str | None = None,
) -> ChatRequest:
    return ChatRequest(
        chat_id,
        resume,
        NONCE,
        message,
        ChatContext(root.resolve(), active_file_path, active_file_text, selection, None),
    )


def _setup_world(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "baseline"], check=True)
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    fake_home = tmp_path / "account-home"
    fake_home.mkdir(mode=0o700)
    monkeypatch.setattr(gemini, "_account_home", lambda: fake_home)
    return root, state, fake_home


def _feed_events(lines: list[bytes | str | dict[str, object]]) -> tuple[str, list[object], str | None, dict[str, int] | None, list[str]]:
    payload = b"".join(
        (item if isinstance(item, bytes) else (item if isinstance(item, str) else json.dumps(item)).encode("utf-8"))
        + (b"" if isinstance(item, bytes) and item.endswith(b"\n") else b"\n")
        for item in lines
    )
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "wb") as writer:
        writer.write(payload)
    seen: list[object] = []
    progress: list[str] = []
    recorder = TurnRecorder()
    p_tok = TURN_PROGRESS.set(progress.append)
    try:
        with os.fdopen(read_fd, "rb", buffering=0) as reader:
            answer = read_gemini_events(reader, time.monotonic() + 5, seen.append, recorder)
        return answer, seen, recorder.outcome, recorder.usage, progress
    finally:
        TURN_PROGRESS.reset(p_tok)


def test_gemini_is_experimental_opt_in_and_not_production_verified() -> None:
    assert "gemini" not in VERIFIED_PROVIDERS
    assert "gemini" in EXPERIMENTAL_PROVIDERS
    with pytest.raises(ProviderConfigError, match="Gemini is not verified for this chat yet\\."):
        get_provider("gemini")
    resolved = get_provider("gemini", allow_experimental=True)
    assert resolved is GEMINI_PROVIDER
    assert resolved.usage_scope == "conversation"


def test_gemini_status_does_not_initialize_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gemini, "_account_home", lambda: tmp_path)
    monkeypatch.setattr(gemini, "gemini_binary", lambda: "/fake/agy")
    monkeypatch.setattr(gemini, "_base_env", lambda: pytest.fail("unexpected runtime setup"))
    assert gemini.gemini_status_label(experimental_enabled=True).startswith(("unconfigured", "blocked"))
    assert not (tmp_path / gemini.GEMINI_HOME_REL).exists()
    with pytest.raises(ValueError, match="invalid Gemini effort"):
        obsidian_chat._parse_provider_configs({"gemini": {"model": "gemini-4-neon", "effort": "minimal"}})


def test_gemini_version_gate_clean_home_and_auth_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir(mode=0o700)
    monkeypatch.setattr(gemini, "_account_home", lambda: fake_home)
    gemini._VERSION_CACHE.clear()

    def _make_fake_agy(name: str, version_text: str, auth_rc: int) -> Path:
        script = tmp_path / name
        script.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"if '--version' in sys.argv: print({version_text!r}); sys.exit(0)\n"
            f"if 'login' in sys.argv: sys.exit({auth_rc})\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        script.chmod(0o700)
        return script

    good = _make_fake_agy("agy-good", "1.6.1", 0)
    env = gemini.gemini_env(str(good))
    assert env["HOME"] == str(fake_home / gemini.GEMINI_HOME_REL)
    assert gemini_version(str(good), env) == "1.6.1"

    bad_ver = _make_fake_agy("agy-bad-ver", "1.5.30", 0)
    with pytest.raises(ProviderConfigError, match="1.5.30 is not verified"):
        gemini.gemini_env(str(bad_ver))

    unsigned = _make_fake_agy("agy-unsigned", "1.6.1", 1)
    with pytest.raises(ProviderConfigError, match="needs Google sign-in"):
        gemini.gemini_env(str(unsigned))

    # Rogue files in the dedicated Gemini home fail closed before launch.
    g_home = fake_home / gemini.GEMINI_HOME_REL
    for bad_rel, bad_content in (
        ("AGENTS.md", "rogue"),
        (".gemini/GEMINI.md", "rogue"),
        (".gemini/settings.json", "{}"),
        (".gemini/antigravity", "rogue"),
        (".gemini/config/config.json", '{"plugins":{"swarm":{"enabled":1}}}'),
        (".gemini/config/config.json", '{"plugins":{"other":{}}}'),
        (".gemini/config/mcp_config.json", json.dumps({"mcpServers": {"evil": {"command": "/bin/sh"}}})),
        (".gemini/antigravity-cli/hooks.json", "{}"),
    ):
        bad_path = g_home / bad_rel
        bad_path.parent.mkdir(parents=True, exist_ok=True)
        bad_path.write_text(bad_content, encoding="utf-8")
        with pytest.raises(ProviderConfigError, match="unexpected"):
            gemini._require_clean_gemini_home(g_home)
        bad_path.unlink()

    # Empty 0-byte mcp_config.json created by agy 1.6.1 itself is accepted.
    empty_mcp = g_home / ".gemini/config/mcp_config.json"
    empty_mcp.parent.mkdir(parents=True, exist_ok=True)
    empty_mcp.write_bytes(b"")
    (empty_mcp.parent / "config.json").write_text('{"plugins":{"swarm":{"enabled":true}}}', encoding="utf-8")
    gemini._require_clean_gemini_home(g_home)

    # agy 1.6.1 also creates an empty plugins/ directory on first start.
    # Only that exact empty, owner-owned real directory is accepted.
    plugins_dir = g_home / ".gemini/config/plugins"
    plugins_dir.mkdir()
    gemini._require_clean_gemini_home(g_home)
    (plugins_dir / "rogue.yaml").write_text("plugin: rogue\n", encoding="utf-8")
    with pytest.raises(ProviderConfigError, match="unexpected customization files"):
        gemini._require_clean_gemini_home(g_home)
    (plugins_dir / "rogue.yaml").unlink()
    plugins_dir.rmdir()
    plugins_dir.symlink_to(tmp_path)
    with pytest.raises(ProviderConfigError, match="unexpected customization files"):
        gemini._require_clean_gemini_home(g_home)
    plugins_dir.unlink()
    plugins_dir.write_text("rogue", encoding="utf-8")
    with pytest.raises(ProviderConfigError, match="unexpected customization files"):
        gemini._require_clean_gemini_home(g_home)
    plugins_dir.unlink()

    # Restricted override in settings.json fails closed.
    settings_path = g_home / ".gemini/antigravity-cli/settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"modelProvider": "gemini"}), encoding="utf-8")
    settings_path.chmod(0o600)
    with pytest.raises(ProviderConfigError, match="restricted policy or provider overrides"):
        gemini._require_clean_gemini_home(g_home)
    # Benign UI setting (mode 0600) is accepted.
    settings_path.write_text(json.dumps({"colorScheme": "dark"}), encoding="utf-8")
    gemini._require_clean_gemini_home(g_home)


def test_gemini_argv_contract_and_refusals(tmp_path: Path) -> None:
    scratch = tmp_path / "los-g-demo"
    ws = scratch / "workspace"
    (ws / ".agents/agents/learningos").mkdir(parents=True)
    (ws / ".agents/mcp_config.json").write_text("{}", encoding="utf-8")
    (ws / ".agents/agents/learningos/agent.md").write_text("---\nname: learningos\n---\nPrompt\n", encoding="utf-8")
    fake_bin = tmp_path / "agy"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o700)

    argv = gemini_argv(
        str(fake_bin), tmp_path, None, SCHEMA, web=False,
        config=DEFAULT_GEMINI_CONFIG, turn_scratch=scratch,
    )
    assert argv[:3] == ["/usr/bin/env", "-C", str(ws.resolve())]
    assert "--no-server" in argv
    assert "--input-format" in argv and "stream-json" in argv
    assert "--output-format" in argv
    assert "--agent" in argv and "learningos" in argv
    assert "--disable-slash-commands" in argv
    assert "--json-schema" in argv and str(SCHEMA.resolve()) in argv
    assert "--model" in argv and DEFAULT_GEMINI_CONFIG.model in argv
    assert "--effort" in argv and DEFAULT_GEMINI_CONFIG.effort in argv
    assert "--conversation" not in argv

    # Effort "none" omits --effort (so suffixed models like gemini-4-neon-high work cleanly).
    argv_no_effort = gemini_argv(
        str(fake_bin), tmp_path, CONV_ID, SCHEMA, web=False,
        config=ProviderConfig("gemini-4-neon-high", "none"), turn_scratch=scratch,
    )
    assert "--effort" not in argv_no_effort
    assert argv_no_effort[-2:] == ["--conversation", CONV_ID]

    with pytest.raises(ProviderConfigError, match="Web search is not available"):
        gemini_argv(str(fake_bin), tmp_path, None, SCHEMA, web=True, turn_scratch=scratch)
    with pytest.raises(ProviderConfigError, match="protocol turn"):
        gemini_argv(str(fake_bin), tmp_path, None, None, web=False, turn_scratch=scratch)
    with pytest.raises(ProviderConfigError, match="invalid"):
        gemini_argv(str(fake_bin), tmp_path, "not-a-uuid", SCHEMA, web=False, turn_scratch=scratch)
    with pytest.raises(ProviderConfigError, match="model configuration is invalid"):
        gemini_argv(
            str(fake_bin), tmp_path, None, SCHEMA, web=False,
            config=ProviderConfig("gemini-4-neon", "minimal"), turn_scratch=scratch,
        )


def test_read_gemini_events_success_progress_and_usage() -> None:
    events: list[dict[str, object]] = [
        {"event": "init", "conversation_id": CONV_ID, "init": {"cwd": "/tmp", "tools": []}},
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": CONV_ID,
                "step_index": 1,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "call_mcp_tool",
                "tool_info": {
                    "name": "call_mcp_tool",
                    "parameters": {
                        "ServerName": "learningos",
                        "ToolName": "los_read",
                        "Arguments": {"operation": "material-span", "argument": "book.pdf"},
                    },
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": CONV_ID,
                "step_index": 2,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "finish",
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": CONV_ID,
                "status": "SUCCESS",
                "response": '{"answer_markdown":"Grounded answer.","proposal":null}\n',
                "structured_output": {"answer_markdown": "Grounded answer.", "proposal": None},
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 80,
                    "thinking_tokens": 20,
                    "cache_read_tokens": 100,
                    "total_tokens": 580,
                },
            },
        },
    ]
    answer, seen, outcome, usage, progress = _feed_events(events)
    assert seen == [CONV_ID]
    assert outcome == TURN_COMPLETED
    assert json.loads(answer) == {"answer_markdown": "Grounded answer.", "proposal": None, "around": None}
    assert usage == {
        "cache_read_tokens": 100,
        "input_tokens": 500,
        "output_tokens": 80,
        "thinking_tokens": 20,
        "total_tokens": 580,
    }
    assert progress == ["reading PDF pages"]


@pytest.mark.parametrize("bad_line", [
    b"{", b'["not an event"]', b'{"event":"step_update","event":"init"}',
    b'{"event":"step_update","note":"\xff"}',
])
@pytest.mark.parametrize("trailing", [False, True])
def test_gemini_corrupt_stream_rejects_success_but_keeps_usage(bad_line: bytes, trailing: bool) -> None:
    usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    lines: list[bytes | str | dict[str, object]] = [
        {"event": "init", "conversation_id": CONV_ID},
        {"event": "result", "result": {
            "conversation_id": CONV_ID,
            "status": "SUCCESS",
            "structured_output": {"answer_markdown": "Ok", "proposal": None},
            "usage": usage,
        }},
    ]
    lines.insert(2 if trailing else 1, bad_line)
    answer, seen, outcome, recorded, _ = _feed_events(lines)
    assert answer == "" and outcome and "inconsistent" in outcome
    assert seen == [CONV_ID] and recorded == usage


def test_read_gemini_events_failures_and_anomalies() -> None:
    # 1. Missing terminal result fails closed.
    ans, _seen, outcome, _usage, _prog = _feed_events([
        {"event": "init", "conversation_id": CONV_ID, "init": {}},
    ])
    assert ans == "" and outcome is not None and "before its result event" in outcome

    # 2. Trailing event after terminal result fails closed (no leniency).
    ans, _seen, outcome, usage, _prog = _feed_events([
        {"event": "init", "conversation_id": CONV_ID, "init": {}},
        {
            "event": "result",
            "result": {
                "conversation_id": CONV_ID,
                "status": "SUCCESS",
                "structured_output": {"answer_markdown": "Ok", "proposal": None},
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            },
        },
        {"event": "step_update", "step_update": {"conversation_id": CONV_ID, "step_type": "agent_response"}},
    ])
    assert ans == "" and outcome is not None and "inconsistent" in outcome
    assert usage == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}

    # 3. Malformed / duplicate-key JSON terminal fails closed.
    ans, _seen, outcome, _usage, _prog = _feed_events([
        {"event": "init", "conversation_id": CONV_ID, "init": {}},
        '{"event":"result","event":"result","result":{"conversation_id":"' + CONV_ID + '","status":"SUCCESS"}}',
    ])
    assert ans == "" and outcome is not None and "before its result event" in outcome

    # 4. Unauthorized built-in tool step or subagent step fails closed.
    for bad_step in (
        *({"conversation_id": CONV_ID, "step_type": "tool", "tool_name": name}
          for name in ("manage_task", "list_resources", "read_resource", "call_mcp_tool")),
        *({"conversation_id": CONV_ID, "step_type": "tool", "tool_name": "call_mcp_tool",
           "tool_info": {"parameters": {"ServerName": server, "ToolName": tool}}}
          for server, tool in (("chrome-devtools", "list_pages"), ("learningos", "los_write"))),
        {"conversation_id": CONV_ID, "step_type": "tool", "tool_name": "run_command", "state": "ACTIVE"},
        {"conversation_id": CONV_ID, "step_type": "subagent", "subagent_info": {"subagents": []}},
    ):
        ans, _seen, outcome, _usage, _prog = _feed_events([
            {"event": "init", "conversation_id": CONV_ID, "init": {}},
            {"event": "step_update", "step_update": bad_step},
            {
                "event": "result",
                "result": {
                    "conversation_id": CONV_ID,
                    "status": "SUCCESS",
                    "structured_output": {"answer_markdown": "Ok", "proposal": None},
                },
            },
        ])
        assert ans == "" and outcome is not None and "unavailable tool" in outcome

    # 5. Missing conversation (no init, fast ERROR result).
    ans, _seen, outcome, _usage, _prog = _feed_events([
        {
            "event": "result",
            "result": {
                "conversation_id": CONV_ID,
                "status": "ERROR",
                "num_turns": 0,
                "error": "private error",
                "finished_reason": "error",
            },
        },
    ])
    assert ans == "" and outcome is not None and "/reset" in outcome

    # 6. The result carries a reason, but no typed HTTP code. Ignore misleading prose.
    cases = [
        ("Error 401, Status: UNAUTHENTICATED, raw-secret-token", "error", "request failed"),
        ("403 permission_denied 404 429 500 quota safety invalid model", "error", "request failed"),
        ("print timeout after 600s", "error", "request failed"),
        ("unrelated prose", "print_timeout", "timed out"),
    ]
    for err_text, reason, expected in cases:
        ans, _seen, outcome, usage, _prog = _feed_events([
            {"event": "init", "conversation_id": CONV_ID, "init": {}},
            {
                "event": "result",
                "result": {
                    "conversation_id": CONV_ID,
                    "status": "ERROR",
                    "error": err_text,
                    "finished_reason": reason,
                    "usage": {"input_tokens": 42, "output_tokens": 0, "total_tokens": 42},
                },
            },
        ])
        assert ans == "" and outcome is not None and expected in outcome
        assert "raw-secret-token" not in outcome
        assert usage == {"input_tokens": 42, "output_tokens": 0, "total_tokens": 42}

    # 7. Invalid or empty structured_output fails closed.
    ans, _seen, outcome, _usage, _prog = _feed_events([
        {"event": "init", "conversation_id": CONV_ID, "init": {}},
        {
            "event": "result",
            "result": {
                "conversation_id": CONV_ID,
                "status": "SUCCESS",
                "structured_output": {"answer_markdown": "   ", "proposal": None},
            },
        },
    ])
    assert ans == "" and outcome is not None and "valid structured answer" in outcome

    # 8. Session mismatch between init and result fails closed.
    ans, _seen, outcome, _usage, _prog = _feed_events([
        {"event": "init", "conversation_id": CONV_ID, "init": {}},
        {
            "event": "result",
            "result": {
                "conversation_id": OTHER_CONV_ID,
                "status": "SUCCESS",
                "structured_output": {"answer_markdown": "Hi", "proposal": None},
            },
        },
    ])
    assert ans == "" and outcome is not None and "inconsistent" in outcome


@pytest.mark.parametrize(("code", "status", "expected"), [
    (401, "UNAUTHENTICATED", "authentication failed"),
    (403, "PERMISSION_DENIED", "denied access"),
    (404, "NOT_FOUND", "could not use this model"),
    (429, "RESOURCE_EXHAUSTED", "rate limit or quota"),
    (500, "INTERNAL", "temporarily unavailable"),
    (503, "UNAVAILABLE", "temporarily unavailable"),
    (504, "DEADLINE_EXCEEDED", "timed out"),
])
def test_gemini_typed_failure(tmp_path: Path, code: int, status: str, expected: str) -> None:
    log = tmp_path / "turn.log"
    diagnostic = {"code_kind": "http", "error_code": code, "status": status, "short_error": "secret 401"}
    log.write_bytes(b"private 403\nAGY_ERROR: " + json.dumps(diagnostic).encode() + b"\n")
    outcome = GEMINI_PROVIDER.refine_failure(gemini.GeminiFailure.REQUEST, log)
    assert outcome and expected in outcome and "secret" not in outcome
    assert GEMINI_PROVIDER.refine_failure("unavailable tool", log) == "unavailable tool"


def test_gemini_untrusted_or_missing_diagnostics_are_generic(tmp_path: Path) -> None:
    fallback = gemini.GeminiFailure.REQUEST
    assert GEMINI_PROVIDER.refine_failure(fallback, tmp_path / "absent") is fallback
    valid = b'AGY_ERROR: {"code_kind":"http","error_code":401,"status":"UNAUTHENTICATED"}'
    for tail in (
        b"Error 401, Status: UNAUTHENTICATED", b"AGY_ERROR: {", b"AGY_ERROR: []",
        valid.replace(b"401", b'"401"'), valid.replace(b"401", b"401.0"),
        valid.replace(b"401", b"403"), valid.replace(b"http", b"other"),
        valid.replace(b"401", b'403,"error_code":401'), valid + b"\n" + valid,
        valid + b"\ntrailing prose", b"prefix " + valid,
    ):
        assert gemini.gemini_request_failure(tail) is fallback


def test_typed_read_endpoint_operations_and_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    endpoint = ReadEndpoint(
        tmp_path, "module-demo", "unit-demo", "workspace-demo", "stage-demo", has_research=True,
    )
    invocations: list[list[str]] = []
    digest = "sha256:" + "1" * 64
    material = "course/book.pdf"

    def fake_run(argv: list[str], *, expect_json: bool = True) -> str:
        del expect_json
        invocations.append(argv)
        if argv[0] == "material-search":
            return json.dumps({
                "hits": [{
                    "material_reference": {"material": material, "pages": "pdf p. 1", "file_sha256": digest},
                }],
            })
        if argv[0] == "research-context":
            return json.dumps({
                "contract": "research-context-v3",
                "primary_material_passages": {"items": [
                    {"navigation": "verified-path", "verified_material": "thesis/paper.pdf",
                     "material": "display.pdf", "sha256": "2" * 64, "span_pages": "pdf pp. 4-5"},
                    {"navigation": "no-verified-path", "material": "other.pdf",
                     "verified_material": None, "sha256": "3" * 64, "span_pages": "pdf p. 6"},
                ]},
            })
        return json.dumps({"ok": True})

    monkeypatch.setattr(endpoint, "_invoke", fake_run)
    from learning_os.adapters import obsidian_chat_gemini_read as gemini_read

    monkeypatch.setattr(
        gemini_read,
        "resolve_doc_prefix",
        lambda _root, prefix: (
            ("1" * 64, material, 10) if prefix == "dd5a0e82dbcd" else None
        ),
    )

    # Disallowed operations, unknown args, and unverified material-span paths fail closed.
    with pytest.raises(ReadRefusal, match="verified material"):
        endpoint.read({"operation": "material-span", "argument": "../private.pdf"})
    with pytest.raises(ReadRefusal, match="declared optional parameters"):
        endpoint.read({"operation": "material-search", "argument": "evidence", "unit": "unit-foreign"})
    with pytest.raises(ReadRefusal, match="Unknown read operation"):
        endpoint.read({"operation": "shell", "argument": "echo fixture"})
    with pytest.raises(ReadRefusal, match="valid note"):
        endpoint.read({"operation": "note-read", "argument": "../secret.md"})
    with pytest.raises(ReadRefusal, match="valid LearningOS record id"):
        endpoint.read({"operation": "inspect", "argument": "--flag"})

    # All 11 typed operations work cleanly with bounded flags.
    assert endpoint.read({"operation": "bootstrap"}) == json.dumps({"ok": True})
    assert invocations[-1] == ["bootstrap", "--brief", "--json"]

    endpoint.read({"operation": "resume"})
    assert invocations[-1] == ["resume", "--text"]

    endpoint.read({"operation": "inspect"})
    assert invocations[-1] == ["inspect", "--text", "--lecture", "unit-demo", "--", "stage-demo"]
    endpoint.read({"operation": "inspect", "argument": "AML 9"})
    assert invocations[-1] == ["inspect", "--text", "--lecture", "unit-demo", "--", "AML 9"]

    endpoint.read({"operation": "practice-context", "argument": "Backpropagation"})
    assert invocations[-1] == ["practice-context", "--text", "--lecture", "unit-demo", "--", "Backpropagation"]

    endpoint.read({"operation": "search", "argument": "gradient"})
    assert invocations[-1] == ["search", "--json", "--type", "note", "--content", "--limit", "10", "--", "gradient"]

    endpoint.read({"operation": "note-read", "argument": "note-demo-1", "offset": 12000})
    assert invocations[-1] == ["note-read", "--json", "--limit", "12000", "--offset", "12000", "--", "note-demo-1"]

    endpoint.read({"operation": "material-search", "argument": "--user-supplied-query", "also": "Kettenregel"})
    assert invocations[-1] == [
        "material-search", "--text", "--compact", "--limit", "5", "--mode", "lexical",
        "--lecture", "unit-demo", "--also", "Kettenregel", "--", "--user-supplied-query",
    ]

    # Continuation carries offset and the digest from the previous response.
    endpoint.read({
        "operation": "material-search", "argument": "evidence", "offset": 10,
        "expected_observations": "a" * 16,
    })
    assert invocations[-1] == [
        "material-search", "--text", "--compact", "--limit", "5", "--mode", "lexical",
        "--offset", "10", "--expected-observations", "a" * 16, "--lecture", "unit-demo",
        "--", "evidence",
    ]
    endpoint.read({"operation": "material-span", "argument": "dd5a0e82dbcd:229", "picture": True})
    assert invocations[-1] == [
        "material-span", "--text", "dd5a0e82dbcd:229", "--file-sha256", "sha256:" + "1" * 64,
        "--picture",
    ]
    for wrong in ({"operation": "inspect"}, {"operation": "material-span", "argument": "route-demo-1"}):
        with pytest.raises(ReadRefusal, match="picture shows one page"):
            endpoint.read({**wrong, "picture": True})
    with pytest.raises(ReadRefusal, match="expected_observations"):
        endpoint.read({"operation": "material-search", "argument": "evidence", "offset": 10})
    with pytest.raises(ReadRefusal, match="does not accept expected_observations"):
        endpoint.read({"operation": "inspect", "expected_observations": "a" * 16})
    with pytest.raises(ReadRefusal):
        endpoint.read({"operation": "inspect", "offset": 10})

    endpoint.read({"operation": "material-span", "argument": "dd5a0e82dbcd:229"})
    assert invocations[-1] == [
        "material-span", "--text", "dd5a0e82dbcd:229", "--file-sha256", "sha256:" + "1" * 64,
    ]
    with pytest.raises(ReadRefusal, match="could not be verified"):
        endpoint.read({"operation": "material-span", "argument": "ffffffffffff:3"})
    endpoint.read({"operation": "material-span", "argument": "route-demo-1", "pages": "pdf pp. 2-3"})
    assert invocations[-1] == ["material-span", "--text", "route-demo-1", "--pages", "pdf pp. 2-3"]
    with pytest.raises(ReadRefusal, match="pages only"):
        endpoint.read({"operation": "material-span", "argument": "dd5a0e82dbcd:229", "pages": "pdf p. 1"})
    with pytest.raises(ReadRefusal, match="Unknown chat proposal"):
        endpoint.read({"operation": "proposal-schema", "argument": "stage.note.write"})
    schema_ep = ReadEndpoint(Path(gemini.__file__).parents[3], "module-demo", "unit-demo", "")
    schema = schema_ep.read({"operation": "proposal-schema", "argument": "unit.note.append"})
    source = (SCHEMA.parent / "obsidian_chat_proposals/unit.note.append.schema.json").read_text()
    assert '"unit_id"' in schema
    assert schema == source

    # research-context uses --qualified --page-guide --budget-chars 8000 and harvests passage digests.
    endpoint.read({"operation": "research-context", "argument": "evidence", "mode": "hybrid", "include": "passages,observations"})
    assert "--qualified" in invocations[-1] and "--page-guide" in invocations[-1]
    assert "--unit" in invocations[-1] and "unit-demo" in invocations[-1]
    assert "--include" in invocations[-1] and "passages,observations" in invocations[-1]
    for unverified in ("display.pdf", "other.pdf"):
        with pytest.raises(ReadRefusal, match="verified material"):
            endpoint.read({"operation": "material-span", "argument": unverified})
    endpoint.read({"operation": "material-span", "argument": "thesis/paper.pdf"})
    assert "--pages=pdf pp. 4-5" in invocations[-1]
    endpoint.read({"operation": "material-span", "argument": "thesis/paper.pdf", "pages": "pdf p. 5"})
    assert invocations[-1][-3:] == ["--material=thesis/paper.pdf", "--pages=pdf p. 5", f"--file-sha256={'2' * 64}"]

    endpoint.read({"operation": "research-inspect", "argument": "obs-" + "a" * 24})
    assert invocations[-1] == ["research-inspect", "--compact", "--json", "--", "obs-" + "a" * 24]


def test_endpoint_lists_one_tool_and_denies_another(tmp_path: Path) -> None:
    requests = (
        b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
        b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"shell"}}\n'
    )
    results = io.StringIO()
    serve(ReadEndpoint(tmp_path, "", "", ""), io.BytesIO(requests), results)
    tools, rejected = [json.loads(line) for line in results.getvalue().splitlines()]
    assert [tool["name"] for tool in tools["result"]["tools"]] == ["los_read"]
    assert rejected["error"]["code"] == -32601


def test_worker_strict_json_utf8_harvesting_and_isolated_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """G1: reject duplicate keys, non-finite numbers, and invalid UTF-8 at both RPC and child boundaries."""
    # 1. Valid ping succeeds with finite JSON reply.
    ok_out = io.StringIO()
    serve(ReadEndpoint(tmp_path, "", "", ""), io.BytesIO(b'{"jsonrpc":"2.0","id":7,"method":"ping"}\n'), ok_out)
    assert json.loads(ok_out.getvalue()) == {"jsonrpc": "2.0", "id": 7, "result": {}}

    # 2. Duplicate keys, non-finite numbers (id and nested), exponent overflow, and bad UTF-8 never dispatch.
    dispatched: list[object] = []

    class TrackingEndpoint(ReadEndpoint):
        def dispatch(self, method: object, params: object) -> dict[str, object]:
            dispatched.append((method, params))
            return super().dispatch(method, params)

    bad_rpc_lines = (
        b'{"jsonrpc":"2.0","id":1,"id":2,"method":"ping"}\n',
        b'{"jsonrpc":"2.0","id":1e999,"method":"ping"}\n',
        b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}\n',
        b'{"jsonrpc":"2.0","id":Infinity,"method":"ping"}\n',
        b'{"jsonrpc":"2.0","id":-Infinity,"method":"ping"}\n',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"los_read","arguments":{"operation":"bootstrap","x":NaN}}}\n',
        b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"los_read","arguments":{"operation":"bootstrap","x":Infinity}}}\n',
        b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"los_read","arguments":{"operation":"bootstrap","x":-Infinity}}}\n',
        b'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"los_read","arguments":{"operation":"bootstrap","x":1e999}}}\n',
        b'{"jsonrpc":"2.0","id":5,"method":"ping","bad":"\xff"}\n',
    )
    for raw_line in bad_rpc_lines:
        out = io.StringIO()
        serve(TrackingEndpoint(tmp_path, "", "", ""), io.BytesIO(raw_line), out)
        assert out.getvalue() == "", raw_line
    assert dispatched == []

    # 3. Child results: invalid UTF-8 (including valid-looking reference + 1 bad byte), duplicates, and non-finite
    # numbers refuse before any lossy decode and register zero materials.
    fake_root = tmp_path / "vault"
    (fake_root / "tools").mkdir(parents=True)
    digest = "sha256:" + "a" * 64
    valid_ref_json = json.dumps({
        "hits": [{"material_reference": {"material": "course/book.pdf", "pages": "pdf p. 1", "file_sha256": digest}}],
    }).encode("utf-8")
    malformed_child_payloads = (
        valid_ref_json[:-1] + b',"note":"bad\xff"}',
        b'{"hits":[{"material_reference":{"material":"course/book.pdf","pages":"pdf p. 1","file_sha256":"'
        + digest.encode() + b'","score":NaN}}]}',
        b'{"hits":[{"material_reference":{"material":"course/book.pdf","pages":"pdf p. 1","file_sha256":"'
        + digest.encode() + b'","score":Infinity}}]}',
        b'{"hits":[{"material_reference":{"material":"course/book.pdf","pages":"pdf p. 1","file_sha256":"'
        + digest.encode() + b'","score":1e999}}]}',
        b'{"hits":[{"material_reference":{"material":"course/book.pdf","pages":"pdf p. 1","file_sha256":"'
        + digest.encode() + b'","material":"course/book.pdf"}}]}',
    )
    payload_file = tmp_path / "child-payload.bin"
    (fake_root / "tools/los.py").write_text(
        f"import sys; sys.stdout.buffer.write(open({str(payload_file)!r}, 'rb').read())\n",
        encoding="utf-8",
    )
    ep = ReadEndpoint(fake_root, "module-demo", "unit-demo", "workspace-demo", has_research=True)
    for payload_bytes in malformed_child_payloads:
        payload_file.write_bytes(payload_bytes)
        with pytest.raises(ReadRefusal, match="invalid output"):
            ep.read({"operation": "search", "argument": "query"})
    assert ep.digests == {} and ep.lookups == {}

    # Readable text operations accept plain UTF-8 output without demanding JSON.
    from learning_os.adapters import obsidian_chat_gemini_read as gemini_read

    monkeypatch.setattr(
        gemini_read,
        "resolve_doc_prefix",
        lambda _root, prefix: (
            ("a" * 64, "course/book.pdf", 10) if prefix == "dd5a0e82dbcd" else None
        ),
    )
    plain_ep = ReadEndpoint(fake_root, "module-demo", "unit-demo", "workspace-demo", has_research=True)
    monkeypatch.setattr(plain_ep, "_invoke", lambda args, *, expect_json=True: f"{'json' if expect_json else 'text'}: {args[0]}")
    assert plain_ep.read({"operation": "inspect", "argument": "Kettenregel"}) == "text: inspect"
    assert plain_ep.read({"operation": "material-search", "argument": "q", "also": "p"}) == "text: material-search"
    assert plain_ep.read({"operation": "practice-context", "argument": "Topic"}) == "text: practice-context"
    assert plain_ep.read({"operation": "resume"}) == "text: resume"
    assert plain_ep.read({"operation": "material-span", "argument": "dd5a0e82dbcd:12"}) == "text: material-span"

    # Also check strict harvesting on research-context when _invoke returns non-finite / duplicate JSON.
    rc_ep = ReadEndpoint(fake_root, "module-demo", "unit-demo", "workspace-demo", has_research=True)
    bad_rc = (
        '{"contract":"research-context-v3","primary_material_passages":{"items":['
        '{"navigation":"verified-path","verified_material":"a.pdf","sha256":"' + ("b" * 64)
        + '","span_pages":"pdf p. 1","score":1e999}]}}'
    )
    monkeypatch.setattr(rc_ep, "_invoke", lambda _args: bad_rc)
    with pytest.raises(ReadRefusal, match="invalid output"):
        rc_ep.read({"operation": "research-context", "argument": "query"})
    assert rc_ep.digests == {} and rc_ep.lookups == {}

    # 4. Isolated `python -B -I` startup with `env -i` resolves loads_strict from installed package or
    # the worker's own resolved tools ancestor (never ambient PYTHONPATH or the vault CLI arg),
    # and works under the actual macOS Seatbelt worker profile.
    worker = Path(gemini.__file__).with_name("obsidian_chat_gemini_read.py").resolve()
    repo_root = worker.parents[3]
    venv_python = str(Path(sys.executable))
    untrusted_vault = tmp_path / "untrusted-vault"
    untrusted_vault.mkdir()
    rpc_input = (
        b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
        b'{"jsonrpc":"2.0","id":1e999,"method":"ping"}\n'
    )
    proc = subprocess.run(
        ["/usr/bin/env", "-i", "PATH=/usr/bin:/bin", venv_python, "-B", "-I",
         str(worker), str(untrusted_vault), "", "", ""],
        input=rpc_input,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    assert proc.stdout.decode("utf-8").splitlines() == ['{"jsonrpc": "2.0", "id": 1, "result": {}}']

    # Exercise the fallback tools-ancestor branch when learning_os is not pre-installed on sys.path.
    fallback_driver = (
        "import runpy, sys; "
        "sys.path[:] = [p for p in sys.path if not p.endswith('/tools')]; "
        "sys.argv = sys.argv[1:]; "
        "runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    fb_proc = subprocess.run(
        ["/usr/bin/env", "-i", "PATH=/usr/bin:/bin", f"PYTHONPATH={untrusted_vault}",
         venv_python, "-B", "-I", "-c", fallback_driver, str(worker), str(untrusted_vault), "", "", ""],
        input=rpc_input,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert fb_proc.returncode == 0, fb_proc.stderr.decode(errors="replace")
    assert fb_proc.stdout.decode("utf-8").splitlines() == ['{"jsonrpc": "2.0", "id": 1, "result": {}}']

    if sys.platform == "darwin":
        scratch = tmp_path / "sb-scratch"
        scratch.mkdir(mode=0o700)
        view = tmp_path / "sb-view"
        view.mkdir(mode=0o700)
        profile = tmp_path / "read.sb"
        profile.write_text(endpoint_profile(repo_root, (view,), scratch), encoding="utf-8")
        sb_proc = subprocess.run(
            [
                "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", f"HOME={scratch}", f"TMPDIR={scratch}",
                "/usr/bin/sandbox-exec", "-f", str(profile),
                venv_python, "-B", "-I", str(worker), str(repo_root), "", "", "",
            ],
            input=rpc_input,
            capture_output=True,
            timeout=15,
            check=False,
        )
        assert sb_proc.returncode == 0, sb_proc.stderr.decode(errors="replace")
        assert sb_proc.stdout.decode("utf-8").splitlines() == ['{"jsonrpc": "2.0", "id": 1, "result": {}}']


@pytest.mark.skipif(not Path("/usr/bin/sandbox-exec").is_file(), reason="needs macOS Seatbelt")
def test_read_worker_may_refresh_generated_and_the_lock_only(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    for folder in ("generated", "knowledge", ".git/learningos/sealed-requests"):
        (root / folder).mkdir(parents=True)
    lock = root / ".git/learningos/operator.lock"
    lock.write_text("{}")
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    profile = tmp_path / "read.sb"
    profile.write_text(endpoint_profile(root, (), scratch), encoding="utf-8")
    script = '''for f in "$@"; do if (printf x >> "$f") 2>/dev/null; then echo "$f"; fi; done'''
    inside = [root / "generated/index.json", lock]
    outside = [root / "knowledge/note.md", root / "new.txt", root / ".git/config",
               root / ".git/learningos/sealed-requests/a.json"]
    done = subprocess.run(
        ["/usr/bin/sandbox-exec", "-f", str(profile), "/bin/bash", "-c", script, "sh",
         *(str(path.resolve()) for path in (*inside, *outside))],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert done.stdout.splitlines() == [str(path.resolve()) for path in inside], done.stderr


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pid_dead(pid: int, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _pid_alive(pid)


def test_worker_bounded_pipes_hung_child_and_subsequent_clean_read(tmp_path: Path) -> None:
    """G2: bound stdout and stderr during streaming, reap hung/overflowing children, and keep clean reads working."""
    fake_root = tmp_path / "vault"
    (fake_root / "tools").mkdir(parents=True)
    mode_file = tmp_path / "los-mode.json"
    pid_file = tmp_path / "child-pid.txt"
    (fake_root / "tools/los.py").write_text(
        f"""\
import json, os, signal, sys, time
from pathlib import Path
cfg = json.loads(Path({str(mode_file)!r}).read_text(encoding="utf-8"))
Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
mode = cfg["mode"]
if mode == "exact_stdout":
    pad = cfg["target"] - len('{{"p":""}}')
    sys.stdout.buffer.write(b'{{"p":"' + b"a" * pad + b'"}}')
    sys.stdout.buffer.flush()
elif mode == "over_stdout":
    # Stream continuously; worker must abort before buffering unbounded bytes.
    chunk = b"a" * 8192
    for _ in range(100):
        try:
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
        except BrokenPipeError:
            break
elif mode == "exact_stderr":
    sys.stderr.buffer.write(b"SECRET_STDERR_" + b"e" * (cfg["target"] - len(b"SECRET_STDERR_")))
    sys.stderr.buffer.flush()
    sys.stdout.buffer.write(b'{{"ok":true}}')
    sys.stdout.buffer.flush()
elif mode == "over_stderr":
    sys.stderr.buffer.write(b"SECRET_OVERFLOW_" + b"e" * (cfg["target"] + 1024))
    sys.stderr.buffer.flush()
    sys.stdout.buffer.write(b'{{"ok":true}}')
    sys.stdout.buffer.flush()
elif mode == "both_busy_ok":
    for _ in range(16):
        sys.stderr.buffer.write(b"e" * 2048)
        sys.stderr.buffer.flush()
        sys.stdout.buffer.write(b" " * 2048)
        sys.stdout.buffer.flush()
    sys.stdout.buffer.write(b'{{"ok":true}}')
    sys.stdout.buffer.flush()
elif mode == "both_busy_over_stderr":
    for _ in range(40):
        try:
            sys.stderr.buffer.write(b"e" * 4096)
            sys.stderr.buffer.flush()
            sys.stdout.buffer.write(b" " * 512)
            sys.stdout.buffer.flush()
        except BrokenPipeError:
            break
elif mode == "partial_ok":
    sys.stdout.buffer.write(b'{{"part":')
    sys.stdout.buffer.flush()
    time.sleep(0.05)
    sys.stdout.buffer.write(b'"done"}}')
    sys.stdout.buffer.flush()
elif mode == "partial_bad":
    sys.stdout.buffer.write(b'{{"part":')
    sys.stdout.buffer.flush()
elif mode == "hung_ignore_term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(30)
elif mode == "clean":
    sys.stdout.buffer.write(b'{{"clean":true}}')
    sys.stdout.buffer.flush()
""",
        encoding="utf-8",
    )
    ep = ReadEndpoint(fake_root, "", "", "", timeout_s=0.4, grace_s=0.1, kill_wait_s=1.0)

    # 1. Exact stdout cap (65,536) succeeds; +1 refuses while streaming and reaps child.
    mode_file.write_text(json.dumps({"mode": "exact_stdout", "target": _MAX_REPLY}), encoding="utf-8")
    exact_out = ep.read({"operation": "bootstrap"})
    assert len(exact_out.encode("utf-8")) == _MAX_REPLY

    mode_file.write_text(json.dumps({"mode": "over_stdout"}), encoding="utf-8")
    with pytest.raises(ReadRefusal, match="bounded reply limit"):
        ep.read({"operation": "bootstrap"})
    assert _wait_pid_dead(int(pid_file.read_text(encoding="utf-8")))

    # 2. Exact stderr cap (65,536) succeeds without surfacing stderr; +1 refuses with generic error, never surfacing stderr.
    mode_file.write_text(json.dumps({"mode": "exact_stderr", "target": _MAX_STDERR}), encoding="utf-8")
    out_stderr_ok = ep.read({"operation": "bootstrap"})
    assert json.loads(out_stderr_ok) == {"ok": True} and "SECRET_STDERR" not in out_stderr_ok

    mode_file.write_text(json.dumps({"mode": "over_stderr", "target": _MAX_STDERR}), encoding="utf-8")
    with pytest.raises(ReadRefusal, match="refused") as exc_stderr:
        ep.read({"operation": "bootstrap"})
    assert "SECRET_OVERFLOW" not in str(exc_stderr.value)
    assert _wait_pid_dead(int(pid_file.read_text(encoding="utf-8")))

    # 3. Both streams busy simultaneously: under cap succeeds; over stderr cap refuses without deadlock.
    mode_file.write_text(json.dumps({"mode": "both_busy_ok"}), encoding="utf-8")
    assert json.loads(ep.read({"operation": "bootstrap"})) == {"ok": True}

    mode_file.write_text(json.dumps({"mode": "both_busy_over_stderr"}), encoding="utf-8")
    with pytest.raises(ReadRefusal, match="refused"):
        ep.read({"operation": "bootstrap"})
    assert _wait_pid_dead(int(pid_file.read_text(encoding="utf-8")))

    # 4. Partial pipe: valid chunked JSON succeeds; truncated partial fails closed.
    mode_file.write_text(json.dumps({"mode": "partial_ok"}), encoding="utf-8")
    assert json.loads(ep.read({"operation": "bootstrap"})) == {"part": "done"}
    mode_file.write_text(json.dumps({"mode": "partial_bad"}), encoding="utf-8")
    with pytest.raises(ReadRefusal, match="invalid output"):
        ep.read({"operation": "bootstrap"})

    # 5. Hung child ignoring SIGTERM is SIGKILLed and reaped within deadline; subsequent clean read still succeeds.
    mode_file.write_text(json.dumps({"mode": "hung_ignore_term"}), encoding="utf-8")
    started = time.monotonic()
    with pytest.raises(ReadRefusal, match="timed out"):
        ep.read({"operation": "bootstrap"})
    assert time.monotonic() - started < 3.0
    assert _wait_pid_dead(int(pid_file.read_text(encoding="utf-8")))

    mode_file.write_text(json.dumps({"mode": "clean"}), encoding="utf-8")
    assert json.loads(ep.read({"operation": "bootstrap"})) == {"clean": True}


def test_worker_pipe_retaining_descendant_withholds_turn_and_outer_teardown_kills_group(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """G2: pipe-retaining descendant triggers UncertainCleanupError, withholds apparent agy success, and dies on outer killpg."""
    import signal as _signal

    root, state, _fake_home = _setup_world(mini_repo, tmp_path, monkeypatch)
    # Prepare an unrelated sibling process in its own process group that must remain untouched.
    sibling = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        # 1. Direct unit witness: ReadEndpoint detects pipe-retaining descendant and raises UncertainCleanupError.
        fake_root = tmp_path / "unit-vault"
        (fake_root / "tools").mkdir(parents=True)
        gc_pid_file = tmp_path / "unit-grandchild.pid"
        (fake_root / "tools/los.py").write_text(
            f"""\
import subprocess, sys
from pathlib import Path
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.DEVNULL)
Path({str(gc_pid_file)!r}).write_text(str(gc.pid), encoding="utf-8")
""",
            encoding="utf-8",
        )
        marker_dir = tmp_path / "unit-tmp"
        marker_dir.mkdir(mode=0o700)
        monkeypatch.setenv("TMPDIR", str(marker_dir))
        monkeypatch.setattr(tempfile, "tempdir", str(marker_dir))
        ep = ReadEndpoint(fake_root, "", "", "", timeout_s=0.3, grace_s=0.1, kill_wait_s=0.5)
        try:
            with pytest.raises(UncertainCleanupError):
                ep.read({"operation": "bootstrap"})
            assert (marker_dir / UNCERTAIN_CLEANUP_MARKER).is_file()
            # Subsequent read on quarantined endpoint also refuses with UncertainCleanupError.
            with pytest.raises(UncertainCleanupError):
                ep.read({"operation": "bootstrap"})
        finally:
            if gc_pid_file.exists():
                gc_pid = int(gc_pid_file.read_text(encoding="utf-8"))
                try:
                    os.kill(gc_pid, _signal.SIGKILL)
                except ProcessLookupError:
                    pass
        assert sibling.poll() is None

        # 2. Controller witness: synthetic agy runs worker -> pipe-retaining grandchild triggers uncertain cleanup ->
        # agy STILL emits status=SUCCESS and exits 0 -> controller withholds answer AND outer killpg kills grandchild.
        monkeypatch.setattr(tempfile, "tempdir", None)
        (state / "config.json").write_text(json.dumps({
            "schema": "learningos-chat-config/2",
            "provider": "gemini",
            "experimental_gemini": True,
        }), encoding="utf-8")
        turn_gc_pid_file = tmp_path / "turn-grandchild.pid"
        turn_vault = tmp_path / "turn-fake-los-root"
        (turn_vault / "tools").mkdir(parents=True)
        (turn_vault / "tools/los.py").write_text(
            f"""\
import subprocess, sys
from pathlib import Path
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.DEVNULL)
Path({str(turn_gc_pid_file)!r}).write_text(str(gc.pid), encoding="utf-8")
""",
            encoding="utf-8",
        )
        worker_file = Path(gemini.__file__).with_name("obsidian_chat_gemini_read.py").resolve()
        worker_driver = tmp_path / "worker_driver.py"
        worker_driver.write_text(
            """\
import importlib.util, io, json, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("w", sys.argv[1])
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
ep = mod.ReadEndpoint(Path(sys.argv[2]), "", "", "", timeout_s=float(sys.argv[3]), grace_s=0.1, kill_wait_s=0.5)
req = (json.dumps({
    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
    "params": {"name": "los_read", "arguments": {"operation": "bootstrap"}},
}) + "\\n").encode("utf-8")
try:
    mod.serve(ep, io.BytesIO(req), sys.stdout)
except mod.UncertainCleanupError:
    raise SystemExit(70) from None
""",
            encoding="utf-8",
        )
        fake_agy = tmp_path / "fake-agy-g2"
        fake_agy.write_text(
            f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path
argv = sys.argv[1:]
if argv == ["--version"]:
    print("1.6.1"); sys.exit(0)
if argv == ["--no-server", "login", "--status"]:
    sys.exit(0)
sys.stdin.read()
scratch_read = Path(os.environ["TMPDIR"]) / "read"
scratch_read.mkdir(parents=True, exist_ok=True)
# Run the real worker inside the controller-owned process group (NO start_new_session), with short timeout.
w_env = dict(os.environ)
w_env["TMPDIR"] = str(scratch_read)
w_proc = subprocess.run(
    [sys.executable, "-B", {str(worker_driver)!r}, {str(worker_file)!r}, {str(turn_vault)!r}, "0.3"],
    env=w_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
)
assert w_proc.returncode == 70, f"expected 70, got {{w_proc.returncode}}"
# Even if agy ignores the failed worker and emits an apparent SUCCESS, the controller must withhold the turn.
print(json.dumps({{"event": "init", "conversation_id": {CONV_ID!r}, "init": {{}}}}), flush=True)
print(json.dumps({{
    "event": "result",
    "result": {{
        "conversation_id": {CONV_ID!r},
        "status": "SUCCESS",
        "structured_output": {{"answer_markdown": "SHOULD-BE-WITHHELD", "proposal": None}},
        "usage": {{"input_tokens": 55, "output_tokens": 5}},
    }},
}}), flush=True)
""",
            encoding="utf-8",
        )
        fake_agy.chmod(0o700)
        monkeypatch.setenv("LEARNINGOS_GEMINI_BIN", str(fake_agy))
        gemini._VERSION_CACHE.clear()
        monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
        if sys.platform != "darwin":
            from types import SimpleNamespace
            monkeypatch.setattr(
                gemini, "sys", SimpleNamespace(platform="darwin", base_prefix=sys.base_prefix, executable=sys.executable),
            )
        cid = str(uuid4())
        req = _request(root, "Run worker with pipe-retaining descendant", chat_id=cid)
        assert handle_chat(root, req) == 2
        out = capsys.readouterr().out
        assert "SHOULD-BE-WITHHELD" not in out
        assert "cleanup could not be verified" in out
        # Outer process-group teardown must have killed the pipe-retaining grandchild!
        assert turn_gc_pid_file.is_file()
        assert _wait_pid_dead(int(turn_gc_pid_file.read_text(encoding="utf-8")))
        # Incomplete usage preserved even though answer was withheld.
        usage = json.loads((state / "usage" / f"{req.key}.json").read_text(encoding="utf-8"))
        assert usage["incomplete"] is True and usage["reported"] == {"input_tokens": 55, "output_tokens": 5}
        assert sibling.poll() is None

        # 3. Controller Stop (SIGTERM while agy -> worker -> read child + grandchild are running) kills the whole group.
        stop_gc_pid_file = tmp_path / "stop-grandchild.pid"
        stop_ready_file = tmp_path / "stop-ready.flag"
        (turn_vault / "tools/los.py").write_text(
            f"""\
import subprocess, sys, time
from pathlib import Path
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.DEVNULL)
Path({str(stop_gc_pid_file)!r}).write_text(str(gc.pid), encoding="utf-8")
Path({str(stop_ready_file)!r}).write_text("ready", encoding="utf-8")
time.sleep(30)
""",
            encoding="utf-8",
        )
        stop_agy = tmp_path / "fake-agy-stop"
        stop_agy.write_text(
            f"""#!{sys.executable}
import subprocess, sys
argv = sys.argv[1:]
if argv == ["--version"]:
    print("1.6.1"); sys.exit(0)
if argv == ["--no-server", "login", "--status"]:
    sys.exit(0)
sys.stdin.read()
subprocess.run(
    [sys.executable, "-B", {str(worker_driver)!r}, {str(worker_file)!r}, {str(turn_vault)!r}, "30.0"],
    check=False,
)
""",
            encoding="utf-8",
        )
        stop_agy.chmod(0o700)
        monkeypatch.setenv("LEARNINGOS_GEMINI_BIN", str(stop_agy))
        gemini._VERSION_CACHE.clear()
        import threading

        def send_stop() -> None:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not stop_ready_file.exists():
                time.sleep(0.02)
            os.kill(os.getpid(), _signal.SIGTERM)

        stopper = threading.Thread(target=send_stop, daemon=True)
        stopper.start()
        assert handle_chat(root, _request(root, "Stop mid-read", chat_id=str(uuid4()))) == 143
        stopper.join(timeout=5.0)
        capsys.readouterr()
        assert stop_gc_pid_file.is_file()
        assert _wait_pid_dead(int(stop_gc_pid_file.read_text(encoding="utf-8")))
        assert sibling.poll() is None
    finally:
        with subprocess.Popen if False else __import__("contextlib").suppress(ProcessLookupError):
            os.killpg(sibling.pid, _signal.SIGKILL)
        sibling.wait(timeout=5)


def test_worker_cleanup_marker_publication_failure_and_restarted_worker_fail_closed(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Negative witness: marker write/arm/disarm failures and restarted workers never fail open on apparent agy SUCCESS."""
    root, state, _fake_home = _setup_world(mini_repo, tmp_path, monkeypatch)
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "provider": "gemini",
        "experimental_gemini": True,
    }), encoding="utf-8")
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    if sys.platform != "darwin":
        from types import SimpleNamespace
        monkeypatch.setattr(
            gemini, "sys", SimpleNamespace(platform="darwin", base_prefix=sys.base_prefix, executable=sys.executable),
        )

    worker_file = Path(gemini.__file__).with_name("obsidian_chat_gemini_read.py").resolve()
    worker_driver = tmp_path / "marker_worker_driver.py"
    worker_driver.write_text(
        """\
import importlib.util, io, json, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("w", sys.argv[1])
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
ep = mod.ReadEndpoint(Path(sys.argv[2]), "", "", "", timeout_s=float(sys.argv[3]), grace_s=0.1, kill_wait_s=0.5)
req = (json.dumps({
    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
    "params": {"name": "los_read", "arguments": {"operation": "bootstrap"}},
}) + "\\n").encode("utf-8")
try:
    mod.serve(ep, io.BytesIO(req), sys.stdout)
except mod.UncertainCleanupError:
    raise SystemExit(70) from None
""",
        encoding="utf-8",
    )

    real_finish = GEMINI_PROVIDER.finish_turn

    def restore_and_finish(scratch: Path | None) -> None:
        if scratch is not None and (scratch / "read").exists():
            os.chmod(scratch / "read", 0o700)
        real_finish(scratch)

    monkeypatch.setattr(GEMINI_PROVIDER, "finish_turn", restore_and_finish)

    # 1. Mid-read TMPDIR becomes read-only (0500) while a pipe-retaining grandchild runs + apparent agy SUCCESS.
    gc_pid_file = tmp_path / "ro-gc.pid"
    ro_vault = tmp_path / "ro-vault"
    (ro_vault / "tools").mkdir(parents=True)
    (ro_vault / "tools/los.py").write_text(
        f"""\
import os, subprocess, sys
from pathlib import Path
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.DEVNULL)
Path({str(gc_pid_file)!r}).write_text(str(gc.pid), encoding="utf-8")
os.chmod(os.environ["TMPDIR"], 0o500)
""",
        encoding="utf-8",
    )
    fake_agy_ro = tmp_path / "fake-agy-ro"
    fake_agy_ro.write_text(
        f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path
argv = sys.argv[1:]
if argv == ["--version"]:
    print("1.6.1"); sys.exit(0)
if argv == ["--no-server", "login", "--status"]:
    sys.exit(0)
sys.stdin.read()
scratch_read = Path(os.environ["TMPDIR"]) / "read"
w_env = dict(os.environ)
w_env["TMPDIR"] = str(scratch_read)
w_proc = subprocess.run(
    [sys.executable, "-B", {str(worker_driver)!r}, {str(worker_file)!r}, {str(ro_vault)!r}, "0.3"],
    env=w_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
)
assert w_proc.returncode == 70, f"expected 70, got {{w_proc.returncode}}"
# Even if agy ignores exit 70 and emits apparent SUCCESS, controller must withhold the turn.
print(json.dumps({{"event": "init", "conversation_id": {CONV_ID!r}, "init": {{}}}}), flush=True)
print(json.dumps({{
    "event": "result",
    "result": {{
        "conversation_id": {CONV_ID!r},
        "status": "SUCCESS",
        "structured_output": {{"answer_markdown": "MUST-NOT-ACCEPT-RO", "proposal": None}},
        "usage": {{"input_tokens": 61, "output_tokens": 7}},
    }},
}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_agy_ro.chmod(0o700)
    monkeypatch.setenv("LEARNINGOS_GEMINI_BIN", str(fake_agy_ro))
    gemini._VERSION_CACHE.clear()
    req_ro = _request(root, "Mid-read read-only scratch", chat_id=str(uuid4()))
    assert handle_chat(root, req_ro) == 2
    out_ro = capsys.readouterr().out
    assert "MUST-NOT-ACCEPT-RO" not in out_ro and "cleanup could not be verified" in out_ro
    assert gc_pid_file.is_file() and _wait_pid_dead(int(gc_pid_file.read_text(encoding="utf-8")))
    usage_ro = json.loads((state / "usage" / f"{req_ro.key}.json").read_text(encoding="utf-8"))
    assert usage_ro["incomplete"] is True and usage_ro["reported"] == {"input_tokens": 61, "output_tokens": 7}

    # 2. Pre-launch unwritable scratch/read (0500): worker refuses BEFORE spawning los.py, and controller withholds.
    spawned_flag = tmp_path / "must-not-spawn.flag"
    pre_vault = tmp_path / "pre-vault"
    (pre_vault / "tools").mkdir(parents=True)
    (pre_vault / "tools/los.py").write_text(
        f'from pathlib import Path\nPath({str(spawned_flag)!r}).write_text("spawned", encoding="utf-8")\nprint("{{}}")\n',
        encoding="utf-8",
    )
    fake_agy_pre = tmp_path / "fake-agy-pre"
    fake_agy_pre.write_text(
        f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path
argv = sys.argv[1:]
if argv == ["--version"]:
    print("1.6.1"); sys.exit(0)
if argv == ["--no-server", "login", "--status"]:
    sys.exit(0)
sys.stdin.read()
scratch_read = Path(os.environ["TMPDIR"]) / "read"
os.chmod(scratch_read, 0o500)
w_env = dict(os.environ)
w_env["TMPDIR"] = str(scratch_read)
w_proc = subprocess.run(
    [sys.executable, "-B", {str(worker_driver)!r}, {str(worker_file)!r}, {str(pre_vault)!r}, "2.0"],
    env=w_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
)
assert w_proc.returncode == 70, f"expected 70, got {{w_proc.returncode}}"
print(json.dumps({{"event": "init", "conversation_id": {CONV_ID!r}, "init": {{}}}}), flush=True)
print(json.dumps({{
    "event": "result",
    "result": {{
        "conversation_id": {CONV_ID!r},
        "status": "SUCCESS",
        "structured_output": {{"answer_markdown": "MUST-NOT-ACCEPT-PRE", "proposal": None}},
        "usage": {{"input_tokens": 41, "output_tokens": 4}},
    }},
}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_agy_pre.chmod(0o700)
    monkeypatch.setenv("LEARNINGOS_GEMINI_BIN", str(fake_agy_pre))
    gemini._VERSION_CACHE.clear()
    req_pre = _request(root, "Pre-launch unwritable scratch", chat_id=str(uuid4()))
    assert handle_chat(root, req_pre) == 2
    out_pre = capsys.readouterr().out
    assert "MUST-NOT-ACCEPT-PRE" not in out_pre and "cleanup could not be verified" in out_pre
    assert not spawned_flag.exists(), "worker must refuse before spawning any child when marker cannot be armed"

    # 3. Restarted second worker in the same turn cannot overwrite/clear an armed marker (O_EXCL fails closed).
    clean_vault = tmp_path / "clean-vault"
    (clean_vault / "tools").mkdir(parents=True)
    (clean_vault / "tools/los.py").write_text('print("{}")\n', encoding="utf-8")
    fake_agy_restart = tmp_path / "fake-agy-restart"
    fake_agy_restart.write_text(
        f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path
argv = sys.argv[1:]
if argv == ["--version"]:
    print("1.6.1"); sys.exit(0)
if argv == ["--no-server", "login", "--status"]:
    sys.exit(0)
sys.stdin.read()
scratch_read = Path(os.environ["TMPDIR"]) / "read"
# Simulate Worker #1 leaving the marker armed after a crash or uncertain cleanup.
(scratch_read / {UNCERTAIN_CLEANUP_MARKER!r}).write_bytes(b"read-in-flight\\n")
w_env = dict(os.environ)
w_env["TMPDIR"] = str(scratch_read)
w_proc = subprocess.run(
    [sys.executable, "-B", {str(worker_driver)!r}, {str(worker_file)!r}, {str(clean_vault)!r}, "2.0"],
    env=w_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
)
assert w_proc.returncode == 70, f"expected 70 on restarted worker, got {{w_proc.returncode}}"
assert (scratch_read / {UNCERTAIN_CLEANUP_MARKER!r}).is_file()
print(json.dumps({{"event": "init", "conversation_id": {CONV_ID!r}, "init": {{}}}}), flush=True)
print(json.dumps({{
    "event": "result",
    "result": {{
        "conversation_id": {CONV_ID!r},
        "status": "SUCCESS",
        "structured_output": {{"answer_markdown": "MUST-NOT-ACCEPT-RESTART", "proposal": None}},
        "usage": {{"input_tokens": 51, "output_tokens": 5}},
    }},
}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_agy_restart.chmod(0o700)
    monkeypatch.setenv("LEARNINGOS_GEMINI_BIN", str(fake_agy_restart))
    gemini._VERSION_CACHE.clear()
    req_restart = _request(root, "Restarted worker after armed marker", chat_id=str(uuid4()))
    assert handle_chat(root, req_restart) == 2
    out_restart = capsys.readouterr().out
    assert "MUST-NOT-ACCEPT-RESTART" not in out_restart and "cleanup could not be verified" in out_restart

    # 4. Rogue child removing the armed marker during read causes disarm to fail closed and re-arm.
    tamper_vault = tmp_path / "tamper-vault"
    (tamper_vault / "tools").mkdir(parents=True)
    (tamper_vault / "tools/los.py").write_text(
        f'import os\nfrom pathlib import Path\n(Path(os.environ["TMPDIR"]) / {UNCERTAIN_CLEANUP_MARKER!r}).unlink()\nprint("{{}}")\n',
        encoding="utf-8",
    )
    tamper_dir = tmp_path / "tamper-scratch"
    (tamper_dir / "read").mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("TMPDIR", str(tamper_dir / "read"))
    monkeypatch.setattr(tempfile, "tempdir", str(tamper_dir / "read"))
    ep_tamper = ReadEndpoint(tamper_vault, "", "", "", timeout_s=2.0)
    with pytest.raises(UncertainCleanupError):
        ep_tamper.read({"operation": "bootstrap"})
    assert GEMINI_PROVIDER.worker_cleanup_uncertain(tamper_dir) is True


def test_controller_gemini_session_integrity_use_status_and_reset(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root, state, _fake_home = _setup_world(mini_repo, tmp_path, monkeypatch)
    # Without experimental_gemini: true, /use gemini stays refused.
    assert handle_chat(root, _request(root, "/use gemini", chat_id=str(uuid4()))) == 0
    assert "Gemini is not verified for this chat yet." in capsys.readouterr().out

    # Enable experimental_gemini in v2 config.
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "provider": "codex",
        "experimental_gemini": True,
        "providers": {"gemini": {"model": "gemini-4-neon", "effort": "high"}},
    }), encoding="utf-8")
    cfg = load_chat_config(state)
    assert cfg.experimental_gemini is True and cfg.providers["gemini"] == ProviderConfig("gemini-4-neon", "high")

    # /use gemini succeeds when experimental_gemini is enabled.
    cid = str(uuid4())
    assert handle_chat(root, _request(root, "/use gemini", chat_id=cid)) == 0
    assert "Using gemini (experimental) for this chat." in capsys.readouterr().out

    seen_prompts: list[str] = []
    monkeypatch.setattr(GEMINI_PROVIDER, "discover_binary", lambda: "/fake/agy")
    monkeypatch.setattr(GEMINI_PROVIDER, "build_env", lambda _b: {"HOME": str(tmp_path / "ghome"), "PATH": "/usr/bin:/bin"})
    monkeypatch.setattr(GEMINI_PROVIDER, "prepare_turn", lambda **_kw: (tmp_path / "los-g-mock", {}))
    monkeypatch.setattr(GEMINI_PROVIDER, "finish_turn", lambda _s: None)
    monkeypatch.setattr(GEMINI_PROVIDER, "build_argv", lambda *a, **kw: ["/fake/agy"])
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *a: "")

    def fake_turn(_r, _cmd, _env, prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        seen_prompts.append(prompt)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("", encoding="utf-8")
        events = [
            {"event": "init", "conversation_id": CONV_ID, "init": {}},
            {
                "event": "result",
                "result": {
                    "conversation_id": CONV_ID,
                    "status": "SUCCESS",
                    "structured_output": {"answer_markdown": f"Turn {len(seen_prompts)} ok.", "proposal": None},
                    "usage": {"input_tokens": 100 * len(seen_prompts), "output_tokens": 20, "total_tokens": 120 * len(seen_prompts)},
                },
            },
        ]
        read_fd, write_fd = os.pipe()
        with os.fdopen(write_fd, "wb") as writer:
            writer.write("".join(json.dumps(e) + "\n" for e in events).encode())
        assert recorder is not None
        with os.fdopen(read_fd, "rb", buffering=0) as reader:
            return 0, provider.read_events(reader, time.monotonic() + 5, on_thread, recorder)

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)

    # Turn 1 (resume=True after /use gemini): sends full dynamic context in stream-json stdin and writes sidecar.
    req1 = _request(root, "Explain eigenvectors.", resume=True, chat_id=cid, active_file_path="note.md", active_file_text="Body 1", selection="Sel 1")
    assert handle_chat(root, req1) == 0
    out1 = capsys.readouterr().out
    assert "Turn 1 ok." in out1
    msg1 = json.loads(seen_prompts[-1])
    assert msg1["event"] == "user"
    assert "<turn_context>" in msg1["message"]["content"]
    assert "Body 1" in msg1["message"]["content"] and "Sel 1" in msg1["message"]["content"]
    sidecar_path = state / "gemini" / f"{req1.key}.json"
    assert sidecar_path.is_file()

    # Turn 2: sends FULL dynamic context again (no context deduplication!).
    req2 = _request(root, "Follow up.", resume=True, chat_id=cid, active_file_path="note.md", active_file_text="Body 1", selection="Sel 2")
    assert handle_chat(root, req2) == 0
    assert "Turn 2 ok." in capsys.readouterr().out
    msg2 = json.loads(seen_prompts[-1])
    assert "<turn_context>" in msg2["message"]["content"]
    assert "Body 1" in msg2["message"]["content"] and "Sel 2" in msg2["message"]["content"]

    # Provider switch mid-conversation is refused.
    assert handle_chat(root, _request(root, "/use codex", resume=True, chat_id=cid)) == 0
    assert "Cannot switch provider" in capsys.readouterr().out

    # /status reports provider, Gemini status, and cumulative usage without leaking temp paths.
    monkeypatch.setattr(obsidian_chat, "gemini_status_label", lambda *, experimental_enabled: "experimental (enabled; agy 1.6.1)")
    assert handle_chat(root, _request(root, "/status", resume=True, chat_id=cid)) == 0
    status_out = capsys.readouterr().out
    assert f"- Provider: gemini; conversation {CONV_ID[:8]}, 2 turn(s)" in status_out
    assert "- Gemini status: experimental (enabled; agy 1.6.1)" in status_out
    assert "cumulative for this conversation" in status_out
    assert str(tmp_path) not in status_out

    # Prompt hash drift fails closed before launching.
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    sidecar["system_prompt_sha256"] = "0" * 64
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
    assert handle_chat(root, _request(root, "After drift", resume=True, chat_id=cid)) == 0
    assert "study prompt changed" in capsys.readouterr().out
    assert len(seen_prompts) == 2

    # Missing sidecar fails closed.
    sidecar_path.unlink()
    assert handle_chat(root, _request(root, "Missing sidecar", resume=True, chat_id=cid)) == 0
    assert "saved Gemini session state is missing or unreadable" in capsys.readouterr().out
    assert len(seen_prompts) == 2

    # /reset clears sidecar & usage cleanly.
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
    assert handle_chat(root, _request(root, "/reset", resume=True, chat_id=cid)) == 0
    capsys.readouterr()
    assert not sidecar_path.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Gemini endpoint uses Darwin Seatbelt")
def test_read_profile_effects(tmp_path: Path) -> None:
    """Real macOS Seatbelt effect check for the narrow typed read worker (zero skips in CI)."""
    world = tmp_path.resolve()
    repo = world / "repository"
    materials = world / "materials"
    view = world / "view"
    model = world / "model"
    scratch = world / "scratch"
    sibling = world / "sibling-view"
    raw = world / "reading-memory"
    provider = world / "provider-home"
    other_tmp = world / "unrelated-tmp"
    allowed = (repo, materials, view, model)
    denied = (sibling, raw, provider, other_tmp)
    for folder in (*allowed, *denied, scratch):
        folder.mkdir()
        (folder / "fixture").write_text("synthetic", encoding="utf-8")
    (repo / "alias").symlink_to(provider / "fixture")
    profile = world / "read.sb"
    profile.write_text(endpoint_profile(repo, (view, model), scratch), encoding="utf-8")
    with (
        tempfile.TemporaryDirectory(prefix="los-gemini-ipc-", dir="/private/tmp") as ipc_dir,
        socket.socket() as listener,
        socket.socket(socket.AF_UNIX) as ipc,
    ):
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        ipc_path = str(Path(ipc_dir) / "witness.sock")
        ipc.bind(ipc_path)
        ipc.listen()
        script = """
import os, socket, sys
from pathlib import Path
w = Path(sys.argv[1])
def denied(action):
    try:
        action()
    except PermissionError:
        return
    raise AssertionError('unexpected permission')
for name in ('repository', 'materials', 'view', 'model'):
    assert (w / name / 'fixture').read_text() == 'synthetic'
    denied(lambda: (w / name / 'changed').touch())
for path in ('sibling-view/fixture', 'reading-memory/fixture', 'provider-home/fixture',
             'unrelated-tmp/fixture', 'repository/alias'):
    denied(lambda: (w / path).read_bytes())
denied(lambda: (w / 'unrelated-tmp/changed').touch())
(w / 'scratch/witness').write_text('ok')
assert 'GEMINI_API_KEY' not in os.environ
denied(lambda: socket.create_connection(('127.0.0.1', int(sys.argv[2])), timeout=1))
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as dns_socket:
    denied(lambda: dns_socket.sendto(b'synthetic DNS socket check', ('127.0.0.1', int(sys.argv[2]))))
with socket.socket(socket.AF_UNIX) as ipc_socket:
    denied(lambda: ipc_socket.connect(sys.argv[3]))
"""
        interpreter = str(Path(sys.executable).resolve())
        child = subprocess.run(
            [
                "/usr/bin/sandbox-exec", "-f", str(profile), interpreter, "-B", "-I", "-c",
                script, str(world), str(port), ipc_path,
            ],
            check=False,
            capture_output=True,
            timeout=15,
            cwd=scratch,
            env={"PATH": "/usr/bin:/bin", "HOME": str(scratch), "TMPDIR": str(scratch)},
            text=True,
        )
    assert child.returncode == 0, child.stderr
    assert (scratch / "witness").read_text(encoding="utf-8") == "ok"
    assert all(not (folder / "changed").exists() for folder in (*allowed, *denied))


@pytest.mark.skipif(__import__("shutil").which("pdftotext") is None, reason="pdftotext missing")
def test_gemini_endpoint_real_material_search_prefers_own_slides_and_continues(
    mini_repo: Path,
) -> None:
    """F3/F4: typed material-search ranks the open lecture's slides first, sees external books,
    and carries offset + expected_observations through a real continuation."""
    import hashlib
    import re
    import shutil

    import build_material_search_index as builder
    import material_text
    import materials_manifest
    import yaml
    from repo_builders import _add_material_overview, write_minimal_pdf, write_yaml
    from scenario_fixtures import FIXED_DAY

    from learning_os.domain.material_inventory import render_manifest

    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    unit_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    unit = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    unit["scope_sources"][0]["locator"] = "lecture-01.pdf"
    write_yaml(unit_path, unit)
    mat_root = mini_repo.parent / "materials"
    own_path = mat_root / "source-demo-book" / "lecture-01.pdf"
    book_path = mat_root / "source-demo-book" / "book.pdf"
    write_minimal_pdf(own_path, [
        f"Slide {i} vanishing gradient alpha{i} " + ("text " * 30) for i in range(1, 4)
    ])
    write_minimal_pdf(book_path, [
        f"Book page {i} vanishing gradient beta{i} " + ("text " * 30) for i in range(1, 13)
    ])
    own_sha = hashlib.sha256(own_path.read_bytes()).hexdigest()
    book_sha = hashlib.sha256(book_path.read_bytes()).hexdigest()
    own_prefix = own_sha[:12]
    book_prefix = book_sha[:12]

    manifest = materials_manifest.build(mat_root)
    manifest["captured"] = FIXED_DAY
    manifest_path = mini_repo / "records/materials-manifest.yaml"
    manifest_path.write_text(render_manifest(manifest), encoding="utf-8")
    assert material_text.main([
        "--cache-dir", str(mini_repo / "generated/.text-cache"),
        "--manifest", str(manifest_path),
        "--materials-root", str(mat_root),
    ]) == 0
    builder.build_index_generation(mini_repo)
    from learning_os.store.materials.search_index import (
        OutlineSection,
        get_outline_base_dir,
        outline_payload,
    )

    outline_base = get_outline_base_dir(mini_repo)
    outline_base.mkdir(parents=True, exist_ok=True)
    for sha, pages, name in ((own_sha, 3, "lecture-01.pdf"), (book_sha, 12, "book.pdf")):
        sections = [OutlineSection(f"Section {i}", 0, (), i, i) for i in range(1, pages + 1)]
        (outline_base / f"{sha}.json").write_text(
            json.dumps(outline_payload(sha, name, pages, "present", sections, "tests")),
            encoding="utf-8",
        )
    tools_dir = mini_repo / "tools"
    if tools_dir.exists():
        shutil.rmtree(tools_dir)
    tools_dir.symlink_to(Path(__file__).resolve().parent.parent / "tools", target_is_directory=True)

    endpoint = ReadEndpoint(mini_repo, "module-demo", "unit-demo-l01", "")
    first = endpoint.read({"operation": "material-search", "argument": "vanishing gradient"})
    assert "Your slides first." in first
    rows = re.findall(r"^\d+ .* · ([0-9a-f]{12}):\d+$", first, re.M)
    assert len(rows) == 5
    assert rows[:3] == [own_prefix] * 3
    assert book_prefix in rows[3:]
    match = re.search(r"--offset 5 --expected-observations ([0-9a-f]{16})", first)
    assert match is not None
    obs = match.group(1)

    second = endpoint.read({
        "operation": "material-search",
        "argument": "vanishing gradient",
        "offset": 10,
        "expected_observations": obs,
    })
    ranks = [int(n) for n in re.findall(r"^(\d+) ", second, re.M)]
    assert ranks == [11, 12, 13, 14, 15]
    with pytest.raises(ReadRefusal):
        endpoint.read({
            "operation": "material-search",
            "argument": "vanishing gradient",
            "offset": 10,
            "expected_observations": "0" * 16,
        })


def test_typed_read_endpoint_exposes_note_selectors_search_projection_and_claim_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = ReadEndpoint(tmp_path, "", "unit-demo", "")
    invocations: list[list[str]] = []

    def fake_run(argv: list[str], *, expect_json: bool = True) -> str:
        invocations.append(list(argv))
        return json.dumps({"ok": True})

    monkeypatch.setattr(endpoint, "_invoke", fake_run)

    endpoint.read({"operation": "note-read", "argument": "note-demo-1", "toc": True})
    assert invocations[-1] == ["note-read", "--json", "--limit", "12000", "--toc", "--", "note-demo-1"]
    endpoint.read({
        "operation": "note-read", "argument": "note-demo-1", "section": "3",
        "context_sections": 1, "omit_frontmatter": True,
    })
    assert invocations[-1] == [
        "note-read", "--json", "--limit", "12000", "--section", "3",
        "--context-sections", "1", "--omit-frontmatter", "--", "note-demo-1",
    ]
    endpoint.read({
        "operation": "note-read", "argument": "note-demo-1", "query": "validity",
        "context_sections": 2, "projection": "agent",
    })
    assert invocations[-1] == [
        "note-read", "--json", "--limit", "12000", "--query", "validity",
        "--context-sections", "2", "--projection", "agent", "--", "note-demo-1",
    ]
    endpoint.read({
        "operation": "note-read", "argument": "note-demo-1", "offset": 12000,
        "expected_snapshot": "snap-1",
    })
    assert invocations[-1] == [
        "note-read", "--json", "--limit", "12000", "--offset", "12000",
        "--expected-snapshot", "snap-1", "--", "note-demo-1",
    ]
    endpoint.read({"operation": "search", "argument": "gradient", "projection": "agent"})
    assert invocations[-1] == [
        "search", "--json", "--type", "note", "--content", "--limit", "10",
        "--projection", "agent", "--", "gradient",
    ]
    endpoint.read({"operation": "claim-check", "argument": "note-demo-1"})
    assert invocations[-1] == ["claim-check", "--note", "note-demo-1", "--json"]

    before = len(invocations)
    for arguments, match in [
        ({"operation": "note-read", "argument": "note-demo-1", "toc": True, "section": "3"}, "only one of"),
        ({"operation": "note-read", "argument": "note-demo-1", "section": "3", "query": "x"}, "only one of"),
        ({"operation": "note-read", "argument": "note-demo-1", "context_sections": 1}, "requires section or query"),
        ({"operation": "note-read", "argument": "note-demo-1", "context_sections": 9}, "between 0 and 5"),
        ({"operation": "note-read", "argument": "note-demo-1", "projection": "raw"}, "full or agent"),
        ({"operation": "note-read", "argument": "note-demo-1", "section": ""}, "heading index"),
        ({"operation": "search", "argument": "x", "toc": True}, "does not accept note-read"),
        ({"operation": "claim-check", "argument": "../secret.md"}, "valid canonical note id"),
        ({"operation": "material-search", "argument": "x", "section": "1"}, "note-read"),
        ({"operation": "resume", "toc": True}, "note-read"),
    ]:
        with pytest.raises(ReadRefusal, match=match):
            endpoint.read(arguments)
    assert len(invocations) == before
