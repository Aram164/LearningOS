"""Antigravity CLI (``agy``) backend for the Obsidian chat, confined via a narrow typed MCP worker.

Unlike Codex and Claude (which execute shell commands inside their own Seatbelt profiles),
``agy`` runs with a controller-owned custom agent (``excludeDefaultComponents: true``,
``tools: [finish]``) inside a fresh per-turn ephemeral workspace. All 16+ built-in shell,
filesystem, web, subagent, swarm, schedule, workflow, and browser tools are absent from API
tool declarations and rejected by ``agy`` tool validation. The sole LearningOS data channel
is one stdio MCP server (``learningos`` / ``los_read``) launched via ``/usr/bin/env -i``
under LearningOS's own deny-default macOS Seatbelt profile:

- reads: allowed only for Core repository, ``../materials``, the turn's research-view leaf,
  the semantic model directory, system runtime roots, and the worker's scratch directory;
- writes: allowed only for the worker's scratch directory, ``/dev/null`` and what a look-up
  refreshes (``chat_write_paths``: ``generated/`` and the lock file);
- network: ``(deny network*)`` (no TCP, UDP/DNS, or UNIX socket egress);
- credentials: stripped via ``env -i`` and excluded from Seatbelt read roots (both the
  dedicated Gemini chat home and the real user home are outside allowed read roots).

Dedicated ``HOME`` (``~/.local/state/learningos/chat-runtimes/gemini``) isolates OAuth
sign-in and conversation storage from ``~/.gemini``. Exact binary versions are admitted via
``GEMINI_VERIFIED_VERSIONS`` after passing ``tests/test_obsidian_chat_gemini_sandbox.py``.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from enum import StrEnum
from pathlib import Path
from typing import IO, TypeGuard

from learning_os.adapters.obsidian_chat_around import settle_around
from learning_os.adapters.obsidian_chat_core import (
    ChatRefusal,
    Scope,
    private_directory,
    read_verified_private_file,
    write_private,
)
from learning_os.adapters.obsidian_chat_gemini_read import (
    TOOL_NAME as GEMINI_READ_TOOL,
)
from learning_os.adapters.obsidian_chat_gemini_read import (
    UNCERTAIN_CLEANUP_MARKER,
)
from learning_os.adapters.obsidian_chat_memory import settle_noted
from learning_os.adapters.obsidian_chat_provider import (
    TURN_COMPLETED,
    TURN_TIMEOUT,
    UUID_RE,
    ProviderConfig,
    ProviderConfigError,
    TurnRecorder,
    UsageScope,
    chat_write_paths,
    extra_read_paths,
    normalize_structured_answer,
    note_progress,
    page_card_paths,
    prepare_page_store,
    read_jsonl_events,
    reported_usage,
)
from learning_os.adapters.process_group import read_tail
from learning_os.store.contracts.json_schema import load_standalone_validator
from learning_os.store.strict_json import loads_strict

#: Antigravity CLI builds whose tool exclusivity, isolation, and stream contract were verified
#: by ``tests/test_obsidian_chat_gemini_sandbox.py`` on macOS.
GEMINI_VERIFIED_VERSIONS = frozenset({"1.6.1"})
GEMINI_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
DEFAULT_GEMINI_CONFIG = ProviderConfig(model="gemini-4-neon", effort="high")
GEMINI_HOME_REL = Path(".local/state/learningos/chat-runtimes/gemini")
_SCRATCH_PREFIX = "los-g-"
_SCRATCH_PARENT = Path("/private/tmp") if sys.platform == "darwin" else Path("/tmp")
_STUDY_PROMPT = Path(__file__).with_name("obsidian_chat_gemini_system.md")
_STUDY_PROMPT_MAX_BYTES = 6144
_ANSWER_SCHEMA = Path(__file__).with_name("obsidian_chat_answer.schema.json")
_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
_MAX_LINE = 8 * 1024 * 1024
_VERSION_CACHE: dict[tuple[str, int, int], str] = {}

_OPERATION_ACTIVITY = {
    "bootstrap": "reading LearningOS records",
    "inspect": "reading LearningOS records",
    "material-search": "searching the library",
    "material-span": "reading PDF pages",
    "practice-context": "reading exercises",
    "research-context": "searching the library",
    "research-inspect": "reading research records",
    "resume": "reading LearningOS records",
    "search": "searching notes",
    "note-read": "reading notes",
    "related": "finding related records",
    "dossier": "reading unit dossier",
    "claim-check": "checking claims",
    "proposal-schema": "checking LearningOS capabilities",
}
_DISALLOWED_HOME_ENTRIES = (".agents", "AGENTS.md", "GEMINI.md", ".env")
_DISALLOWED_GEMINI_DIR_ENTRIES = (
    ".env", "AGENTS.md", "GEMINI.md", "antigravity", "settings.json", "agents", "extensions", "hooks", "hooks.json",
    "mcp_config.json", "plugins", "policies", "rules", "skills",
)
_DISALLOWED_CONFIG_ENTRIES = (
    "agents", "agents.json", "hooks", "hooks.json", "plugins",
    "rules", "rules.json", "skills", "skills.json",
)
_DISALLOWED_CLI_ENTRIES = ("agents", "hooks", "hooks.json", "mcp_config.json", "plugins", "rules", "skills")
_DISALLOWED_SETTINGS_KEYS = frozenset({
    "allowNonWorkspaceAccess",
    "customModelsConfig",
    "mcpServers",
    "modelProvider",
    "permissions",
    "sandboxProxy",
    "toolPermission",
    "trustedWorkspaces",
})


def gemini_binary() -> str | None:
    """Discover the Antigravity CLI (``agy``) executable."""
    configured = os.environ.get("LEARNINGOS_GEMINI_BIN")
    candidates = [configured, shutil.which("agy"), "/opt/homebrew/bin/agy"]
    return next((candidate for candidate in candidates if candidate and Path(candidate).is_file()), None)


def _account_home() -> Path:
    """The account's real home (not ``$HOME``, which a caller's environment may redirect)."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def gemini_home() -> Path:
    """The chat's own persistent Antigravity CLI home (OAuth + conversations), owner-only 0700."""
    home = _account_home() / GEMINI_HOME_REL
    try:
        return private_directory(home)
    except ChatRefusal as exc:
        raise ProviderConfigError(f"The Gemini chat home must be owned by this user with mode 0700: {home}") from exc


def _base_env() -> dict[str, str]:
    account = pwd.getpwuid(os.getuid())
    return {
        "HOME": str(gemini_home()),
        "PATH": _PATH,
        "LANG": "en_US.UTF-8",
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "TMPDIR": tempfile.gettempdir(),
        "USER": account.pw_name,
        "LOGNAME": account.pw_name,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def _reported_version(output: str) -> str | None:
    """``"1.6.1\\n"`` -> ``"1.6.1"``; anything else -> ``None``."""
    text = output.strip()
    parts = text.split(".")
    if len(parts) != 3 or not all(part.isascii() and part.isdigit() for part in parts):
        return None
    return text


def gemini_version(binary: str, env: dict[str, str]) -> str:
    """Return the ``X.Y.Z`` an ``agy`` executable reports, cached per resolved file identity."""
    resolved = os.path.realpath(binary)
    try:
        info = os.stat(resolved)
    except OSError as exc:
        raise ProviderConfigError(f"Antigravity CLI is not readable ({exc}).") from exc
    key = (resolved, info.st_mtime_ns, info.st_size)
    cached = _VERSION_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        proc = subprocess.run(
            [resolved, "--version"],
            capture_output=True,
            text=True,
            env=env,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProviderConfigError(f"Antigravity CLI did not report its version ({exc}).") from exc
    version = _reported_version(proc.stdout) if proc.returncode == 0 else None
    if version is None:
        raise ProviderConfigError("Antigravity CLI did not report its version.")
    _VERSION_CACHE[key] = version
    return version


def gemini_auth_status(binary: str, env: dict[str, str]) -> tuple[bool, str]:
    """Check whether the dedicated Gemini home is signed in via ``agy --no-server login --status``."""
    resolved = os.path.realpath(binary)
    try:
        proc = subprocess.run(
            [resolved, "--no-server", "login", "--status"],
            capture_output=True,
            text=True,
            env=env,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"could not check sign-in status ({exc})"
    if proc.returncode == 0:
        return True, "signed in"
    return False, "not signed in"


def _read_runtime_config(path: Path, *, allow_empty: bool = False) -> object:
    """Bound reads of agy-owned config files, which may be created with mode 0644."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("invalid config file")
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("oversized config")
        return {} if allow_empty and not raw.strip() else loads_strict(raw)
    except (OSError, ValueError) as exc:
        raise ProviderConfigError(f"Gemini's dedicated {path.name} could not be verified.") from exc


def _require_clean_gemini_home(home: Path) -> None:
    """Fail closed if user-supplied customizations or overrides exist inside the dedicated Gemini home."""
    for name in _DISALLOWED_HOME_ENTRIES:
        path = home / name
        if path.exists() or path.is_symlink():
            raise ProviderConfigError("Gemini's dedicated chat home contains unexpected configuration.")
    dot_gemini = home / ".gemini"
    if dot_gemini.is_symlink():
        raise ProviderConfigError("Gemini's dedicated chat home must not symlink .gemini.")
    if not dot_gemini.exists():
        return
    if not dot_gemini.is_dir():
        raise ProviderConfigError("Gemini's dedicated .gemini path is not a directory.")
    for name in _DISALLOWED_GEMINI_DIR_ENTRIES:
        path = dot_gemini / name
        if path.exists() or path.is_symlink():
            raise ProviderConfigError("Gemini's dedicated chat home contains unexpected configuration.")
    cfg_dir = dot_gemini / "config"
    if cfg_dir.is_symlink():
        raise ProviderConfigError("Gemini's dedicated chat home must not symlink config.")
    if cfg_dir.exists():
        for name in _DISALLOWED_CONFIG_ENTRIES:
            path = cfg_dir / name
            if not (path.exists() or path.is_symlink()):
                continue
            if name == "plugins":
                # agy 1.6.1 creates an empty owner-owned plugins directory on
                # first start. It holds no customization while empty; any
                # installed plugin, symlink or file stays fail-closed.
                try:
                    info = path.lstat()
                    if (
                        stat.S_ISDIR(info.st_mode)
                        and info.st_uid == os.getuid()
                        and next(path.iterdir(), None) is None
                    ):
                        continue
                except OSError:
                    pass
            raise ProviderConfigError("Gemini's dedicated chat home contains unexpected customization files.")
        # agy 1.6.1 creates this default on first use. Reject custom plugin policy.
        config_path = cfg_dir / "config.json"
        if config_path.exists() or config_path.is_symlink():
            config = _read_runtime_config(config_path)
            if config != {}:
                # JSON true and the number 1 compare equal in Python.
                if (
                    not isinstance(config, dict)
                    or config != {"plugins": {"swarm": {"enabled": True}}}
                    or config["plugins"]["swarm"]["enabled"] is not True
                ):
                    raise ProviderConfigError("Gemini's dedicated config.json contains unexpected customization.")
        # agy 1.6.1 touches an empty 0-byte mcp_config.json on first start.
        mcp_cfg = cfg_dir / "mcp_config.json"
        if mcp_cfg.exists() or mcp_cfg.is_symlink():
            if _read_runtime_config(mcp_cfg, allow_empty=True) not in ({}, {"mcpServers": {}}):
                raise ProviderConfigError("Gemini's dedicated chat home contains unexpected MCP servers.")
    cli_dir = dot_gemini / "antigravity-cli"
    if cli_dir.is_symlink():
        raise ProviderConfigError("Gemini's dedicated chat home must not symlink antigravity-cli.")
    if cli_dir.exists():
        for name in _DISALLOWED_CLI_ENTRIES:
            path = cli_dir / name
            if path.exists() or path.is_symlink():
                raise ProviderConfigError("Gemini's dedicated chat home contains unexpected CLI customizations.")
        settings_path = cli_dir / "settings.json"
        if settings_path.exists() or settings_path.is_symlink():
            try:
                info = settings_path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ProviderConfigError("Gemini's dedicated settings.json must be an owner-only regular file.")
                active = loads_strict(read_verified_private_file(settings_path))
            except ProviderConfigError:
                raise
            except (OSError, ValueError, RecursionError) as exc:
                raise ProviderConfigError("Gemini's dedicated settings.json could not be verified.") from exc
            if not isinstance(active, dict) or (_DISALLOWED_SETTINGS_KEYS & active.keys()):
                raise ProviderConfigError(
                    "Gemini's dedicated settings.json contains restricted policy or provider overrides."
                )


def gemini_env(binary: str) -> dict[str, str]:
    """Minimal environment for Gemini turns; enforces clean home, verified version, and sign-in."""
    env = gemini_fence_env()
    home = Path(env["HOME"])
    _require_clean_gemini_home(home)
    version = gemini_version(binary, env)
    if version not in GEMINI_VERIFIED_VERSIONS:
        from learning_os.adapters import agent_admission

        if not agent_admission.is_admitted("gemini", binary, version):
            from learning_os.adapters.obsidian_chat_provider import UnverifiedVersionError

            raise UnverifiedVersionError(
                f"Antigravity CLI {version} is not verified for the confined chat. "
                f"Use a verified version ({', '.join(sorted(GEMINI_VERIFIED_VERSIONS))}) "
                "or start a new chat with /use codex."
            )
    signed_in, _detail = gemini_auth_status(binary, env)
    if not signed_in:
        raise ProviderConfigError(
            "Gemini needs Google sign-in in its dedicated LearningOS home. "
            f"Run `HOME=~/{GEMINI_HOME_REL} agy login` outside chat, or start a new chat with /use codex."
        )
    return env


def gemini_fence_env() -> dict[str, str]:
    """Environment for the Gemini confinement fence without the admission gate."""
    return _base_env()


def gemini_probe_version(binary: str) -> str:
    """Read the Antigravity CLI version with the same clean environment used for a turn."""
    return gemini_version(binary, gemini_fence_env())


def load_gemini_config(_root: Path) -> ProviderConfig:
    """Default Gemini model and effort; overridden by ``providers.gemini`` in chat config."""
    return DEFAULT_GEMINI_CONFIG


def load_gemini_study_prompt() -> tuple[Path, bytes]:
    """Validate and read the packaged static Gemini academic system prompt, failing closed."""
    try:
        with _STUDY_PROMPT.open("rb") as stream:
            data = stream.read(_STUDY_PROMPT_MAX_BYTES + 1)
        if len(data) > _STUDY_PROMPT_MAX_BYTES or not data.decode("utf-8").strip():
            raise ValueError("invalid study prompt")
    except (OSError, ValueError) as exc:
        raise ProviderConfigError("Gemini study prompt unavailable. Check the Core installation.") from exc
    return _STUDY_PROMPT, data


def encode_gemini_stdin(prompt: str) -> str:
    """Wrap one user turn prompt for ``agy --input-format stream-json``."""
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def create_turn_scratch() -> Path:
    """Create a fresh owner-only per-turn folder for Gemini's ephemeral workspace and Seatbelt files."""
    return Path(tempfile.mkdtemp(prefix=_SCRATCH_PREFIX, dir=_SCRATCH_PARENT))


def remove_turn_scratch(scratch: Path) -> None:
    """Remove a folder ``create_turn_scratch`` created; refuse any other path."""
    name = scratch.name
    if scratch.parent != _SCRATCH_PARENT or not name.startswith(_SCRATCH_PREFIX) or scratch.is_symlink():
        raise ProviderConfigError(f"Refusing to remove an unrecognized Gemini scratch path: {scratch}")
    shutil.rmtree(_SCRATCH_PARENT / name, ignore_errors=True)


def endpoint_profile(
    root: Path,
    read_roots: Sequence[Path],
    scratch: Path,
) -> str:
    """Build a deny-default macOS Seatbelt profile for the typed MCP read worker."""
    base = (
        str(root.resolve()),
        str((root.parent / "materials").resolve()),
        "/System",
        "/usr",
        "/opt/homebrew",
        "/bin",
        "/Library/Apple",
        "/Library/Developer/CommandLineTools",
        str(Path(sys.base_prefix).resolve()),
    )
    extra = extra_read_paths(read_roots, base)
    roots = (*base, *extra, *page_card_paths(root.resolve()), str(scratch.resolve()))
    ancestors = " ".join(f"(path-ancestors {json.dumps(path, ensure_ascii=False)})" for path in roots)
    reads = " ".join(f"(subpath {json.dumps(path, ensure_ascii=False)})" for path in roots)
    writable = " ".join(
        f"(subpath {json.dumps(path, ensure_ascii=False)})"
        for path in (str(scratch.resolve()), *chat_write_paths(root), *page_card_paths(root.resolve()))
    )
    sealed = str(root.resolve() / ".git/learningos/sealed-requests")
    return (
        "(version 1)\n"
        "(deny default)\n"
        '(import "dyld-support.sb")\n'
        "(allow process-exec process-fork sysctl-read)\n"
        "(allow signal (target same-sandbox))\n"
        f"(allow file-read-metadata file-test-existence {ancestors})\n"
        f"(allow file-map-executable {reads})\n"
        f'(allow file-read* file-test-existence {reads} (literal "/dev/null") (literal "/dev/urandom"))\n'
        f'(deny file-read* (subpath {json.dumps(sealed, ensure_ascii=False)}))\n'
        f'(allow file-write* {writable} (literal "/dev/null"))\n'
        "(deny network*)\n"
    )


def _agent_markdown(system_prompt_bytes: bytes) -> bytes:
    body = system_prompt_bytes.decode("utf-8").strip()
    document = (
        "---\n"
        "name: learningos\n"
        "description: Confined LearningOS academic research assistant.\n"
        "excludeDefaultComponents: true\n"
        "mainAgent: true\n"
        "subagent: false\n"
        "tools:\n"
        "  - finish\n"
        "---\n"
        f"{body}\n"
    )
    return document.encode("utf-8")


def configure_turn(
    root: Path,
    scratch: Path,
    scope: Scope,
    read_roots: Sequence[Path],
    *,
    has_research: bool = False,
) -> Path:
    """Materialize the per-turn Seatbelt profile, typed MCP worker config, and custom agent."""
    if sys.platform != "darwin":
        raise ProviderConfigError("The confined Gemini chat backend currently requires macOS Seatbelt.")
    if not read_roots:
        raise ProviderConfigError("Gemini requires a verified turn research view.")
    _prompt_path, prompt_bytes = load_gemini_study_prompt()
    endpoint_scratch = private_directory(scratch / "read")
    profile = scratch / "read.sb"
    python = root / ".venv/bin/python"
    if not python.is_file():
        python = Path(sys.executable)
    endpoint = Path(__file__).with_name("obsidian_chat_gemini_read.py")
    prepare_page_store(root)
    write_private(profile, endpoint_profile(root, read_roots, endpoint_scratch).encode("utf-8"))

    turn_ws = private_directory(scratch / "workspace")
    agents_dir = private_directory(turn_ws / ".agents")
    agent_dir = private_directory(agents_dir / "agents")
    learningos_dir = private_directory(agent_dir / "learningos")

    # Launch the typed read worker through `env -i` so it inherits zero parent credentials,
    # then wrap it in LearningOS's deny-default zero-network Seatbelt profile.
    worker_args = [
        "-i",
        f"PATH={_PATH}",
        f"HOME={endpoint_scratch}",
        f"TMPDIR={endpoint_scratch}",
        "GIT_CONFIG_GLOBAL=/dev/null",
        "GIT_CONFIG_NOSYSTEM=1",
        "PYTHONDONTWRITEBYTECODE=1",
        f"LOS_RESEARCH_VIEW={read_roots[0].resolve()}",
        "LOS_REPLY=text",
        *([f"LOS_OPEN_LECTURE={scope.unit_id}"] if scope.unit_id else []),
        "/usr/bin/sandbox-exec",
        "-f",
        str(profile),
        str(python),
        "-B",
        "-I",
        str(endpoint),
        str(root.resolve()),
        scope.module_id or "",
        scope.unit_id or "",
        scope.workspace_id or "",
        scope.stage_id or "",
        "1" if has_research else "0",
    ]
    mcp_config = {
        "mcpServers": {
            "learningos": {
                "command": "/usr/bin/env",
                "args": worker_args,
            },
        },
    }
    write_private(agents_dir / "mcp_config.json", (json.dumps(mcp_config, indent=2) + "\n").encode("utf-8"))
    write_private(learningos_dir / "agent.md", _agent_markdown(prompt_bytes))
    return turn_ws


def gemini_settings(turn_workspace: Path) -> dict[str, object]:
    """Transient inline ``--settings`` for ``agy``: deny built-in tools, allow only ``learningos`` MCP."""
    return {
        "disableSlashCommands": True,
        "allowNonWorkspaceAccess": False,
        "toolPermission": "request-review",
        "permissions": {
            "allow": ["mcp(learningos/*)"],
            "deny": ["command(*)", "read_file(*)", "write_file(*)", "edit_file(*)"],
        },
        "trustedWorkspaces": [str(turn_workspace.resolve())],
    }


def gemini_argv(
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
    """Build the confined ``agy`` argv for a first or resumed LearningOS protocol turn."""
    del root, extra_read_roots
    if web:
        raise ProviderConfigError("Web search is not available with Gemini in this chat.")
    if schema_path is None or turn_scratch is None:
        raise ProviderConfigError("Gemini requires a confined LearningOS protocol turn with a private turn folder.")
    resolved = DEFAULT_GEMINI_CONFIG if config is None else config
    if not resolved.model or resolved.effort not in GEMINI_EFFORTS:
        raise ProviderConfigError("The LearningOS Gemini model configuration is invalid.")
    if session_id is not None and not is_valid_gemini_session_id(session_id):
        raise ProviderConfigError("The saved Gemini conversation id is invalid.")
    turn_ws = turn_scratch / "workspace"
    if not (turn_ws / ".agents/mcp_config.json").is_file() or not (
        turn_ws / ".agents/agents/learningos/agent.md"
    ).is_file():
        raise ProviderConfigError("Gemini turn workspace was not prepared before launch.")
    settings = gemini_settings(turn_ws)
    argv = [
        "/usr/bin/env",
        "-C",
        str(turn_ws.resolve()),
        os.path.realpath(binary),
        "--no-server",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--agent",
        "learningos",
        "--disable-slash-commands",
        "--print-timeout",
        f"{int(TURN_TIMEOUT)}s",
        "--json-schema",
        str(schema_path.resolve()),
        "--model",
        resolved.model,
        "--settings",
        json.dumps(settings, separators=(",", ":"), sort_keys=True),
    ]
    if resolved.effort != "none":
        argv.extend(("--effort", resolved.effort))
    if session_id is not None:
        argv.extend(("--conversation", session_id))
    return argv


def is_valid_gemini_session_id(value: object) -> TypeGuard[str]:
    """Antigravity CLI conversation ids are lower-case UUIDs."""
    return isinstance(value, str) and UUID_RE.fullmatch(value) is not None


def _extract_usage(raw: object) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    fields = {
        key: raw.get(key)
        for key in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
        if key in raw
    }
    return reported_usage(fields)


def _validate_structured_output(structured: object) -> str:
    if not isinstance(structured, dict):
        return ""
    settled = settle_noted(settle_around(structured)[0])
    validator = load_standalone_validator(_ANSWER_SCHEMA, local_references=False)
    if not validator.is_valid(settled):
        return ""
    answer_md = settled.get("answer_markdown")
    if not isinstance(answer_md, str) or (not answer_md.strip() and settled.get("proposal") is None):
        return ""
    return json.dumps(settled, ensure_ascii=False)


class GeminiFailure(StrEnum):
    """Fixed local outcomes. Provider messages never select a failure kind."""

    REQUEST = "Gemini request failed. Check the chat configuration and try again."
    TIMEOUT = f"Gemini timed out after {TURN_TIMEOUT / 60:g} minutes. Narrow the question and retry."
    RESUME = "Gemini could not start the saved conversation. Type /reset or start a new chat."
    AUTH = (
        "Gemini authentication failed or expired. "
        f"Run `HOME=~/{GEMINI_HOME_REL} agy login` outside chat, or start a new chat with /use codex."
    )
    ACCESS = "Gemini denied access for this account or model. Check eligibility or use /use codex."
    MODEL = "Gemini could not use this model or effort setting. Check providers.gemini in the chat configuration."
    LIMIT = "Gemini rate limit or quota reached. Wait briefly and try again, or use /use codex."
    SERVICE = "Gemini service is temporarily unavailable. Try again shortly."


_HTTP_FAILURES = {
    (401, "UNAUTHENTICATED"): GeminiFailure.AUTH,
    (403, "PERMISSION_DENIED"): GeminiFailure.ACCESS,
    (404, "NOT_FOUND"): GeminiFailure.MODEL,
    (429, "RESOURCE_EXHAUSTED"): GeminiFailure.LIMIT,
    (500, "INTERNAL"): GeminiFailure.SERVICE,
    (502, "UNAVAILABLE"): GeminiFailure.SERVICE,
    (503, "UNAVAILABLE"): GeminiFailure.SERVICE,
    (504, "DEADLINE_EXCEEDED"): GeminiFailure.TIMEOUT,
}


def gemini_request_failure(tail: bytes) -> GeminiFailure:
    """agy 1.6.1 emits typed diagnostics only in the final AGY_ERROR stderr record."""
    prefix = b"AGY_ERROR: "
    lines = tail.splitlines()
    if not lines or not lines[-1].startswith(prefix) or any(line.startswith(prefix) for line in lines[:-1]):
        return GeminiFailure.REQUEST
    try:
        diagnostic = loads_strict(lines[-1][len(prefix):])
    except ValueError:
        return GeminiFailure.REQUEST
    if not isinstance(diagnostic, dict) or diagnostic.get("code_kind") != "http":
        return GeminiFailure.REQUEST
    code, status = diagnostic.get("error_code"), diagnostic.get("status")
    if type(code) is not int or not isinstance(status, str):
        return GeminiFailure.REQUEST
    return _HTTP_FAILURES.get((code, status), GeminiFailure.REQUEST)


def _accept_tool_step(step: dict[str, object]) -> bool:
    """Only finish and the scoped LearningOS worker are allowed by the study prompt."""
    tool_name = step.get("tool_name")
    if tool_name == "finish":
        return True
    if tool_name != "call_mcp_tool":
        return False
    tool_info = step.get("tool_info")
    params = tool_info.get("parameters") if isinstance(tool_info, dict) else None
    if (
        not isinstance(params, dict)
        or params.get("ServerName") != "learningos"
        or params.get("ToolName") != GEMINI_READ_TOOL
    ):
        return False
    if step.get("state") != "ACTIVE":
        return True
    arguments = params.get("Arguments")
    operation = arguments.get("operation") if isinstance(arguments, dict) else None
    if isinstance(operation, str):
        note_progress(_OPERATION_ACTIVITY.get(operation, "reading LearningOS records"))
    else:
        note_progress("reading LearningOS records")
    return True


def read_gemini_events(
    stdout: IO[bytes],
    deadline: float,
    on_session: Callable[[object], None],
    recorder: TurnRecorder,
    *,
    timeout: float = TURN_TIMEOUT,
) -> str:
    """Parse ``agy --output-format stream-json`` events strictly and fail closed on anomalies.

    Requires one ``init`` event carrying a valid conversation UUID (except for fast missing-
    conversation errors which emit only a terminal ``result``), rejects any unauthorized tool
    invocation or event trailing after ``result``, validates ``structured_output`` against
    ``obsidian_chat_answer.schema.json``, and retains ``result.usage`` even on failed turns.
    """
    session: str | None = None
    terminal: dict[str, object] | None = None
    invalid = False
    unauthorized_tool = False

    def on_event(event: dict[str, object]) -> None:
        nonlocal session, terminal, invalid, unauthorized_tool
        kind = event.get("event")
        if terminal is not None:
            invalid = True
            return
        if kind == "init":
            conv_id = event.get("conversation_id")
            on_session(conv_id)
            if session is not None or not is_valid_gemini_session_id(conv_id):
                invalid = True
            else:
                session = conv_id
            return
        if kind == "step_update":
            step = event.get("step_update")
            if session is None or not isinstance(step, dict):
                invalid = True
                return
            conv_id = step.get("conversation_id")
            if conv_id != session:
                invalid = True
                on_session(conv_id)
                return
            if "subagent_info" in step or step.get("step_type") == "subagent":
                unauthorized_tool = True
            elif step.get("step_type") == "tool" and not _accept_tool_step(step):
                unauthorized_tool = True
            return
        if kind == "result":
            res = event.get("result")
            if not isinstance(res, dict):
                invalid = True
                return
            terminal = res
            usage = _extract_usage(res.get("usage"))
            if usage is not None:
                recorder.usage = usage
            conv_id = res.get("conversation_id")
            if session is not None and conv_id != session:
                invalid = True
                on_session(conv_id)
            return
        invalid = True

    intact = read_jsonl_events(stdout, deadline, on_event, provider="gemini", timeout=timeout, max_line=_MAX_LINE)
    # Drain through EOF to retain terminal usage, even when a record was unreadable.
    if not intact:
        invalid = True
    if terminal is None:
        recorder.outcome = "Gemini ended its output before its result event"
        return ""
    if unauthorized_tool:
        recorder.outcome = "Gemini attempted to invoke an unavailable tool"
        return ""
    # A failed resume can terminate before init. No error prose is needed.
    turns = terminal.get("num_turns")
    if (
        not invalid
        and session is None
        and terminal.get("status") == "ERROR"
        and terminal.get("finished_reason") == "error"
        and is_valid_gemini_session_id(terminal.get("conversation_id"))
        and type(turns) is int and turns == 0
    ):
        recorder.outcome = GeminiFailure.RESUME
        return ""
    if invalid or session is None:
        recorder.outcome = "Gemini returned an inconsistent session or event sequence"
        return ""
    if terminal.get("status") != "SUCCESS":
        if terminal.get("status") != "ERROR":
            recorder.outcome = "Gemini returned an unknown result status"
        elif terminal.get("finished_reason") == "print_timeout":
            recorder.outcome = GeminiFailure.TIMEOUT
        else:
            recorder.outcome = GeminiFailure.REQUEST
        return ""
    answer = _validate_structured_output(terminal.get("structured_output"))
    if not answer:
        recorder.outcome = "Gemini did not return a valid structured answer"
        return ""
    recorder.outcome = TURN_COMPLETED
    return answer


def gemini_status_label(*, experimental_enabled: bool) -> str:
    """Zero-model runtime status for ``/status`` distinguishing available/experimental/unconfigured/blocked."""
    if sys.platform != "darwin":
        return "blocked (requires macOS Seatbelt)"
    binary = gemini_binary()
    if binary is None:
        return "unconfigured (Antigravity CLI `agy` not found)"
    if not (_account_home() / GEMINI_HOME_REL).exists():
        return f"unconfigured (run `HOME=~/{GEMINI_HOME_REL} agy login`)"
    try:
        env = _base_env()
        _require_clean_gemini_home(Path(env["HOME"]))
        version = gemini_version(binary, env)
    except ProviderConfigError:
        return "blocked (dedicated Gemini home or runtime check failed)"
    if version not in GEMINI_VERIFIED_VERSIONS:
        return f"blocked (unsupported agy {version}; verified: {', '.join(sorted(GEMINI_VERIFIED_VERSIONS))})"
    signed_in, _detail = gemini_auth_status(binary, env)
    if not signed_in:
        return f"unconfigured (run `HOME=~/{GEMINI_HOME_REL} agy login`)"
    if not experimental_enabled:
        return f"experimental (disabled; set `experimental_gemini: true` in obsidian-chat.json; agy {version})"
    return f"experimental (enabled; agy {version})"


class GeminiProvider:
    """Confined Antigravity CLI (``agy``) backend implementing ``ChatProvider``."""

    name = "gemini"
    gateway_channel = "codex"
    request_id_prefix = "gemini-"

    @property
    def usage_scope(self) -> UsageScope:
        """Verified on ``agy 1.6.1``: ``result.usage`` accumulates over the conversation."""
        return "conversation"

    def discover_binary(self) -> str | None:
        return gemini_binary()

    def load_config(self, root: Path) -> ProviderConfig:
        return load_gemini_config(root)

    def build_env(self, binary: str) -> dict[str, str]:
        return gemini_env(binary)

    def prepare_turn(
        self,
        *,
        root: Path,
        scope: Scope,
        read_roots: Sequence[Path],
        has_research: bool,
    ) -> tuple[Path | None, dict[str, str]]:
        home = gemini_home()
        _require_clean_gemini_home(home)
        scratch = create_turn_scratch()
        try:
            configure_turn(root, scratch, scope, read_roots, has_research=has_research)
        except BaseException:
            remove_turn_scratch(scratch)
            raise
        return scratch, {"TMPDIR": str(scratch)}

    def finish_turn(self, scratch: Path | None) -> None:
        if scratch is None:
            return
        remove_turn_scratch(scratch)

    def worker_cleanup_uncertain(self, scratch: Path) -> bool:
        """Return True if the turn's read worker left or could not verify cleanup state."""
        read_dir = scratch / "read"
        marker = read_dir / UNCERTAIN_CLEANUP_MARKER
        try:
            read_info = read_dir.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if not stat.S_ISDIR(read_info.st_mode) or (stat.S_IMODE(read_info.st_mode) & 0o700) != 0o700:
            return True
        try:
            marker.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return True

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
        study_prompt: bool = False,
    ) -> list[str]:
        del study_prompt
        return gemini_argv(
            binary,
            root,
            session_id,
            schema_path,
            web=web,
            config=config,
            extra_read_roots=extra_read_roots,
            turn_scratch=turn_scratch,
        )

    def is_valid_session_id(self, value: object) -> TypeGuard[str]:
        return is_valid_gemini_session_id(value)

    def read_events(
        self,
        stdout: IO[bytes],
        deadline: float,
        on_session: Callable[[object], None],
        recorder: TurnRecorder,
    ) -> str:
        return read_gemini_events(stdout, deadline, on_session, recorder)

    def refine_failure(self, outcome: str | None, stderr_path: Path) -> str | None:
        """Refine only a terminal request error, never a protocol or tool refusal."""
        if outcome is not GeminiFailure.REQUEST:
            return outcome
        try:
            return gemini_request_failure(read_tail(stderr_path, 16 * 1024))
        except OSError:
            return outcome

    def failure_message(self, status: int, outcome: str | None) -> str:
        """Keep raw stderr and model content out of the host, including on nonzero exits."""
        if status == 124:
            return GeminiFailure.TIMEOUT
        if status in (130, 143):
            return "Gemini was interrupted. Send the message again when ready."
        if outcome and outcome != TURN_COMPLETED:
            return f"The Gemini turn did not complete. {outcome}"
        return "Gemini stopped unexpectedly. No answer was kept. Try again."

    def normalize_answer(self, raw: str) -> tuple[str, object]:
        return normalize_structured_answer(raw)


GEMINI_PROVIDER = GeminiProvider()
