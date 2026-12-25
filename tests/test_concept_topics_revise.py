"""Receipt-backed concept topic revision (concept.topics.revise / los concept-topics-revise)."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import yaml
from gateway_helpers import approved_v2_call, approved_v2_envelope, run_v2_capability
from repo_builders import (
    PRACTICE_BANK_SOLUTION,
    practice_base_record,
    practice_binding,
    practice_note,
    record_practice_verification,
    rich_fixture,
    run_los,
    write_yaml,
)

from learning_os.app.projection_readiness import observe as observe_projection
from learning_os.app.validation_service import collect
from learning_os.derive.projection import generate_all
from learning_os.derive.projection.atlas_boards import (
    _build_context,
    _concept_domains,
    _global_layout_domain,
)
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
        [{"id": "concept-expected-value", "add": ["topic-probability"], "deprecated": True}],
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


# ---------------------------------------------------------------------------
# Cross-subsystem noninterference witness for concept topic revisions.
#
# Architecture-consolidation campaign, Phase 0. A topic revision edits the
# ordered `topics` of one concept and nothing else. This witness observes a
# whole synthetic world before and after such a revision and passes only if
# nothing changed except a short, explicit list. Later phases refactor the code
# that produces these outputs. This witness is what proves that they changed
# none of them.
#
# The world is observed as it lies on disk and as a fresh build with a fixed
# generation time gives it. On disk the witness reads the canonical files, the
# materials, the contracts, every file published under `generated/` and every
# file under `operations/`. A published file is also compared with the fresh
# build, so a transaction that published a stale or damaged file fails the
# witness even where that file was allowed to change.
#
# Structures are compared as wholes, never as flattened lists of values. A
# value that disappears, an empty container that appears and a value that
# changes its type are therefore all differences.
#
# Phase 3 (Track 3-II) will deliberately let topics take part in domain-board
# membership and in the initial global grouping. That phase updates the two
# observations marked "ADR-025 baseline" below and the assertion that covers
# them. Nothing else in this section changes.
# ---------------------------------------------------------------------------

#: Fixed, so that the bytes of a fresh build cannot depend on the time of the run.
NI_AT = "2026-01-01T00:00:00+00:00"
NI_CID = "concept-expected-value"
NI_TOPIC_PRIMARY = "topic-analysis-calculus"
NI_TOPIC_SECONDARY = "topic-deep-learning"
NI_TOPIC_EXTRA = "topic-numerical-optimization"
NI_OTHER_TOPICED = "concept-chain-rule"
NI_MODULE = "module-demo"
NI_UNIT = "unit-demo-l01"
NI_STAGE = "stage-demo"
NI_NODE = "knowledge-demo-expectation"
NI_SOURCE = "source-demo-book"

NI_CONCEPTS = "knowledge/concepts.yaml"
NI_TRACE_LOG = "operations/diagnostics/traces.jsonl"
NI_IDEMPOTENCY = "operations/transactions/idempotency.yaml"
NI_REVISIONS = "operations/transactions/revisions.yaml"
NI_REGISTRY = "registry-concepts"
NI_GHOST_RECEIPT = "operations/transactions/transaction-20000101-000000-000.yaml"

#: Generated files a committed revision may change. The manifest and backlinks
#: are compared with only the values below left out. The identity file is
#: compared with its three values left out and is checked against the manifest
#: published beside it.
NI_ALLOWED_OUTPUTS = frozenset({"manifest.json", "manifest.identity.json", "backlinks.json"})
#: Values in the manifest that a committed revision must change, besides the topics.
NI_MANIFEST_VALUES = (
    ("_generated", "snapshot_id"),
    ("_generated", "source_fingerprint"),
    ("artifact_revisions", NI_REGISTRY),
)
NI_BACKLINKS_VALUES = (("_generated", "snapshot_id"),)
#: Values in the identity file that follow from the manifest and from the ledgers.
NI_IDENTITY_VALUES = (("manifest_sha256",), ("operations_digest",), ("snapshot_id",))
#: Files under `operations/` that a committed revision may change besides adding its receipt.
NI_LEDGERS = frozenset({NI_TRACE_LOG, NI_IDEMPOTENCY, NI_REVISIONS})
#: A published body whose wording depends on the time of the build, not only on
#: its stamp. `reading-room.md` says whether a registration window has closed.
NI_TIME_DEPENDENT_OUTPUTS = frozenset({"reading-room.md"})
#: Top-level entries of a world that are not canonical data.
NI_NOT_CANONICAL = frozenset({".git", "generated", "operations", "system"})


def _ni_world(root: Path) -> None:
    """One concept with two topics, inside every subsystem that must not react.

    The concept has two linked notes that cite a source, a verified practice
    item and an active incoming relation. It belongs to a module through a
    unit, a stage and a knowledge node. Its domain-board membership comes from
    its module and from its notes' folder, so it does not depend on its topics.
    """
    rich_fixture(root)
    _seed_topics_and_concepts(root)
    module_path = root / "curriculum/modules/module-demo/module.yaml"
    module = yaml.safe_load(module_path.read_text(encoding="utf-8"))
    module["thematic_group_ids"] = ["thematic-group-mathematics"]
    write_yaml(module_path, module)
    # The shared fixture links the concept to a knowledge node but not to the
    # stage that teaches it.
    study_map_path = root / "curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml"
    study_map = yaml.safe_load(study_map_path.read_text(encoding="utf-8"))
    study_map["stages"][0]["concepts"] = [NI_CID]
    write_yaml(study_map_path, study_map)
    practice_note(root, "note-practice-bank", "exercise-bank", PRACTICE_BANK_SOLUTION)
    recorded = record_practice_verification(root, practice_base_record(practice_binding(root)), "ni-practice")
    assert recorded.returncode == 0, recorded.stderr + recorded.stdout
    seeded = _apply_topics(
        root, [{"id": NI_CID, "add": [NI_TOPIC_PRIMARY, NI_TOPIC_SECONDARY]}], key="ni-seed",
    )
    assert seeded.returncode == 0, seeded.stderr + seeded.stdout


def _ni_envelope(root: Path, records: list[dict[str, object]], key: str) -> dict:
    """An approved envelope for a topic revision, sealed against the state its reviewer saw."""
    return approved_v2_envelope(
        root,
        capability="concept.topics.revise",
        payload={"record": {"records": records}, "expected_diff_sha256": _check_topics(root, records)["diff_sha256"]},
        artifact_ids=["registry-concepts"],
        idempotency_key=key,
    )


def _ni_canon(value: object) -> str:
    """One text for one structure. Only the order of keys is left out of it."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=repr)


def _ni_same(first: object, second: object) -> bool:
    return _ni_canon(first) == _ni_canon(second)


def _ni_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ni_without(value: object, *paths: tuple) -> object:
    """A copy of ``value`` without the value at each path. Every path must exist."""
    kept = copy.deepcopy(value)
    for path in paths:
        parent = kept
        for key in path[:-1]:
            parent = parent[key]
        del parent[path[-1]]
    return kept


def _ni_record(manifest: dict, record_id: str) -> dict:
    """The one manifest record with this id."""
    [record] = [record for record in manifest["records"] if record["id"] == record_id]
    return record


def _ni_manifest_rest(manifest: dict, *, committed: bool) -> dict:
    """The manifest without the values a committed topic revision must change.

    Without a commit nothing is left out.
    """
    rest = copy.deepcopy(manifest)
    if not committed:
        return rest
    for record in rest["records"]:
        if record["id"] == NI_CID:
            record.pop("topics", None)
    return _ni_without(rest, *NI_MANIFEST_VALUES)


def _ni_form(name: str, text: str, stamp: str | None = None) -> str:
    """A file body in the form in which its kind is compared.

    A JSON body is compared as a structure and every other body as text. With
    ``stamp``, the generation stamp of a published body is replaced by the
    fixed one, so that a published file can be compared with a fresh build.
    """
    if not name.endswith(".json"):
        return text if stamp is None else text.replace(stamp, NI_AT)
    body = json.loads(text)
    generated = body.get("_generated")
    if stamp is not None and isinstance(generated, dict) and generated.get("generated_at") == stamp:
        generated["generated_at"] = NI_AT
    return _ni_canon(body)


def _ni_tree_digests(base: Path) -> dict[str, str]:
    """The digest of every file under ``base``, by path from ``base``."""
    return {
        path.relative_to(base).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(base.rglob("*")) if path.is_file()
    }


def _ni_observe(root: Path) -> dict:
    """Everything the witness watches: the world as it lies on disk, and a fresh build of it."""
    repo = load_repo(root)
    outputs = generate_all(repo, generated_at=NI_AT)
    manifest = json.loads(outputs["manifest.json"])
    context = _build_context(repo, manifest["indexes"].get("module_to_concepts", {}))
    concept = repo.concepts[NI_CID]
    generated, operations = root / "generated", root / "operations"
    from learning_os.store.contracts.tree_contract import generated_keep_directories

    keep_dirs = generated_keep_directories()
    published = {
        rel: digest
        for rel, digest in _ni_tree_digests(generated).items()
        if rel.split("/", 1)[0] not in keep_dirs
    }
    # The stamp a transaction gave the files it published. A fresh build uses NI_AT.
    stamp = json.loads((generated / "manifest.json").read_text(encoding="utf-8"))["_generated"]["generated_at"]
    assert isinstance(stamp, str) and stamp, "the published manifest carries no generation stamp"
    operation_files = _ni_tree_digests(operations)

    def ledger(name: str, key: str | None = None) -> dict:
        """One part of a ledger file, or its whole parsed document when ``key`` is None."""
        path = operations / name
        if not path.is_file():
            return {}
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return document if key is None else document.get(key) or {}

    materials = root.parent / "materials"
    practice_index = root / "knowledge/practice-index.yaml"
    return {
        "fresh": {name: _ni_digest(text) for name, text in sorted(outputs.items())},
        "fresh_form": {name: _ni_digest(_ni_form(name, text)) for name, text in sorted(outputs.items())},
        "published": published,
        "published_as_fresh": {
            name: _ni_digest(_ni_form(name, (generated / name).read_text(encoding="utf-8"), stamp))
            for name in sorted(published)
        },
        "published_identity": json.loads((generated / "manifest.identity.json").read_text(encoding="utf-8")),
        # What production asks before it serves the published manifest.
        "ready": observe_projection(root),
        "manifest": manifest,
        "backlinks": json.loads(outputs["backlinks.json"]),
        "identity": json.loads(outputs["manifest.identity.json"]),
        "canonical": {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*"))
            if path.is_file() and path.relative_to(root).parts[0] not in NI_NOT_CANONICAL
        },
        "materials": _ni_tree_digests(materials) if materials.is_dir() else {},
        "system": _ni_digest(_ni_canon(_ni_tree_digests(root / "system"))),
        "operations": {
            "files": {"operations/" + rel: digest for rel, digest in operation_files.items()},
            "receipts": {
                "operations/" + rel: yaml.safe_load((operations / rel).read_text(encoding="utf-8"))
                for rel in sorted(operation_files) if rel.startswith("transactions/transaction-")
            },
            "idempotency": ledger("transactions/idempotency.yaml", "entries"),
            "revisions": ledger("transactions/revisions.yaml", "revisions"),
            # The whole parsed documents. A ledger may change in one part only.
            "idempotency_document": ledger("transactions/idempotency.yaml"),
            "revisions_document": ledger("transactions/revisions.yaml"),
            "trace_log": (operations / "diagnostics/traces.jsonl").read_bytes(),
        },
        "practice": (yaml.safe_load(practice_index.read_text(encoding="utf-8")) or {}).get("items") or [],
        "concept": {key: value for key, value in concept.items() if key != "topics"},
        "topics": list(concept.get("topics") or []),
        # ADR-025 baseline: topics take no part in domain-board membership.
        "domains": {
            cid: sorted(_concept_domains(cid, rec, context)) for cid, rec in sorted(repo.concepts.items())
        },
        # ADR-025 baseline: topics take no part in the initial global grouping.
        "global_group": {
            cid: _global_layout_domain(cid, rec, context) for cid, rec in sorted(repo.concepts.items())
        },
    }


def _ni_changed_paths(first: object, second: object, path: str = "") -> Iterator[str]:
    """Where two structures differ, as paths. Used to name the values behind a difference."""
    if isinstance(first, dict) and isinstance(second, dict):
        for key in sorted(set(first) | set(second), key=str):
            if key not in first or key not in second:
                yield f"{path}/{key}"
            else:
                yield from _ni_changed_paths(first[key], second[key], f"{path}/{key}")
    elif isinstance(first, list) and isinstance(second, list):
        if len(first) != len(second):
            yield f"{path}/[{min(len(first), len(second))}]"
            return
        for index, (left, right) in enumerate(zip(first, second, strict=True)):
            yield from _ni_changed_paths(left, right, f"{path}/[{index}]")
    elif not _ni_same(first, second):
        yield path or "/"


def _ni_part(problem: str, first: object, second: object) -> str:
    """``problem``, followed by the paths at which two containers differ."""
    if isinstance(first, dict) and isinstance(second, dict) or isinstance(first, list) and isinstance(second, list):
        paths = sorted(set(_ni_changed_paths(first, second)))
        if paths:
            return f"{problem}: {', '.join(paths)}"
    return problem


def _ni_publication_problems(observation: dict) -> list[str]:
    """Whether the files published under `generated/` are the projection of the state on disk."""
    problems: list[str] = []
    published, fresh = observation["published"], observation["fresh"]
    if sorted(published) != sorted(fresh):
        problems.append("generated/: the published files are not the files of a fresh build")
    for name in sorted(set(published) & set(fresh)):
        # The identity file is checked through the readiness check and through
        # its own digest of the manifest. A body whose wording depends on the
        # time of the build is compared only with its earlier published self.
        if name == "manifest.identity.json" or name in NI_TIME_DEPENDENT_OUTPUTS:
            continue
        if observation["published_as_fresh"][name] != observation["fresh_form"][name]:
            problems.append(
                f"generated/{name}: the published body is not what the generator gives for this state")
    identity = observation["published_identity"]
    if identity.get("manifest_sha256") != "sha256:" + published.get("manifest.json", ""):
        problems.append("generated/manifest.identity.json: it does not pin the manifest published beside it")
    ready = observation["ready"]
    if ready.get("published") is not True or ready.get("reason") != "ready":
        problems.append(f"generated/: the published projection is not current ({ready.get('reason')})")
    elif ready.get("snapshot_id") != observation["manifest"]["_generated"]["snapshot_id"]:
        problems.append("generated/: the published projection describes another state")
    return problems


def _ni_operations_problems(before: dict, after: dict, revision: dict | None) -> list[str]:
    """What changed under `operations/` that the call made in between had no reason to change.

    ``before`` and ``after`` are whole observations.

    ``revision`` is the result of that call when it committed. A committed
    revision adds exactly its own receipt and its own entry in the idempotency
    ledger, raises the concept registry's revision by one and appends lines to
    the trace log. A call that replayed, or that was refused, has no
    ``revision``. It may append lines to the trace log, which is its audit
    trail, and change nothing else.
    """
    problems: list[str] = []
    old, new = before["operations"], after["operations"]
    old_files, new_files = old["files"], new["files"]
    added = sorted(set(new_files) - set(old_files))
    removed = sorted(set(old_files) - set(new_files))
    if removed:
        problems.append(f"operations/: removed {', '.join(removed)}")
    if revision is None:
        if added:
            problems.append(f"operations/: written without a commit: {', '.join(added)}")
    elif added != [revision["receipt_path"]]:
        problems.append(
            f"operations/: the revision added {added or 'no file'} instead of exactly its own receipt")
    changed = [rel for rel in sorted(set(old_files) & set(new_files)) if old_files[rel] != new_files[rel]]
    # A call that did not commit may append to the trace log. It may change no other file
    # under `operations/`, so it leaves both ledgers as they were, byte for byte.
    ledgers = NI_LEDGERS if revision is not None else {NI_TRACE_LOG}
    unexpected = [rel for rel in changed if rel not in ledgers]
    if unexpected:
        problems.append(f"operations/: changed {', '.join(unexpected)}")
    if not new["trace_log"].startswith(old["trace_log"]):
        problems.append(f"{NI_TRACE_LOG}: rewritten instead of appended to")

    old_entries, new_entries = old["idempotency"], new["idempotency"]
    moved = sorted(key for key in old_entries if not _ni_same(old_entries[key], new_entries.get(key)))
    if moved:
        problems.append(f"{NI_IDEMPOTENCY}: changed the entries {', '.join(moved)}")
    added_keys = sorted(set(new_entries) - set(old_entries))
    if revision is None:
        if added_keys:
            problems.append(f"{NI_IDEMPOTENCY}: written without a commit: {', '.join(added_keys)}")
    else:
        receipt = new["receipts"].get(revision["receipt_path"]) or {}
        key = (receipt.get("request") or {}).get("idempotency_key")
        if added_keys != [key]:
            problems.append(
                f"{NI_IDEMPOTENCY}: the revision added {added_keys or 'no entry'} instead of exactly its own")
        elif (new_entries[key].get("transaction_id") != revision["transaction_id"]
              or new_entries[key].get("receipt_path") != revision["receipt_path"]):
            problems.append(f"{NI_IDEMPOTENCY}: the entry {key} names another transaction")

    expected = dict(old["revisions"])
    if revision is not None:
        expected[NI_REGISTRY] = expected.get(NI_REGISTRY, 0) + 1
    if not _ni_same(expected, new["revisions"]):
        problems.append(_ni_part(NI_REVISIONS, expected, new["revisions"]))

    # Each ledger is one document. Its entries and its counters are compared above,
    # with the one change a committed revision may make. Nothing else may differ.
    for rel, key, part in ((NI_IDEMPOTENCY, "idempotency_document", "entries"),
                           (NI_REVISIONS, "revisions_document", "revisions")):
        rests = [{name: value for name, value in side[key].items() if name != part} for side in (old, new)]
        if not _ni_same(*rests):
            problems.append(_ni_part(f"{rel}: changed outside {part}", *rests))

    if revision is not None:
        receipt = new["receipts"].get(revision["receipt_path"]) or {}
        if (receipt.get("id"), receipt.get("status"), receipt.get("capability")) != (
                revision["transaction_id"], "committed", "concept.topics.revise"):
            problems.append(f"{revision['receipt_path']}: not the committed receipt of this revision")
        if receipt.get("snapshot_after") != revision["snapshot_after"]:
            problems.append(f"{revision['receipt_path']}: it names another snapshot after the revision")
        if receipt.get("writes") != [{
                "path": NI_CONCEPTS, "sha256_before": before["canonical"].get(NI_CONCEPTS),
                "sha256_after": after["canonical"].get(NI_CONCEPTS), "created": False}]:
            problems.append(
                f"{revision['receipt_path']}: it does not describe exactly one rewrite of {NI_CONCEPTS}")
    return problems


def _ni_expected_atlas_shift(
    before: dict, expected_topics: list[str] | None,
) -> tuple[dict, dict, frozenset[str], tuple[str, str] | None, int]:
    """Exact Track 3-II expectation for one topic revision on ``NI_CID`` (WITNESS-IMPACT-REGISTER)."""
    expected_domains = copy.deepcopy(before["domains"])
    expected_global = copy.deepcopy(before["global_group"])
    if expected_topics is None:
        return expected_domains, expected_global, frozenset(), None, 0

    had_ml = NI_TOPIC_SECONDARY in before["topics"]
    has_ml = NI_TOPIC_SECONDARY in expected_topics
    extra_outputs: set[str] = set()
    board_scope: tuple[str, str] | None = None
    count_delta = 0
    if had_ml and not has_ml:
        # remove-secondary / clear-all: drops machine-learning; note-demo still holds mathematics.
        expected_domains[NI_CID] = ["mathematics"]
        extra_outputs.add("atlas/templates/domain/machine-learning.canvas")
        board_scope = ("domain", "machine-learning")
        count_delta = -1
    elif expected_topics and expected_topics[0] == NI_TOPIC_SECONDARY and before["global_group"].get(NI_CID) == "mathematics":
        # promote: topics[0] moves Global grouping from mathematics to machine-learning.
        expected_global[NI_CID] = "machine-learning"
        extra_outputs.add("atlas/templates/global/atlas.canvas")
        board_scope = ("global", "atlas")
    return expected_domains, expected_global, frozenset(extra_outputs), board_scope, count_delta


def _ni_interference(
    before: dict,
    after: dict,
    *,
    revision: dict | None = None,
    expected_topics: list[str] | None = None,
) -> list[str]:
    """What changed between two observations that a topic revision had no reason to change.

    ``revision`` is the result of the call made in between, when it committed.
    An empty list then means that the call rewrote the concept's topics, added
    its own receipt and its own idempotency entry, moved the concept registry's
    revision and the snapshot identity, made only the Track 3-II Atlas update
    implied by ``expected_topics``, and changed nothing else. Without a
    ``revision`` an empty list means that nothing changed but the tail of the
    trace log.
    """
    problems: list[str] = []
    committed = revision is not None
    expected_domains, expected_global, extra_outputs, board_scope, count_delta = (
        _ni_expected_atlas_shift(before, expected_topics if committed else None)
    )
    allowed = (NI_ALLOWED_OUTPUTS | extra_outputs) if committed else frozenset()

    def changes(problem: str, first: object, second: object) -> None:
        if not _ni_same(first, second):
            problems.append(problem)

    def differs(problem: str, first: object, second: object) -> None:
        if not _ni_same(first, second):
            problems.append(_ni_part(problem, first, second))

    before_manifest = _ni_manifest_rest(before["manifest"], committed=committed)
    after_manifest = _ni_manifest_rest(after["manifest"], committed=committed)
    if board_scope is not None:
        before_manifest = copy.deepcopy(before_manifest)
        before_entries = {(e["kind"], e["id"]): e for e in before_manifest.get("atlas_boards") or ()}
        after_entries = {(e["kind"], e["id"]): e for e in after_manifest.get("atlas_boards") or ()}
        b_entry, a_entry = before_entries.get(board_scope), after_entries.get(board_scope)
        if b_entry is not None and a_entry is not None:
            if (
                isinstance(a_entry.get("sha256"), str)
                and a_entry["sha256"] != b_entry.get("sha256")
            ):
                b_entry["sha256"] = a_entry["sha256"]
            if (
                count_delta != 0
                and isinstance(a_entry.get("concept_count"), int)
                and isinstance(b_entry.get("concept_count"), int)
                and a_entry["concept_count"] == b_entry["concept_count"] + count_delta
            ):
                b_entry["concept_count"] = a_entry["concept_count"]
    differs("generated/manifest.json", before_manifest, after_manifest)
    differs("generated/backlinks.json", _ni_without(before["backlinks"], *(NI_BACKLINKS_VALUES if committed else ())),
            _ni_without(after["backlinks"], *(NI_BACKLINKS_VALUES if committed else ())))
    differs("generated/manifest.identity.json", _ni_without(before["identity"], *(NI_IDENTITY_VALUES if committed else ())),
            _ni_without(after["identity"], *(NI_IDENTITY_VALUES if committed else ())))
    for name in sorted(set(before["fresh"]) | set(after["fresh"])):
        if name not in allowed:
            changes(f"generated/{name}", before["fresh"].get(name), after["fresh"].get(name))
    gone = sorted(set(before["published"]) - set(after["published"]))
    new = sorted(set(after["published"]) - set(before["published"]))
    if gone:
        problems.append(f"generated/: no longer published: {', '.join(gone)}")
    if new:
        problems.append(f"generated/: newly published: {', '.join(new)}")
    for name in sorted(set(before["published"]) & set(after["published"])):
        if name not in allowed:
            changes(f"published/{name}", before["published"][name], after["published"][name])
    for rel in sorted(set(before["canonical"]) | set(after["canonical"])):
        if rel != NI_CONCEPTS or not committed:
            changes(rel, before["canonical"].get(rel), after["canonical"].get(rel))
    differs("materials", before["materials"], after["materials"])
    changes("system/", before["system"], after["system"])
    differs(f"the record of {NI_CID} besides its topics", before["concept"], after["concept"])
    differs("domain-board membership", expected_domains, after["domains"])
    differs("initial global grouping", expected_global, after["global_group"])
    problems.extend(_ni_operations_problems(before, after, revision))
    problems.extend(_ni_publication_problems(after))
    return sorted(problems)


def _ni_manifest_topics(observation: dict) -> list[str]:
    """The topics of the watched concept as the manifest publishes them, in order."""
    return list(_ni_record(observation["manifest"], NI_CID).get("topics") or [])


def _ni_assert_fixture(observation: dict) -> None:
    """The world holds every link the witness protects, before anything is revised.

    A link that is missing cannot change. A world without it would pass the
    witness without showing anything.
    """
    manifest = observation["manifest"]
    [edge] = [edge for edge in manifest["module_concept_edges"] if edge["concept_id"] == NI_CID]
    assert edge["module_id"] == NI_MODULE
    assert {(item["kind"], item.get("node_id") or item.get("stage_id")) for item in edge["evidence"]} == {
        ("knowledge-node", NI_NODE), ("stage-concept", NI_STAGE)}
    [stage] = [stage for stage in manifest["stages"] if stage["id"] == NI_STAGE]
    assert stage["concepts"] == [NI_CID] and stage["unit_id"] == NI_UNIT
    unit = _ni_record(manifest, NI_UNIT)
    assert unit["module_id"] == NI_MODULE
    [node] = [node for node in unit["knowledge_map"]["nodes"] if node["id"] == NI_NODE]
    assert node["concept_ids"] == [NI_CID]
    assert manifest["indexes"]["concept_to_modules"] == {NI_CID: [NI_MODULE]}
    notes = [record for record in manifest["records"] if record["type"] == "note" and NI_CID in record["concepts"]]
    assert {note["id"] for note in notes} == {"note-demo", "note-practice-bank"}
    assert all(note["sources"] == [NI_SOURCE] for note in notes)
    items = [item for item in observation["practice"] if NI_CID in item["concept_ids"]]
    assert [(item["item_id"], item["status"]) for item in items] == [("note-practice-bank#A1", "source-matched")]
    assert items[0]["verifications"] and items[0]["verifications"][0]["source_binding"]
    [relation] = [relation for relation in manifest["relations"] if relation["to"] == NI_CID]
    assert relation["status"] == "active"
    assert manifest["progress"][NI_MODULE]["units_total"] == 1
    assert _ni_record(manifest, NI_OTHER_TOPICED)["topics"] == [NI_TOPIC_PRIMARY]
    assert "topics" not in _ni_record(manifest, "concept-variance")
    assert observation["topics"] == [NI_TOPIC_PRIMARY, NI_TOPIC_SECONDARY]
    assert observation["domains"] == {
        NI_CID: ["machine-learning", "mathematics"],
        NI_OTHER_TOPICED: ["mathematics"],
        "concept-variance": ["ungrouped"],
    }
    assert observation["global_group"][NI_CID] == "mathematics"
    assert observation["global_group"][NI_OTHER_TOPICED] == "mathematics"
    assert observation["global_group"]["concept-variance"] == "ungrouped"
    assert observation["materials"], "the verified practice item has no source page"
    assert not _ni_publication_problems(observation)


def _ni_assert_revision(before: dict, after: dict, result, expected_topics: list[str]) -> dict:
    """A committed revision changed exactly what it had to change, and nothing else."""
    assert result.returncode == 0, result.stderr + result.stdout
    revision = json.loads(result.stdout)["result"]
    assert revision["ok"] is True and revision["replayed"] is False
    problems = _ni_interference(before, after, revision=revision, expected_topics=expected_topics)
    assert not problems, "a topic revision changed something it must leave alone:\n" + "\n".join(problems)
    # Must change: the ordered topics, where the manifest places the concept by
    # topic, the concept registry's revision, and the canonical snapshot.
    assert after["topics"] == expected_topics
    assert _ni_manifest_topics(after) == expected_topics
    old_snapshot, new_snapshot = (side["manifest"]["_generated"]["snapshot_id"] for side in (before, after))
    assert new_snapshot == revision["snapshot_after"] != old_snapshot
    assert (after["manifest"]["artifact_revisions"][NI_REGISTRY]
            == before["manifest"]["artifact_revisions"][NI_REGISTRY] + 1)
    # The new manifest and its identity were published, and not only built.
    for name in ("manifest.json", "manifest.identity.json"):
        assert after["published"][name] != before["published"][name]
    return revision


def _ni_assert_untouched(root: Path, before: dict, what: str) -> None:
    """Nothing in the world changed since ``before``, apart from lines appended to the trace log."""
    problems = _ni_interference(before, _ni_observe(root))
    assert not problems, f"{what} changed the world:\n" + "\n".join(problems)


def _ni_replace(structure, path: tuple, value) -> None:
    """Change the value that exists at ``path`` to another one. A missing path is an error."""
    parent = structure
    for key in path[:-1]:
        parent = parent[key]
    assert parent[path[-1]] != value, "the corruption would not change the value"
    parent[path[-1]] = value


def _ni_corruptions(after: dict, revision: dict) -> list[tuple[str, Callable[[dict], None], list[str]]]:
    """Controls for a committed revision.

    Each entry names what is corrupted in a copy of the real observation taken
    after the revision, how, and exactly what the witness must report. Every
    corruption changes a value that the observation holds.
    """
    board = "atlas/templates/domain/mathematics.canvas"
    card = "atlas/cards/concept-expected-value.md"
    note = "knowledge/notes/mathematics/note-demo.md"
    zero = "0" * 64
    manifest = "generated/manifest.json: "
    identity = "generated/manifest.identity.json: "
    receipt = revision["receipt_path"]
    baseline = "operations/validation-warning-baseline.yaml"

    def record_at(record_id: str) -> str:
        """Where the manifest keeps one record, in the form in which the witness names paths."""
        ids = [record["id"] for record in after["manifest"]["records"]]
        assert ids.count(record_id) == 1
        return f"{manifest}/records/[{ids.index(record_id)}]"

    def truncate(observation: dict) -> None:
        log = observation["operations"]["trace_log"]
        observation["operations"]["trace_log"] = log[:len(log) // 2]

    def own_values(observation: dict) -> None:
        """Move every value a revision must change to another consistent set."""
        snapshot = "sha256:" + "a" * 64
        observation["manifest"]["_generated"].update({"snapshot_id": snapshot, "source_fingerprint": "a" * 64})
        observation["manifest"]["artifact_revisions"][NI_REGISTRY] += 1
        observation["backlinks"]["_generated"]["snapshot_id"] = snapshot
        observation["identity"].update({
            "snapshot_id": snapshot, "manifest_sha256": "sha256:" + "b" * 64, "operations_digest": "c" * 64})
        observation["ready"]["snapshot_id"] = snapshot

    return [
        # Curriculum membership and the evidence that establishes it.
        ("the concept moves to another module",
         lambda o: _ni_replace(o["manifest"], ("module_concept_edges", 0, "module_id"), "module-other"),
         [f"{manifest}/module_concept_edges/[0]/module_id"]),
        ("the concept joins a second module",
         lambda o: o["manifest"]["module_concept_edges"].append(
             {**copy.deepcopy(o["manifest"]["module_concept_edges"][0]), "module_id": "module-other"}),
         [f"{manifest}/module_concept_edges/[1]"]),
        ("its knowledge-node evidence points elsewhere",
         lambda o: _ni_replace(o["manifest"], ("module_concept_edges", 0, "evidence", 0, "node_id"),
                               "knowledge-other"),
         [f"{manifest}/module_concept_edges/[0]/evidence/[0]/node_id"]),
        ("its stage evidence points elsewhere",
         lambda o: _ni_replace(o["manifest"], ("module_concept_edges", 0, "evidence", 1, "stage_id"),
                               "stage-other"),
         [f"{manifest}/module_concept_edges/[0]/evidence/[1]/stage_id"]),
        ("the stage no longer names the concept",
         lambda o: _ni_replace(o["manifest"], ("stages", 0, "concepts"), []),
         [f"{manifest}/stages/[0]/concepts/[0]"]),
        ("the unit is renamed",
         lambda o: _ni_record(o["manifest"], NI_UNIT).__setitem__("title", "Renamed unit"),
         [f"{record_at(NI_UNIT)}/title"]),
        ("the source record changes",
         lambda o: _ni_record(o["manifest"], NI_SOURCE).__setitem__("title", "Another book"),
         [f"{record_at(NI_SOURCE)}/title"]),
        ("a linked note drops the concept",
         lambda o: _ni_record(o["manifest"], "note-demo").__setitem__("concepts", []),
         [f"{record_at('note-demo')}/concepts/[0]"]),
        # Relations, progress, counts and the other concepts.
        ("the relation to the concept is retracted",
         lambda o: _ni_replace(o["manifest"], ("relations", 0, "status"), "retracted"),
         [f"{manifest}/relations/[0]/status"]),
        ("progress changes",
         lambda o: _ni_replace(o["manifest"], ("progress", NI_MODULE, "units_complete"), 1),
         [f"{manifest}/progress/{NI_MODULE}/units_complete"]),
        ("a count changes",
         lambda o: _ni_replace(o["manifest"], ("counts", "concepts"), 4),
         [f"{manifest}/counts/concepts"]),
        ("another concept's topics change",
         lambda o: _ni_record(o["manifest"], NI_OTHER_TOPICED)["topics"].__setitem__(0, "topic-probability"),
         [f"{record_at(NI_OTHER_TOPICED)}/topics/[0]"]),
        ("a concept without topics gains one",
         lambda o: _ni_record(o["manifest"], "concept-variance").__setitem__("topics", ["topic-probability"]),
         [f"{record_at('concept-variance')}/topics"]),
        # The comparison of whole structures.
        ("an empty list becomes an empty mapping",
         lambda o: o["manifest"].__setitem__("garden_entries", {}),
         [f"{manifest}/garden_entries"]),
        ("an empty mapping disappears",
         lambda o: o["manifest"].pop("project_aliases"),
         [f"{manifest}/project_aliases"]),
        ("a count becomes text",
         lambda o: _ni_replace(o["manifest"], ("counts", "concepts"), "3"),
         [f"{manifest}/counts/concepts"]),
        ("false becomes zero",
         lambda o: _ni_record(o["manifest"], NI_OTHER_TOPICED).__setitem__("deprecated", 0),
         [f"{record_at(NI_OTHER_TOPICED)}/deprecated"]),
        ("an unannounced value appears",
         lambda o: o["manifest"].__setitem__("unannounced", True),
         [f"{manifest}/unannounced"]),
        # Backlinks and the identity file.
        ("backlinks change outside the snapshot identity",
         lambda o: o["backlinks"]["_generated"].__setitem__("generated_at", "2000-01-01"),
         ["generated/backlinks.json: /_generated/generated_at"]),
        ("the identity file loses a pin",
         lambda o: o["identity"].pop("code_identity"),
         [f"{identity}/code_identity"]),
        ("the identity file changes a pin",
         lambda o: _ni_replace(o["identity"], ("built_date",), "2000-01-01"),
         [f"{identity}/built_date"]),
        # Generated files.
        ("a board changes",
         lambda o: o["fresh"].__setitem__(board, zero),
         [f"generated/{board}"]),
        # The files a transaction published.
        ("a published board is stale",
         lambda o: o["published_as_fresh"].__setitem__(board, zero),
         [f"generated/{board}: the published body is not what the generator gives for this state"]),
        ("the published manifest is stale",
         lambda o: o["published_as_fresh"].__setitem__("manifest.json", zero),
         ["generated/manifest.json: the published body is not what the generator gives for this state"]),
        ("a published file disappears",
         lambda o: o["published"].pop(card),
         [f"generated/: no longer published: {card}",
          "generated/: the published files are not the files of a fresh build"]),
        ("an extra file is published",
         lambda o: o["published"].__setitem__("atlas/templates/domain/extra.canvas", zero),
         ["generated/: newly published: atlas/templates/domain/extra.canvas",
          "generated/: the published files are not the files of a fresh build"]),
        ("a published file changes that may not change",
         lambda o: o["published"].__setitem__(board, zero),
         [f"published/{board}"]),
        ("the identity file does not pin its manifest",
         lambda o: o["published_identity"].__setitem__("manifest_sha256", "sha256:" + zero),
         ["generated/manifest.identity.json: it does not pin the manifest published beside it"]),
        ("the published projection is not current",
         lambda o: o["ready"].__setitem__("reason", "projection-publication-pending"),
         ["generated/: the published projection is not current (projection-publication-pending)"]),
        ("the published projection describes another state",
         lambda o: o["ready"].__setitem__("snapshot_id", "sha256:" + zero),
         ["generated/: the published projection describes another state"]),
        # The transaction's own records.
        ("a second receipt is written",
         lambda o: o["operations"]["files"].__setitem__(NI_GHOST_RECEIPT, zero),
         [f"operations/: the revision added ['{NI_GHOST_RECEIPT}', '{receipt}'] "
          "instead of exactly its own receipt"]),
        ("the receipt is missing",
         lambda o: o["operations"]["files"].pop(receipt),
         ["operations/: the revision added no file instead of exactly its own receipt"]),
        ("an earlier idempotency entry changes",
         lambda o: o["operations"]["idempotency"]["ni-seed"].__setitem__("transaction_id", "transaction-other"),
         [f"{NI_IDEMPOTENCY}: changed the entries ni-seed"]),
        ("a second idempotency entry is written",
         lambda o: o["operations"]["idempotency"].__setitem__(
             "ni-other", dict(o["operations"]["idempotency"]["ni-control"])),
         [f"{NI_IDEMPOTENCY}: the revision added ['ni-control', 'ni-other'] instead of exactly its own"]),
        ("another artifact's revision moves",
         lambda o: o["operations"]["revisions"].__setitem__("note-practice-bank", 2),
         [f"{NI_REVISIONS}: /note-practice-bank"]),
        ("the concept registry's revision moves twice",
         lambda o: o["operations"]["revisions"].__setitem__(
             NI_REGISTRY, o["operations"]["revisions"][NI_REGISTRY] + 1),
         [f"{NI_REVISIONS}: /{NI_REGISTRY}"]),
        ("the idempotency ledger changes outside its entries",
         lambda o: o["operations"]["idempotency_document"].__setitem__("schema_version", 2),
         [f"{NI_IDEMPOTENCY}: changed outside entries: /schema_version"]),
        ("the revision ledger gains a value outside its counters",
         lambda o: o["operations"]["revisions_document"].__setitem__("unannounced", True),
         [f"{NI_REVISIONS}: changed outside revisions: /unannounced"]),
        ("the trace log is rewritten",
         lambda o: o["operations"].__setitem__(
             "trace_log", b'{"kind": "span-end"}\n' + o["operations"]["trace_log"]),
         [f"{NI_TRACE_LOG}: rewritten instead of appended to"]),
        ("the trace log loses lines",
         truncate,
         [f"{NI_TRACE_LOG}: rewritten instead of appended to"]),
        ("the warning baseline changes",
         lambda o: o["operations"]["files"].__setitem__(baseline, zero),
         [f"operations/: changed {baseline}"]),
        ("a file under operations disappears",
         lambda o: o["operations"]["files"].pop(baseline),
         [f"operations/: removed {baseline}"]),
        ("the receipt claims a second write",
         lambda o: o["operations"]["receipts"][receipt]["writes"].append(
             {"path": "knowledge/concept-relations.yaml"}),
         [f"{receipt}: it does not describe exactly one rewrite of {NI_CONCEPTS}"]),
        ("the receipt is not committed",
         lambda o: o["operations"]["receipts"][receipt].__setitem__("status", "prepared"),
         [f"{receipt}: not the committed receipt of this revision"]),
        # Canonical data, materials, the contracts, the concept record and the Atlas.
        ("a linked note changes",
         lambda o: o["canonical"].__setitem__(note, zero),
         [note]),
        ("the practice index changes",
         lambda o: o["canonical"].__setitem__("knowledge/practice-index.yaml", zero),
         ["knowledge/practice-index.yaml"]),
        ("the source registry changes",
         lambda o: o["canonical"].__setitem__("sources/sources.yaml", zero),
         ["sources/sources.yaml"]),
        ("the module changes",
         lambda o: o["canonical"].__setitem__("curriculum/modules/module-demo/module.yaml", zero),
         ["curriculum/modules/module-demo/module.yaml"]),
        ("a canonical file disappears",
         lambda o: o["canonical"].pop("sources/topics.yaml"),
         ["sources/topics.yaml"]),
        ("a material changes",
         lambda o: o["materials"].__setitem__("source-demo-book/book.pdf", zero),
         ["materials: /source-demo-book/book.pdf"]),
        ("the contracts change",
         lambda o: o.__setitem__("system", zero),
         ["system/"]),
        ("the concept's label changes",
         lambda o: o["concept"].__setitem__("label", "Renamed"),
         [f"the record of {NI_CID} besides its topics: /label"]),
        ("the concept loses a field",
         lambda o: o["concept"].pop("description"),
         [f"the record of {NI_CID} besides its topics: /description"]),
        ("the concept changes domain board",
         lambda o: o["domains"][NI_CID].append("algorithms"),
         [f"domain-board membership: /{NI_CID}/[2]"]),
        ("the concept changes initial group",
         lambda o: o["global_group"].__setitem__(NI_CID, "cross-domain"),
         [f"initial global grouping: /{NI_CID}"]),
        ("another concept changes domain board",
         lambda o: o["domains"]["concept-variance"].append("mathematics"),
         ["domain-board membership: /concept-variance/[1]"]),
        # What a revision is expected to change is not interference.
        ("the revision's own values move together", own_values, []),
    ]


def _ni_replay_corruptions(replayed: dict) -> list[tuple[str, Callable[[dict], None], list[str]]]:
    """Controls for a call that committed nothing, a replay or a refusal.

    Each entry names what is corrupted in a copy of the real observation taken
    after such a call, how, and what the witness must report.
    """
    record_ids = [record["id"] for record in replayed["manifest"]["records"]]
    watched = f"generated/manifest.json: /records/[{record_ids.index(NI_CID)}]"

    def another_snapshot(observation: dict) -> None:
        observation["manifest"]["_generated"]["snapshot_id"] = "sha256:" + "a" * 64
        observation["ready"]["snapshot_id"] = "sha256:" + "a" * 64

    return [
        ("a receipt is written without a commit",
         lambda o: o["operations"]["files"].__setitem__(NI_GHOST_RECEIPT, "0" * 64),
         [f"operations/: written without a commit: {NI_GHOST_RECEIPT}"]),
        ("an idempotency entry is written without a commit",
         lambda o: o["operations"]["idempotency"].__setitem__(
             "ni-ghost", dict(o["operations"]["idempotency"]["ni-replay"])),
         [f"{NI_IDEMPOTENCY}: written without a commit: ni-ghost"]),
        ("the revision ledger moves without a commit",
         lambda o: o["operations"]["revisions"].__setitem__(
             NI_REGISTRY, o["operations"]["revisions"][NI_REGISTRY] + 1),
         [f"{NI_REVISIONS}: /{NI_REGISTRY}"]),
        ("an idempotency entry changes without a commit",
         lambda o: o["operations"]["idempotency"]["ni-seed"].__setitem__("transaction_id", "transaction-other"),
         [f"{NI_IDEMPOTENCY}: changed the entries ni-seed"]),
        ("the idempotency ledger is rewritten without a commit",
         lambda o: o["operations"]["files"].__setitem__(NI_IDEMPOTENCY, "0" * 64),
         [f"operations/: changed {NI_IDEMPOTENCY}"]),
        ("the revision ledger is rewritten without a commit",
         lambda o: o["operations"]["files"].__setitem__(NI_REVISIONS, "0" * 64),
         [f"operations/: changed {NI_REVISIONS}"]),
        ("the idempotency ledger changes outside its entries without a commit",
         lambda o: o["operations"]["idempotency_document"].__setitem__("schema_version", 2),
         [f"{NI_IDEMPOTENCY}: changed outside entries: /schema_version"]),
        ("the concept file changes without a commit",
         lambda o: o["canonical"].__setitem__(NI_CONCEPTS, "0" * 64),
         [NI_CONCEPTS]),
        ("the topics change without a commit",
         lambda o: _ni_record(o["manifest"], NI_CID).__setitem__("topics", []),
         [f"{watched}/topics/[0]"]),
        ("the snapshot identity moves without a commit",
         another_snapshot,
         ["generated/manifest.json: /_generated/snapshot_id"]),
        ("a published manifest is replaced without a commit",
         lambda o: o["published"].__setitem__("manifest.json", "0" * 64),
         ["generated/manifest.identity.json: it does not pin the manifest published beside it",
          "published/manifest.json"]),
    ]


def _ni_check_corruptions(
    before: dict,
    after: dict,
    corruptions: list,
    *,
    revision: dict | None,
    expected_topics: list[str] | None = None,
) -> None:
    """Hand each corruption of a real observation to the witness and require its report."""
    for what, corrupt, expected in corruptions:
        broken = copy.deepcopy(after)
        corrupt(broken)
        assert not _ni_same(after, broken), f"the control for {what} changed nothing"
        reported = _ni_interference(before, broken, revision=revision, expected_topics=expected_topics)
        assert reported == expected, f"the witness reported {reported} for a case where {what}"


@pytest.mark.parametrize(
    "label,records,expected_topics",
    [
        (
            "add-secondary",
            [{"id": NI_CID, "add": [NI_TOPIC_EXTRA]}],
            [NI_TOPIC_PRIMARY, NI_TOPIC_SECONDARY, NI_TOPIC_EXTRA],
        ),
        ("remove-secondary", [{"id": NI_CID, "remove": [NI_TOPIC_SECONDARY]}], [NI_TOPIC_PRIMARY]),
        ("clear-all", [{"id": NI_CID, "remove": [NI_TOPIC_PRIMARY, NI_TOPIC_SECONDARY]}], []),
        (
            "promote",
            [{"id": NI_CID, "primary": NI_TOPIC_SECONDARY}],
            [NI_TOPIC_SECONDARY, NI_TOPIC_PRIMARY],
        ),
    ],
)
def test_topic_revision_changes_only_the_concept_topics(
    mini_repo: Path, label: str, records: list[dict[str, object]], expected_topics: list[str],
) -> None:
    """Adding, removing, clearing and promoting topics leaves every other subsystem as it was."""
    _ni_world(mini_repo)
    before = _ni_observe(mini_repo)
    _ni_assert_fixture(before)

    result = _apply_topics(mini_repo, records, key=f"ni-{label}")
    after = _ni_observe(mini_repo)

    _ni_assert_revision(before, after, result, expected_topics)
    if label == "clear-all":
        # A concept without topics is unassigned. It is still live.
        assert _ni_record(after["manifest"], NI_CID)["deprecated"] is False


def test_topic_revision_replay_and_stale_approval_change_nothing(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """An exact replay writes nothing, and a stale approval is refused without writing."""
    _ni_world(mini_repo)
    before = _ni_observe(mini_repo)
    _ni_assert_fixture(before)
    envelope = _ni_envelope(mini_repo, [{"id": NI_CID, "primary": NI_TOPIC_SECONDARY}], "ni-replay")

    first = run_v2_capability(mini_repo, envelope)
    after_first = _ni_observe(mini_repo)
    revision = _ni_assert_revision(before, after_first, first, [NI_TOPIC_SECONDARY, NI_TOPIC_PRIMARY])

    replay = run_v2_capability(mini_repo, envelope)
    assert replay.returncode == 0, replay.stderr + replay.stdout
    assert json.loads(replay.stdout)["replayed"] is True
    assert json.loads(replay.stdout)["transaction_id"] == revision["transaction_id"]
    _ni_assert_untouched(mini_repo, after_first, "an exact replay")

    # An approval is sealed against the state its reviewer saw. Someone else
    # revises first, so the sealed envelope is stale when it is applied.
    records_stale = [{"id": NI_CID, "add": ["topic-probability"]}]
    diff_sha_stale = _check_topics(mini_repo, records_stale)["diff_sha256"]
    check_out, sealed_out = tmp_path / "check.json", tmp_path / "sealed.json"
    seal_tool = [sys.executable, str(SEAL_TOOL), "--root", str(mini_repo)]
    checked = subprocess.run(
        seal_tool + [
            "--capability", "concept.topics.revise",
            "--payload", json.dumps(
                {"record": {"records": records_stale}, "expected_diff_sha256": diff_sha_stale}),
            "--key", "ni-stale-review",
            "--guards", "auto",
            "--check-out", str(check_out),
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert checked.returncode == 0, checked.stderr + checked.stdout
    sealed = subprocess.run(
        seal_tool + [
            "--guards-from", str(check_out),
            "--request-id", "req-ni-stale",
            "--out", str(sealed_out),
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert sealed.returncode == 0, sealed.stderr + sealed.stdout

    intervening = _apply_topics(mini_repo, [{"id": NI_CID, "add": [NI_TOPIC_EXTRA]}], key="ni-intervening")
    assert intervening.returncode == 0, intervening.stderr + intervening.stdout
    approved_state = _ni_observe(mini_repo)

    stale = run_v2_capability(mini_repo, json.loads(sealed_out.read_text(encoding="utf-8")))
    assert stale.returncode != 0
    _ni_assert_untouched(mini_repo, approved_state, "a refused stale approval")


def test_topic_revision_witness_rejects_a_corrupted_observation(mini_repo: Path) -> None:
    """The witness names every part it watches when that part has changed.

    This is the negative control for the witness above. Every corruption
    changes a value that a real observation holds, and the corrupted copy is
    handed to the same comparison that the witness uses. No production code is
    involved. A corruption that misses its value, or that leaves the observation
    as it was, fails this test.
    """
    _ni_world(mini_repo)
    before = _ni_observe(mini_repo)
    _ni_assert_fixture(before)
    result = _apply_topics(mini_repo, [{"id": NI_CID, "primary": NI_TOPIC_SECONDARY}], key="ni-control")
    after = _ni_observe(mini_repo)
    revision = _ni_assert_revision(before, after, result, [NI_TOPIC_SECONDARY, NI_TOPIC_PRIMARY])
    _ni_check_corruptions(
        before, after, _ni_corruptions(after, revision),
        revision=revision, expected_topics=[NI_TOPIC_SECONDARY, NI_TOPIC_PRIMARY],
    )

    # A further revision is committed once and then replayed. Between the two
    # observations that follow, nothing committed.
    envelope = _ni_envelope(mini_repo, [{"id": NI_CID, "add": [NI_TOPIC_EXTRA]}], "ni-replay")
    committed = run_v2_capability(mini_repo, envelope)
    assert committed.returncode == 0, committed.stderr + committed.stdout
    assert json.loads(committed.stdout)["replayed"] is False
    after_commit = _ni_observe(mini_repo)
    replay = run_v2_capability(mini_repo, envelope)
    assert replay.returncode == 0, replay.stderr + replay.stdout
    assert json.loads(replay.stdout)["replayed"] is True
    replayed = _ni_observe(mini_repo)

    assert _ni_interference(after_commit, replayed) == []
    assert replayed["operations"]["trace_log"].startswith(after_commit["operations"]["trace_log"])
    assert replayed["operations"]["trace_log"] != after_commit["operations"]["trace_log"]
    _ni_check_corruptions(after_commit, replayed, _ni_replay_corruptions(replayed), revision=None)


def test_meaning_and_names_change_in_place(mini_repo: Path) -> None:
    _seed_topics_and_concepts(mini_repo)
    path = mini_repo / "knowledge" / "concepts.yaml"
    records = [
        {
            "id": "concept-expected-value",
            "description": "The long-run average of a random quantity, also called mean #1.",
            "first_name": "expectation",
            "add_names": ["mean"],
        },
        {"id": "concept-chain-rule", "description": "How a derivative passes through a composition."},
        {"id": "concept-variance", "first_name": "Streuung", "remove_names": ["Varianz"]},
    ]
    checked = _check_topics(mini_repo, records)
    rows = {row["id"]: row for row in checked["diff"]}
    assert rows["concept-expected-value"]["names_before"] == ["Erwartungswert", "expectation"]
    assert rows["concept-expected-value"]["names_after"] == ["expectation", "Erwartungswert", "mean"]
    assert rows["concept-chain-rule"]["description_before"] is None
    proc = _apply_topics(mini_repo, records, key="words-in-place")
    assert proc.returncode == 0, proc.stderr + proc.stdout

    raw = path.read_text(encoding="utf-8")
    for line in ("# ------------------------------------------------------------ mathematics",
                 "# ------------------------------------------------------------ calculus",
                 "    aliases: [Kettenregel]", "    topics: [topic-analysis-calculus]"):
        assert line in raw
    after = {c["id"]: c for c in yaml.safe_load(raw)["concepts"]}
    assert after["concept-expected-value"]["aliases"] == ["expectation", "Erwartungswert", "mean"]
    assert after["concept-expected-value"]["description"].endswith("mean #1.")
    assert after["concept-variance"]["aliases"] == ["Streuung"]
    assert after["concept-chain-rule"]["label"] == "Chain rule"


def test_names_lead_to_one_topic(mini_repo: Path) -> None:
    _seed_topics_and_concepts(mini_repo)
    cases = [
        ([{"id": "concept-variance", "add_names": ["Erwartungswert"]}], "already leads to concept-expected-value"),
        ([{"id": "concept-variance", "first_name": "chain rule"}], "already leads to concept-chain-rule"),
        ([{"id": "concept-variance", "add_names": ["varianz"]}], "is one of its names already"),
        ([{"id": "concept-variance", "remove_names": ["Streuung"]}], "is not one of its names"),
        ([{"id": "concept-variance", "label": "Variance"}], "already its label"),
        ([{"id": "concept-variance", "label": "Expectation"}], "already leads to concept-expected-value"),
        ([{"id": "concept-variance", "first_name": "Varianz"}], "no change to its names"),
        ([{"id": "concept-variance", "description": "two\nlines"}], "one non-empty line"),
        ([{"id": "concept-expected-value",
           "description": "Probability-weighted average of a random variable."}], "already its description"),
    ]
    for records, sentence in cases:
        proc = run_los(
            mini_repo, "concept-topics-revise", "--record", json.dumps({"records": records}), "--check",
        )
        assert proc.returncode != 0 and sentence in proc.stderr + proc.stdout, (records, proc.stderr)

    # A new label keeps the old one as a name; a first name may change its spelling.
    renamed = _check_topics(mini_repo, [{"id": "concept-variance", "label": "Variance of a random variable"},
                                        {"id": "concept-chain-rule", "first_name": "kettenregel"}])["diff"]
    assert renamed[0]["label_after"] == "Variance of a random variable"
    assert renamed[0]["names_after"] == ["Varianz", "Variance"]
    assert renamed[1]["names_after"] == ["kettenregel"]

    # One batch may hand a name over: checked on the state after the whole batch.
    handed = [
        {"id": "concept-expected-value", "remove_names": ["expectation"]},
        {"id": "concept-variance", "add_names": ["expectation"]},
    ]
    assert _check_topics(mini_repo, handed)["diff"][1]["names_after"] == ["Varianz", "expectation"]
