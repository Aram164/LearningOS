"""Pinned Gemini CLI transport for the unverified typed-read chat provider."""

from __future__ import annotations

import json
import os
import pwd
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, TypeGuard

from learning_os.adapters.obsidian_chat_core import (
    ChatRefusal,
    Scope,
    private_directory,
    read_verified_private_file,
    write_private,
)
from learning_os.adapters.obsidian_chat_gemini_read import TOOL_NAME
from learning_os.adapters.obsidian_chat_provider import (
    TURN_TIMEOUT,
    TURN_USAGE,
    UUID_RE,
    ProviderConfig,
    ProviderConfigError,
    extra_read_paths,
    normalize_structured_answer,
    reported_usage,
)
from learning_os.store.contracts.json_schema import load_standalone_validator

GEMINI_VERSION = "0.58.0"
DEFAULT_GEMINI_CONFIG = ProviderConfig(model="gemini-3.5-flash", effort="none")
_HOME = Path(".local/state/learningos/chat-runtimes/gemini")
_SYSTEM_POLICIES = Path("/Library/Application Support/GeminiCli/policies")
_BIN = Path("/opt/homebrew/bin/gemini")
_TOOL = f"mcp_learningos_{TOOL_NAME}"
_PATH = "/opt/homebrew/bin:/usr/bin:/bin"
_SCRATCH = Path("/private/tmp")
_SCRATCH_PREFIX = "los-g-"
_MAX_OUTPUT = 2 * 1024 * 1024
_ANSWER_SCHEMA = Path(__file__).with_name("obsidian_chat_answer.schema.json")
_POLICY = """[[rule]]
toolName = "*"
decision = "deny"
priority = 900

[[rule]]
toolName = "los_read"
mcpName = "learningos"
decision = "allow"
priority = 950
"""
_TOOL_INSTRUCTIONS = """Use mcp_learningos_los_read as the only LearningOS read tool.
When the prompt names a los command, use the corresponding typed operation instead.
Use material-search followed by material-span with a material path returned by this search.
Use research-context for scoped context and research-inspect for a verified observation id.
Use inspect for current curriculum context and proposal-schema for an allowed capability schema.
Return one final JSON object with answer_markdown and proposal. A proposal is either null or
an object with capability, payload_json (a JSON string), and rationale. Keep evidence locators
when quoting or citing. LearningOS checks and presents all proposed writes to the operator.
"""


def _home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / _HOME


def _workspace(home: Path) -> Path:
    return home / "workspace"


def _controlled_workspace(home: Path) -> Path:
    workspace = private_directory(_workspace(home))
    if any(entry.name not in {".env", "LEARNINGOS-GEMINI.md"} for entry in workspace.iterdir()):
        raise ProviderConfigError("Gemini's dedicated chat workspace contains unexpected configuration.")
    write_private(workspace / ".env", b"")
    write_private(workspace / "LEARNINGOS-GEMINI.md", _TOOL_INSTRUCTIONS.encode())
    return workspace


def _base_env(home: Path) -> dict[str, str]:
    return {
        "HOME": str(home), "PATH": _PATH, "TERM": "xterm-256color",
        "GEMINI_CLI_HOME": str(home), "GEMINI_CLI_NO_RELAUNCH": "1",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    }


def _require_policy_authority(home: Path) -> None:
    try:
        standard_rules = list(_SYSTEM_POLICIES.iterdir())
    except FileNotFoundError:
        standard_rules = []
    if any(rule.suffix == ".toml" for rule in standard_rules):
        raise ProviderConfigError("System Gemini policies override the LearningOS admin policy.")
    gemini_home = private_directory(home / ".gemini")
    for name in (".env", "extensions", "skills", "policies", "hooks", "GEMINI.md",
                 "LEARNINGOS-GEMINI.md"):
        path = gemini_home / name
        if path.exists() or path.is_symlink():
            raise ProviderConfigError("Gemini's dedicated chat home contains unexpected configuration.")
    settings = gemini_home / "settings.json"
    if settings.exists() or settings.is_symlink():
        try:
            active = json.loads(read_verified_private_file(settings))
        except (OSError, ValueError, RecursionError) as exc:
            raise ProviderConfigError("Gemini's dedicated sign-in settings could not be verified.") from exc
        if active != {"security": {"auth": {"selectedType": "oauth-personal"}}}:
            raise ProviderConfigError("Gemini's dedicated chat home contains unexpected sign-in settings.")


def _require_oauth(home: Path) -> None:
    credentials = home / ".gemini/oauth_creds.json"
    try:
        info = credentials.lstat()
    except FileNotFoundError as exc:
        raise ProviderConfigError("Gemini needs Google sign-in in its dedicated LearningOS home.") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ProviderConfigError("Gemini's dedicated OAuth cache must be an owner-only regular file.")


def endpoint_profile(
    root: Path, read_roots: Sequence[Path], scratch: Path,
) -> str:
    """Give the typed read worker read-only vault roots, scratch and no egress."""
    base = (str(root.resolve()), str((root.parent / "materials").resolve()), "/System", "/usr",
            "/opt/homebrew", "/bin", "/Library/Apple", "/Library/Developer/CommandLineTools",
            str(Path(sys.base_prefix).resolve()))
    extra = extra_read_paths(read_roots, base)
    roots = (*base, *extra, str(scratch.resolve()))
    reads = " ".join(f"(subpath {json.dumps(path, ensure_ascii=False)})" for path in roots)
    writable = json.dumps(str(scratch.resolve()), ensure_ascii=False)
    return (
        "(version 1)\n(deny default)\n"
        '(import "dyld-support.sb")\n'
        "(allow process-exec process-fork sysctl-read)\n"
        '(allow signal (target same-sandbox))\n'
        f"(allow file-read-metadata file-test-existence {' '.join(f'(path-ancestors {json.dumps(path)})' for path in roots)})\n"
        f"(allow file-map-executable {reads})\n"
        f"(allow file-read* file-test-existence {reads} (literal \"/dev/null\") (literal \"/dev/urandom\"))\n"
        f"(allow file-write* (subpath {writable}) (literal \"/dev/null\"))\n"
        "(deny network*)\n"
    )


def configure_turn(
    root: Path, scratch: Path, scope: Scope, read_roots: Sequence[Path],
) -> None:
    if not read_roots:
        raise ProviderConfigError("Gemini requires a verified turn research view.")
    endpoint_scratch = private_directory(scratch / "read")
    profile = scratch / "read.sb"
    policy = scratch / "rules.toml"
    python = root / ".venv/bin/python"
    endpoint = Path(__file__).with_name("obsidian_chat_gemini_read.py")
    write_private(profile, endpoint_profile(root, read_roots, endpoint_scratch).encode())
    write_private(policy, _POLICY.encode())
    # This process is started directly by the stdio transport. The model
    # supplies only JSON arguments to the fixed, already confined endpoint.
    args = [
        "-i", f"PATH={_PATH}", f"HOME={endpoint_scratch}", f"TMPDIR={endpoint_scratch}",
        "GIT_CONFIG_GLOBAL=/dev/null", "GIT_CONFIG_NOSYSTEM=1", "PYTHONDONTWRITEBYTECODE=1",
        f"LOS_RESEARCH_VIEW={read_roots[0].resolve()}",
        "/usr/bin/sandbox-exec", "-f", str(profile), str(python), "-B", "-I", str(endpoint),
        str(root), scope.module_id or "", scope.unit_id or "", scope.workspace_id or "",
    ]
    settings = {
        "general": {"enableAutoUpdate": False, "enableAutoUpdateNotification": False},
        "security": {"auth": {"selectedType": "oauth-personal"}},
        "context": {"fileName": "LEARNINGOS-GEMINI.md"},
        "telemetry": {"enabled": False},
        "hooksConfig": {"enabled": False},
        "skills": {"enabled": False},
        "mcpServers": {"learningos": {"command": "/usr/bin/env", "args": args,
                                      "cwd": str(endpoint_scratch), "timeout": 30_000}},
    }
    write_private(scratch / "settings.json", json.dumps(settings).encode())


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _validate_answer(raw: str) -> None:
    try:
        result: object = json.loads(raw, object_pairs_hook=_unique_pairs)
        if load_standalone_validator(_ANSWER_SCHEMA, local_references=False).is_valid(result):
            return
    except (ValueError, RecursionError):
        pass
    raise ChatRefusal("Gemini did not produce a valid LearningOS answer. No proposal was admitted.")


def read_gemini_events(
    stdout: IO[bytes], deadline: float, on_session: Callable[[object], None],
) -> str:
    """Read one stream-json run and accept only its terminal structured answer."""
    pending = b""
    answer: list[str] = []
    session: object = None
    success = False
    usage: dict[str, int] | None = None
    output_size = 0
    with selectors.DefaultSelector() as selector:
        selector.register(stdout, selectors.EVENT_READ)
        while selector.select(max(0, deadline - time.monotonic())):
            chunk = os.read(stdout.fileno(), 65_536)
            if not chunk:
                if session is None or not success or pending:
                    raise ChatRefusal("Gemini ended without a complete result.")
                raw = "".join(answer)
                _validate_answer(raw)
                if usage is not None:
                    TURN_USAGE.set(usage)
                return raw
            output_size += len(chunk)
            if output_size > _MAX_OUTPUT:
                raise ChatRefusal("Gemini exceeded the output limit.")
            lines = (pending + chunk).split(b"\n")
            pending = lines.pop()
            for line in lines:
                if success:
                    raise ChatRefusal("Gemini emitted unexpected events after the result.")
                try:
                    event: object = json.loads(line, object_pairs_hook=_unique_pairs)
                except (ValueError, RecursionError) as exc:
                    raise ChatRefusal("Gemini emitted malformed stream output.") from exc
                if not isinstance(event, dict):
                    raise ChatRefusal("Gemini emitted malformed stream output.")
                kind = event.get("type")
                if kind == "init" and session is None:
                    session = event.get("session_id")
                    on_session(session)
                elif session is None or kind == "init" or (
                    "session_id" in event and event["session_id"] != session
                ):
                    raise ChatRefusal("Gemini returned an inconsistent conversation identity.")
                elif kind == "tool_use":
                    if event.get("tool_name") != _TOOL:
                        raise ChatRefusal("Gemini attempted to call an unavailable tool.")
                    answer.clear()
                elif kind == "message" and event.get("role") == "assistant":
                    content = event.get("content")
                    if not isinstance(content, str) or event.get("delta") is not True:
                        raise ChatRefusal("Gemini emitted an unsupported answer event.")
                    answer.append(content)
                elif kind == "result":
                    if event.get("status") != "success":
                        raise ChatRefusal("Gemini reported a failed turn.")
                    stats = event.get("stats")
                    if isinstance(stats, dict):
                        usage = reported_usage({key: stats.get(key) for key in
                                                ("total_tokens", "input_tokens", "output_tokens", "cached")})
                    success = True
                elif kind == "error":
                    raise ChatRefusal("Gemini reported a runtime or quota error.")
            if time.monotonic() >= deadline:
                break
    raise subprocess.TimeoutExpired("gemini", TURN_TIMEOUT)


class GeminiProvider:
    name = "gemini"
    gateway_channel = "codex"
    request_id_prefix = "gemini-"
    usage_scope = "turn"

    def discover_binary(self) -> str | None:
        return str(_BIN) if sys.platform == "darwin" and _BIN.is_file() else None

    def load_config(self, root: Path) -> ProviderConfig:
        return DEFAULT_GEMINI_CONFIG

    def build_env(self, binary: str) -> dict[str, str]:
        return _base_env(_home())

    def prepare_turn(self) -> tuple[Path, dict[str, str]]:
        home = _home()
        _require_policy_authority(home)
        _require_oauth(home)
        _controlled_workspace(home)
        scratch = Path(tempfile.mkdtemp(prefix=_SCRATCH_PREFIX, dir=_SCRATCH))
        return scratch, {"GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(scratch / "settings.json"),
                         "TMPDIR": str(scratch)}

    def finish_turn(self, scratch: Path) -> None:
        if scratch.parent != _SCRATCH or not scratch.name.startswith(_SCRATCH_PREFIX) or scratch.is_symlink():
            raise ProviderConfigError("Refusing to remove an unrecognized Gemini scratch path.")
        shutil.rmtree(scratch)

    def prepare_context(
        self, root: Path, scope: Scope, read_roots: Sequence[Path], scratch: Path,
    ) -> None:
        configure_turn(root, scratch, scope, read_roots)

    def build_argv(
        self, binary: str, root: Path, session_id: str | None, schema_path: Path | None,
        web: bool = False, *, config: ProviderConfig | None = None,
        extra_read_roots: Sequence[Path] = (), turn_scratch: Path | None = None,
    ) -> list[str]:
        if web or turn_scratch is None or schema_path is None:
            raise ProviderConfigError("Gemini requires a confined LearningOS protocol turn with web access disabled.")
        env = self.build_env(binary)
        try:
            actual = subprocess.run(
                [binary, "--version"], env=env, cwd=_workspace(_home()),
                timeout=10, capture_output=True, check=True, text=True,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise ProviderConfigError("Could not verify the installed Gemini CLI version.") from exc
        if actual != GEMINI_VERSION:
            raise ProviderConfigError(f"LearningOS requires Gemini CLI {GEMINI_VERSION}.")
        resolved = config or self.load_config(root)
        if resolved.effort != "none":
            raise ProviderConfigError("This Gemini CLI launch does not support a custom effort setting.")
        argv = ["/usr/bin/env", "-C", str(_workspace(_home())), binary,
                "--skip-trust", "--model", resolved.model, "--output-format", "stream-json",
                "--admin-policy", str(turn_scratch / "rules.toml"),
                "--allowed-mcp-server-names", "learningos"]
        if session_id is not None:
            argv.extend(("--resume", session_id))
        return argv

    def is_valid_session_id(self, value: object) -> TypeGuard[str]:
        return isinstance(value, str) and UUID_RE.fullmatch(value) is not None

    def read_events(
        self, stdout: IO[bytes], deadline: float, on_session: Callable[[object], None],
    ) -> str:
        return read_gemini_events(stdout, deadline, on_session)

    def normalize_answer(self, raw: str) -> tuple[str, object]:
        _validate_answer(raw)
        return normalize_structured_answer(raw)


GEMINI_PROVIDER = GeminiProvider()
