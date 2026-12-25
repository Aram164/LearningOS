"""The los process step after parsing: apply --lock-timeout, run the command, and map an escaping failure to its exit."""

from __future__ import annotations

import contextlib
import os
import sys

from learning_os.app.lock import LOS_LOCK_TIMEOUT_ENV, silent_wait
from learning_os.app.outcomes import classify, resolve


def _apply_text_reply_env(args) -> None:
    """Fill ``args.reply`` and ``args.lecture`` from chat env when text mode applies."""
    if getattr(args, "json", False):
        return
    operation = getattr(args, "_operation", None)
    if not isinstance(operation, str):
        return
    from learning_os.app import handlers as _handlers  # noqa: F401
    from learning_os.app.registry import REGISTRY

    entry = REGISTRY.get(operation)
    if entry is None or entry.text is None:
        return
    if os.environ.get("LOS_REPLY") == "text" and getattr(args, "reply", None) is None:
        args.reply = "chat"
    if (
        getattr(args, "reply", None) in ("text", "chat")
        and hasattr(args, "lecture")
        and not getattr(args, "lecture", None)
    ):
        open_lecture = os.environ.get("LOS_OPEN_LECTURE", "").strip()
        if open_lecture:
            args.lecture = open_lecture


def run(args) -> int:
    if (
        os.environ.get("LOS_CHAT_MANAGED_PDF") == "1"
        and args.command == "material-span"
        and args.extract
    ):
        print("los: use the material_span MCP tool for PDF reads in this chat.", file=sys.stderr)
        return 2
    if getattr(args, "as_of", None) and not isinstance(getattr(args, "_operation", None), str):
        print(
            f"los: --as-of is read-only and does not support command {args.command!r}.",
            file=sys.stderr,
        )
        return 2
    _apply_text_reply_env(args)
    if args.lock_timeout is not None:
        os.environ[LOS_LOCK_TIMEOUT_ENV] = str(args.lock_timeout)
    try:
        with silent_wait() if getattr(args, "picture", False) else contextlib.nullcontext():
            return args.func(args)
    except Exception as exc:
        row = classify(exc, "cli")
        if row is None:
            raise
        print(f"los: {exc}", file=sys.stderr)
        return resolve(row, exc)["exit"]
