"""CLI adapter: invoke registered operations (SPEC 11.2)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from learning_os.app.pipeline import Outcome, run_cli


def _dispatch_outcome(root: Path, args: argparse.Namespace) -> Outcome:
    as_of = getattr(args, "as_of", None)
    if as_of:
        from learning_os.app.as_of_read import run_as_of_cli

        return run_as_of_cli(root, str(as_of), args._operation, args)
    return run_cli(root, args._operation, args)


def invoke(args) -> int:
    """Run the registered operation bound to ``args``; return its exit code."""

    # S13 candidate J8: the default spells cli_parser._repository_root
    # inline (adapters.cli cannot import cli_parser: cycle). Equality with
    # _repository_root and support._root is pinned in test_ops_pipeline.
    if args.root:
        root = Path(args.root).resolve()
    else:
        root = Path(__file__).resolve().parents[3]
    outcome = _dispatch_outcome(root, args)
    sys.stdout.write(outcome.stdout)
    sys.stderr.write(outcome.stderr)
    return outcome.exit_code


def invoke_outcome(args: argparse.Namespace) -> Outcome:
    """Outcome-returning execution (D03): same pipeline, no global capture."""
    if args.root:
        root = Path(args.root).resolve()
    else:
        root = Path(__file__).resolve().parents[3]
    return _dispatch_outcome(root, args)
