#!/usr/bin/env python3
"""Run the LearningOS managed research tool MCP server over stdio."""

from __future__ import annotations

from learning_os.adapters.research_tool_server import build_parser as build_parser
from learning_os.adapters.research_tool_server import main

if __name__ == "__main__":
    raise SystemExit(main())
