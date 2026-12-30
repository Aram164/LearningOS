"""Single source and provider formatter for the Obsidian chat start instructions."""

from __future__ import annotations

import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

_START_TEMPLATE_PATH = Path(__file__).with_name("obsidian_chat_start.md")
_FORMS = "tools/learning_os/adapters/obsidian_chat_proposals/NAME.schema.json"
_CLI_PAGE = "`material-span FILE:PAGE` or `material-span ROUTE-ID`; both stand in the replies"
_LOOKED_UP_STEP_1 = "the lecture he has open and the topics he named"
_KEEPING_STEP_1 = (
    "KEEPING. You cannot write. Put one `proposal` into your answer; LearningOS checks and "
    "keeps it and tells him in one line. First read form and rules: {form}.\n"
    "- `study.save`: 1 to 8 items, only what is new. An explanation in your own words with "
    "its pages, an exercise, or a connection with its reason, page and quote; a good one "
    "also unasked. His guess, exercise or solution only on his word.\n"
    "- `study.take-back`: only on his word, or for your own slip in this chat. First run "
    "`study-kept`, it lists what agents kept. If he throws one item out for good, set "
    "`rejected`.\n"
    "- Everything else your answer form lists (progress, results, lecture notes, exam dates, "
    "status): only on his word, only facts he states, he sees it first and it happens after "
    "his yes. Plan changes go to Review in the app.\n"
    "- You never mark a topic as understood. Only he does, in the app."
)
WEB_OFF_TEXT = "Web search is OFF: say so if a question needs it."
WEB_ON_TEXT = "Web search is ON. Mark web findings as outside the library."
_MEMORY_LINE = (
    '- Reading memory → `material-search "words" --explore memory`.'
)

FILL: dict[str, dict[str, str]] = {
    "codex": {
        "run": "Every command below runs as `{los} COMMAND`.",
        "page": (
            "the tool `material_span` with `place`: FILE:PAGE or a route ID. "
            "Where a reply says `material-span X`, use this tool with X"
        ),
        "cite": "`[short title, p. N](los:FILE:N)`, only pages this tool delivered in this turn",
        "form": f"`cat {_FORMS}`",
        "web": WEB_OFF_TEXT,
        "memory": _MEMORY_LINE,
    },
    "codex, full links": {
        "run": "Every command below runs as `{los} COMMAND`.",
        "page": _CLI_PAGE,
        "cite": "`[short title, p. N](the link the reply gives)`",
        "form": f"`cat {_FORMS}`",
        "web": WEB_OFF_TEXT,
        "memory": _MEMORY_LINE,
    },
    "claude": {
        "run": "Every command below runs in Bash as `los COMMAND`.",
        "page": _CLI_PAGE,
        "cite": "`[short title, p. N](the link the reply gives)`",
        "form": f"`cat {_FORMS}`",
        "web": "Whether web search is on stands with his message.",
        "memory": _MEMORY_LINE,
    },
    "gemini": {
        "run": (
            "Your one tool: `call_mcp_tool`, server `learningos`, tool `los_read`, with "
            "`operation` (the command below), `argument` (its words), `also`, `pages`. "
            "End every turn with `finish`."
        ),
        "page": "operation `material-span` with FILE:PAGE or a route ID; both stand in the replies",
        "cite": "`[short title, p. N](the link the reply gives)`",
        "form": "operation `proposal-schema` with NAME",
        "web": "Whether web search is on stands with his message.",
        "memory": "",
    },
}


def filled(
    who: str,
    *,
    los: str | None = None,
    web: bool = False,
    web_text: str | None = None,
    cite: str | None = None,
) -> str:
    """Render the unified Step 1 start text for ``who``."""
    entry = dict(FILL[who])
    resolved_los = los if los is not None else shlex.quote(str(Path(__file__).resolve().parents[3] / ".venv/bin/los"))
    entry["run"] = entry["run"].replace("{los}", resolved_los)
    if cite is not None:
        entry["cite"] = cite
    if who.startswith("codex"):
        if web_text is not None:
            entry["web"] = web_text
        else:
            entry["web"] = WEB_ON_TEXT if web else WEB_OFF_TEXT
    values = entry | {
        "looked_up": _LOOKED_UP_STEP_1,
        "passage_lookup": (
            "set `pages_only: true` on the material-search read"
            if who == "gemini" else 'use `material-search "words" --pages-only`'
        ),
    }
    keep = _KEEPING_STEP_1.replace("{form}", values["form"])
    text = _START_TEMPLATE_PATH.read_text(encoding="utf-8").strip().replace("{keeping}", keep)
    memory = str(values.pop("memory", ""))
    text = text.replace("{memory}\n", f"{memory}\n" if memory else "")
    for key, val in values.items():
        text = text.replace("{" + key + "}", val)
    return text


def main(argv: Sequence[str] | None = None) -> int:
    """Print one provider start text or the size table for all providers."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        who = " ".join(args)
        if who not in FILL:
            print(f"Unknown target: {who}", file=sys.stderr)
            return 2
        print(filled(who))
        return 0
    for who in FILL:
        print(f"{who:18} {len(filled(who).encode('utf-8'))} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
