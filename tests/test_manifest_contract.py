"""The published manifest shape is a versioned interface the producer owns.

Core publishes one manifest that every interface reads. Before 2026-08-08 only
the *consumer* declared which version it expected (the Obsidian UI's
``contracts/manifest-v2.lock.json``), so Core could reshape the projection, pass
its own CI, and push — and the incompatibility surfaced in the other repository.
It did: Core began publishing a top-level ``topics`` collection (ADR-009) while
still announcing ``contract_version: 2``, and UI CI went red.

These tests are the gate that makes that impossible to repeat. They fail in
Core's own run, which is the only place the mistake is still cheap.
"""

from __future__ import annotations

import hashlib
import json
import shutil

import pytest
import yaml

from learning_os.derive.projection import generate_all
from learning_os.derive.projection.manifest import build_manifest
from learning_os.store.contracts.bundle import build_bundle, digest_of
from learning_os.store.contracts.manifest_contract import (
    ManifestContractError,
    bump,
    check,
    contract_path,
    declared_closure_sha256,
    declared_version,
    enforce,
    shape_of,
)
from learning_os.store.loader import load_repo


def _manifest(root, enforce_contract: bool = True) -> dict:
    return build_manifest(load_repo(root), "T1", enforce_contract=enforce_contract)


def test_built_manifest_matches_the_declared_contract(mini_repo):
    ok, message = check(_manifest(mini_repo), mini_repo)
    assert ok, message


def test_generated_manifest_announces_the_declared_version(mini_repo):
    manifest = json.loads(generate_all(load_repo(mini_repo), "T1")["manifest.json"])
    assert manifest["_generated"]["contract_version"] == declared_version(mini_repo)


def test_schema_title_names_the_declared_version(mini_repo):
    """The versioned schema file must say which version it is.

    The title read "manifest v9" from v9 through v13 because nothing checked
    it — every bump copied the file and updated $id and const, never the
    title. Read from the declaration, so this cannot pin a stale literal.
    """
    contract = yaml.safe_load(contract_path(mini_repo).read_text(encoding="utf-8"))
    schema = json.loads((mini_repo / contract["schema_path"]).read_text(encoding="utf-8"))
    version = contract["contract_version"]
    assert schema["title"] == f"LearningOS atomic manifest v{version}"
    assert schema["$id"].endswith(f"/manifest-v{version}.schema.json")


def test_topics_is_part_of_the_contract(mini_repo):
    """ADR-009's collection is published *and* declared — the v3 bump itself."""
    contract = yaml.safe_load(contract_path(mini_repo).read_text(encoding="utf-8"))
    assert "topics" in contract["top_level_keys"]
    assert "topics" in _manifest(mini_repo)


def test_domains_catalog_is_part_of_the_contract(mini_repo):
    """D5: the ordered domain catalog is a declared top-level key, published
    with unique ids and a one-based order."""
    contract = yaml.safe_load(contract_path(mini_repo).read_text(encoding="utf-8"))
    assert "domains" in contract["top_level_keys"]
    catalog = _manifest(mini_repo)["domains"]
    assert catalog, "the catalog must always publish, even with no notes"
    ids = [row["id"] for row in catalog]
    assert len(ids) == len(set(ids))
    assert [row["order"] for row in catalog] == list(range(1, len(catalog) + 1))


def test_adding_a_top_level_key_without_bumping_fails(mini_repo):
    """The exact 2026-08-08 defect, reproduced: new key, unchanged version."""
    manifest = _manifest(mini_repo)
    manifest["experimental_widgets"] = []
    ok, message = check(manifest, mini_repo)
    assert not ok
    assert "experimental_widgets" in message
    assert "manifest_contract.py --bump" in message


def test_removing_a_published_key_fails(mini_repo):
    manifest = _manifest(mini_repo)
    del manifest["topics"]
    ok, message = check(manifest, mini_repo)
    assert not ok
    assert "topics" in message


def test_new_index_table_fails(mini_repo):
    """Indexes are interface too — a consumer enumerates them exactly."""
    manifest = _manifest(mini_repo)
    manifest["indexes"]["unit_to_workspaces"] = {}
    ok, message = check(manifest, mini_repo)
    assert not ok
    assert "index_keys" in message


def test_announced_version_must_match_declared_version(mini_repo):
    manifest = _manifest(mini_repo)
    manifest["_generated"]["contract_version"] = 99
    ok, message = check(manifest, mini_repo)
    assert not ok
    assert "declares" in message


def test_schema_path_must_stay_inside_the_repository(mini_repo):
    """A contract cannot redirect producer validation to arbitrary bytes."""
    manifest = _manifest(mini_repo)
    contract = yaml.safe_load(contract_path(mini_repo).read_text(encoding="utf-8"))
    contract["schema_path"] = "../escape.schema.json"
    contract_path(mini_repo).write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")

    ok, message = check(manifest, mini_repo)

    assert not ok
    assert "schema_path must be repository-relative" in message


def test_schema_rejects_an_edge_without_evidence(mini_repo):
    manifest = _manifest(mini_repo)
    manifest["module_concept_edges"] = [{
        "module_id": "module-demo",
        "concept_id": "concept-expected-value",
        "evidence": [],
    }]

    ok, message = check(manifest, mini_repo)

    assert not ok
    assert "module_concept_edges" in message
    assert "non-empty" in message


def test_schema_rejects_an_undeclared_edge_field(mini_repo):
    manifest = _manifest(mini_repo)
    manifest["module_concept_edges"] = [{
        "module_id": "module-demo",
        "concept_id": "concept-expected-value",
        "evidence": [{
            "kind": "stage-concept",
            "unit_id": "unit-demo-probability",
            "study_map_id": "study-map-demo-probability",
            "stage_id": "stage-demo-start",
        }],
        "confidence": 1,
    }]

    ok, message = check(manifest, mini_repo)

    assert not ok
    assert "module_concept_edges" in message
    assert "confidence" in message


def test_retired_key_cannot_return(mini_repo):
    """`exam_spine` was a second shape for `academic_deadlines` (ADR-006)."""
    manifest = _manifest(mini_repo)
    manifest["exam_spine"] = []
    ok, message = check(manifest, mini_repo)
    assert not ok
    assert "exam_spine" in message


def test_build_manifest_refuses_to_publish_a_drifted_shape(mini_repo):
    """Enforcement is in the builder, so every path that publishes is covered."""
    contract = yaml.safe_load(contract_path(mini_repo).read_text(encoding="utf-8"))
    contract["top_level_keys"] = [k for k in contract["top_level_keys"] if k != "topics"]
    contract_path(mini_repo).write_text(yaml.safe_dump(contract), encoding="utf-8")
    with pytest.raises(ManifestContractError) as excinfo:
        _manifest(mini_repo)
    assert "topics" in str(excinfo.value)


def test_bump_escape_hatch_lets_the_shape_be_inspected(mini_repo):
    """`--bump` must be able to build the very shape enforcement would reject."""
    contract = yaml.safe_load(contract_path(mini_repo).read_text(encoding="utf-8"))
    contract["top_level_keys"] = [k for k in contract["top_level_keys"] if k != "topics"]
    contract_path(mini_repo).write_text(yaml.safe_dump(contract), encoding="utf-8")
    shape = shape_of(_manifest(mini_repo, enforce_contract=False))
    assert "topics" in shape["top_level_keys"]


def test_bump_selects_and_hashes_the_new_versions_schema(mini_repo):
    """Regression: a bump must never retain the previous schema pointer.

    The successor schema is staged in the synthetic repo (a copy of the
    current one), because superseded versioned schemas are not retained on
    disk — the test proves the bump selects the new pointer, not that old
    files exist.
    """
    path = contract_path(mini_repo)
    contract = yaml.safe_load(path.read_text(encoding="utf-8"))
    current = int(contract["contract_version"])
    successor = current + 1
    successor_rel = f"system/contracts/manifest-v{successor}.schema.json"
    shutil.copyfile(
        mini_repo / contract["schema_path"],
        mini_repo / successor_rel,
    )
    manifest = _manifest(mini_repo, enforce_contract=False)

    updated = bump(manifest, mini_repo, f"test v{successor} bump")
    successor_schema = mini_repo / successor_rel

    assert updated["contract_version"] == successor
    assert updated["schema_path"] == successor_rel
    assert updated["schema_sha256"] == (
        f"sha256:{hashlib.sha256(successor_schema.read_bytes()).hexdigest()}"
    )
    assert updated["closure_sha256"] == digest_of(
        build_bundle(successor_schema, mini_repo / "system" / "schema")
    )


def test_bump_refuses_to_activate_a_version_without_its_schema(mini_repo):
    """The successor's schema is authored first; a bump never inherits one.

    The version is read from the contract rather than written in, because the
    literal is only ever correct until the next real bump — this test named v9
    and went red the day the projection actually reached v9.
    """
    contract = yaml.safe_load(contract_path(mini_repo).read_text(encoding="utf-8"))
    missing = contract["contract_version"] + 1
    schema = mini_repo / f"system/contracts/manifest-v{missing}.schema.json"
    assert not schema.exists(), "the successor's schema must be absent for this test"
    manifest = _manifest(mini_repo, enforce_contract=False)

    with pytest.raises(ManifestContractError) as excinfo:
        bump(manifest, mini_repo, f"missing v{missing} schema")

    assert f"manifest-v{missing}.schema.json does not exist" in str(excinfo.value)


def test_missing_contract_is_a_clear_failure_not_a_silent_pass(mini_repo):
    contract_path(mini_repo).unlink()
    with pytest.raises(ManifestContractError) as excinfo:
        enforce({}, mini_repo)
    assert "no declared version" in str(excinfo.value)


def test_a_contract_mismatch_reaches_the_cli_as_one_line(mini_repo):
    """Found by synthetic use: `unit-list` answered with a 120KB stack trace.

    Adding an undeclared key to a study map is an ordinary authoring slip, and
    the contract check catches it with a message that names the mismatch, says
    why an added key is still an interface change, and gives the two commands
    that resolve it. `ManifestContractError` was missing from the CLI's handled
    tuple, so `unit-list` and `health-report` raised it uncaught and buried
    that message under the traceback, while `inspect` and `search` — which
    reach the same check by another path — answered in one line.
    """
    from repo_builders import add_curriculum, run_los, write_yaml

    add_curriculum(mini_repo)
    path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    data = yaml.safe_load(path.read_text())
    data["stages"][0]["resources"][0]["note"] = "a key the published shape does not declare"
    write_yaml(path, data)

    for command in ("unit-list", "health-report"):
        proc = run_los(mini_repo, command)
        assert proc.returncode == 2, f"{command}: {proc.stdout}{proc.stderr}"
        assert "Traceback" not in proc.stderr, f"{command} raised instead of reporting"
        assert proc.stderr.startswith("los: INVALID_REQUEST: the published manifest no longer matches")


def test_supersedes_and_mention_edges_stay_projectable(mini_repo):
    """A schema-valid supersedes edge publishes as plain id strings (JF-09)."""
    demo = mini_repo / "knowledge/notes/mathematics/note-demo.md"
    old = mini_repo / "knowledge/notes/mathematics/note-old.md"
    old.write_text(
        demo.read_text(encoding="utf-8")
        .replace("id: note-demo", "id: note-old")
        .replace("title: Demo note", "title: Old note"),
        encoding="utf-8",
    )
    text = demo.read_text(encoding="utf-8")
    marker = "sources: [source-demo-book]\n---"
    assert marker in text
    text = text.replace(marker, "sources: [source-demo-book]\nsupersedes: [note-old]\n---")
    demo.write_text(text + "\nSee note://note-old for the earlier version.\n",
                    encoding="utf-8")
    from learning_os.derive.projection.concepts import build_backlinks
    from learning_os.store.loader import load_repo

    repo = load_repo(mini_repo)
    manifest = build_manifest(repo, "T1", build_backlinks(repo, "T1"))
    ok, message = check(manifest, mini_repo)
    assert ok, message
    assert manifest["backlinks"]["note_incoming"]["note-old"] == ["note-demo"]


def test_unit_without_scope_sources_stays_projectable(mini_repo):
    """A unit carrying only schema-required fields still publishes (JF-10)."""
    from repo_builders import add_curriculum, write_yaml

    add_curriculum(mini_repo)
    path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    write_yaml(path, {
        "id": "unit-demo-l01", "type": "unit", "module_id": "module-demo",
        "kind": "lecture", "title": "Expected value", "order": 1,
        "scope": "The lecture as taught.", "status": "active",
        "artifacts": {"ultimate_reference": "note-demo"},
        "workspace_ids": ["workspace-demo"],
    })
    manifest = _manifest(mini_repo)
    ok, message = check(manifest, mini_repo)
    assert ok, message
    [unit] = [r for r in manifest["units"] if r["id"] == "unit-demo-l01"]
    assert unit["scope_sources"] == []


@pytest.mark.full_repo
def test_live_manifest_contract_declares_schema_closure_digest(repo_root):
    from learning_os.store.contracts.manifest_contract import load_contract

    schema = repo_root / load_contract(repo_root)["schema_path"]
    expected = digest_of(build_bundle(schema, repo_root / "system" / "schema"))
    assert declared_closure_sha256(repo_root) == expected


def test_mismatched_generated_closure_digest_fails_manifest_contract(mini_repo):
    manifest = _manifest(mini_repo)
    manifest["_generated"]["closure_sha256"] = "sha256:" + "0" * 64
    ok, message = check(manifest, mini_repo)
    assert not ok
    assert "_generated.closure_sha256" in message


def test_changing_referenced_record_schema_fails_manifest_contract(mini_repo):
    note_schema_path = mini_repo / "system" / "schema" / "note.schema.json"
    note_schema = json.loads(note_schema_path.read_text(encoding="utf-8"))
    note_schema["properties"]["extra_closure_probe"] = {"type": "string"}
    note_schema_path.write_text(json.dumps(note_schema, indent=2), encoding="utf-8")

    ok, message = check(_manifest(mini_repo, enforce_contract=False), mini_repo)
    assert not ok
    assert "schema closure" in message
    assert "manifest_contract.py --bump" in message


@pytest.mark.parametrize("raw_version", [True, False])
def test_bool_contract_version_is_refused(mini_repo, raw_version: bool):
    """K-3: YAML booleans must never pass manifest contract_version checks."""
    path = contract_path(mini_repo)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["contract_version"] = raw_version
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    with pytest.raises(ManifestContractError, match="contract_version"):
        declared_version(mini_repo)
