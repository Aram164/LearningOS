"""Shared material-scope helpers and closed-door refusal for material.context."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import yaml
from repo_builders import _sliced_route, _sliced_unit, run_los, write_yaml

from learning_os.store.loader import load_repo
from learning_os.store.materials.slices import (
    route_material_files as _route_material_files,
)
from learning_os.store.materials.slices import (
    unit_card_scope,
)
from learning_os.store.materials.slices import (
    unit_note_scope as _unit_note_scope,
)


def _plant_note(root: Path, note_id: str, body: str, binding: dict,
                concepts: list[str] | None = None,
                title: str = "Planted analysis"):
    meta = {"id": note_id, "type": "note", "role": "reference",
            "title": title, "created": "2026-09-21",
            "state": "rough", "authorship": "operator-drafted",
            "semantic_review": "unreviewed",
            "material_analysis": binding}
    if concepts is not None:
        meta["concepts"] = concepts
    path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    front = "---\n" + yaml.safe_dump(meta, sort_keys=False).rstrip() + "\n---\n\n"
    raw = front.encode("utf-8") + body.encode("utf-8")
    path.write_bytes(raw)
    return path


def _binding(material: str, digest: str, body: str, **overrides):
    binding = {
        "resolution": "resolved",
        "material": material,
        "source_id": "source-demo-book",
        "recorded_source_digest": digest,
        "live_source_digest": digest,
        "inspected_range": {"start": 1, "end": 3},
        "frozen_input_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "frozen_input_bytes": len(body.encode("utf-8")),
    }
    binding.update(overrides)
    if binding["resolution"] != "resolved":
        binding.pop("source_id", None)
    if binding["resolution"] == "unavailable":
        binding.pop("live_source_digest", None)
    return binding


def _seed_material(root: Path, name: str, data: bytes) -> str:
    target = root.parent / "materials" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def test_unit_note_scope_uses_the_sources_declared_material_authority(mini_repo):
    route = _sliced_route("route-demo-alias", "shared.pdf, PDF pp. 1-3")
    _sliced_unit(mini_repo, [route])
    registry_path = mini_repo / "sources/sources.yaml"
    registry = yaml.safe_load(registry_path.read_text())
    registry["sources"][0]["material"] = "material://source-shared-library/"
    write_yaml(registry_path, registry)
    _seed_material(mini_repo, "source-shared-library/shared.pdf", b"observed shared bytes")
    repo = load_repo(mini_repo)
    binding = {"source_id": "source-demo-book", "material": "source-shared-library/shared.pdf",
               "inspected_range": {"start": 1, "end": 3}}
    assert _route_material_files(repo, "source-demo-book", route) == {binding["material"]}
    assert _unit_note_scope(repo, binding, [("source-demo-book", route)]) == "direct"
    # Identity still requires the exact file; a same-folder neighbor is related.
    binding["material"] = "source-shared-library/neighbor.pdf"
    assert _unit_note_scope(repo, binding, [("source-demo-book", route)]) == "related"


def test_unit_note_scope_defensive_branches(tmp_path):
    learningos = tmp_path / "LearningOS"
    materials = learningos / "materials"
    (materials / "source-demo-book").mkdir(parents=True)
    repo = SimpleNamespace(materials_root=materials,
                           learningos_root=learningos,
                           sources={"source-demo-book": {}})
    routes = [("source-demo-book", {"locator": "deck.pdf, pp. 1-3"})]
    good = {"source_id": "source-demo-book",
            "material": "source-demo-book/deck.pdf",
            "inspected_range": {"start": 2, "end": 2}}
    assert _unit_note_scope(repo, good, routes) == "direct"
    assert _unit_note_scope(repo, {}, routes) is None
    assert _unit_note_scope(repo, None, routes) is None
    for broken in ({"start": "1", "end": 3}, {"start": 1}, {}, None):
        binding = dict(good, inspected_range=broken)
        assert _unit_note_scope(repo, binding, routes) == "related"


def test_unit_card_scope_defensive_branches(mini_repo):
    deck_digest = _seed_material(mini_repo, "source-demo-book/deck.pdf", b"deck bytes")
    repo = load_repo(mini_repo)
    route = {"locator": "deck.pdf, pp. 1-3",
             "vault_path": "material://source-demo-book/deck.pdf"}
    routes = [("source-demo-book", route)]
    assert unit_card_scope(repo, None, routes) is None
    assert unit_card_scope(repo, {"material": "x.pdf"}, []) is None
    deck = {"material": "source-demo-book/deck.pdf", "recorded_source_digest": deck_digest,
            "inspected_range": {"start": 3, "end": 5}}
    assert unit_card_scope(repo, deck, routes) == "direct"  # overlaps pp. 1-3 at p. 3
    moved = {**deck, "material": "elsewhere/deck.pdf"}
    assert unit_card_scope(repo, moved, routes) == "direct"
    assert unit_card_scope(repo, {**moved, "recorded_source_digest": ""}, routes) is None
    # A routed file that is gone matches by path only; its digest is never hashed.
    deck_file = (mini_repo.parent / "materials/source-demo-book/deck.pdf").resolve()
    deck_file.unlink()
    cache: dict = {}
    assert unit_card_scope(repo, deck, routes, digest_cache=cache) == "direct"
    assert unit_card_scope(repo, moved, routes, digest_cache=cache) is None
    assert deck_file not in cache


def test_closed_material_context_refuses_naming_successor(mini_repo):
    """STEP-6 6.1: material-context is closed and names its successors."""
    proc = run_los(mini_repo, "material-context", "density")
    assert proc.returncode == 2
    assert "practice-context" in proc.stderr
    assert "material-search" in proc.stderr
    assert "material-span" in proc.stderr
