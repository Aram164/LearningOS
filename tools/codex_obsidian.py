#!/usr/bin/env python3
"""Read-only Codex entry point for Agentic Copilot."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def build_parser() -> argparse.ArgumentParser:
    """The tool's CLI surface (SPEC §7.4, PLAN D11)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "prompt", nargs="?",
        help="the prompt to send to the Codex CLI "
             "(pass after -- when it starts with a dash)")
    return parser


def _setup_error() -> None:
    print(f"LearningOS chat needs Python 3.12+ and its dependencies at {ROOT}/.venv/bin/python. "
          f"Run 'make setup' in {ROOT}.", file=sys.stderr)
    raise SystemExit(2)


def _ensure_repo_python() -> None:
    """Re-enter once before importing Core, including from a newer system Python."""
    retried = os.environ.pop("LEARNINGOS_CHAT_REEXEC", None)
    if sys.version_info >= (3, 12) and Path(sys.prefix).resolve() == (ROOT / ".venv").resolve():
        return
    # Resolving the executable symlink would drop the venv on exec.
    python = ROOT / ".venv/bin/python"
    if retried is None and python.is_file() and os.access(python, os.X_OK):
        os.environ["LEARNINGOS_CHAT_REEXEC"] = "1"
        try:
            os.execv(python, [str(python), __file__, *sys.argv[1:]])
        except OSError:
            os.environ.pop("LEARNINGOS_CHAT_REEXEC", None)
    _setup_error()


if __name__ == "__main__":
    if sys.argv[1:] in (["--help"], ["-h"]):
        build_parser().parse_args()
    _ensure_repo_python()

sys.path.insert(0, str(ROOT / "tools"))

try:
    from learning_os.adapters.obsidian_chat import (
        PROTOCOL,
        ChatRequestError,
        codex_argv,
        codex_env,
        handle_chat,
        load_chat_config,
        read_request,
        run_model_turn,
    )
    from learning_os.adapters.obsidian_chat_core import (
        ChatRefusal,
        chat_state_dir,
        sandbox_markers_present,
    )
    from learning_os.adapters.obsidian_chat_provider import (
        CODEX_PROVIDER,
        ProviderConfigError,
    )
    from learning_os.adapters.obsidian_chat_provider import (
        codex_binary as _discover_codex_binary,
    )
except ImportError:
    if __name__ != "__main__":
        raise
    _setup_error()


def codex_binary() -> str | None:
    return _discover_codex_binary()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--protocol", PROTOCOL]:
        try:
            request = read_request(sys.stdin.buffer, root=ROOT)
        except ChatRequestError as exc:
            print(f"LearningOS: {exc}")
            return 2
        return handle_chat(ROOT, request, codex_binary, provider=CODEX_PROVIDER)
    else:
        args = build_parser().parse_args(argv)
        if args.prompt is None or not args.prompt.strip():
            print("learningos-codex: expected one prompt argument", file=sys.stderr)
            return 2
        prompt = args.prompt
        print("LearningOS chat patch not installed: this chat forgets every message and cannot apply changes",
              flush=True)
    try:
        if sandbox_markers_present(dict(os.environ)):
            raise ChatRefusal("The chat controller must run outside the model sandbox.")
    except ChatRefusal as exc:
        print(f"LearningOS: {exc}", file=sys.stderr)
        return 2
    binary = codex_binary()
    if binary is None:
        print("learningos-codex: Codex CLI not found", file=sys.stderr)
        return 2

    try:
        env = codex_env(binary)
        cmd = codex_argv(binary, ROOT, None, None, load_chat_config(chat_state_dir()))
    except (ChatRefusal, ProviderConfigError, ValueError, OSError) as exc:
        print(f"LearningOS: {exc}", file=sys.stderr)
        return 2
    return run_model_turn(ROOT, cmd, prompt, env, provider=CODEX_PROVIDER)


if __name__ == "__main__":
    raise SystemExit(main())
