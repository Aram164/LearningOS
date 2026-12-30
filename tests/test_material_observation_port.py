"""Material observation port (S16; group `materials`).

On a material fixture: (a) both ported functions return identical results
with ``obs=None`` and with an explicit live port; (b) with an in-memory
dict-backed fake they perform no filesystem reads under the fixture root
or the materials root; (c) a fake revision change reports the stale-note
message. A cheating fake proves the read detector is not vacuous, and two
delegation controls prove the source-map existence check and the route
checksum both travel through the port. Complete comparisons use exact
type-and-value equality, so ``False`` differs from ``0``; further
regressions prove reads mode resets (including renderer capture) and
that a failed install activates no log or reads mode.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path

import arch_audit_hook
import pytest
import yaml
from repo_builders import material_fixture, write_yaml

from learning_os.app.render import call_renderer
from learning_os.derive.material_synthesis import (
    MaterialSynthesisError,
    _analysis_ref_problem,
    current_unit_material_basis,
)
from learning_os.store.loader import load_repo
from learning_os.store.material_analysis import observe_local_material
from learning_os.store.material_observations import (
    LiveMaterialObservations,
    MaterialObservations,
)
from learning_os.store.revisions import artifact_revision

UNIT_ID = "unit-demo-l01"
NOTE_ID = "note-ref-density"
ANCHOR = {"topic": "Density", "purpose": "intuition",
          "locator": "lecture-01.pdf p.1"}
RANGE = {"start": 1, "end": 1}
MATERIAL = "source-demo-book/lecture-01.pdf"


def _plant_note(root: Path) -> Path:
    """A note carrying a resolved material-analysis binding (cf. the
    analysis-refs suite's planter: same binding shape, local copy so this
    module does not import another test module's privates)."""
    digest = hashlib.sha256(
        (root.parent / "materials" / MATERIAL).read_bytes()).hexdigest()
    body = "Density prose.\n"
    meta = {"id": NOTE_ID, "type": "note", "role": "reference",
            "title": "Density analysis", "created": "2026-09-21",
            "state": "rough", "authorship": "operator-drafted",
            "semantic_review": "user-reviewed",
            "material_analysis": {
                "resolution": "resolved",
                "material": MATERIAL,
                "source_id": "source-demo-book",
                "recorded_source_digest": digest,
                "live_source_digest": digest,
                "inspected_range": dict(RANGE),
                "anchors": [dict(ANCHOR)],
                "frozen_input_sha256": hashlib.sha256(body.encode()).hexdigest(),
                "frozen_input_bytes": len(body.encode()),
            }}
    path = root / "knowledge/notes/mathematics" / f"{NOTE_ID}.md"
    front = "---\n" + yaml.safe_dump(meta, sort_keys=False).rstrip() + "\n---\n\n"
    path.write_bytes(front.encode("utf-8") + body.encode("utf-8"))
    return path


class _DictObservations(MaterialObservations):
    """In-memory fake: every method answers from precomputed live values.

    Lookups are strict: an unexpected artifact, path, or material raises
    ``KeyError`` instead of silently standing in for a real read.
    """

    def __init__(self, values: dict):
        self._values = values

    def revision(self, artifact_id: str) -> int:
        return self._values["revisions"][artifact_id]

    def is_file(self, path: Path) -> bool:
        return self._values["files"][path]

    def read_bytes(self, path: Path) -> bytes:
        return self._values["contents"][path]

    def observe_material(self, material: str, recorded_digest: str) -> dict:
        return dict(self._values["observations"][(material, recorded_digest)])

    def route_checksum(self, repo, route: dict, cache: dict | None = None) -> str:
        return self._values["checksums"][route["id"]]


class _CheatingObservations(_DictObservations):
    """A fake whose ``read_bytes`` really reads a materials file.

    It returns the correct precomputed bytes, so the measured function is
    unaffected: only the audit window sees the extra read.
    """

    def __init__(self, values: dict, decoy: Path):
        super().__init__(values)
        self._decoy = decoy

    def read_bytes(self, path: Path) -> bytes:
        self._decoy.read_bytes()
        return super().read_bytes(path)


@pytest.fixture
def port_world(mini_repo: Path) -> dict:
    """Material fixture plus every live value the fake stands in for."""
    root = mini_repo
    _, route_id, _ = material_fixture(root)
    # Stamp the deterministic id the v13 migration stamps into live routes
    # (tools/migrations/route_identity_v13.py), so the basis sees stable
    # route IDs; then plant the analysis note and reload once.
    smap_path = root / "curriculum/modules/module-demo/source-map.yaml"
    smap = yaml.safe_load(smap_path.read_text(encoding="utf-8"))
    smap["sources"][0]["unit_routes"][0]["id"] = route_id
    write_yaml(smap_path, smap)
    _plant_note(root)
    repo = load_repo(root)
    materials_root = root.parent / "materials"
    unit = repo.units[UNIT_ID]
    note = repo.notes[NOTE_ID]
    expected_basis = current_unit_material_basis(
        root, UNIT_ID, repo=repo, cache={})
    live_note_revision = artifact_revision(root, NOTE_ID)
    note_bytes = note.path.read_bytes()
    ref = {"note_id": NOTE_ID, "note_revision": live_note_revision,
           "note_digest": f"sha256:{hashlib.sha256(note_bytes).hexdigest()}",
           "anchor": dict(ANCHOR), "material": MATERIAL,
           "inspected_range": dict(RANGE)}
    assert _analysis_ref_problem(root, repo, ref, cache={}) is None
    binding = note.meta["material_analysis"]
    observation = observe_local_material(
        materials_root, MATERIAL,
        str(binding["recorded_source_digest"]), cache={})
    source_map_path = repo.module_source_map_origins[unit.module_id]
    values = {
        "revisions": {
            UNIT_ID: artifact_revision(root, UNIT_ID),
            unit.module_id: artifact_revision(root, unit.module_id),
            NOTE_ID: live_note_revision,
        },
        "files": {source_map_path: True},
        "contents": {note.path: note_bytes},
        "observations": {
            (MATERIAL, str(binding["recorded_source_digest"])): observation,
        },
        "checksums": dict(expected_basis["material_checksums"]),
    }
    return {"root": root, "repo": repo, "materials_root": materials_root,
            "route_id": route_id, "ref": ref,
            "expected_basis": expected_basis, "values": values}


def _assert_typed_equal(actual, expected, path="$"):
    """Recursive exact-type-and-value equality (contract 6.3).

    Every pair must share its exact ``type`` first, so ``False``
    differs from ``0``; dicts must then share exact key sets and
    lists exact lengths before recursing into values and items.
    A failure names the nested ``path`` of the first mismatch.
    """
    assert type(actual) is type(expected), (
        f"{path}: type {type(actual).__name__} is not "
        f"{type(expected).__name__}: {actual!r} vs {expected!r}")
    if isinstance(actual, dict):
        actual_keys = set(actual.keys())
        expected_keys = set(expected.keys())
        assert actual_keys == expected_keys, (
            f"{path}: key sets differ: "
            f"actual-only={sorted(map(repr, actual_keys - expected_keys))} "
            f"expected-only={sorted(map(repr, expected_keys - actual_keys))}")
        for key in actual:
            _assert_typed_equal(actual[key], expected[key], f"{path}[{key!r}]")
    elif isinstance(actual, list):
        assert len(actual) == len(expected), (
            f"{path}: lengths differ: {len(actual)} != {len(expected)}")
        for index, (item, want) in enumerate(zip(actual, expected, strict=True)):
            _assert_typed_equal(item, want, f"{path}[{index}]")
    else:
        assert actual == expected, (
            f"{path}: values differ: {actual!r} != {expected!r}")


def _reads_under(records: list[dict], roots: set[Path]) -> list[dict]:
    """Audit records touching any root, in raw or resolved form."""
    hits = []
    for record in records:
        for raw in record.get("paths", []):
            if not isinstance(raw, str):
                continue
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = Path(os.getcwd()) / candidate
            forms = {candidate, Path(os.path.realpath(candidate))}
            if any(form == root or root in form.parents for form in forms
                   for root in roots):
                hits.append(record)
                break
    return hits


def _world_roots(world: dict) -> set[Path]:
    roots = set()
    for key in ("root", "materials_root"):
        base = world[key]
        roots.add(base)
        roots.add(Path(os.path.realpath(base)))
    return roots


def test_typed_parity_assertion_rejects_coercible_values():
    """The parity assertion itself: nested False/0 fails in both
    directions, changed key sets and lengths fail, and a matching
    nested value passes. Each failure names its type/value issue."""
    good = {"flag": False, "count": 0, "name": "",
            "items": [1, False, {"k": [0, None]}], "nothing": None}
    _assert_typed_equal(copy.deepcopy(good), good)

    nested_zero = copy.deepcopy(good)
    nested_zero["items"][1] = 0
    with pytest.raises(AssertionError,
                       match=r"\$\['items'\]\[1\].*type int is not bool"):
        _assert_typed_equal(nested_zero, good)
    with pytest.raises(AssertionError, match="type bool is not int"):
        _assert_typed_equal(good, nested_zero)

    deep_false = copy.deepcopy(good)
    deep_false["items"][2]["k"][0] = False
    with pytest.raises(AssertionError, match="type bool is not int"):
        _assert_typed_equal(deep_false, good)

    missing = copy.deepcopy(good)
    del missing["name"]
    with pytest.raises(AssertionError, match="key sets differ"):
        _assert_typed_equal(missing, good)
    extra = copy.deepcopy(good)
    extra["added"] = 1
    with pytest.raises(AssertionError, match="key sets differ"):
        _assert_typed_equal(extra, good)

    longer = copy.deepcopy(good)
    longer["items"].append(9)
    with pytest.raises(AssertionError, match="lengths differ"):
        _assert_typed_equal(longer, good)

    changed = copy.deepcopy(good)
    changed["name"] = "x"
    with pytest.raises(AssertionError, match="values differ"):
        _assert_typed_equal(changed, good)


def test_explicit_live_matches_default(port_world: dict):
    """(a) `obs=None` and an explicit live port agree on both functions."""
    root = port_world["root"]
    repo = port_world["repo"]
    ref = port_world["ref"]
    stale_ref = {**ref, "note_revision": ref["note_revision"] + 1}

    default_basis = current_unit_material_basis(
        root, UNIT_ID, repo=repo, cache={})
    live_basis = current_unit_material_basis(
        root, UNIT_ID, repo=repo, cache={},
        obs=LiveMaterialObservations(root, {}))
    _assert_typed_equal(default_basis, port_world["expected_basis"])
    _assert_typed_equal(live_basis, port_world["expected_basis"])

    assert _analysis_ref_problem(root, repo, ref, cache={}) is None
    assert _analysis_ref_problem(
        root, repo, ref, cache={},
        obs=LiveMaterialObservations(root)) is None
    stale_default = _analysis_ref_problem(root, repo, stale_ref, cache={})
    stale_live = _analysis_ref_problem(
        root, repo, stale_ref, cache={},
        obs=LiveMaterialObservations(root, {}))
    assert stale_live == stale_default == "note was revised after approval"


def test_fake_performs_no_filesystem_reads(port_world: dict, tmp_path: Path):
    """(b) the dict-backed fake completes both calls with zero reads under
    the fixture root or the materials root."""
    root = port_world["root"]
    repo = port_world["repo"]
    log_path = tmp_path / "audit-reads.log"
    fake = _DictObservations(port_world["values"])
    arch_audit_hook.install(str(log_path), reads=True)
    try:
        basis = current_unit_material_basis(
            root, UNIT_ID, repo=repo, cache={}, obs=fake)
        problem = _analysis_ref_problem(
            root, repo, port_world["ref"], cache={}, obs=fake)
    finally:
        arch_audit_hook.uninstall()
    _assert_typed_equal(basis, port_world["expected_basis"])
    assert problem is None
    arch_audit_hook.assert_capture_ok()
    records = arch_audit_hook.read_log(log_path)
    assert _reads_under(records, _world_roots(port_world)) == []


def test_read_detector_catches_a_real_read(port_world: dict, tmp_path: Path):
    """Negative control: a fake whose `read_bytes` really reads a materials
    file trips the same no-reads assertion, on exactly the file it read."""
    root = port_world["root"]
    repo = port_world["repo"]
    log_path = tmp_path / "audit-reads-cheat.log"
    decoy = port_world["materials_root"] / MATERIAL
    arch_audit_hook.install(str(log_path), reads=True)
    try:
        problem = _analysis_ref_problem(
            root, repo, port_world["ref"], cache={},
            obs=_CheatingObservations(port_world["values"], decoy))
    finally:
        arch_audit_hook.uninstall()
    assert problem is None
    arch_audit_hook.assert_capture_ok()
    records = arch_audit_hook.read_log(log_path)
    hits = _reads_under(records, _world_roots(port_world))
    assert hits, "the detector missed a real read"
    assert any(str(decoy) in record.get("paths", []) for record in hits)
    with pytest.raises(AssertionError):
        assert _reads_under(records, _world_roots(port_world)) == []


def test_fake_revision_change_reports_stale_note(port_world: dict):
    """(c) a fake revision past the approval reports the stale-note message."""
    root = port_world["root"]
    repo = port_world["repo"]
    values = {**port_world["values"],
              "revisions": {**port_world["values"]["revisions"],
                            NOTE_ID: port_world["ref"]["note_revision"] + 1}}
    assert _analysis_ref_problem(
        root, repo, port_world["ref"], cache={},
        obs=_DictObservations(values)) == "note was revised after approval"


def test_port_owns_source_map_existence(port_world: dict):
    """The basis trusts the port's existence answer, not the live file.

    With the source map deleted after the snapshot load, the fake's True
    still yields the expected basis; the live port refuses exactly as
    before, proving the control setup is not vacuous."""
    root = port_world["root"]
    repo = port_world["repo"]
    unit = repo.units[UNIT_ID]
    source_map_path = repo.module_source_map_origins[unit.module_id]
    source_map_path.unlink()
    basis = current_unit_material_basis(
        root, UNIT_ID, repo=repo, cache={},
        obs=_DictObservations(port_world["values"]))
    _assert_typed_equal(basis, port_world["expected_basis"])
    with pytest.raises(MaterialSynthesisError,
                       match="unit has no module source map"):
        current_unit_material_basis(root, UNIT_ID, repo=repo, cache={})


def test_port_owns_route_checksum(port_world: dict):
    """The basis carries the port's checksum, not a live recomputation.

    A fake checksum the live tree could never produce must appear
    verbatim; every other field still matches the expected basis."""
    root = port_world["root"]
    repo = port_world["repo"]
    route_id = port_world["route_id"]
    invented = "sha256:" + "00" * 32
    assert invented != port_world["expected_basis"]["material_checksums"][route_id]
    values = {**port_world["values"], "checksums": {route_id: invented}}
    basis = current_unit_material_basis(
        root, UNIT_ID, repo=repo, cache={},
        obs=_DictObservations(values))
    _assert_typed_equal(basis["material_checksums"], {route_id: invented})
    rest = {key: basis[key] for key in basis if key != "material_checksums"}
    expected_rest = {key: port_world["expected_basis"][key]
                     for key in port_world["expected_basis"]
                     if key != "material_checksums"}
    _assert_typed_equal(rest, expected_rest)


def test_reads_mode_resets_to_ordinary_capture(tmp_path: Path):
    """reads=True sees a plain read; a default install afterwards does not,
    while write capture keeps working and a renderer read is captured
    with its renderer marker."""
    probe = tmp_path / "probe.txt"
    probe.write_text("probe", encoding="utf-8")
    reads_log = tmp_path / "audit-reads-mode.log"
    arch_audit_hook.install(str(reads_log), reads=True)
    try:
        probe.read_bytes()
    finally:
        arch_audit_hook.uninstall()
    arch_audit_hook.assert_capture_ok()
    assert any(str(probe) in record.get("paths", [])
               for record in arch_audit_hook.read_log(reads_log)), \
        "reads mode missed a plain read"

    plain_log = tmp_path / "audit-plain.log"
    arch_audit_hook.install(str(plain_log))
    try:
        probe.read_bytes()
        (tmp_path / "wrote.txt").write_text("x", encoding="utf-8")
    finally:
        arch_audit_hook.uninstall()
    arch_audit_hook.assert_capture_ok()
    records = arch_audit_hook.read_log(plain_log)
    assert all(str(probe) not in record.get("paths", []) for record in records)
    assert any("wrote.txt" in str(path)
               for record in records for path in record.get("paths", []))

    render_log = tmp_path / "audit-render.log"
    arch_audit_hook.install(str(render_log))
    try:
        probe.read_bytes()
        call_renderer("op.probe", "human", probe.read_bytes)
        (tmp_path / "wrote-render.txt").write_text("x", encoding="utf-8")
    finally:
        arch_audit_hook.uninstall()
    arch_audit_hook.assert_capture_ok()
    records = arch_audit_hook.read_log(render_log)
    probe_hits = [record for record in records
                  if str(probe) in record.get("paths", [])]
    assert probe_hits, "a renderer read was not captured"
    assert all(record.get("render") == ["op.probe", "human"]
               for record in probe_hits), \
        "an unmarked probe read was captured"
    assert any("wrote-render.txt" in str(path)
               for record in records for path in record.get("paths", []))


def test_failed_reads_install_activates_nothing(tmp_path: Path):
    """A failed install(..., reads=True) activates no log or reads mode.

    Idle, it raises and leaves no active log; while an ordinary window
    is active, it preserves that log and mode, so a plain read stays
    unrecorded while writes keep working."""
    probe = tmp_path / "probe-failed-install.txt"
    probe.write_text("probe", encoding="utf-8")
    arch_audit_hook.uninstall()
    with pytest.raises(arch_audit_hook.AuditCaptureError,
                       match="audit log path is a directory"):
        arch_audit_hook.install(str(tmp_path), reads=True)
    assert arch_audit_hook._ACTIVE_LOG is None
    assert arch_audit_hook._READS is False

    idle_log = tmp_path / "audit-after-idle-failure.log"
    arch_audit_hook.install(str(idle_log))
    try:
        probe.read_bytes()
    finally:
        arch_audit_hook.uninstall()
    arch_audit_hook.assert_capture_ok()
    assert all(str(probe) not in record.get("paths", [])
               for record in arch_audit_hook.read_log(idle_log))

    active_log = tmp_path / "audit-active.log"
    arch_audit_hook.install(str(active_log))
    try:
        with pytest.raises(arch_audit_hook.AuditCaptureError,
                           match="audit log path is a directory"):
            arch_audit_hook.install(str(tmp_path), reads=True)
        assert arch_audit_hook._ACTIVE_LOG == str(active_log)
        assert arch_audit_hook._READS is False
        probe.read_bytes()
        (tmp_path / "wrote-after-failed-install.txt").write_text(
            "x", encoding="utf-8")
    finally:
        arch_audit_hook.uninstall()
    arch_audit_hook.assert_capture_ok()
    records = arch_audit_hook.read_log(active_log)
    assert all(str(probe) not in record.get("paths", []) for record in records)
    assert any("wrote-after-failed-install.txt" in str(path)
               for record in records for path in record.get("paths", []))


def test_index_metadata_cannot_satisfy_byte_proof(port_world):
    from dataclasses import replace

    from retrieval_reference import Authorization, File, Partition, Proof, Strength, Subject, proves

    from learning_os.store.material_observations import ProofStrength
    from learning_os.store.materials.search_index import FileStatSnapshot

    root = port_world["root"]
    path = root.parent / "materials" / MATERIAL
    st = path.stat()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    snapshot = FileStatSnapshot(MATERIAL, st.st_size, st.st_mtime_ns, st.st_ctime_ns, digest)
    observations = LiveMaterialObservations(root)
    page = observations.observe_file(MATERIAL, minimum=ProofStrength.INDEX_MATCH, indexed=snapshot)
    auth = Authorization(Partition("repo", "public", "public", False), "reader", "cli", 1)
    subject = Subject(File(MATERIAL, digest), "stable", "no-symlinks", auth, "index")
    assert page.strength == ProofStrength.INDEX_MATCH
    assert not proves(Proof(subject, Strength.INDEX_MATCH), subject, Strength.BYTE_DIGEST)
    assert observations.byte_hashes == 0
    assert observations.observe_file(MATERIAL).strength == ProofStrength.BYTE_DIGEST
    assert observations.observe_file(MATERIAL).sha256 == digest
    assert observations.byte_hashes == 1
    assert observations.validate()
    assert observations.final_stat_calls == 3

    conflicting = LiveMaterialObservations(root)
    forged = replace(snapshot, sha256="0" * 64)
    conflicting.observe_file(MATERIAL, minimum=ProofStrength.INDEX_MATCH, indexed=forged)
    assert conflicting.observe_file(MATERIAL).sha256 == digest
    assert not conflicting.validate()


def test_index_and_corpus_df_keep_the_same_pin(tmp_path):
    import sqlite3

    from test_memory_explore import _build_indexed_world

    from learning_os.derive.search.t1_ranking import CorpusDF
    from learning_os.store.materials.search_index import open_index

    root, _, _, _ = _build_indexed_world(tmp_path)
    with open_index(root) as pinned:
        staging = tmp_path / "replacement.sqlite3"
        with sqlite3.connect(staging) as db:
            pinned.connect().backup(db)
            db.execute("INSERT INTO material_fts VALUES (?, ?, ?)", ("SyntheticZebra", "0" * 64, 1))
        staging.replace(pinned.db_path)
        corpus = CorpusDF(root, (), reader=pinned)
        try:
            assert corpus.df("syntheticzebra") == 0
        finally:
            corpus.close()
        assert pinned.connect().execute("SELECT COUNT(*) FROM material_fts").fetchone()[0] > 0
        with open_index(root) as fresh:
            assert fresh.connect().execute(
                "SELECT COUNT(*) FROM material_fts WHERE material_fts MATCH 'syntheticzebra'"
            ).fetchone()[0] == 1


def test_search_retries_whole_answer_when_delivery_loses_selected_file(tmp_path, monkeypatch):
    from test_memory_explore import _build_indexed_world

    from learning_os.app.context import OpContext
    from learning_os.app.handlers.materials import material_search
    from learning_os.store.materials import search_index

    root, _, _, _ = _build_indexed_world(tmp_path)
    query_hits = search_index._query_hits
    searched = []

    def remove_after_search(*args, **kwargs):
        result = query_hits(*args, **kwargs)
        searched.append(result)
        if len(searched) == 1:
            hits = result[2]
            assert hits
            (root.parent / "materials" / hits[0]["material"]).unlink()
        return result

    monkeypatch.setattr(search_index, "_query_hits", remove_after_search)
    ctx = OpContext(root=root, operation="material.search", channel="cli",
                    invocation="phase-2", gateway="test")
    reply = material_search(ctx, {"query": "Chebyshev", "json": True, "mode": "lexical"}).payload
    assert len(searched) == 2
    lost = searched[0][2][0]["sha256"]
    assert lost not in {hit["sha256"] for hit in reply["hits"]}


def test_revision_ledger_is_captured_once_and_renewed_at_delivery(port_world):
    from learning_os.store.revisions import dump_revisions, revision_ledger_path

    root = port_world["root"]
    ledger = revision_ledger_path(root)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(dump_revisions({NOTE_ID: 1}), encoding="utf-8")
    observations = LiveMaterialObservations(root)
    assert observations.revision(NOTE_ID) == 1
    assert observations.validate()
    ledger.write_text(dump_revisions({NOTE_ID: 2}), encoding="utf-8")
    assert observations.revision(NOTE_ID) == 1
    assert not observations.validate()
    assert LiveMaterialObservations(root).revision(NOTE_ID) == 2


# ------------------------------------------- metadata-invalidated material proofs


def _ensure_reading_memory(root: Path) -> None:
    reading = root.parent / "reading-memory"
    reading.mkdir(mode=0o700, exist_ok=True)
    os.chmod(reading, 0o700)


def _mismatched_snapshot(path: Path, relative: str):
    from learning_os.store.materials.search_index import FileStatSnapshot

    st = path.stat()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return FileStatSnapshot(relative, st.st_size, st.st_mtime_ns, st.st_ctime_ns - 1, digest), digest


@pytest.mark.parametrize("legacy_entry", [None, MATERIAL, "bad\ud800.pdf"])
def test_material_byte_proof_is_request_local(port_world, monkeypatch, legacy_entry):
    from learning_os.store.material_observations import ProofStrength

    monkeypatch.delenv("LOS_NO_CACHE", raising=False)
    root = port_world["root"]
    _ensure_reading_memory(root)
    path = root.parent / "materials" / MATERIAL
    snapshot, digest = _mismatched_snapshot(path, MATERIAL)
    proof = root.parent / "reading-memory/derived/material-proofs/proofs-v1.json"
    if legacy_entry is not None:
        proof.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = path.stat()
        instance = [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        entries = {legacy_entry: {"instance": instance, "sha256": "0" * 64}}
        checksum = hashlib.sha256(json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        payload = json.dumps({"schema_version": 1, "entries": entries, "entries_sha256": checksum})
        proof.write_text(payload, encoding="utf-8")
        proof.chmod(0o600)

    for _ in range(2):
        observations = LiveMaterialObservations(root)
        result = observations.observe_file(MATERIAL, minimum=ProofStrength.INDEX_MATCH, indexed=snapshot)
        assert result.strength == ProofStrength.BYTE_DIGEST and result.sha256 == digest
        assert observations.observe_file(MATERIAL).sha256 == digest
        assert observations.byte_hashes == 1 and observations.validate()
    if legacy_entry is None:
        assert not proof.exists()
    else:
        assert proof.read_text(encoding="utf-8") == payload


def test_metadata_mismatch_proof_not_saved_when_observations_changed(port_world):
    from learning_os.store.material_observations import ProofStrength

    root = port_world["root"]
    _ensure_reading_memory(root)
    path = root.parent / "materials" / MATERIAL
    snapshot, _digest = _mismatched_snapshot(path, MATERIAL)
    observations = LiveMaterialObservations(root)
    observations.observe_file(MATERIAL, minimum=ProofStrength.INDEX_MATCH, indexed=snapshot)
    path.write_bytes(path.read_bytes() + b"changed")
    assert not observations.validate()
    assert not (root.parent / "reading-memory/derived/material-proofs/proofs-v1.json").exists()


def _parallel_routes_world(tmp_path: Path):
    """Create a multi-route fixture with shared instances, symlink alias, and non-deep routes."""
    from conftest import build_mini_repo
    from repo_builders import _sliced_route, _sliced_unit, write_minimal_pdf

    root = build_mini_repo(tmp_path)
    mat = root.parent / "materials" / "source-demo-book"
    mat.mkdir(parents=True, exist_ok=True)
    routes = [
        _sliced_route("route-a-shared", "lecture-01.pdf", scope="current"),
        _sliced_route("route-b-alias", "reviewed/lecture-01.pdf", scope="current"),
        _sliced_route("route-c-other", "lecture-02.pdf", scope="supplementary"),
        _sliced_route("route-d-nondeep", "textbook-nondeep.pdf", scope="supplementary"),
    ]
    _sliced_unit(root, routes)
    alias_dir = mat / "reviewed"
    alias_dir.mkdir(exist_ok=True)
    (alias_dir / "lecture-01.pdf").symlink_to("../lecture-01.pdf")
    write_minimal_pdf(mat / "lecture-02.pdf", ["Lecture two body."])
    write_minimal_pdf(mat / "textbook-nondeep.pdf", ["Non-deep textbook body."])
    repo = load_repo(root)
    from learning_os.derive.material_synthesis import _rich_routes

    rich_routes = sorted(_rich_routes(repo, "unit-demo-l01"), key=lambda row: str(row["id"]))
    return root, repo, mat, rich_routes


def test_parallel_route_proofs_dedup_shared_instances_aliases_and_nondeep_i3b(tmp_path, monkeypatch):
    import threading
    import time

    from learning_os.store import material_observations as mo

    root, repo, mat, routes = _parallel_routes_world(tmp_path)
    # 1. Exact parity between sequential (max_workers=1) and parallel (max_workers=2)
    monkeypatch.setattr(mo, "MIN_PARALLEL_HASH_BYTES", 1)
    seen_threads: set[int] = set()
    real_detached = mo._hash_file_detached

    def traced_detached(r, rel, phys, inst, pdf_only):
        seen_threads.add(threading.get_ident())
        time.sleep(0.01)
        return real_detached(r, rel, phys, inst, pdf_only)

    monkeypatch.setattr(mo, "_hash_file_detached", traced_detached)

    obs_seq = LiveMaterialObservations(root)
    seq_checks = obs_seq.route_checksums(repo, routes, max_workers=1)

    seen_threads.clear()
    obs_par = LiveMaterialObservations(root)
    par_checks = obs_par.route_checksums(repo, routes, max_workers=2)

    assert par_checks == seq_checks
    # 4 routes reference 3 unique physical files (route-a and route-b alias the same inode).
    assert obs_par.byte_hashes == obs_seq.byte_hashes == 3
    assert obs_par.bytes_hashed == obs_seq.bytes_hashed
    assert len(seen_threads) == 2
    assert obs_par.validate() is True

    # I3b renewal catches post-hash mutation of a non-deep route file.
    (mat / "textbook-nondeep.pdf").write_bytes((mat / "textbook-nondeep.pdf").read_bytes() + b"mut")
    assert obs_par.validate() is False


def test_parallel_route_proofs_preserve_error_order_and_contradiction_detection(tmp_path, monkeypatch):
    import time

    from learning_os.store import material_observations as mo
    from learning_os.store.material_observations import ProofStrength

    root, repo, mat, routes = _parallel_routes_world(tmp_path)
    monkeypatch.setattr(mo, "MIN_PARALLEL_HASH_BYTES", 1)
    real_detached = mo._hash_file_detached

    # Case 1a: Two invalid/unreadable files where later route fails sooner ->
    # earlier route's error MUST win deterministically.
    def fail_both_out_of_order(r, rel, phys, inst, pdf_only):
        if rel.endswith("lecture-02.pdf"):
            time.sleep(0.03)
            raise mo.MaterialPathError("unreadable", "route-c-unreadable")
        if rel.endswith("textbook-nondeep.pdf"):
            raise mo.MaterialPathError("unreadable", "route-d-unreadable")
        return real_detached(r, rel, phys, inst, pdf_only)

    monkeypatch.setattr(mo, "_hash_file_detached", fail_both_out_of_order)
    obs_two = LiveMaterialObservations(root)
    with pytest.raises(OSError, match="route-c-unreadable"):
        obs_two.route_checksums(repo, routes, max_workers=2)
    assert any(rel.endswith("lecture-01.pdf") for _, rel in obs_two._paths)
    assert not any(rel.endswith("textbook-nondeep.pdf") for _, rel in obs_two._paths)

    # Case 1b: Earlier route fails during open/hash AND later route disappears after resolve
    # (_checked_instance failure) -> earlier hash error wins; then when earlier route succeeds,
    # later route records negative observation and raises OSError.
    real_resolve = mo.resolve_route_material_files
    saved_bytes = (mat / "textbook-nondeep.pdf").read_bytes()

    def unlink_nondeep_after_resolve(rp, route, **kw):
        res = real_resolve(rp, route, **kw)
        if route["id"] == "route-d-nondeep" and (mat / "textbook-nondeep.pdf").exists():
            (mat / "textbook-nondeep.pdf").unlink()
        return res

    monkeypatch.setattr(mo, "resolve_route_material_files", unlink_nondeep_after_resolve)
    obs_err = LiveMaterialObservations(root)
    with pytest.raises(OSError, match="route-c-unreadable"):
        obs_err.route_checksums(repo, routes, max_workers=2)
    assert not any(rel.endswith("textbook-nondeep.pdf") for _, rel in obs_err._paths)

    (mat / "textbook-nondeep.pdf").write_bytes(saved_bytes)
    monkeypatch.setattr(mo, "_hash_file_detached", real_detached)
    obs_neg = LiveMaterialObservations(root)
    with pytest.raises(OSError, match="unavailable"):
        obs_neg.route_checksums(repo, routes, max_workers=2)
    assert obs_neg.byte_hashes == 2
    assert any(rel.endswith("textbook-nondeep.pdf") and val is None for (_, rel), val in obs_neg._paths.items())

    # Case 2: Missing non-deep file before resolve matches scalar & I3b detects later creation.
    monkeypatch.setattr(mo, "resolve_route_material_files", real_resolve)
    assert not (mat / "textbook-nondeep.pdf").exists()
    obs_miss_seq = LiveMaterialObservations(root)
    seq_miss = obs_miss_seq.route_checksums(repo, routes, max_workers=1)
    obs_miss_par = LiveMaterialObservations(root)
    par_miss = obs_miss_par.route_checksums(repo, routes, max_workers=2)
    assert par_miss == seq_miss
    assert obs_miss_par.validate() is True
    (mat / "textbook-nondeep.pdf").write_bytes(saved_bytes)
    assert obs_miss_par.validate() is False

    # Case 3: Concurrent replacement during parallel hashing.

    def replace_mid_hash(r, rel, phys, inst, pdf_only):
        if rel.endswith("textbook-nondeep.pdf"):
            replacement = mat / "replacement.tmp"
            replacement.write_bytes(b"replaced-bytes-different-length")
            os.replace(replacement, phys)
        return real_detached(r, rel, phys, inst, pdf_only)

    monkeypatch.setattr(mo, "_hash_file_detached", replace_mid_hash)
    obs_race = LiveMaterialObservations(root)
    with pytest.raises(OSError, match="changed"):
        obs_race.route_checksums(repo, routes, max_workers=2)
    assert obs_race._changed is True
    assert obs_race.validate() is False

    # Case 4: Contradiction with prior INDEX_MATCH observation is detected on parallel escalation.
    monkeypatch.setattr(mo, "_hash_file_detached", real_detached)
    obs_contra = LiveMaterialObservations(root)
    target = mat / "lecture-02.pdf"
    st = target.stat()

    class _FakeIndexed:
        size = st.st_size
        mtime_ns = st.st_mtime_ns
        ctime_ns = st.st_ctime_ns
        sha256 = "f" * 64  # intentionally wrong recorded digest!

    prior = obs_contra.observe_file(
        "source-demo-book/lecture-02.pdf",
        minimum=ProofStrength.INDEX_MATCH,
        indexed=_FakeIndexed(),
    )
    assert prior.strength == ProofStrength.INDEX_MATCH
    assert obs_contra.validate() is True
    obs_contra.route_checksums(repo, routes, max_workers=2)
    assert obs_contra._changed is True
    assert obs_contra.validate() is False


def test_parallel_route_proofs_multifile_mid_route_failure_preserves_sequential_semantics(
    tmp_path, monkeypatch
):
    from conftest import build_mini_repo
    from repo_builders import _sliced_route, _sliced_unit, write_minimal_pdf

    from learning_os.derive.material_synthesis import _rich_routes
    from learning_os.store import material_observations as mo

    root = build_mini_repo(tmp_path)
    mat = root.parent / "materials" / "source-demo-book"
    mat.mkdir(parents=True, exist_ok=True)
    # Single route referencing TWO distinct files in deterministic order: lecture-01.pdf, lecture-02.pdf.
    routes = [_sliced_route("route-multi", "lecture-01.pdf; lecture-02.pdf", scope="current")]
    _sliced_unit(root, routes)
    write_minimal_pdf(mat / "lecture-02.pdf", ["Second file in multifile route."])
    repo = load_repo(root)
    rich_routes = sorted(_rich_routes(repo, "unit-demo-l01"), key=lambda row: str(row["id"]))

    monkeypatch.setattr(mo, "MIN_PARALLEL_HASH_BYTES", 1)
    real_resolve = mo.resolve_route_material_files
    real_detached = mo._hash_file_detached
    saved_second = (mat / "lecture-02.pdf").read_bytes()

    def unlink_second_after_resolve(rp, route, **kw):
        res = real_resolve(rp, route, **kw)
        if (mat / "lecture-02.pdf").exists():
            (mat / "lecture-02.pdf").unlink()
        return res

    # Case A: File 1 fails during hashing AND File 2 disappears after resolve ->
    # File 1's hash error MUST preempt File 2's _checked_instance failure, and File 2
    # must NOT record a negative observation.
    def fail_first_hash(r, rel, phys, inst, pdf_only):
        if rel.endswith("lecture-01.pdf"):
            raise mo.MaterialPathError("unreadable", "first-file-hash-failed")
        return real_detached(r, rel, phys, inst, pdf_only)

    monkeypatch.setattr(mo, "resolve_route_material_files", unlink_second_after_resolve)
    monkeypatch.setattr(mo, "_hash_file_detached", fail_first_hash)
    obs_first_err = LiveMaterialObservations(root)
    with pytest.raises(OSError, match="first-file-hash-failed"):
        obs_first_err.route_checksums(repo, rich_routes, max_workers=2)
    assert not any(rel.endswith("lecture-02.pdf") for _, rel in obs_first_err._paths)

    # Case B: File 1 succeeds AND File 2 disappears after resolve ->
    # File 1 MUST be committed in _paths/_byte_digests before File 2 raises OSError
    # and records its negative observation (matching sequential route_files).
    (mat / "lecture-02.pdf").write_bytes(saved_second)
    monkeypatch.setattr(mo, "_hash_file_detached", real_detached)
    obs_partial = LiveMaterialObservations(root)
    with pytest.raises(OSError, match="unavailable"):
        obs_partial.route_checksums(repo, rich_routes, max_workers=2)
    assert obs_partial.byte_hashes == 1
    assert any(
        rel.endswith("lecture-01.pdf") and val is not None
        for (_, rel), val in obs_partial._paths.items()
    )
    assert any(
        rel.endswith("lecture-02.pdf") and val is None
        for (_, rel), val in obs_partial._paths.items()
    )


def test_parallel_route_proofs_failure_leaves_observation_maps_identical_to_sequential(
    tmp_path, monkeypatch
):
    """When an earlier route fails hashing, later routes must not leak directory observations."""
    from conftest import build_mini_repo
    from repo_builders import _sliced_route, _sliced_unit, write_minimal_pdf

    from learning_os.derive.material_synthesis import _rich_routes
    from learning_os.store import material_observations as mo

    root = build_mini_repo(tmp_path)
    mat_a = root.parent / "materials" / "source-demo-book" / "dir-a"
    mat_b = root.parent / "materials" / "source-demo-book" / "dir-b"
    mat_a.mkdir(parents=True, exist_ok=True)
    mat_b.mkdir(parents=True, exist_ok=True)
    write_minimal_pdf(mat_a / "a.pdf", ["Route A file."])
    write_minimal_pdf(mat_b / "b.pdf", ["Route B file."])
    routes = [
        _sliced_route("route-1-a", "dir-a/a.pdf", scope="current"),
        _sliced_route("route-2-b", "dir-b/b.pdf", scope="supplementary"),
    ]
    _sliced_unit(root, routes)
    repo = load_repo(root)
    rich_routes = sorted(_rich_routes(repo, "unit-demo-l01"), key=lambda row: str(row["id"]))

    monkeypatch.setattr(mo, "MIN_PARALLEL_HASH_BYTES", 1)
    real_detached = mo._hash_file_detached

    def fail_route_a(r, rel, phys, inst, pdf_only):
        if rel.endswith("dir-a/a.pdf"):
            raise mo.MaterialPathError("unreadable", "route-a-unreadable")
        return real_detached(r, rel, phys, inst, pdf_only)

    monkeypatch.setattr(mo, "_hash_file_detached", fail_route_a)

    obs_scalar = LiveMaterialObservations(root)
    with pytest.raises(OSError, match="route-a-unreadable"):
        for r in rich_routes:
            obs_scalar.route_files(repo, r)

    obs_seq = LiveMaterialObservations(root)
    with pytest.raises(OSError, match="route-a-unreadable"):
        obs_seq.route_checksums(repo, rich_routes, max_workers=1)

    obs_par = LiveMaterialObservations(root)
    with pytest.raises(OSError, match="route-a-unreadable"):
        obs_par.route_checksums(repo, rich_routes, max_workers=2)

    # Exact observation-map equivalence: Route B's dir-b must not appear in _directories!
    assert mat_b.resolve() not in obs_par._directories
    assert obs_par._directories == obs_seq._directories == obs_scalar._directories
    assert obs_par._paths == obs_seq._paths == obs_scalar._paths
    assert obs_par._negative == obs_seq._negative == obs_scalar._negative
    assert obs_par._byte_digests == obs_seq._byte_digests == obs_scalar._byte_digests
    assert obs_par._changed == obs_seq._changed == obs_scalar._changed
    assert obs_par.byte_hashes == obs_seq.byte_hashes == obs_scalar.byte_hashes == 0
    assert obs_par.bytes_hashed == obs_seq.bytes_hashed == obs_scalar.bytes_hashed == 0
