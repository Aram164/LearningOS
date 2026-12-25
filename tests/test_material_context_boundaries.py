"""Retrieval follows current routes and tracks external assessment bytes."""

from __future__ import annotations

import json

import pytest
import yaml
from repo_builders import _compact_setup, run_los, write_minimal_pdf
from test_material_context import _binding, _plant_note

from learning_os.derive.material_synthesis import (
    material_synthesis_freshness,
    synthesis_destination,
)


@pytest.mark.parametrize("change", ["unchanged", "changed", "removed", "restored"])
def test_assessment_freshness_tracks_live_material_bytes(mini_repo, change):
    _compact_setup(mini_repo)
    material = mini_repo.parent / "materials/source-demo-book/lecture-01.pdf"
    dossier = yaml.safe_load(
        synthesis_destination(mini_repo, "unit-demo-l01").read_text(encoding="utf-8")
    )
    assert material_synthesis_freshness(mini_repo, "unit-demo-l01", dossier)["status"] == "current"
    if change == "changed":
        write_minimal_pdf(material, ["changed version"])
        assert material_synthesis_freshness(mini_repo, "unit-demo-l01", dossier)["status"] == "stale"
    elif change == "removed":
        material.unlink()
        assert material_synthesis_freshness(mini_repo, "unit-demo-l01", dossier)["status"] == "stale"
    elif change == "restored":
        before = material.read_bytes()
        material.unlink()
        assert material_synthesis_freshness(mini_repo, "unit-demo-l01", dossier)["status"] == "stale"
        material.write_bytes(before)
        assert material_synthesis_freshness(mini_repo, "unit-demo-l01", dossier)["status"] == "current"


@pytest.mark.parametrize("synthesis_state", ["absent", "draft"])
def test_plan_brief_finds_routed_notes_before_synthesis_approval(mini_repo, synthesis_state):
    _compact_setup(mini_repo)
    destination = synthesis_destination(mini_repo, "unit-demo-l01")
    if synthesis_state == "absent":
        destination.unlink()
    else:
        dossier = yaml.safe_load(destination.read_text(encoding="utf-8"))
        dossier["status"] = "draft"
        destination.write_text(yaml.safe_dump(dossier), encoding="utf-8")
    body = "Independent density explanation.\n"
    _plant_note(mini_repo, "note-routed-density", body,
                _binding("source-demo-book/lecture-01.pdf", "ab" * 32, body))
    brief = run_los(mini_repo, "plan-edit-context", "unit-demo-l01", "--brief")
    assert brief.returncode == 0, brief.stderr
    assert [row["note_id"] for row in
            json.loads(brief.stdout)["analysis_refs"]["analysis_notes"]] == ["note-routed-density"]
