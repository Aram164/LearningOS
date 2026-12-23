"""Pure text-reply renderers and formatting helpers for study commands.

All functions in this module are pure over their input mappings: no filesystem
access, no clock reads, and no input mutation, verified by ``app/render.py``.
"""

from __future__ import annotations

from collections.abc import Mapping


def text_reply_payload(snapshot_id: object) -> dict[str, object]:
    """Build the minimal pipeline payload envelope for a rendered text reply."""
    return {
        "schema_version": 1,
        "snapshot_id": snapshot_id,
        "contract": "text-reply",
    }


def reply_flag(view: Mapping[str, object]) -> str:
    """Return ``" --text"`` for explicit ``--text`` calls and ``""`` in chat mode."""
    return " --text" if view.get("reply") == "text" else ""


def format_command(command: str, view: Mapping[str, object]) -> str:
    """Format a follow-up CLI command according to ``reply`` mode."""
    return f"{command}{reply_flag(view)}"
