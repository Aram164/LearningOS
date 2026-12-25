"""Focused tests for record-level state diffing, patching, inversion, and reporting (H1)."""

from __future__ import annotations

import copy
import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from learning_os.domain.state_diff import (
    RepoState,
    apply_state_patch,
    apply_value_patch,
    diff_states,
    diff_value,
    format_one_page_report,
    invert_state_patch,
    invert_value_patch,
    state_from_repo,
    states_equal,
    summarize_state_diff,
    values_equal,
)
from learning_os.store.loading import load_repo

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"a": 1, "b": "x"}, {"a": 2, "c": "y"}),
        ({"a": None}, {}),
        ({}, {"a": None}),
        ({"a": 1}, {"a": None}),
        ({"flag": True}, {"flag": 1}),
        ({"flag": False}, {"flag": 0}),
        ({"num": 1}, {"num": 1.0}),
        ({"@op": "SwapValue", "x": 1}, {"@op": "SwapValue", "x": 2}),
        ({"tags": ["a", "b", "c"]}, {"tags": ["a", "x", "c", "d"]}),
        ({"dup": [{"id": "a", "v": 1}, {"id": "a", "v": 2}]}, {"dup": [{"id": "a", "v": 1}, {"id": "b", "v": 3}]}),
        ({"items": []}, {"items": [{"id": "i1", "v": 1}]}),
        ({"items": [{"id": "i1", "v": 1}]}, {"items": []}),
        (
            {"items": [{"id": "a", "v": 1}, {"id": "b", "v": 2}, {"id": "c", "v": 3}]},
            {"items": [{"id": "c", "v": 30}, {"id": "a", "v": 1}, {"id": "d", "v": 4}]},
        ),
        ({"text": "Übung"}, {"text": "U\u0308bung"}),
    ],
)
def test_value_diff_patch_and_invert_exact(before, after) -> None:
    patch = diff_value(before, after)
    assert patch is not None
    res = apply_value_patch(patch, before)
    assert res.ok and values_equal(res.value, after)
    inv = invert_value_patch(patch)
    res_back = apply_value_patch(inv, after)
    assert res_back.ok and values_equal(res_back.value, before)


def test_keyed_list_edit_only_preserves_concurrent_siblings() -> None:
    before = [{"id": "a", "v": 1}, {"id": "b", "v": 2}]
    after = [{"id": "a", "v": 1}, {"id": "b", "v": 20}]
    patch = diff_value(before, after)
    assert isinstance(patch, dict) and patch["@op"] == "KeyedList"
    assert "@order_before" not in patch
    concurrent = [{"id": "x", "v": 0}, {"id": "b", "v": 2}, {"id": "a", "v": 1}]
    res = apply_value_patch(patch, concurrent)
    assert res.ok
    assert res.value == [{"id": "x", "v": 0}, {"id": "b", "v": 20}, {"id": "a", "v": 1}]


def test_conflicts_fail_closed_and_match_final_state_is_idempotent() -> None:
    s0: RepoState = {
        "concepts": {
            "concept-a": {"id": "concept-a", "label": "Alpha", "description": "Old"},
            "concept-b": {"id": "concept-b", "label": "Beta"},
        }
    }
    s1: RepoState = {
        "concepts": {
            "concept-a": {"id": "concept-a", "label": "Alpha 2"},
            "concept-c": {"id": "concept-c", "label": "Gamma"},
        }
    }
    patch = diff_states(s0, s1)
    # Applying against a diverged state catches every conflict without silent overwrite
    diverged: RepoState = {
        "concepts": {
            "concept-b": {"id": "concept-b", "label": "Beta edited"},
            "concept-c": {"id": "concept-c", "label": "Gamma other"},
        }
    }
    _, conflicts = apply_state_patch(diverged, patch)
    assert len(conflicts) == 3
    ops = {c.get("@op") for c in conflicts}
    assert ops == {"DeleteEditConflict", "InsertConflict"}

    # Re-applying to final state with match_final_state=True is idempotent
    idem, idem_conflicts = apply_state_patch(s1, patch, match_final_state=True)
    assert not idem_conflicts
    assert states_equal(idem, s1)


def test_semantic_detection_rename_reversal_page_replacement_move_and_compaction() -> None:
    old_state: RepoState = {
        "concepts": {
            "concept-a": {"id": "concept-a", "label": "Alpha", "aliases": ["a1"], "description": "Desc A"},
            "concept-old": {
                "id": "concept-old",
                "label": "Old Topic",
                "aliases": ["ot", "shared-alias"],
                "description": "Shared concept description text here",
                "topics": ["topic-1"],
            },
        },
        "relations": {
            "concept-a|applies-in|concept-old": {
                "from": "concept-a",
                "type": "applies-in",
                "to": "concept-old",
                "context": "reason",
            },
            "concept-a|requires|concept-b": {
                "from": "concept-a",
                "type": "requires",
                "to": "concept-b",
                "evidence": [{
                    "source_id": "source-s1",
                    "material_relpath": "slides/01.pdf",
                    "file_sha256": "0" * 64,
                    "page": 10,
                    "quote": "verbatim quote",
                }],
            },
        },
        "module_source_maps": {
            "module-m1": {
                "module_id": "module-m1",
                "sources": [{
                    "source_id": "source-s1",
                    "unit_routes": [{
                        "id": "route-r1",
                        "unit_id": "unit-u1",
                        "title": "Deck 1",
                        "locator": "PDF pp. 1-5",
                        "vault_path": "material://source-s1/slides/01.pdf",
                    }],
                }],
            }
        },
        "study_maps": {
            "study-map-comp": {
                "module_id": "module-m1",
                "unit_id": "unit-u1",
                "data": {
                    "id": "study-map-comp",
                    "stages": [{
                        "id": "stage-1",
                        "title": "First",
                        "resources": [{
                            "kind": "read",
                            "label": "Deck 1",
                            "source_id": "source-s1",
                            "locator": "PDF pp. 1-5",
                            "vault_path": "material://source-s1/slides/01.pdf",
                            "route_id": "route-r1",
                        }],
                    }],
                },
            },
            "study-map-moved": {
                "module_id": "module-m1",
                "unit_id": "unit-u1",
                "data": {
                    "id": "study-map-moved",
                    "stages": [
                        {"id": "st-1", "title": "One", "resources": []},
                        {"id": "st-2", "title": "Two", "resources": []},
                    ],
                },
            },
        },
        "notes": {
            "note-1": {
                "relpath": "knowledge/notes/math/note-1.md",
                "meta": {"id": "note-1", "title": "Original"},
                "body": "Original alpha beta gamma delta epsilon zeta eta theta.",
            }
        },
    }

    new_state = copy.deepcopy(old_state)
    # 1. Topic renamed (same ID) + topic renamed (ID changed)
    new_state["concepts"]["concept-a"]["label"] = "Alpha Renamed"
    moved_c = copy.deepcopy(new_state["concepts"].pop("concept-old"))
    moved_c["id"] = "concept-new"
    new_state["concepts"]["concept-new"] = moved_c

    # 2. Relation turned round (even across the concept ID rename!)
    del new_state["relations"]["concept-a|applies-in|concept-old"]
    new_state["relations"]["concept-new|applies-in|concept-a"] = {
        "from": "concept-new",
        "type": "applies-in",
        "to": "concept-a",
        "context": "reason",
    }

    # 3. Evidence page corrected on relation
    new_state["relations"]["concept-a|requires|concept-b"]["evidence"][0]["page"] = 12

    # 4. Study-map compacted to material_ref (0 semantic change when expanded)
    new_state["study_maps"]["study-map-comp"]["data"]["stages"][0]["resources"][0] = {
        "material_ref": {"route_id": "route-r1", "inherit": ["label", "source_id", "vault_path"]},
        "kind": "read",
        "locator": "PDF pp. 1-5",
        "route_id": "route-r1",
    }

    # 5. Study-map stages reordered (moved)
    st = new_state["study_maps"]["study-map-moved"]["data"]["stages"]
    st[0], st[1] = st[1], st[0]

    # 6. Note body replaced
    new_state["notes"]["note-1"]["body"] = "Completely rewritten kappa lambda mu nu xi omicron pi."

    patch = diff_states(old_state, new_state)
    patched, conflicts = apply_state_patch(old_state, patch)
    assert not conflicts and states_equal(patched, new_state)
    restored, rev_conflicts = apply_state_patch(new_state, invert_state_patch(patch))
    assert not rev_conflicts and states_equal(restored, old_state)

    report = summarize_state_diff(old_state, new_state, patch)
    assert report.unnamed_changes == 0
    assert report.compaction_only_changes == 1
    by_kind = {k.kind: k for k in report.kinds}
    assert by_kind["concepts"].categories["renamed"] == 1
    assert by_kind["concepts"].categories["renamed (id changed)"] == 1
    assert by_kind["relations"].categories["turned round"] == 1
    assert by_kind["relations"].categories["page corrected"] == 1
    assert by_kind["study_maps"].categories["compacted (0 semantic changes)"] == 1
    assert by_kind["study_maps"].categories["stages moved"] == 1
    assert by_kind["notes"].categories["body replaced"] == 1

    text = format_one_page_report(report)
    assert "compacted (0 semantic changes): 1" in text
    assert "turned round: 1" in text


def test_random_edits_round_trip_on_synthetic_state() -> None:
    rng = random.Random(42)
    base: RepoState = {
        "concepts": {
            f"concept-{i}": {"id": f"concept-{i}", "label": f"Topic {i}", "aliases": [f"a{i}", f"b{i}"]}
            for i in range(6)
        },
        "relations": {
            "concept-0|requires|concept-1": {"from": "concept-0", "type": "requires", "to": "concept-1"},
            "concept-1|applies-in|concept-2": {"from": "concept-1", "type": "applies-in", "to": "concept-2"},
        },
        "units": {
            "unit-1": {
                "module_id": "m1",
                "data": {
                    "id": "unit-1",
                    "knowledge_map": {
                        "nodes": [
                            {"id": f"kn-{i}", "title": f"N{i}", "concept_ids": [f"concept-{i}"]}
                            for i in range(4)
                        ]
                    },
                },
            }
        },
    }
    for t in range(50):
        cand = copy.deepcopy(base)
        if rng.random() < 0.5:
            cand["concepts"][f"concept-new-{t}"] = {"id": f"concept-new-{t}", "label": f"New {t}"}
        if rng.random() < 0.5:
            cid = f"concept-{rng.randrange(6)}"
            cand["concepts"][cid]["description"] = None if rng.random() < 0.3 else f"D{t}"
        nodes = cand["units"]["unit-1"]["data"]["knowledge_map"]["nodes"]
        rng.shuffle(nodes)
        nodes[0]["title"] = f"Changed {t}"
        patch = diff_states(base, cand)
        patched, conf = apply_state_patch(base, patch)
        assert not conf and states_equal(patched, cand)
        back, rconf = apply_state_patch(cand, invert_state_patch(patch))
        assert not rconf and states_equal(back, base)


def test_compare_states_cli_two_directories(tmp_path: Path) -> None:
    for name, label in (("v1", "Linear Algebra"), ("v2", "Linear Algebra (Revised)")):
        d = tmp_path / name
        (d / "knowledge").mkdir(parents=True)
        (d / "knowledge" / "concepts.yaml").write_text(
            f"concepts:\n- id: concept-la\n  label: {label}\n",
            encoding="utf-8",
        )
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "compare_states.py"),
            "--from",
            str(tmp_path / "v1"),
            "--to",
            str(tmp_path / "v2"),
            "--check-roundtrip",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["equal"] is False
    assert payload["unnamed_changes"] == 0
    concepts_row = next(k for k in payload["kinds"] if k["kind"] == "concepts")
    assert concepts_row["categories"]["renamed"] == 1


@pytest.mark.full_repo
def test_state_from_repo_self_diff_is_empty() -> None:
    repo = load_repo(ROOT)
    st = state_from_repo(repo)
    assert diff_states(st, st) == {}


def test_compare_states_record_history_filters_unrelated_commits_and_tracks_deletes(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / "knowledge").mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)

    cfile = repo / "knowledge" / "concepts.yaml"
    cfile.write_text("concepts:\n- id: concept-a\n  label: A1\n- id: concept-b\n  label: B1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c1: add A and B"], check=True)

    # Commit 2 touches ONLY concept-b -> must NOT appear in concept-a's history
    cfile.write_text("concepts:\n- id: concept-a\n  label: A1\n- id: concept-b\n  label: B2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-aq", "-m", "c2: rename B only"], check=True)

    # Commit 3 deletes concept-a
    cfile.write_text("concepts:\n- id: concept-b\n  label: B2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-aq", "-m", "c3: delete A"], check=True)

    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "compare_states.py"), "--record", "concept-a", "--root", str(repo), "--json"],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    entries = payload["entries"]
    assert len(entries) == 2
    assert entries[0]["message"] == "c3: delete A"
    assert entries[0]["diff"]["@op"] == "Delete"
    assert entries[1]["message"] == "c1: add A and B"
    assert entries[1]["diff"]["@op"] == "Insert"
