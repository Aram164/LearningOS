"""Receipt-backed concept topic revision (concept.topics.revise / los concept-topics-revise)."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from gateway_helpers import approved_v2_call, approved_v2_envelope, run_v2_capability
from repo_builders import rich_fixture, run_los, write_yaml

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


# ---------------------------------------------------------------------------
# Cross-subsystem noninterference witness for concept topic revisions.
#
# Architecture-consolidation campaign, Phase 0. A topic revision edits the
# ordered `topics` of one concept and nothing else. This witness observes a
# whole synthetic world before and after such a revision: every generated
# file, every value in the manifest, every canonical file, and the ADR-025
# board placement of every concept. It passes only if nothing changed except
# a short, explicit list. Later phases refactor the code that produces these
# outputs. This witness is what proves that they changed none of them.
#
# Phase 3 (Track 3-II) will deliberately let topics take part in domain-board
# membership and in the initial global grouping. That phase updates the two
# observations marked "ADR-025 baseline" below and the assertion that covers
# them. Nothing else in this section changes.
# ---------------------------------------------------------------------------

#: Fixed, so that the generated bytes cannot depend on the time of the run.
NI_AT = "2026-01-01T00:00:00+00:00"
NI_CID = "concept-expected-value"
NI_TOPIC_PRIMARY = "topic-analysis-calculus"
NI_TOPIC_SECONDARY = "topic-deep-learning"
NI_TOPIC_EXTRA = "topic-numerical-optimization"
NI_RECORD = f"/records/[id={NI_CID}]"

#: Generated files a successful revision may change. `backlinks.json` and
#: `manifest.json` may each change only in the values listed next.
NI_ALLOWED_OUTPUTS = frozenset({"manifest.json", "manifest.identity.json", "backlinks.json"})
NI_ALLOWED_MANIFEST_VALUES = frozenset({
    "/_generated/snapshot_id",
    "/_generated/source_fingerprint",
    "/artifact_revisions/registry-concepts",
})


def _ni_world(root: Path) -> None:
    """One concept with two topics, inside every subsystem that must not react.

    The concept has a linked note, an active incoming relation, source
    evidence, a verified practice item, a module, a unit, a stage and a
    knowledge node. Its domain-board membership comes from its module and from
    its note's folder, so it does not depend on the concept's topics.
    """
    from test_practice_verification import BANK_SOLUTION, _base_record, _binding, _note, _record

    rich_fixture(root)
    _seed_topics_and_concepts(root)
    module_path = root / "curriculum/modules/module-demo/module.yaml"
    module = yaml.safe_load(module_path.read_text(encoding="utf-8"))
    module["thematic_group_ids"] = ["thematic-group-mathematics"]
    write_yaml(module_path, module)
    _note(root, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    recorded = _record(root, _base_record(_binding(root)), "ni-practice")
    assert recorded.returncode == 0, recorded.stderr + recorded.stdout
    seeded = _apply_topics(
        root, [{"id": NI_CID, "add": [NI_TOPIC_PRIMARY, NI_TOPIC_SECONDARY]}], key="ni-seed",
    )
    assert seeded.returncode == 0, seeded.stderr + seeded.stdout


def _ni_leaves(value: object, path: str = "") -> Iterator[tuple[str, object]]:
    """Flatten to ``{JSON path: scalar}``. A list item that has an id is keyed by it."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _ni_leaves(item, f"{path}/{key}")
    elif isinstance(value, list):
        names: list[str] = []
        for index, item in enumerate(value):
            identifier = item.get("id") if isinstance(item, dict) else None
            name = f"id={identifier}" if isinstance(identifier, str) else str(index)
            names.append(name)
            yield from _ni_leaves(item, f"{path}/[{name}]")
        yield f"{path}/#order", names
    else:
        yield path, value


def _ni_observe(root: Path) -> dict:
    """Everything the witness watches, from the loaded repository and one fixed-time build."""
    repo = load_repo(root)
    outputs = generate_all(repo, generated_at=NI_AT)
    manifest = json.loads(outputs["manifest.json"])
    context = _build_context(repo, manifest["indexes"].get("module_to_concepts", {}))
    concept = repo.concepts[NI_CID]
    canonical: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_file() and not rel.startswith(("generated/", "operations/", "system/")):
            canonical[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "outputs": {
            name: hashlib.sha256(text.encode("utf-8")).hexdigest()
            for name, text in sorted(outputs.items())
        },
        "manifest": dict(_ni_leaves(manifest)),
        "backlinks": dict(_ni_leaves(json.loads(outputs["backlinks.json"]))),
        "canonical": canonical,
        "concept": {key: value for key, value in concept.items() if key != "topics"},
        "topics": list(concept.get("topics") or []),
        # ADR-025 baseline: topics take no part in domain-board membership.
        "domains": {
            cid: sorted(_concept_domains(cid, rec, context))
            for cid, rec in sorted(repo.concepts.items())
        },
        # ADR-025 baseline: topics take no part in the initial global grouping.
        "global_group": {
            cid: _global_layout_domain(cid, rec, context)
            for cid, rec in sorted(repo.concepts.items())
        },
    }


def _ni_changed(first: dict, second: dict) -> list[str]:
    return sorted(
        path for path in set(first) | set(second)
        if first.get(path, "<absent>") != second.get(path, "<absent>")
    )


def _ni_interference(before: dict, after: dict) -> list[str]:
    """What changed between two observations that a topic revision may not change.

    An empty list means that the revision touched only the concept's topics,
    the concept registry's revision, and the canonical snapshot identity.
    """
    problems: list[str] = []
    for name in _ni_changed(before["outputs"], after["outputs"]):
        if name not in NI_ALLOWED_OUTPUTS:
            problems.append(f"generated/{name}")
    for path in _ni_changed(before["manifest"], after["manifest"]):
        if path not in NI_ALLOWED_MANIFEST_VALUES and not path.startswith(f"{NI_RECORD}/topics"):
            problems.append(f"manifest.json:{path}")
    for path in _ni_changed(before["backlinks"], after["backlinks"]):
        if path != "/_generated/snapshot_id":
            problems.append(f"backlinks.json:{path}")
    for rel in _ni_changed(before["canonical"], after["canonical"]):
        if rel != "knowledge/concepts.yaml":
            problems.append(rel)
    fields = sorted(
        key for key in set(before["concept"]) | set(after["concept"])
        if before["concept"].get(key, "<absent>") != after["concept"].get(key, "<absent>")
    )
    problems.extend(f"{NI_CID}.{key}" for key in fields)
    for kind in ("domains", "global_group"):
        for cid in sorted(set(before[kind]) | set(after[kind])):
            if before[kind].get(cid) != after[kind].get(cid):
                problems.append(f"{kind}:{cid}")
    return problems


def _ni_manifest_topics(observation: dict) -> list[str]:
    """The topics of the watched concept, in the order the manifest publishes them."""
    prefix = f"{NI_RECORD}/topics/["
    keys = [key for key in observation["manifest"] if key.startswith(prefix)]
    return [observation["manifest"][key] for key in sorted(keys, key=lambda key: int(key[len(prefix):-1]))]


def _ni_assert_revision(before: dict, after: dict, result, expected_topics: list[str]) -> dict:
    """A successful revision changed exactly what it had to change, and nothing else."""
    assert result.returncode == 0, result.stderr + result.stdout
    assert _ni_interference(before, after) == [], "a topic revision changed something it must leave alone"
    revision = json.loads(result.stdout)["result"]
    assert revision["ok"] is True
    assert revision["replayed"] is False
    # Must change: the ordered topics, where the manifest places the concept by topic,
    # the concept registry's revision, and the canonical snapshot.
    assert after["topics"] == expected_topics
    assert _ni_manifest_topics(after) == expected_topics
    assert after["manifest"]["/_generated/snapshot_id"] == revision["snapshot_after"]
    assert before["manifest"]["/_generated/snapshot_id"] != revision["snapshot_after"]
    assert after["manifest"]["/artifact_revisions/registry-concepts"] == (
        before["manifest"]["/artifact_revisions/registry-concepts"] + 1
    )
    return revision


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

    result = _apply_topics(mini_repo, records, key=f"ni-{label}")
    after = _ni_observe(mini_repo)

    revision = _ni_assert_revision(before, after, result, expected_topics)
    assert (mini_repo / revision["receipt_path"]).is_file()
    if label == "clear-all":
        # A concept without topics is unassigned. It is still live.
        assert after["manifest"][f"{NI_RECORD}/deprecated"] is False


def test_topic_revision_replay_and_stale_approval_change_nothing(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """An exact replay writes nothing, and a stale approval is refused without writing."""
    _ni_world(mini_repo)
    records = [{"id": NI_CID, "primary": NI_TOPIC_SECONDARY}]
    diff_sha = _check_topics(mini_repo, records)["diff_sha256"]
    envelope = approved_v2_envelope(
        mini_repo,
        capability="concept.topics.revise",
        payload={"record": {"records": records}, "expected_diff_sha256": diff_sha},
        artifact_ids=["registry-concepts"],
        idempotency_key="ni-replay",
    )

    before = _ni_observe(mini_repo)
    first = run_v2_capability(mini_repo, envelope)
    after_first = _ni_observe(mini_repo)
    assert first.returncode == 0, first.stderr + first.stdout
    assert json.loads(first.stdout)["replayed"] is False
    assert _ni_interference(before, after_first) == []

    replay = run_v2_capability(mini_repo, envelope)
    assert replay.returncode == 0, replay.stderr + replay.stdout
    assert json.loads(replay.stdout)["replayed"] is True
    assert json.loads(replay.stdout)["transaction_id"] == json.loads(first.stdout)["transaction_id"]
    assert _ni_observe(mini_repo) == after_first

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
    assert _ni_observe(mini_repo) == approved_state


def test_topic_revision_witness_rejects_a_corrupted_observation(mini_repo: Path) -> None:
    """The witness reports each subsystem it watches when that subsystem has changed.

    This is the negative control for the witness above. Every corruption is
    applied to a real observation taken after a real revision, and the result
    is handed to the same comparison that the witness uses. No production
    code is involved.
    """
    _ni_world(mini_repo)
    before = _ni_observe(mini_repo)
    result = _apply_topics(mini_repo, [{"id": NI_CID, "primary": NI_TOPIC_SECONDARY}], key="ni-control")
    after = _ni_observe(mini_repo)
    _ni_assert_revision(before, after, result, [NI_TOPIC_SECONDARY, NI_TOPIC_PRIMARY])

    def reported(mutate) -> list[str]:
        broken = copy.deepcopy(after)
        mutate(broken)
        return _ni_interference(before, broken)

    NOTE = "knowledge/notes/mathematics/note-demo.md"
    BOARD = "atlas/templates/domain/mathematics.canvas"
    ZERO = "0" * 64

    # Domain-board membership and initial global grouping (ADR-025 baseline).
    assert reported(lambda o: o["domains"][NI_CID].append("machine-learning")) == [f"domains:{NI_CID}"]
    assert reported(lambda o: o["global_group"].__setitem__(NI_CID, "cross-domain")) == [
        f"global_group:{NI_CID}",
    ]
    # Curriculum membership: the concept appears in a second module, and its evidence moves.
    assert reported(lambda o: o["manifest"].__setitem__("/module_concept_edges/1/module_id", "module-other")) == [
        "manifest.json:/module_concept_edges/1/module_id",
    ]
    assert reported(
        lambda o: o["manifest"].__setitem__("/module_concept_edges/0/evidence/0/node_id", "knowledge-other"),
    ) == ["manifest.json:/module_concept_edges/0/evidence/0/node_id"]
    # Unit, stage and knowledge-node links as the records publish them.
    assert reported(
        lambda o: o["manifest"].__setitem__("/records/[id=unit-demo-l01]/title", "Renamed unit"),
    ) == ["manifest.json:/records/[id=unit-demo-l01]/title"]
    # Relation rows and progress.
    assert reported(lambda o: o["manifest"].__setitem__("/relations/0/status", "retracted")) == [
        "manifest.json:/relations/0/status",
    ]
    assert reported(
        lambda o: o["manifest"].__setitem__("/progress/module-demo/units_complete", 1),
    ) == ["manifest.json:/progress/module-demo/units_complete"]
    # Linked note bytes, practice digest and source identity, as stored.
    assert reported(lambda o: o["canonical"].__setitem__(NOTE, ZERO)) == [NOTE]
    assert reported(lambda o: o["canonical"].__setitem__("knowledge/practice-index.yaml", ZERO)) == [
        "knowledge/practice-index.yaml",
    ]
    assert reported(lambda o: o["canonical"].__setitem__("sources/sources.yaml", ZERO)) == [
        "sources/sources.yaml",
    ]
    # The concept's own identity.
    assert reported(lambda o: o["concept"].__setitem__("label", "Renamed")) == [f"{NI_CID}.label"]
    # A published board, and another concept's topics.
    assert reported(lambda o: o["outputs"].__setitem__(BOARD, ZERO)) == [f"generated/{BOARD}"]
    assert reported(
        lambda o: o["manifest"].__setitem__("/records/[id=concept-chain-rule]/topics/[0]", "topic-probability"),
    ) == ["manifest.json:/records/[id=concept-chain-rule]/topics/[0]"]
    # A value inside a file that may change, but not in this value.
    assert reported(lambda o: o["manifest"].__setitem__("/counts/concepts", 4)) == [
        "manifest.json:/counts/concepts",
    ]
    assert reported(lambda o: o["backlinks"].__setitem__("/_generated/generated_at", "2000-01-01")) == [
        "backlinks.json:/_generated/generated_at",
    ]
