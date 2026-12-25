"""C1-D: zero-limit requests refuse cleanly instead of widening to the max page."""

from __future__ import annotations

from pathlib import Path

from repo_builders import run_los


def test_zero_limit_is_refused_not_silently_widened(mini_repo: Path):
    for argv in (
        ("material-search", "density", "--limit", "0"),
        ("search", "demo", "--type", "note", "--page", "--limit", "0"),
    ):
        proc = run_los(mini_repo, *argv)
        assert proc.returncode == 2, (argv, proc.stdout, proc.stderr)
    closed = run_los(mini_repo, "material-context", "density", "--limit", "0")
    assert closed.returncode == 2
    assert "practice-context" in closed.stderr
