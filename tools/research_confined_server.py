#!/usr/bin/env python3
"""Launch the LearningOS managed research MCP server under macOS Seatbelt."""

from __future__ import annotations

from learning_os.adapters.research_confinement import build_parser as build_parser
from learning_os.adapters.research_confinement import main

if __name__ == "__main__":
    raise SystemExit(main())
