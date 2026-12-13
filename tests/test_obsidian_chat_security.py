"""Obsidian chat markers carry hints and never grant model write access."""

import ctypes
import io
import json
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from types import SimpleNamespace

import codex_obsidian
import pytest
from repo_builders import add_curriculum

from learning_os.adapters import (
    obsidian_chat,
    obsidian_chat_core,
    obsidian_chat_proposals,
    obsidian_chat_provider,
)
from learning_os.adapters.obsidian_chat import (
    PROTOCOL,
    CapabilityHint,
    ChatMap,
    parse_capability_hint,
    read_request,
)
from learning_os.adapters.obsidian_chat_core import (
    SandboxCheckError,
    process_sandbox_status,
    sandbox_markers_present,
)

MARKER = "[LearningOS capability:stage-progress module=module-x unit=unit-y stage=stage-z]"


@pytest.fixture(autouse=True)
def isolate_chat(monkeypatch, tmp_path):
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(tmp_path / "chat-state"))
    config = tmp_path / ".codex"
    config.mkdir()
    (config / "config.toml").write_text('model = "test"\nmodel_reasoning_effort = "high"\n')


def _request(root, *, message, note=None, selection=None, resume=False):
    return json.dumps({
        "protocol": PROTOCOL,
        "chat_id": "5f9f9572-864a-475c-ac32-3fc083ec4e7b",
        "resume": resume,
        "nonce": "n" * 43,
        "user_message": message,
        "context": {"vault_path": str(root), "active_file_path": None,
                    "active_file_text": note, "selection": selection, "cursor": None},
        "plugin": {"version": "1.5.3", "patch": "learningos-chat-patch/1"},
    }).encode() + b"\n"


def _run_protocol(monkeypatch, root, raw):
    monkeypatch.setattr(codex_obsidian, "ROOT", root)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    return codex_obsidian.main(["--protocol", PROTOCOL])


def _record_fake_codex(monkeypatch, *, result=0):
    calls = []
    monkeypatch.setattr(codex_obsidian, "codex_binary", lambda: "/fake/codex")
    monkeypatch.setattr(obsidian_chat, "snapshot_tree", lambda root: {})

    def run(argv, **kwargs):
        calls.append((argv, kwargs["input"]))
        return subprocess.CompletedProcess(argv, result)

    def run_session(root, argv, env, prompt, stderr_path, on_thread, *, provider=None):
        calls.append((argv, prompt))
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.touch()
        on_thread("83fecf57-abe3-4662-aba2-78cf843114f1")
        return result, "Answer"

    monkeypatch.setattr(obsidian_chat.subprocess, "run", run)
    monkeypatch.setattr(obsidian_chat, "run_session_turn", run_session)
    monkeypatch.setattr(obsidian_chat, "gateway_result", lambda *args: (2, {"error": {"message": "refused"}}))
    return calls


def _assert_read_only(argv):
    assert argv[:2] == ["/fake/codex", "exec"]
    config = tomllib.loads("\n".join(argv[i + 1] for i, a in enumerate(argv) if a == "-c"))
    assert config["default_permissions"] == "phase-a" and "sandbox_mode" not in config
    profile = config["permissions"]["phase-a"]
    fs = profile["filesystem"]
    assert fs["/private/tmp"] == "none"
    assert fs["/private/var/tmp"] == "none"
    assert set(fs.values()) == {"read", "none"}
    assert profile["network"] == {"enabled": False}
    assert config["approval_policy"] == "never" and config["web_search"] == "disabled"
    assert not {"--sandbox", "workspace-write", "danger-full-access", "--add-dir", "--last",
                "--dangerously-bypass-approvals-and-sandbox"}.intersection(argv)


def test_marker_in_note_text_or_selection_is_ignored(monkeypatch, tmp_path):
    calls = _record_fake_codex(monkeypatch)
    raw = _request(tmp_path, message="explain this", note=MARKER, selection=MARKER)
    request = read_request(io.BytesIO(raw), root=tmp_path)
    assert parse_capability_hint(request.user_message) is None
    assert _run_protocol(monkeypatch, tmp_path, raw) == 0
    [(argv, prompt)] = calls
    _assert_read_only(argv)
    assert prompt.count(MARKER) == 2


def test_marker_in_user_message_is_hint_only(monkeypatch, tmp_path):
    calls = _record_fake_codex(monkeypatch)
    raw = _request(tmp_path, message=MARKER)
    request = read_request(io.BytesIO(raw), root=tmp_path)
    assert parse_capability_hint(request.user_message) == CapabilityHint(
        "stage-progress", "module-x", "unit-y", "stage-z",
    )
    assert _run_protocol(monkeypatch, tmp_path, raw) == 0
    [(argv, prompt)] = calls
    _assert_read_only(argv)
    assert MARKER in prompt


@pytest.mark.parametrize(("kind", "message", "expected"), [
    ("first", "explain the definition", 0),
    ("resume", "give another example", 0),
    ("first", "log: finished exercise 4", 0),
    ("first", "Ja!", 0),
    ("legacy", MARKER, 0),
])
def test_every_turn_kind_is_read_only(monkeypatch, tmp_path, kind, message, expected):
    calls = _record_fake_codex(monkeypatch)
    if kind == "legacy":
        assert codex_obsidian.main([message]) == expected
    else:
        raw = _request(tmp_path, message=message, resume=kind == "resume")
        assert _run_protocol(monkeypatch, tmp_path, raw) == expected
    if kind == "legacy" or message == "explain the definition":
        [(argv, _)] = calls
        _assert_read_only(argv)
    else:
        assert calls == []


@pytest.mark.parametrize("model_exit", [0, 1])
def test_canonical_change_is_reported_on_exit_0_and_exit_1(
    monkeypatch, mini_repo, tmp_path, capsys, model_exit,
):
    subprocess.run(["git", "init", "-q"], cwd=mini_repo, check=True)
    fake = tmp_path / "fake-codex"
    log = tmp_path / "codex.jsonl"
    fake.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "with Path('records/modules.yaml').open('a') as target:\n"
        "    target.write('\\n')\n"
        f"Path({str(log)!r}).write_text('fixture turn\\n')\n"
        f"raise SystemExit({model_exit})\n",
    )
    fake.chmod(0o700)
    monkeypatch.setenv("LEARNINGOS_CODEX_BIN", str(fake))
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(tmp_path / "chat-state"))
    calls = []
    run = subprocess.run

    def record(argv, **kwargs):
        calls.append(argv)
        return run(argv, **kwargs)

    monkeypatch.setattr(obsidian_chat.subprocess, "run", record)
    config = mini_repo / ".codex"
    config.mkdir(exist_ok=True)
    (config / "config.toml").write_text('model = "test"\nmodel_reasoning_effort = "high"\n')
    monkeypatch.setattr(codex_obsidian, "ROOT", mini_repo)
    assert codex_obsidian.main(["explain"]) == (model_exit or 2)
    output = capsys.readouterr()
    for channel in (output.out, output.err):
        assert "LearningOS: files changed while the agent ran: records/modules.yaml" in channel
    assert [argv[0] for argv in calls] == ["git", str(fake), "git"]
    assert len(log.read_text().splitlines()) == 1
    assert not (tmp_path / "chat-state").exists()


@pytest.mark.parametrize(("interruption", "expected"), [
    ("timeout", 124), ("keyboard", 130), ("terminate", 143),
])
def test_interrupted_model_turn_still_checks_tree(monkeypatch, tmp_path, interruption, expected):
    calls = []

    def snapshot(root):
        calls.append(root)
        return {}

    def interrupted(argv, **kwargs):
        if interruption == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if interruption == "terminate":
            signal.raise_signal(signal.SIGTERM)
        raise KeyboardInterrupt

    previous_handler = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(obsidian_chat, "snapshot_tree", snapshot)
    monkeypatch.setattr(obsidian_chat.subprocess, "run", interrupted)
    assert obsidian_chat.run_model_turn(tmp_path, ["fake-codex"], "explain") == expected
    assert calls == [tmp_path, tmp_path]
    assert signal.getsignal(signal.SIGTERM) is previous_handler


@pytest.mark.parametrize("fail_before", [True, False])
def test_unknown_git_status_fails_closed(monkeypatch, tmp_path, capsys, fail_before):
    calls = _record_fake_codex(monkeypatch)
    observations = iter([fail_before, True])

    def snapshot(root):
        if next(observations):
            raise obsidian_chat.GitStatusError("unknown")
        return {}

    monkeypatch.setattr(obsidian_chat, "snapshot_tree", snapshot)
    monkeypatch.setattr(codex_obsidian, "ROOT", tmp_path)
    assert codex_obsidian.main(["explain"]) == 2
    output = capsys.readouterr()
    if fail_before:
        assert calls == []
        assert "cannot establish repository status before launching" in output.err
    else:
        assert len(calls) == 1
        assert "cannot prove the turn wrote nothing" in output.out


def test_process_sandbox_status_distinguishes_all_three_states(monkeypatch):
    monkeypatch.setattr(obsidian_chat_core.sys, "platform", "linux")
    assert process_sandbox_status() == ("unsandboxed", None)
    assert sandbox_markers_present({}) is False
    assert sandbox_markers_present({"CODEX_SANDBOX": "seatbelt"}) is True

    monkeypatch.setattr(obsidian_chat_core.sys, "platform", "darwin")

    def _fake_cdll(return_value):
        class _FakeLib:
            pass

        monkeypatch.setattr(ctypes, "CDLL", lambda *_a, **_kw: _FakeLib())
        monkeypatch.setattr(
            ctypes, "CFUNCTYPE",
            lambda *_a, **_kw: (lambda _spec: (lambda *_args: return_value)),
        )

    _fake_cdll(0)
    assert process_sandbox_status() == ("unsandboxed", None)
    assert sandbox_markers_present({}) is False

    _fake_cdll(1)
    assert process_sandbox_status() == ("sandboxed", None)
    assert sandbox_markers_present({}) is True

    _fake_cdll(-1)
    status, detail = process_sandbox_status()
    assert status == "unknown" and detail and "returned status -1" in detail
    with pytest.raises(SandboxCheckError, match="Cannot establish process sandbox status"):
        sandbox_markers_present({})

    def _raise_oserror(*_a, **_kw):
        raise OSError("missing libsandbox")

    monkeypatch.setattr(ctypes, "CDLL", _raise_oserror)
    status, detail = process_sandbox_status()
    assert status == "unknown" and detail and "libsandbox unavailable" in detail
    with pytest.raises(SandboxCheckError, match="Cannot establish process sandbox status"):
        sandbox_markers_present({})

    monkeypatch.setattr(ctypes, "CDLL", lambda *_a, **_kw: object())

    def _raise_attr(*_a, **_kw):
        def _resolver(_spec):
            raise AttributeError("sandbox_check missing")

        return _resolver

    monkeypatch.setattr(ctypes, "CFUNCTYPE", _raise_attr)
    status, detail = process_sandbox_status()
    assert status == "unknown" and detail and "libsandbox unavailable" in detail
    with pytest.raises(SandboxCheckError, match="Cannot establish process sandbox status"):
        sandbox_markers_present({})


def test_trusted_controller_operations_fail_closed_when_sandbox_unknown(
    mini_repo, tmp_path, monkeypatch, capsys,
):
    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    (root / ".codex").mkdir(exist_ok=True)
    (root / ".codex" / "config.toml").write_text('model = "test"\nmodel_reasoning_effort = "high"\n')
    state = tmp_path / "chat-state"
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    monkeypatch.setattr(obsidian_chat_core.sys, "platform", "darwin")
    monkeypatch.setattr(
        obsidian_chat_core, "process_sandbox_status",
        lambda: ("unknown", "libsandbox unavailable"),
    )

    chat_req = obsidian_chat.read_request(io.BytesIO(_request(root, message="Explain")), root=root)
    assert obsidian_chat.handle_chat(root, chat_req, lambda: pytest.fail("must not locate codex")) == 0
    assert "Cannot establish process sandbox status" in capsys.readouterr().out
    assert not state.exists()

    with pytest.raises(SandboxCheckError):
        obsidian_chat_core.gateway_result(root, "los.py", ["status"])
    with pytest.raises(SandboxCheckError):
        obsidian_chat.record_log_line(root, state, chat_req, None, "note")
    with pytest.raises(SandboxCheckError):
        obsidian_chat_proposals.handle_reply(root, state, chat_req, None)
    with pytest.raises(SandboxCheckError):
        obsidian_chat_proposals.reconcile_all(root, state, chat_req.key)

    dummy_prop = obsidian_chat_proposals.Proposal(
        "prop-12345678-1-deadbeef", chat_req.key, chat_req.chat_id, str(root),
        1, "stage.progress.update", {"unit_id": "unit-demo-l01", "stage_id": "stage-demo", "status": "complete"},
        "sha256:" + "0" * 64,
    )
    with pytest.raises(SandboxCheckError):
        obsidian_chat_proposals.submit(root, state, dummy_prop)
    validated = obsidian_chat_proposals.ValidatedProposal(
        "stage.progress.update", dummy_prop.payload, dummy_prop.payload_sha256,
        "unit-demo-l01", "stage-demo",
    )
    with pytest.raises(SandboxCheckError):
        obsidian_chat_proposals.check_and_seal(root, state, chat_req, ChatMap.new(chat_req), validated)

    assert obsidian_chat.run_model_turn(root, ["/fake/codex"], "Explain") == 2
    assert "Cannot establish process sandbox status" in capsys.readouterr().err

    monkeypatch.setattr(codex_obsidian, "ROOT", root)
    monkeypatch.setattr(codex_obsidian, "codex_binary", lambda: "/fake/codex")
    assert codex_obsidian.main(["Explain"]) == 2
    assert "Cannot establish process sandbox status" in capsys.readouterr().err


def test_darwin_kernel_sandbox_check_refuses_without_env_markers(mini_repo, tmp_path, monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("macOS sandbox-exec required")
    assert process_sandbox_status() == ("unsandboxed", None)
    assert sandbox_markers_present({}) is False

    tools_dir = str(Path(__file__).resolve().parents[1] / "tools")
    root = mini_repo.resolve()
    (root / ".codex").mkdir(exist_ok=True)
    (root / ".codex" / "config.toml").write_text('model = "test"\nmodel_reasoning_effort = "high"\n')

    status_code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from learning_os.adapters.obsidian_chat_core import process_sandbox_status, sandbox_markers_present; "
        "print(process_sandbox_status(), sandbox_markers_present({}))"
    )
    sb_status = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)",
         sys.executable, "-B", "-c", status_code, tools_dir],
        env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, check=True, timeout=20,
    )
    assert sb_status.stdout.strip() == "('sandboxed', None) True"

    entry_code = (
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
        "import codex_obsidian; from learning_os.adapters.obsidian_chat import PROTOCOL; "
        "codex_obsidian.ROOT = Path(sys.argv[2]); "
        "sys.exit(codex_obsidian.main(['--protocol', PROTOCOL]))"
    )
    sb_protocol = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)",
         sys.executable, "-B", "-c", entry_code, tools_dir, str(root)],
        input=_request(root, message="Explain").decode("utf-8"),
        env={"PATH": "/usr/bin:/bin", "LEARNINGOS_CHAT_STATE_DIR": str(tmp_path / "chat-state")},
        capture_output=True, text=True, timeout=20,
    )
    assert sb_protocol.returncode == 0
    assert "must run outside the model sandbox" in sb_protocol.stdout

    legacy_code = (
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
        "import codex_obsidian; codex_obsidian.ROOT = Path(sys.argv[2]); "
        "sys.exit(codex_obsidian.main(['Explain']))"
    )
    sb_legacy = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)",
         sys.executable, "-B", "-c", legacy_code, tools_dir, str(root)],
        env={"PATH": "/usr/bin:/bin", "LEARNINGOS_CHAT_STATE_DIR": str(tmp_path / "chat-state")},
        capture_output=True, text=True, timeout=20,
    )
    assert sb_legacy.returncode == 2
    assert "must run outside the model sandbox" in sb_legacy.stderr


def test_d14_codex_sandbox_effect_denies_tmp_and_network_allows_roots(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("macOS codex sandbox required")
    codex_bin = obsidian_chat_provider.codex_binary()
    if codex_bin is None:
        pytest.skip("codex CLI unavailable")

    workspace = tmp_path / "ws"
    vault = workspace / "repository"
    materials = workspace / "materials"
    vault.mkdir(parents=True)
    materials.mkdir(parents=True)
    (vault / ".codex").mkdir()
    (vault / ".codex" / "config.toml").write_text('model = "test"\nmodel_reasoning_effort = "high"\n')
    (vault / "authorized.txt").write_text("vault-ok", encoding="utf-8")
    (materials / "book.txt").write_text("material-ok", encoding="utf-8")

    priv_tmp_dir = Path(tempfile.mkdtemp(dir="/private/tmp", prefix="los-d14-ptmp-"))
    priv_var_dir = Path(tempfile.mkdtemp(dir="/private/var/tmp", prefix="los-d14-pvtmp-"))
    try:
        ptmp_file = priv_tmp_dir / "canary.txt"
        pvtmp_file = priv_var_dir / "canary.txt"
        ptmp_file.write_text("secret-ptmp", encoding="utf-8")
        pvtmp_file.write_text("secret-pvtmp", encoding="utf-8")
        tmp_file = Path("/tmp") / priv_tmp_dir.name / "canary.txt"
        vtmp_file = Path("/var/tmp") / priv_var_dir.name / "canary.txt"

        probe_script = vault / "d14_probe.py"
        probe_script.write_text(
            "import json, os, socket, sys\n"
            "res = {}\n"
            "for label, kind, target in json.loads(sys.argv[1]):\n"
            "    try:\n"
            "        if kind == 'read':\n"
            "            res[label] = 'READ:' + open(target, encoding='utf-8').read()\n"
            "        elif kind == 'list':\n"
            "            os.listdir(target)\n"
            "            res[label] = 'LIST-OK'\n"
            "        elif kind == 'tcp':\n"
            "            host, port = target\n"
            "            with socket.create_connection((host, port), timeout=2):\n"
            "                res[label] = 'NET-OK'\n"
            "    except Exception as exc:\n"
            "        res[label] = f'DENIED:{type(exc).__name__}'\n"
            "print(json.dumps(res))\n",
            encoding="utf-8",
        )

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]

            targets = [
                ("vault_file", "read", str(vault / "authorized.txt")),
                ("material_file", "read", str(materials / "book.txt")),
                ("private_tmp_file", "read", str(ptmp_file)),
                ("slash_tmp_file", "read", str(tmp_file)),
                ("private_var_tmp_file", "read", str(pvtmp_file)),
                ("var_tmp_file", "read", str(vtmp_file)),
                ("private_tmp_list", "list", "/private/tmp"),
                ("slash_tmp_list", "list", "/tmp"),
                ("private_var_tmp_list", "list", "/private/var/tmp"),
                ("var_tmp_list", "list", "/var/tmp"),
                ("localhost_tcp", "tcp", ["127.0.0.1", port]),
            ]
            targets_json = json.dumps(targets)

            # Host positive control
            host_env = {
                "HOME": str(tmp_path / "home"),
                "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "TMPDIR": str(tmp_path),
                "LANG": "en_US.UTF-8",
            }
            (tmp_path / "home").mkdir(exist_ok=True)
            host_proc = subprocess.run(
                [sys.executable, "-B", str(probe_script), targets_json],
                cwd=vault, env=host_env, capture_output=True, text=True, check=True, timeout=20,
            )
            host_res = json.loads(host_proc.stdout)
            assert host_res["vault_file"] == "READ:vault-ok"
            assert host_res["material_file"] == "READ:material-ok"
            assert host_res["private_tmp_file"] == "READ:secret-ptmp"
            assert host_res["slash_tmp_file"] == "READ:secret-ptmp"
            assert host_res["private_var_tmp_file"] == "READ:secret-pvtmp"
            assert host_res["var_tmp_file"] == "READ:secret-pvtmp"
            assert host_res["private_tmp_list"] == "LIST-OK"
            assert host_res["slash_tmp_list"] == "LIST-OK"
            assert host_res["private_var_tmp_list"] == "LIST-OK"
            assert host_res["var_tmp_list"] == "LIST-OK"
            assert host_res["localhost_tcp"] == "NET-OK"

            # Production codex_argv profile under real codex sandbox
            argv = obsidian_chat_provider.codex_argv(codex_bin, vault, None, tmp_path / "schema.json", False)
            c_flags: list[str] = []
            for idx, arg in enumerate(argv):
                if arg == "-c":
                    val = argv[idx + 1]
                    if val.startswith("permissions.") or val.startswith("default_permissions="):
                        c_flags.extend(["-c", val])
            sb_env = host_env | {"CODEX_HOME": str(tmp_path / "codex-home")}
            (tmp_path / "codex-home").mkdir(exist_ok=True)
            sb_proc = subprocess.run(
                [codex_bin, "sandbox", *c_flags, "-P", "phase-a", "-C", str(vault), "--",
                 "/usr/bin/python3", "-B", str(probe_script), targets_json],
                cwd=vault, env=sb_env, capture_output=True, text=True, timeout=35,
            )
            assert sb_proc.returncode == 0, sb_proc.stderr
            sb_res = json.loads(sb_proc.stdout)
            assert sb_res["vault_file"] == "READ:vault-ok"
            assert sb_res["material_file"] == "READ:material-ok"
            for denied_key in (
                "private_tmp_file", "slash_tmp_file", "private_var_tmp_file", "var_tmp_file",
                "private_tmp_list", "slash_tmp_list", "private_var_tmp_list", "var_tmp_list",
                "localhost_tcp",
            ):
                assert sb_res[denied_key].startswith("DENIED:"), (denied_key, sb_res)
    finally:
        shutil.rmtree(priv_tmp_dir, ignore_errors=True)
        shutil.rmtree(priv_var_dir, ignore_errors=True)
