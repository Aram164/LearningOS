"""Receipt-backed concept creation (concept.create / los concept-create)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from gateway_helpers import (
    LOS,
    approved_v2_call,
    approved_v2_envelope,
    file_sha256,
    run_v2_capability,
)
from repo_builders import run_los, write_minimal_pdf, write_yaml

from learning_os.app.validation_service import collect
from learning_os.derive.abilities import ability_fingerprint
from learning_os.derive.projection import generate_all
from learning_os.store.loader import load_repo
from learning_os.store.receipt_chain import analyze_receipt_chain
from learning_os.store.transactions import artifact_revision

BOOK_REL = "source-demo-book/book.pdf"
BOOK_QUOTE = "Sample mean approximates expected value."
SEAL_TOOL = Path(__file__).resolve().parent.parent / "tools" / "seal_envelope.py"


def _attach_demo_book_evidence(root: Path, quote: str = BOOK_QUOTE) -> dict[str, object]:
    """Create a deterministic PDF + manifest + material binding on source-demo-book."""
    pdf_path = root.parent / "materials" / BOOK_REL
    write_minimal_pdf(pdf_path, [quote])
    sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()

    sources_path = root / "sources" / "sources.yaml"
    sources_doc = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    for src in sources_doc["sources"]:
        if src["id"] == "source-demo-book":
            src["material"] = f"material://{BOOK_REL}"
    write_yaml(sources_path, sources_doc)

    manifest_path = root / "records" / "materials-manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {"files": {}}
    manifest.setdefault("files", {})[BOOK_REL] = {
        "size": pdf_path.stat().st_size,
        "sha256": sha,
    }
    write_yaml(manifest_path, manifest)

    return {
        "source_id": "source-demo-book",
        "material_relpath": BOOK_REL,
        "file_sha256": sha,
        "page": 1,
        "quote": quote,
    }


def _check_concepts(root: Path, payload: dict) -> dict:
    proc = run_los(root, "concept-create", "--record", json.dumps(payload), "--check")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    return json.loads(proc.stdout)


def _apply_concepts(
    root: Path,
    concepts: list[dict[str, object]],
    *,
    key: str,
    expected_diff_sha256: str | None = None,
    expected_snapshot: str | None = None,
    expected_revisions: dict[str, int] | None = None,
):
    payload = {"concepts": concepts}
    if expected_diff_sha256 is None:
        expected_diff_sha256 = _check_concepts(root, payload)["diff_sha256"]
    envelope = approved_v2_envelope(
        root,
        capability="concept.create",
        payload={"record": payload, "expected_diff_sha256": expected_diff_sha256},
        artifact_ids=["registry-concepts"],
        idempotency_key=key,
        expected_snapshot=expected_snapshot,
    )
    if expected_revisions is not None:
        envelope["expected_revisions"] = expected_revisions
        from learning_os.store.contracts.gateway import intent_sha256

        envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    return run_v2_capability(root, envelope)


def test_check_reports_paths_diff_snapshot_and_revision_without_writing(mini_repo: Path) -> None:
    before = (mini_repo / "knowledge" / "concepts.yaml").read_bytes()
    payload = {
        "concepts": [{
            "id": "concept-sample-mean",
            "label": "Sample mean",
            "aliases": ["sample mean", "Stichprobenmittel"],
            "description": "Arithmetic mean of observed samples.",
            "domain_hints": ["statistics"],
        }]
    }
    checked = _check_concepts(mini_repo, payload)
    assert checked["ok"] is True
    assert checked["check"] is True
    assert checked["records"] == 1
    assert checked["paths"] == ["knowledge/concepts.yaml"]
    assert checked["diff"][0]["id"] == "concept-sample-mean"
    assert checked["diff"][0]["path"] == "knowledge/concepts.yaml"
    assert checked["diff_sha256"].startswith("sha256:")
    assert checked["expected_snapshot"].startswith("sha256:")
    assert checked["expected_revisions"] == {"registry-concepts": artifact_revision(mini_repo, "registry-concepts")}
    assert (mini_repo / "knowledge" / "concepts.yaml").read_bytes() == before


def test_check_names_the_nearest_topics_with_their_meaning(mini_repo: Path) -> None:
    """Whoever makes a topic sees in the same reply what it may already be."""
    checked = _check_concepts(mini_repo, {"concepts": [
        {"id": "concept-expected-loss", "label": "Expected loss", "aliases": ["erwarteter Verlust"]},
        {"id": "concept-quicksort", "label": "Quicksort"},
    ]})
    first, *_others = checked["nearest"]["concept-expected-loss"]
    assert first.startswith("Expected value (concept-expected-value): ")
    assert checked["nearest"]["concept-quicksort"] == []


def test_apply_commits_with_verified_evidence_and_immediate_inspect(mini_repo: Path) -> None:
    evidence = _attach_demo_book_evidence(mini_repo)
    concepts = [{
        "id": "concept-sample-mean",
        "label": "Sample mean",
        "aliases": ["sample mean", "Stichprobenmittel"],  # own lowercase label allowed
        "description": "Arithmetic mean of observed samples.",
        "domain_hints": ["statistics"],
        "description_evidence": [evidence],
    }]
    before_rev = artifact_revision(mini_repo, "registry-concepts")
    proc = _apply_concepts(mini_repo, concepts, key="create-with-evidence")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    body = json.loads(proc.stdout)
    assert body["ok"] is True
    assert body["replayed"] is False
    assert body["result"]["created"] == ["concept-sample-mean"]
    assert artifact_revision(mini_repo, "registry-concepts") == before_rev + 1

    # Inspect resolves immediately in the same transaction without a separate los generate.
    inspected = run_los(mini_repo, "inspect", "concept-sample-mean")
    assert inspected.returncode == 0, inspected.stderr + inspected.stdout
    assert json.loads(inspected.stdout)["title"] == "Sample mean"

    # Full validation + receipt drift stay completely clean.
    _sigs, errors = collect(mini_repo)
    assert errors == []
    chain = analyze_receipt_chain(mini_repo)
    assert chain.active_chain_breaks == []
    assert chain.unbaselined_drift == []


def test_replay_returns_original_receipt_idempotently(mini_repo: Path) -> None:
    payload = {"concepts": [{"id": "concept-sample-mean", "label": "Sample mean"}]}
    diff_sha = _check_concepts(mini_repo, payload)["diff_sha256"]
    envelope = approved_v2_envelope(
        mini_repo,
        capability="concept.create",
        payload={"record": payload, "expected_diff_sha256": diff_sha},
        artifact_ids=["registry-concepts"],
        idempotency_key="concept-replay",
    )
    first = run_v2_capability(mini_repo, envelope)
    second = run_v2_capability(mini_repo, envelope)
    assert first.returncode == 0, first.stderr + first.stdout
    assert second.returncode == 0, second.stderr + second.stdout
    b1, b2 = json.loads(first.stdout), json.loads(second.stdout)
    assert b1["replayed"] is False
    assert b2["replayed"] is True
    assert b2["transaction_id"] == b1["transaction_id"]
    assert artifact_revision(mini_repo, "registry-concepts") == 1
    doc = yaml.safe_load((mini_repo / "knowledge" / "concepts.yaml").read_text(encoding="utf-8"))
    assert [c["id"] for c in doc["concepts"]].count("concept-sample-mean") == 1


@pytest.mark.parametrize(
    "original_text",
    [
        (
            "# Concept registry header comment\n"
            "# Section: Probability\n"
            "concepts:\n"
            "- id: concept-expected-value\n"
            "  label: Expected value\n"
            "  aliases: [Erwartungswert, E-value]\n"
            "- id: concept-variance\n"
            "  label: Variance\n"
            "  aliases: [Varianz]\n"
        ),
        (
            "# Two-space indented consolidated registry\n"
            "concepts:\n"
            "  - id: concept-expected-value\n"
            "    label: Expected value\n"
            "    aliases: [Erwartungswert]\n"
            "  - id: concept-variance\n"
            "    label: Variance\n"
            "    aliases: [Varianz]\n"
        ),
    ],
)
def test_layout_1_populated_consolidated_preserves_existing_bytes(
    mini_repo: Path, original_text: str,
) -> None:
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"
    concepts_path.write_text(original_text, encoding="utf-8")

    proc = _apply_concepts(
        mini_repo,
        [{"id": "concept-sample-mean", "label": "Sample mean", "aliases": ["Stichprobenmittel"]}],
        key="layout-1",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    updated = concepts_path.read_text(encoding="utf-8")
    assert updated.startswith(original_text)
    assert "# Concept registry header comment" in updated or "# Two-space indented" in updated
    _sigs, errors = collect(mini_repo)
    assert errors == []


@pytest.mark.parametrize(
    "empty_text,clear_refs",
    [
        ("# Empty consolidated registry\nconcepts: []\n", True),
        ("# Empty inline comment\nconcepts: []  # initially empty\n", True),
    ],
)
def test_layout_2_empty_consolidated_inserts_while_preserving_comments(
    mini_repo: Path, empty_text: str, clear_refs: bool,
) -> None:
    if clear_refs:
        # Remove seed items referring to concept-expected-value / concept-variance cleanly in fixture
        write_yaml(mini_repo / "knowledge" / "concept-relations.yaml", {"relations": []})
        write_yaml(mini_repo / "sources" / "sources.yaml", {
            "sources": [{"id": "source-demo-book", "title": "Demo Book", "type": "book"}]
        })
        for md in (mini_repo / "knowledge" / "notes").rglob("*.md"):
            md.unlink()
        ws_ctx = mini_repo / "work" / "active" / "workspace-demo" / "CONTEXT.md"
        ws_ctx.write_text(
            "---\nid: workspace-demo\ntype: workspace\ntitle: Demo workspace\ncreated: 2026-07-16\nstatus: active\n---\n\n## Objective\n\nDemo.\n\n## Current Scope\n\nSmall.\n\n## Open Questions\n\nNone.\n\n## Next Action\n\nWait.\n",
            encoding="utf-8",
        )
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"
    concepts_path.write_text(empty_text, encoding="utf-8")

    proc = _apply_concepts(
        mini_repo,
        [{"id": "concept-sample-mean", "label": "Sample mean", "aliases": ["Stichprobenmittel"]}],
        key="layout-2",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    updated = concepts_path.read_text(encoding="utf-8")
    assert empty_text.splitlines()[0] in updated
    parsed = yaml.safe_load(updated)
    assert parsed == {
        "concepts": [{"id": "concept-sample-mean", "label": "Sample mean", "aliases": ["Stichprobenmittel"]}]
    }
    _sigs, errors = collect(mini_repo)
    assert errors == []


def test_layout_3_partitioned_registry_writes_per_concept_files(mini_repo: Path) -> None:
    (mini_repo / "knowledge" / "concepts.yaml").unlink()
    part_dir = mini_repo / "knowledge" / "concepts"
    write_yaml(part_dir / "concept-expected-value.yaml", {
        "concepts": [{"id": "concept-expected-value", "label": "Expected value", "aliases": ["Erwartungswert"]}]
    })
    write_yaml(part_dir / "concept-variance.yaml", {
        "concepts": [{"id": "concept-variance", "label": "Variance", "aliases": ["Varianz"]}]
    })

    proc = _apply_concepts(
        mini_repo,
        [
            {"id": "concept-sample-mean", "label": "Sample mean", "aliases": ["Stichprobenmittel"]},
            {"id": "concept-standard-error", "label": "Standard error", "aliases": ["Standardfehler"]},
        ],
        key="layout-3",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert not (mini_repo / "knowledge" / "concepts.yaml").exists()
    assert yaml.safe_load((part_dir / "concept-sample-mean.yaml").read_text(encoding="utf-8")) == {
        "concepts": [{"id": "concept-sample-mean", "label": "Sample mean", "aliases": ["Stichprobenmittel"]}]
    }
    assert yaml.safe_load((part_dir / "concept-standard-error.yaml").read_text(encoding="utf-8")) == {
        "concepts": [{"id": "concept-standard-error", "label": "Standard error", "aliases": ["Standardfehler"]}]
    }
    _sigs, errors = collect(mini_repo)
    assert errors == []


def test_layout_4_mixed_consolidated_and_partitioned_prevents_cross_collisions(mini_repo: Path) -> None:
    part_dir = mini_repo / "knowledge" / "concepts"
    write_yaml(part_dir / "concept-partitioned.yaml", {
        "concepts": [{"id": "concept-partitioned", "label": "Partitioned Concept", "aliases": ["SplitTerm"]}]
    })

    # Collision with partitioned alias is refused
    bad = _check_raw(mini_repo, {
        "concepts": [{"id": "concept-new-one", "label": "Fresh", "aliases": ["splitterm"]}]
    })
    assert bad.returncode != 0
    assert "concept-partitioned" in bad.stderr

    # Distinct concept appends cleanly to consolidated concepts.yaml
    proc = _apply_concepts(
        mini_repo,
        [{"id": "concept-sample-mean", "label": "Sample mean"}],
        key="layout-4",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    consolidated = yaml.safe_load((mini_repo / "knowledge" / "concepts.yaml").read_text(encoding="utf-8"))
    assert "concept-sample-mean" in {c["id"] for c in consolidated["concepts"]}
    assert not (part_dir / "concept-sample-mean.yaml").exists()


def _check_raw(root: Path, payload: dict):
    return run_los(root, "concept-create", "--record", json.dumps(payload), "--check")


@pytest.mark.parametrize(
    "bad_text",
    [
        'concepts: [{"id": "concept-expected-value", "label": "Expected value"}]\n',
        "concepts:\n  - id: concept-a\n    label: A\nextra_top_key: 1\n",
        "concepts:\n- id: concept-a\n  id: concept-b\n  label: DupKey\n",
        "",
    ],
)
def test_layout_5_unsupported_or_malformed_refuses_without_writing(
    mini_repo: Path, bad_text: str,
) -> None:
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"
    concepts_path.write_text(bad_text, encoding="utf-8")
    proc = _check_raw(mini_repo, {"concepts": [{"id": "concept-sample-mean", "label": "Sample mean"}]})
    assert proc.returncode != 0
    assert concepts_path.read_text(encoding="utf-8") == bad_text


def test_symlinked_registry_refuses_without_writing(mini_repo: Path, tmp_path: Path) -> None:
    target = tmp_path / "outside.yaml"
    target.write_text("concepts: []\n", encoding="utf-8")
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"
    concepts_path.unlink()
    concepts_path.symlink_to(target)
    proc = _check_raw(mini_repo, {"concepts": [{"id": "concept-sample-mean", "label": "Sample mean"}]})
    assert proc.returncode != 0
    assert target.read_text(encoding="utf-8") == "concepts: []\n"


def test_refuses_disallowed_fields_collisions_bad_evidence_and_guards(mini_repo: Path) -> None:
    evidence = _attach_demo_book_evidence(mini_repo)
    for bad in (
        {"id": "concept-a", "label": "A", "deprecated": True},
        {"id": "concept-a", "label": "A", "replaced_by": "concept-variance"},
        {"id": "concept-a", "label": "A", "extra_field": 123},
        {"id": "concept-expected-value", "label": "Another label"},
        {"id": "concept-a", "label": "  expected value  "},  # case/space label collision
        {"id": "concept-a", "label": "Fresh", "aliases": ["ERWARTUNGSWERT"]},  # alias collision
        {
            "id": "concept-a", "label": "Fresh", "description": "Desc",
            "description_evidence": [{**evidence, "file_sha256": "0" * 64}],
        },
        {
            "id": "concept-a", "label": "Fresh", "description": "Desc",
            "description_evidence": [{**evidence, "quote": "Not actually in the PDF"}],
        },
    ):
        res = _check_raw(mini_repo, {"concepts": [bad]})
        assert res.returncode != 0, bad

    # Intra-batch collision between two items in one batch
    intra = _check_raw(mini_repo, {
        "concepts": [
            {"id": "concept-a", "label": "Alpha", "aliases": ["beta term"]},
            {"id": "concept-b", "label": "Beta Term"},
        ]
    })
    assert intra.returncode != 0

    # Direct CLI apply without gateway is refused even with --approve
    direct = run_los(
        mini_repo, "concept-create",
        "--record", json.dumps({"concepts": [{"id": "concept-sample-mean", "label": "Sample mean"}]}),
        "--approve",
    )
    assert direct.returncode != 0

    # Stale expected_diff_sha256 is refused
    stale_diff = _apply_concepts(
        mini_repo,
        [{"id": "concept-sample-mean", "label": "Sample mean"}],
        key="stale-diff",
        expected_diff_sha256="sha256:" + "0" * 64,
    )
    assert stale_diff.returncode != 0


def test_crlf_registry_is_refused_not_normalized(mini_repo: Path) -> None:
    # read_text() would turn CRLF into LF before the byte-preservation check,
    # so a passing check would still rewrite every existing line ending.
    concepts_path = mini_repo / "knowledge" / "concepts.yaml"
    crlf = concepts_path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    concepts_path.write_bytes(crlf)
    proc = _check_raw(mini_repo, {"concepts": [{"id": "concept-sample-mean", "label": "Sample mean"}]})
    assert proc.returncode == 2, proc.stderr + proc.stdout
    assert "line endings" in proc.stdout + proc.stderr
    assert concepts_path.read_bytes() == crlf


def test_numeric_suffix_needs_its_base_in_registry_or_batch(mini_repo: Path) -> None:
    orphan = _check_raw(mini_repo, {"concepts": [{"id": "concept-sample-mean-2", "label": "Weighted sample mean"}]})
    assert orphan.returncode == 2, orphan.stderr + orphan.stdout
    assert "numeric suffix needs its base 'concept-sample-mean'" in orphan.stdout + orphan.stderr

    # The base may already exist in the registry ...
    registered = _check_concepts(mini_repo, {"concepts": [{"id": "concept-expected-value-2", "label": "Conditional expectation"}]})
    assert [row["id"] for row in registered["diff"]] == ["concept-expected-value-2"]

    # ... or arrive in the same batch, in either order.
    paired = _check_concepts(mini_repo, {"concepts": [
        {"id": "concept-sample-mean-2", "label": "Weighted sample mean"},
        {"id": "concept-sample-mean", "label": "Sample mean"},
    ]})
    assert [row["id"] for row in paired["diff"]] == ["concept-sample-mean-2", "concept-sample-mean"]


def test_batch_atomicity_eight_valid_ninth_fails_and_max_batch_20_boundary(mini_repo: Path) -> None:
    evidence = _attach_demo_book_evidence(mini_repo)
    before = (mini_repo / "knowledge" / "concepts.yaml").read_bytes()
    receipts_dir = mini_repo / "operations" / "transactions"
    before_receipts = set(receipts_dir.glob("transaction-*.yaml")) if receipts_dir.exists() else set()

    # Unsuffixed ids: a `-<n>` suffix without its base is refused on its own
    # (ID-SUFFIX), which would stop the batch before the ninth item is judged.
    names = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]
    eight_valid = [
        {
            "id": f"concept-batch-{name}",
            "label": f"Batch Concept {name}",
            "aliases": [f"Stapelkonzept {name}"],
            "description": f"Valid concept {name}.",
            "description_evidence": [evidence],
        }
        for name in names
    ]

    # Ninth has colliding alias
    ninth_collision = eight_valid + [{
        "id": "concept-batch-india",
        "label": "Batch Concept india",
        "aliases": ["erwartungswert"],
    }]
    r1 = _apply_concepts(
        mini_repo, ninth_collision, key="atomic-9-collision",
        expected_diff_sha256="sha256:" + "1" * 64,
    )
    assert r1.returncode != 0
    assert "concept-batch-india" in r1.stdout + r1.stderr
    assert (mini_repo / "knowledge" / "concepts.yaml").read_bytes() == before
    after_receipts_1 = set(receipts_dir.glob("transaction-*.yaml")) if receipts_dir.exists() else set()
    assert after_receipts_1 == before_receipts

    # Ninth has bad evidence
    ninth_bad_ev = eight_valid + [{
        "id": "concept-batch-india",
        "label": "Batch Concept india",
        "description": "Invalid evidence.",
        "description_evidence": [{**evidence, "quote": "Hallucinated quote"}],
    }]
    r2 = _apply_concepts(
        mini_repo, ninth_bad_ev, key="atomic-9-evidence",
        expected_diff_sha256="sha256:" + "2" * 64,
    )
    assert r2.returncode != 0
    assert "concept-batch-india" in r2.stdout + r2.stderr
    assert (mini_repo / "knowledge" / "concepts.yaml").read_bytes() == before
    assert artifact_revision(mini_repo, "registry-concepts") == 0

    # Batch size boundary: 21 refused, 20 succeeds atomically
    twenty_one = [{"id": f"concept-limit-n{i:02d}", "label": f"Limit {i}"} for i in range(1, 22)]
    assert _check_raw(mini_repo, {"concepts": twenty_one}).returncode != 0
    twenty = twenty_one[:20]
    ok_20 = _apply_concepts(mini_repo, twenty, key="limit-20")
    assert ok_20.returncode == 0, ok_20.stderr + ok_20.stdout
    assert len(yaml.safe_load((mini_repo / "knowledge" / "concepts.yaml").read_text())["concepts"]) == 22


def test_envelope_sealed_before_a_concurrent_create_is_refused(mini_repo: Path) -> None:
    """An envelope sealed earlier carries the old snapshot and revision.

    This covers an already sealed envelope only; resealing with
    ``--guards auto`` is a different journey, pinned by the next test.
    """
    c1 = [{"id": "concept-first", "label": "First Concept", "aliases": ["Erstes"]}]
    c2 = [{"id": "concept-second", "label": "Second Concept", "aliases": ["Zweites"]}]
    c2_payload = {"concepts": c2}
    c2_check = _check_concepts(mini_repo, c2_payload)
    stale_envelope = approved_v2_envelope(
        mini_repo,
        capability="concept.create",
        payload={"record": c2_payload, "expected_diff_sha256": c2_check["diff_sha256"]},
        artifact_ids=["registry-concepts"],
        idempotency_key="concurrent-second-stale",
    )

    # First transaction commits concurrently
    r1 = _apply_concepts(mini_repo, c1, key="concurrent-first")
    assert r1.returncode == 0, r1.stderr + r1.stdout

    # Replaying stale envelope against old snapshot/revision fails cleanly
    r2 = run_v2_capability(mini_repo, stale_envelope)
    assert r2.returncode != 0
    doc = yaml.safe_load((mini_repo / "knowledge" / "concepts.yaml").read_text(encoding="utf-8"))
    assert [c["id"] for c in doc["concepts"]] == ["concept-expected-value", "concept-variance", "concept-first"]


def _seal(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SEAL_TOOL), *args],
        capture_output=True, text=True, timeout=60,
    )


def test_preview_guards_go_stale_while_auto_guards_reseal_the_same_records(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """What the documented ``--guards auto`` seal does and does not hold.

    A check record keeps the guards of the preview it reviewed, so its
    envelope is refused (exit 3) once another create commits. ``--guards
    auto`` instead seals a
    new request against the registry at sealing time: only the exact records
    and destination (``expected_diff_sha256``) carry over from the preview.
    """
    c2_payload = {"concepts": [{"id": "concept-second", "label": "Second Concept"}]}
    preview = _check_concepts(mini_repo, c2_payload)
    payload = json.dumps({"record": c2_payload, "expected_diff_sha256": preview["diff_sha256"]})
    record = tmp_path / "c2-check.json"
    checked = _seal(
        "--root", str(mini_repo), "--capability", "concept.create", "--payload", payload,
        "--key", "c2-reviewed", "--guards", "auto", "--check-out", str(record),
    )
    assert checked.returncode == 0, checked.stderr + checked.stdout

    first = _apply_concepts(mini_repo, [{"id": "concept-first", "label": "First Concept"}], key="c1-between")
    assert first.returncode == 0, first.stderr + first.stdout

    # Sealing from the record copies the preview's snapshot and revision into
    # the envelope; the gateway then refuses it as a concurrency conflict.
    from_record = tmp_path / "c2-from-record.json"
    sealed = _seal(
        "--root", str(mini_repo), "--guards-from", str(record),
        "--request-id", "req-c2-reviewed", "--out", str(from_record),
    )
    assert sealed.returncode == 0, sealed.stderr + sealed.stdout
    stale = run_v2_capability(mini_repo, json.loads(from_record.read_text(encoding="utf-8")))
    assert stale.returncode == 3, stale.stderr + stale.stdout
    assert artifact_revision(mini_repo, "registry-concepts") == 1

    resealed = tmp_path / "c2-auto.json"
    fresh = _seal(
        "--root", str(mini_repo), "--capability", "concept.create", "--payload", payload,
        "--key", "c2-auto", "--request-id", "req-c2-auto", "--guards", "auto", "--out", str(resealed),
    )
    assert fresh.returncode == 0, fresh.stderr + fresh.stdout
    applied = run_v2_capability(mini_repo, json.loads(resealed.read_text(encoding="utf-8")))
    assert applied.returncode == 0, applied.stderr + applied.stdout
    assert artifact_revision(mini_repo, "registry-concepts") == 2
    doc = yaml.safe_load((mini_repo / "knowledge" / "concepts.yaml").read_text(encoding="utf-8"))
    assert [c["id"] for c in doc["concepts"]][-2:] == ["concept-first", "concept-second"]


def test_compositional_enrichment_workflow_e2e(mini_repo: Path, tmp_path: Path) -> None:
    """Prove concept.create -> note.revise -> concept.relations.change -> source.topics.revise -> retrieval."""
    evidence = _attach_demo_book_evidence(mini_repo)
    write_yaml(mini_repo / "curriculum" / "thematic-groups.yaml", {
        "thematic_groups": [{"id": "thematic-group-mathematics", "title": "Mathematics", "order": 1}]
    })
    write_yaml(mini_repo / "sources" / "topics.yaml", {
        "topics": [{"id": "topic-probability", "title": "Probability", "domain": "thematic-group-mathematics"}]
    })
    # Seed a schema-valid learner ability observation so we verify zero learner-progress change
    ability = {
        "id": "ability-demo-derive",
        "title": "Derive expected value",
        "claim": "Derive expectation from stated outcomes.",
        "conditions": ["finite discrete outcomes", "probabilities sum to one"],
        "evidence_spec": ["correct derivation"],
        "concept_ids": ["concept-expected-value"],
        "module_ids": [],
        "preparation_routes": [],
        "review": {"state": "reviewed", "reviewed_by": "fixture", "reviewed_on": "2026-09-23"},
    }
    write_yaml(mini_repo / "knowledge" / "abilities.yaml", {"abilities": [ability], "bridges": []})
    obs_path = mini_repo / "work" / "active" / "workspace-demo" / "ability-observations.jsonl"
    obs_row = {
        "id": "ability-observation-1",
        "ability_id": ability["id"],
        "ability_sha256": ability_fingerprint(ability),
        "claim": "Derived from definition.",
        "work_ref": "conversation://fixture/work-1",
        "confirmation_ref": "conversation://fixture/confirmation-1",
        "activity": "worked derivation",
        "result": "correct",
        "timestamp": "2026-09-23T10:01:00Z",
        "conditions": list(ability["conditions"]),
        "evidence_tags": list(ability["evidence_spec"]),
        "assistance": "none",
        "confirmed_by": "learner",
    }
    obs_before = json.dumps(obs_row, sort_keys=True) + "\n"
    obs_path.write_text(obs_before, encoding="utf-8")
    modules_before = (mini_repo / "records" / "modules.yaml").read_bytes()

    # 1. Create concept through concept.create
    c_res = _apply_concepts(
        mini_repo,
        [{
            "id": "concept-sample-mean",
            "label": "Sample mean",
            "aliases": ["sample mean", "Stichprobenmittel"],
            "description": "Empirical mean of a sample.",
            "domain_hints": ["statistics"],
            "description_evidence": [evidence],
        }],
        key="e2e-1-concept",
    )
    assert c_res.returncode == 0, c_res.stderr + c_res.stdout

    # 2. Attach newly created concept to existing knowledge note via note.revise
    revised_note = tmp_path / "note-demo-revised.md"
    revised_note.write_text(
        "---\n"
        "id: note-demo\n"
        "type: note\n"
        "title: Demo note\n"
        "created: 2026-07-16\n"
        "role: synthesis\n"
        "concepts: [concept-expected-value, concept-sample-mean]\n"
        "sources: [source-demo-book]\n"
        "---\n\n"
        "Body prose linking expected value and sample mean.\n",
        encoding="utf-8",
    )
    n_res = approved_v2_call(
        mini_repo,
        capability="note.revise",
        payload={
            "note_id": "note-demo",
            "file": str(revised_note),
            "file_sha256": file_sha256(revised_note),
        },
        artifact_ids=["note-demo"],
        idempotency_key="e2e-2-note",
    )
    assert n_res.returncode == 0, n_res.stderr + n_res.stdout

    # 3. Connect new concept semantically via concept.relations.change
    rel_res = approved_v2_call(
        mini_repo,
        capability="concept.relations.change",
        payload={
            "change": {
                "operations": [{
                    "action": "add",
                    "new": {
                        "from": "concept-sample-mean",
                        "type": "builds-on",
                        "to": "concept-expected-value",
                    },
                }]
            }
        },
        artifact_ids=["registry-concept-relations"],
        idempotency_key="e2e-3-rel",
    )
    assert rel_res.returncode == 0, rel_res.stderr + rel_res.stdout

    # 4. Classify supporting source via source.topics.revise
    t_payload = {"records": [{"id": "source-demo-book", "add": ["topic-probability"]}]}
    t_check = subprocess.run(
        [sys.executable, str(LOS), "--root", str(mini_repo), "source-topics-revise", "--record", json.dumps(t_payload), "--check"],
        capture_output=True, text=True, timeout=60,
    )
    assert t_check.returncode == 0, t_check.stderr + t_check.stdout
    t_diff_sha = json.loads(t_check.stdout)["diff_sha256"]
    t_res = approved_v2_call(
        mini_repo,
        capability="source.topics.revise",
        payload={"record": t_payload, "expected_diff_sha256": t_diff_sha},
        artifact_ids=["source-demo-book"],
        idempotency_key="e2e-4-topics",
    )
    assert t_res.returncode == 0, t_res.stderr + t_res.stdout

    # 5. Retrieve enriched knowledge across search, inspect, related and Atlas projection
    s_en = run_los(mini_repo, "search", "Sample mean")
    assert s_en.returncode == 0
    assert any(row["id"] == "concept-sample-mean" for row in json.loads(s_en.stdout))

    s_de = run_los(mini_repo, "search", "Stichprobenmittel")
    assert s_de.returncode == 0
    assert any(row["id"] == "concept-sample-mean" for row in json.loads(s_de.stdout))

    ins = run_los(mini_repo, "inspect", "concept-sample-mean")
    assert ins.returncode == 0
    assert json.loads(ins.stdout)["id"] == "concept-sample-mean"

    rel = run_los(mini_repo, "related", "concept-sample-mean")
    assert rel.returncode == 0, rel.stderr + rel.stdout
    assert "note-demo" in rel.stdout and "concept-expected-value" in rel.stdout

    repo = load_repo(mini_repo)
    generated = generate_all(repo)
    assert "atlas/cards/concept-sample-mean.md" in generated
    assert "note-demo" in generated["atlas/cards/concept-sample-mean.md"]
    assert "concept-sample-mean" in generated["concept-index.md"]
    assert "concept-sample-mean" in generated["concept-canvas.canvas"]
    manifest = json.loads(generated["manifest.json"])
    records_by_id = {entry["id"]: entry for entry in manifest["records"]}
    assert "concept-sample-mean" in records_by_id
    inspected_source = run_los(mini_repo, "inspect", "source-demo-book")
    assert inspected_source.returncode == 0
    assert json.loads(inspected_source.stdout)["topics"] == ["topic-probability"]
    assert records_by_id["source-demo-book"]["topics"] == ["topic-probability"]

    # 6. Verify revision ledger, receipt chain, validation and untouched learner progress
    assert artifact_revision(mini_repo, "registry-concepts") == 1
    assert artifact_revision(mini_repo, "note-demo") == 1
    assert artifact_revision(mini_repo, "registry-concept-relations") == 1
    assert artifact_revision(mini_repo, "source-demo-book") == 1
    chain = analyze_receipt_chain(mini_repo)
    assert chain.active_chain_breaks == []
    assert chain.unbaselined_drift == []
    _sigs, errors = collect(mini_repo)
    assert errors == []
    assert obs_path.read_text(encoding="utf-8") == obs_before
    assert (mini_repo / "records" / "modules.yaml").read_bytes() == modules_before
