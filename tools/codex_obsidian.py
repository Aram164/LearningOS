#!/usr/bin/env python3
"""Read-only Codex entry point for Agentic Copilot."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from learning_os.adapters.obsidian_chat import (  # noqa: E402
    PROTOCOL,
    ChatRequestError,
    controller_message,
    model_prompt,
    read_request,
    run_model_turn,
)


def codex_binary() -> str | None:
    configured = os.environ.get("LEARNINGOS_CODEX_BIN")
    candidates = [
        configured,
        shutil.which("codex"),
        "/Applications/ChatGPT.app/Contents/Resources/codex",
        "/Applications/Codex.app/Contents/Resources/codex",
    ]
    return next((candidate for candidate in candidates
                 if candidate and Path(candidate).is_file()), None)


def build_parser() -> argparse.ArgumentParser:
    """The tool's CLI surface (SPEC §7.4, PLAN D11)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "prompt", nargs="?",
        help="the prompt to send to the Codex CLI "
             "(pass after -- when it starts with a dash)")
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--protocol", PROTOCOL]:
        try:
            request = read_request(sys.stdin.buffer, root=ROOT)
        except ChatRequestError as exc:
            print(f"LearningOS: {exc}")
            return 2
        if controller_message(request.user_message):
            print("LearningOS: controller actions are unavailable in this build")
            return 2
        if request.resume:
            print("LearningOS: no saved conversation is available for this chat")
            return 2
        prompt = model_prompt(request)
    else:
        args = build_parser().parse_args(argv)
        if args.prompt is None or not args.prompt.strip():
            print("learningos-codex: expected one prompt argument", file=sys.stderr)
            return 2
        prompt = args.prompt
        print("LearningOS chat patch not installed: this chat forgets every message and cannot apply changes",
              flush=True)
    binary = codex_binary()
    if binary is None:
        print("learningos-codex: Codex CLI not found", file=sys.stderr)
        return 2

    cmd = [binary, "exec", "--ephemeral", "--color", "never", "--ignore-user-config", "--ignore-rules",
           "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"',
           "-C", str(ROOT), "-"]
    return run_model_turn(ROOT, cmd, prompt)


if __name__ == "__main__":
    raise SystemExit(main())
