"""Obsidian chat markers carry hints and never grant model write access."""

import ctypes
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import codex_obsidian
import pytest
from conftest import route_legacy_turn_through_run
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
        if argv[0] == "git":  # the controller's own look at uncommitted kept receipts
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        calls.append((argv, kwargs["input"]))
        return subprocess.CompletedProcess(argv, result)

    def run_session(root, argv, env, prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        del root, env, provider, recorder
        calls.append((argv, prompt))
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.touch()
        on_thread("83fecf57-abe3-4662-aba2-78cf843114f1")
        return result, "Answer"

    monkeypatch.setattr(obsidian_chat.subprocess, "run", run)
    route_legacy_turn_through_run(monkeypatch)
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
    assert {path for path, mode in fs.items() if mode == "write"} == {
        path for path in fs if path.endswith(("/generated", "/.git/learningos/operator.lock"))}
    assert set(fs.values()) == {"read", "write", "none"}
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
    route_legacy_turn_through_run(monkeypatch)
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

    children = []

    def interrupted(proc, _stdin, **kwargs):
        children.append(proc)
        if interruption == "timeout":
            raise subprocess.TimeoutExpired(proc.args, kwargs["timeout_s"])
        if interruption == "terminate":
            signal.raise_signal(signal.SIGTERM)
        raise KeyboardInterrupt

    previous_handler = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(obsidian_chat, "snapshot_tree", snapshot)
    monkeypatch.setattr(obsidian_chat, "communicate_bounded", interrupted)
    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    assert obsidian_chat.run_model_turn(tmp_path, sleeper, "explain", dict(os.environ)) == expected
    assert calls == [tmp_path, tmp_path]
    assert signal.getsignal(signal.SIGTERM) is previous_handler
    # #124: the interrupted child's process group ended with the turn.
    assert len(children) == 1 and children[0].returncode is not None


def test_legacy_model_turn_ends_descendants_and_bounds_output(monkeypatch, tmp_path, capsys):
    """#124: the one-shot path supervises its child like protocol turns. A
    descendant left behind by a leader that exits normally ends with the turn;
    an oversized stdout stops the turn; stderr is shown redacted and bounded."""
    monkeypatch.setattr(obsidian_chat, "snapshot_tree", lambda _root: {})
    pid_file = tmp_path / "descendant.pid"
    leaves_one = [sys.executable, "-c", (
        "import subprocess, sys\n"
        "child = subprocess.Popen(['sleep', '60'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "sys.stderr.write('auth failed for sk-ant-oat01-' + 'Z' * 40 + '\\n')\n"
        "print('the answer')\n"
    )]
    assert obsidian_chat.run_model_turn(tmp_path, leaves_one, "explain", dict(os.environ)) == 0
    captured = capsys.readouterr()
    assert captured.out == "the answer\n"
    assert "sk-ant-oat01" not in captured.err and "[redacted]" in captured.err
    descendant = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(descendant, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(descendant, signal.SIGKILL)
        pytest.fail("a descendant outlived the legacy model turn")

    monkeypatch.setattr(obsidian_chat, "_LEGACY_MAX_STDOUT", 64 * 1024)
    flood = [sys.executable, "-c", "import sys, time; sys.stdout.write('x' * 10**6); sys.stdout.flush(); time.sleep(30)"]
    started = time.monotonic()
    assert obsidian_chat.run_model_turn(tmp_path, flood, "explain", dict(os.environ)) == 2
    assert time.monotonic() - started < 15
    assert "stdout exceeded 65536 bytes" in capsys.readouterr().err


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
    (vault / "generated").mkdir()
    (vault / "knowledge").mkdir()
    (vault / ".git/learningos/sealed-requests").mkdir(parents=True)
    (vault / ".git/learningos/operator.lock").write_text("{}", encoding="utf-8")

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
            "        elif kind == 'write':\n"
            "            open(target, 'a', encoding='utf-8').write('x')\n"
            "            res[label] = 'WRITE-OK'\n"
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
                ("write_generated", "write", str(vault / "generated" / "index.json")),
                ("write_lock", "write", str(vault / ".git/learningos/operator.lock")),
                ("write_sealed", "write", str(vault / ".git/learningos/sealed-requests/a.json")),
                ("write_note", "write", str(vault / "knowledge" / "note.md")),
                ("write_top", "write", str(vault / "new.txt")),
                ("write_material", "write", str(materials / "new.txt")),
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

            assert host_res["write_note"] == host_res["write_sealed"] == "WRITE-OK"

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
            assert sb_res["write_generated"] == sb_res["write_lock"] == "WRITE-OK"
            for denied_key in (
                "write_sealed", "write_note", "write_top", "write_material",
                "private_tmp_file", "slash_tmp_file", "private_var_tmp_file", "var_tmp_file",
                "private_tmp_list", "slash_tmp_list", "private_var_tmp_list", "var_tmp_list",
                "localhost_tcp",
            ):
                assert sb_res[denied_key].startswith("DENIED:"), (denied_key, sb_res)
    finally:
        shutil.rmtree(priv_tmp_dir, ignore_errors=True)
        shutil.rmtree(priv_var_dir, ignore_errors=True)


def test_study_fence_allows_exactly_the_study_subtree(tmp_path, monkeypatch):
    """Step 4.5: reading-memory/study is readable; cards and every other private file stay closed."""
    from learning_os.store.study_fence import (
        StudyFenceRefused,
        check_study_path,
        is_study_read_exception,
        read_study_file,
        study_read_exception,
    )

    core = tmp_path / "LearningOS" / "repository"
    core.mkdir(parents=True)
    memory = core.parent / "reading-memory"
    study_file = memory / "study" / "exercises" / "exercise-one.json"
    study_file.parent.mkdir(parents=True)
    study_file.write_text("PRIVATE-EXERCISE", encoding="utf-8")
    card_file = memory / "cards" / "card-one.json"
    card_file.parent.mkdir(parents=True)
    card_file.write_text("SECRET-CARD", encoding="utf-8")
    log_file = memory / "log.jsonl"
    log_file.write_text("SECRET-LOG\n", encoding="utf-8")
    link_file = memory / "study" / "exercises" / "link.json"
    link_file.symlink_to(card_file)

    anchored, data = read_study_file(
        str(study_file), core_root=core, scratch_dir=None, cwd=core,
        label="private exercise",
    )
    assert data == b"PRIVATE-EXERCISE"
    assert anchored == Path(os.path.realpath(study_file))
    assert check_study_path(
        str(study_file), core_root=core, scratch_dir=None, cwd=core,
        label="private exercise",
    ) == anchored
    assert is_study_read_exception(study_file, core) is True
    assert study_read_exception(core) == memory.resolve() / "study"
    assert is_study_read_exception(card_file, core) is False
    assert is_study_read_exception(memory, core) is False
    assert is_study_read_exception(memory / "study-other" / "x.json", core) is False

    for bad in (
        card_file,
        log_file,
        memory,
        memory / "study" / ".." / "cards" / "card-one.json",
        link_file,
    ):
        with pytest.raises(StudyFenceRefused):
            read_study_file(
                str(bad), core_root=core, scratch_dir=None, cwd=core,
                label="private file",
            )

    import study_launch
    profile = study_launch.build_seatbelt_profile(core, home_dir=tmp_path / "home")
    deny_memory = f'(deny file-read* (subpath "{Path(os.path.realpath(memory))}"))'
    allow_study = (
        f'(allow file-read* (subpath "{Path(os.path.realpath(study_read_exception(core)))}"))'
    )
    assert deny_memory in profile and allow_study in profile
    assert profile.index(deny_memory) < profile.index(allow_study)


def test_all_three_chat_sandboxes_grant_study_and_deny_the_rest_of_reading_memory(tmp_path):
    """Each company's read policy includes reading-memory/study and nothing wider."""
    from learning_os.adapters import obsidian_chat_provider
    from learning_os.adapters.obsidian_chat_provider_claude import claude_settings
    from learning_os.adapters.obsidian_chat_provider_gemini import endpoint_profile

    root = tmp_path / "ws" / "repository"
    root.mkdir(parents=True)
    (root / ".codex").mkdir()
    (root / ".codex" / "config.toml").write_text(
        'model = "fixture-codex"\nmodel_reasoning_effort = "high"\n', encoding="utf-8",
    )
    (root.parent / "materials").mkdir()
    memory = root.parent / "reading-memory"
    study_root = memory / "study"
    study_root.mkdir(parents=True)
    (memory / "cards").mkdir()
    leaf = tmp_path / "research-view" / "leaf"
    leaf.mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    study_path = str(study_root.resolve())
    cards_path = str((memory / "cards").resolve())
    memory_path = str(memory.resolve())

    # Codex: the generated phase-a filesystem policy grants study and never cards/memory root.
    argv = obsidian_chat_provider.codex_argv(
        "/fake/codex", root, None, tmp_path / "schema.json", False,
        config=obsidian_chat_provider.ProviderConfig("fixture-codex", "high"),
        extra_read_roots=(leaf, study_root),
    )
    config = tomllib.loads("\n".join(
        argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"
    ))
    filesystem = config["permissions"]["phase-a"]["filesystem"]
    assert filesystem[study_path] == "read"
    assert cards_path not in filesystem and memory_path not in filesystem

    # Claude: allowRead includes study, not cards or the reading-memory root.
    settings = claude_settings(root, (leaf, study_root), scratch)
    allow_read = settings["sandbox"]["filesystem"]["allowRead"]
    assert study_path in allow_read
    assert cards_path not in allow_read and memory_path not in allow_read

    # Gemini: the Seatbelt read policy includes study, not cards or the reading-memory root.
    profile = endpoint_profile(root, (leaf, study_root), scratch)
    read_rule = next(
        line for line in profile.splitlines() if line.startswith("(allow file-read*")
    )
    assert f'(subpath {json.dumps(study_path)})' in read_rule
    assert f'(subpath {json.dumps(cards_path)})' not in read_rule
    assert f'(subpath {json.dumps(memory_path)})' not in read_rule
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        (study_root / "visible.txt").write_text("PRIVATE-STUDY", encoding="utf-8")
        (memory / "cards" / "hidden.txt").write_text("SECRET-CARD", encoding="utf-8")
        profile_path = tmp_path / "gemini-read.sb"
        profile_path.write_text(profile, encoding="utf-8")
        visible = subprocess.run(
            ["/usr/bin/sandbox-exec", "-f", str(profile_path), "/bin/cat",
             str((study_root / "visible.txt").resolve())],
            capture_output=True, text=True, timeout=10,
        )
        hidden = subprocess.run(
            ["/usr/bin/sandbox-exec", "-f", str(profile_path), "/bin/cat",
             str((memory / "cards" / "hidden.txt").resolve())],
            capture_output=True, text=True, timeout=10,
        )
        assert visible.returncode == 0 and visible.stdout == "PRIVATE-STUDY"
        assert hidden.returncode != 0 and "SECRET-CARD" not in hidden.stdout


def test_handle_chat_passes_study_root_to_the_provider_after_the_research_view(
    mini_repo, tmp_path, monkeypatch,
):
    """The controller gives every provider [research view, reading-memory/study] and no wider root."""
    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    for command in (
        ["git", "init", "-q", str(root)],
        ["git", "-C", str(root), "config", "user.email", "test@example.invalid"],
        ["git", "-C", str(root), "config", "user.name", "Test"],
        ["git", "-C", str(root), "add", "."],
        ["git", "-C", str(root), "commit", "-q", "-m", "baseline"],
    ):
        subprocess.run(command, check=True)
    state = tmp_path / "chat-state"
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    study_root = (root.parent / "reading-memory" / "study").resolve()
    study_root.mkdir(parents=True, exist_ok=True)
    cards_root = (root.parent / "reading-memory" / "cards").resolve()
    cards_root.mkdir(parents=True, exist_ok=True)
    captured: dict[str, tuple[object, ...]] = {}

    class _CaptureProvider:
        name = "capture"
        gateway_channel = "codex"
        request_id_prefix = "capture-"

        @property
        def usage_scope(self) -> str:
            return "conversation"

        def discover_binary(self) -> str:
            return "/fake/capture"

        def build_env(self, _binary: str) -> dict[str, str]:
            return {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}

        def prepare_turn(self, *, root, scope, read_roots=(), has_research=False):
            del root, scope, has_research
            captured["read_roots"] = tuple(read_roots)
            return None, {}

        def finish_turn(self, scratch) -> None:
            del scratch

        def build_argv(self, binary, _root, session_id, _schema_path, web=False, *,
                       config=None, extra_read_roots=(), turn_scratch=None, study_prompt=False):
            del config, turn_scratch, study_prompt, web
            captured["extra_read_roots"] = tuple(extra_read_roots)
            return [binary, "--thread", session_id or "new"]

        def is_valid_session_id(self, value: object) -> bool:
            return isinstance(value, str) and value.startswith("capture-sess-")

        def normalize_answer(self, raw: str) -> tuple[str, object]:
            data = json.loads(raw)
            return str(data["answer_markdown"]), data.get("proposal")

    def fake_turn(_root, _cmd, _env, _prompt, stderr_path, on_thread, *, provider=None, recorder=None):
        del provider, recorder
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("", encoding="utf-8")
        on_thread("capture-sess-1")
        return 0, json.dumps({
            "answer_markdown": "Answer.", "proposal": None, "around": None,
        })

    from uuid import uuid4
    monkeypatch.setattr(obsidian_chat, "run_session_turn", fake_turn)
    request = obsidian_chat.ChatRequest(
        str(uuid4()), False, "m" * 43, "Explain Expected value.",
        obsidian_chat.ChatContext(root, None, None, None, None),
    )
    assert obsidian_chat.handle_chat(
        root, request, lambda: "/fake/capture", provider=_CaptureProvider(),
    ) == 0
    for key in ("read_roots", "extra_read_roots"):
        roots = [Path(p).resolve() for p in captured[key]]  # type: ignore[arg-type]
        assert "research-view" in roots[0].parts
        assert roots.index(study_root) > 0
        assert cards_root not in roots
        assert (root.parent / "reading-memory").resolve() not in roots


def test_provider_error_detail_is_a_redacted_bounded_tail(tmp_path):
    """#116: a failed turn's stderr is read from its end only, and credentials
    in it (the turn's own token values and common token shapes) are masked."""
    token = "sk-ant-oat01-" + "Q" * 60
    log = tmp_path / "1-x.stderr.txt"
    with log.open("wb") as stream:
        stream.write(b"noise\n" * 2_000_000)  # ~12 MB the controller must not read whole
        stream.write(f"401 for token {token}\nAuthorization: Bearer abcdefghijklmnopqrstuv\n".encode())
        stream.write(b'{"api_key": "plain-secret-value"}\n')
    env = {"CLAUDE_CODE_OAUTH_TOKEN": token}
    detail = obsidian_chat.provider_error_detail(log, env)
    assert len(detail) <= 2000 and detail.endswith("}\n")
    assert token not in detail and "[CLAUDE_CODE_OAUTH_TOKEN redacted]" in detail
    assert "abcdefghijklmnopqrstuv" not in detail and "plain-secret-value" not in detail
    assert obsidian_chat.provider_error_detail(tmp_path / "missing", env) == ""


def test_turn_logs_are_truncated_and_pruned(tmp_path):
    """#116: each turn keeps at most the tail of its stderr, and turns/ keeps a
    bounded number of recent logs per chat."""
    from learning_os.adapters.process_group import truncate_to_tail

    log = tmp_path / "big.stderr.txt"
    log.write_bytes(b"a" * 1000 + b"END")
    truncate_to_tail(log, 10)
    assert log.read_bytes() == b"aaaaaaaEND"
    state = tmp_path / "state"
    chat = state / "turns" / "chat-key"
    chat.mkdir(parents=True)
    now = time.time()
    for index in range(30):
        path = chat / f"{index}-x.stderr.txt"
        path.write_text("x")
        os.utime(path, (now - index, now - index))
    stale = chat / "old.stderr.txt"
    stale.write_text("x")
    os.utime(stale, (now - 30 * 86400, now - 30 * 86400))
    unrelated = chat / "notes.txt"
    unrelated.write_text("kept")
    obsidian_chat.prune_turn_logs(state)
    kept = sorted(p.name for p in chat.iterdir())
    assert "notes.txt" in kept and "old.stderr.txt" not in kept
    assert sorted(kept) == sorted(["notes.txt", *(f"{i}-x.stderr.txt" for i in range(20))])


def test_active_turn_stderr_is_bounded_while_the_provider_runs(tmp_path, monkeypatch):
    """R02: the provider's stderr is drained into a bounded in-memory tail while the
    turn runs; only that tail -- never the live stream -- reaches the log file."""
    turns = tmp_path / "turns"
    turns.mkdir(mode=0o700)
    monkeypatch.setattr(obsidian_chat, "_TURN_TIMEOUT", 30.0)
    flood = (
        "import sys; sys.stderr.write('x' * (4 * 1024 * 1024)); "
        "sys.stderr.write('TAILMARK'); sys.stderr.flush()"
    )
    log = turns / "1-flood.stderr.txt"
    status, answer = obsidian_chat._run_session_child(
        tmp_path, [sys.executable, "-c", flood], dict(os.environ), "prompt", log,
        lambda _thread: None, read_events=lambda _stdout, _deadline, _on, _rec: "",
    )
    assert (status, answer) == (0, "")
    data = log.read_bytes()
    assert 0 < len(data) <= obsidian_chat._TURN_LOG_MAX_BYTES
    assert data.endswith(b"TAILMARK"), "the retained bytes are the tail, not the head"
    assert data[:-len(b"TAILMARK")].strip(b"x") == b""
    quiet = turns / "1-quiet.stderr.txt"
    status, _answer = obsidian_chat._run_session_child(
        tmp_path, [sys.executable, "-c", "pass"], dict(os.environ), "prompt", quiet,
        lambda _thread: None, read_events=lambda _stdout, _deadline, _on, _rec: "",
    )
    assert status == 0
    assert quiet.read_bytes() == b""


def test_private_artifact_reads_are_bounded(tmp_path):
    """#127 H-06: a verified private artifact larger than its caller's bound is refused."""
    from learning_os.adapters.obsidian_chat_core import read_verified_private_file

    path = tmp_path / "artifact.json"
    path.write_bytes(b"x" * 4096)
    path.chmod(0o600)
    assert len(read_verified_private_file(path)) == 4096
    assert len(read_verified_private_file(path, max_bytes=4096)) == 4096
    with pytest.raises(ValueError, match="exceeds 4095 bytes"):
        read_verified_private_file(path, max_bytes=4095)


def test_chat_protocol_request_refuses_duplicate_keys():
    """#123: the chat protocol request is decoded strictly at its boundary."""
    from learning_os.adapters.obsidian_chat_core import ChatRequestError, read_request

    a, b, nonce = "a" * 8, "b" * 8, "n" * 43
    document = (
        f'{{"protocol": "{PROTOCOL}", "chat_id": "{a}", "chat_id": "{b}", "resume": false, '
        f'"nonce": "{nonce}", "user_message": "hi", "context": {{}}}}'
    )
    with pytest.raises(ChatRequestError):
        read_request(io.BytesIO(document.encode()), root=Path.cwd())
