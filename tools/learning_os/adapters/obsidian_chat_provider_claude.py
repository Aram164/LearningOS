"""Claude Code backend for the Obsidian chat (U7; Phase B plan P7), confined by Claude Code's own sandbox.

The model gets one working tool, ``Bash`` (``--tools Bash``); ``--json-schema`` adds Claude Code's
``StructuredOutput`` tool for the answer. Claude's in-process file and web tools are never offered,
so every read goes through ``Bash``, and every ``Bash`` command runs inside Claude Code's Seatbelt
sandbox, configured inline with ``--settings`` (``claude_settings``):

- reads: denied from ``/``, re-allowed for the repository, ``../materials``, the system runtime
  roots, the turn's research-view leaf and semantic model folder, and the turn's own scratch;
- writes: only the turn's scratch folder; the repository and materials are write-denied;
- network: no allowed domain, so none (local sockets included);
- ``allowUnsandboxedCommands: false`` (``dangerouslyDisableSandbox`` is ignored) and
  ``failIfUnavailable: true`` (no unsandboxed fallback);
- the sign-in token is removed from the ``Bash`` environment, and the token file and the chat
  home are outside every allowed root.

``--setting-sources ""`` keeps the user's and the repository's Claude settings, hooks, commands and
``CLAUDE.md`` out; ``--strict-mcp-config`` with no MCP config keeps MCP servers out.

The token reaches only the ``claude`` process (``prepare_turn``), never the controller's own
preflight, and never through the environment: an inherited pipe named by
``CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR`` carries it (#125). Claude Code removes an environment
token from every ``Bash`` command it runs, but its own start-up environment stays readable to
those commands through ``sysctl(KERN_PROCARGS2)``, sandbox or not; the drained pipe leaves nothing.

The settings' meaning was read from and probed on Claude Code 2.1.283 (zero-credit kit:
``tests/test_obsidian_chat_claude_sandbox.py`` runs the real binary against a local stand-in
API). Other builds are refused until that kit passes on them (``CLAUDE_VERIFIED_VERSIONS``).
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import IO, TypeGuard

from learning_os.adapters.claude_token import (
    CLAUDE_TOKEN_FD_ENV,
    read_claude_study_token,
    token_pipe,
)
from learning_os.adapters.obsidian_chat_core import ChatRefusal, private_directory
from learning_os.adapters.obsidian_chat_provider import (
    TURN_COMPLETED,
    TURN_OUTCOME,
    TURN_TIMEOUT,
    TURN_USAGE,
    UUID_RE,
    ProviderConfig,
    ProviderConfigError,
    extra_read_paths,
    normalize_structured_answer,
    note_progress,
    progress_activity,
    read_jsonl_events,
    reported_usage,
)

#: Builds whose sandbox settings were verified by the confinement kit.
CLAUDE_VERIFIED_VERSIONS = frozenset({"2.1.283"})
CLAUDE_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
#: The chat's default when Aram's chat config names no Claude model.
DEFAULT_CLAUDE_CONFIG = ProviderConfig(model="claude-opus-5-5", effort="high")
CLAUDE_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
CLAUDE_HOME_REL = Path(".local/state/learningos/chat-runtimes/claude")
#: Claude Code keeps sockets in ``<CLAUDE_CODE_TMPDIR>/claude-<uid>`` and falls back to the shared
#: ``/tmp/claude-<uid>`` when that path exceeds 44 bytes (2.1.283), so each turn gets a short one.
_PER_UID_TMP_LIMIT = 44
_SCRATCH_PREFIX = "los-c-"
_SCRATCH_PARENT = Path("/private/tmp") if sys.platform == "darwin" else Path("/tmp")
_SYSTEM_READ_ROOTS = ("/opt/homebrew", "/usr", "/System", "/Library", "/bin", "/dev")
_DENIED_CREDENTIAL_ENV = (CLAUDE_TOKEN_ENV, "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
_VERSION_CACHE: dict[tuple[str, int, int], str] = {}
#: Each prepared turn's token pipe (read end), by scratch folder, until ``finish_turn`` closes it.
_TURN_TOKEN_FDS: dict[str, int] = {}
_MAX_LINE = 8 * 1024 * 1024


def claude_binary() -> str | None:
    """Discover the Claude Code CLI executable."""
    configured = os.environ.get("LEARNINGOS_CLAUDE_BIN")
    candidates = [configured, shutil.which("claude"), str(Path.home() / ".local/bin/claude")]
    return next((candidate for candidate in candidates
                 if candidate and Path(candidate).is_file()), None)


def _account_home() -> Path:
    """The account's real home (not ``$HOME``, which a caller's environment may redirect)."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def claude_home() -> Path:
    """The chat's own persistent Claude Code home (sessions for ``--resume``), owner-only 0700."""
    home = _account_home() / CLAUDE_HOME_REL
    try:
        return private_directory(home)
    except ChatRefusal as exc:
        raise ProviderConfigError(f"The Claude chat home must be owned by this user with mode 0700: {home}") from exc


def _base_env() -> dict[str, str]:
    account = pwd.getpwuid(os.getuid())
    paths = ["/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return {
        "HOME": str(_account_home()),
        "PATH": os.pathsep.join(dict.fromkeys(path for path in paths if Path(path).is_dir())),
        "LANG": "en_US.UTF-8",
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "TMPDIR": tempfile.gettempdir(),
        "USER": account.pw_name,
        "LOGNAME": account.pw_name,
        "CLAUDE_CONFIG_DIR": str(claude_home()),
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
        # Git inside the sandbox may not read ~/.gitconfig or /etc/gitconfig; skip both.
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }


def claude_version(binary: str, env: dict[str, str]) -> str:
    """Return the ``X.Y.Z`` the binary reports, cached per resolved file identity."""
    resolved = os.path.realpath(binary)
    info = os.stat(resolved)
    key = (resolved, info.st_mtime_ns, info.st_size)
    cached = _VERSION_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        proc = subprocess.run([resolved, "--version"], capture_output=True, text=True, env=env,
                              stdin=subprocess.DEVNULL,
                              timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProviderConfigError(f"Claude Code did not report its version ({exc}).") from exc
    version = _reported_version(proc.stdout) if proc.returncode == 0 else None
    if version is None:
        raise ProviderConfigError("Claude Code did not report its version.")
    _VERSION_CACHE[key] = version
    return version


def _reported_version(output: str) -> str | None:
    """``"2.1.283 (Claude Code)"`` -> ``"2.1.283"``; anything else -> ``None``."""
    words = output.split()
    if len(words) != 3 or words[1:] != ["(Claude", "Code)"]:
        return None
    parts = words[0].split(".")
    return words[0] if len(parts) == 3 and all(part.isdigit() for part in parts) else None


def claude_env(binary: str) -> dict[str, str]:
    """Minimal environment for Claude turns; refuses builds the confinement kit has not verified."""
    env = _base_env()
    version = claude_version(binary, env)
    if version not in CLAUDE_VERIFIED_VERSIONS:
        raise ProviderConfigError(
            f"Claude Code {version} is not verified for the confined chat. Run the zero-credit "
            "confinement kit (tests/test_obsidian_chat_claude_sandbox.py) on it, then add it to "
            "CLAUDE_VERIFIED_VERSIONS."
        )
    return env


def load_claude_config(_root: Path) -> ProviderConfig:
    """The chat default; Aram's chat config ``providers.claude`` overrides it."""
    return DEFAULT_CLAUDE_CONFIG


def create_turn_scratch() -> Path:
    """A fresh owner-only folder short enough for Claude Code's socket paths."""
    scratch = Path(tempfile.mkdtemp(prefix=_SCRATCH_PREFIX, dir=_SCRATCH_PARENT))
    if len(os.fsencode(scratch / f"claude-{os.getuid()}")) > _PER_UID_TMP_LIMIT:
        remove_turn_scratch(scratch)
        raise ProviderConfigError(f"The Claude turn folder path is too long for Claude Code: {scratch}")
    return scratch


def remove_turn_scratch(scratch: Path) -> None:
    """Remove a folder ``create_turn_scratch`` made; refuses any other path."""
    name = scratch.name
    if scratch.parent != _SCRATCH_PARENT or not name.startswith(_SCRATCH_PREFIX) or scratch.is_symlink():
        raise ValueError(f"not a Claude turn folder: {scratch}")
    shutil.rmtree(_SCRATCH_PARENT / name, ignore_errors=True)


def claude_settings(root: Path, extra_read_roots: Sequence[Path], scratch: Path | None) -> dict[str, object]:
    """The inline ``--settings`` document: permissions and Claude Code's Bash sandbox."""
    resolved_root = root.resolve()
    materials = (resolved_root.parent / "materials").resolve()
    base = (str(resolved_root), str(materials), *_SYSTEM_READ_ROOTS)
    extra = extra_read_paths(extra_read_roots, base)
    allow_read = [*base, *extra]
    allow_write: list[str] = []
    if scratch is not None:
        rendered = str(scratch.resolve())
        allow_read.append(rendered)
        allow_write.append(rendered)
    return {
        "permissions": {"allow": ["Bash"], "defaultMode": "dontAsk"},
        "autoMemoryEnabled": False,
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": []},
            "filesystem": {
                "denyRead": ["/"],
                "allowRead": allow_read,
                "allowWrite": allow_write,
                "denyWrite": [str(resolved_root), str(materials)],
            },
            "credentials": {"envVars": [{"name": name, "mode": "deny"} for name in _DENIED_CREDENTIAL_ENV]},
        },
    }


def claude_argv(
    binary: str,
    root: Path,
    session_id: str | None,
    schema_path: Path | None,
    web: bool = False,
    *,
    config: ProviderConfig | None = None,
    extra_read_roots: Sequence[Path] = (),
    turn_scratch: Path | None = None,
) -> list[str]:
    """Build the confined ``claude -p`` argv for a first (Claude mints the id) or resumed turn."""
    if web:
        raise ProviderConfigError("Web search is not available with Claude in this chat.")
    if schema_path is None:
        raise ProviderConfigError("The Claude chat needs the structured answer schema.")
    if turn_scratch is None:
        raise ProviderConfigError("The Claude chat needs a private turn folder.")
    resolved = DEFAULT_CLAUDE_CONFIG if config is None else config
    if not resolved.model or resolved.effort not in CLAUDE_EFFORTS:
        raise ProviderConfigError("The LearningOS Claude model configuration is invalid.")
    if session_id is not None and not is_valid_claude_session_id(session_id):
        raise ProviderConfigError("The saved Claude conversation id is invalid.")
    settings = claude_settings(root, extra_read_roots, turn_scratch)
    argv = [
        os.path.realpath(binary), "-p",
        "--output-format", "stream-json", "--verbose",
        "--tools", "Bash",
        "--permission-mode", "dontAsk",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--settings", json.dumps(settings, separators=(",", ":"), sort_keys=True),
        "--json-schema", schema_path.read_text(encoding="utf-8"),
        "--model", resolved.model,
        "--effort", resolved.effort,
    ]
    if session_id is not None:
        argv.extend(("--resume", session_id))
    return argv


def is_valid_claude_session_id(value: object) -> TypeGuard[str]:
    """Claude Code session ids are lower-case UUIDs."""
    return isinstance(value, str) and UUID_RE.fullmatch(value) is not None


def _structured_answer(event: dict[str, object]) -> str:
    """The ``result`` event's answer as JSON text, or ``""`` when the turn produced none."""
    if event.get("subtype") != "success" or event.get("is_error") is True:
        return ""
    structured = event.get("structured_output")
    if isinstance(structured, dict):
        return json.dumps(structured, ensure_ascii=False)
    return ""


def read_claude_events(
    stdout: IO[bytes],
    deadline: float,
    on_session: Callable[[object], None],
    *,
    timeout: float = TURN_TIMEOUT,
) -> str:
    """Parse ``--output-format stream-json`` and return the structured answer as JSON text.

    The session id comes from the ``system``/``init`` event; every later event must carry the same
    id. The answer is the final ``result`` event's ``structured_output``; a turn without one (an
    error, or exhausted structured-output retries) returns ``""``, which the controller reports.
    The ``result`` event is Claude Code's terminal event: a stream that ends without it is an
    incomplete turn (``TURN_OUTCOME``, #115).
    """
    answer = ""
    session: str | None = None
    finished = False

    def on_event(event: dict[str, object]) -> None:
        nonlocal answer, session, finished
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init" and session is None:
            on_session(event.get("session_id"))
            raw_session = event.get("session_id")
            session = raw_session if isinstance(raw_session, str) else None
            return
        if session is not None and "session_id" in event and event.get("session_id") != session:
            on_session(event.get("session_id"))
        if kind == "assistant":
            _claude_progress(event)
        if kind == "result":
            finished = True
            usage = reported_usage(event.get("usage"))
            if usage is not None:
                TURN_USAGE.set(usage)
            answer = _structured_answer(event)

    read_jsonl_events(stdout, deadline, on_event, provider="claude", timeout=timeout, max_line=_MAX_LINE)
    TURN_OUTCOME.set(TURN_COMPLETED if finished else "Claude Code ended its output before its result event")
    return answer


def _claude_progress(event: dict[str, object]) -> None:
    """RECE Phase 5: one fixed activity label per tool call Claude Code reports."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and block.get("type") == "tool_use":
            tool_input = block.get("input")
            command = tool_input.get("command") if isinstance(tool_input, dict) else None
            note_progress(progress_activity(command) if block.get("name") == "Bash" else "running a tool")


class ClaudeProvider:
    """Claude Code CLI backend implementing ChatProvider (registered, not verified)."""

    name = "claude"
    gateway_channel = "codex"
    request_id_prefix = "claude-"
    #: ``result.usage`` covers this ``claude -p`` run only, summed over its calls.
    usage_scope = "turn"

    def discover_binary(self) -> str | None:
        return claude_binary()

    def load_config(self, root: Path) -> ProviderConfig:
        return load_claude_config(root)

    def build_env(self, binary: str) -> dict[str, str]:
        return claude_env(binary)

    def prepare_turn(self) -> tuple[Path, dict[str, str]]:
        """Per-turn scratch folder and the variables only the ``claude`` process gets."""
        try:
            token = read_claude_study_token(_account_home(), refusal="Claude chat refused")
        except ValueError as exc:
            raise ProviderConfigError(str(exc)) from exc
        scratch = create_turn_scratch()
        try:
            token_fd = token_pipe(token)
        except (OSError, ValueError) as exc:
            remove_turn_scratch(scratch)
            raise ProviderConfigError(f"Claude chat refused: the sign-in token could not be handed over ({exc})") from exc
        _TURN_TOKEN_FDS[str(scratch)] = token_fd
        return scratch, {CLAUDE_TOKEN_FD_ENV: str(token_fd), "CLAUDE_CODE_TMPDIR": str(scratch)}

    def finish_turn(self, scratch: Path) -> None:
        """Close the turn's token pipe, and remove its folder once its process group is gone."""
        token_fd = _TURN_TOKEN_FDS.pop(str(scratch), None)
        if token_fd is not None:
            with suppress(OSError):
                os.close(token_fd)
        remove_turn_scratch(scratch)

    def build_argv(
        self,
        binary: str,
        root: Path,
        session_id: str | None,
        schema_path: Path | None,
        web: bool = False,
        *,
        config: ProviderConfig | None = None,
        extra_read_roots: Sequence[Path] = (),
        turn_scratch: Path | None = None,
    ) -> list[str]:
        return claude_argv(
            binary, root, session_id, schema_path, web,
            config=config, extra_read_roots=extra_read_roots, turn_scratch=turn_scratch,
        )

    def is_valid_session_id(self, value: object) -> TypeGuard[str]:
        return is_valid_claude_session_id(value)

    def read_events(
        self,
        stdout: IO[bytes],
        deadline: float,
        on_session: Callable[[object], None],
    ) -> str:
        return read_claude_events(stdout, deadline, on_session)

    def normalize_answer(self, raw: str) -> tuple[str, object]:
        return normalize_structured_answer(raw)


CLAUDE_PROVIDER = ClaudeProvider()
