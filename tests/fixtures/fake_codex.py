#!/usr/bin/env python3
"""Record test argv and stdin and optionally replay a synthetic event stream."""

import json
import os
import subprocess
import sys
from pathlib import Path

with Path(os.environ["FAKE_CODEX_LOG"]).open("a", encoding="utf-8") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read()}) + "\n")
if action := os.environ.get("FAKE_CODEX_ACTION"):
    subprocess.run(["/bin/sh", "-c", action], check=True)
if events := os.environ.get("FAKE_CODEX_EVENTS"):
    sys.stdout.write(Path(events).read_text(encoding="utf-8"))
raise SystemExit(int(os.environ.get("FAKE_CODEX_EXIT", "0")))
