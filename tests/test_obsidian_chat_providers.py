"""Multi-provider seam, config v2, /use routing, P9 kernel sandbox check, and P10 request-id tests (B1)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import codex_obsidian
import pytest
import yaml
from conftest import route_legacy_turn_through_run
from repo_builders import add_curriculum

from learning_os.adapters import obsidian_chat, obsidian_chat_core, obsidian_chat_provider
from learning_os.adapters.obsidian_chat import (
    PROTOCOL,
    ChatContext,
    ChatMap,
    ChatRequest,
    Scope,
    handle_chat,
    load_chat_config,
    receipt_index,
)
from learning_os.adapters.obsidian_chat_core import controller_message, sandbox_markers_present
from learning_os.adapters.obsidian_chat_proposals import (
    check_and_seal,
    load_proposal,
    reconcile_all,
    validate_proposal,
)
from learning_os.adapters.obsidian_chat_provider import (
    CODEX_PROVIDER,
    VERIFIED_PROVIDERS,
    ProviderConfig,
    ProviderConfigError,
    codex_argv,
    get_provider,
)

CHAT_ID = "182dae00-bb5d-4c79-8a22-f09918f1613f"
NONCE = "n" * 43
SCOPE = Scope("stage", "module-demo", "unit-demo-l01", "stage-demo", "working-note")


def test_event_line_limit_applies_before_delivery_even_with_newline() -> None:
    valid = b'{"a":1}'
    oversized = b'{"a":22}'
    seen: list[dict[str, object]] = []
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stream:
        with os.fdopen(writer, "wb") as source:
            source.write(valid + b"\n" + oversized + b"\n")
        with pytest.raises(subprocess.TimeoutExpired):
            obsidian_chat_provider.read_jsonl_events(
                stream, time.monotonic() + 5, seen.append, provider="claude", max_line=len(valid),
            )
    assert seen == [{"a": 1}]


def _request(root: Path, message: str, *, resume: bool = False, chat_id: str = CHAT_ID) -> ChatRequest:
    return ChatRequest(
        chat_id,
        resume,
        NONCE,
        message,
        ChatContext(root.resolve(), None, None, None, None),
    )


def _setup_vault(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    codex_dir = root / ".codex"
    codex_dir.mkdir(exist_ok=True)
    (codex_dir / "config.toml").write_text('model = "fixture-codex"\nmodel_reasoning_effort = "high"\n')
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    state = tmp_path / "chat-state"
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    return root, state


def _make_fake_provider(
    name: str,
    *,
    binary_path: str | None = None,
    session_id: str = "alt-session-1",
    request_id_prefix: str | None = None,
    events_log: list[str] | None = None,
    argv_log: list[tuple[list[str], ProviderConfig | None]] | None = None,
):
    prefix = f"{name}-" if request_id_prefix is None else request_id_prefix

    class _FakeProvider:
        def __init__(self) -> None:
            self.name = name
            self.gateway_channel = "codex"
            self.request_id_prefix = prefix

        @property
        def usage_scope(self) -> str:
            return "conversation"

        def discover_binary(self) -> str:
            return binary_path or f"/fake/{self.name}"

        def load_config(self, _root: Path) -> ProviderConfig:
            return ProviderConfig(f"{self.name}-default", "medium")

        def build_env(self, _binary: str) -> dict[str, str]:
            return {k: v for k, v in os.environ.items() if k != "CODEX_HOME"} | {"FAKE_PROVIDER": self.name}

        def prepare_turn(self, *, root: Path, scope: object, read_roots=(), has_research: bool = False):
            del root, scope, read_roots, has_research
            return None, {}

        def finish_turn(self, scratch: Path | None) -> None:
            del scratch

        def build_argv(
            self,
            binary: str,
            _root: Path,
            session_id_arg: str | None,
            _schema_path: Path | None,
            web: bool = False,
            *,
            config: ProviderConfig | None = None,
            extra_read_roots=(),
            turn_scratch: Path | None = None,
            study_prompt: bool = False,
        ) -> list[str]:
            del extra_read_roots, turn_scratch, study_prompt
            cmd = [
                binary,
                "--session",
                session_id_arg or "new",
                "--web" if web else "--no-web",
                "--model",
                config.model if config else "default",
                "--effort",
                config.effort if config else "default",
            ]
            if argv_log is not None:
                argv_log.append((cmd, config))
            return cmd

        def is_valid_session_id(self, value: object) -> bool:
            return isinstance(value, str) and value.startswith("alt-session-")

        def read_events(self, stdout, _deadline: float, on_session, _recorder) -> str:
            if events_log is not None:
                events_log.append(self.name)
            on_session(session_id)
            return stdout.read().decode("utf-8")

        def normalize_answer(self, raw: str) -> tuple[str, object]:
            data = json.loads(raw)
            return str(data["answer_markdown"]), data.get("proposal")

    return _FakeProvider()


def test_registry_defaults_and_unverified_refusal():
    # Claude is verified by U7 C2 (live evidence in the campaign records); Gemini is not yet.
    assert VERIFIED_PROVIDERS == frozenset({"codex", "claude"})
    assert get_provider("codex") is CODEX_PROVIDER
    assert get_provider(" Codex ") is CODEX_PROVIDER
    assert get_provider("claude").name == "claude"
    with pytest.raises(ProviderConfigError, match="Gemini is not verified for this chat yet\\."):
        get_provider("gemini")
    with pytest.raises(ProviderConfigError, match="Unknown chat provider"):
        get_provider("other")


def test_config_v1_v2_and_codex_fallback(mini_repo, tmp_path, monkeypatch, capsys):
    root, state = _setup_vault(mini_repo, tmp_path, monkeypatch)
    state.mkdir(mode=0o700)
    schema = tmp_path / "answer.schema.json"
    schema.write_text("{}")

    # Missing config -> v1 defaults, Codex reads .codex/config.toml
    assert load_chat_config(state).provider == "codex"
    assert load_chat_config(state).web_search is False
    expected_first = codex_argv("/fake/codex", root, None, schema, False)
    expected_resume = codex_argv("/fake/codex", root, "11111111-1111-4111-8111-111111111111", schema, False)
    assert "-m" in expected_first and "fixture-codex" in expected_first
    assert CODEX_PROVIDER.build_argv("/fake/codex", root, None, schema, False) == expected_first
    assert CODEX_PROVIDER.build_argv(
        "/fake/codex", root, "11111111-1111-4111-8111-111111111111", schema, False,
    ) == expected_resume

    # v1 config
    (state / "config.json").write_text('{"schema":"learningos-chat-config/1","web_search":true}')
    cfg_v1 = load_chat_config(state, "k1")
    assert cfg_v1.provider == "codex" and cfg_v1.web_search is True and cfg_v1.providers == {}

    # v2 config without providers.codex keeps reading .codex/config.toml
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "web_search": False,
        "provider": "codex",
        "providers": {"claude": {"model": "claude-test", "effort": "medium"}},
    }))
    cfg_v2_no_codex = load_chat_config(state, "k2")
    assert cfg_v2_no_codex.provider == "codex"
    assert "codex" not in cfg_v2_no_codex.providers

    seen_cmds: list[list[str]] = []

    def fake_session(_r, cmd, _env, _prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        del provider, recorder
        seen_cmds.append(cmd)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.touch()
        on_thread("83fecf57-abe3-4662-aba2-78cf843114f1")
        return 0, json.dumps({"answer_markdown": "Ok", "proposal": None})

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_session)
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    assert handle_chat(root, _request(root, "Explain"), lambda: "/fake/codex") == 0
    assert seen_cmds[-1][seen_cmds[-1].index("-m") + 1] == "fixture-codex"

    # v2 config WITH providers.codex overrides model and effort
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "provider": "codex",
        "providers": {"codex": {"model": "gpt-override", "effort": "low"}},
    }))
    assert handle_chat(root, _request(root, "Next", resume=True), lambda: "/fake/codex") == 0
    assert seen_cmds[-1][seen_cmds[-1].index("-m") + 1] == "gpt-override"
    assert 'model_reasoning_effort="low"' in seen_cmds[-1]

    # v2 config with unverified default provider refuses model turn but allows log:/reset
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "provider": "gemini",
    }))
    assert handle_chat(root, _request(root, "Explain", chat_id=str(uuid4())), lambda: "/fake/gemini") == 0
    assert "Gemini is not verified for this chat yet." in capsys.readouterr().out
    assert handle_chat(root, _request(root, "log: still offline", chat_id=str(uuid4()))) == 0
    assert "Logged to your inbox:" in capsys.readouterr().out

    # #119: an invalid config logs config-refused and carries its reason, never a silent default
    bad_documents = [
        json.dumps({"schema": "learningos-chat-config/2", "provider": "unknown"}),
        json.dumps({"schema": "learningos-chat-config/2", "providers": {"codex": {"model": "", "effort": "high"}}}),
        json.dumps({"schema": "learningos-chat-config/2", "providers": {"codex": {"model": "m", "effort": "bogus"}}}),
        json.dumps({"schema": "learningos-chat-config/2", "extra": 1}),
        '{"schema": "learningos-chat-config/2", "provider": "claude", "provider": "codex"}',
    ]
    for bad in bad_documents:
        (state / "config.json").write_text(bad)
        refused = load_chat_config(state, "bad-key")
        assert refused.error is not None and "could not be used" in refused.error, bad
    assert "duplicate JSON object key" in refused.error
    assert (state / "log.jsonl").read_text().count("config-refused") == len(bad_documents)


def test_use_command_refusals_persistence_and_reset_fallback(mini_repo, tmp_path, monkeypatch, capsys):
    root, state = _setup_vault(mini_repo, tmp_path, monkeypatch)
    assert controller_message("/use")
    assert controller_message("/use claude")
    assert controller_message("/use codex")

    # Unverified providers refused without invoking any model
    for target, expected in [("gemini", "Gemini is not verified for this chat yet."),
                             ("bogus", "Unknown provider"),
                             ("", "Usage: /use")]:
        msg = f"/use {target}".strip()
        assert handle_chat(
            root, _request(root, msg, chat_id=str(uuid4())),
            lambda: pytest.fail("/use refusal must not discover binary"),
        ) == 0
        assert expected in capsys.readouterr().out

    # Resumed unknown chat refuses /use
    assert handle_chat(root, _request(root, "/use codex", resume=True, chat_id=str(uuid4()))) == 0
    assert "don't know this chat" in capsys.readouterr().out

    # Register a temporary verified non-Codex provider backed by a real fake executable
    fake_alt = tmp_path / "fake-alt-cli"
    fake_alt.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'answer_markdown': 'From alt', 'proposal': None}), flush=True)\n",
        encoding="utf-8",
    )
    fake_alt.chmod(0o700)
    events_log: list[str] = []
    argv_log: list[tuple[list[str], ProviderConfig | None]] = []
    alt = _make_fake_provider("alt", binary_path=str(fake_alt), events_log=events_log, argv_log=argv_log)
    monkeypatch.setitem(obsidian_chat_provider._PROVIDERS, "alt", alt)
    monkeypatch.setattr(obsidian_chat_provider, "SUPPORTED_PROVIDERS", frozenset({"codex", "claude", "gemini", "alt"}))
    monkeypatch.setattr(obsidian_chat_provider, "VERIFIED_PROVIDERS", frozenset({"codex", "alt"}))
    monkeypatch.setattr(obsidian_chat, "SUPPORTED_PROVIDERS", obsidian_chat_provider.SUPPORTED_PROVIDERS)
    monkeypatch.setattr(obsidian_chat, "VERIFIED_PROVIDERS", obsidian_chat_provider.VERIFIED_PROVIDERS)
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")

    # 1) /use alt on new chat (resume=False), then first model turn arrives with resume=True (DEV-06)
    cid = str(uuid4())
    assert handle_chat(root, _request(root, "/use alt", chat_id=cid)) == 0
    assert "Using alt for this chat." in capsys.readouterr().out
    req1 = _request(root, "First question", resume=True, chat_id=cid)
    assert handle_chat(root, req1) == 0
    out1 = capsys.readouterr().out
    assert "From alt" in out1
    assert events_log == ["alt"]
    assert argv_log[-1][0][0] == str(fake_alt)
    saved = json.loads((state / "chats" / f"{req1.key}.json").read_bytes())
    assert saved["provider"] == "alt" and saved["state"] == "ready" and saved["thread_id"] == "alt-session-1"

    # 2) Second /use after a model turn is refused
    assert handle_chat(root, _request(root, "/use codex", resume=True, chat_id=cid)) == 0
    assert "Start a new chat or type /reset" in capsys.readouterr().out

    # 3) /reset clears provider; next turn without /use uses config default (codex)
    assert handle_chat(root, _request(root, "/reset", resume=True, chat_id=cid)) == 0
    capsys.readouterr()
    reset_map = json.loads((state / "chats" / f"{req1.key}.json").read_bytes())
    assert reset_map["state"] == "reset" and reset_map["provider"] is None

    codex_calls: list[str] = []

    def fake_codex_turn(_r, cmd, _env, _prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        del recorder
        codex_calls.append(provider.name)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.touch()
        on_thread("83fecf57-abe3-4662-aba2-78cf843114f1")
        return 0, json.dumps({"answer_markdown": "Back to codex", "proposal": None})

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_codex_turn)
    assert handle_chat(
        root, _request(root, "After reset", resume=True, chat_id=cid),
        find_codex_binary=lambda: "/fake/codex",
    ) == 0
    assert "Back to codex" in capsys.readouterr().out
    assert codex_calls == ["codex"]

    # 4) log: before any model turn leaves state="reset" so /use alt is still accepted
    cid2 = str(uuid4())
    assert handle_chat(root, _request(root, "log: preliminary note", chat_id=cid2)) == 0
    capsys.readouterr()
    assert handle_chat(root, _request(root, "/use alt", resume=True, chat_id=cid2)) == 0
    assert "Using alt for this chat." in capsys.readouterr().out

    # 5) Config v2 default="alt" does not hijack an existing codex-bound chat, nor does explicit mismatch
    (state / "config.json").write_text(json.dumps({"schema": "learningos-chat-config/2", "provider": "alt"}))
    assert handle_chat(
        root, _request(root, "Continue codex", resume=True, chat_id=cid),
        find_codex_binary=lambda: "/fake/codex",
    ) == 0
    assert "Back to codex" in capsys.readouterr().out
    assert codex_calls == ["codex", "codex"]
    assert handle_chat(
        root, _request(root, "Wrong explicit", resume=True, chat_id=cid),
        provider=alt,
    ) == 0
    assert "This conversation uses codex, not alt." in capsys.readouterr().out


def test_p9_sandbox_markers_kernel_and_platform_fallback(mini_repo, tmp_path, monkeypatch):
    # Env markers always trigger regardless of platform
    assert sandbox_markers_present({"CODEX_SANDBOX": "seatbelt"}) is True
    assert sandbox_markers_present({"CODEX_SANDBOX_NETWORK_DISABLED": "1"}) is True

    # Non-darwin falls back strictly to env markers
    monkeypatch.setattr(obsidian_chat_core.sys, "platform", "linux")
    assert sandbox_markers_present({}) is False

    # Darwin host is unsandboxed, while sandbox-exec triggers kernel sandbox_check
    monkeypatch.undo()
    if sys.platform == "darwin":
        assert sandbox_markers_present({}) is False
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from learning_os.adapters.obsidian_chat_core import sandbox_markers_present; "
            "print(sandbox_markers_present({}))"
        )
        proc = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", sys.executable, "-B", "-c", code,
             str(Path(__file__).resolve().parents[1] / "tools")],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True, text=True, check=True,
        )
        assert proc.stdout.strip() == "True"

        # Controller refuses inside sandbox-exec even without CODEX_SANDBOX env
        root, _state = _setup_vault(mini_repo, tmp_path, monkeypatch)
        payload = json.dumps({
            "protocol": PROTOCOL, "chat_id": CHAT_ID, "resume": False, "nonce": NONCE,
            "user_message": "Explain this",
            "context": {"vault_path": str(root)},
            "plugin": {"version": "1.5.3", "patch": "learningos-chat-patch/1"},
        }) + "\n"
        tools_dir = str(Path(__file__).resolve().parents[1] / "tools")
        entry_code = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "import codex_obsidian; from learning_os.adapters.obsidian_chat import PROTOCOL; "
            "codex_obsidian.ROOT = Path(sys.argv[2]); "
            "sys.exit(codex_obsidian.main(['--protocol', PROTOCOL]))"
        )
        sb_proc = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)",
             sys.executable, "-B", "-c", entry_code, tools_dir, str(root)],
            input=payload,
            env={"PATH": "/usr/bin:/bin", "LEARNINGOS_CHAT_STATE_DIR": str(tmp_path / "chat-state")},
            capture_output=True, text=True, timeout=20,
        )
        assert sb_proc.returncode == 0
        assert "must run outside the model sandbox" in sb_proc.stdout


def test_p10_request_id_prefix_and_channel_preserved(mini_repo, tmp_path, monkeypatch):
    root, state = _setup_vault(mini_repo, tmp_path, monkeypatch)
    state.mkdir(mode=0o700)
    req = _request(root, "Mark stage-demo complete")
    chat = replace(ChatMap.new(req, provider="codex"), turns=1)
    validated = validate_proposal(root, {
        "capability": "stage.progress.update",
        "payload_json": json.dumps({"unit_id": "unit-demo-l01", "stage_id": "stage-demo", "status": "complete"}),
        "rationale": "Done.",
    }, SCOPE, req.user_message)

    # Codex keeps channel="codex" and unprefixed request-chat-...
    codex_prop, _ = check_and_seal(root, state, req, chat, validated, provider=CODEX_PROVIDER)
    assert codex_prop.gateway_channel == "codex"
    assert codex_prop.request_id.startswith("request-chat-")

    # Non-Codex provider prefixes request_id while keeping channel="codex"
    alt = _make_fake_provider("claude", request_id_prefix="claude-")
    alt_prop, _ = check_and_seal(root, state, req, replace(chat, provider="claude"), validated, provider=alt)
    assert alt_prop.gateway_channel == "codex"
    assert alt_prop.request_id.startswith("claude-request-chat-")
    assert len(alt_prop.request_id) <= 128
    assert re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$", alt_prop.request_id)

    reloaded = load_proposal(state, alt_prop.proposal_id)
    assert reloaded is not None and reloaded.request_id == alt_prop.request_id

    # Legacy Phase A proposal JSON lacking request_id_prefix/gateway_channel loads with Codex defaults
    legacy_id = f"prop-{req.key[:8]}-1-deadbeef"
    legacy_payload = {"unit_id": "unit-demo-l01", "stage_id": "stage-demo", "status": "complete"}
    from learning_os.adapters.obsidian_chat_proposals import _json_bytes, _sha

    legacy_record = {
        "schema": "learningos-chat-proposal/1",
        "proposal_id": legacy_id,
        "chat_key": req.key,
        "chat_id": req.chat_id,
        "vault_path": str(root),
        "turn": 1,
        "capability": "stage.progress.update",
        "payload": legacy_payload,
        "payload_sha256": _sha(_json_bytes(legacy_payload)),
        "state": "presented",
        "history": [],
    }
    (state / "proposals" / f"{legacy_id}.json").write_bytes(_json_bytes(legacy_record))
    legacy_loaded = load_proposal(state, legacy_id)
    assert legacy_loaded is not None
    assert legacy_loaded.request_id_prefix == ""
    assert legacy_loaded.gateway_channel == "codex"
    assert legacy_loaded.request_id == f"request-chat-{legacy_id}"

    before, _ = receipt_index(root)
    reloaded.save(state, "approved")
    committed = reconcile_all(root, state, req.key)
    after, _ = receipt_index(root)
    assert len(after - before) == 1
    assert len(committed) == 1 and committed[0].receipt is not None
    receipt = yaml.safe_load((root / committed[0].receipt["receipt_path"]).read_text(encoding="utf-8"))
    assert receipt["request"]["channel"] == "codex"
    assert receipt["request"]["request_id"] == alt_prop.request_id


def test_legacy_cli_mode_uses_registry_and_config_v2(mini_repo, tmp_path, monkeypatch, capsys):
    root, state = _setup_vault(mini_repo, tmp_path, monkeypatch)
    state.mkdir(mode=0o700)
    monkeypatch.setattr(codex_obsidian, "ROOT", root)
    monkeypatch.setattr(codex_obsidian, "codex_binary", lambda: "/fake/codex")
    monkeypatch.setattr(obsidian_chat, "snapshot_tree", lambda _r: {})

    calls: list[list[str]] = []
    monkeypatch.setattr(
        obsidian_chat.subprocess, "run",
        lambda cmd, **_kw: calls.append(cmd) or SimpleNamespace(returncode=0, stdout="ok", stderr=""),
    )
    route_legacy_turn_through_run(monkeypatch)
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "provider": "codex",
        "providers": {"codex": {"model": "gpt-legacy-v2", "effort": "medium"}},
    }))
    assert codex_obsidian.main(["Explain"]) == 0
    assert calls[0][calls[0].index("-m") + 1] == "gpt-legacy-v2"

    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "provider": "gemini",
    }))
    assert codex_obsidian.main(["Explain"]) == 2
    assert "Gemini is not verified for this chat yet." in capsys.readouterr().err


def test_first_message_without_a_conversation_leaves_the_chat_resumable(
    mini_repo, tmp_path, monkeypatch, capsys,
):
    """The host resumes a chat after its first message, so a refusal must not strand it."""
    root, state = _setup_vault(mini_repo, tmp_path, monkeypatch)
    state.mkdir(mode=0o700)
    no_model = lambda: pytest.fail("no model may start")  # noqa: E731
    for first in ("/use opus", "/use gemini", "/use", "yes", "Explain"):
        cid = str(uuid4())
        if first == "Explain":
            (state / "config.json").write_text("{")
        assert handle_chat(root, _request(root, first, chat_id=cid), no_model) == 0
        capsys.readouterr()
        (state / "config.json").unlink(missing_ok=True)
        saved = json.loads((state / "chats" / f"{_request(root, first, chat_id=cid).key}.json").read_bytes())
        assert saved["state"] == "reset" and saved["provider"] is None and saved["turns"] == 0
        assert handle_chat(root, _request(root, "/use claude", resume=True, chat_id=cid), no_model) == 0
        assert "Using claude for this chat." in capsys.readouterr().out

    # /status stays observational, and the host keeps that chat fresh.
    status = _request(root, "/status", chat_id=str(uuid4()))
    assert handle_chat(root, status, no_model) == 0
    assert not (state / "chats" / f"{status.key}.json").exists()

    # A pasted unknown id is still refused and is not recorded.
    unknown = _request(root, "/use claude", resume=True, chat_id=str(uuid4()))
    assert handle_chat(root, unknown, no_model) == 0
    assert "don't know this chat" in capsys.readouterr().out
    assert not (state / "chats" / f"{unknown.key}.json").exists()

    # An unreadable map is never replaced.
    damaged = _request(root, "yes", chat_id=str(uuid4()))
    (state / "chats" / f"{damaged.key}.json").write_text("{damaged")
    assert handle_chat(root, damaged, no_model) == 0
    assert (state / "chats" / f"{damaged.key}.json").read_text() == "{damaged"


def test_legacy_non_reset_conversation_resolves_to_codex_regardless_of_default(
    mini_repo, tmp_path, monkeypatch, capsys,
):
    """B1-F01: legacy non-reset chats without stored provider always resolve to Codex."""
    root, state = _setup_vault(mini_repo, tmp_path, monkeypatch)
    state.mkdir(mode=0o700)
    chats_dir = state / "chats"
    chats_dir.mkdir(mode=0o700)

    legacy_cid = str(uuid4())
    legacy_req = _request(root, "Continue legacy chat", resume=True, chat_id=legacy_cid)
    legacy_thread = "83fecf57-abe3-4662-aba2-78cf843114f1"
    # Phase A ChatMap JSON has no "provider" key (give tracked empty research
    # scope so R03's pre-tracking refusal does not fire before provider routing).
    legacy_map = {
        "schema": "learningos-chat-map/1",
        "vault_path": str(root),
        "chat_id": legacy_cid,
        "state": "ready",
        "created_at": "2026-12-13T10:00:00+00:00",
        "updated_at": "2026-12-13T10:00:00+00:00",
        "thread_id": legacy_thread,
        "turns": 2,
        "research_workspaces": [],
    }
    (chats_dir / f"{legacy_req.key}.json").write_text(json.dumps(legacy_map), encoding="utf-8")

    seen_providers: list[str] = []

    def fake_turn(_r, _cmd, _env, _prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        del recorder
        seen_providers.append(provider.name)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.touch()
        on_thread("alt-session-1" if provider.name == "alt" else legacy_thread)
        msg = "Switched after reset" if provider.name == "alt" else "Legacy Codex ok"
        return 0, json.dumps({"answer_markdown": msg, "proposal": None})

    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")

    # 1) Even when config v2 defaults to an unverified provider (gemini), legacy ready chat runs on Codex.
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "provider": "gemini",
    }))
    assert handle_chat(root, legacy_req, find_codex_binary=lambda: "/fake/codex") == 0
    assert "Legacy Codex ok" in capsys.readouterr().out
    assert seen_providers == ["codex"]

    # 2) Even when config v2 defaults to a verified alternative provider (alt), legacy ready chat stays Codex.
    # Reset provider=None in saved map to simulate pre-B1 state before this turn.
    (chats_dir / f"{legacy_req.key}.json").write_text(json.dumps(legacy_map), encoding="utf-8")
    alt = _make_fake_provider("alt", binary_path="/fake/alt")
    monkeypatch.setitem(obsidian_chat_provider._PROVIDERS, "alt", alt)
    monkeypatch.setattr(obsidian_chat_provider, "SUPPORTED_PROVIDERS", frozenset({"codex", "claude", "gemini", "alt"}))
    monkeypatch.setattr(obsidian_chat_provider, "VERIFIED_PROVIDERS", frozenset({"codex", "alt"}))
    monkeypatch.setattr(obsidian_chat, "SUPPORTED_PROVIDERS", obsidian_chat_provider.SUPPORTED_PROVIDERS)
    monkeypatch.setattr(obsidian_chat, "VERIFIED_PROVIDERS", obsidian_chat_provider.VERIFIED_PROVIDERS)
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "provider": "alt",
    }))
    assert handle_chat(root, legacy_req, find_codex_binary=lambda: "/fake/codex") == 0
    assert "Legacy Codex ok" in capsys.readouterr().out
    assert seen_providers == ["codex", "codex"]

    # 3) Legacy creating chat without stored provider refuses as interrupted (not unverified gemini).
    creating_cid = str(uuid4())
    creating_req = _request(root, "Resume creating", resume=True, chat_id=creating_cid)
    (chats_dir / f"{creating_req.key}.json").write_text(json.dumps({
        **legacy_map,
        "chat_id": creating_cid,
        "state": "creating",
        "thread_id": None,
        "turns": 1,
    }), encoding="utf-8")
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "provider": "gemini",
    }))
    assert handle_chat(root, creating_req, find_codex_binary=lambda: "/fake/codex") == 0
    assert "first message did not finish" in capsys.readouterr().out

    # 4) After /reset, the cleared chat picks up the configured default provider (alt).
    assert handle_chat(root, _request(root, "/reset", resume=True, chat_id=legacy_cid)) == 0
    capsys.readouterr()
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2",
        "provider": "alt",
    }))
    assert handle_chat(root, _request(root, "After reset", resume=True, chat_id=legacy_cid)) == 0
    assert "Switched after reset" in capsys.readouterr().out
    assert seen_providers == ["codex", "codex", "alt"]


def test_malformed_config_refuses_model_turns_but_not_controller_commands(
    mini_repo, tmp_path, monkeypatch, capsys,
):
    """#119: a config that cannot be read never routes a turn to the default
    provider. No model starts; /status explains why; /reset and log: still work;
    an absent file keeps the documented default."""
    root, state = _setup_vault(mini_repo, tmp_path, monkeypatch)
    launched: list[object] = []

    def must_not_run(*args, **kwargs):
        launched.append(args)
        raise AssertionError("a model turn started on a refused configuration")

    monkeypatch.setattr(obsidian_chat, "run_session_turn", must_not_run)
    state.mkdir(mode=0o700, exist_ok=True)
    (state / "config.json").write_text('{"schema": "learningos-chat-config/2", "provider": "claude",')
    chat_id = str(uuid4())
    assert handle_chat(root, _request(root, "Explain", chat_id=chat_id), lambda: "/fake/codex") == 0
    out = capsys.readouterr().out
    assert "chat configuration could not be read" in out and launched == []
    assert handle_chat(root, _request(root, "/status", chat_id=chat_id)) == 0
    assert "Chat configuration: refused" in capsys.readouterr().out
    assert handle_chat(root, _request(root, "/reset", chat_id=chat_id)) == 0
    assert "Reset." in capsys.readouterr().out
    assert handle_chat(root, _request(root, "log: config is broken", chat_id=str(uuid4()))) == 0
    assert "Logged to your inbox:" in capsys.readouterr().out
    (state / "config.json").unlink()
    assert load_chat_config(state, "absent").error is None
    assert load_chat_config(state, "absent").provider == "codex"


def _version_stub(tmp_path: Path, output: str, *, code: int = 0) -> Path:
    stub = tmp_path / f"codex-{abs(hash(output)) % 10**8}"
    stub.write_text(f"#!/bin/sh\nprintf '%s\\n' {json.dumps(output)}\nexit {code}\n")
    stub.chmod(0o700)
    return stub


def test_reported_codex_version_parses_exact_format():
    from learning_os.adapters.obsidian_chat_provider import _reported_codex_version

    assert _reported_codex_version("codex-cli 0.177.4\n") == "0.177.4"
    for invalid in ("codex 0.177.4", "codex-cli\t0.177.4", "codex-cli  0.177.4", "codex-cli 0.177", "codex-cli 0.177.beta", "codex-cli +0.177.4", "codex-cli 0.177.٤"):
        assert _reported_codex_version(invalid) is None


@pytest.mark.real_codex_version
def test_codex_turns_refuse_unverified_executables(tmp_path):
    """#113: the Codex chat admits only builds whose sandbox flags were verified,
    as the Claude chat does; anything that does not report a version is refused."""
    from learning_os.adapters.obsidian_chat_provider import (
        CODEX_VERIFIED_VERSIONS,
        ProviderConfigError,
        codex_env,
    )

    assert CODEX_VERIFIED_VERSIONS == frozenset({"0.177.4", "0.179.0"})
    for version in CODEX_VERIFIED_VERSIONS:
        env = codex_env(str(_version_stub(tmp_path, f"codex-cli {version}")))
        assert set(env) >= {"HOME", "PATH"}
    for output, code, refusal in (
        ("codex-cli 0.178.0", 0, "Codex 0.178.0 is not verified"),
        ("codex 0.177.4", 0, "did not report its version"),
        ("codex-cli\t0.177.4", 0, "did not report its version"),
        ("codex-cli 0.177", 0, "did not report its version"),
        ("codex-cli 0.177.4", 3, "did not report its version"),
    ):
        with pytest.raises(ProviderConfigError, match=refusal):
            codex_env(str(_version_stub(tmp_path, output, code=code)))
    with pytest.raises(ProviderConfigError, match="not readable"):
        codex_env(str(tmp_path / "missing-codex"))


@pytest.mark.real_codex_version
def test_unverified_codex_refuses_the_turn_but_not_controller_commands(
    mini_repo, tmp_path, monkeypatch, capsys,
):
    root, _state = _setup_vault(mini_repo, tmp_path, monkeypatch)
    newer = str(_version_stub(tmp_path, "codex-cli 9.9.9"))
    from learning_os.adapters import agent_admission

    def refuse_admission(*_args: object, **kwargs: object) -> agent_admission.AdmissionOutcome:
        checking = kwargs.get("on_checking")
        if callable(checking):
            checking()
        return agent_admission.AdmissionOutcome(False, "a protection test failed", True, None)

    monkeypatch.setattr(agent_admission, "admit", refuse_admission)
    monkeypatch.setattr(obsidian_chat, "run_session_turn", lambda *a, **k: pytest.fail("model started"))
    chat_id = str(uuid4())
    assert handle_chat(root, _request(root, "Explain", chat_id=chat_id), lambda: newer) == 0
    refusal = capsys.readouterr().out
    assert "Codex was updated to 9.9.9" in refusal
    assert "Codex 9.9.9 did not pass the protection check: a protection test failed" in refusal
    assert "Your message is still here." in refusal
    assert handle_chat(root, _request(root, "/status", chat_id=chat_id), lambda: newer) == 0
    assert "no model ran" in capsys.readouterr().out
    assert handle_chat(root, _request(root, "log: version gate", chat_id=chat_id), lambda: newer) == 0
    assert "Logged to your inbox:" in capsys.readouterr().out
