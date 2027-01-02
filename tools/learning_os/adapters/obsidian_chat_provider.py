"""Narrow provider boundary and Codex reference backend for Obsidian chat."""

from __future__ import annotations

import json
import os
import pwd
import re
import selectors
import shlex
import shutil
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal, Protocol, TypeGuard

from learning_os.adapters.obsidian_chat_core import Scope
from learning_os.store.strict_json import loads_strict

DEPUTY_FEATURES = (
    "computer_use", "browser_use", "browser_use_external", "in_app_browser",
    "apps", "plugins", "hooks", "goals", "multi_agent",
)
TURN_TIMEOUT = 600.0
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
VALID_EFFORTS = _EFFORTS
DEFAULT_PROVIDER = "codex"
SUPPORTED_PROVIDERS = frozenset({"codex", "claude", "gemini"})
VERIFIED_PROVIDERS: frozenset[str] = frozenset({"codex", "claude"})
EXPERIMENTAL_PROVIDERS: frozenset[str] = frozenset({"gemini"})


_USAGE_MAX_FIELDS = 16

#: RECE Phase 5: the controller's per-turn activity sink. Readers pass it a label from
#: ``progress_activity`` only, never provider text; ``None`` (the default) disables progress.
TURN_PROGRESS: ContextVar[Callable[[str], None] | None] = ContextVar("learningos_turn_progress", default=None)
#: Phase 4: the controller's per-turn managed-read evidence sink. The Codex reader passes it
#: each ``turn.started`` and each ``mcp_tool_call`` item event, never command output or
#: assistant text; ``None`` (the default) disables it. The sink must not raise.
TURN_EVIDENCE: ContextVar[Callable[[str, Mapping[str, object]], None] | None] = ContextVar(
    "learningos_turn_evidence", default=None
)

_ACTIVITY = {
    "research-context": "searching the library", "material-search": "searching the library",
    "research-search": "searching the library", "search": "searching the library",
    "material-span": "reading PDF pages", "note-read": "reading notes",
    "research-inspect": "reading research records", "inspect": "reading LearningOS records",
    "bootstrap": "reading LearningOS records", "capabilities": "checking LearningOS capabilities",
}


def progress_activity(command: object) -> str:
    """A fixed label for one command, from the ``los`` operation it runs; never its text.

    ``codex exec --json`` reports the command as one shell string; Codex's rollout records the
    argv list (``[shell, "-lc", script]``). Both shapes are read.
    """
    if isinstance(command, list) and all(isinstance(part, str) for part in command):
        command = shlex.join(command)
    if not isinstance(command, str) or len(command) > 65536:
        return "running a command"
    try:
        tokens = shlex.split(command)
        if len(tokens) >= 3 and tokens[1] in ("-lc", "-c"):
            tokens = shlex.split(tokens[2])
    except ValueError:
        return "running a command"
    for index, token in enumerate(tokens[:-1]):
        if token == "los" or token.endswith("/los"):
            return _ACTIVITY.get(tokens[index + 1], "running LearningOS")
    return "running a command"


def note_progress(label: str) -> None:
    """Report one activity to the turn's sink, if any; a sink failure never fails the turn."""
    sink = TURN_PROGRESS.get()
    if sink is not None:
        try:
            sink(label)
        except Exception:  # noqa: BLE001 - progress is advisory; the answer path must not depend on it
            TURN_PROGRESS.set(None)


def note_evidence(kind: str, item: Mapping[str, object]) -> None:
    """Pass one turn boundary or managed-tool item event to the turn's evidence sink, if any."""
    sink = TURN_EVIDENCE.get()
    if sink is not None:
        sink(kind, item)


TURN_COMPLETED = "completed"
_MAX_EVENT_LINE = 8 * 1024 * 1024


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


class UnverifiedVersionError(ProviderConfigError):
    """The provider binary reports a version neither listed nor admitted by proof."""


@dataclass(frozen=True)
class ProviderConfig:
    model: str
    effort: str


UsageScope = Literal["conversation", "turn"]


@dataclass(slots=True)
class TurnRecorder:
    """Controller-owned per-turn terminal observations preserved across reader exceptions."""

    usage: dict[str, int] | None = None
    outcome: str | None = None
    compacted: bool | None = None
    largest_input_tokens: int | None = None


class ChatProvider(Protocol):
    """Minimal plumbing boundary for Obsidian chat backends.

    This protocol abstracts binary discovery, per-turn preparation and cleanup,
    launch flags, session IDs, and output parsing. It does not itself supply
    filesystem or network confinement: any future provider must bring its own
    inherited OS sandbox verified by equivalents of spike tests S-1 through S-5
    before enablement.
    """

    name: str
    gateway_channel: str
    request_id_prefix: str

    @property
    def usage_scope(self) -> UsageScope:
        """Whether reported usage covers the whole ``"conversation"`` or one ``"turn"``."""
        ...

    def discover_binary(self) -> str | None:
        """Locate the configured CLI binary on the host."""
        ...

    def load_config(self, root: Path) -> ProviderConfig:
        """Load the pinned project model configuration."""
        ...

    def build_env(self, binary: str) -> dict[str, str]:
        """Build the minimal clean environment for launching the provider."""
        ...

    def prepare_turn(
        self,
        *,
        root: Path,
        scope: Scope,
        read_roots: Sequence[Path],
        has_research: bool,
    ) -> tuple[Path | None, dict[str, str]]:
        """Prepare provider-local per-turn scratch and process-only environment variables."""
        ...

    def finish_turn(self, scratch: Path | None) -> None:
        """Release any provider-local turn resources after the child process group exits."""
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
        study_prompt: bool = False,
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
        recorder: TurnRecorder,
    ) -> str:
        """Consume provider output events, surfacing session ids and raw answer text."""
        ...

    def normalize_answer(self, raw: str) -> tuple[str, object]:
        """Extract assistant markdown and optional structured proposal from raw output."""
        ...


def normalize_structured_answer(raw: str) -> tuple[str, object]:
    """Parse structured JSON answer {answer_markdown, proposal} or fall back to plain text."""
    try:
        result: object = loads_strict(raw)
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


#: Codex builds whose ``permissions.phase-a.*`` sandbox flags were verified for the chat (#113):
#: S-5/S-6 and the D-14 effect test (``tests/test_obsidian_chat_security.py``) ran on 0.177.4.
#: A Codex upgrade can change what those flags mean under an unchanged Core commit, so other
#: builds are refused for model turns until that test passes on them and they join this set.
#: D-14, research-view confinement and git/semantic effects passed on 0.179.0 (macOS).
CODEX_VERIFIED_VERSIONS = frozenset({"0.177.4", "0.179.0"})
_CODEX_VERSION_CACHE: dict[tuple[str, int, int], str] = {}


def _reported_codex_version(output: str) -> str | None:
    """Extract ``X.Y.Z`` from ``codex --version`` without compiling a regex (A3)."""
    parts = output.strip().split(" ")
    if len(parts) != 2 or parts[0] != "codex-cli":
        return None
    fields = parts[1].split(".")
    if len(fields) != 3 or not all(field.isascii() and field.isdigit() for field in fields):
        return None
    return parts[1]


def codex_version(binary: str, env: dict[str, str]) -> str:
    """Return the ``X.Y.Z`` a Codex executable reports, cached per resolved file identity."""
    resolved = os.path.realpath(binary)
    try:
        info = os.stat(resolved)
    except OSError as exc:
        raise ProviderConfigError(f"Codex CLI is not readable ({exc}).") from exc
    key = (resolved, info.st_mtime_ns, info.st_size)
    cached = _CODEX_VERSION_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        proc = subprocess.run([resolved, "--version"], capture_output=True, text=True, env=env,
                              stdin=subprocess.DEVNULL,
                              timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProviderConfigError(f"Codex did not report its version ({exc}).") from exc
    version = _reported_codex_version(proc.stdout) if proc.returncode == 0 else None
    if version is None:
        raise ProviderConfigError("Codex did not report its version.")
    _CODEX_VERSION_CACHE[key] = version
    return version


def codex_env(binary: str) -> dict[str, str]:
    """Minimal environment allowlist for Codex model turns; refuses unverified Codex builds (#113)."""
    env = codex_fence_env(binary)
    version = codex_version(binary, env)
    if version not in CODEX_VERIFIED_VERSIONS:
        from learning_os.adapters import agent_admission

        if not agent_admission.is_admitted("codex", binary, version):
            raise UnverifiedVersionError(
                f"Codex {version} is not verified for the confined chat. Run the sandbox effect test "
                "(tests/test_obsidian_chat_security.py::test_d14_codex_sandbox_effect_denies_tmp_and_network_allows_roots) "
                "on it, then add it to CODEX_VERIFIED_VERSIONS."
            )
    return env


def codex_fence_env(binary: str) -> dict[str, str]:
    """Environment for the Codex confinement fence without the admission gate (protection-test bootstrap)."""
    return _codex_base_env(binary)


def codex_probe_version(binary: str) -> str:
    """Read the Codex version with the same clean environment used for a turn."""
    return codex_version(binary, codex_fence_env(binary))


def _codex_base_env(binary: str) -> dict[str, str]:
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


def chat_write_paths(root: Path) -> list[str]:
    """What a look-up in the chat may write: ``generated/``, the lock file and the page cards.

    A look-up rebuilds what is out of date. With both closed, looking up a topic failed as
    soon as a note had just been edited, and looking up exercises always failed. Notes,
    records, materials and the sealed approvals beside the lock stay closed.
    """
    resolved = root.resolve()
    lock = resolved / ".git/learningos/operator.lock"
    return [str(resolved / "generated"), *([str(lock)] if lock.is_file() else [])]


def page_card_paths(root: Path) -> list[str]:
    """What saving a page card touches (ADR-035); the rest of the reading memory stays closed."""
    store = root.parent / "reading-memory"
    pages = store / "pages"
    if store.is_symlink() or pages.is_symlink():
        return []
    return [str(pages)]


def prepare_page_store(root: Path) -> None:
    """Only the host can create a missing parent. Never expose its contents."""
    store = root.resolve().parent / "reading-memory"
    if not store.is_symlink() and not store.exists():
        store.mkdir(mode=0o700, exist_ok=True)


def extra_read_paths(extra_read_roots: Sequence[Path], existing_roots: tuple[str, ...]) -> list[str]:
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


def mre_flags(root: Path, scratch: Path) -> list[str]:
    """Start one required, independently confined material_span server per chat turn."""
    prepare_page_store(root)
    python = str(root / ".venv/bin/python")
    args = [
        "-I",
        "-B",
        str(root / "tools/research_confined_server.py"),
        "--page-cards",
        "--core-root",
        str(root),
        "--root",
        str(root),
        "--scratch-dir",
        str(scratch),
        "--python",
        python,
        "--response-format",
        "evidence-v1",
        "--max-concurrent",
        "8",
        "--max-pending",
        "64",
    ]
    settings = {
        "command": python,
        "args": args,
        "required": True,
        "cwd": str(root),
        "startup_timeout_sec": 30,
        "tool_timeout_sec": 240,
        "supports_parallel_tool_calls": True,
        "enabled_tools": ["material_span", "page_card"],
    }
    flags = [
        "--enable",
        "code_mode",
        "--enable",
        "code_mode_only",
        "-c",
        'shell_environment_policy.set.LOS_CHAT_MANAGED_PDF="1"',
    ]
    for key, value in settings.items():
        flags.extend(
            ["-c", f"mcp_servers.learningos_research.{key}={json.dumps(value, ensure_ascii=False)}"]
        )
    return flags


def codex_argv(
    binary: str,
    root: Path,
    thread_id: str | None,
    schema_path: Path | None,
    web: bool = False,
    *,
    config: ProviderConfig | None = None,
    extra_read_roots: Sequence[Path] = (),
    mre_scratch: Path | None = None,
    open_lecture: str | None = None,
) -> list[str]:
    """Build Codex exec / exec resume argv with disabled deputy features.

    Everything is read-only except ``chat_write_paths``.
    """
    resolved = load_codex_config(root) if config is None else config
    web_mode = "live" if web else "disabled"
    roots = (":minimal", str(root.resolve()), str((root.parent / "materials").resolve()),
             "/opt/homebrew", "/usr", "/System", "/Library", "/bin", "/dev")
    extra_paths = extra_read_paths(extra_read_roots, roots)
    denied = (
        "/private/tmp",
        "/private/var/tmp",
        str(root.resolve() / ".git/learningos/sealed-requests"),
    )
    entries = (
        [(path, "read") for path in (*roots, *extra_paths)]
        + [(path, "write") for path in chat_write_paths(root)]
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
    common.extend(("-c", 'shell_environment_policy.set.LOS_REPLY="text"'))
    if open_lecture:
        common.extend(
            ("-c", f"shell_environment_policy.set.LOS_OPEN_LECTURE={json.dumps(open_lecture, ensure_ascii=False)}")
        )
    if mre_scratch is not None:
        common.extend(mre_flags(root, mre_scratch))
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
    return isinstance(value, str) and UUID_RE.fullmatch(value) is not None


def read_jsonl_events(
    stdout: IO[bytes],
    deadline: float,
    on_event: Callable[[dict[str, object]], None],
    *,
    provider: str,
    timeout: float = TURN_TIMEOUT,
    max_line: int = _MAX_EVENT_LINE,
) -> bool:
    """Feed each JSON object line of a provider's event stream to ``on_event``.

    Shared by every provider reader. Lines decode strictly (a duplicated key
    makes the line unreadable, never "last key wins", #123); non-object and
    unreadable lines are skipped. At EOF a final line without a trailing
    newline is still delivered (#115). The deadline, or a line longer than
    ``max_line``, raises ``subprocess.TimeoutExpired``. Return False if any
    nonblank line could not be decoded as an object.
    """
    intact = True
    partial = b""

    def deliver(line: bytes) -> None:
        nonlocal intact
        if len(line) > max_line:
            raise subprocess.TimeoutExpired(provider, timeout)
        try:
            event = loads_strict(line)
        except ValueError:
            event = None
        if isinstance(event, dict):
            on_event(event)
        elif line.strip():
            intact = False

    with selectors.DefaultSelector() as selector:
        selector.register(stdout, selectors.EVENT_READ)
        while selector.select(max(0, deadline - time.monotonic())):
            data = os.read(stdout.fileno(), 65_536)
            if not data:
                if partial.strip():
                    deliver(partial)
                return intact
            lines = (partial + data).split(b"\n")
            partial = lines.pop()
            if len(partial) > max_line or time.monotonic() >= deadline:
                break
            for line in lines:
                deliver(line)
    raise subprocess.TimeoutExpired(provider, timeout)


def read_codex_events(
    stdout: IO[bytes],
    deadline: float,
    on_thread: Callable[[object], None],
    recorder: TurnRecorder,
    *,
    timeout: float = TURN_TIMEOUT,
) -> str:
    """Parse Codex JSONL stream events and return the final agent_message text.

    The turn is complete only when Codex emits ``turn.completed`` and neither
    ``turn.failed`` nor a stream ``error`` event; anything else leaves the
    reason in ``recorder.outcome`` (#115).
    """
    answer = ""
    completed = False
    failure: str | None = None

    def on_event(event: dict[str, object]) -> None:
        nonlocal answer, completed, failure
        kind = event.get("type")
        if kind == "thread.started":
            on_thread(event.get("thread_id"))
        elif kind == "turn.completed":
            completed = True
            usage = reported_usage(event.get("usage"))
            if usage is not None:
                recorder.usage = usage
        elif kind in ("turn.failed", "error") and failure is None:
            failure = f"Codex reported {kind}"
        item = event.get("item")
        if kind == "turn.started":
            note_evidence(kind, {})
        elif (
            kind in ("item.started", "item.completed")
            and isinstance(item, dict)
            and item.get("type") == "mcp_tool_call"
        ):
            note_evidence(kind, item)
        if kind == "item.started" and isinstance(item, dict):
            if item.get("type") == "command_execution":
                note_progress(progress_activity(item.get("command")))
            elif item.get("type") == "web_search":
                note_progress("searching the web")
        if kind == "item.completed" and isinstance(item, dict):
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                answer = item["text"]

    read_jsonl_events(stdout, deadline, on_event, provider="codex", timeout=timeout)
    if failure is not None:
        recorder.outcome = failure
    elif not completed:
        recorder.outcome = "Codex ended its output before turn.completed"
    else:
        recorder.outcome = TURN_COMPLETED
    return answer


class CodexProvider:
    """Reference Codex CLI backend implementing ChatProvider."""

    name = "codex"
    gateway_channel = "codex"
    request_id_prefix = ""

    @property
    def usage_scope(self) -> UsageScope:
        return "conversation"

    def discover_binary(self) -> str | None:
        return codex_binary()

    def load_config(self, root: Path) -> ProviderConfig:
        return load_codex_config(root)

    def build_env(self, binary: str) -> dict[str, str]:
        return codex_env(binary)

    def prepare_turn(
        self,
        *,
        root: Path,
        scope: Scope,
        read_roots: Sequence[Path],
        has_research: bool,
    ) -> tuple[Path | None, dict[str, str]]:
        del root, scope, read_roots, has_research
        return None, {}

    def finish_turn(self, scratch: Path | None) -> None:
        del scratch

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
        open_lecture: str | None = None,
    ) -> list[str]:
        del study_prompt
        return codex_argv(
            binary,
            root,
            session_id,
            schema_path,
            web=web,
            config=config,
            extra_read_roots=extra_read_roots,
            mre_scratch=turn_scratch,
            open_lecture=open_lecture,
        )

    def is_valid_session_id(self, value: object) -> TypeGuard[str]:
        return is_valid_codex_thread_id(value)

    def read_events(
        self,
        stdout: IO[bytes],
        deadline: float,
        on_session: Callable[[object], None],
        recorder: TurnRecorder,
    ) -> str:
        return read_codex_events(stdout, deadline, on_session, recorder)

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


def get_provider(name: str, *, allow_experimental: bool = False) -> ChatProvider:
    """Resolve a verified (or explicitly opted-in experimental) chat provider by name."""
    normalized = name.strip().casefold()
    if normalized not in SUPPORTED_PROVIDERS:
        raise ProviderConfigError(
            f"Unknown chat provider {name!r}. Choose codex, claude, or gemini."
        )
    if normalized not in VERIFIED_PROVIDERS and not (
        allow_experimental and normalized in EXPERIMENTAL_PROVIDERS
    ):
        raise ProviderConfigError(f"{normalized.capitalize()} is not verified for this chat yet.")
    provider = _PROVIDERS.get(normalized)
    if provider is None:
        raise ProviderConfigError(f"{normalized.capitalize()} is not available.")
    return provider


def lookup_registered_provider(
    name: str, *, allow_experimental: bool = False,
) -> ChatProvider | None:
    """Return the registered verified (or opted-in experimental) provider for ``name``, or ``None``."""
    normalized = name.strip().casefold()
    if normalized not in VERIFIED_PROVIDERS and not (
        allow_experimental and normalized in EXPERIMENTAL_PROVIDERS
    ):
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
