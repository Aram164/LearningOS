"""Governed source intake: shelve metadata-only sources, correct intake fields.

`source.intake.record` is the one standalone registry writer outside plan and
migration transactions. Check runs report the field-level diff; applies bind
to the diff hash, the snapshot and each record's revision.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from gateway_helpers import approved_v2_call, approved_v2_cli
from repo_builders import run_los, write_yaml

from learning_os.domain.failures import WriteRefused


def _discovery(**changes):
    value = {
        "observed": "2026-09-23",
        "basis": [{"kind": "list-entry", "ref": "legacy/EXAMPLE-LIST.md#L10"}],
        "possible_use": "Possibly a lecture spine for intro supervised learning.",
    }
    value.update(changes)
    return value


def _package(tmp_path: Path, records: list) -> Path:
    path = tmp_path / "intake.yaml"
    write_yaml(path, {"records": records})
    return path


def _create(sid="source-new-course", **changes):
    value = {
        "action": "create",
        "id": sid,
        "partition": "sources.yaml",
        "title": "New Course",
        "type": "course",
        "discovery": _discovery(),
    }
    value.update(changes)
    return value


def _check(root: Path, package: Path):
    proc = run_los(root, "source-intake", "--file", str(package), "--check")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    return json.loads(proc.stdout)


def _refuses(root: Path, package: Path, fragment: str):
    # source.intake.record runs through the registered pipeline, which renders
    # a CLI refusal as the D16 stderr line (route.patch precedent, commit
    # 8e39e723): the message fragment survives, the stdout JSON shape does not.
    proc = run_los(root, "source-intake", "--file", str(package), "--check")
    assert proc.returncode == 2, proc.stdout
    assert proc.stdout == "", proc.stdout
    assert proc.stderr.startswith("los: INVALID_REQUEST: "), proc.stderr
    assert fragment in proc.stderr, proc.stderr


def _thematic_groups(root: Path):
    write_yaml(root / "curriculum" / "thematic-groups.yaml", {
        "thematic_groups": [
            {"id": "thematic-group-machine-learning", "title": "ML",
             "description": "ml", "order": 30},
            {"id": "thematic-group-mathematics", "title": "Math",
             "description": "math", "order": 10},
        ]
    })


# --------------------------------------------------------------------- check
def test_check_create_reports_diff_and_writes_nothing(mini_repo, tmp_path):
    target = mini_repo / "sources" / "sources.yaml"
    before = target.read_bytes()
    body = _check(mini_repo, _package(tmp_path, [_create()]))
    assert body["check"] is True
    assert body["diff_sha256"].startswith("sha256:")
    assert body["artifact_ids"] == ["source-new-course"]
    assert body["expected_revisions"] == {"source-new-course": 0}
    (row,) = body["diff"]
    assert (row["id"], row["action"]) == ("source-new-course", "create")
    assert set(row["fields"]) == {"title", "type", "discovery"}
    assert target.read_bytes() == before


def test_create_needs_discovery(mini_repo, tmp_path):
    record = _create()
    del record["discovery"]
    _refuses(mini_repo, _package(tmp_path, [record]), "needs 'discovery'")


def test_create_rejects_an_existing_id(mini_repo, tmp_path):
    _refuses(mini_repo, _package(tmp_path, [_create("source-demo-book")]),
             "already registered")


def test_create_rejects_a_candidate_id(mini_repo, tmp_path):
    _refuses(mini_repo, _package(tmp_path, [_create("candidate-source-demo")]),
             "never registered as active")


def test_correct_rejects_an_unknown_id(mini_repo, tmp_path):
    _refuses(mini_repo, _package(tmp_path, [
        {"action": "correct", "id": "source-ghost", "title": "Ghost"}]),
        "unknown id")


def test_correct_refuses_create_only_and_foreign_fields(mini_repo, tmp_path):
    _refuses(mini_repo, _package(tmp_path, [
        {"action": "correct", "id": "source-demo-book", "type": "video"}]),
        "'type' is create-only")
    _refuses(mini_repo, _package(tmp_path, [
        {"action": "correct", "id": "source-demo-book",
         "evaluations": [{"roles": ["review"]}]}]),
        "outside the intake allowlist")


def test_batch_bound_and_double_naming(mini_repo, tmp_path):
    many = [_create(f"source-batch-{n:02d}") for n in range(21)]
    _refuses(mini_repo, _package(tmp_path, many), "exceeds the 20-record bound")
    _refuses(mini_repo, _package(tmp_path, [_create(), _create()]),
             "named twice in one batch")


def test_duplicate_address_names_its_holder(mini_repo, tmp_path):
    path = mini_repo / "sources" / "sources.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["sources"][0]["url"] = "https://example.org/held/"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    _refuses(mini_repo, _package(tmp_path, [_create(url="https://example.org/held/")]),
             "already held by 'source-demo-book'")


def test_unregistered_thematic_group_is_refused(mini_repo, tmp_path):
    _refuses(mini_repo, _package(tmp_path, [_create(
        partition="machine-learning.yaml",
        thematic_group_ids=["thematic-group-machine-learning"])]),
        "not registered")


def test_partition_must_match_the_groups(mini_repo, tmp_path):
    _thematic_groups(mini_repo)
    _refuses(mini_repo, _package(tmp_path, [_create(
        partition="mathematics.yaml",
        thematic_group_ids=["thematic-group-machine-learning"])]),
        "does not match its groups")
    _refuses(mini_repo, _package(tmp_path, [_create(
        partition="stage2b-unsorted-intake.yaml")]),
        "must be 'sources.yaml' or a subject partition")


def test_thematic_correction_needs_a_new_basis_item(mini_repo, tmp_path):
    _thematic_groups(mini_repo)
    path = mini_repo / "sources" / "sources.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["sources"][0]["discovery"] = _discovery()
    data["sources"][0]["thematic_group_ids"] = ["thematic-group-mathematics"]
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    _refuses(mini_repo, _package(tmp_path, [{
        "action": "correct", "id": "source-demo-book",
        "thematic_group_ids": ["thematic-group-machine-learning"]}]),
        "needs a new discovery basis item")
    body = _check(mini_repo, _package(tmp_path, [{
        "action": "correct", "id": "source-demo-book",
        "thematic_group_ids": ["thematic-group-machine-learning"],
        "discovery": _discovery(basis=[
            {"kind": "list-entry", "ref": "legacy/EXAMPLE-LIST.md#L10"},
            {"kind": "landing-page", "ref": "https://example.org/demo/"},
        ])}]))
    assert body["diff"][0]["fields"]["thematic_group_ids"]["after"] == [
        "thematic-group-machine-learning"]


def test_removal_refused_while_cited(mini_repo, tmp_path):
    path = mini_repo / "sources" / "sources.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["sources"][0]["url"] = "https://example.org/cited/"
    data["sources"][0]["identifiers"] = {"mirror": "https://example.org/cited/"}
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.write_text(note.read_text(encoding="utf-8") + "\nSee https://example.org/cited/.\n",
                    encoding="utf-8")
    _refuses(mini_repo, _package(tmp_path, [{
        "action": "correct", "id": "source-demo-book", "remove_url": True}]),
        "still cited by knowledge/notes/mathematics/note-demo.md")


def test_removal_keeps_a_locator_and_leaves_citations(mini_repo, tmp_path):
    path = mini_repo / "sources" / "sources.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["sources"][0]["url"] = "https://example.org/landing/"
    data["sources"][0]["identifiers"] = {"mirror": "https://example.org/mirror/"}
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    body = _check(mini_repo, _package(tmp_path, [{
        "action": "correct", "id": "source-demo-book",
        "remove_identifiers": ["mirror"]}]))
    assert body["diff"][0]["fields"]["identifiers"]["after"] is None
    _refuses(mini_repo, _package(tmp_path, [{
        "action": "correct", "id": "source-demo-book", "remove_url": True,
        "remove_identifiers": ["mirror"]}]),
        "no reachable locator")


def test_correct_with_no_changes_is_refused(mini_repo, tmp_path):
    _refuses(mini_repo, _package(tmp_path, [{
        "action": "correct", "id": "source-demo-book", "title": "Demo Book"}]),
        "no intake field changes")


# --------------------------------------------------------------------- apply
def test_apply_creates_and_corrects_atomically(mini_repo, tmp_path):
    _thematic_groups(mini_repo)
    package = _package(tmp_path, [
        _create(partition="machine-learning.yaml",
                thematic_group_ids=["thematic-group-machine-learning"],
                url="https://example.org/new/"),
        {"action": "correct", "id": "source-demo-book", "title": "Demo Book Retitled"},
    ])
    checked = _check(mini_repo, package)
    payload = json.loads(json.dumps({
        "record": {"records": [
            _create(partition="machine-learning.yaml",
                    thematic_group_ids=["thematic-group-machine-learning"],
                    url="https://example.org/new/"),
            {"action": "correct", "id": "source-demo-book",
             "title": "Demo Book Retitled"},
        ]},
        "expected_diff_sha256": checked["diff_sha256"],
    }))
    proc = approved_v2_call(
        mini_repo, capability="source.intake.record", payload=payload,
        artifact_ids=["source-demo-book", "source-new-course"],
        idempotency_key="intake-apply",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    body = json.loads(proc.stdout)
    assert body["ok"] is True
    assert body["receipt_path"].endswith(".yaml")
    created = yaml.safe_load(
        (mini_repo / "sources" / "registry" / "machine-learning.yaml")
        .read_text(encoding="utf-8"))
    assert created["sources"][0]["discovery"]["observed"] == "2026-09-23"
    stored = yaml.safe_load(
        (mini_repo / "sources" / "sources.yaml").read_text(encoding="utf-8"))
    assert stored["sources"][0]["title"] == "Demo Book Retitled"
    revisions = yaml.safe_load(
        (mini_repo / "operations" / "transactions" / "revisions.yaml")
        .read_text(encoding="utf-8"))
    assert revisions["revisions"]["source-new-course"] == 1
    assert revisions["revisions"]["source-demo-book"] == 1


def test_apply_needs_its_check_diff(mini_repo, tmp_path):
    package = _package(tmp_path, [_create()])
    checked = _check(mini_repo, package)
    record = {"records": [_create()]}
    missing = approved_v2_call(
        mini_repo, capability="source.intake.record",
        payload={"record": record}, artifact_ids=["source-new-course"],
        idempotency_key="intake-no-diff")
    inner = json.loads(json.loads(missing.stdout)["error"]["message"])
    assert inner["ok"] is False
    assert "expected-diff-sha256" in inner["error"]
    last = checked["diff_sha256"][-1]
    wrong = checked["diff_sha256"][:-1] + ("0" if last != "0" else "1")
    stale = approved_v2_call(
        mini_repo, capability="source.intake.record",
        payload={"record": record, "expected_diff_sha256": wrong},
        artifact_ids=["source-new-course"], idempotency_key="intake-wrong-diff")
    outer = json.loads(stale.stdout)["error"]["message"]
    assert "changed since check" in json.loads(outer)["error"]


def test_apply_refuses_a_stale_snapshot(mini_repo, tmp_path):
    package = _package(tmp_path, [_create()])
    checked = _check(mini_repo, package)
    proc = approved_v2_call(
        mini_repo, capability="source.intake.record",
        payload={"record": {"records": [_create()]},
                 "expected_diff_sha256": checked["diff_sha256"]},
        artifact_ids=["source-new-course"], idempotency_key="intake-stale",
        expected_snapshot="sha256:" + "0" * 64)
    assert proc.returncode == 3, proc.stdout


def test_gateway_requires_an_inline_record(mini_repo, tmp_path):
    package = _package(tmp_path, [_create()])
    proc = approved_v2_call(
        mini_repo, capability="source.intake.record",
        payload={"file": str(package)}, artifact_ids=["source-new-course"],
        idempotency_key="intake-file")
    assert proc.returncode != 0
    assert "inline record" in proc.stdout + proc.stderr


def test_cli_apply_shape_runs_through_the_gateway(mini_repo, tmp_path):
    package = _package(tmp_path, [_create()])
    checked = _check(mini_repo, package)
    lone = approved_v2_cli(
        mini_repo, "source-intake", "--record", json.dumps({"records": [_create()]}),
        "--expected-diff-sha256", checked["diff_sha256"],
        artifact_ids=["source-new-course"], idempotency_key="intake-cli")
    assert lone.returncode == 0, lone.stderr + lone.stdout
    assert json.loads(lone.stdout)["ok"] is True


def test_numeric_suffix_without_base_is_refused(mini_repo, tmp_path):
    target = mini_repo / "sources" / "sources.yaml"
    before = target.read_bytes()
    _refuses(mini_repo, _package(tmp_path, [_create("source-new-course-2")]),
             "collision-only")
    assert target.read_bytes() == before


def test_numeric_suffix_with_base_in_same_batch_is_accepted(mini_repo, tmp_path):
    body = _check(mini_repo, _package(tmp_path, [
        _create("source-new-course"),
        _create("source-new-course-2"),
    ]))
    assert [row["id"] for row in body["diff"]] == [
        "source-new-course", "source-new-course-2"]


def test_registered_group_without_partition_mapping_is_refused(mini_repo, tmp_path):
    write_yaml(mini_repo / "curriculum" / "thematic-groups.yaml", {
        "thematic_groups": [
            {"id": "thematic-group-machine-learning", "title": "ML",
             "description": "ml", "order": 30},
            {"id": "thematic-group-unmapped", "title": "Unmapped",
             "description": "no authoritative partition", "order": 31},
        ]
    })
    _refuses(mini_repo, _package(tmp_path, [_create(
        partition="sources.yaml",
        thematic_group_ids=["thematic-group-unmapped"])]),
        "has no partition mapping")


def test_revise_material_symlinked_mount_matches_physical_mount(tmp_path):
    # E-1 witness: a symlinked materials tree must resolve exactly like a
    # physical one (same manifest key and digest), .flat aliases must work
    # through the link, and escapes or missing mounts must refuse.
    from types import SimpleNamespace

    from learning_os.app.handlers.sources import _resolve_revise_material

    real = tmp_path / "real-materials"
    (real / "source-demo" / "demo").mkdir(parents=True)
    (real / "source-demo" / "demo" / "book.pdf").write_bytes(b"%PDF-fake-bytes")
    los = tmp_path / "LearningOS"
    physical = los / "materials"
    (physical / "source-demo" / "demo").mkdir(parents=True)
    (physical / "source-demo" / "demo" / "book.pdf").write_bytes(b"%PDF-fake-bytes")
    uri = "material://source-demo/demo/book.pdf"

    def repo_for(mount):
        return SimpleNamespace(learningos_root=los, materials_root=mount)

    key, digest, size = _resolve_revise_material(
        los, repo_for(physical), uri, "source-demo")
    linked = tmp_path / "linked-materials"
    linked.symlink_to(real, target_is_directory=True)
    try:
        physical.rename(tmp_path / "stashed-materials")
        linked.rename(physical)
        twin = _resolve_revise_material(los, repo_for(physical), uri, "source-demo")
    finally:
        physical.rename(linked)
        (tmp_path / "stashed-materials").rename(physical)
    assert twin == (key, digest, size)

    los2 = tmp_path / "LearningOS2"
    real2 = tmp_path / "real-materials-2"
    (real2 / "topic-tree" / "demo-files").mkdir(parents=True)
    (real2 / "topic-tree" / "demo-files" / "book.pdf").write_bytes(b"%PDF-fake-bytes")
    mats2 = los2 / "materials"
    mats2.parent.mkdir(parents=True, exist_ok=True)
    mats2.symlink_to(real2, target_is_directory=True)
    flat = real2 / ".flat"
    flat.mkdir()
    (flat / "source-flat").symlink_to(Path("..") / "topic-tree" / "demo-files")
    repo2 = SimpleNamespace(learningos_root=los2, materials_root=mats2 / ".flat")
    flat_key, _, _ = _resolve_revise_material(
        los2, repo2, "material://source-flat/book.pdf", "source-flat")
    assert flat_key == "topic-tree/demo-files/book.pdf"

    (flat / "source-evil").symlink_to(Path("/etc"))
    with pytest.raises(WriteRefused, match="does not resolve"):
        _resolve_revise_material(
            los2, repo2, "material://source-evil/passwd", "source-evil")

    los3 = tmp_path / "LearningOS3"
    los3.mkdir()
    with pytest.raises(WriteRefused, match="not mounted"):
        _resolve_revise_material(
            los3, SimpleNamespace(
                learningos_root=los3, materials_root=los3 / "materials"),
            uri, "source-demo")


def test_overnight_batch_source_index_is_built_once(mini_repo, monkeypatch):
    from learning_os.app.handlers import sources
    from learning_os.store.loader import load_repo
    original = sources._registry_link_index
    calls = []
    def counted(repo):
        calls.append(repo)
        return original(repo)
    monkeypatch.setattr(sources, "_registry_link_index", counted)
    sources._plan_source_intake(mini_repo, load_repo(mini_repo), [_create("source-new-a"), _create("source-new-b")])
    assert len(calls) == 1
