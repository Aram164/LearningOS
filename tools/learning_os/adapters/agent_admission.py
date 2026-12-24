"""Dynamic admission of an updated agent program after its confinement proof passes.

A version in the code's verified list is admitted as today. An unknown version
starts exactly the protection tests for its company once, handing the program
the chat found through the test's own binary variable, and reads the JUnit
result strictly: every expected test must run and pass, and a skip or an empty
collection counts as a failure. A pass writes a private cache entry under
``~/.config/learningos/admitted-agents.json`` (0600) bound to the program bytes,
the test files, the module that builds the fence, and the macOS version. The
entry counts only while all of those remain unchanged; a wrong mode, wrong
owner or hand-edited file counts as missing and triggers a fresh proof.

Codex page evidence has its own stricter half: a new Codex version receives the
page-proof activation only when the strict evidence test also passes on it.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import platform
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

from learning_os.store.strict_json import loads_strict

CORE_ROOT = Path(__file__).resolve().parents[3]
CACHE_RELATIVE = Path(".config/learningos/admitted-agents.json")
CACHE_SCHEMA_VERSION = 1
CACHE_MODE = 0o600
CACHE_MAX_BYTES = 256 * 1024
JUNIT_MAX_BYTES = 2 * 1024 * 1024
CHECK_TIMEOUT_S = 120.0
CODEX_EVIDENCE_NODE = (
    "tests/test_obsidian_chat_evidence.py::test_runtime_witness_real_codex_launcher_and_collector"
)
CODEX_EVIDENCE_ENV = "LOS_ADMIT_CODEX_EVIDENCE"
_REASON_FAILED = "a protection test failed"
_REASON_SKIPPED = "a protection test was skipped"
_REASON_NONE = "no protection test ran"
_REASON_TIMEOUT = "the check took longer than two minutes"
_REASON_CHANGED = "the program or protection files changed during the check"
_REASON_DEPENDENCY = "a required protection dependency is unavailable"
_RECORD_FIELDS = frozenset({
    "company", "version", "program_sha256", "test_files", "fence_files",
    "macos_version", "admitted_at", "codex_evidence", "checksum",
})


@dataclass(frozen=True)
class ProofSpec:
    """The exact protection proof for one agent company."""

    company: str
    program: str
    binary_env: str
    tests: tuple[str, ...]
    fence_files: tuple[str, ...]
    #: Every testcase name the proof must run and pass; empty means fail closed.
    expected_tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class AdmissionOutcome:
    """Result of one admission check; ``checked`` is false when the cache answered."""

    admitted: bool
    reason: str | None
    checked: bool
    codex_evidence: bool | None


PROOFS: dict[str, ProofSpec] = {
    "codex": ProofSpec(
        company="codex",
        program="Codex",
        binary_env="LEARNINGOS_CODEX_BIN",
        tests=(
            "tests/test_obsidian_chat_security.py::test_d14_codex_sandbox_effect_denies_tmp_and_network_allows_roots",
            "tests/test_obsidian_chat_research.py::test_codex_sandbox_research_view_confinement",
            "tests/test_obsidian_chat_research.py::test_codex_sandbox_git_repo_and_semantic_fallback",
            CODEX_EVIDENCE_NODE,
        ),
        fence_files=("tools/learning_os/adapters/obsidian_chat_provider.py",),
        expected_tests=(
            "test_d14_codex_sandbox_effect_denies_tmp_and_network_allows_roots",
            "test_codex_sandbox_research_view_confinement",
            "test_codex_sandbox_git_repo_and_semantic_fallback",
            "test_runtime_witness_real_codex_launcher_and_collector",
        ),
    ),
    "claude": ProofSpec(
        company="claude",
        program="Claude",
        binary_env="LEARNINGOS_CLAUDE_BIN",
        tests=("tests/test_obsidian_chat_claude_sandbox.py",),
        fence_files=("tools/learning_os/adapters/obsidian_chat_provider_claude.py",),
        expected_tests=(
            "test_claude_sandbox_effect_on_the_installed_build",
            "test_claude_sandbox_reads_research_view_behind_var_symlink",
            "test_study_prompt_on_first_turn_and_resume",
            "test_controller_delivers_claude_scope_and_preflight_on_first_turn_and_resume",
            "test_real_cli_refusal_reports_one_line_and_keeps_failed_usage",
            "test_real_cli_rejection_gives_local_recovery_only",
        ),
    ),
    "gemini": ProofSpec(
        company="gemini",
        program="Gemini",
        binary_env="LEARNINGOS_GEMINI_BIN",
        tests=("tests/test_obsidian_chat_gemini_sandbox.py",),
        fence_files=("tools/learning_os/adapters/obsidian_chat_provider_gemini.py",),
        expected_tests=(
            "test_real_agy_forbidden_tools_rejected_and_fail_closed",
            "test_real_agy_seatbelt_read_and_cross_scratch_resume",
            "test_real_agy_error_modes_and_missing_conversation",
        ),
    ),
}


def admission_path() -> Path:
    """The one private file that remembers admitted agent versions."""
    return Path.home() / ".config" / "learningos" / "admitted-agents.json"


def macos_version() -> str:
    """The macOS product version, or a platform string on an unsupported host."""
    return platform.mac_ver()[0] or platform.platform(terse=True)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return None


def _resolve(path_text: str, root: Path) -> Path:
    path = Path(path_text)
    return path if path.is_absolute() else root / path


def _module_paths(module: str, root: Path) -> list[Path]:
    """Local files a dotted module name can denote, newest tools/tests first."""
    if not module or module.startswith("."):
        return []
    candidates: list[Path] = []
    if module == "learning_os" or module.startswith("learning_os."):
        bases = [root / "tools"]
    else:
        bases = [root / "tests", root / "tools"]
    rel = Path(*module.split("."))
    for base in bases:
        module_file = (base / rel).with_suffix(".py")
        if module_file.exists() or module_file.is_symlink():
            candidates.append(module_file)
        init = base / rel / "__init__.py"
        if init.exists() or init.is_symlink():
            candidates.append(init)
    return candidates


def _relative_package(module_path: Path, root: Path) -> list[str]:
    for base_name in ("tools", "tests"):
        base = root / base_name
        try:
            rel = module_path.resolve().relative_to(base.resolve())
        except (OSError, ValueError):
            continue
        parts = list(rel.with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        else:
            parts = parts[:-1]
        if base_name == "tools":
            return ["tools", *parts]
        return ["tests", *parts]
    return []


def _imports_of(path: Path, root: Path) -> set[Path] | None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return None
    package_context = _relative_package(path, root)
    found: set[Path] = set()

    def add_module(module: str, *, required: bool) -> bool:
        if not module:
            return True
        resolved = _module_paths(module, root)
        if required and not resolved:
            return False
        for module_path in resolved:
            if module_path.is_symlink() or not module_path.is_file():
                return False
            found.add(module_path)
        return True

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not add_module(alias.name, required=alias.name == "learning_os" or alias.name.startswith("learning_os.")):
                    return None
        elif isinstance(node, ast.ImportFrom):
            level = node.level or 0
            module = node.module or ""
            if level:
                if not package_context:
                    return None
                drop = level - 1
                base = package_context[: max(0, len(package_context) - drop)]
                if base and base[0] in {"tools", "tests"}:
                    base = base[1:]
                prefix = ".".join(base)
                module = ".".join(part for part in (prefix, module) if part)
            if not add_module(module, required=module == "learning_os" or module.startswith("learning_os.")):
                return None
            for alias in node.names:
                if alias.name != "*":
                    member = f"{module}.{alias.name}" if module else alias.name
                    if not add_module(member, required=False):
                        return None
    return found


def _dependency_files(seeds: Iterable[Path], root: Path) -> list[Path] | None:
    """The seeds plus every transitively imported local Python file; None if a dependency is unavailable."""
    resolved_root = root.resolve()
    seen: set[Path] = set()
    queue: deque[Path] = deque()
    for seed in seeds:
        if seed.is_symlink() or not seed.is_file():
            return None
        canonical = seed.resolve()
        if canonical not in seen:
            seen.add(canonical)
            queue.append(canonical)
    while queue:
        current = queue.popleft()
        if current.suffix != ".py":
            continue
        dependencies = _imports_of(current, resolved_root)
        if dependencies is None:
            return None
        for dependency in dependencies:
            canonical = dependency.resolve()
            if canonical not in seen:
                seen.add(canonical)
                queue.append(canonical)
    return sorted(seen)


def _file_fingerprints(paths: tuple[str, ...], root: Path) -> dict[str, str] | None:
    ext = os.path.abspath(root)
    seeds: list[Path] = []
    for raw in paths:
        path_text = raw.split("::", 1)[0]
        seeds.append(_resolve(path_text, root))
    closure = _dependency_files(seeds, root)
    if closure is None:
        return None
    mapping: dict[str, str] = {}
    for path in closure:
        try:
            key = path.relative_to(Path(ext).resolve()).as_posix()
        except ValueError:
            key = str(path)
        digest = _sha256_file(path)
        if digest is None:
            return None
        mapping[key] = digest
    return dict(sorted(mapping.items()))


def _identity(
    spec: ProofSpec, binary: str, root: Path,
) -> dict[str, object] | None:
    program = Path(os.path.realpath(binary))
    program_sha = _sha256_file(program)
    if program_sha is None:
        return None
    test_seeds = (*spec.tests, "tests/conftest.py", "pyproject.toml")
    tests = _file_fingerprints(test_seeds, root)
    fence = _file_fingerprints(spec.fence_files, root)
    if tests is None or fence is None:
        return None
    return {
        "company": spec.company,
        "program_sha256": program_sha,
        "test_files": tests,
        "fence_files": fence,
        "macos_version": macos_version(),
    }


def _record_checksum(record: dict[str, object]) -> str:
    body = {key: value for key, value in record.items() if key != "checksum"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return _sha256_bytes(raw)


def _dump_cache(data: dict[str, object]) -> str:
    return json.dumps(data, sort_keys=True, indent=1, ensure_ascii=False) + "\n"


def _valid_record(record: object) -> bool:
    if not isinstance(record, dict) or set(record) != _RECORD_FIELDS:
        return False
    company = record.get("company")
    version = record.get("version")
    program = record.get("program_sha256")
    mac = record.get("macos_version")
    admitted = record.get("admitted_at")
    evidence = record.get("codex_evidence")
    if not all(isinstance(value, str) and value for value in (company, version, program, mac, admitted)):
        return False
    if type(evidence) is not bool:
        return False
    for mapping_name in ("test_files", "fence_files"):
        mapping = record.get(mapping_name)
        if not isinstance(mapping, dict) or not mapping:
            return False
        if any(
            not isinstance(key, str) or not key or not isinstance(value, str) or not value
            for key, value in mapping.items()
        ):
            return False
    checksum = record.get("checksum")
    return isinstance(checksum, str) and checksum == _record_checksum(record)


def _load_cache(path: Path) -> dict[str, dict[str, object]]:
    """Read the private cache; wrong rights, symlinks or handedited bytes mean empty."""
    try:
        info = os.lstat(path)
    except OSError:
        return {}
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != CACHE_MODE
        or info.st_size > CACHE_MAX_BYTES
    ):
        return {}
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        data: object = loads_strict(text)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict) or set(data) != {"schema_version", "entries"}:
        return {}
    if data.get("schema_version") != CACHE_SCHEMA_VERSION or not isinstance(data.get("entries"), dict):
        return {}
    # The writer always produces this canonical form; hand editing fails here.
    if text != _dump_cache(data):
        return {}
    entries: dict[str, dict[str, object]] = {}
    for key, record in data["entries"].items():
        if not isinstance(key, str) or not _valid_record(record):
            return {}
        company = str(record["company"])
        version = str(record["version"])
        if key != f"{company}:{version}":
            return {}
        entries[key] = dict(record)
    return entries


def _write_cache(entries: dict[str, dict[str, object]]) -> None:
    path = admission_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    for component in (path, *path.parents):
        if component == component.parent:
            break
        if len(component.parts) == 2 and component.parts[1] in {"tmp", "var", "etc"}:
            continue
        if component.is_symlink():
            raise ValueError(f"refusing to write the admission cache through a symlink: {component}")
    payload = _dump_cache({"schema_version": CACHE_SCHEMA_VERSION, "entries": entries}).encode("utf-8")
    fd, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, CACHE_MODE)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
        except OSError:
            directory_fd = -1
        if directory_fd >= 0:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def _entry_matches(
    record: dict[str, object] | None,
    spec: ProofSpec,
    binary: str,
    version: str,
    root: Path,
) -> bool:
    if record is None or not _valid_record(record):
        return False
    if record.get("company") != spec.company or record.get("version") != version:
        return False
    identity = _identity(spec, binary, root)
    if identity is None:
        return False
    return all(record.get(key) == identity[key] for key in identity)


def is_admitted(
    company: str,
    binary: str,
    version: str,
    *,
    root: Path | None = None,
    spec: ProofSpec | None = None,
) -> bool:
    """Whether a valid, unchanged admission entry exists for this program and version."""
    resolved_spec = spec or PROOFS.get(company)
    if resolved_spec is None:
        return False
    entries = _load_cache(admission_path())
    record = entries.get(f"{company}:{version}")
    return _entry_matches(record, resolved_spec, binary, version, root or CORE_ROOT)


def is_evidence_admitted(
    company: str,
    binary: str,
    version: str,
    *,
    root: Path | None = None,
    spec: ProofSpec | None = None,
) -> bool:
    """Whether the cache also records the stricter Codex page-evidence proof."""
    if company != "codex":
        return False
    resolved_spec = spec or PROOFS.get(company)
    if resolved_spec is None:
        return False
    entries = _load_cache(admission_path())
    record = entries.get(f"{company}:{version}")
    if not _entry_matches(record, resolved_spec, binary, version, root or CORE_ROOT):
        return False
    return record is not None and record.get("codex_evidence") is True


def _parse_junit(path: Path, spec: ProofSpec) -> tuple[bool, str]:
    expected_manifest = tuple(spec.expected_tests)
    if not expected_manifest:
        return False, _REASON_NONE
    try:
        if path.is_symlink() or not path.is_file():
            return False, _REASON_NONE
        if path.stat().st_size > JUNIT_MAX_BYTES:
            return False, _REASON_FAILED
        root = ElementTree.parse(path).getroot()
    except (OSError, ElementTree.ParseError):
        return False, _REASON_NONE
    cases = list(root.iter("testcase"))
    if not cases:
        return False, _REASON_NONE
    if any(case.find("skipped") is not None for case in cases):
        return False, _REASON_SKIPPED
    if any(case.find("failure") is not None or case.find("error") is not None for case in cases):
        return False, _REASON_FAILED
    names = [str(case.get("name") or "") for case in cases]
    if len(names) != len(expected_manifest) or set(names) != set(expected_manifest):
        return False, _REASON_NONE
    return True, ""


def _run_pytest(
    root: Path,
    spec: ProofSpec,
    binary: str,
    tests: tuple[str, ...],
    *,
    timeout_s: float,
    env_extra: dict[str, str] | None = None,
) -> tuple[bool, str]:
    directory = Path(tempfile.mkdtemp(prefix="los-agent-admission-"))
    junit = directory / "junit.xml"
    python = root / ".venv/bin/python"
    interpreter = python if python.is_file() else Path(sys.executable)
    command = [
        str(interpreter), "-B", "-m", "pytest", "-p", "no:cacheprovider",
        "-o", "addopts=", *tests, f"--junitxml={junit}",
    ]
    allowed_env = {
        "HOME", "PATH", "TMPDIR", "TEMP", "TMP", "USER", "LOGNAME", "LANG",
        "LC_ALL", "LC_CTYPE", "TERM", "SHELL", "SYSTEMROOT", "WINDIR",
    }
    env = {key: value for key, value in os.environ.items() if key in allowed_env}
    env[spec.binary_env] = str(Path(binary).resolve())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if env_extra:
        env.update(env_extra)
    timed_out = False
    returncode: int | None = None
    try:
        process = subprocess.Popen(
            command,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            returncode = process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if timed_out:
            return False, _REASON_TIMEOUT
        passed, reason = _parse_junit(junit, spec)
        if not passed:
            return False, reason
        if returncode != 0:
            return False, _REASON_FAILED
        return True, ""
    finally:
        try:
            for child in sorted(directory.glob("*")):
                child.unlink(missing_ok=True)
            directory.rmdir()
        except OSError:
            pass


def _run_codex_evidence_proof(
    root: Path,
    spec: ProofSpec,
    binary: str,
    *,
    timeout_s: float,
) -> bool:
    if CODEX_EVIDENCE_NODE not in spec.tests:
        return False
    strict_spec = ProofSpec(
        company=spec.company,
        program=spec.program,
        binary_env=spec.binary_env,
        tests=(CODEX_EVIDENCE_NODE,),
        fence_files=spec.fence_files,
        expected_tests=(CODEX_EVIDENCE_NODE.split("::")[-1],),
    )
    passed, _reason = _run_pytest(
        root,
        strict_spec,
        binary,
        (CODEX_EVIDENCE_NODE,),
        timeout_s=timeout_s,
        env_extra={CODEX_EVIDENCE_ENV: "1"},
    )
    return passed


def admit(
    company: str,
    binary: str,
    version: str,
    *,
    root: Path | None = None,
    spec: ProofSpec | None = None,
    timeout_s: float = CHECK_TIMEOUT_S,
    on_checking: Callable[[], None] | None = None,
) -> AdmissionOutcome:
    """Return an admitted outcome, running the exact proof once when needed."""
    resolved_root = root or CORE_ROOT
    resolved_spec = spec or PROOFS.get(company)
    if resolved_spec is None:
        return AdmissionOutcome(False, _REASON_FAILED, False, None)
    entries = _load_cache(admission_path())
    record = entries.get(f"{company}:{version}")
    if _entry_matches(record, resolved_spec, binary, version, resolved_root):
        evidence = bool(record.get("codex_evidence")) if company == "codex" and record else None
        return AdmissionOutcome(True, None, False, evidence)
    started = time.monotonic()
    identity_before = _identity(resolved_spec, binary, resolved_root)
    if identity_before is None:
        if on_checking is not None:
            on_checking()
        return AdmissionOutcome(False, _REASON_DEPENDENCY, True, None)
    if on_checking is not None:
        on_checking()
    passed, reason = _run_pytest(
        resolved_root,
        resolved_spec,
        binary,
        resolved_spec.tests,
        timeout_s=timeout_s,
    )
    if not passed:
        return AdmissionOutcome(False, reason, True, None)
    if _identity(resolved_spec, binary, resolved_root) != identity_before:
        return AdmissionOutcome(False, _REASON_CHANGED, True, None)
    evidence_value = False
    if company == "codex":
        remaining = time.monotonic() + timeout_s - started
        if remaining <= 0:
            return AdmissionOutcome(False, _REASON_TIMEOUT, True, None)
        evidence_value = _run_codex_evidence_proof(
            resolved_root, resolved_spec, binary, timeout_s=remaining,
        )
        if _identity(resolved_spec, binary, resolved_root) != identity_before:
            return AdmissionOutcome(False, _REASON_CHANGED, True, None)
    entry: dict[str, object] = {
        **identity_before,
        "version": version,
        "admitted_at": datetime.now().astimezone().date().isoformat(),
        "codex_evidence": evidence_value,
    }
    entry["checksum"] = _record_checksum(entry)
    entries[f"{company}:{version}"] = entry
    _write_cache(entries)
    return AdmissionOutcome(True, None, True, evidence_value if company == "codex" else None)
