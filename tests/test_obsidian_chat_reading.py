"""Obsidian chat path must not create or mutate reading-memory entries (5.3 R-1)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml
from repo_builders import LOS, _add_material_overview, add_curriculum, write_minimal_pdf, write_yaml

from learning_os.adapters.obsidian_chat_provider import CODEX_PROVIDER
from learning_os.domain.material_refs import unit_routes
from learning_os.store.loader import load_repo
from learning_os.store.materials.reading_cards import ReadingStore, store_root


def _tree_snapshot(directory: Path) -> list[tuple[str, str]]:
    if not directory.exists():
        return []
    return [
        (
            path.relative_to(directory).as_posix(),
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    ]


def test_chat_path_creates_no_reading_entries(mini_repo: Path, monkeypatch, tmp_path: Path):
    add_curriculum(mini_repo)
    _add_material_overview(mini_repo)
    source_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://demo"
    write_yaml(source_path, sources)

    book = "_unsorted/review/book.pdf"
    write_minimal_pdf(
        mini_repo.parent / "materials" / book,
        [f"page {n} on Bayes and evidence" for n in range(1, 6)],
    )
    write_minimal_pdf(
        mini_repo.parent / "materials/demo/lecture-01.pdf",
        [f"Expected value page {n} on weighting" for n in range(1, 6)],
    )
    routes = unit_routes(
        load_repo(mini_repo).module_source_maps["module-demo"],
        "module-demo",
        "unit-demo-l01",
    )
    assert len(routes) == 1
    route_id = routes[0]["id"]

    # Seed one pre-existing open reading entry in <LearningOS>/reading-memory.
    obs_file = tmp_path / "obs.json"
    obs_file.write_text(json.dumps({"now": "2026-11-12T10:00:00+01:00"}), encoding="utf-8")
    seed_env = dict(os.environ, LOS_OBSERVATIONS=str(obs_file))
    seed_session = "aaaaaaaa-1111-4111-8111-111111111111"
    seed = subprocess.run(
        [
            sys.executable, str(LOS), "--root", str(mini_repo),
            "material-study-span", "--material", book,
            "--extract", "--pages", "pdf pp. 2-3", "--session", seed_session,
        ],
        capture_output=True, text=True, env=seed_env, timeout=120, check=False,
    )
    assert seed.returncode == 0, seed.stderr

    # Build the controller's minimal environment even if the outer host has LOS_GATE_SOCK set.
    monkeypatch.setenv("LOS_GATE_SOCK", "/tmp/nonexistent-gate.sock")
    fake_bin = tmp_path / "codex"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    chat_env = CODEX_PROVIDER.build_env(str(fake_bin))
    assert "LOS_GATE_SOCK" not in chat_env

    rm_root = store_root(mini_repo)
    before_tree = _tree_snapshot(rm_root)
    before_pending = ReadingStore(mini_repo).entries(session=None, settled=False)
    before_settled = ReadingStore(mini_repo).entries(session=None, settled=True)
    assert len(before_pending) == 1

    # 1) Chat excerpt read via material-span succeeds and creates no reading entry.
    span_res = subprocess.run(
        [
            sys.executable, str(LOS), "--root", str(mini_repo),
            "material-span", "unit-demo-l01", route_id, "--extract", "--pages", "pdf p. 1", "--json",
        ],
        capture_output=True, text=True, env=chat_env, timeout=120, check=False,
    )
    assert span_res.returncode == 0, span_res.stderr
    assert json.loads(span_res.stdout)["spans"][0]["pages"] == [1]

    # 2) Attempting material-study-span in the chat environment refuses without a gate session.
    study_res = subprocess.run(
        [
            sys.executable, str(LOS), "--root", str(mini_repo),
            "material-study-span", "unit-demo-l01", route_id, "--extract", "--pages", "pdf p. 1",
        ],
        capture_output=True, text=True, env=chat_env, timeout=120, check=False,
    )
    assert study_res.returncode != 0
    assert study_res.stdout == ""
    assert "study session" in study_res.stderr

    # The entire reading-memory tree and open/settled entry lists remain byte-identical.
    assert _tree_snapshot(rm_root) == before_tree
    assert ReadingStore(mini_repo).entries(session=None, settled=False) == before_pending
    assert ReadingStore(mini_repo).entries(session=None, settled=True) == before_settled
