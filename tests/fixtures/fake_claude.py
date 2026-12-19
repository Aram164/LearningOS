#!/usr/bin/env python3
"""Stand in for `claude -p --output-format stream-json`: log the launch, replay one turn's events.

Environment: FAKE_CLAUDE_LOG (required), FAKE_CLAUDE_SESSION (the id a first turn reports),
FAKE_CLAUDE_REPORT_SESSION (force the id every turn reports), FAKE_CLAUDE_ANSWER (answer markdown),
FAKE_CLAUDE_EXIT. Optional FAKE_CLAUDE_HISTORY replays native blocks without running commands.
FAKE_CLAUDE_TERMINAL overrides fields on the final result. Reported usage covers this run only, as Claude Code's `result.usage` does.
"""

import json
import os
import stat
import sys
from pathlib import Path

argv = sys.argv[1:]
if argv == ["--version"]:
    print(os.environ.get("FAKE_CLAUDE_VERSION", "2.1.283 (Claude Code)"))
    raise SystemExit(0)
scratch = os.environ.get("CLAUDE_CODE_TMPDIR", "")
scratch_mode = oct(stat.S_IMODE(os.stat(scratch).st_mode)) if scratch and Path(scratch).is_dir() else None
with Path(os.environ["FAKE_CLAUDE_LOG"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps({
        "argv": argv,
        "stdin": sys.stdin.read(),
        "token_in_env": "CLAUDE_CODE_OAUTH_TOKEN" in os.environ,
        # #125: the token arrives in the inherited pipe the environment names.
        "piped_token": (os.read(int(os.environ["CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"]), 4097).decode()
                        if "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR" in os.environ else None),
        "scratch": scratch,
        "scratch_mode": scratch_mode,
        "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
        "env_names": sorted(os.environ),
    }) + "\n")
if "--resume" in argv:
    session = argv[argv.index("--resume") + 1]
else:
    session = os.environ.get("FAKE_CLAUDE_SESSION", "33333333-3333-4333-8333-333333333333")
session = os.environ.get("FAKE_CLAUDE_REPORT_SESSION", session)
answer = {"answer_markdown": os.environ.get("FAKE_CLAUDE_ANSWER", "Answer from Claude"), "proposal": None}
events = [
    {"type": "system", "subtype": "init", "session_id": session, "tools": ["Bash", "StructuredOutput"],
     "mcp_servers": [], "model": argv[argv.index("--model") + 1] if "--model" in argv else None,
     "permissionMode": "dontAsk", "apiKeySource": "none"},
    {"type": "assistant", "session_id": session,
     "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "StructuredOutput", "input": answer}]}},
    {"type": "result", "subtype": "success", "is_error": False, "session_id": session, "num_turns": 2,
     "result": json.dumps(answer), "structured_output": answer,
     "usage": {"input_tokens": 120, "cache_read_input_tokens": 64, "output_tokens": 9,
               "service_tier": "standard", "cache_creation": {"ephemeral_5m_input_tokens": 0}}},
]
events[1:1] = json.loads(os.environ.get("FAKE_CLAUDE_HISTORY", "[]"))
events[-1].update(json.loads(os.environ.get("FAKE_CLAUDE_TERMINAL", "{}")))
if os.environ.get("FAKE_CLAUDE_NO_RESULT"):
    events.pop()
for event in events:
    print(json.dumps(event), flush=True)
raise SystemExit(int(os.environ.get("FAKE_CLAUDE_EXIT", "0")))
