"""Receipt-backed source topic revision (source.topics.revise / los source-topics-revise)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import yaml
from gateway_helpers import approved_v2_call, approved_v2_envelope, run_v2_capability
from repo_builders import _sliced_route, _sliced_unit, _valid_dossier, run_los, write_yaml

from learning_os.app.validation_service import collect
from learning_os.derive.material_synthesis import material_synthesis_freshness
from learning_os.store.loader import load_repo
from learning_os.store.receipt_chain import analyze_receipt_chain
from learning_os.store.transactions import artifact_revision

SEAL_TOOL = Path(__file__).resolve().parent.parent / "tools" / "seal_envelope.py"
LOS = Path(__file__).resolve().parent.parent / "tools" / "los.py"

EXTRA_THEMATIC_GROUPS = [
    {"id": "thematic-group-mathematics", "title": "Mathematics", "order": 1},
    {"id": "thematic-group-computer-science", "title": "Computer Science", "order": 2},
]

EXTRA_TOPICS = [
    {"id": "topic-probability", "title": "Probability", "domain": "thematic-group-mathematics"},
    {"id": "topic-statistics", "title": "Statistics", "domain": "thematic-group-mathematics"},
    {"id": "topic-algorithms", "title": "Algorithms", "domain": "thematic-group-computer-science"},
    {"id": "topic-distributed-systems", "title": "Distributed Systems", "domain": "thematic-group-computer-science"},
]


def _seed_topics_and_sources(root: Path) -> None:
    write_yaml(root / "curriculum" / "thematic-groups.yaml", {"thematic_groups": EXTRA_THEMATIC_GROUPS})
    write_yaml(root / "sources" / "topics.yaml", {"topics": EXTRA_TOPICS})
    (root / "sources" / "sources.yaml").write_text(
        yaml.safe_dump({"sources": []}, sort_keys=False), encoding="utf-8",
    )
    write_yaml(root / "sources" / "registry" / "math.yaml", {
        "sources": [
            {
                "id": "source-demo-book",
                "title": "Demo Book",
                "type": "book",
                "authors": ["A. Author"],
                "topics": ["topic-statistics", "topic-probability"],
                "evaluations": [{
                    "concepts": ["concept-expected-value"],
                    "roles": ["first-learning"],
                    "level": "introductory",
                    "strengths": ["clear intuition"],
                }],
            },
            {
                "id": "source-math-notes",
                "title": "Math Notes",
                "type": "paper",
                "authors": ["B. Writer"],
            },
        ]
    })
    write_yaml(root / "sources" / "registry" / "cs.yaml", {
        "sources": [
            {
                "id": "source-cs-systems",
                "title": "Distributed Systems",
                "type": "book",
                "authors": ["C. Systems"],
                "topics": ["topic-distributed-systems"],
            },
        ]
    })


def _check_topics(root: Path, records: list[dict[str, object]]) -> dict:
    proc = run_los(root, "source-topics-revise", "--record", json.dumps({"records": records}), "--check")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    return json.loads(proc.stdout)


def _apply_topics(
    root: Path,
    records: list[dict[str, object]],
    *,
    key: str,
    expected_diff_sha256: str | None = None,
    artifact_ids: list[str] | None = None,
):
    payload = {"records": records}
    if expected_diff_sha256 is None:
        checked = _check_topics(root, records)
        expected_diff_sha256 = checked["diff_sha256"]
        artifact_ids = checked["artifact_ids"]
    if artifact_ids is None:
        artifact_ids = sorted(str(r["id"]) for r in records)
    return approved_v2_call(
        root,
        capability="source.topics.revise",
        payload={"record": payload, "expected_diff_sha256": expected_diff_sha256},
        artifact_ids=artifact_ids,
        idempotency_key=key,
    )


def test_ordering_sorted_additions_delete_empty_and_field_isolation(mini_repo: Path) -> None:
    _seed_topics_and_sources(mini_repo)

    # Check reports before/after/added/removed + expected_snapshot + expected_revisions
    check_doc = _check_topics(mini_repo, [{
        "id": "source-demo-book",
        "add": ["topic-distributed-systems", "topic-algorithms"],
    }])
    assert check_doc["ok"] is True
    assert check_doc["check"] is True
    assert check_doc["expected_snapshot"].startswith("sha256:")
    assert check_doc["expected_revisions"] == {"source-demo-book": 0}
    assert check_doc["diff"][0]["before"] == ["topic-statistics", "topic-probability"]
    assert check_doc["diff"][0]["after"] == [
        "topic-statistics", "topic-probability", "topic-algorithms", "topic-distributed-systems",
    ]

    # Existing order preserved; additions appended lexicographically; intake/eval untouched
    before_source = yaml.safe_load((mini_repo / "sources/registry/math.yaml").read_text())["sources"][0]
    res = _apply_topics(mini_repo, [{
        "id": "source-demo-book",
        "add": ["topic-distributed-systems", "topic-algorithms"],
    }], key="topics-add-sorted")
    assert res.returncode == 0, res.stderr + res.stdout
    after_source = yaml.safe_load((mini_repo / "sources/registry/math.yaml").read_text())["sources"][0]
    assert after_source["topics"] == [
        "topic-statistics", "topic-probability", "topic-algorithms", "topic-distributed-systems",
    ]
    for field in ("id", "title", "type", "authors", "evaluations"):
        assert after_source[field] == before_source[field]

    # Removing all topics removes the 'topics' key (never writes topics: [])
    rem = _apply_topics(mini_repo, [{
        "id": "source-cs-systems",
        "remove": ["topic-distributed-systems"],
    }], key="topics-remove-all")
    assert rem.returncode == 0, rem.stderr + rem.stdout
    cs_after = yaml.safe_load((mini_repo / "sources/registry/cs.yaml").read_text())["sources"][0]
    assert "topics" not in cs_after
    _sigs, errors = collect(mini_repo)
    assert errors == []
    chain = analyze_receipt_chain(mini_repo)
    assert chain.active_chain_breaks == []
    assert chain.unbaselined_drift == []


def test_strict_delta_semantics_and_guard_refusals(mini_repo: Path) -> None:
    _seed_topics_and_sources(mini_repo)

    bad_cases = [
        # Adding already-assigned topic
        [{"id": "source-demo-book", "add": ["topic-probability"]}],
        # Removing unassigned topic
        [{"id": "source-demo-book", "remove": ["topic-algorithms"]}],
        # Adding & removing same topic
        [{"id": "source-math-notes", "add": ["topic-algorithms"], "remove": ["topic-algorithms"]}],
        # Duplicates in add / remove
        [{"id": "source-math-notes", "add": ["topic-algorithms", "topic-algorithms"]}],
        [{"id": "source-demo-book", "remove": ["topic-statistics", "topic-statistics"]}],
        # Unknown topic ID
        [{"id": "source-math-notes", "add": ["topic-does-not-exist"]}],
        # Empty/no-op row
        [{"id": "source-math-notes"}],
        [{"id": "source-math-notes", "add": [], "remove": []}],
        # Unknown source ID
        [{"id": "source-missing", "add": ["topic-probability"]}],
        # Unsupported field
        [{"id": "source-math-notes", "add": ["topic-probability"], "title": "Tamper"}],
        # Duplicate source in batch
        [
            {"id": "source-math-notes", "add": ["topic-probability"]},
            {"id": "source-math-notes", "add": ["topic-statistics"]},
        ],
    ]
    for records in bad_cases:
        proc = run_los(mini_repo, "source-topics-revise", "--record", json.dumps({"records": records}), "--check")
        assert proc.returncode != 0, records

    # Direct CLI apply refused
    direct = run_los(
        mini_repo, "source-topics-revise",
        "--record", json.dumps({"records": [{"id": "source-math-notes", "add": ["topic-probability"]}]}),
        "--approve",
    )
    assert direct.returncode != 0

    # Batch > 20 refused
    too_many = [{"id": "source-math-notes", "add": ["topic-probability"]} for _ in range(21)]
    assert run_los(mini_repo, "source-topics-revise", "--record", json.dumps({"records": too_many}), "--check").returncode != 0


def test_exact_replay_returns_original_receipt(mini_repo: Path) -> None:
    _seed_topics_and_sources(mini_repo)
    records = [{"id": "source-math-notes", "add": ["topic-probability"]}]
    diff_sha = _check_topics(mini_repo, records)["diff_sha256"]
    envelope = approved_v2_envelope(
        mini_repo,
        capability="source.topics.revise",
        payload={"record": {"records": records}, "expected_diff_sha256": diff_sha},
        artifact_ids=["source-math-notes"],
        idempotency_key="topics-replay",
    )
    r1 = run_v2_capability(mini_repo, envelope)
    r2 = run_v2_capability(mini_repo, envelope)
    assert r1.returncode == 0, r1.stderr + r1.stdout
    assert r2.returncode == 0, r2.stderr + r2.stdout
    assert json.loads(r1.stdout)["replayed"] is False
    assert json.loads(r2.stdout)["replayed"] is True
    assert json.loads(r2.stdout)["transaction_id"] == json.loads(r1.stdout)["transaction_id"]
    assert artifact_revision(mini_repo, "source-math-notes") == 1


def test_atomic_multi_partition_commit_and_failure_rollback(mini_repo: Path) -> None:
    _seed_topics_and_sources(mini_repo)
    math_before = (mini_repo / "sources/registry/math.yaml").read_bytes()
    cs_before = (mini_repo / "sources/registry/cs.yaml").read_bytes()

    # Valid change in math + invalid change in cs leaves BOTH partitions untouched
    bad_batch = [
        {"id": "source-math-notes", "add": ["topic-probability"]},
        {"id": "source-cs-systems", "add": ["topic-distributed-systems"]},  # already assigned
    ]
    bad = _apply_topics(
        mini_repo, bad_batch, key="multi-part-fail",
        expected_diff_sha256="sha256:" + "0" * 64,
        artifact_ids=["source-cs-systems", "source-math-notes"],
    )
    assert bad.returncode != 0
    assert (mini_repo / "sources/registry/math.yaml").read_bytes() == math_before
    assert (mini_repo / "sources/registry/cs.yaml").read_bytes() == cs_before

    # Valid batch across math + cs commits atomically in one receipt
    good_batch = [
        {"id": "source-math-notes", "add": ["topic-statistics"]},
        {"id": "source-cs-systems", "add": ["topic-algorithms"], "remove": ["topic-distributed-systems"]},
    ]
    good = _apply_topics(mini_repo, good_batch, key="multi-part-ok")
    assert good.returncode == 0, good.stderr + good.stdout
    assert artifact_revision(mini_repo, "source-math-notes") == 1
    assert artifact_revision(mini_repo, "source-cs-systems") == 1
    math_doc = yaml.safe_load((mini_repo / "sources/registry/math.yaml").read_text())
    cs_doc = yaml.safe_load((mini_repo / "sources/registry/cs.yaml").read_text())
    assert next(s for s in math_doc["sources"] if s["id"] == "source-math-notes")["topics"] == ["topic-statistics"]
    assert next(s for s in cs_doc["sources"] if s["id"] == "source-cs-systems")["topics"] == ["topic-algorithms"]

    # 20-source batch succeeds in one transaction
    batch_sources = [{"id": f"source-batch-{i:02d}", "title": f"Batch {i}", "type": "paper"} for i in range(1, 21)]
    write_yaml(mini_repo / "sources/registry/batch.yaml", {"sources": batch_sources})
    batch_ops = [{"id": f"source-batch-{i:02d}", "add": ["topic-probability"]} for i in range(1, 21)]
    ok_20 = _apply_topics(mini_repo, batch_ops, key="batch-20")
    assert ok_20.returncode == 0, ok_20.stderr + ok_20.stdout


def test_refuses_to_rewrite_a_non_canonical_partition(mini_repo: Path) -> None:
    _seed_topics_and_sources(mini_repo)
    cs_path = mini_repo / "sources/registry/cs.yaml"
    commented = "# curated by hand: keep this note\n" + cs_path.read_text(encoding="utf-8")
    cs_path.write_text(commented, encoding="utf-8")

    refused = run_los(
        mini_repo, "source-topics-revise",
        "--record", json.dumps({"records": [{"id": "source-cs-systems", "add": ["topic-algorithms"]}]}),
        "--check",
    )
    assert refused.returncode == 2, refused.stderr + refused.stdout
    assert "sources/registry/cs.yaml: not in canonical registry layout" in refused.stdout + refused.stderr
    assert cs_path.read_text(encoding="utf-8") == commented

    # A canonical partition beside it still revises, and the commented file stays byte-identical.
    res = _apply_topics(mini_repo, [{"id": "source-math-notes", "add": ["topic-probability"]}], key="canonical-ok")
    assert res.returncode == 0, res.stderr + res.stdout
    assert cs_path.read_text(encoding="utf-8") == commented


def test_crlf_partition_is_refused_not_normalized(mini_repo: Path) -> None:
    # read_text() would turn CRLF into LF, so the round-trip guard would pass
    # and the rewrite would silently change every line ending in the file.
    _seed_topics_and_sources(mini_repo)
    cs_path = mini_repo / "sources/registry/cs.yaml"
    crlf = cs_path.read_bytes().replace(b"\n", b"\r\n")
    cs_path.write_bytes(crlf)
    refused = run_los(
        mini_repo, "source-topics-revise",
        "--record", json.dumps({"records": [{"id": "source-cs-systems", "add": ["topic-algorithms"]}]}),
        "--check",
    )
    assert refused.returncode == 2, refused.stderr + refused.stdout
    assert "sources/registry/cs.yaml: not in canonical registry layout" in refused.stdout + refused.stderr
    assert cs_path.read_bytes() == crlf


def test_reviewed_sealing_and_concurrency_protection(mini_repo: Path, tmp_path: Path) -> None:
    _seed_topics_and_sources(mini_repo)
    records = [{"id": "source-math-notes", "add": ["topic-probability"]}]
    diff_sha = _check_topics(mini_repo, records)["diff_sha256"]
    check_out = tmp_path / "check.json"
    sealed_out = tmp_path / "sealed.json"

    seal_check = subprocess.run(
        [
            sys.executable, str(SEAL_TOOL),
            "--root", str(mini_repo),
            "--capability", "source.topics.revise",
            "--payload", json.dumps({"record": {"records": records}, "expected_diff_sha256": diff_sha}),
            "--key", "seal-review-1",
            "--guards", "auto",
            "--check-out", str(check_out),
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert seal_check.returncode == 0, seal_check.stderr + seal_check.stdout
    check_record = json.loads(check_out.read_text(encoding="utf-8"))
    assert "review" in check_record

    seal_from = subprocess.run(
        [
            sys.executable, str(SEAL_TOOL),
            "--root", str(mini_repo),
            "--guards-from", str(check_out),
            "--request-id", "req-seal-review-1",
            "--out", str(sealed_out),
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert seal_from.returncode == 0, seal_from.stderr + seal_from.stdout
    stale_envelope = json.loads(sealed_out.read_text(encoding="utf-8"))

    # Conflicting update mutates source-math-notes first
    conflict = _apply_topics(
        mini_repo, [{"id": "source-math-notes", "add": ["topic-statistics"]}],
        key="intervening-update",
    )
    assert conflict.returncode == 0, conflict.stderr + conflict.stdout

    # Original reviewed envelope is now stale (refused on diff/snapshot/revision)
    stale_run = run_v2_capability(mini_repo, stale_envelope)
    assert stale_run.returncode != 0


def test_material_synthesis_non_invalidation_regression(mini_repo: Path) -> None:
    write_yaml(mini_repo / "curriculum" / "thematic-groups.yaml", {"thematic_groups": EXTRA_THEMATIC_GROUPS})
    write_yaml(mini_repo / "sources" / "topics.yaml", {"topics": EXTRA_TOPICS})
    route = _sliced_route("route-expectation", "lecture-01.pdf#page=1")
    _sliced_unit(mini_repo, [route])
    dossier = _valid_dossier(mini_repo, route["id"], "lecture-01.pdf#page=1")
    dossier_path = mini_repo / "curriculum/modules/module-demo/units/unit-demo-l01/material-synthesis.yaml"
    write_yaml(dossier_path, dossier)
    dossier_bytes_before = dossier_path.read_bytes()

    repo_before = load_repo(mini_repo)
    assert material_synthesis_freshness(
        mini_repo, "unit-demo-l01", dossier, repo=repo_before,
    ) == {"status": "current", "reasons": []}

    # Classify source-demo-book topics via source.topics.revise
    res = _apply_topics(
        mini_repo,
        [{"id": "source-demo-book", "add": ["topic-statistics", "topic-probability"]}],
        key="synth-non-inval",
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert dossier_path.read_bytes() == dossier_bytes_before

    repo_after = load_repo(mini_repo)
    assert material_synthesis_freshness(
        mini_repo, "unit-demo-l01", dossier, repo=repo_after,
    ) == {"status": "current", "reasons": []}
    _sigs, errors = collect(mini_repo)
    assert errors == []
    chain = analyze_receipt_chain(mini_repo)
    assert chain.active_chain_breaks == []
    assert chain.unbaselined_drift == []
