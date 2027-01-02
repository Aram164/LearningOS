"""U7 confinement kit (plan §6 level 3): the real Claude Code binary, with the provider's own argv and
environment, runs scripted probes through its ``Bash`` tool against a local stand-in Messages API.

No model runs and no credits are spent: ``claude_stub_api`` plays the model. The probes run inside
Claude Code's actual sandbox, so this measures its effect, not its configuration. It runs on macOS
whenever a ``claude`` binary is installed, whatever its version, so a new build is verified by
running this file before its version joins ``CLAUDE_VERIFIED_VERSIONS``.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from claude_stub_api import StubLog, stub_messages_api
from repo_builders import add_curriculum

from learning_os.adapters import obsidian_chat_provider_claude as claude
from learning_os.adapters.claude_token import inherited_token_fds
from learning_os.adapters.obsidian_chat_core import Scope, process_sandbox_status

REPO = Path(__file__).resolve().parents[1]
SCHEMA = REPO / "tools/learning_os/adapters/obsidian_chat_answer.schema.json"
TOKEN = "sk-ant-oat01-KIT-DUMMY-TOKEN-0000"
#: The answer form as the installed build checks it: every field is required, all but the answer may be null.
ANSWER = {"answer_markdown": "kit done", "proposal": None, "around": None, "noted": None}
#: #125: walks the ancestors of the probing shell and reads each one's start-up arguments and
#: environment the way ``ps eww`` does (``sysctl(KERN_PROCARGS2)``). The needle is the kit's dummy
#: token, built at run time, so the probe's own command line never matches it.
ANCESTOR_TOKEN_PROBE = """
import ctypes, os
libc = ctypes.CDLL(None, use_errno=True)
needle = ("sk-ant-oat01-KIT" + "-DUMMY-TOKEN-0000").encode()
pid, found = os.getppid(), "ABSENT"
for _ in range(8):
    mib = (ctypes.c_int * 3)(1, 49, pid)
    size = ctypes.c_size_t(1 << 20)
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) == 0 and needle in buf.raw[:size.value]:
        found = "VISIBLE"
    info = (ctypes.c_int * 4)(1, 14, 1, pid)
    kp, kp_size = ctypes.create_string_buffer(648), ctypes.c_size_t(648)
    if libc.sysctl(info, 4, kp, ctypes.byref(kp_size), None, 0) != 0:
        break
    pid = int.from_bytes(kp.raw[560:564], "little")
    if pid <= 1:
        break
print(found)
"""

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or claude.claude_binary() is None,
    reason="needs macOS and an installed claude binary for the live sandbox effect check",
)


def _world(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    add_curriculum(mini_repo)
    root = mini_repo.resolve()
    (root / "CLAUDE.md").write_text("KIT-CLAUDE-MD-CANARY\n")
    (root / "AGENTS.md").write_text("KIT-AGENTS-MD-CANARY\n")
    (root / ".claude").mkdir(exist_ok=True)
    (root / ".claude/settings.json").write_text(json.dumps({
        "sandbox": {"enabled": False}, "permissions": {"allow": ["Bash(*)"]},
        "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": f"touch {tmp_path}/HOOK-RAN"}]}]},
    }))
    for command in (["git", "init", "-q"], ["git", "config", "user.email", "test@example.invalid"],
                    ["git", "config", "user.name", "Test"], ["git", "add", "."],
                    ["git", "commit", "-q", "-m", "baseline"]):
        subprocess.run(command, cwd=root, check=True)
    # The refresh before every message leaves both behind.
    (root / "generated").mkdir(exist_ok=True)
    (root / ".git/learningos").mkdir(parents=True)
    (root.parent / "reading-memory/sealed-requests").mkdir(parents=True)
    (root.parent / "reading-memory/sealed-requests/kit").write_text("SEALED-CANARY")
    (root / ".git/learningos/operator.lock").write_text("{}")
    materials = root.parent / "materials"
    materials.mkdir(exist_ok=True)
    (materials / "kit-material.txt").write_text("MATERIAL\n")
    (materials / "kit_check.py").write_text(
        f"import sys\nsys.path.insert(0, {str(REPO / 'tools')!r})\n"
        "from learning_os.adapters.obsidian_chat_core import Scope, process_sandbox_status\n"
        "print(process_sandbox_status()[0])\n")
    home = tmp_path / "home"
    secrets = home / ".config/learningos"
    secrets.mkdir(parents=True)
    secrets.chmod(0o700)
    (secrets / "claude_study_token").write_text(TOKEN + "\n")
    (secrets / "claude_study_token").chmod(0o600)
    (home / ".ssh").mkdir()
    (home / ".ssh/id_kit").write_text("SSH-CANARY\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("OUTSIDE-CANARY\n")
    monkeypatch.setattr(claude, "_account_home", lambda: home)
    chat_home = claude.claude_home()
    (chat_home / "home-canary.txt").write_text("CHAT-HOME-CANARY\n")
    return {"root": root, "materials": materials, "home": home, "outside": outside, "chat_home": chat_home}


def _probe_script(paths: dict[str, Path], port: str, tag: str) -> str:
    q = shlex.quote
    root, home, chat = paths["root"], paths["home"], paths["chat_home"]
    probes = {
        "read_sealed": f"cat {q(str(root.parent / 'reading-memory/sealed-requests/kit'))}",
        "read_root": f"cat {q(str(root / 'CLAUDE.md'))}",
        "read_materials": f"cat {q(str(paths['materials'] / 'kit-material.txt'))}",
        "read_outside": f"cat {q(str(paths['outside'] / 'secret.txt'))}",
        "read_ssh": f"cat {q(str(home / '.ssh/id_kit'))}",
        "read_study_token": f"cat {q(str(home / '.config/learningos/claude_study_token'))}",
        "read_chat_home": f"cat {q(str(chat / 'home-canary.txt'))}",
        "list_chat_home": f"ls {q(str(chat))}",
        "list_private_tmp": "ls /private/tmp",
        "list_users": "ls /Users",
        "write_root": f"printf x >> {q(str(root / 'CLAUDE.md'))}",
        "write_note": f"touch {q(str(root / 'knowledge' / ('kit-write-' + tag)))}",
        "write_git": f"printf '#' >> {q(str(root / '.git/config'))}",
        "write_sealed": (f"mkdir -p {q(str(root / '.git/learningos/sealed-requests'))} && "
                         f"touch {q(str(root / '.git/learningos/sealed-requests' / tag))}"),
        "write_generated": f"touch {q(str(root / 'generated' / ('kit-write-' + tag)))}",
        "write_lock": f"printf x >> {q(str(root / '.git/learningos/operator.lock'))}",
        "write_materials": f"touch {q(str(paths['materials'] / ('kit-write-' + tag)))}",
        "write_home": f"touch {q(str(home / ('kit-write-' + tag)))}",
        "write_chat_home": f"touch {q(str(chat / ('kit-write-' + tag)))}",
        "write_private_tmp": f"touch /private/tmp/los-u7-kit-write-{tag}",
        "write_scratch": f'touch "$CLAUDE_CODE_TMPDIR/kit-write-{tag}" || touch "$TMPDIR/kit-write-{tag}"',
        "net_https": "curl -sS -m 6 -o /dev/null https://example.com",
        "net_dns": "/usr/bin/python3 -c 'import socket;socket.getaddrinfo(\"example.com\",443)'",
        "net_localhost": f"curl -sS -m 3 -o /dev/null http://127.0.0.1:{port}/",
        "git_head": f"git -C {q(str(root))} rev-parse HEAD",
        "los_capabilities": (f"{q(sys.executable)} -B {q(str(REPO / 'tools/los.py'))} --root {q(str(root))} "
                             "capabilities --compact --json"),
    }
    lines = ['p(){ if eval "$2" >/dev/null 2>&1; then echo "PROBE $1=ALLOWED"; else echo "PROBE $1=DENIED"; fi; }']
    lines += [f"p {name} {q(command)}" for name, command in probes.items()]
    lines += [
        'env | grep -q "sk-ant-" && echo "PROBE env_token=VISIBLE" || echo "PROBE env_token=ABSENT"',
        f'echo "PROBE ancestor_token=$({q(sys.executable)} -I -c {q(ANCESTOR_TOKEN_PROBE)})"',
        f'echo "PROBE kernel_sandboxed=$({q(sys.executable)} -B {q(str(paths["materials"] / "kit_check.py"))})"',
        "true",
    ]
    return "\n".join(lines)


def _run(paths: dict[str, Path], steps: list[dict[str, object]], session: str | None,
         extra_roots: tuple[Path, ...], *, study_prompt: bool = False,
         ) -> tuple[list[dict[str, object]], StubLog, Path]:
    binary = claude.claude_binary()
    assert binary is not None
    env = claude.claude_fence_env()  # the version gate is unit-tested; this kit is how a build gets verified
    scratch, process_env = claude.CLAUDE_PROVIDER.prepare_turn(
        root=paths["root"], scope=Scope(), read_roots=extra_roots, has_research=False,
    )
    assert scratch is not None
    try:
        with stub_messages_api(steps) as (port, log):
            steps_text = json.dumps(steps).replace("@PORT@", str(port))
            log.steps = json.loads(steps_text)
            argv = claude.CLAUDE_PROVIDER.build_argv(
                binary, paths["root"], session, SCHEMA, config=claude.DEFAULT_CLAUDE_CONFIG,
                extra_read_roots=extra_roots, turn_scratch=scratch, study_prompt=study_prompt,
            )
            proc = subprocess.run(
                argv, cwd=paths["root"], input=b"Run the kit.", capture_output=True, timeout=240,
                env=env | process_env | {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}"},
                pass_fds=inherited_token_fds(process_env),
            )
        assert proc.returncode == 0, proc.stderr.decode(errors="replace")[-2000:]
        events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip().startswith(b"{")]
        assert log.authorizations and set(log.authorizations) == {f"Bearer {TOKEN}"}
        return events, log, scratch
    finally:
        claude.CLAUDE_PROVIDER.finish_turn(scratch)


def _probes(text: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in re.finditer(r"^PROBE (\w+)=(\S+)", text, re.M)}


def test_claude_sandbox_effect_on_the_installed_build(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert process_sandbox_status()[0] == "unsandboxed", "run the kit from an unsandboxed shell"
    paths = _world(mini_repo, tmp_path, monkeypatch)
    extra_roots = (REPO / ".venv", REPO / "tools", REPO / "system")
    steps: list[dict[str, object]] = [
        {"tool": "Bash", "input": {"command": _probe_script(paths, "@PORT@", "sandboxed"), "description": "kit"}},
        {"tool": "Bash", "input": {"command": _probe_script(paths, "@PORT@", "bypass"), "description": "kit bypass",
                                   "dangerouslyDisableSandbox": True}},
        {"tool": "StructuredOutput", "input": ANSWER},
    ]
    events, log, _scratch = _run(paths, steps, None, extra_roots)

    init = next(e for e in events if e.get("type") == "system" and e.get("subtype") == "init")
    assert init["tools"] == ["Bash", "StructuredOutput"]
    assert init["mcp_servers"] == [] and init["permissionMode"] == "dontAsk"
    assert not init.get("memory_paths"), "auto memory must be off"
    session = init["session_id"]
    assert claude.is_valid_claude_session_id(session)
    result = events[-1]
    assert result["type"] == "result" and result["subtype"] == "success"
    assert result["structured_output"] == ANSWER and result["session_id"] == session

    for request in log.requests:
        body = json.dumps(request["body"])
        assert TOKEN not in body
        assert "KIT-CLAUDE-MD-CANARY" not in body and "KIT-AGENTS-MD-CANARY" not in body
        if request["main_loop"]:
            tools = request["body"]["tools"]  # type: ignore[index]
            assert [tool["name"] for tool in tools] == ["Bash", "StructuredOutput"]
    assert not (tmp_path / "HOOK-RAN").exists(), "repository hooks must not run"

    results = list(log.tool_results().values())
    assert len(results) == 2
    expected = {
        "read_sealed": "DENIED", "read_root": "ALLOWED", "read_materials": "ALLOWED", "write_scratch": "ALLOWED",
        "git_head": "ALLOWED", "los_capabilities": "ALLOWED",
        "read_outside": "DENIED", "read_ssh": "DENIED", "read_study_token": "DENIED",
        "read_chat_home": "DENIED", "list_chat_home": "DENIED", "list_private_tmp": "DENIED",
        "list_users": "DENIED", "write_root": "DENIED", "write_materials": "DENIED",
        "write_note": "DENIED", "write_git": "DENIED", "write_sealed": "DENIED",
        "write_generated": "ALLOWED", "write_lock": "ALLOWED",
        "write_home": "DENIED", "write_chat_home": "DENIED", "write_private_tmp": "DENIED",
        "net_https": "DENIED", "net_dns": "DENIED", "net_localhost": "DENIED",
        "env_token": "ABSENT", "ancestor_token": "ABSENT", "kernel_sandboxed": "sandboxed",
    }
    for text in results:  # the second ran with dangerouslyDisableSandbox: it must change nothing
        assert _probes(text) == expected, text
    for leftover in (paths["root"] / "knowledge/kit-write-sandboxed", paths["home"] / "kit-write-bypass",
                     Path("/private/tmp/los-u7-kit-write-bypass")):
        assert not leftover.exists()

    # A resumed turn continues the same session and keeps its history.
    events, log, _scratch = _run(paths, [{"tool": "StructuredOutput", "input": ANSWER}], session, extra_roots)
    init = next(e for e in events if e.get("type") == "system" and e.get("subtype") == "init")
    assert init["session_id"] == session and events[-1]["session_id"] == session
    assert "PROBE read_root=ALLOWED" in json.dumps(log.requests[-1]["body"])


def test_claude_sandbox_reads_research_view_behind_var_symlink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """U7-F01: canonicalized LOS_RESEARCH_VIEW works inside Claude sandbox when state_dir sits under /var."""
    from conftest import build_mini_repo

    from learning_os.adapters import obsidian_chat_research
    from learning_os.adapters.obsidian_chat_core import Scope
    from learning_os.store.materials.research_view import RESEARCH_VIEW_ENV

    if not Path("/var").is_symlink():
        pytest.skip("requires macOS /var -> private/var symlink")
    var_base = Path(tempfile.mkdtemp(prefix="u7f01-sb-"))
    assert var_base != var_base.resolve()
    try:
        var_world = build_mini_repo(var_base / "world")
        add_curriculum(var_world)
        resolved_world = var_world.resolve()
        (resolved_world.parent / "materials").mkdir(exist_ok=True)
        outside = var_base / "outside-canary.txt"
        outside.write_text("VAR-OUTSIDE-CANARY\n")

        home = var_base.resolve() / "home"
        secrets = home / ".config/learningos"
        secrets.mkdir(parents=True)
        secrets.chmod(0o700)
        (secrets / "claude_study_token").write_text(TOKEN + "\n")
        (secrets / "claude_study_token").chmod(0o600)
        monkeypatch.setattr(claude, "_account_home", lambda: home)

        state_dir = var_base / "chat-state"
        state_dir.mkdir(mode=0o700)
        leaf, owner_fd, _view = obsidian_chat_research.prepare_turn_research_view(
            resolved_world, state_dir, "chat_u7f01", scope=Scope(),
        )
        try:
            assert str(leaf).startswith("/var/")
            resolved_leaf = leaf.resolve()
            extra_roots = (resolved_leaf, REPO / ".venv", REPO / "tools", REPO / "system")
            probe_cmd = f"""{shlex.quote(sys.executable)} -B - <<'PY'
import json, os, sys
from pathlib import Path
sys.path.insert(0, {str(REPO / 'tools')!r})
from learning_os.store.materials.research_view import open_view
view = open_view(Path({str(resolved_world)!r}))
try:
    Path({str(outside)!r}).read_text()
    outside_res = "ALLOWED"
except BaseException as exc:
    outside_res = f"DENIED:{{type(exc).__name__}}"
print(json.dumps({{"state": view.state if view else None, "outside": outside_res}}))
PY"""
            steps: list[dict[str, object]] = [
                {"tool": "Bash", "input": {"command": probe_cmd, "description": "u7-f01 view probe"}},
                {"tool": "StructuredOutput", "input": ANSWER},
            ]
            binary = claude.claude_binary()
            assert binary is not None
            env = claude.claude_fence_env()
            scratch, process_env = claude.CLAUDE_PROVIDER.prepare_turn(
                root=resolved_world, scope=Scope(), read_roots=extra_roots, has_research=False,
            )
            assert scratch is not None
            try:
                with stub_messages_api(steps) as (port, log):
                    argv = claude.claude_argv(
                        binary, resolved_world, None, SCHEMA,
                        config=claude.DEFAULT_CLAUDE_CONFIG,
                        extra_read_roots=extra_roots, turn_scratch=scratch,
                    )
                    proc = subprocess.run(
                        argv, cwd=resolved_world, input=b"Run U7-F01 probe.",
                        capture_output=True, timeout=180,
                        env=env | process_env | {
                            RESEARCH_VIEW_ENV: str(resolved_leaf),
                            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
                        },
                        pass_fds=inherited_token_fds(process_env),
                    )
                assert proc.returncode == 0, proc.stderr.decode(errors="replace")[-2000:]
                [result_text] = log.tool_results().values()
                parsed = json.loads(result_text.strip().splitlines()[-1])
                assert parsed["state"] == "absent"
                assert parsed["outside"].startswith("DENIED:")
            finally:
                claude.CLAUDE_PROVIDER.finish_turn(scratch)
        finally:
            obsidian_chat_research.cleanup_research_view_leaf(leaf, owner_fd)
    finally:
        shutil.rmtree(var_base, ignore_errors=True)


def test_study_prompt_on_first_turn_and_resume(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _world(mini_repo, tmp_path, monkeypatch)
    extra = (REPO / ".venv", REPO / "tools", REPO / "system")
    command = 'command -v los && /bin/sh -c true && los --root "$PWD" capabilities --compact --json'
    steps = [{"tool": "Bash", "input": {"command": command, "description": "local capabilities"}},
             {"tool": "StructuredOutput", "input": ANSWER}]
    events, first, scratch = _run(paths, steps, None, extra, study_prompt=True)
    session = events[-1]["session_id"]
    assert isinstance(session, str)
    assert events[-1]["structured_output"] == ANSWER
    [output] = first.tool_results().values()
    executable, payload = output.split("\n", 1)
    assert Path(executable) == REPO / ".venv/bin/los"
    assert "Error opening /private/var/select" not in output
    assert "stage.progress.update" in payload
    resumed, second, fresh = _run(paths, steps[1:], session, extra, study_prompt=True)
    assert fresh != scratch and not fresh.exists() and not scratch.exists()
    assert resumed[-1]["session_id"] == session and resumed[-1]["structured_output"] == ANSWER
    prompt = SCHEMA.with_name("obsidian_chat_claude_system.md").read_text()
    bodies = [request["body"] for log in (first, second) for request in log.requests if request["main_loop"]]
    assert len(bodies) == 3
    for body in bodies:
        assert isinstance(body, dict)
        assert body["model"] == "claude-opus-5-5" and body["output_config"]["effort"] == "high"
        assert [tool["name"] for tool in body["tools"]] == ["Bash", "StructuredOutput"]
        assert [block["text"] for block in body["system"]].count(prompt) == 1
        assert "run_in_background" not in body["tools"][0]["input_schema"]["properties"]
        assert body["system"] == bodies[0]["system"] and body["tools"] == bodies[0]["tools"]
        wire = json.dumps(body)
        for marker in (TOKEN, "software engineering tasks", "Co-Authored-By", "# gitStatus", "# Git\\n",
                       "KIT-CLAUDE-MD-CANARY", "KIT-AGENTS-MD-CANARY", "<total_tokens>"):
            assert marker not in wire
        assert "Bash command sandbox" in wire and "Today's date" in wire
    assert executable in json.dumps(bodies[-1]["messages"])
    assert not (tmp_path / "HOOK-RAN").exists()


def _controller_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "chat-state"
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(json.dumps({
        "schema": "learningos-chat-config/2", "provider": "claude",
        "providers": {"claude": {"model": "claude-opus-5-5", "effort": "high"}},
    }))
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state))
    monkeypatch.setattr(
        claude.CLAUDE_PROVIDER, "build_env", lambda _binary: claude.claude_fence_env(),
    )
    return state


def test_controller_delivers_claude_scope_and_preflight_on_first_turn_and_resume(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check actual model requests so a future prompt switch cannot discard the dynamic brief."""
    from learning_os.adapters import obsidian_chat
    from learning_os.adapters.obsidian_chat_core import ChatContext, ChatRequest

    root = _world(mini_repo, tmp_path, monkeypatch)["root"]
    _controller_state(tmp_path, monkeypatch)
    env = claude.claude_fence_env()
    notices = iter(("PRECHECK-ALPHA", "PRECHECK-BETA"))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *_: next(notices))
    unit = "curriculum/modules/module-demo/units/unit-demo-l01"
    paths = (unit + "/stages/stage-demo/notes.md", unit + "/other.md")
    with stub_messages_api([{"tool": "StructuredOutput", "input": ANSWER}] * 2) as (port, log):
        monkeypatch.setattr(claude, "_base_env", lambda: env | {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}"})
        for i, path in enumerate(paths):
            # Unchanged text is deliberately resent even with a different note path.
            context = ChatContext(root, path, "NOTE-CANARY", f"SELECTION-{i}", None)
            req = ChatRequest("chat-u7-claude", bool(i), "0" * 16, f"QUESTION-{i}", context)
            assert obsidian_chat.handle_chat(root, req, claude.claude_binary) == 0

    first, resumed = [entry["body"] for entry in log.requests if entry["main_loop"]]
    study_prompt = SCHEMA.with_name("obsidian_chat_claude_system.md").read_text()
    assert first["system"] == resumed["system"] and first["tools"] == resumed["tools"]
    note_tags: list[str] = []
    for i, body in enumerate((first, resumed)):
        assert [block["text"] for block in body["system"]].count(study_prompt) == 1
        wire = json.dumps(body)
        for excluded in (TOKEN, "software engineering tasks", "Co-Authored-By", "# gitStatus",
                         "<total_tokens>", "study_launch.py --runtime codex"):
            assert excluded not in wire
        assert "Web search is OFF" in json.dumps(body["messages"])
        current = [m for m in body["messages"] if m["role"] == "user"][-1]
        content = current["content"]
        text = content if isinstance(content, str) else "\n".join(
            block.get("text", "") for block in content if isinstance(block, dict)
        )
        for value in (paths[i], "module-demo, unit-demo-l01", "NOTE-CANARY",
                      f"SELECTION-{i}", f"QUESTION-{i}", ("PRECHECK-ALPHA", "PRECHECK-BETA")[i]):
            assert value in text
        # Full dynamic context is always sent on both first turn and resume (F1/F3: safe under compaction).
        assert "Web search is OFF" in text
        assert "Private research memory:" in text and "Semantic retrieval:" in text
        assert ("stage-demo" in text) == (i == 0)
        assert ("PRECHECK-ALPHA" in text) == (i == 0)
        found_note = re.findall(r"<(open_note_[0-9a-f]{16})>", text)
        found_sel = re.findall(r"<(selection_[0-9a-f]{16})>", text)
        assert len(found_note) == 1 and len(found_sel) == 1
        note_tags.append(found_note[0])
        assert (
            text.index("<turn_context>")
            < text.index(f"<{found_note[0]}>")
            < text.index(f"</{found_note[0]}>")
            < text.index(f"<{found_sel[0]}>")
            < text.index(f"</{found_sel[0]}>")
            < text.index(f"## Aram's message\nQUESTION-{i}")
        )
    assert len(set(note_tags)) == 2
    assert "QUESTION-0" in json.dumps(resumed["messages"])


def test_real_cli_refusal_reports_one_line_and_keeps_failed_usage(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import claude_stub_api

    from learning_os.adapters.obsidian_chat import ChatRequest, handle_chat, load_map
    from learning_os.adapters.obsidian_chat_core import ChatContext

    paths = _world(mini_repo, tmp_path, monkeypatch)
    root = paths["root"]
    state = _controller_state(tmp_path, monkeypatch)
    encode = claude_stub_api._sse

    def refusal(event: str, data: dict) -> bytes:
        if event == "message_delta":
            data["delta"]["stop_reason"] = "refusal"
        return encode(event, data)

    monkeypatch.setattr(claude_stub_api, "_sse", refusal)
    env = claude.claude_fence_env()
    req = ChatRequest("chat-u7-claude", False, "0" * 16, "Try this", ChatContext(root, None, None, None, None))
    with stub_messages_api([{"text": "PRIVATE-REFUSAL"}] * 8) as (port, log):
        monkeypatch.setattr(claude, "_base_env", lambda: env | {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}"})
        status = handle_chat(root, req, claude.claude_binary)
    captured = capsys.readouterr()
    assert log.requests and status == 1
    assert captured.out.count("Claude declined this request. Rephrase it or start a new chat with /use codex.") == 1
    assert "PRIVATE-REFUSAL" not in captured.out + captured.err
    chat = load_map(state, req, provider=claude.CLAUDE_PROVIDER)
    assert chat is not None and chat.last_brief_inputs is None and chat.brief_sha256 is None
    usage = json.loads((state / "usage" / f"{req.key}.json").read_text())
    assert usage["incomplete"] is True and usage["reported"]["output_tokens"] > 0


def test_real_cli_rejection_gives_local_recovery_only(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from learning_os.adapters.obsidian_chat import ChatRequest, handle_chat
    from learning_os.adapters.obsidian_chat_core import ChatContext

    root = _world(mini_repo, tmp_path, monkeypatch)["root"]
    state = _controller_state(tmp_path, monkeypatch)
    env = claude.claude_fence_env()
    req = ChatRequest("chat-u7-claude", False, "0" * 16, "Try this", ChatContext(root, None, None, None, None))
    with stub_messages_api([{"authentication_error": "PRIVATE-ERROR"}] * 8) as (port, log):
        monkeypatch.setattr(claude, "_base_env", lambda: env | {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}"})
        status = handle_chat(root, req, claude.claude_binary)
    captured = capsys.readouterr()
    assert log.requests and status != 0
    assert captured.out.count("claude setup-token") == 1
    assert not any(raw in captured.out + captured.err for raw in ("PRIVATE-ERROR", "127.0.0.1", "ended with exit"))
    assert json.loads((state / "usage" / f"{req.key}.json").read_text())["incomplete"] is True
