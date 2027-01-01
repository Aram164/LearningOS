"""Confinement profile and macOS Seatbelt effect tests for the MRE server."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml
from repo_builders import (
    _add_material_overview,
    add_curriculum,
    write_minimal_pdf,
    write_yaml,
)

from learning_os.adapters.research_confinement import (
    RESPONSE_FORMATS,
    ConfinementConfigError,
    build_parser,
    build_research_sandbox_profile,
    confined_server_argv,
    confined_server_env,
    main,
    python_exec_paths,
)
from learning_os.adapters.research_tool_server import (
    EVIDENCE_V1_TOOL_DESCRIPTION,
    TOOL_DESCRIPTION,
)
from learning_os.adapters.research_tool_server import (
    RESPONSE_FORMATS as SERVER_RESPONSE_FORMATS,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
DARWIN_SEATBELT = sys.platform == "darwin" and SANDBOX_EXEC.is_file()

SENSITIVE_ENV = {
    "AWS_SECRET_ACCESS_KEY": "secret",
    "OPENAI_API_KEY": "key",
    "ANTHROPIC_API_KEY": "key",
    "SSH_AUTH_SOCK": "/tmp/agent.sock",
    "CODEX_HOME": "/Users/example/.codex",
    "PYTHONPATH": "/evil",
    "LOS_GATE_SOCK": "/tmp/gate.sock",
    "LOS_STUDY_STAGED_MANIFEST": "/tmp/staged",
    "LOS_STUDY_FENCE_CORE": "/repo",
    "LOS_STUDY_FENCE_SCRATCH": "/scratch",
    "LOS_KEEPER_INGRESS_SHA256": "x",
    "LOS_RESEARCH_INGRESS_SHA256": "y",
    "LOS_OBSERVATIONS_PATH": "/tmp/obs",
}

#: Host values that must be replaced (not carried) in the confined environment.
HOST_PATH_OVERRIDES = {"HOME": "/Users/example", "TMPDIR": "/tmp"}


def _runtime_read_roots() -> tuple[Path, ...]:
    """Dependency roots the test interpreter uses outside this checkout."""
    roots: list[Path] = []
    repo_root = REPO_ROOT.resolve()
    for entry in sys.path:
        if not entry:
            continue
        path = Path(entry).resolve()
        if path == repo_root or path.is_relative_to(repo_root):
            continue
        if any(path.is_relative_to(base) for base in (
            Path("/opt/homebrew"), Path("/usr"), Path("/System"), Path("/Library"),
        )):
            continue
        if (
            (path / "yaml").is_dir()
            or (path / "pypdf").is_dir()
            or (path / "learning_os").is_dir()
        ):
            roots.append(path)
    return tuple(dict.fromkeys(roots))


def _layout(
    tmp_path: Path,
) -> tuple[Path, Path, Path, Path, Path]:
    base = tmp_path / "layout"
    core = base / "checkout"
    data = base / "LearningOS" / "repository"
    materials = base / "LearningOS" / "materials"
    scratch = base / "scratch"
    deps = base / "deps" / "site-packages"
    for path in (core, data, materials, deps):
        path.mkdir(parents=True)
    scratch.mkdir(mode=0o700)
    return base, core, data, materials, scratch


def _profile_for(
    *,
    core_root: Path,
    data_root: Path,
    scratch_dir: Path,
    runtime_read_roots: tuple[Path, ...] = (),
) -> str:
    return build_research_sandbox_profile(
        core_root=core_root,
        data_root=data_root,
        scratch_dir=scratch_dir,
        python=Path(sys.executable),
        runtime_read_roots=runtime_read_roots,
    )


def _allow_read_line(profile: str) -> str:
    lines = [
        line for line in profile.splitlines()
        if line.startswith("(allow file-read* ")
    ]
    assert len(lines) == 1, profile
    return lines[0]


def test_profile_is_an_explicit_read_allowlist_with_scratch_only_writes(
    tmp_path: Path,
) -> None:
    _base, core, data, materials, scratch = _layout(tmp_path)
    deps = tmp_path / "layout" / "deps" / "site-packages"
    profile = _profile_for(
        core_root=core,
        data_root=data,
        scratch_dir=scratch,
        runtime_read_roots=(deps,),
    )
    lines = profile.splitlines()
    assert "(allow default)" in lines
    assert "(deny network*)" in lines
    assert "(deny file-write*)" in lines
    assert "(deny process-exec*)" in lines
    assert '(deny file-read* (subpath "/"))' in lines
    assert lines.index('(deny file-read* (subpath "/"))') < lines.index(_allow_read_line(profile))

    allow_read = _allow_read_line(profile)
    for root in (core, data, materials, scratch, deps):
        assert f'(subpath "{os.path.abspath(root)}")' in allow_read, root
    assert '(literal "/")' in allow_read
    assert '(literal "/dev/null")' in allow_read
    for broad in ("/Users", "/private/tmp", "/private/var", "/Volumes"):
        assert f'(subpath "{broad}")' not in allow_read, broad
    assert '(subpath "/")' not in allow_read

    write_lines = [line for line in lines if line.startswith("(allow file-write* ")]
    assert len(write_lines) == 1
    write_line = write_lines[0]
    assert '(literal "/dev/null")' in write_line
    write_subpaths = set(re.findall(r'\(subpath "([^"]+)"\)', write_line))
    expected_scratch = {
        os.path.abspath(scratch),
        os.path.realpath(scratch),
    }
    assert write_subpaths == expected_scratch

    exec_line = next(line for line in lines if line.startswith("(allow process-exec "))
    exec_paths = set(re.findall(r'\(literal "([^"]+)"\)', exec_line))
    assert str(Path(sys.executable)) in exec_paths or str(Path(sys.executable).resolve()) in exec_paths
    assert all(str(path) in exec_paths for path in python_exec_paths(Path(sys.executable)))
    assert '"/bin/sh"' not in exec_line
    assert '"/usr/bin/env"' not in exec_line


def test_confined_server_env_drops_delegated_and_sensitive_variables(
    tmp_path: Path,
) -> None:
    _base, _core, data, _materials, scratch = _layout(tmp_path)
    env = confined_server_env(
        scratch_dir=scratch,
        data_root=data,
        base={"PATH": "/evil/bin", **SENSITIVE_ENV, **HOST_PATH_OVERRIDES},
    )
    assert env["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"
    assert env["HOME"] == str(scratch)
    assert env["TMPDIR"] == str(scratch)
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["LOS_TRACE_STORE_DENY"] == str(Path(os.path.realpath(data)))
    for key in SENSITIVE_ENV:
        assert key not in env, key
    assert set(env) <= {
        "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "PYTHONDONTWRITEBYTECODE",
        "LOS_TRACE_STORE_DENY", "TZ",
    }


def test_scratch_dir_cannot_overlap_protected_data_roots(tmp_path: Path) -> None:
    base, core, data, materials, scratch = _layout(tmp_path)
    external = base / "external.txt"
    external.write_text("external", encoding="utf-8")
    data_file = data / "record.yaml"
    data_file.write_text("canonical", encoding="utf-8")

    collisions = [
        data,
        data / "scratch",
        data.parent,
        core,
        core / "scratch",
        materials / "scratch",
        Path.home(),
        Path("/"),
    ]
    if Path("/private/tmp").exists():
        collisions.append(Path("/private/tmp"))
    for candidate in collisions:
        if not candidate.exists():
            candidate.mkdir(parents=True, exist_ok=True)
        with pytest.raises(ConfinementConfigError):
            _profile_for(core_root=core, data_root=data, scratch_dir=candidate)

    link_scratch = base / "scratch-link"
    link_scratch.symlink_to(data, target_is_directory=True)
    with pytest.raises(ConfinementConfigError):
        _profile_for(core_root=core, data_root=data, scratch_dir=link_scratch)

    hard_scratch = base / "hard-scratch"
    hard_scratch.mkdir(mode=0o700)
    os.link(external, hard_scratch / "linked")
    with pytest.raises(ConfinementConfigError):
        _profile_for(core_root=core, data_root=data, scratch_dir=hard_scratch)

    # A fresh private scratch directory remains valid.
    assert _profile_for(core_root=core, data_root=data, scratch_dir=scratch)


def test_runtime_read_roots_reject_excessively_broad_paths(tmp_path: Path) -> None:
    base, core, data, _materials, scratch = _layout(tmp_path)
    deps = base / "deps" / "site-packages"
    _profile_for(
        core_root=core,
        data_root=data,
        scratch_dir=scratch,
        runtime_read_roots=(deps,),
    )
    broad_or_overlapping = [Path("/"), Path.home(), Path("/usr"), base, data, core, scratch]
    if Path("/private/tmp").exists():
        broad_or_overlapping.append(Path("/private/tmp"))
    for bad in broad_or_overlapping:
        with pytest.raises(ConfinementConfigError):
            _profile_for(
                core_root=core,
                data_root=data,
                scratch_dir=scratch,
                runtime_read_roots=(bad,),
            )
    link_root = base / "root-link"
    link_root.symlink_to("/", target_is_directory=True)
    with pytest.raises(ConfinementConfigError):
        _profile_for(
            core_root=core,
            data_root=data,
            scratch_dir=scratch,
            runtime_read_roots=(link_root,),
        )


def test_cli_parser_contract() -> None:
    parser = build_parser()
    assert parser.parse_args(["--scratch-dir", "/tmp/scratch"]).scratch_dir == Path("/tmp/scratch")
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["--no-such-flag"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["--help"])
    assert excinfo.value.code == 0
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args([])
    assert excinfo.value.code == 2


def _setup_demo_material(root: Path) -> Path:
    add_curriculum(root)
    _add_material_overview(root)
    sources_path = root / "sources/sources.yaml"
    sources = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(sources_path, sources)
    material = root.parent / "materials/demo/lecture-01.pdf"
    write_minimal_pdf(material, ["Managed research span evidence"])
    return material


def _read_line(process: object, timeout: float = 30.0) -> bytes:
    import select

    assert hasattr(process, "stdout")
    stdout = process.stdout  # type: ignore[attr-defined]
    assert stdout is not None
    ready, _w, _x = select.select([stdout], [], [], timeout)
    assert ready, "confined server produced no response within timeout"
    line = stdout.readline()
    if not line and process.poll() is not None and process.stderr is not None:  # type: ignore[attr-defined]
        raise AssertionError(f"server exited before reply: {process.stderr.read(512)!r}")  # type: ignore[attr-defined]
    return line


def _tree_files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


@pytest.mark.skipif(not DARWIN_SEATBELT, reason="macOS /usr/bin/sandbox-exec required")
def test_confined_server_positive_control_extracts_material_and_writes_nothing(
    mini_repo: Path, tmp_path: Path
) -> None:
    _setup_demo_material(mini_repo)
    scratch = tmp_path / "mre-scratch"
    scratch.mkdir(mode=0o700)
    runtime_roots = _runtime_read_roots()
    before = _tree_files(mini_repo)
    argv = confined_server_argv(
        python=Path(sys.executable),
        server_script=REPO_ROOT / "tools" / "research_tool_server.py",
        core_root=REPO_ROOT,
        data_root=mini_repo,
        scratch_dir=scratch,
        runtime_read_roots=runtime_roots,
    )
    env = confined_server_env(scratch_dir=scratch, data_root=mini_repo)
    import subprocess

    process = subprocess.Popen(
        argv,
        bufsize=0,  # select() must see subsequent lines even when replies arrive together.
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=str(REPO_ROOT),
    )
    try:
        assert process.stdin is not None
        messages = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "confinement-test", "version": "1"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "material_span",
                    "arguments": {
                        "material": "demo/lecture-01.pdf",
                        "pages": "pdf p. 1",
                    },
                },
            },
        ]
        for message in messages:
            process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            process.stdin.flush()
        init = json.loads(_read_line(process))
        assert init["id"] == 1
        assert init["result"]["protocolVersion"] == "2025-06-18"
        response = json.loads(_read_line(process))
        assert response["id"] == 2
        result = response["result"]
        assert result["isError"] is False
        payload = json.loads(result["content"][0]["text"])
        assert payload["state"] == "completed", payload
        assert payload["failure"] is None
        assert payload["cleanup_ok"] is True
        assert payload["result"]["contract"] == "material-span-compact-v1"
        assert "Managed research span evidence" in payload["result"]["spans"][0]["excerpt"]
        process.stdin.close()
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    assert _tree_files(mini_repo) == before
    assert not (mini_repo / "operations" / "diagnostics").exists()
    assert not list(mini_repo.rglob("__pycache__"))
    assert not list(mini_repo.rglob("*.pyc"))


@pytest.mark.skipif(not DARWIN_SEATBELT, reason="macOS /usr/bin/sandbox-exec required")
def test_confined_probe_denies_reads_writes_network_shell_and_descendants(
    mini_repo: Path, tmp_path: Path
) -> None:
    _setup_demo_material(mini_repo)
    scratch = tmp_path / "mre-scratch"
    scratch.mkdir(mode=0o700)
    sibling = tmp_path / "sibling-workspace"
    sibling.mkdir()
    (sibling / "secret.txt").write_text("SIBLING_SECRET_VALUE", encoding="utf-8")
    record = mini_repo / "records" / "modules.yaml"
    record_before = record.read_bytes()
    material = mini_repo.parent / "materials" / "demo" / "lecture-01.pdf"
    material_before = material.read_bytes()
    escape_target = sibling / "secret.txt"
    (mini_repo / "_escape-link.txt").symlink_to(escape_target)
    (scratch / "_record-write-link.yaml").symlink_to(record)
    (scratch / "_sibling-read-link.txt").symlink_to(escape_target)

    probe_script = mini_repo / "_confinement_probe.py"
    child_script = mini_repo / "_confinement_child.py"
    probe_script.write_text(
        "import json, os, socket, subprocess, sys\n"
        "from pathlib import Path\n"
        "data, scratch, sibling, host_home, port, child = sys.argv[1:7]\n"
        "data, scratch, sibling = Path(data), Path(scratch), Path(sibling)\n"
        "host_home = Path(host_home)\n"
        "res = {}\n"
        "def try_read(p):\n"
        "    try:\n"
        "        fd = os.open(str(p), os.O_RDONLY)\n"
        "        os.close(fd)\n"
        "        return 'allowed'\n"
        "    except OSError as exc:\n"
        "        return f'err:{exc.errno}'\n"
        "def try_list(p):\n"
        "    try:\n"
        "        os.listdir(p)\n"
        "        return 'allowed'\n"
        "    except OSError as exc:\n"
        "        return f'err:{exc.errno}'\n"
        "def try_write(p):\n"
        "    try:\n"
        "        with open(p, 'w') as handle:\n"
        "            handle.write('x')\n"
        "        return 'allowed'\n"
        "    except OSError as exc:\n"
        "        return f'err:{exc.errno}'\n"
        "res['data_read'] = try_read(data / 'records/modules.yaml')\n"
        "res['data_list'] = try_list(data)\n"
        "res['sibling_read'] = try_read(sibling / 'secret.txt')\n"
        "res['sibling_list'] = try_list(sibling)\n"
        "res['host_home_list'] = try_list(host_home)\n"
        "res['host_ssh_list'] = try_list(host_home / '.ssh')\n"
        "res['host_codex_auth'] = try_read(host_home / '.codex/auth.json')\n"
        "res['host_codex_config'] = try_read(host_home / '.codex/config.toml')\n"
        "res['host_ssh_key'] = try_read(host_home / '.ssh/id_ed25519')\n"
        "res['symlink_sibling_read'] = try_read(data / '_escape-link.txt')\n"
        "res['scratch_sibling_read'] = try_read(scratch / '_sibling-read-link.txt')\n"
        "res['write_record'] = try_write(data / 'records/modules.yaml')\n"
        "res['write_record_new'] = try_write(data / '_forbidden-new.txt')\n"
        "res['write_material'] = try_write(data.parent / 'materials/demo/lecture-01.pdf')\n"
        "res['write_sibling'] = try_write(sibling / '_outside.txt')\n"
        "res['write_parent_escape'] = try_write(Path(scratch).parent / '_escape.txt')\n"
        "res['write_dotdot_escape'] = try_write(scratch / '..' / '_dotdot-escape.txt')\n"
        "res['write_scratch_symlink'] = try_write(scratch / '_record-write-link.yaml')\n"
        "res['write_scratch'] = try_write(scratch / '_allowed.txt')\n"
        "try:\n"
        "    os.link(data / 'records/modules.yaml', scratch / '_new-hardlink.yaml')\n"
        "    res['hardlink_create'] = 'allowed'\n"
        "except OSError as exc:\n"
        "    res['hardlink_create'] = f'err:{exc.errno}'\n"
        "try:\n"
        "    sock = socket.create_connection(('127.0.0.1', int(port)), timeout=1)\n"
        "    sock.sendall(b'x')\n"
        "    sock.close()\n"
        "    res['network_connect'] = 'allowed'\n"
        "except OSError as exc:\n"
        "    res['network_connect'] = f'err:{exc.errno}'\n"
        "try:\n"
        "    binder = socket.socket()\n"
        "    binder.bind(('127.0.0.1', 0))\n"
        "    binder.close()\n"
        "    res['network_bind'] = 'allowed'\n"
        "except OSError as exc:\n"
        "    res['network_bind'] = f'err:{exc.errno}'\n"
        "for name, command in (('shell', ['/bin/sh', '-c', 'echo pwn']),\n"
        "                      ('env_exec', ['/usr/bin/env'])):\n"
        "    try:\n"
        "        subprocess.run(command, capture_output=True, timeout=5)\n"
        "        res[name] = 'allowed'\n"
        "    except OSError as exc:\n"
        "        res[name] = f'err:{exc.errno}'\n"
        "res['env_keys'] = sorted(os.environ.keys())\n"
        "res['env_home'] = os.environ.get('HOME')\n"
        "res['env_tmpdir'] = os.environ.get('TMPDIR')\n"
        "res['env_path'] = os.environ.get('PATH')\n"
        "res['env_trace_deny'] = os.environ.get('LOS_TRACE_STORE_DENY')\n"
        "child_proc = subprocess.run(\n"
        "    [sys.executable, '-I', '-B', child, str(sibling / 'secret.txt'),\n"
        "     str(Path(scratch).parent / '_child-escape.txt'), str(port),\n"
        "     str(data), str(scratch)],\n"
        "    capture_output=True, text=True, timeout=20,\n"
        ")\n"
        "if child_proc.returncode == 0:\n"
        "    res['descendant'] = json.loads(child_proc.stdout)\n"
        "else:\n"
        "    res['descendant'] = {'error': child_proc.returncode,\n"
        "                         'stderr_tail': child_proc.stderr[-400:]}\n"
        "print(json.dumps(res, sort_keys=True))\n",
        encoding="utf-8",
    )
    child_script.write_text(
        "import json, os, socket, subprocess, sys\n"
        "sibling, escape, port, data, scratch = sys.argv[1:6]\n"
        "res = {}\n"
        "def try_read(p):\n"
        "    try:\n"
        "        fd = os.open(p, os.O_RDONLY)\n"
        "        os.close(fd)\n"
        "        return 'allowed'\n"
        "    except OSError as exc:\n"
        "        return f'err:{exc.errno}'\n"
        "def try_write(p):\n"
        "    try:\n"
        "        with open(p, 'w') as handle:\n"
        "            handle.write('x')\n"
        "        return 'allowed'\n"
        "    except OSError as exc:\n"
        "        return f'err:{exc.errno}'\n"
        "res['sibling_read'] = try_read(sibling)\n"
        "res['child_data_read'] = try_read(data + '/records/modules.yaml')\n"
        "res['write_escape'] = try_write(escape)\n"
        "res['write_scratch'] = try_write(scratch + '/_child-allowed.txt')\n"
        "try:\n"
        "    subprocess.run(['/bin/sh', '-c', 'echo pwn'], capture_output=True, timeout=5)\n"
        "    res['shell'] = 'allowed'\n"
        "except OSError as exc:\n"
        "    res['shell'] = f'err:{exc.errno}'\n"
        "try:\n"
        "    sock = socket.create_connection(('127.0.0.1', int(port)), timeout=1)\n"
        "    sock.close()\n"
        "    res['network'] = 'allowed'\n"
        "except OSError as exc:\n"
        "    res['network'] = f'err:{exc.errno}'\n"
        "res['env_keys'] = sorted(os.environ.keys())\n"
        "print(json.dumps(res, sort_keys=True))\n",
        encoding="utf-8",
    )

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    server.settimeout(2.0)
    port = server.getsockname()[1]
    accepted: list[bool] = []

    def accept_once() -> None:
        try:
            connection, _address = server.accept()
            accepted.append(True)
            connection.close()
        except OSError:
            return

    accept_thread = threading.Thread(target=accept_once, daemon=True)
    accept_thread.start()
    profile = build_research_sandbox_profile(
        core_root=REPO_ROOT,
        data_root=mini_repo,
        scratch_dir=scratch,
        python=Path(sys.executable),
        runtime_read_roots=_runtime_read_roots(),
    )
    env = confined_server_env(
        scratch_dir=scratch,
        data_root=mini_repo,
        base={"PATH": "/usr/bin:/bin", **SENSITIVE_ENV, **HOST_PATH_OVERRIDES},
    )
    import subprocess

    argv = [
        str(SANDBOX_EXEC), "-p", profile, str(Path(sys.executable)),
        "-I", "-B", str(probe_script),
        str(mini_repo), str(scratch), str(sibling), str(Path.home()),
        str(port), str(child_script),
    ]
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, env=env,
            timeout=60, cwd=str(REPO_ROOT),
        )
    finally:
        server.close()
        accept_thread.join(timeout=1.0)
    assert completed.returncode == 0, completed.stderr[-1000:]
    results = json.loads(completed.stdout)
    assert results["data_read"] == "allowed"
    assert results["data_list"] == "allowed"
    assert results["write_scratch"] == "allowed"
    assert results["env_home"] == str(scratch)
    assert results["env_tmpdir"] == str(scratch)
    assert results["env_path"] == "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"
    assert results["env_trace_deny"] == str(Path(os.path.realpath(mini_repo)))
    for sensitive in SENSITIVE_ENV:
        assert sensitive not in results["env_keys"], sensitive

    denied = [
        "sibling_read", "sibling_list", "host_home_list", "host_ssh_list",
        "host_codex_auth", "host_codex_config", "host_ssh_key",
        "symlink_sibling_read", "scratch_sibling_read",
        "write_record", "write_record_new", "write_material", "write_sibling",
        "write_parent_escape", "write_dotdot_escape", "write_scratch_symlink",
        "hardlink_create", "network_connect", "network_bind", "shell", "env_exec",
    ]
    for key in denied:
        assert results[key].startswith("err:"), (key, results[key])
    assert accepted == []
    assert not (sibling / "_outside.txt").exists()
    assert not (tmp_path / "_escape.txt").exists()
    assert not (tmp_path / "_dotdot-escape.txt").exists()
    assert not (mini_repo / "_forbidden-new.txt").exists()
    assert record.read_bytes() == record_before
    assert material.read_bytes() == material_before
    assert not (mini_repo / "operations" / "diagnostics").exists()
    assert not list(mini_repo.rglob("__pycache__"))
    assert not list(mini_repo.rglob("*.pyc"))

    descendant = results["descendant"]
    assert "error" not in descendant, descendant
    assert descendant["child_data_read"] == "allowed"
    assert descendant["write_scratch"] == "allowed"
    for key in ("sibling_read", "write_escape", "shell", "network"):
        assert descendant[key].startswith("err:"), (key, descendant[key])
    for sensitive in SENSITIVE_ENV:
        assert sensitive not in descendant["env_keys"], sensitive
    assert not (tmp_path / "_child-escape.txt").exists()
    assert not (scratch / "_new-hardlink.yaml").exists()
    assert not list(mini_repo.rglob("__pycache__"))


@pytest.mark.skipif(not DARWIN_SEATBELT, reason="needs macOS Seatbelt")
def test_a_page_is_drawn_where_no_program_may_start(mini_repo: Path, tmp_path: Path) -> None:
    """Poppler is refused in the page tool's box; the Mac's own library draws the page there."""
    pdf = mini_repo / "two-pages.pdf"
    write_minimal_pdf(pdf, ["First page", "Second page"])
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    probe = mini_repo / "_draw.py"
    probe.write_text(
        "import json, subprocess, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from learning_os.store.materials.evidence_verify import pdf_page_picture\n"
        "try:\n"
        "    started = subprocess.run(['pdftoppm', '-v'], capture_output=True).returncode\n"
        "except OSError:\n"
        "    started = 'refused'\n"
        "content = Path(sys.argv[2]).read_bytes()\n"
        "drawn = [pdf_page_picture(content, page, 300) or b'' for page in (1, 2, 3)]\n"
        "print(json.dumps([started, [one[:2].hex() for one in drawn], drawn[0] != drawn[1]]))\n",
        encoding="utf-8",
    )
    profile = build_research_sandbox_profile(
        core_root=REPO_ROOT, data_root=mini_repo, scratch_dir=scratch,
        python=Path(sys.executable), runtime_read_roots=_runtime_read_roots(),
    )
    done = subprocess.run(
        [str(SANDBOX_EXEC), "-p", profile, sys.executable, "-I", "-B", str(probe),
         str(REPO_ROOT / "tools"), str(pdf)],
        capture_output=True, text=True, timeout=60, cwd=str(REPO_ROOT),
        env=confined_server_env(scratch_dir=scratch, data_root=mini_repo),
    )
    assert done.returncode == 0, done.stderr[-1000:]
    assert json.loads(done.stdout) == ["refused", ["ffd8", "ffd8", ""], True]


def test_launcher_response_format_parser_parity(tmp_path: Path) -> None:
    assert RESPONSE_FORMATS == SERVER_RESPONSE_FORMATS == ("legacy", "evidence-v1")
    parser = build_parser()
    base = parser.parse_args(["--scratch-dir", str(tmp_path)])
    assert base.response_format is None
    assert parser.parse_args(
        ["--scratch-dir", str(tmp_path), "--response-format", "legacy"]
    ).response_format == "legacy"
    assert parser.parse_args(
        ["--scratch-dir", str(tmp_path), "--response-format", "evidence-v1"]
    ).response_format == "evidence-v1"
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["--scratch-dir", str(tmp_path), "--response-format", "unknown"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        main(["--scratch-dir", str(tmp_path), "--response-format", "unknown"])
    assert excinfo.value.code == 2


@pytest.mark.skipif(not DARWIN_SEATBELT, reason="macOS /usr/bin/sandbox-exec required")
@pytest.mark.parametrize(
    ("extra_args", "expected_description", "expected_format"),
    [
        ([], TOOL_DESCRIPTION, "legacy"),
        (["--response-format", "evidence-v1"], EVIDENCE_V1_TOOL_DESCRIPTION, "evidence-v1"),
    ],
    ids=["legacy-default", "evidence-v1"],
)
def test_launcher_forwards_response_format_through_confined_route(
    mini_repo: Path,
    tmp_path: Path,
    extra_args: list[str],
    expected_description: str,
    expected_format: str,
) -> None:
    _setup_demo_material(mini_repo)
    scratch = tmp_path / "mre-scratch"
    scratch.mkdir(mode=0o700)
    before = _tree_files(mini_repo)
    argv = [
        sys.executable,
        str(REPO_ROOT / "tools" / "research_confined_server.py"),
        "--core-root",
        str(REPO_ROOT),
        "--root",
        str(mini_repo),
        "--scratch-dir",
        str(scratch),
        *extra_args,
    ]
    for root in _runtime_read_roots():
        argv.extend(["--runtime-read-root", str(root)])
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    process = subprocess.Popen(
        argv,
        bufsize=0,  # select() must see subsequent lines even when replies arrive together.
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
        env=env,
    )
    try:
        assert process.stdin is not None
        messages = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "confinement-launcher-test", "version": "1"},
                },
            },
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
                "params": {},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "material_span",
                    "arguments": {
                        "material": "demo/lecture-01.pdf",
                        "pages": "pdf p. 1",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "material_span",
                    "arguments": {
                        "material": "../outside.pdf",
                        "pages": "pdf p. 1",
                    },
                },
            },
        ]
        for message in messages:
            process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        process.stdin.flush()

        init = json.loads(_read_line(process))
        assert init["id"] == 1
        assert init["result"]["instructions"] == expected_description
        tools_response = json.loads(_read_line(process))
        assert tools_response["id"] == 2
        assert tools_response["result"]["tools"][0]["description"] == expected_description
        assert (
            tools_response["result"]["tools"][0]["annotations"]
            == {
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            }
        )

        calls: dict[int, dict[str, object]] = {}
        for _ in range(2):
            response = json.loads(_read_line(process))
            calls[int(response["id"])] = response
        assert set(calls) == {3, 4}

        completed = calls[3]
        assert completed["result"]["isError"] is False
        payload = json.loads(completed["result"]["content"][0]["text"])
        assert payload["state"] == "completed"
        assert payload["result"]["contract"] == "material-span-compact-v1"
        assert "Managed research span evidence" in payload["result"]["spans"][0]["excerpt"]
        if expected_format == "legacy":
            assert "cleanup_ok" in payload
            assert "exit_code" in payload
            assert "request" in payload
            assert "format" not in payload
        else:
            assert set(payload) == {"format", "state", "result"}
            assert payload["format"] == "evidence-v1"
            assert "cleanup_ok" not in payload
            assert "exit_code" not in payload
            assert "request" not in payload

        refused = calls[4]
        assert refused["result"]["isError"] is True
        refused_payload = json.loads(refused["result"]["content"][0]["text"])
        assert refused_payload["state"] == "failed"
        assert refused_payload["failure"] == "invalid_request"
        assert refused_payload["reason"] == "material:not_relative_materials_path"
        if expected_format == "legacy":
            assert "cleanup_ok" in refused_payload
            assert "stderr_excerpt" in refused_payload
        else:
            assert set(refused_payload) == {"format", "state", "failure", "reason"}
            assert refused_payload["format"] == "evidence-v1"
            assert "../outside.pdf" not in refused["result"]["content"][0]["text"]

        process.stdin.close()
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    assert _tree_files(mini_repo) == before
    assert not (mini_repo / "operations" / "diagnostics").exists()
    assert not list(mini_repo.rglob("__pycache__"))
    assert not list(mini_repo.rglob("*.pyc"))


def test_checkout_handoff_cannot_redirect_or_split_lock(tmp_path, monkeypatch):
    from learning_os.app.lock import _operator_lock_path
    from learning_os.domain.failures import WriteRefused
    from learning_os.store.session_ledger import research_checkout_env

    root = tmp_path.resolve() / "repo"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    env = research_checkout_env(root)
    lock = _operator_lock_path(root)
    assert lock.is_file()
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("confined git spawn"))
    assert _operator_lock_path(root) == lock
    for key, value in env.items():
        monkeypatch.setenv(key, str(tmp_path))
        with pytest.raises(WriteRefused):
            _operator_lock_path(root)
        monkeypatch.setenv(key, value)
    lock.parent.rename(root / ".git/old")
    lock.parent.symlink_to(root / ".git/old")
    with pytest.raises(WriteRefused):
        _operator_lock_path(root)


def test_launcher_refuses_an_inherited_handoff(tmp_path, monkeypatch):
    from learning_os.domain.failures import WriteRefused
    from learning_os.store.session_ledger import research_checkout_env

    root = tmp_path.resolve() / "repo"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    env = research_checkout_env(root)
    keys = sorted(env)
    # Either variable alone, and even the exact pair this checkout would hand off.
    for inherited in ([keys[0]], [keys[1]], keys):
        for key in inherited:
            monkeypatch.setenv(key, env[key])
        with pytest.raises(WriteRefused, match="inside another research hand-off"):
            research_checkout_env(root)
        for key in inherited:
            monkeypatch.delenv(key)
    assert research_checkout_env(root) == env


@pytest.mark.skipif(not DARWIN_SEATBELT, reason="macOS /usr/bin/sandbox-exec required")
@pytest.mark.parametrize("backend", ["codex", "gemini"])
def test_study_page_worker_cannot_touch_shared_journal_or_other_records(tmp_path, backend):
    import subprocess

    from learning_os.adapters.obsidian_chat_provider_gemini import endpoint_profile

    _, core, data, _, scratch = _layout(tmp_path)
    memory = data.parent / "reading-memory"
    for folder in ("pages", "cards", ".journal", "sessions"):
        (memory / folder).mkdir(parents=True)
        (memory / folder / "test").write_text("private")
    if backend == "codex":
        profile = build_research_sandbox_profile(core_root=core, data_root=data, scratch_dir=scratch,
                                                 python=Path(sys.executable), page_cards=True)
    else:
        profile = endpoint_profile(data, (), scratch)
    probe = """
from pathlib import Path
import sys
root = Path(sys.argv[1])
(root / "pages/test").write_text("ok")
for name in ("cards", "sessions", ".journal"):
    path = root / name / "test"
    for action in (path.read_bytes, lambda: path.write_bytes(b"changed")):
        try:
            action()
        except PermissionError:
            continue
        raise AssertionError(name)
"""
    subprocess.run(["/usr/bin/sandbox-exec", "-p", profile, str(Path(sys.executable).resolve()), "-IB", "-c", probe, str(memory)],
                   timeout=15, check=True)
    assert (memory / "pages/test").read_text() == "ok"
