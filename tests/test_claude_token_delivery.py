"""#125 (H-01): Claude Code gets its study token through an inherited pipe, never the environment.

A process's start-up environment stays readable to every process of the same user through
``sysctl(KERN_PROCARGS2)`` (what ``ps eww`` shows). Claude Code removes ``CLAUDE_CODE_OAUTH_TOKEN``
from its tool children's environment, but its own stays readable to them, in the study Seatbelt
and in Claude Code's own sandbox alike. The native canary below measures that with a dummy token
against ``claude_stub_api``: no model runs and no credits are spent.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import study_launch
from claude_stub_api import stub_messages_api

from learning_os.adapters import obsidian_chat_provider_claude as claude
from learning_os.adapters.claude_token import (
    CLAUDE_STUDY_TOKEN_MAX_BYTES,
    CLAUDE_TOKEN_FD_ENV,
    inherited_token_fds,
    token_pipe,
)
from learning_os.adapters.obsidian_chat_core import process_sandbox_status

REPO = Path(__file__).resolve().parents[1]
TOKEN = "sk-ant-oat01-CANARY125-DUMMY-TOKEN-0000"
#: Walks the probing shell's ancestors and reads each one's start-up environment the way
#: ``ps eww`` does. The needle is built at run time, so the probe's own command line never holds it.
ANCESTOR_PROBE = """
import ctypes, os
libc = ctypes.CDLL(None, use_errno=True)
needle = ("sk-ant-oat01-CANARY125" + "-DUMMY-TOKEN-0000").encode()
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


def test_token_pipe_holds_only_the_token_and_is_not_inherited_by_default() -> None:
    fd = token_pipe(TOKEN)
    try:
        assert not os.get_inheritable(fd)
        assert os.read(fd, 8192) == TOKEN.encode()
        assert os.read(fd, 1) == b""
    finally:
        os.close(fd)
    for bad in ("", "x" * (CLAUDE_STUDY_TOKEN_MAX_BYTES + 1)):
        with pytest.raises(ValueError):
            token_pipe(bad)


def test_pass_fds_come_from_the_environment_that_names_them() -> None:
    assert inherited_token_fds({}) == ()
    assert inherited_token_fds({CLAUDE_TOKEN_FD_ENV: "7"}) == (7,)
    for bad in ("", "x", "-3", "2", "3.0"):
        with pytest.raises(ValueError):
            inherited_token_fds({CLAUDE_TOKEN_FD_ENV: bad})


def test_study_launch_env_names_a_descriptor_never_the_token(tmp_path: Path) -> None:
    host = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "CLAUDE_CODE_OAUTH_TOKEN": "host-token",
            CLAUDE_TOKEN_FD_ENV: "9"}
    env = study_launch._build_child_env(
        host, runtime="claude", sock_path=tmp_path / "gate.sock", session_id="s", scratch_dir=tmp_path,
        child_cwd=tmp_path,
        runtime_env=study_launch.runtime_home_env("claude", tmp_path / "home", tmp_path, claude_token_fd=11),
    )
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env[CLAUDE_TOKEN_FD_ENV] == "11" and inherited_token_fds(env) == (11,)
    without = study_launch._build_child_env(
        host, runtime="claude", sock_path=tmp_path / "gate.sock", session_id="s", scratch_dir=tmp_path,
        child_cwd=tmp_path, runtime_env=study_launch.runtime_home_env("claude", tmp_path / "home", tmp_path),
    )
    assert CLAUDE_TOKEN_FD_ENV not in without and "CLAUDE_CODE_OAUTH_TOKEN" not in without


def _probe_command() -> str:
    return (
        'env | grep -q "CANARY125" && echo "PROBE env_token=VISIBLE" || echo "PROBE env_token=ABSENT"; '
        f'echo "PROBE ancestor_token=$({shlex.quote(sys.executable)} -I -c {shlex.quote(ANCESTOR_PROBE)})"'
    )


def _study_turn(tmp_path: Path, *, via_pipe: bool) -> tuple[dict[str, str], list[str]]:
    """One ``claude -p`` turn launched the way ``study_launch.main`` launches Claude Code."""
    home, scratch = tmp_path / "home", tmp_path / "scratch"
    home.mkdir(parents=True)
    scratch.mkdir()
    (home / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True}))
    token_fd = token_pipe(TOKEN) if via_pipe else None
    runtime_env = study_launch.runtime_home_env("claude", home, scratch, claude_token_fd=token_fd)
    if not via_pipe:  # the control: what the launcher did before #125
        runtime_env["CLAUDE_CODE_OAUTH_TOKEN"] = TOKEN
    env = study_launch._build_child_env(
        os.environ, runtime="claude", sock_path=tmp_path / "gate.sock", session_id="canary",
        scratch_dir=scratch, child_cwd=REPO, runtime_env=runtime_env,
    )
    profile = tmp_path / "study.sb"
    profile.write_text(study_launch.build_seatbelt_profile(
        REPO, home_dir=Path.home(), write_roots=(scratch,), runtime="claude", runtime_home=home))
    steps: list[dict[str, object]] = [
        {"tool": "Bash", "input": {"command": _probe_command(), "description": "canary"}},
        {"text": "done"},
    ]
    try:
        with stub_messages_api(steps) as (port, log):
            env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{port}"
            binary = claude.claude_binary()
            assert binary is not None
            proc = subprocess.run(
                [str(study_launch.SANDBOX_EXEC), "-f", str(profile), binary, "-p",
                 "--dangerously-skip-permissions", "--output-format", "json", "Run the canary."],
                cwd=REPO, env=env, capture_output=True, timeout=240, stdin=subprocess.DEVNULL,
                pass_fds=inherited_token_fds(env),
            )
    finally:
        if token_fd is not None:
            os.close(token_fd)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")[-2000:]
    [result] = log.tool_results().values()
    probes = dict(line.removeprefix("PROBE ").split("=", 1) for line in result.splitlines()
                  if line.startswith("PROBE "))
    return probes, log.authorizations


@pytest.mark.skipif(
    sys.platform != "darwin" or claude.claude_binary() is None,
    reason="needs macOS and an installed claude binary for the native token canary",
)
def test_study_tool_children_cannot_read_the_token_from_claude(tmp_path: Path) -> None:
    assert process_sandbox_status()[0] == "unsandboxed", "run the canary from an unsandboxed shell"
    control, control_auth = _study_turn(tmp_path / "env", via_pipe=False)
    # Claude Code strips the variable from its tool's environment, but not from its own.
    assert control == {"env_token": "ABSENT", "ancestor_token": "VISIBLE"}
    assert control_auth and set(control_auth) == {f"Bearer {TOKEN}"}

    probes, authorizations = _study_turn(tmp_path / "pipe", via_pipe=True)
    assert probes == {"env_token": "ABSENT", "ancestor_token": "ABSENT"}
    assert authorizations and set(authorizations) == {f"Bearer {TOKEN}"}, "the token must still sign every request"
