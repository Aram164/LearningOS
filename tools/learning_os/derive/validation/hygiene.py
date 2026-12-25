"""Non-fatal hygiene for files inside the canonical repository."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from learning_os.derive.validation.advisories import stale_index_lock_issues
from learning_os.domain.generated_reads import pinned_snapshot
from learning_os.store.fingerprint import source_fingerprint
from learning_os.store.fs import clean_git_env, iter_non_symlink_files
from learning_os.store.session.githistory import (
    GitHistoryError,
    last_commit_timestamp,
    read_history,
)


class ChecksHygiene:
    """Mixed into Validator; see rules/core.py."""
    # ------------------------------------------------------- hygiene (ADR-004)
    def check_hygiene(self):
        """Self-announcing mess detection.

        Every finding about the repository's contents is a warning: it nags,
        never blocks. The one error this can raise, `GIT-HISTORY`, says the
        opposite kind of thing — not that something is wrong with the contents,
        but that Git could not be read, so the view check reached no conclusion
        at all (system/VALIDATION.md, "Hygiene sweep").
        """
        self._hygiene_stale_locks()
        self._hygiene_stale_views()
        self._hygiene_unfiled()

    def _hygiene_stale_locks(self):
        # Clock-derived, so owned by advisories: status recomputes it live.
        self.issues.extend(stale_index_lock_issues(self.repo))

    def _hygiene_stale_views(self):
        manifest = self.repo.root / "generated" / "manifest.json"
        if not manifest.is_file():
            # Synthetic/portable trees without Git history are valid before
            # their first projection. A real checkout should always publish.
            try:
                history = read_history(self.repo.root, "-1", "--format=%H").strip()
            except GitHistoryError as exc:
                self.err("GIT-HISTORY", f"cannot check missing generated views: {exc}")
                return
            if not history:
                return
            self.warn("HYGIENE-VIEWS",
                      "generated/ views absent — run `make views` (they are disposable, "
                      "but the human-fallback path depends on them)")
            return
        try:
            current = source_fingerprint(self.repo)
            projected = (pinned_snapshot(manifest) or "").removeprefix("sha256:")
            if not projected:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                projected = (data.get("_generated") or {}).get("source_fingerprint")
        except (OSError, json.JSONDecodeError):
            projected, current = None, "unreadable"
        if projected != current:
            self.warn("HYGIENE-VIEWS",
                      "generated/manifest.json is not the current authored snapshot — "
                      "run `make views`",
                      "generated/manifest.json")

    def _hygiene_unfiled(self):
        root = self.repo.root

        def flag(p: Path, hint: str):
            self.warn("HYGIENE-UNFILED",
                      f"loose Markdown file — {hint} (drop-anything home: work/inbox/)",
                      self._rel(p))

        for p in root.glob("*.md"):
            if p.name not in {"README.md", "CLAUDE.md", "AGENTS.md"}:
                flag(p, "repository root is not a filing location")
        for p in (root / "knowledge").glob("*.md"):
            flag(p, "notes belong in knowledge/notes/<domain>/")
        for p in (root / "knowledge" / "notes").glob("*.md"):
            flag(p, "note is outside a domain bucket")
        for p in (root / "work").glob("*.md"):
            if p.name != "COORDINATION.md":
                flag(p, "work/ root holds only COORDINATION.md")
        for tree in ("records", "sources"):
            for p in iter_non_symlink_files(root / tree):
                if p.name.endswith(".md"):
                    flag(p, f"{tree}/ holds registries (YAML), not Markdown")
        active = root / "work" / "active"
        if active.is_dir():
            for ws in active.iterdir():
                if ws.is_dir():
                    for p in ws.glob("*.md"):
                        if p.name != "CONTEXT.md":
                            flag(p, "file beside CONTEXT.md — belongs in scratch/, "
                                    "inputs/ or outputs/")

    # ------------------------------------------------------------------ git
    def _git_ls_files(self, pathspec: str) -> str:
        try:
            out = subprocess.run(["git", "ls-files", "--", pathspec], cwd=self.repo.root,
                                 capture_output=True, text=True, timeout=30,
                                 env=clean_git_env(extra={"GIT_OPTIONAL_LOCKS": "0"}))
            return out.stdout
        except Exception:  # noqa: BLE001
            return ""

    def _git_last_commit_ts(self, path: Path) -> float | None:
        """One batched history walk serves every path; see learning_os.store.session.githistory."""
        return last_commit_timestamp(
            self.repo.root, str(path.relative_to(self.repo.root)))
