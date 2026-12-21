"""Receipt-backed concept topic revision (concept.topics.revise / los concept-topics-revise)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import yaml
from gateway_helpers import approved_v2_call, approved_v2_envelope, run_v2_capability
from repo_builders import run_los, write_yaml

from learning_os.app.validation_service import collect
from learning_os.derive.projection.manifest import build_manifest
from learning_os.store.loader import load_repo
from learning_os.store.receipt_chain import analyze_receipt_chain
from learning_os.store.transactions import artifact_revision

SEAL_TOOL = Path(__file__).resolve().parent.parent / "tools" / "seal_envelope.py"

EXTRA_THEMATIC_GROUPS = [
    {"id": "thematic-group-mathematics", "title": "Mathematics", "order": 1},
    {"id": "thematic-group-machine-learning", "title": "Machine Learning", "order": 2},
]

EXTRA_TOPICS = [
    {"id": "topic-analysis-calculus", "title": "Analysis & Calculus", "domain": "thematic-group-mathematics"},
    {"id": "topic-probability", "title": "Probability", "domain": "thematic-group-mathematics"},
    {"id": "topic-deep-learning", "title": "Deep Learning", "domain": "thematic-group-machine-learning"},
    {"id": "topic-numerical-optimization", "title": "Numerical Optimization", "domain": "thematic-group-machine-learning"},
]

HAND_FORMATTED_CONCEPTS = """concepts:
  # ------------------------------------------------------------ mathematics
  - id: concept-expected-value
    label: Expected value
    aliases: [Erwartungswert, expectation]
    description: Probability-weighted average of a random variable.

  # ------------------------------------------------------------ calculus
  - id: concept-chain-rule
    label: Chain rule
    aliases: [Kettenregel]
    topics: [topic-analysis-calculus]

  # ------------------------------------------------------------ untagged tail
  - id: concept-variance
    label: Variance
    aliases: [Varianz]
"""


def _seed_topics_and_concepts(root: Path, *, partitioned: bool = False) -> None:
    write_yaml(root / "curriculum" / "thematic-groups.yaml", {"thematic_groups": EXTRA_THEMATIC_GROUPS})
    write_yaml(root / "sources" / "topics.yaml", {"topics": EXTRA_TOPICS})
    consolidated = root / "knowledge" / "concepts.yaml"
    if partitioned:
        if consolidated.exists():
            consolidated.unlink()
        part_dir = root / "knowledge" / "concepts"
        part_dir.mkdir(parents=True, exist_ok=True)
        write_yaml(part_dir / "concept-expected-value.yaml", {
            "concepts": [{
                "id": "concept-expected-value",
                "label": "Expected value",
                "aliases": ["Erwartungswert"],
            }],
        })
        write_yaml(part_dir / "concept-chain-rule.yaml", {
            "concepts": [{
                "id": "concept-chain-rule",
                "label": "Chain rule",
                "aliases": ["Kettenregel"],
                "topics": ["topic-analysis-calculus"],
            }],
        })
        write_yaml(part_dir / "concept-variance.yaml", {
            "concepts": [{
                "id": "concept-variance",
                "label": "Variance",
                "aliases": ["Varianz"],
            }],
        })
    else:
        consolidated.write_text(HAND_FORMATTED_CONCEPTS, encoding="utf-8")


def _check_topics(root: Path, records: list[dict[str, object]]) -> dict:
    proc = run_los(
        root, "concept-topics-revise",
        "--record", json.dumps({"records": records}),
        "--check",
    )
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
        artifact_ids = ["registry-concepts"]
    return approved_v2_call(
        root,
        capability="concept.topics.revise",
        payload={"record": payload, "expected_diff_sha256": expected_diff_sha256},
        artifact_ids=artifact_ids,
        idempotency_key=key,
    )


def test_preserves_comments_flow_lists_authored_order_and_deletes_empty(mini_repo: Path) -> None:
    _seed_topics_and_concepts(mini_repo)
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"

    # Add topics in explicit non-alphabetical order so topics[0] carries the primary topic.
    records = [
        {
            "id": "concept-expected-value",
            "add": ["topic-probability", "topic-analysis-calculus"],
        },
        {
            "id": "concept-chain-rule",
            "add": ["topic-numerical-optimization", "topic-deep-learning"],
        },
    ]
    check_doc = _check_topics(mini_repo, records)
    assert check_doc["ok"] is True
    assert check_doc["check"] is True
    assert check_doc["expected_snapshot"].startswith("sha256:")
    assert check_doc["expected_revisions"] == {"registry-concepts": 0}
    assert check_doc["paths"] == ["knowledge/concepts.yaml"]
    assert check_doc["diff"][0]["after"] == ["topic-probability", "topic-analysis-calculus"]
    assert check_doc["diff"][1]["after"] == [
        "topic-analysis-calculus",
        "topic-numerical-optimization",
        "topic-deep-learning",
    ]

    res = _apply_topics(mini_repo, records, key="concept-topics-add-1")
    assert res.returncode == 0, res.stderr + res.stdout
    assert json.loads(res.stdout)["result"]["revised"] == [
        "concept-expected-value",
        "concept-chain-rule",
    ]

    updated_raw = concepts_path.read_text(encoding="utf-8")
    # Section comments and untouched flow aliases stay verbatim.
    assert "# ------------------------------------------------------------ mathematics" in updated_raw
    assert "# ------------------------------------------------------------ calculus" in updated_raw
    assert "# ------------------------------------------------------------ untagged tail" in updated_raw
    assert "aliases: [Erwartungswert, expectation]" in updated_raw
    assert "aliases: [Kettenregel]" in updated_raw
    assert "aliases: [Varianz]" in updated_raw
    # Topics inserted before the following section comment, not after it.
    assert updated_raw.index("topic-probability") < updated_raw.index("# ---" + "-" * 57 + " calculus")

    parsed = {c["id"]: c for c in yaml.safe_load(updated_raw)["concepts"]}
    assert parsed["concept-expected-value"]["topics"] == [
        "topic-probability",
        "topic-analysis-calculus",
    ]
    assert parsed["concept-chain-rule"]["topics"] == [
        "topic-analysis-calculus",
        "topic-numerical-optimization",
        "topic-deep-learning",
    ]
    assert "topics" not in parsed["concept-variance"]

    # Projection emits topics in authored order and omits topics on unassigned concepts.
    manifest = build_manifest(load_repo(mini_repo), "2026-12-21")
    projected = {r["id"]: r for r in manifest["records"] if r["type"] == "concept"}
    assert projected["concept-expected-value"]["topics"] == [
        "topic-probability",
        "topic-analysis-calculus",
    ]
    assert projected["concept-chain-rule"]["topics"] == [
        "topic-analysis-calculus",
        "topic-numerical-optimization",
        "topic-deep-learning",
    ]
    assert "topics" not in projected["concept-variance"]

    # Removing all topics drops the 'topics' key (never writes topics: []).
    rem = _apply_topics(
        mini_repo,
        [{"id": "concept-expected-value", "remove": ["topic-probability", "topic-analysis-calculus"]}],
        key="concept-topics-clear-1",
    )
    assert rem.returncode == 0, rem.stderr + rem.stdout
    after_clear = concepts_path.read_text(encoding="utf-8")
    assert "# ------------------------------------------------------------ calculus" in after_clear
    assert "aliases: [Erwartungswert, expectation]" in after_clear
    parsed_after = {c["id"]: c for c in yaml.safe_load(after_clear)["concepts"]}
    assert "topics" not in parsed_after["concept-expected-value"]

    _sigs, errors = collect(mini_repo)
    assert errors == []
    chain = analyze_receipt_chain(mini_repo)
    assert chain.active_chain_breaks == []
    assert chain.unbaselined_drift == []


def test_partitioned_concept_files_atomic_commit_and_clear(mini_repo: Path) -> None:
    _seed_topics_and_concepts(mini_repo, partitioned=True)

    batch = [
        {"id": "concept-expected-value", "add": ["topic-probability"]},
        {
            "id": "concept-chain-rule",
            "add": ["topic-deep-learning"],
            "remove": ["topic-analysis-calculus"],
        },
    ]
    res = _apply_topics(mini_repo, batch, key="concept-topics-partitioned-1")
    assert res.returncode == 0, res.stderr + res.stdout
    assert artifact_revision(mini_repo, "registry-concepts") == 1

    ev = yaml.safe_load((mini_repo / "knowledge/concepts/concept-expected-value.yaml").read_text())
    cr = yaml.safe_load((mini_repo / "knowledge/concepts/concept-chain-rule.yaml").read_text())
    assert ev["concepts"][0]["topics"] == ["topic-probability"]
    assert cr["concepts"][0]["topics"] == ["topic-deep-learning"]

    _sigs, errors = collect(mini_repo)
    assert errors == []


def test_strict_delta_semantics_and_guard_refusals(mini_repo: Path) -> None:
    _seed_topics_and_concepts(mini_repo)

    bad_cases = [
        # Adding already-assigned topic
        [{"id": "concept-chain-rule", "add": ["topic-analysis-calculus"]}],
        # Removing unassigned topic
        [{"id": "concept-expected-value", "remove": ["topic-probability"]}],
        # Adding & removing same topic
        [{"id": "concept-expected-value", "add": ["topic-probability"], "remove": ["topic-probability"]}],
        # Duplicates in add / remove
        [{"id": "concept-expected-value", "add": ["topic-probability", "topic-probability"]}],
        [{"id": "concept-chain-rule", "remove": ["topic-analysis-calculus", "topic-analysis-calculus"]}],
        # Unknown topic ID
        [{"id": "concept-expected-value", "add": ["topic-nonexistent"]}],
        # Empty/no-op row
        [{"id": "concept-expected-value"}],
        [{"id": "concept-expected-value", "add": [], "remove": []}],
        # Unknown concept ID
        [{"id": "concept-missing", "add": ["topic-probability"]}],
        # Bad concept ID syntax
        [{"id": "not-a-concept", "add": ["topic-probability"]}],
        # Unsupported field
        [{"id": "concept-expected-value", "add": ["topic-probability"], "label": "Tamper"}],
        # Duplicate concept in batch
        [
            {"id": "concept-expected-value", "add": ["topic-probability"]},
            {"id": "concept-expected-value", "add": ["topic-deep-learning"]},
        ],
    ]
    for records in bad_cases:
        proc = run_los(
            mini_repo, "concept-topics-revise",
            "--record", json.dumps({"records": records}),
            "--check",
        )
        assert proc.returncode != 0, records

    # Direct CLI apply refused
    direct = run_los(
        mini_repo, "concept-topics-revise",
        "--record", json.dumps({"records": [{"id": "concept-expected-value", "add": ["topic-probability"]}]}),
        "--approve",
    )
    assert direct.returncode != 0

    # Batch > 20 refused
    too_many = [{"id": "concept-expected-value", "add": ["topic-probability"]} for _ in range(21)]
    assert run_los(
        mini_repo, "concept-topics-revise",
        "--record", json.dumps({"records": too_many}),
        "--check",
    ).returncode != 0


def test_crlf_and_flow_style_concept_mappings_refused(mini_repo: Path) -> None:
    _seed_topics_and_concepts(mini_repo)
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"

    crlf = concepts_path.read_bytes().replace(b"\n", b"\r\n")
    concepts_path.write_bytes(crlf)
    refused = run_los(
        mini_repo, "concept-topics-revise",
        "--record", json.dumps({"records": [{"id": "concept-expected-value", "add": ["topic-probability"]}]}),
        "--check",
    )
    assert refused.returncode == 2
    assert "CR or CRLF" in refused.stdout + refused.stderr
    assert concepts_path.read_bytes() == crlf

    flow_doc = "concepts:\n  - {id: concept-expected-value, label: Expected value}\n"
    concepts_path.write_text(flow_doc, encoding="utf-8")
    refused_flow = run_los(
        mini_repo, "concept-topics-revise",
        "--record", json.dumps({"records": [{"id": "concept-expected-value", "add": ["topic-probability"]}]}),
        "--check",
    )
    assert refused_flow.returncode == 2
    assert "block YAML mapping" in refused_flow.stdout + refused_flow.stderr
    assert concepts_path.read_text(encoding="utf-8") == flow_doc


def test_validator_rejects_unknown_concept_topic_id(mini_repo: Path) -> None:
    _seed_topics_and_concepts(mini_repo)
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"
    concepts_path.write_text(
        concepts_path.read_text(encoding="utf-8")
        + "    topics:\n    - topic-not-in-vocabulary\n",
        encoding="utf-8",
    )
    _sigs, errors = collect(mini_repo)
    assert any("REF-TOPIC" in err and "concept-variance" in err for err in errors), errors


def test_exact_replay_and_reviewed_sealing_concurrency(mini_repo: Path, tmp_path: Path) -> None:
    _seed_topics_and_concepts(mini_repo)
    records = [{"id": "concept-expected-value", "add": ["topic-probability"]}]
    diff_sha = _check_topics(mini_repo, records)["diff_sha256"]

    envelope = approved_v2_envelope(
        mini_repo,
        capability="concept.topics.revise",
        payload={"record": {"records": records}, "expected_diff_sha256": diff_sha},
        artifact_ids=["registry-concepts"],
        idempotency_key="concept-topics-replay",
    )
    r1 = run_v2_capability(mini_repo, envelope)
    r2 = run_v2_capability(mini_repo, envelope)
    assert r1.returncode == 0, r1.stderr + r1.stdout
    assert r2.returncode == 0, r2.stderr + r2.stdout
    assert json.loads(r1.stdout)["replayed"] is False
    assert json.loads(r2.stdout)["replayed"] is True
    assert json.loads(r2.stdout)["transaction_id"] == json.loads(r1.stdout)["transaction_id"]
    assert artifact_revision(mini_repo, "registry-concepts") == 1

    # Reviewed sealing check-out -> intervening update -> stale apply refused.
    records2 = [{"id": "concept-variance", "add": ["topic-probability"]}]
    diff_sha2 = _check_topics(mini_repo, records2)["diff_sha256"]
    check_out = tmp_path / "check.json"
    sealed_out = tmp_path / "sealed.json"

    seal_check = subprocess.run(
        [
            sys.executable, str(SEAL_TOOL),
            "--root", str(mini_repo),
            "--capability", "concept.topics.revise",
            "--payload", json.dumps({"record": {"records": records2}, "expected_diff_sha256": diff_sha2}),
            "--key", "seal-concept-review-1",
            "--guards", "auto",
            "--check-out", str(check_out),
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert seal_check.returncode == 0, seal_check.stderr + seal_check.stdout
    assert "review" in json.loads(check_out.read_text(encoding="utf-8"))

    seal_from = subprocess.run(
        [
            sys.executable, str(SEAL_TOOL),
            "--root", str(mini_repo),
            "--guards-from", str(check_out),
            "--request-id", "req-seal-concept-1",
            "--out", str(sealed_out),
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert seal_from.returncode == 0, seal_from.stderr + seal_from.stdout
    stale_envelope = json.loads(sealed_out.read_text(encoding="utf-8"))

    intervening = _apply_topics(
        mini_repo,
        [{"id": "concept-variance", "add": ["topic-analysis-calculus"]}],
        key="intervening-concept-update",
    )
    assert intervening.returncode == 0, intervening.stderr + intervening.stdout

    stale_run = run_v2_capability(mini_repo, stale_envelope)
    assert stale_run.returncode != 0


def test_c1_atomic_primary_topic_promotion_and_validation(mini_repo: Path) -> None:
    """C1: primary topic order can be revised atomically without dropping memberships."""
    _seed_topics_and_concepts(mini_repo)
    first = _apply_topics(
        mini_repo,
        [{
            "id": "concept-expected-value",
            "add": ["topic-analysis-calculus", "topic-probability", "topic-deep-learning"],
        }],
        key="c1-seed-order",
    )
    assert first.returncode == 0, first.stderr + first.stdout

    # Promote secondary topic to primary in one atomic transaction.
    promote = _apply_topics(
        mini_repo,
        [{"id": "concept-expected-value", "primary": "topic-deep-learning"}],
        key="c1-promote-primary",
    )
    assert promote.returncode == 0, promote.stderr + promote.stdout
    doc = yaml.safe_load((mini_repo / "knowledge" / "concepts.yaml").read_text(encoding="utf-8"))
    by_id = {c["id"]: c for c in doc["concepts"]}
    assert by_id["concept-expected-value"]["topics"] == [
        "topic-deep-learning",
        "topic-analysis-calculus",
        "topic-probability",
    ]

    # Refusals: promoting already-primary (no-op), unassigned topic, or removed topic.
    noop = run_los(
        mini_repo, "concept-topics-revise",
        "--record", json.dumps({"records": [{"id": "concept-expected-value", "primary": "topic-deep-learning"}]}),
        "--check",
    )
    assert noop.returncode == 2
    assert "already the primary topic" in noop.stdout + noop.stderr

    removed_primary = run_los(
        mini_repo, "concept-topics-revise",
        "--record", json.dumps({"records": [{
            "id": "concept-expected-value",
            "remove": ["topic-probability"],
            "primary": "topic-probability",
        }]}),
        "--check",
    )
    assert removed_primary.returncode == 2
    assert "resulting topic memberships" in removed_primary.stdout + removed_primary.stderr

    empty_primary = run_los(
        mini_repo, "concept-topics-revise",
        "--record", json.dumps({"records": [{"id": "concept-expected-value", "primary": ""}]}),
        "--check",
    )
    assert empty_primary.returncode == 2
    assert "non-empty topic id" in empty_primary.stdout + empty_primary.stderr


def test_c2_commented_topics_block_is_refused_fail_closed(mini_repo: Path) -> None:
    """C2: future rewrites refuse annotated `topics:` blocks instead of silently dropping comments."""
    _seed_topics_and_concepts(mini_repo)
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"
    annotated = (
        "# Top-level header comment stays intact\n"
        "concepts:\n"
        "  - id: concept-expected-value\n"
        "    label: Expected value\n"
        "    aliases: [Erwartungswert]\n"
        "    topics: # authored rationale comment\n"
        "      - topic-probability # core grounding\n"
        "  - id: concept-variance\n"
        "    label: Variance\n"
        "    aliases: [Varianz]\n"
    )
    concepts_path.write_text(annotated, encoding="utf-8")

    # Editing the annotated concept's topics refuses fail-closed and leaves bytes untouched.
    refused = run_los(
        mini_repo, "concept-topics-revise",
        "--record", json.dumps({"records": [{"id": "concept-expected-value", "add": ["topic-deep-learning"]}]}),
        "--check",
    )
    assert refused.returncode == 2
    assert "comments inside its 'topics' block" in refused.stdout + refused.stderr
    assert concepts_path.read_text(encoding="utf-8") == annotated

    # Editing an adjacent unannotated concept succeeds and preserves the other concept's comments verbatim.
    ok = _apply_topics(
        mini_repo,
        [{"id": "concept-variance", "add": ["topic-probability"]}],
        key="c2-adjacent-unannotated",
    )
    assert ok.returncode == 0, ok.stderr + ok.stdout
    after = concepts_path.read_text(encoding="utf-8")
    assert "# Top-level header comment stays intact" in after
    assert "topics: # authored rationale comment" in after
    assert "- topic-probability # core grounding" in after



def test_c2r_first_key_topics_comment_refused_fail_closed(mini_repo: Path) -> None:
    """C2-R: first-key `topics:` deletion must inspect its full edit span for comments."""
    _seed_topics_and_concepts(mini_repo)
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"
    annotated = (
        "concepts:\n"
        "  - topics:\n"
        "      - topic-probability\n"
        "    # Preserve this comment about the concept identity\n"
        "    id: concept-example\n"
        "    label: Example\n"
    )
    concepts_path.write_text(annotated, encoding="utf-8")
    receipts_dir = mini_repo / "operations" / "transactions"
    receipts_before = sorted(p.name for p in receipts_dir.iterdir()) if receipts_dir.exists() else []

    refused = run_los(
        mini_repo, "concept-topics-revise",
        "--record", json.dumps({"records": [{"id": "concept-example", "remove": ["topic-probability"]}]}),
        "--check",
    )
    assert refused.returncode == 2
    assert "comments inside its 'topics' block" in refused.stdout + refused.stderr
    assert concepts_path.read_text(encoding="utf-8") == annotated
    receipts_after = sorted(p.name for p in receipts_dir.iterdir()) if receipts_dir.exists() else []
    assert receipts_after == receipts_before


def test_c2r_first_key_unannotated_final_topic_removal_succeeds(mini_repo: Path) -> None:
    """C2-R positive control: first-key `topics:` without comments is removed cleanly."""
    _seed_topics_and_concepts(mini_repo)
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"
    plain = (
        "concepts:\n"
        "  - topics:\n"
        "      - topic-probability\n"
        "    id: concept-expected-value\n"
        "    label: Expected value\n"
        "    aliases: [Erwartungswert, expectation]\n"
        "    description: Probability-weighted average of a random variable.\n"
        "  - id: concept-chain-rule\n"
        "    label: Chain rule\n"
        "    aliases: [Kettenregel]\n"
        "    # Unrelated concept comment stays intact\n"
        "    topics: [topic-analysis-calculus]\n"
        "  - id: concept-variance\n"
        "    label: Variance\n"
        "    aliases: [Varianz]\n"
    )
    concepts_path.write_text(plain, encoding="utf-8")

    ok = _apply_topics(
        mini_repo,
        [{"id": "concept-expected-value", "remove": ["topic-probability"]}],
        key="c2r-first-key-unannotated",
    )
    assert ok.returncode == 0, ok.stderr + ok.stdout
    after = concepts_path.read_text(encoding="utf-8")
    assert "topics:" not in after.split("concept-chain-rule")[0]
    assert "  - id: concept-expected-value\n    label: Expected value\n" in after
    assert "# Unrelated concept comment stays intact" in after
    assert yaml.safe_load(after)["concepts"] == [
        {
            "id": "concept-expected-value",
            "label": "Expected value",
            "aliases": ["Erwartungswert", "expectation"],
            "description": "Probability-weighted average of a random variable.",
        },
        {
            "id": "concept-chain-rule",
            "label": "Chain rule",
            "aliases": ["Kettenregel"],
            "topics": ["topic-analysis-calculus"],
        },
        {
            "id": "concept-variance",
            "label": "Variance",
            "aliases": ["Varianz"],
        },
    ]
