"""Narrow provider boundary and Codex reference backend for Obsidian chat."""

from __future__ import annotations

import json
import os
import pwd
import re
import selectors
import shutil
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol, TypeGuard

DEPUTY_FEATURES = (
    "computer_use", "browser_use", "browser_use_external", "in_app_browser",
    "apps", "plugins", "hooks", "goals", "multi_agent",
)
_TURN_TIMEOUT = 600.0
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
VALID_EFFORTS = _EFFORTS
DEFAULT_PROVIDER = "codex"
SUPPORTED_PROVIDERS = frozenset({"codex", "claude", "gemini"})
VERIFIED_PROVIDERS: frozenset[str] = frozenset({"codex", "claude"})


#: Usage the provider reported for the turn just read, if any (U5, C-04). For Codex
#: this is ``turn.completed.usage`` from ``codex exec --json``: the conversation's
#: cumulative token totals, not one call's context (trial evidence, Codex 0.171.0).
TURN_USAGE: ContextVar[dict[str, int] | None] = ContextVar("learningos_turn_usage", default=None)
_USAGE_MAX_FIELDS = 16


def reported_usage(raw: object) -> dict[str, int] | None:
    """Keep only bounded, non-negative integer counters from a provider usage object."""
    if not isinstance(raw, dict):
        return None
    numbers = {
        key: value for key, value in raw.items()
        if isinstance(key, str) and len(key) <= 64 and type(value) is int and value >= 0
    }
    if not numbers or len(numbers) > _USAGE_MAX_FIELDS:
        return None
    return dict(sorted(numbers.items()))


class ProviderConfigError(Exception):
    """A provider binary, configuration, or policy error that refuses the turn."""


@dataclass(frozen=True)
class ProviderConfig:
    model: str
    effort: str


class ChatProvider(Protocol):
    """Minimal plumbing boundary for Obsidian chat backends.

    This protocol abstracts binary discovery, launch flags, session IDs, and
    output parsing. It does not itself supply filesystem or network
    confinement: any future provider must bring its own inherited OS sandbox
    verified by equivalents of spike tests S-1 through S-5 before enablement.

    Optional members, read with ``getattr``: ``prepare_turn()`` returns a
    per-turn private folder (passed back as ``build_argv(turn_scratch=...)``
    and handed to ``finish_turn()`` after the turn) and variables only the
    provider's own process receives; ``usage_scope`` says what reported usage covers, ``"conversation"``
    (the default, Codex) or ``"turn"`` (Claude).
    """

    name: str
    gateway_channel: str
    request_id_prefix: str

    def discover_binary(self) -> str | None:
        """Locate the configured CLI binary on the host."""
        ...

    def load_config(self, root: Path) -> ProviderConfig:
        """Load the pinned project model configuration."""
        ...

    def build_env(self, binary: str) -> dict[str, str]:
        """Build the minimal clean environment for launching the provider."""
        ...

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
        """Build the provider command argv (must enforce inherited OS sandbox where supported)."""
        ...

    def is_valid_session_id(self, value: object) -> TypeGuard[str]:
        """Verify provider-emitted conversation/thread identifiers."""
        ...

    def read_events(
        self,
        stdout: IO[bytes],
        deadline: float,
        on_session: Callable[[object], None],
    ) -> str:
        """Consume provider output events, surfacing session ids and raw answer text."""
        ...

    def normalize_answer(self, raw: str) -> tuple[str, object]:
        """Extract assistant markdown and optional structured proposal from raw output."""
        ...


def normalize_structured_answer(raw: str) -> tuple[str, object]:
    """Parse structured JSON answer {answer_markdown, proposal} or fall back to plain text."""
    try:
        result: object = json.loads(raw)
    except (ValueError, RecursionError):
        result = None
    if isinstance(result, dict) and isinstance(result.get("answer_markdown"), str):
        return _sanitize_assistant_text(result["answer_markdown"]), result.get("proposal")
    return _sanitize_assistant_text(raw), None


def _sanitize_assistant_text(text: str) -> str:
    sanitized = text.replace("<<<", "‹‹‹")
    return re.sub(
        r"learningos checked change",
        "Assistant proposal text",
        sanitized,
        flags=re.IGNORECASE,
    )


def codex_binary() -> str | None:
    """Discover the Codex CLI executable."""
    configured = os.environ.get("LEARNINGOS_CODEX_BIN")
    candidates = [
        configured,
        shutil.which("codex"),
        "/Applications/ChatGPT.app/Contents/Resources/codex",
        "/Applications/Codex.app/Contents/Resources/codex",
    ]
    return next((candidate for candidate in candidates
                 if candidate and Path(candidate).is_file()), None)


def load_codex_config(root: Path) -> ProviderConfig:
    """Read the pinned model and reasoning effort from Core's tracked config."""
    try:
        with (root / ".codex/config.toml").open("rb") as stream:
            settings = tomllib.load(stream)
    except OSError as exc:
        raise ProviderConfigError("The LearningOS Codex model configuration is invalid.") from exc
    model, effort = settings.get("model"), settings.get("model_reasoning_effort")
    if not isinstance(model, str) or not model or not isinstance(effort, str) or effort not in _EFFORTS:
        raise ProviderConfigError("The LearningOS Codex model configuration is invalid.")
    return ProviderConfig(model=model, effort=effort)


def codex_env(binary: str) -> dict[str, str]:
    """Minimal environment allowlist for Codex invocations."""
    account = pwd.getpwuid(os.getuid())
    node = shutil.which("node")
    if node is None:
        raise ProviderConfigError("Codex needs node on this machine.")
    paths = ["/usr/bin", "/bin", "/usr/sbin", "/sbin",
             str(Path(node).resolve().parent), str(Path(binary).parent)]
    return {
        "HOME": account.pw_dir,
        "PATH": os.pathsep.join(dict.fromkeys(paths)),
        "LANG": "en_US.UTF-8",
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "TMPDIR": tempfile.gettempdir(),
        "USER": account.pw_name,
        "LOGNAME": account.pw_name,
    }


_FORBIDDEN_EXTRA_READ_ROOTS = frozenset({
    "/",
    "/private",
    "/private/tmp",
    "/tmp",
    "/private/var",
    "/private/var/tmp",
    "/var",
    "/var/tmp",
})


def _extra_read_paths(extra_read_roots: Sequence[Path], existing_roots: tuple[str, ...]) -> list[str]:
    """Validate and deduplicate additional Seatbelt read-only directories."""
    seen = set(existing_roots)
    home = Path.home().resolve()
    out: list[str] = []
    for candidate in extra_read_roots:
        resolved = Path(candidate).resolve()
        rendered = str(resolved)
        if rendered in _FORBIDDEN_EXTRA_READ_ROOTS or resolved == home:
            raise ProviderConfigError(f"Refusing broad read root in sandbox profile: {rendered}")
        if rendered not in seen:
            seen.add(rendered)
            out.append(rendered)
    return out


def codex_argv(
    binary: str,
    root: Path,
    thread_id: str | None,
    schema_path: Path | None,
    web: bool = False,
    *,
    config: ProviderConfig | None = None,
    extra_read_roots: Sequence[Path] = (),
) -> list[str]:
    """Build read-only Codex exec / exec resume argv with disabled deputy features."""
    resolved = load_codex_config(root) if config is None else config
    web_mode = "live" if web else "disabled"
    roots = (":minimal", str(root.resolve()), str((root.parent / "materials").resolve()),
             "/opt/homebrew", "/usr", "/System", "/Library", "/bin", "/dev")
    extra_paths = _extra_read_paths(extra_read_roots, roots)
    denied = ("/private/tmp", "/private/var/tmp")
    entries = (
        [(path, "read") for path in (*roots, *extra_paths)]
        + [(path, "none") for path in denied]
    )
    reads = ", ".join(
        f'{json.dumps(path, ensure_ascii=False)}={json.dumps(mode)}'
        for path, mode in entries
    )
    common = [
        "--ignore-user-config", "--ignore-rules",
        "-c", f'permissions.phase-a.filesystem={{{reads}}}',
        "-c", "permissions.phase-a.network.enabled=false",
        "-c", 'default_permissions="phase-a"', "-c", 'approval_policy="never"',
        "-c", f'web_search="{web_mode}"',
    ]
    for feature in DEPUTY_FEATURES:
        common.extend(("--disable", feature))
    common.extend(("-m", resolved.model, "-c", f'model_reasoning_effort="{resolved.effort}"'))
    if schema_path is None:
        if thread_id is not None:
            raise ValueError("the ephemeral launcher cannot resume a saved thread")
        return [binary, "exec", "--ephemeral", "--color", "never", *common, "-C", str(root), "-"]
    structured = ["--json", *common, "--output-schema", str(schema_path)]
    if thread_id is None:
        return [binary, "exec", *structured, "-C", str(root), "-"]
    return [binary, "exec", "resume", *structured, thread_id, "-"]


def is_valid_codex_thread_id(value: object) -> TypeGuard[str]:
    """Validate Codex's UUID thread identifier."""
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


def read_codex_events(
    stdout: IO[bytes],
    deadline: float,
    on_thread: Callable[[object], None],
    *,
    timeout: float = _TURN_TIMEOUT,
) -> str:
    """Parse Codex JSONL stream events and return the final agent_message text."""
    partial = b""
    answer = ""
    with selectors.DefaultSelector() as selector:
        selector.register(stdout, selectors.EVENT_READ)
        while selector.select(max(0, deadline - time.monotonic())):
            data = os.read(stdout.fileno(), 65_536)
            if not data:
                return answer
            lines = (partial + data).split(b"\n")
            partial = lines.pop()
            if len(partial) > 8 * 1024 * 1024 or time.monotonic() >= deadline:
                break
            for line in lines:
                try:
                    event: object = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "thread.started":
                    on_thread(event.get("thread_id"))
                if event.get("type") == "turn.completed":
                    usage = reported_usage(event.get("usage"))
                    if usage is not None:
                        TURN_USAGE.set(usage)
                item = event.get("item")
                if event.get("type") == "item.completed" and isinstance(item, dict):
                    if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                        answer = item["text"]
    raise subprocess.TimeoutExpired("codex", timeout)


class CodexProvider:
    """Reference Codex CLI backend implementing ChatProvider."""

    name = "codex"
    gateway_channel = "codex"
    request_id_prefix = ""

    def discover_binary(self) -> str | None:
        return codex_binary()

    def load_config(self, root: Path) -> ProviderConfig:
        return load_codex_config(root)

    def build_env(self, binary: str) -> dict[str, str]:
        return codex_env(binary)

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
        if turn_scratch is not None:
            raise ValueError("Codex has no per-turn folder")
        return codex_argv(
            binary,
            root,
            session_id,
            schema_path,
            web=web,
            config=config,
            extra_read_roots=extra_read_roots,
        )

    def is_valid_session_id(self, value: object) -> TypeGuard[str]:
        return is_valid_codex_thread_id(value)

    def read_events(
        self,
        stdout: IO[bytes],
        deadline: float,
        on_session: Callable[[object], None],
    ) -> str:
        return read_codex_events(stdout, deadline, on_session)

    def normalize_answer(self, raw: str) -> tuple[str, object]:
        return normalize_structured_answer(raw)


CODEX_PROVIDER = CodexProvider()

_PROVIDERS: dict[str, ChatProvider] = {
    CODEX_PROVIDER.name: CODEX_PROVIDER,
}


def register_provider(provider: ChatProvider) -> None:
    """Add a backend to the registry; selecting it still requires ``VERIFIED_PROVIDERS``."""
    if provider.name not in SUPPORTED_PROVIDERS:
        raise ValueError(f"unsupported chat provider {provider.name!r}")
    _PROVIDERS.setdefault(provider.name, provider)


def get_provider(name: str) -> ChatProvider:
    """Resolve a verified chat provider by name."""
    normalized = name.strip().casefold()
    if normalized not in SUPPORTED_PROVIDERS:
        raise ProviderConfigError(
            f"Unknown chat provider {name!r}. Choose codex, claude, or gemini."
        )
    if normalized not in VERIFIED_PROVIDERS:
        raise ProviderConfigError(f"{normalized.capitalize()} is not verified for this chat yet.")
    provider = _PROVIDERS.get(normalized)
    if provider is None:
        raise ProviderConfigError(f"{normalized.capitalize()} is not available.")
    return provider


def lookup_registered_provider(name: str) -> ChatProvider | None:
    """Return the registered verified provider for ``name``, or ``None``."""
    normalized = name.strip().casefold()
    if normalized not in VERIFIED_PROVIDERS:
        return None
    return _PROVIDERS.get(normalized)


def provider_gateway_channel(provider: ChatProvider) -> str:
    """Gateway channel for a provider (stays ``codex`` across all Phase B providers)."""
    value: object = getattr(provider, "gateway_channel", DEFAULT_PROVIDER)
    return value if isinstance(value, str) and value else DEFAULT_PROVIDER


def provider_request_id_prefix(provider: ChatProvider) -> str:
    """Request-ID prefix identifying non-Codex providers in receipts."""
    value: object = getattr(provider, "request_id_prefix", None)
    if isinstance(value, str):
        return value
    return "" if provider.name == DEFAULT_PROVIDER else f"{provider.name}-"
