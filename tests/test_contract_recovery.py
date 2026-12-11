"""Contract recovery: data frozen before a bump must restore under the new rules.

`test_format_fixtures.py` proves today's code still *loads* old data. This test
asks the recovery question an operator asks: can a backup taken while the
repository was at v70 be verified and opened after the code moved to v71, and
does that opening rewrite any historical record? The v71 entry in
`data-contract.yaml` is additive with `migration: null`, so the answer must be
yes-to-restore and no-to-rewrite; a migration would be the wrong answer here.

Scope of the fixture: it is data-only. Its topics deliberately carry no
`domain`, while the published manifest has required one since v22, so this
fixture can be restored and validated but never projected — a fixture-scope
fact, not a v70->v71 incompatibility. The drill therefore stops at `validate`
and name resolution, which is what the contract policy asks.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from repo_builders import run_los
from test_format_fixtures import _materialise

from learning_os.derive.validation import validate
from learning_os.store.loader import load_repo


def _note_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((root / "knowledge").rglob("*.md"))
    }


def _stage_ui(root: Path) -> Path:
    """A minimal declared UI sibling, exactly as the backup drill stages one."""
    ui = root.with_name("obsidian-ui")
    (ui / "plugin").mkdir(parents=True, exist_ok=True)
    for name in ("main.js", "styles.css", "manifest.json", "build-info.json"):
        (ui / "plugin" / name).write_text("void 0;\n", encoding="utf-8")
    (ui / "plugin-assets.json").write_text(json.dumps({
        "schema_version": 1, "type": "learningos-ui-plugin-assets",
        "shipped": ["main.js", "styles.css", "manifest.json", "build-info.json"],
        "vault_owned": ["data.json"],
    }), encoding="utf-8")
    return ui


def test_a_v70_backup_restores_under_v71_without_rewriting_notes(repo_root, tmp_path):
    root = _materialise("v70", repo_root, tmp_path)
    ui = _stage_ui(root)
    manifest = tmp_path / "manifest.json"
    backed = run_los(root, "backup-manifest", "--out", str(manifest))
    assert backed.returncode == 0, backed.stdout + backed.stderr

    restore = tmp_path / "restore"
    shutil.copytree(root, restore / "repository")
    shutil.copytree(root.parent / "materials", restore / "materials")
    shutil.copytree(ui, restore / "obsidian-ui")
    shutil.copytree(root.parent / "reading-memory", restore / "reading-memory")
    restored = restore / "repository"
    before = _note_hashes(restored)
    assert before, "the v70 fixture carries no note to protect"

    verified = run_los(
        root, "backup-verify",
        "--manifest", str(manifest),
        "--restored-core", str(restored),
        "--restored-ui", str(restore / "obsidian-ui"),
        "--restored-materials", str(restore / "materials"),
        "--checksums-only",
    )
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert json.loads(verified.stdout)["ok"] is True

    # The policy's own gate is "old data, new rules": load the restored tree
    # under the current schemas and require no errors. (`los validate` also
    # republishes the manifest, which this data-only fixture cannot do because
    # its topics omit the `domain` that v22 and v23 both require — see the
    # module docstring.)
    repo = load_repo(restored)
    errors = [str(issue) for issue in validate(repo) if issue.severity == "E"]
    assert errors == [], errors
    assert "note-demo" in repo.notes, "the frozen note no longer resolves by id"

    assert _note_hashes(restored) == before, (
        "restore or validation rewrote a note frozen at v70")
