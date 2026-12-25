"""Focused tests for learner-facing change impact preview and reverse dependency queries (H6)."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from learning_os.app.check import check_proposal
from learning_os.app.context import OpContext
from learning_os.app.proposal import TransactionProposal
from learning_os.app.study_replies import (
    render_lecture,
    render_practice_lecture,
    render_practice_topic,
    render_topic,
)
from learning_os.derive.semantics.change_impact import (
    analyze_change_impact,
    parse_page_filter,
    what_rests_on,
)
from learning_os.derive.surroundings import (
    build_surroundings,
    lecture_view,
    practice_lecture_view,
    practice_view,
    topic_view,
)
from learning_os.store.loader import load_repo

REPO_ROOT = Path(__file__).resolve().parent.parent


def _exhaustive_oracle(before_repo, after_repo) -> tuple[set[str], set[str], set[str], set[str]]:
    """Brute-force render every lecture, topic, and practice reply before and after."""
    sb = build_surroundings(before_repo)
    sa = build_surroundings(after_repo)
    lec_diff: set[str] = set()
    pr_lec_diff: set[str] = set()
    for uid in set(sb.units) | set(sa.units):
        if uid not in sb.units or uid not in sa.units:
            lec_diff.add(uid)
            pr_lec_diff.add(uid)
            continue
        if render_lecture(lecture_view(sb, uid)) != render_lecture(lecture_view(sa, uid)):
            lec_diff.add(uid)
        if render_practice_lecture(practice_lecture_view(sb, uid)) != render_practice_lecture(
            practice_lecture_view(sa, uid)
        ):
            pr_lec_diff.add(uid)

    top_diff: set[str] = set()
    pr_top_diff: set[str] = set()
    for cid in set(sb.concepts) | set(sa.concepts):
        if cid not in sb.concepts or cid not in sa.concepts:
            top_diff.add(cid)
            pr_top_diff.add(cid)
            continue
        if render_topic(topic_view(sb, cid)) != render_topic(topic_view(sa, cid)):
            top_diff.add(cid)
        if render_practice_topic(practice_view(sb, cid)) != render_practice_topic(
            practice_view(sa, cid)
        ):
            pr_top_diff.add(cid)

    return lec_diff, top_diff, pr_top_diff, pr_lec_diff


def test_parse_page_filter_formats() -> None:
    assert parse_page_filter(None) == ()
    assert parse_page_filter("5") == ((5, 5),)
    assert parse_page_filter("5-8") == ((5, 8),)
    assert parse_page_filter("5-8, 7-10, 14") == ((5, 10), (14, 14))
    assert parse_page_filter("pdf pp. 12-15") == ((12, 15),)
    assert parse_page_filter("slides 3-6") == ((3, 6),)
    with pytest.raises(ValueError):
        parse_page_filter("10-5")
    with pytest.raises(ValueError):
        parse_page_filter("banana")


def test_forward_impact_matches_oracle_on_concept_rename_and_relation(mini_repo: Path) -> None:
    from repo_builders import add_curriculum

    add_curriculum(mini_repo)
    before_repo = load_repo(mini_repo)
    after_repo = copy.deepcopy(before_repo)

    # Pick an existing concept and rename its label + edit meaning
    cid = sorted(after_repo.concepts)[0]
    after_repo.concepts[cid]["label"] = "Renamed Test Topic"
    after_repo.concepts[cid]["description"] = "Updated concise meaning for H6 test."

    report = analyze_change_impact(
        before_repo,
        after_repo,
        topic_renderer=render_topic,
        lecture_renderer=render_lecture,
        practice_topic_renderer=render_practice_topic,
        practice_lecture_renderer=render_practice_lecture,
    )
    lec_o, top_o, pr_top_o, pr_lec_o = _exhaustive_oracle(before_repo, after_repo)

    assert {x.id for x in report.lecture_answers} == lec_o
    assert {x.id for x in report.topic_answers} == top_o
    assert {x.id for x in report.practice_topic_answers} == pr_top_o
    assert {x.id for x in report.practice_lecture_answers} == pr_lec_o
    assert cid in {x.id for x in report.topic_answers}
    assert "topic answer" in report.summary


def test_check_proposal_opt_in_include_impact(mini_repo: Path) -> None:
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"
    raw = yaml.safe_load(concepts_path.read_text(encoding="utf-8"))
    modified = copy.deepcopy(raw)
    target_cid = modified["concepts"][0]["id"]
    modified["concepts"][0]["description"] = "Sharper definition for staged check preview."
    new_text = yaml.safe_dump(modified, sort_keys=False, allow_unicode=True)

    proposal = TransactionProposal(
        capability="test.impact",
        writes={concepts_path: new_text},
        artifact_ids=(target_cid,),
    )
    ctx = OpContext(
        root=mini_repo,
        operation="test.impact",
        channel="operator",
        invocation="check",
        gateway=None,
    )

    default_rec = check_proposal(ctx, proposal)
    assert "impact" not in default_rec

    with_impact = check_proposal(ctx, proposal, include_impact=True)
    assert "impact" in with_impact
    impact = with_impact["impact"]
    assert isinstance(impact, dict)
    assert any(row["id"] == target_cid for row in impact["topic_answers"])
    assert "topic answer" in str(impact["summary"])


def test_reverse_impact_and_page_quoting_on_real_repo() -> None:
    repo = load_repo(REPO_ROOT)

    # Real slide deck with durable material_analysis notes on pp. 5-8, 9-13, 15-23
    pdf_target = "mathematics/probability-statistics/sad-ss26-lectures/lecture-slides/06_random_variables.pdf"
    r_all = what_rests_on(repo, pdf_target)
    assert r_all.target_kind == "material"
    assert pdf_target in r_all.resolved_materials
    note_ids_all = {x.id for x in r_all.explanations_and_notes}
    assert "note-06-random-variables-pp005-008" in note_ids_all
    assert "note-06-random-variables-pp009-013" in note_ids_all
    assert "note-06-random-variables-pp015-023" in note_ids_all

    # Page filter narrows to pp. 5-8 only!
    r_p58 = what_rests_on(repo, pdf_target, pages="5-8")
    note_ids_p58 = {x.id for x in r_p58.explanations_and_notes}
    assert "note-06-random-variables-pp005-008" in note_ids_p58
    assert "note-06-random-variables-pp009-013" not in note_ids_p58
    assert "note-06-random-variables-pp015-023" not in note_ids_p58
    assert "rest on 06_random_variables.pdf (pp. 5–8)" in r_p58.summary

    # SHA-256 prefix resolves the exact same PDF!
    r_sha = what_rests_on(repo, "90935b8261356000", pages="5-8")
    assert r_sha.target_kind == "material"
    assert r_sha.resolved_materials == r_p58.resolved_materials
    assert {x.id for x in r_sha.explanations_and_notes} == note_ids_p58

    # Concept target
    r_concept = what_rests_on(repo, "concept-bayes-theorem")
    assert r_concept.target_kind == "concept"
    assert len(r_concept.lecture_answers) >= 1
    assert len(r_concept.topic_answers) >= 1

    # Unknown target fails honestly
    r_unknown = what_rests_on(repo, "does-not-exist-anywhere-xyz.pdf")
    assert r_unknown.target_kind == "unknown"


def test_seal_envelope_preview_attaches_impact_and_apply_accepts_record(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """Preview writes impact into --check-out record; --guards-from --submit ignores it and commits."""
    repo = load_repo(mini_repo)
    cids = sorted(repo.concepts)
    sid = sorted(repo.sources)[0]
    payload_file = tmp_path / "payload.json"
    record_file = tmp_path / "check.json"
    payload = {
        "change": {
            "operations": [
                {
                    "action": "add",
                    "new": {
                        "from": cids[0],
                        "type": "motivates",
                        "to": cids[1],
                        "context": "Preview-to-apply impact round trip probe.",
                        "source": sid,
                        "origin": "pilot",
                    },
                }
            ]
        }
    }
    payload_file.write_text(json.dumps(payload), encoding="utf-8")

    preview = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "tools" / "seal_envelope.py"),
            "--root",
            str(mini_repo),
            "--capability",
            "concept.relations.change",
            "--payload",
            f"@{payload_file}",
            "--key",
            "h6-preview-apply-probe",
            "--channel",
            "operator",
            "--approval-kind",
            "operator-approval",
            "--guards",
            "auto",
            "--check-out",
            str(record_file),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert preview.returncode == 0, preview.stderr
    rec = json.loads(record_file.read_text(encoding="utf-8"))
    assert rec["ok"] is True
    assert "impact" in rec
    assert any(row["id"] == cids[0] for row in rec["impact"]["topic_answers"])

    apply = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "tools" / "seal_envelope.py"),
            "--root",
            str(mini_repo),
            "--capability",
            "concept.relations.change",
            "--payload",
            f"@{payload_file}",
            "--key",
            "h6-preview-apply-probe",
            "--channel",
            "operator",
            "--approval-kind",
            "operator-approval",
            "--guards-from",
            str(record_file),
            "--submit",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert apply.returncode == 0, apply.stderr
    after_rels = load_repo(mini_repo).relations
    assert any(
        r.get("from") == cids[0] and r.get("to") == cids[1] and r.get("type") == "motivates"
        for r in after_rels
    )


@pytest.mark.full_repo
def test_related_source_includes_rests_on() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "tools" / "los.py"),
            "--root",
            str(REPO_ROOT),
            "related",
            "source-mml",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert "rests_on" in data
    rests = data["rests_on"]
    assert rests["target_kind"] == "source"
    assert rests["counts"]["routes"] >= 1
    assert rests["counts"]["study_maps"] >= 1
    assert rests["counts"]["concepts"] >= 1
    assert rests["counts"]["relations"] >= 1
