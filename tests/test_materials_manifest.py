"""The external materials tree's durable inventory and its integrity checks.

materials/ is tracked by no Git repository, so the manifest is the only thing
standing between "the drive is unmounted" and silent, unnoticed data loss.
These tests are hermetic: they build synthetic materials trees under tmp_path
and never read the real 1.9 GB tree.
"""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import materials_manifest as mm
import pytest
import yaml

from learning_os.derive.validation import validate
from learning_os.derive.validation.materials import uris_in as _uris_in
from learning_os.store.loader import load_repo


def codes(issues, severity=None):
    return [i.code for i in issues if severity is None or i.severity == severity]


def make_tree(base, files: dict[str, str]):
    for rel, text in files.items():
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return base


# ------------------------------------------------------------------ manifest
def test_build_records_every_durable_file(tmp_path):
    base = make_tree(tmp_path / "materials", {
        "Books/a.pdf": "alpha",
        "ML/course/b.pdf": "beta",
    })
    manifest = mm.build(base)
    assert manifest["totals"]["files"] == 2
    assert manifest["totals"]["bytes"] == len("alpha") + len("beta")
    assert set(manifest["files"]) == {"Books/a.pdf", "ML/course/b.pdf"}
    assert len(manifest["files"]["Books/a.pdf"]["sha256"]) == 64


def test_checked_in_inventory_uses_the_shared_byte_renderer(repo_root):
    """A future third writer must not reintroduce inventory serialization churn."""
    path = repo_root / "records/materials-manifest.yaml"
    raw = path.read_text(encoding="utf-8")
    assert raw == mm.render_manifest(yaml.safe_load(raw))


def test_build_excludes_symlinks_noise_and_generated_catalogue(tmp_path):
    base = make_tree(tmp_path / "materials", {
        "Books/a.pdf": "alpha",
        "README.md": "generated catalogue",
        "FILES.txt": "generated listing",
        "INDEX.html": "generated page",
        "Books/.DS_Store": "junk",
        "ML/README.md": "a real nested readme, not the catalogue",
    })
    (base / ".flat").mkdir()
    (base / ".flat" / "source-a").symlink_to(base / "Books")

    keys = set(mm.build(base)["files"])
    assert keys == {"Books/a.pdf", "ML/README.md"}, keys


def test_verify_detects_deletion_change_and_new_files(tmp_path):
    base = make_tree(tmp_path / "materials", {
        "a.pdf": "alpha", "b.pdf": "beta", "c.pdf": "gamma",
    })
    manifest = mm.build(base)

    (base / "a.pdf").unlink()
    (base / "b.pdf").write_text("beta-but-longer", encoding="utf-8")
    (base / "d.pdf").write_text("delta", encoding="utf-8")

    result = mm.verify(manifest, base)
    assert result["missing"] == ["a.pdf"]
    assert result["changed"] == ["b.pdf"]
    assert result["unregistered"] == ["d.pdf"]


def test_deep_verify_catches_same_size_corruption(tmp_path):
    """The case a size check cannot see — a silently rewritten file."""
    base = make_tree(tmp_path / "materials", {"a.pdf": "alpha"})
    manifest = mm.build(base)
    (base / "a.pdf").write_text("ALPHA", encoding="utf-8")  # same length

    assert mm.verify(manifest, base, deep=False)["changed"] == []
    assert mm.verify(manifest, base, deep=True)["changed"] == ["a.pdf"]


def test_verify_proves_a_restored_copy_is_complete(tmp_path):
    """The restore path: a backup is trustworthy only if it can be checked."""
    original = make_tree(tmp_path / "materials", {"x/a.pdf": "alpha", "b.pdf": "beta"})
    manifest = mm.build(original)

    good = make_tree(tmp_path / "restored-good", {"x/a.pdf": "alpha", "b.pdf": "beta"})
    assert mm.verify(manifest, good, deep=True) == {
        "missing": [], "changed": [], "unregistered": [], "unverifiable": []}

    truncated = make_tree(tmp_path / "restored-bad", {"b.pdf": "beta"})
    assert mm.verify(manifest, truncated, deep=True)["missing"] == ["x/a.pdf"]


def test_main_documented_proof_catches_corruption(mini_repo, tmp_path, monkeypatch, capsys):
    """1. Size-preserving corruption is caught by the documented command."""
    original = make_tree(mini_repo.parent / "materials", {"a.pdf": "alpha"})
    manifest_file = mini_repo / "records" / "materials-manifest.yaml"
    monkeypatch.setattr(mm, "MANIFEST", manifest_file)
    monkeypatch.setattr(mm, "materials_root", lambda: original)

    def mock_load_manifest(path=None):
        path = path or mm.MANIFEST
        if not path.exists():
            return None
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(mm, "load_manifest", mock_load_manifest)

    with patch.object(sys, "argv", ["materials_manifest.py", "--build"]):
        assert mm.main() == 0

    copy = make_tree(tmp_path / "restored", {"a.pdf": "ALPHA"})

    with patch.object(sys, "argv", ["materials_manifest.py", "--against", str(copy)]):
        assert mm.main() != 0

    out, err = capsys.readouterr()
    assert "a.pdf" in out


def test_main_fast_answers_weaker_question(mini_repo, tmp_path, monkeypatch, capsys):
    """2. --against --fast still answers the weaker question."""
    original = make_tree(mini_repo.parent / "materials", {"a.pdf": "alpha"})
    manifest_file = mini_repo / "records" / "materials-manifest.yaml"
    monkeypatch.setattr(mm, "MANIFEST", manifest_file)
    monkeypatch.setattr(mm, "materials_root", lambda: original)

    def mock_load_manifest(path=None):
        path = path or mm.MANIFEST
        if not path.exists():
            return None
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(mm, "load_manifest", mock_load_manifest)

    with patch.object(sys, "argv", ["materials_manifest.py", "--build"]):
        assert mm.main() == 0

    copy = make_tree(tmp_path / "restored", {"a.pdf": "ALPHA"})

    with patch.object(sys, "argv", ["materials_manifest.py", "--against", str(copy), "--fast"]):
        assert mm.main() == 0

    out, err = capsys.readouterr()
    assert "size + presence" in out


def test_main_local_default_did_not_change(mini_repo, monkeypatch, capsys):
    """3. The local default did not change (size-preserving corruption returns 0)."""
    original = make_tree(mini_repo.parent / "materials", {"a.pdf": "alpha"})
    manifest_file = mini_repo / "records" / "materials-manifest.yaml"
    monkeypatch.setattr(mm, "MANIFEST", manifest_file)
    monkeypatch.setattr(mm, "materials_root", lambda: original)

    def mock_load_manifest(path=None):
        path = path or mm.MANIFEST
        if not path.exists():
            return None
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(mm, "load_manifest", mock_load_manifest)

    with patch.object(sys, "argv", ["materials_manifest.py", "--build"]):
        assert mm.main() == 0

    (original / "a.pdf").write_text("ALPHA", encoding="utf-8")

    with patch.object(sys, "argv", ["materials_manifest.py"]):
        assert mm.main() == 0


def test_main_deep_and_fast_refused(monkeypatch, capsys):
    """4. --deep --fast is refused."""
    with patch.object(sys, "argv", ["materials_manifest.py", "--deep", "--fast"]):
        assert mm.main() == 2

    out, err = capsys.readouterr()
    assert "--deep" in err
    assert "--fast" in err


def test_main_build_commits_through_gateway_under_operator_lock(
    mini_repo, monkeypatch, capsys
):
    """CL-05: --build acquires operator_lock and commits via materials.manifest.sync."""
    import contextlib

    import learning_os.app.lock as lock_mod
    from learning_os.store.revisions import artifact_revision

    base = make_tree(mini_repo.parent / "materials", {"Books/a.pdf": "alpha"})
    manifest_path = mini_repo / "records" / "materials-manifest.yaml"
    entered: list[tuple[object, bool]] = []

    @contextlib.contextmanager
    def spy_lock(root, *, shared=False):
        entered.append((root, shared))
        yield

    monkeypatch.setattr(lock_mod, "operator_lock", spy_lock)
    monkeypatch.setattr(mm, "MANIFEST", manifest_path)
    monkeypatch.setattr(mm, "materials_root", lambda: base)
    monkeypatch.setattr(sys, "argv", ["materials_manifest.py", "--build"])

    assert mm.main() == 0
    assert entered and entered[0] == (mini_repo.resolve(), False)
    assert manifest_path.is_file()
    leftovers = [p for p in manifest_path.parent.iterdir() if ".tmp" in p.name]
    assert leftovers == []
    loaded = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert loaded["files"]["Books/a.pdf"]["size"] == 5
    receipts = sorted((mini_repo / "operations" / "transactions").glob("transaction-*.yaml"))
    assert len(receipts) == 1
    receipt = yaml.safe_load(receipts[0].read_text(encoding="utf-8"))
    assert receipt["capability"] == "materials.manifest.sync"
    assert artifact_revision(mini_repo, "file:records/materials-manifest.yaml") == 1
    out, _ = capsys.readouterr()
    assert "wrote " in out


def test_materials_manifest_transaction_cleans_temp_on_replace_failure(
    mini_repo, tmp_path, monkeypatch, capsys,
):
    """An interrupted admitted build keeps the prior bytes and emits no receipt."""
    import os

    source = make_tree(tmp_path / "materials", {"Books/a.pdf": "alpha"})
    manifest = mini_repo / "records/materials-manifest.yaml"
    monkeypatch.setattr(mm, "MANIFEST", manifest)
    monkeypatch.setattr(mm, "materials_root", lambda: source)
    monkeypatch.setattr(sys, "argv", ["materials_manifest.py", "--build"])
    assert mm.main() == 0
    prior = manifest.read_bytes()
    prior_entries = set(manifest.parent.iterdir())
    tx_dir = mini_repo / "operations/transactions"
    prior_receipts = {path.name: path.read_bytes() for path in tx_dir.glob("transaction-*.yaml")}
    (source / "Books/a.pdf").write_text("changed", encoding="utf-8")

    replace = os.replace

    def interrupt_manifest_replace(src, dst, *args, **kwargs):
        if Path(dst) == manifest:
            raise OSError("simulated crash before manifest rename")
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", interrupt_manifest_replace)
    assert mm.main() == 2
    assert "simulated crash before manifest rename" in capsys.readouterr().err
    assert manifest.read_bytes() == prior
    assert set(manifest.parent.iterdir()) == prior_entries
    assert {path.name: path.read_bytes() for path in tx_dir.glob("transaction-*.yaml")} == prior_receipts


def test_main_build_refuses_outside_initialized_repository(tmp_path, monkeypatch, capsys):
    """CL-05: --build fails closed without direct writes when gateway/contracts are absent."""
    assert not hasattr(mm, "_write_manifest_atomic")
    bare_repo = tmp_path / "bare"
    (bare_repo / "records").mkdir(parents=True)
    base = make_tree(tmp_path / "materials", {"Books/a.pdf": "alpha"})
    manifest_path = bare_repo / "records" / "materials-manifest.yaml"

    monkeypatch.setattr(mm, "MANIFEST", manifest_path)
    monkeypatch.setattr(mm, "materials_root", lambda: base)
    monkeypatch.setattr(sys, "argv", ["materials_manifest.py", "--build"])

    assert mm.main() == 2
    assert not manifest_path.exists()
    _, err = capsys.readouterr()
    assert "refused:" in err


def test_main_build_refuses_cross_repo_symlinks_on_manifest_or_records(
    mini_repo, tmp_path, monkeypatch, capsys
):
    """Bar 4 #3: symlinks on records/ or materials-manifest.yaml cannot redirect commit to another repo."""
    import shutil

    other_repo = tmp_path / "other-repo"
    shutil.copytree(mini_repo, other_repo, symlinks=True)
    other_manifest = other_repo / "records" / "materials-manifest.yaml"
    other_manifest.write_text("schema_version: 1\n", encoding="utf-8")

    base = make_tree(tmp_path / "materials", {"Books/a.pdf": "alpha"})
    target_manifest = mini_repo / "records" / "materials-manifest.yaml"
    target_manifest.unlink(missing_ok=True)
    target_manifest.symlink_to(other_manifest)

    monkeypatch.setattr(mm, "MANIFEST", target_manifest)
    monkeypatch.setattr(mm, "materials_root", lambda: base)
    monkeypatch.setattr(sys, "argv", ["materials_manifest.py", "--build"])
    assert mm.main() == 2
    assert other_manifest.read_text(encoding="utf-8") == "schema_version: 1\n"
    assert not list((other_repo / "operations" / "transactions").glob("transaction-*.yaml"))
    _, err = capsys.readouterr()
    assert "symlink" in err

    shutil.rmtree(mini_repo / "records")
    (mini_repo / "records").symlink_to(other_repo / "records")
    assert mm.main() == 2
    assert other_manifest.read_text(encoding="utf-8") == "schema_version: 1\n"
    assert not list((other_repo / "operations" / "transactions").glob("transaction-*.yaml"))


def test_manifest_sync_handler_refuses_iso_week_date(mini_repo):
    """Bar 4 #5: YYYY-MM-DD strict check rejects 10-char ISO week strings like 2026-W01-1."""
    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import _validated_manifest_record
    from learning_os.domain.failures import WriteRefused

    ctx = OpContext(
        root=mini_repo,
        operation="materials.manifest.sync",
        channel="operator",
        invocation="check",
        gateway=None,
    )
    with pytest.raises(WriteRefused, match="YYYY-MM-DD"):
        _validated_manifest_record(
            ctx,
            {
                "schema_version": 1,
                "captured": "2026-W01-1",
                "totals": {"files": 0, "bytes": 0},
                "files": {},
            },
        )


def test_normalise_material_uris_apply_is_retired_fails_closed(
    tmp_path, monkeypatch, capsys
):
    """D-07: --apply is retired and fails closed with exit 2 without touching files."""
    import normalise_material_uris as nmu

    repo_tmp = tmp_path / "repo"
    note = repo_tmp / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.parent.mkdir(parents=True)
    original = "See `material://Math/Topic/book.pdf`.\n"
    note.write_text(original, encoding="utf-8")

    monkeypatch.setattr(nmu, "ROOT", repo_tmp)
    monkeypatch.setattr(sys, "argv", ["normalise_material_uris.py", "--apply"])

    rc = nmu.main()
    assert rc == 2
    assert note.read_text(encoding="utf-8") == original
    _, err = capsys.readouterr()
    assert "retired" in err


def test_verify_missing_checksum_is_unverifiable(tmp_path):
    """5. A missing recorded checksum is unverifiable, not corrupt."""
    base = make_tree(tmp_path / "materials", {"a.pdf": "alpha", "b.pdf": "beta"})
    manifest = mm.build(base)
    del manifest["files"]["a.pdf"]["sha256"]
    
    res_deep = mm.verify(manifest, base, deep=True)
    assert "a.pdf" in res_deep["unverifiable"]
    assert "a.pdf" not in res_deep["changed"]
    assert mm._report(res_deep, base, deep=True) != 0
    
    res_fast = mm.verify(manifest, base, deep=False)
    assert res_fast["unverifiable"] == []
    assert mm._report(res_fast, base, deep=False) == 0


# ----------------------------------------------------------------- URI sweep
def test_uri_sweep_handles_filenames_with_spaces():
    """Real filenames contain spaces; a whitespace-delimited scan truncates them."""
    text = textwrap.dedent("""\
        Scope authority: `material://Math/course/unser skript.pdf`
        A link: [the script](material://Math/course/Aufgabe 3 ist gut.pdf)
        Bare: material://Math/course/plain.pdf, and a sentence end
        material://Math/course/trailing.pdf.
    """)
    assert _uris_in(text) == {
        "Math/course/unser skript.pdf",
        "Math/course/Aufgabe 3 ist gut.pdf",
        "Math/course/plain.pdf",
        "Math/course/trailing.pdf",
    }


def test_uri_sweep_strips_fragments():
    assert _uris_in("`material://a/b.pdf#page=12`") == {"a/b.pdf"}


def test_uri_sweep_strips_queries_like_every_reader():
    """#18: the sweep ends a path where the resolver and the UI end it."""
    assert _uris_in("`material://a/b.pdf?x=1`") == {"a/b.pdf"}
    assert _uris_in("`material://a/b.pdf?x=1#page=2`") == {"a/b.pdf"}


# ------------------------------------------------------------ validator tier
def _wire(mini_repo, *, uri: str, manifest_files: dict | None):
    """Point a canonical note at `uri`, optionally writing a manifest."""
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.write_text(note.read_text(encoding="utf-8") + f"\nSee `{uri}`.\n",
                    encoding="utf-8")
    if manifest_files is not None:
        (mini_repo / "records" / "materials-manifest.yaml").write_text(
            yaml.safe_dump({"schema_version": 1, "captured": "2026-08-07",
                            "totals": {"files": len(manifest_files), "bytes": 0},
                            "files": manifest_files}), encoding="utf-8")
    return validate(load_repo(mini_repo))


def test_missing_manifest_is_a_warning_not_an_error(mini_repo):
    issues = _wire(mini_repo, uri="material://a.pdf", manifest_files=None)
    assert "MATERIALS-MANIFEST" in codes(issues, "W")
    assert codes(issues, "E") == []


@pytest.mark.parametrize(
    "content",
    [
        "{",
        "- not\n- a\n- mapping\n",
        "schema_version: 1\nfiles: []\n",
        "schema_version: 1\nfiles:\n  a.pdf: 5\n",
    ],
)
def test_malformed_materials_manifest_is_reported_without_crashing(
    mini_repo, content
):
    manifest = mini_repo / "records/materials-manifest.yaml"
    manifest.write_text(content, encoding="utf-8")
    issues = validate(load_repo(mini_repo))
    assert "MATERIALS-MANIFEST" in codes(issues, "E")


def test_referenced_file_gone_from_disk_is_an_error(mini_repo):
    materials = mini_repo.parent / "materials"
    (materials / "a.pdf").write_text("alpha", encoding="utf-8")
    manifest = {"a.pdf": {"size": 5, "sha256": "x"}}

    clean = _wire(mini_repo, uri="material://a.pdf", manifest_files=manifest)
    assert "MATERIAL-MISSING" not in codes(clean)

    (materials / "a.pdf").unlink()
    broken = validate(load_repo(mini_repo))
    assert "MATERIAL-MISSING" in codes(broken, "E")


def test_reference_absent_from_the_manifest_is_an_error(mini_repo):
    """Unrestorable: no backup was ever known to need this file."""
    (mini_repo.parent / "materials" / "a.pdf").write_text("alpha", encoding="utf-8")
    issues = _wire(mini_repo, uri="material://a.pdf", manifest_files={})
    assert "MATERIAL-UNREGISTERED" in codes(issues, "E")


def test_unreferenced_inventory_drift_only_warns(mini_repo):
    """Reorganising materials nags; it does not block a commit."""
    issues = _wire(mini_repo, uri="material://a.pdf",
                   manifest_files={"a.pdf": {"size": 5, "sha256": "x"},
                                   "gone.pdf": {"size": 9, "sha256": "y"}})
    (mini_repo.parent / "materials" / "a.pdf").write_text("alpha", encoding="utf-8")
    issues = validate(load_repo(mini_repo))
    assert "MATERIALS-DRIFT" in codes(issues, "W")
    assert "MATERIALS-DRIFT" not in codes(issues, "E")


def test_offline_tree_warns_once_instead_of_erroring_per_file(mini_repo):
    """An unmounted drive is not data loss and must not produce 1,141 errors."""
    (mini_repo.parent / "materials").rmdir()
    manifest = {f"f{i}.pdf": {"size": 1, "sha256": "z"} for i in range(50)}
    issues = _wire(mini_repo, uri="material://f0.pdf", manifest_files=manifest)
    assert codes(issues, "W").count("MATERIALS-OFFLINE") == 1
    assert "MATERIAL-MISSING" not in codes(issues, "E")


def test_dangling_materials_symlink_warns_offline(mini_repo):
    """A link to nowhere is unmounted: one warning, no per-file errors."""
    link = mini_repo.parent / "materials"
    link.rmdir()
    link.symlink_to(mini_repo.parent / "no-such-tree", target_is_directory=True)
    manifest = {f"f{i}.pdf": {"size": 1, "sha256": "z"} for i in range(50)}
    issues = _wire(mini_repo, uri="material://f0.pdf", manifest_files=manifest)
    assert codes(issues, "W").count("MATERIALS-OFFLINE") == 1
    assert "MATERIAL-MISSING" not in codes(issues, "E")


def test_symlinked_materials_tree_runs_the_full_inventory(mini_repo):
    """A link to a readable tree verifies against its target: no
    MATERIALS-OFFLINE, and the inventory behind it is real — a deleted
    file errors and unreferenced drift warns, exactly as with a plain
    directory."""
    link = mini_repo.parent / "materials"
    link.rmdir()
    real = mini_repo.parent / "real-materials"
    (real / "Books").mkdir(parents=True)
    (real / "Books" / "a.pdf").write_text("alpha", encoding="utf-8")
    farm = real / ".flat"
    farm.mkdir()
    (farm / "source-x").symlink_to("../Books")
    link.symlink_to(real, target_is_directory=True)
    manifest = {"Books/a.pdf": {"size": 5, "sha256": "x"}}

    clean = _wire(mini_repo, uri="material://source-x/a.pdf",
                  manifest_files=manifest)
    assert "MATERIALS-OFFLINE" not in codes(clean, "W")
    assert "MATERIAL-MISSING" not in codes(clean, "E")
    assert "MATERIAL-UNREGISTERED" not in codes(clean, "E")

    (real / "Books" / "a.pdf").unlink()
    broken = validate(load_repo(mini_repo))
    assert "MATERIAL-MISSING" in codes(broken, "E")

    (real / "Books" / "a.pdf").write_text("alpha", encoding="utf-8")
    drifted_manifest = dict(manifest)
    drifted_manifest["gone.pdf"] = {"size": 9, "sha256": "y"}
    (mini_repo / "records" / "materials-manifest.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "captured": "2026-08-07",
                        "totals": {"files": 2, "bytes": 0},
                        "files": drifted_manifest}), encoding="utf-8")
    drifted = validate(load_repo(mini_repo))
    assert "MATERIALS-DRIFT" in codes(drifted, "W")


def test_symlinked_materials_root_keeps_inner_aliases_inside_its_target(mini_repo):
    link = mini_repo.parent / "materials"
    link.rmdir()
    real = mini_repo.parent / "real-materials"
    real.mkdir()
    outside = mini_repo.parent / "outside-materials"
    outside.mkdir()
    (outside / "a.pdf").write_text("alpha", encoding="utf-8")
    (real / ".flat").mkdir()
    (real / ".flat/source-x").symlink_to(outside)
    link.symlink_to(real, target_is_directory=True)
    issues = _wire(mini_repo, uri="material://source-x/a.pdf", manifest_files={})
    assert "MATERIALS-OFFLINE" not in codes(issues, "W")
    assert "MATERIAL-MISSING" in codes(issues, "E")


def test_unreadable_symlinked_materials_target_warns_offline(mini_repo, monkeypatch):
    from learning_os.store.materials import resolution as materials

    link = mini_repo.parent / "materials"
    link.rmdir()
    real = mini_repo.parent / "real-materials"
    real.mkdir()
    link.symlink_to(real, target_is_directory=True)
    original = materials.os.access
    monkeypatch.setattr(materials.os, "access", lambda path, mode: (
        False if path == real else original(path, mode)))
    issues = _wire(mini_repo, uri="material://a.pdf", manifest_files={})
    assert codes(issues, "W").count("MATERIALS-OFFLINE") == 1
    assert "MATERIAL-MISSING" not in codes(issues, "E")
    assert any("not readable" in issue.message for issue in issues
               if issue.code == "MATERIALS-OFFLINE")


# ------------------------------------------------------------- evidence layer
#
# A complaint quotes the inputs that failed, fixture targets included. That is
# evidence about the system, not a reference any record resolves through, so
# the sweep reads every other canonical text but not work/complaints/
# (LearningOS #19) — the boundary check_ownership already draws for GEN-INPUT
# (#4). Both sides are pinned: the exemption must hold, and it must stay
# exactly that wide.

_FIXTURE_TARGET = "material://source-x/foo.pdf"


def _quote_in(mini_repo, rel: str):
    """Make `rel` quote the fixture target in an inline code span.

    An existing document gains the sentence; a new one is a small note, so the
    canonical note keeps its frontmatter.
    """
    path = mini_repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else "# Observed\n"
    path.write_text(f"{text}\nThe fixture target `{_FIXTURE_TARGET}` was refused.\n",
                    encoding="utf-8")


def _validate_against_empty_inventory(mini_repo):
    """Validate with the sweep armed: a manifest exists and the tree is mounted."""
    (mini_repo / "records" / "materials-manifest.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "captured": "2026-08-07",
                        "totals": {"files": 0, "bytes": 0}, "files": {}}),
        encoding="utf-8")
    return validate(load_repo(mini_repo))


@pytest.mark.parametrize(
    "rel",
    [
        "work/complaints/2026-10-23-observed.md",
        "work/complaints/archive/2026-10-23-observed.md",
    ],
)
def test_a_complaint_may_quote_an_unresolvable_material_target(mini_repo, rel):
    """Quoting a failing fixture must not turn the whole tree red (LearningOS #19).

    One validation error anywhere blocks the pre-commit gate and every
    canonical write, so a complaint about material handling could otherwise
    block the very workflow that files it.
    """
    _quote_in(mini_repo, rel)
    issues = _validate_against_empty_inventory(mini_repo)
    assert "MATERIAL-MISSING" not in codes(issues, "E")
    assert codes(issues, "E") == []


@pytest.mark.parametrize(
    "rel",
    [
        "knowledge/notes/mathematics/note-demo.md",
        "work/active/workspace-demo/CONTEXT.md",
        # A sibling that merely shares the prefix is not inside the subtree.
        "work/complaints-archive/2026-10-23-observed.md",
    ],
)
def test_the_same_target_outside_the_evidence_layer_still_errors(mini_repo, rel):
    """The exemption is the complaints subtree and nothing wider.

    A canonical record whose material is gone is the failure the sweep exists
    to catch; a note or a workspace that points at the same unresolvable target
    must still say so.
    """
    _quote_in(mini_repo, rel)
    issues = _validate_against_empty_inventory(mini_repo)
    assert any(issue.code == "MATERIAL-MISSING" and "source-x/foo.pdf" in issue.message
               for issue in issues if issue.severity == "E")


# --------------------------------------------------------------- URI carriers
#
# The sweep is a regex over documents, not a field walk, so how far a reference
# extends is decided by its delimiter. Both readings below are wrong for the
# other's input, which is why the field's contract decides between them.

@pytest.mark.parametrize(
    ("text", "expected", "why"),
    [
        (
            "vault_path: material://source-a/lecture-slides/VL 01-Introduction.pdf\n",
            "source-a/lecture-slides/VL 01-Introduction.pdf",
            "a carrier scalar runs to end of line; filenames legitimately "
            "contain spaces and truncating one reports it missing under a name "
            "nobody wrote",
        ),
        (
            '  vault_path: "material://source-a/exercise-slides/Übung 02 .pdf"\n',
            "source-a/exercise-slides/Übung 02 .pdf",
            "a quoted scalar resolves identically to a bare one",
        ),
        (
            "- material: material://source-b/x y.pdf\n",
            "source-b/x y.pdf",
            "a carrier inside a sequence item is still a carrier",
        ),
        (
            "    locator: material://source-v/Velleman.pdf (569 pp); located by\n",
            "source-v/Velleman.pdf",
            "locator is prose that may continue past the URI, so it keeps the "
            "whitespace-delimited reading",
        ),
        (
            "See `material://source-c/a b.pdf` inline\n",
            "source-c/a b.pdf",
            "the Markdown code span keeps working",
        ),
    ],
)
def test_a_material_reference_extends_as_far_as_its_field_says(text, expected, why):
    from learning_os.derive.validation.materials import uris_in as _uris_in

    assert expected in _uris_in(text), why


def test_one_filename_in_two_normal_forms_is_one_filename():
    """The inventory is walked off a macOS filesystem; the URIs are not.

    APFS hands back decomposed names (NFD) and resolves either form to the same
    file, so a reference can verify against the tree and then fail to match its
    own inventory entry — reported as never inventoried, under a name identical
    on screen to the one that is right there in the manifest.
    """
    import unicodedata

    from learning_os.derive.validation.materials import _nfc

    name = "machine-learning/classical/aml-ss26-lectures/exercise-slides/Übung 02 .pdf"
    decomposed = unicodedata.normalize("NFD", name)
    composed = unicodedata.normalize("NFC", name)
    assert decomposed != composed, "the fixture must actually differ, or it proves nothing"
    assert _nfc(decomposed) == _nfc(composed)
    assert {_nfc(composed)} - {_nfc(decomposed)} == set()


def test_report_summary_agrees_with_the_exit_code(tmp_path, capsys):
    """An unregistered file is a report, so the run succeeded and must say so.

    A summary that reads FAIL beside a zero exit tells the person watching the
    log and the script reading `$?` two different things, which is the split
    this tool exists to close.
    """
    base = tmp_path / "materials"
    base.mkdir()
    (base / "a.pdf").write_bytes(b"hello")
    manifest = mm.build(base)
    (base / "extra.pdf").write_bytes(b"surprise")

    result = mm.verify(manifest, base, deep=True)
    assert result["unregistered"] == ["extra.pdf"]
    code = mm._report(result, base, deep=True)
    out = capsys.readouterr().out

    assert code == 0
    assert "FAIL" not in out
    assert "not a failure" in out

    (base / "a.pdf").write_bytes(b"HELLO")  # same length, different bytes
    failing = mm.verify(manifest, base, deep=True)
    code = mm._report(failing, base, deep=True)
    out = capsys.readouterr().out
    assert code != 0
    assert "FAIL" in out


# ------------------------------------------------------- earlier fingerprints (3.5)


def _write_short_pdf(path: Path, texts: list[str], size: int = 9) -> None:
    """A small-font minimal PDF whose full page lines survive pdftotext."""
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{3 + i * 3} 0 R" for i in range(len(texts)))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(texts)} >>".encode())
    for index, text in enumerate(texts):
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Contents {4 + index * 3} 0 R "
            f"/Resources << /Font << /F1 {5 + index * 3} 0 R >> >> >>".encode()
        )
        stream = f"BT /F1 {size} Tf 40 740 Td ({text}) Tj ET".encode()
        objects.append(
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
            + stream + b"\nendstream"
        )
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF".encode()
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def _sync_manifest(root: Path, captured: str, key: str):
    from gateway_helpers import approved_v2_call

    from learning_os.domain.material_inventory import render_manifest

    pdf = root.parent / "materials/source-demo-book/lecture-01.pdf"
    raw = pdf.read_bytes()
    import hashlib

    digest = hashlib.sha256(raw).hexdigest()
    record = {
        "schema_version": 1,
        "captured": captured,
        "totals": {"files": 1, "bytes": len(raw)},
        "files": {
            "source-demo-book/lecture-01.pdf": {
                "size": len(raw), "sha256": digest,
            },
        },
    }
    result = approved_v2_call(
        root, capability="materials.manifest.sync",
        payload={"record": record},
        artifact_ids=["file:records/materials-manifest.yaml"],
        idempotency_key=key,
    )
    return result, digest, render_manifest


def test_manifest_sync_writes_earlier_pages_and_leaves_notes_connections_untouched(
    mini_repo: Path, tmp_path: Path,
) -> None:
    import hashlib

    from repo_builders import run_los
    from test_study_save import _explanation_item, _seal_and_submit, _study_repo

    root, _sha0, _prefix0 = _study_repo(mini_repo)
    pdf = root.parent / "materials/source-demo-book/lecture-01.pdf"
    p1 = "relocate amber birch cedar delta ember fable grove hotel star"
    p2 = "second quote conditional expectation maximum likelihood survives here"
    p3 = "third page carries enough readable letters without any stored words"
    _write_short_pdf(pdf, [p1, p2, p3])
    raw = pdf.read_bytes()
    sha1 = hashlib.sha256(raw).hexdigest()
    from learning_os.domain.material_inventory import render_manifest

    manifest = {
        "schema_version": 1,
        "captured": "2026-12-20",
        "totals": {"files": 1, "bytes": len(raw)},
        "files": {
            "source-demo-book/lecture-01.pdf": {"size": len(raw), "sha256": sha1},
        },
    }
    (root / "records/materials-manifest.yaml").write_text(
        render_manifest(manifest), encoding="utf-8",
    )
    prefix = sha1[:12]
    explanation = _explanation_item(prefix, pages=[f"{prefix}:1-3"])
    connection = {
        "type": "connection", "from": "Variance", "kind": "motivates",
        "to": "Expected value", "reason": "variance uses the mean",
        "page": f"{prefix}:2",
        "quote": "conditional expectation maximum likelihood",
    }
    code, out, err = _seal_and_submit(
        root, {"items": [explanation, connection]}, "earlier-save",
        capability="study.save", tmp_path=tmp_path,
    )
    assert code == 0, out + err
    note_path = next(
        (root / "knowledge/notes/mathematics").glob("note-expected-value-*.md")
    )
    before_note = note_path.read_bytes()
    rel_path = root / "knowledge/concept-relations.yaml"
    rel_before = rel_path.read_bytes()

    # New version: old page 1 moved to page 2, old page 2 removed, only 2 pages.
    _write_short_pdf(pdf, [
        "fresh cover page with completely unrelated words and enough letters",
        p1,
    ])
    result, sha2, _ = _sync_manifest(root, "2026-12-24", "earlier-sync-1")
    assert result.returncode == 0, result.stdout + result.stderr
    stored = yaml.safe_load(
        (root / "records/materials-manifest.yaml").read_text(encoding="utf-8")
    )
    entry = stored["files"]["source-demo-book/lecture-01.pdf"]
    assert entry["sha256"] == sha2
    assert entry["earlier"] == [{
        "sha256": sha1, "date": "2026-12-24",
        "pages": {"1": 2, "2": None},
    }]
    assert note_path.read_bytes() == before_note
    assert rel_path.read_bytes() == rel_before
    repo = load_repo(root)
    from learning_os.store.practice import relation_evidence_state

    conn = next(row for row in repo.relations
                if row.get("from") == "concept-variance"
                and row.get("type") == "motivates"
                and row.get("to") == "concept-expected-value")
    assert relation_evidence_state(repo, conn) == "stale"
    # The H:N old fingerprint opens the new file at the page with the words.
    moved = run_los(root, "material-span", f"{prefix}:1", "--text")
    assert moved.returncode == 0, moved.stderr
    assert "This file was replaced on 24 Dec 2026; this page is now pdf p. 2." in moved.stdout
    assert "pdf p. 2 of 2" in moved.stdout
    lost = run_los(root, "material-span", f"{prefix}:2", "--text")
    assert lost.returncode == 0, lost.stderr
    assert "the words this rested on were not found in it" in lost.stdout
    # A page without an entry opens at its old number clamped to the last page.
    plain = run_los(root, "material-span", f"{prefix}:3", "--text")
    assert plain.returncode == 0, plain.stderr
    assert "This file was replaced on 24 Dec 2026; the page may have moved." in plain.stdout
    assert "pdf p. 2 of 2" in plain.stdout

    # Replaced twice: original words are looked up anew, never through page 2.
    _write_short_pdf(pdf, [
        "fresh cover page again with unrelated words and enough letters",
        "another fresh middle page with different readable letters here",
        p1,
    ])
    result2, sha3, _ = _sync_manifest(root, "2026-12-28", "earlier-sync-2")
    assert result2.returncode == 0, result2.stdout + result2.stderr
    stored2 = yaml.safe_load(
        (root / "records/materials-manifest.yaml").read_text(encoding="utf-8")
    )
    entry2 = stored2["files"]["source-demo-book/lecture-01.pdf"]
    assert entry2["sha256"] == sha3
    assert entry2["earlier"] == [
        {"sha256": sha1, "date": "2026-12-24", "pages": {"1": 3, "2": None}},
        {"sha256": sha2, "date": "2026-12-28", "pages": {}},
    ]
    again = run_los(root, "material-span", f"{prefix}:1", "--text")
    assert again.returncode == 0, again.stderr
    assert "This file was replaced on 24 Dec 2026; this page is now pdf p. 3." in again.stdout
    assert "pdf p. 3 of 3" in again.stdout


def test_invented_deck_relocation_cases(mini_repo: Path, tmp_path: Path) -> None:
    import hashlib

    from repo_builders import run_los
    from test_study_save import _seal_and_submit, _study_repo

    root, _sha, _prefix = _study_repo(mini_repo)
    pdf = root.parent / "materials/source-demo-book/lecture-01.pdf"
    old_pages = [
        "cover page old version has enough readable letters for the fixture",
        "p2 quoted words on old page two edited here for the fixture",
        "p3 quoted words on old page three removed here for the fixture",
        "p4 quoted words on old page four picture here for the fixture",
        "p5 duplicated quote words old five here enough letters fixture",
        "p6 alpha quote six first here plus beta quote six second here fixture",
        "p7 gamma quote seven first here and delta quote seven second here fixture",
        "p8 quote words on old page eight far page here enough letters fixture",
    ]
    _write_short_pdf(pdf, old_pages)
    raw = pdf.read_bytes()
    sha1 = hashlib.sha256(raw).hexdigest()
    prefix = sha1[:12]
    from learning_os.domain.material_inventory import render_manifest

    manifest = {
        "schema_version": 1,
        "captured": "2026-12-20",
        "totals": {"files": 1, "bytes": len(raw)},
        "files": {
            "source-demo-book/lecture-01.pdf": {"size": len(raw), "sha256": sha1},
        },
    }
    (root / "records/materials-manifest.yaml").write_text(
        render_manifest(manifest), encoding="utf-8",
    )
    kinds = [
        ("Variance", "generalizes", "Expected value"),
        ("Variance", "derives", "Expected value"),
        ("Variance", "contrasts-with", "Expected value"),
        ("Variance", "motivates", "Expected value"),
        ("Variance", "applies-in", "Expected value"),
        ("Expected value", "generalizes", "Variance"),
        ("Expected value", "derives", "Variance"),
        ("Expected value", "contrasts-with", "Variance"),
        ("Expected value", "motivates", "Variance"),
    ]
    quotes = [
        (2, "quoted words on old page two"),
        (3, "quoted words on old page three"),
        (4, "quoted words on old page four"),
        (5, "duplicated quote words old five"),
        (6, "alpha quote six first"),
        (6, "beta quote six second"),
        (7, "gamma quote seven first"),
        (7, "delta quote seven second"),
        (8, "quote words on old page eight"),
    ]
    items = [
        {"type": "connection", "from": origin, "kind": kind, "to": target,
         "reason": "fixture relation reason",
         "page": f"{prefix}:{page}", "quote": quote}
        for (origin, kind, target), (page, quote) in zip(kinds, quotes, strict=True)
    ]
    for batch, key in ((items[:5], "invented-1"), (items[5:], "invented-2")):
        code, out, err = _seal_and_submit(
            root, {"items": batch}, key, capability="study.save",
            tmp_path=tmp_path,
        )
        assert code == 0, out + err

    new_pages = [
        "new cover page for the shorter version with enough readable letters",
        "new second page replaced edited content with enough readable letters",
        "new third page carries beta quote six second here for the fixture",
        "x",  # picture only: no readable text and no stored words
        "new fifth page carries duplicated quote words old five and alpha quote six first here",
        "new sixth page carries duplicated quote words old five gamma quote seven first and delta quote seven second here",
    ]
    _write_short_pdf(pdf, new_pages)
    result, sha2, _ = _sync_manifest(root, "2026-12-24", "invented-sync")
    assert result.returncode == 0, result.stdout + result.stderr
    stored = yaml.safe_load(
        (root / "records/materials-manifest.yaml").read_text(encoding="utf-8")
    )
    pages = stored["files"]["source-demo-book/lecture-01.pdf"]["earlier"][0]["pages"]
    assert pages == {
        "2": None,   # page edited away
        "3": None,   # page removed
        "4": None,   # picture only page
        "7": 6,      # both quotes still on one page
        "8": None,   # file now shorter, words gone
    }
    assert "5" not in pages  # words now stand on two pages
    assert "6" not in pages  # two quotes of one page land on different pages

    found = run_los(root, "material-span", f"{prefix}:7", "--text")
    assert found.returncode == 0, found.stderr
    assert "this page is now pdf p. 6." in found.stdout
    assert "pdf p. 6 of 6" in found.stdout
    duplicate = run_los(root, "material-span", f"{prefix}:5", "--text")
    assert duplicate.returncode == 0, duplicate.stderr
    assert "the page may have moved" in duplicate.stdout
    far = run_los(root, "material-span", f"{prefix}:8", "--text")
    assert far.returncode == 0, far.stderr
    assert "the words this rested on were not found in it" in far.stdout
    assert "pdf p. 6 of 6" in far.stdout


def test_per_page_relocation_reports_each_outcome_and_never_overstates_clamped(
    mini_repo: Path, tmp_path: Path,
) -> None:
    import hashlib

    from repo_builders import run_los
    from test_study_save import _explanation_item, _seal_and_submit, _study_repo

    root, _sha, _prefix = _study_repo(mini_repo)
    pdf = root.parent / "materials/source-demo-book/lecture-01.pdf"
    p1 = "relocate amber birch cedar delta ember fable grove hotel"
    p2 = "moved quote conditional expectation maximum likelihood survives"
    p3 = "filler page old version with enough readable letters here"
    _write_short_pdf(pdf, [p1, p2, p3])
    raw = pdf.read_bytes()
    sha1 = hashlib.sha256(raw).hexdigest()
    from learning_os.domain.material_inventory import render_manifest

    manifest = {
        "schema_version": 1, "captured": "2026-12-20",
        "totals": {"files": 1, "bytes": len(raw)},
        "files": {"source-demo-book/lecture-01.pdf": {"size": len(raw), "sha256": sha1}},
    }
    (root / "records/materials-manifest.yaml").write_text(render_manifest(manifest), encoding="utf-8")
    prefix = sha1[:12]
    explanation = _explanation_item(prefix, pages=[f"{prefix}:1"])
    connection = {
        "type": "connection", "from": "Variance", "kind": "motivates",
        "to": "Expected value", "reason": "quote lost later",
        "page": f"{prefix}:2",
        "quote": "conditional expectation maximum likelihood",
    }
    code, out, err = _seal_and_submit(
        root, {"items": [explanation, connection]}, "pagestat-save",
        capability="study.save", tmp_path=tmp_path,
    )
    assert code == 0, out + err
    # New version: old p1 moved to p3; old p2's words are gone; three pages.
    _write_short_pdf(pdf, [
        "new cover page unrelated enough readable letters here",
        "new middle page unrelated enough readable letters here",
        p1,
    ])
    result, sha2, _ = _sync_manifest(root, "2026-12-24", "pagestat-sync")
    assert result.returncode == 0, result.stdout + result.stderr
    both = run_los(root, "material-span", f"{prefix}:1-2", "--text")
    assert both.returncode == 0, both.stderr
    assert "pdf p. 1 is now pdf p. 3" in both.stdout
    assert "the words from pdf p. 2 were not found in it" in both.stdout
    assert "pdf p. 2 is now" not in both.stdout
    # A mapped page beyond the current length is navigation only, not found.
    stored = yaml.safe_load((root / "records/materials-manifest.yaml").read_text(encoding="utf-8"))
    stored["files"]["source-demo-book/lecture-01.pdf"]["earlier"][0]["pages"]["1"] = 99
    (root / "records/materials-manifest.yaml").write_text(render_manifest(stored), encoding="utf-8")
    beyond = run_los(root, "material-span", f"{prefix}:1", "--text")
    assert beyond.returncode == 0, beyond.stderr
    assert "recorded on pdf p. 99, beyond the current file (3 pages)" in beyond.stdout
    assert "only a possible location" in beyond.stdout
    assert "is now pdf p." not in beyond.stdout


def test_move_and_replace_carries_earlier_history_and_relocates(
    mini_repo: Path, tmp_path: Path,
) -> None:
    import hashlib

    from gateway_helpers import approved_v2_call
    from repo_builders import run_los
    from test_study_save import _explanation_item, _seal_and_submit, _study_repo

    from learning_os.domain.material_inventory import render_manifest

    root, _sha, _prefix = _study_repo(mini_repo)
    old_pdf = root.parent / "materials/source-demo-book/lecture-01.pdf"
    p1 = "relocate amber birch cedar delta ember fable grove hotel"
    _write_short_pdf(old_pdf, [p1, "old second page readable letters enough here"])
    raw = old_pdf.read_bytes()
    sha1 = hashlib.sha256(raw).hexdigest()
    manifest = {
        "schema_version": 1, "captured": "2026-12-20",
        "totals": {"files": 1, "bytes": len(raw)},
        "files": {"source-demo-book/lecture-01.pdf": {"size": len(raw), "sha256": sha1}},
    }
    (root / "records/materials-manifest.yaml").write_text(render_manifest(manifest), encoding="utf-8")
    prefix = sha1[:12]
    code, out, err = _seal_and_submit(
        root, {"items": [_explanation_item(prefix, pages=[f"{prefix}:1"])]},
        "move-replace-save", capability="study.save", tmp_path=tmp_path,
    )
    assert code == 0, out + err
    # Move to another path and replace the bytes in the same manifest sync.
    moved = root.parent / "materials/source-demo-book/lecture-01-moved.pdf"
    old_pdf.unlink()
    _write_short_pdf(moved, [
        "new cover page unrelated enough readable letters here",
        p1,
    ])
    raw2 = moved.read_bytes()
    sha2 = hashlib.sha256(raw2).hexdigest()
    record = {
        "schema_version": 1, "captured": "2026-12-24",
        "totals": {"files": 1, "bytes": len(raw2)},
        "files": {"source-demo-book/lecture-01-moved.pdf": {"size": len(raw2), "sha256": sha2}},
    }
    proc = approved_v2_call(
        root, capability="materials.manifest.sync", payload={"record": record},
        artifact_ids=["file:records/materials-manifest.yaml"],
        idempotency_key="move-replace-sync",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    stored = yaml.safe_load((root / "records/materials-manifest.yaml").read_text(encoding="utf-8"))
    entry = stored["files"]["source-demo-book/lecture-01-moved.pdf"]
    assert entry["earlier"][0]["sha256"] == sha1
    assert entry["earlier"][0]["pages"] == {"1": 2}
    assert "source-demo-book/lecture-01.pdf" not in stored["files"]
    moved_span = run_los(root, "material-span", f"{prefix}:1", "--text")
    assert moved_span.returncode == 0, moved_span.stderr
    assert "this page is now pdf p. 2." in moved_span.stdout
    assert "lecture-01-moved" in moved_span.stdout


def test_moved_pages_follow_the_page_and_not_only_its_words() -> None:
    from learning_os.domain.material_inventory import moved_pages

    old = {
        1: "cover of the lecture on regression",
        2: "gradient descent takes small steps against the slope",
        3: "gradient descent takes small steps against the slope until the loss stops falling",
        4: "agenda",
        5: "ridge regression adds a penalty on large weights to the loss",
        6: "a page about something the new edition no longer has",
        7: "the lasso sets some weights to exactly zero",
    }
    new = {
        1: "cover of the lecture on regression",
        2: "a fresh page on the history of the field",
        3: "gradient descent takes small steps against the slope",
        4: "gradient descent takes small steps against the slope until the loss stops falling",
        5: "agenda today",
        6: "ridge regression adds a penalty on large weights to the squared loss",
        7: "the lasso sets some weights to exactly zero",
    }
    assert moved_pages(old, new, old) == {1: 1, 2: 3, 3: 4, 4: 5, 5: 6, 7: 7}
    assert moved_pages({}, new, [3]) == {}


def test_manifest_sync_finds_an_edited_page_and_the_whole_range_of_a_note(
    mini_repo: Path, tmp_path: Path,
) -> None:
    import hashlib

    from repo_builders import run_los
    from test_study_save import _explanation_item, _seal_and_submit, _study_repo

    from learning_os.domain.material_inventory import render_manifest

    root, _sha, _prefix = _study_repo(mini_repo)
    pdf = root.parent / "materials/source-demo-book/lecture-01.pdf"
    pages = [
        "relocate amber birch cedar delta ember fable grove hotel",
        "second page speaks about conditional expectation and nothing else here",
        "third page carries enough readable letters about the maximum likelihood",
    ]
    _write_short_pdf(pdf, pages)
    raw = pdf.read_bytes()
    sha1 = hashlib.sha256(raw).hexdigest()
    prefix = sha1[:12]
    (root / "records/materials-manifest.yaml").write_text(render_manifest({
        "schema_version": 1, "captured": "2026-12-20",
        "totals": {"files": 1, "bytes": len(raw)},
        "files": {"source-demo-book/lecture-01.pdf": {"size": len(raw), "sha256": sha1}},
    }), encoding="utf-8")
    code, out, err = _seal_and_submit(
        root, {"items": [_explanation_item(prefix, pages=[f"{prefix}:1-3"])]}, "range-save",
        capability="study.save", tmp_path=tmp_path,
    )
    assert code == 0, out + err
    cache = root / "generated/.text-cache" / sha1
    cache.mkdir(parents=True, exist_ok=True)
    for number, text in enumerate(pages, 1):
        (cache / f"pp-{number:04d}.txt").write_text(text, encoding="utf-8")
    # One page more in front, and the words the note rested on were edited.
    _write_short_pdf(pdf, [
        "fresh cover page with completely unrelated words and enough letters",
        "relocate the amber, a birch, one cedar, delta ember fable grove hotel",
        *pages[1:],
    ])
    result, _sha2, _ = _sync_manifest(root, "2026-12-24", "range-sync")
    assert result.returncode == 0, result.stdout + result.stderr
    stored = yaml.safe_load((root / "records/materials-manifest.yaml").read_text(encoding="utf-8"))
    earlier = stored["files"]["source-demo-book/lecture-01.pdf"]["earlier"]
    assert earlier[0]["pages"] == {"1": 2, "2": 3, "3": 4}
    moved = run_los(root, "material-span", f"{prefix}:1", "--text")
    assert "This file was replaced on 24 Dec 2026; this page is now pdf p. 2." in moved.stdout


def test_refresh_scan_follows_content_and_deep_rechecks_bytes(tmp_path, monkeypatch):
    import refresh_materials as refresh

    base = make_tree(tmp_path, {"a.pdf": "alpha", "b.pdf": "beta", "c.pdf": "gamma"})
    old = refresh.scan(base, {}, False)
    with patch.object(mm, "sha256", wraps=mm.sha256) as hash_file:
        assert refresh.scan(base, old, False) == old
        hash_file.assert_not_called()
        assert refresh.scan(base, old, True) == old
        assert hash_file.call_count == 3
    (base / "a.pdf").rename(base / "moved.pdf")
    (base / "b.pdf").write_text("else")
    (base / "c.pdf").unlink()
    (base / "new.pdf").write_text("new")
    assert refresh.delta(old, refresh.scan(base, old, False)) == {
        "new": ["new.pdf"], "renamed": {"a.pdf": "moved.pdf"},
        "changed": ["b.pdf"], "missing": ["c.pdf"],
    }
    versions = refresh._versions()
    monkeypatch.setattr(refresh.lexical, "LEXICAL_BUILDER", "next")
    assert refresh._versions() != versions


def test_refresh_check_never_writes_and_contends_with_publisher(tmp_path, monkeypatch, capsys):
    import fcntl
    import os

    import refresh_materials as refresh

    root = tmp_path / "repository"
    root.mkdir()
    make_tree(tmp_path / "materials", {"a.pdf": "alpha"})
    monkeypatch.setattr(refresh, "ROOT", root)
    assert refresh.main(["--check", "--deep"]) == 1
    assert "1 new" in capsys.readouterr().out
    assert list(root.iterdir()) == []
    fd = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert refresh.main([]) == 3
        assert list(root.iterdir()) == []
    finally:
        os.close(fd)


def test_refresh_failure_does_not_certify_partial_work(tmp_path, monkeypatch, capsys):
    import refresh_materials as refresh

    root = tmp_path / "repository"
    root.mkdir()
    make_tree(tmp_path / "materials", {"a.pdf": "alpha"})
    monkeypatch.setattr(refresh, "ROOT", root)
    with patch.object(refresh, "_run", side_effect=OSError("interrupted")):
        assert refresh.main([]) == 1
    assert "Stopped at inventory" in capsys.readouterr().out
    directory = root / "generated/material-search"
    assert not (directory / "refresh.json").exists()
    log = directory / "refresh.log"
    assert "interrupted" in log.read_text()
    assert log.stat().st_mode & 0o077 == 0
    log.unlink()
    target = tmp_path / "protected"
    target.write_text("unchanged")
    log.symlink_to(target)
    assert refresh.main([]) == 1
    assert target.read_text() == "unchanged"


def test_refresh_leaves_a_damaged_pdf_out_and_reads_the_rest(tmp_path, monkeypatch):
    import refresh_materials as refresh

    monkeypatch.setattr(refresh, "ROOT", tmp_path / "repository")
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4\nnot really a pdf\n")
    assert refresh._extract((broken, "b" * 64, "broken.pdf")) == ("b" * 64, "broken.pdf", refresh.UNREADABLE)

    class Workers:
        def __init__(self, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def map(self, _function, jobs):
            return [(digest, rel, refresh.UNREADABLE if rel == "broken.pdf" else 2) for _, digest, rel in jobs]

    monkeypatch.setattr(refresh, "ProcessPoolExecutor", Workers)
    monkeypatch.setattr(refresh.text, "_persist_text_node", lambda *_: None)
    monkeypatch.setattr(refresh.text, "_prune", lambda *_: None)
    pdfs = {"a" * 64: "good.pdf", "b" * 64: "broken.pdf"}
    unreadable: list[str] = []
    assert refresh.refresh_text(tmp_path, pdfs, unreadable) == 2
    assert unreadable == ["broken.pdf"] and list(pdfs.values()) == ["good.pdf"]


def test_search_names_pdfs_the_last_refresh_has_not_seen(tmp_path):
    import json

    from learning_os.store.materials import search_index

    root = tmp_path / "repository"
    stamp = search_index.get_search_base_dir(root) / "refresh.json"
    stamp.parent.mkdir(parents=True)
    base = make_tree(tmp_path / "materials", {"a.pdf": "alpha", "b.pdf": "beta", "notes.txt": "x"})
    assert search_index.unrefreshed_pdfs(root) == []
    rows = {name: {"stat": [0, 0, (base / name).stat().st_size, (base / name).stat().st_mtime_ns, 0]}
            for name in ("a.pdf", "b.pdf")}
    stamp.write_text(json.dumps({"files": rows}))
    assert search_index.unrefreshed_pdfs(root) == []
    (base / "a.pdf").write_text("alpha, longer")
    (base / "b.pdf").unlink()
    (base / "new.PDF").write_text("new")
    (base / "notes.txt").write_text("changed, but never searched")
    assert search_index.unrefreshed_pdfs(root) == ["a.pdf", "b.pdf", "new.PDF"]


def test_refresh_detects_in_place_page_and_ocr_changes(tmp_path, monkeypatch):
    import os

    import refresh_materials as refresh

    sha = "a" * 64
    cache = refresh.lexical.get_text_cache_dir(tmp_path) / sha
    search = refresh.lexical.get_search_base_dir(tmp_path)
    outlines = refresh.lexical.get_outline_base_dir(tmp_path)
    db = refresh.dense.get_semantic_base_dir(tmp_path) / "generation.sqlite3"
    bundle = db.parent / "test.bundle"
    for folder in (cache, search, outlines, bundle):
        folder.mkdir(parents=True)
    monkeypatch.setattr(refresh.dense, "generation_files", lambda _: [db])
    monkeypatch.setattr(refresh.dense, "bundle_dir_path", lambda _: bundle)
    monkeypatch.setattr(refresh.dense, "verification_path", lambda _: db.with_suffix(".json"))
    for path in (db, db.with_suffix(".json"), search / "index-a.sqlite3", search / "references.sqlite3",
                 outlines / f"{sha}.json", cache / "index.json"):
        path.touch()
    page, ocr = cache / "pp-0001.txt", cache / refresh.machine_read.FILE_NAME
    page.write_text("before")
    ocr.write_text("before")
    unchanged = refresh._outputs(tmp_path, {sha})
    assert unchanged and unchanged == refresh._outputs(tmp_path, {sha})
    for path in (page, ocr):
        old = path.stat()
        path.write_text("change")
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        updated = refresh._outputs(tmp_path, {sha})
        assert updated != unchanged
        unchanged = updated
