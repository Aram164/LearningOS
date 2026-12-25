"""Optimizations must preserve parsing, publication, and transaction guards."""

from __future__ import annotations

import hashlib
import importlib.util
import tracemalloc
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from learning_os.derive.projection.outputs import write_outputs
from learning_os.domain.failures import TransactionConflict
from learning_os.store.loader import load_repo
from learning_os.store.loading import yamlio
from learning_os.store.transactions import TransactionService


@pytest.fixture(params=["installed", "python-fallback"])
def safe_loader(request, monkeypatch):
    if request.param == "installed":
        return yamlio.UniqueKeySafeLoader
    # Exercise the actual fallback selection in isolation; do not change the
    # loader used by the rest of the suite.
    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    spec = importlib.util.spec_from_file_location(
        "learning_os.store.loading._fallback_yamlio", yamlio.__file__,
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert issubclass(module.UniqueKeySafeLoader, yaml.SafeLoader)
    return module.UniqueKeySafeLoader


@pytest.mark.parametrize("text", [
    "nested: {id: first, id: second}",
    "id: first\nid: second\n",
    "? [unhashable, key]\n: value\n",
    "value: !!python/object/apply:os.system ['false']",
    "value: [unfinished",
])
def test_safe_loader_refuses_ambiguous_or_unsafe_yaml(safe_loader, text):
    with pytest.raises(yaml.YAMLError):
        yaml.load(text, Loader=safe_loader)


def test_safe_loader_preserves_merges_scalars_and_unicode(safe_loader):
    text = (
        "defaults: &defaults {title: Grüß dich, active: true}\n"
        "record:\n  <<: *defaults\n  title: Überprüfung\n"
        "  reviewed: 2026-09-07\n  quoted: '2026-09-07'\n"
        "  values: [null, 0, 1.25, yes, 'yes']\n"
        "  body: |\n    First line\n    Second line\n"
    )
    assert yaml.load(text, Loader=safe_loader) == yaml.safe_load(text)


def test_unchanged_outputs_keep_identity_and_repair_only_changed_bytes(mini_repo, monkeypatch):
    import learning_os.derive.projection.outputs as publisher

    repo = load_repo(mini_repo)
    outputs = {"manifest.json": "{}\n", "concept-index.md": "GENERATED\n"}
    write_outputs(repo, outputs)
    gen = mini_repo / "generated"
    manifest = gen / "manifest.json"
    original = manifest.stat()
    replaced = []
    replace = publisher.os.replace

    def tracked_replace(source, target):
        replaced.append(target.name)
        replace(source, target)

    monkeypatch.setattr(publisher.os, "replace", tracked_replace)
    write_outputs(repo, outputs)
    assert replaced == []
    assert (manifest.stat().st_ino, manifest.stat().st_mtime_ns) == (
        original.st_ino, original.st_mtime_ns,
    )
    # Text-mode reads would mistakenly regard CRLF corruption as identical.
    (gen / "concept-index.md").write_bytes(b"GENERATED\r\n")
    (gen / "stale.md").write_text("stale")
    write_outputs(repo, outputs)
    assert replaced == ["concept-index.md"]
    assert not (gen / "stale.md").exists()
    assert (gen / "concept-index.md").read_bytes() == b"GENERATED\n"
    replaced.clear()
    write_outputs(repo, {"manifest.json": "{\"new\": true}\n", "concept-index.md": "new\n"})
    assert replaced == ["concept-index.md", "manifest.json"]


def test_identical_canonical_write_preserves_inode_but_checks_revisions(tmp_path):
    target = tmp_path / "projects/registry/project-demo.yaml"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"unchanged\n")
    before = target.stat()
    service = TransactionService(tmp_path, _unmediated_test_only=True)
    validated = []
    result = service.commit(
        capability="project.update", writes={target: b"unchanged\n"},
        artifact_ids=["project-demo"], expected_revisions={"project-demo": 0},
        validate_state=lambda: validated.append(True) or [],
    )
    assert validated == [True]
    assert (target.stat().st_ino, target.stat().st_mtime_ns) == (
        before.st_ino, before.st_mtime_ns,
    )
    assert result.receipt_path.is_file()
    assert result.revisions == {"project-demo": 1}
    with pytest.raises(TransactionConflict):
        service.commit(
            capability="project.update", writes={target: b"unchanged\n"},
            artifact_ids=["project-demo"], expected_revisions={"project-demo": 0},
        )


def test_routes_resolve_once_per_build_and_refresh_material_existence(mini_repo, monkeypatch):
    from repo_builders import rich_fixture

    from learning_os.derive.projection.manifest import build_manifest
    from learning_os.derive.projection.projection import records_curriculum

    route_id, route = rich_fixture(mini_repo)
    repo = load_repo(mini_repo)
    study_map = next(iter(repo.study_maps.values()))
    study_map.data["stages"][0]["resources"] = [{
        "kind": "read", "label": route["title"],
        "source_id": "source-demo-book",
        "locator": "lecture-01.pdf — the current derivation",
        "scope_triage": "required-now",
    }]
    target = repo.materials_root / "source-demo-book/lecture-01.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("synthetic lecture\n")
    original = deepcopy(repo.module_source_maps)
    resolve = records_curriculum._project_material_resource
    resolved = []

    def tracked_resolve(repo, resource, **kwargs):
        resolved.append(resource["id"])
        return resolve(repo, resource, **kwargs)

    monkeypatch.setattr(records_curriculum, "_project_material_resource", tracked_resolve)
    for exists in (True, False):
        if not exists:
            target.unlink()
        resolved.clear()
        manifest = build_manifest(repo, "T1")
        assert resolved == [route_id]
        projected_route = manifest["module_source_maps"][0]["sources"][0]["unit_routes"][0]
        resource = manifest["study_maps"][0]["stages"][0]["resources"][0]
        assert projected_route["material_uri"] == "material://source-demo-book/lecture-01.pdf"
        assert projected_route["material_exists"] is exists
        if exists:
            assert resource["material_uri"] == projected_route["material_uri"]
            assert resource["material_exists"] is True
        else:
            # A vanished route must no longer provide an openable fallback.
            assert resource.get("material_exists") is not True
            assert "route_id" not in resource
        assert repo.module_source_maps == original


def test_one_validator_per_schema_is_built_and_reused(mini_repo):
    """Reuse is the optimization; the reported errors must not change.

    Building a Draft202012Validator re-resolves every `$ref` against the
    registry, and a full run checks hundreds of instances against a few dozen
    schemas. One validator per schema is the documented pattern — `iter_errors`
    does not mutate it — but only if the cache is keyed by schema name and a
    *missing* schema is never cached, because that is reported per instance.
    """
    from learning_os.derive.validation.core import Validator

    repo = load_repo(mini_repo)
    validator = Validator(repo, online=False)
    assert validator._validators == {}

    validator._schema_check("note", {"id": "note-x"}, "first.md")
    first = validator._validators["note"]
    validator._schema_check("note", {"id": "note-y"}, "second.md")
    assert validator._validators["note"] is first, "the validator was rebuilt"

    before = len(validator.issues)
    validator._schema_check("no-such-schema", {}, "a.yaml")
    validator._schema_check("no-such-schema", {}, "b.yaml")
    missing = [i for i in validator.issues[before:] if i.code == "SCHEMA-MISSING"]
    assert len(missing) == 2, "a missing schema must be reported for every instance"
    assert "no-such-schema" not in validator._validators


def test_transaction_receipts_read_through_the_shared_yaml_loader(mini_repo):
    """The receipts are parsed by the loader the rest of the repository uses.

    `yaml.safe_load` is the pure-Python loader, and 214 receipts cost about a
    second of parsing on every validate — which every canonical write runs.
    The shared loader is LibYAML-backed where the C extension exists and
    applies the same duplicate-key rule; a file it refuses must surface as a
    reported unparseable receipt, not as an exception out of `validate`.
    """
    from learning_os.derive.validation.core import Validator

    directory = mini_repo / "operations/transactions"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "transaction-20260101-000000-001.yaml").write_text(
        "id: transaction-20260101-000000-001\nid: transaction-duplicated\n",
        encoding="utf-8",
    )
    repo = load_repo(mini_repo)
    validator = Validator(repo, online=False)
    validator.check_transaction_receipts()
    reported = [i for i in validator.issues if i.code == "TRANSACTION-RECEIPT"]
    assert any("cannot parse receipt" in i.message for i in reported), reported


@pytest.mark.parametrize("size", [0, 1, 262143, 262144, 262145, 1048593])
def test_material_checksum_matches_binary_bytes_at_buffer_boundaries(tmp_path, size):
    from learning_os.store.materials.resolution import sha256_file

    data = (bytes(range(256)) * (size // 256 + 1))[:size]
    path = tmp_path / "material.bin"
    path.write_bytes(data)
    expected = "sha256:" + hashlib.sha256(data).hexdigest()
    assert sha256_file(path) == sha256_file(path, {}) == expected


def test_material_checksum_uses_bounded_python_allocation(tmp_path):
    from learning_os.store.materials.resolution import sha256_file

    path = tmp_path / "large.bin"
    block = bytes(range(256)) * 4096
    expected = hashlib.sha256()
    with path.open("wb") as stream:
        for _ in range(8):
            stream.write(block)
            expected.update(block)
    tracemalloc.start()
    try:
        actual = sha256_file(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert actual == "sha256:" + expected.hexdigest()
    assert peak < 1024 * 1024, f"checksum allocated {peak} bytes for an 8 MiB file"


def test_material_checksum_reuses_only_its_build_cache(tmp_path, monkeypatch):
    from learning_os.store.materials.resolution import sha256_file

    path = tmp_path / "material.bin"
    path.write_bytes(b"original")
    (tmp_path / "sub").mkdir()
    alias = tmp_path / "sub/../material.bin"
    original_open = Path.open
    opened = []

    def tracked_open(target, *args, **kwargs):
        opened.append(target)
        return original_open(target, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracked_open)
    cache = {}
    original = sha256_file(path, cache)
    assert sha256_file(alias, cache) == original
    assert len(opened) == 1
    path.write_bytes(b"changed")
    opened.clear()
    changed = "sha256:" + hashlib.sha256(b"changed").hexdigest()
    assert sha256_file(alias, {}) == sha256_file(path) == changed
    assert original != changed
    assert len(opened) == 2


def test_material_checksum_does_not_cache_failed_reads(tmp_path, monkeypatch):
    from learning_os.store.materials.resolution import sha256_file

    path = tmp_path / "material.bin"
    path.write_bytes(b"readable after retry")
    cache = {}

    def unreadable(*args, **kwargs):
        raise OSError("synthetic read failure")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", unreadable)
        with pytest.raises(OSError, match="synthetic read failure"):
            sha256_file(path, cache)
    assert cache == {}
    assert sha256_file(path, cache) == "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def test_brief_audit_reuses_repository_but_reobserves_materials(mini_repo, monkeypatch):
    from repo_builders import _compact_setup

    from learning_os.app.handlers.materials import _unit_audit
    from learning_os.derive import material_synthesis

    _compact_setup(mini_repo)
    repo = load_repo(mini_repo)
    unit = repo.units["unit-demo-l01"]
    expected = _unit_audit(mini_repo, repo, unit)
    assert expected["synthesis"]["fresh"] is True

    def unnecessary_reload(*args, **kwargs):
        raise AssertionError("the brief already has this repository snapshot")

    monkeypatch.setattr(material_synthesis, "load_repo", unnecessary_reload)
    assert _unit_audit(mini_repo, repo, unit) == expected
    material = repo.materials_root / "source-demo-book/lecture-01.pdf"
    material.write_bytes(material.read_bytes() + b"\nchanged material bytes\n")
    stale = _unit_audit(mini_repo, repo, unit)
    assert stale["synthesis"]["fresh"] is False
    assert stale["synthesis"]["detail"]
    material.unlink()
    assert _unit_audit(mini_repo, repo, unit)["synthesis"]["fresh"] is False
