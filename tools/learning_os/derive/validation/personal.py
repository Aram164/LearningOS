"""Once his part has been moved, no plan record says anything about him (ADR-038)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from learning_os.domain.personal import (
    APART_SINCE,
    COORDINATION_SECTIONS,
    LEDGERS,
    NEXT_ACTION,
    page_says,
    plan_records,
    plan_says,
)
from learning_os.domain.snapshot import Coordination, Repo, Workspace


class ChecksPersonal:
    """Mixed into Validator; see rules/core.py."""

    if TYPE_CHECKING:
        repo: Repo

        def err(self, code: str, message: str, path: str = "") -> None: ...
        def _rel(self, path: Path | None) -> str: ...

    def check_kept_apart(self) -> None:
        """Names the field, never its value: a validation report is not private."""
        repo = self.repo
        if not (repo.root / APART_SINCE).is_file():
            return
        for record in plan_records(repo):
            for field in plan_says(record.kind, record.data):
                self._about_him(f"{record.address}: '{field}'", record.path)
        pages: list[tuple[Workspace | Coordination, tuple[str, ...]]] = [
            (page, (NEXT_ACTION,)) for page in repo.workspaces.values()
        ]
        if repo.coordination is not None:
            pages.append((repo.coordination, COORDINATION_SECTIONS))
        for page, headings in pages:
            for heading in page_says(page.body, headings):
                self._about_him(f"section '{heading}'", page.path)
        for workspace in repo.workspaces.values():
            for ledger in (workspace.path.with_name(name) for name in LEDGERS):
                if ledger.is_file() and ledger.stat().st_size:
                    self._about_him("its rows", ledger)
        if repo.resume_pointer is not None:
            self._about_him("the place where he stopped", repo.resume_pointer_path)

    def _about_him(self, what: str, path: Path | None) -> None:
        self.err("PLAN-ABOUT-HIM", f"{what} says something about him; a plan leaves it out, and the "
                 "command for it keeps it in his private notes", self._rel(path))
