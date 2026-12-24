"""Practice extraction, verification gesture and bounded read (P6).

Synthetic notes in the four exercised dialects, one real PDF page, and the
actual GatewayEnvelopeV2 transaction — never learner records.
"""
import hashlib
import json
import os
import re
import subprocess
import sys

import pytest
import yaml
from conftest import REPO_ROOT
from gateway_helpers import (
    approved_v2_envelope,
    run_v2_capability,
)
from repo_builders import PRACTICE_BANK_SOLUTION as BANK_SOLUTION
from repo_builders import PRACTICE_QUOTE as QUOTE
from repo_builders import practice_base_record as _base_record
from repo_builders import practice_binding as _binding
from repo_builders import practice_note as _note
from repo_builders import practice_pdf_bytes as _pdf_bytes
from repo_builders import record_practice_verification as _record
from repo_builders import reviewed_practice_digest as _reviewed_digest
from repo_builders import run_los

from learning_os.store.contracts.gateway import intent_sha256

BANK_ANSWER = """\
**B1. Capital of France?**
<details>
<summary>Answer</summary>
Paris
</details>
"""

MOCK = """\
## Questions

**A1. First mock question?**

**A2. Second mock question?**

# ANSWER KEY

**A1. First keyed answer**

**A2. Second keyed answer**
"""

EXAM = """\
## Timed round

### Q1. Timed question one?

## Optional examiner follow-ups

1. **Follow-up question one?**

## Solutions and marking guide

### Q1. solution

Timed answer one.

## Follow-up solution sketches

1. Follow-up sketch one.
"""

def test_status_method_pairing_has_one_source():
    # K-1: the handler admits exactly the store's pairing — no second literal
    # to drift. disputed/unverified are recordable via explicit-review (they
    # need no stored proof) and the store recompute honors the same table.
    from learning_os.app.handlers import practice as practice_handler
    from learning_os.store import practice as practice_store
    assert practice_handler.METHOD_FOR_STATUS is practice_store.METHOD_FOR_STATUS
    assert practice_store.METHOD_FOR_STATUS == {
        "source-matched": "official-source",
        "cross-checked": "independent-solve",
        "confirmed": "explicit-review",
        "disputed": "explicit-review",
        "unverified": "explicit-review",
    }


def test_four_dialects_extract_deterministically(mini_repo):
    from learning_os.domain.practice import extract_items

    cases = [
        ("note-a", "exercise-bank", BANK_SOLUTION, ["note-a#A1", "note-a#A2"]),
        ("note-b", "exercise-bank", BANK_ANSWER, ["note-b#B1"]),
        ("note-c", "mock-exam", MOCK, ["note-c#A1", "note-c#A2"]),
        ("note-d", "mock-exam", EXAM, ["note-d#F1", "note-d#Q1"]),
    ]
    for note_id, role, body, ids in cases:
        result = extract_items(note_id, role, body)
        assert not result.diagnostics, (note_id, result.diagnostics)
        assert [item.item_id for item in result.items] == ids
    other = extract_items("note-a", "synthesis", BANK_SOLUTION)
    assert other.items == [] and other.diagnostics == []


def test_duplicate_orphan_and_unsupported_stay_ineligible(mini_repo):
    from learning_os.domain.practice import extract_items

    dup = extract_items("note-a", "exercise-bank",
                        BANK_SOLUTION + "\n**A1. Again?**\n<details>\n"
                        "<summary>Solution</summary>\n4\n</details>\n")
    assert any(d.reason == "duplicate label" for d in dup.diagnostics)
    orphan = extract_items("note-c", "mock-exam",
                           MOCK.replace("**A2. Second keyed answer**",
                                        "**A3. Orphaned answer**"))
    repeated_key = extract_items("note-c", "mock-exam", MOCK + "\n**A1. Duplicated key**")
    assert any(d.reason == "duplicate label" for d in repeated_key.diagnostics)
    incomplete_exam = extract_items("note-d", "mock-exam",
                                    EXAM.replace("## Follow-up solution sketches", "## Other"))
    assert incomplete_exam.diagnostics[0].reason == "incomplete optional exam sections"
    assert any(d.reason == "orphan answer with no question"
               for d in orphan.diagnostics)
    bad = extract_items("note-a", "exercise-bank", "Just prose, no items.")
    assert bad.diagnostics[0].reason == "unsupported markup"
    opened = extract_items("note-a", "exercise-bank",
                           "**C1. [open] Not finished yet**\n")
    assert opened.items == [] and opened.diagnostics == []


def test_a_bold_label_inside_an_answer_is_not_a_question(mini_repo):
    """A line-leading bold label inside a details answer stays answer text.

    Shaped like the AML L09 bank's D6, whose answer opens with
    `**L1 (Lasso)**`: the item survives with its whole answer and no `L1`
    question is invented (UI audit PRA-01, 2026-12-05).
    """
    from learning_os.domain.practice import extract_items

    bank = """\
**D5.** Explain how high `λ` reduces variance.

<details><summary>Solution</summary>

High `λ` shrinks the weights.
</details>

**D6.** L1 vs L2: which zeroes weights, and why geometrically?

<details><summary>Solution</summary>

**L1 (Lasso)** zeroes them: its constraint region has corners on the axes.
**L2 (Ridge)** has a round region, so weights become small but nonzero.
</details>

**D7.** Describe dropout.

<details><summary>Solution</summary>

Train: drop nodes. **Test: all nodes kept.**
</details>
"""
    result = extract_items("note-bank", "exercise-bank", bank)
    assert not result.diagnostics, result.diagnostics
    assert [item.label for item in result.items] == ["D5", "D6", "D7"]
    d6 = next(item for item in result.items if item.label == "D6")
    assert d6.solution.startswith("**L1 (Lasso)** zeroes them")
    assert "**L2 (Ridge)**" in d6.solution


def test_a_mock_exam_may_head_its_key_solutions(mini_repo):
    from learning_os.domain.practice import extract_items

    aliased = MOCK.replace("# ANSWER KEY", "# Solutions")
    result = extract_items("note-c", "mock-exam", aliased)
    assert not result.diagnostics, result.diagnostics
    assert [item.item_id for item in result.items] == ["note-c#A1", "note-c#A2"]
    assert result.items[0].solution == "**A1. First keyed answer**"
    both = extract_items("note-c", "mock-exam", MOCK + "\n# Solutions\n")
    assert both.items == []
    assert [d.reason for d in both.diagnostics] == ["multiple key formats"]
    # The alias belongs to mock exams only; a bank keeps its own dialects.
    bank = extract_items("note-a", "exercise-bank", BANK_SOLUTION + "\n# Solutions\n")
    assert [item.label for item in bank.items] == ["A1", "A2"]


def test_source_matched_record_and_context_round_trip(mini_repo):
    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    envelope = approved_v2_envelope(
        mini_repo, capability="practice.verification.record",
        payload={"record": _base_record(binding)},
        artifact_ids=["registry-practice-index", "note-practice-bank"],
        idempotency_key="record-a1")
    envelope["approval"]["kind"] = "direct-user-gesture"
    envelope["channel"] = "codex"
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    machine = run_v2_capability(mini_repo, envelope)
    assert machine.returncode == 2 and json.loads(machine.stdout)["error"]["code"] == "UNCONFIRMED"
    assert not (mini_repo / "knowledge/practice-index.yaml").exists()

    envelope["channel"] = "ui"
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    registry = mini_repo / "knowledge/practice-index.yaml"
    receipts = mini_repo / "operations/transactions"
    before_receipts = {path.name: path.read_bytes() for path in receipts.glob("transaction-*.yaml")}
    refused = run_v2_capability(mini_repo, envelope, ingress_command="capability")
    assert refused.returncode == 2
    assert "the LearningOS app" in json.loads(refused.stdout)["error"]["message"]
    assert not registry.exists()
    assert {path.name: path.read_bytes() for path in receipts.glob("transaction-*.yaml")} == before_receipts

    result = run_v2_capability(mini_repo, envelope)
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = yaml.safe_load((mini_repo / json.loads(result.stdout)["receipt_path"]).read_text())
    assert receipt["metadata"]["ingress"] == "ui-ingress"
    assert "delegation_sha256" not in receipt["metadata"]

    sidecar = yaml.safe_load(
        (mini_repo / "knowledge/practice-index.yaml").read_text())
    [row] = sidecar["items"]
    assert row["status"] == "source-matched"
    assert row["source_bindings"] == [binding]
    assert row["verifications"][0]["method"] == "official-source"

    out = run_los(mini_repo, "practice-context", "note-practice-bank")
    assert out.returncode == 0, out.stdout + out.stderr
    data = json.loads(out.stdout)
    first = data["items"][0]
    assert first["status"] == "source-matched" and first["checked"] is True
    assert "solution" not in first and "4" != first.get("solution")

    # Replaying the same envelope writes nothing twice (idempotent gateway).
    again = run_v2_capability(mini_repo, envelope)
    assert again.returncode == 0, again.stdout + again.stderr
    assert json.loads(again.stdout)["replayed"] is True
    sidecar = yaml.safe_load(
        (mini_repo / "knowledge/practice-index.yaml").read_text())
    assert len(sidecar["items"][0]["verifications"]) == 1


def test_stale_row_unknown_concept_and_method_mismatch_refuse(mini_repo):
    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    ok = _record(mini_repo, _base_record(binding), "record-first")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    stale = _record(mini_repo, _base_record(binding), "record-stale")
    assert stale.returncode != 0
    unknown = _record(mini_repo, _base_record(
        binding, item_id="note-practice-bank#A2",
        expected_old=None, concept_ids=["concept-missing"]), "record-unknown")
    assert unknown.returncode != 0
    mismatch = _record(mini_repo, _base_record(
        binding, item_id="note-practice-bank#A2",
        expected_old=None, method="explicit-review"), "record-mismatch")
    assert mismatch.returncode != 0


def test_changed_answer_unverifies_and_quote_is_checked(mini_repo):
    path = _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    assert _record(mini_repo, _base_record(binding), "record-quote").returncode == 0
    # A quote that is not on the pinned page refuses before any write.
    bad = dict(binding, quote="This sentence is not in the book.")
    refused = _record(mini_repo, _base_record(
        bad, item_id="note-practice-bank#A2", expected_old=None), "record-bad-quote")
    assert refused.returncode != 0
    # Editing the canonical answer makes the stored row stale on read.
    path.write_text(path.read_text().replace("\n4\n", "\nFour\n"), encoding="utf-8")
    out = run_los(mini_repo, "practice-context", "note-practice-bank")
    data = json.loads(out.stdout)
    first = data["items"][0]
    assert first["status"] == "unverified" and first["checked"] is False
    assert "content changed" in " ".join(first["ineligibility"])


def test_no_direct_cli_bypass(mini_repo):
    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    result = run_los(
        mini_repo, "practice-verification-record", "--record",
        json.dumps(_base_record(_binding(mini_repo))))
    assert result.returncode != 0
    assert not (mini_repo / "knowledge/practice-index.yaml").exists()


def test_reviewed_digest_must_match_the_current_item(mini_repo):
    """The proof binds what was reviewed; a person never types a digest."""
    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    wrong = _record(mini_repo, _base_record(binding, artifact_sha256="c" * 64), "record-wrong")
    assert wrong.returncode != 0
    assert "reviewed item content differs" in wrong.stdout + wrong.stderr
    assert not (mini_repo / "knowledge/practice-index.yaml").exists()
    # A hand-edited sidecar whose proof names other content reads unverified.
    assert _record(mini_repo, _base_record(binding), "record-right").returncode == 0
    path = mini_repo / "knowledge/practice-index.yaml"
    data = yaml.safe_load(path.read_text())
    data["items"][0]["verifications"][0]["artifact_sha256"] = "d" * 64
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    first = json.loads(run_los(mini_repo, "practice-context", "note-practice-bank").stdout)["items"][0]
    assert first["checked"] is False
    assert "different item content" in " ".join(first["ineligibility"])


def test_core_pins_the_pdf_digest_when_the_binding_omits_it(mini_repo):
    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    typed = {key: value for key, value in binding.items() if key != "file_sha256"}
    result = _record(mini_repo, _base_record(typed), "record-no-digest")
    assert result.returncode == 0, result.stdout + result.stderr
    [row] = yaml.safe_load((mini_repo / "knowledge/practice-index.yaml").read_text())["items"]
    assert row["source_bindings"] == [binding]
    assert list(row["source_bindings"][0]) == list(binding)


def test_one_problem_item_does_not_block_its_siblings(mini_repo):
    """Gated per item: 27 of 57 real banks carry at least one diagnostic."""
    body = BANK_SOLUTION + "\n**A3. Unanswered and not marked open**\n"
    _note(mini_repo, "note-practice-bank", "exercise-bank", body)
    binding = _binding(mini_repo)
    ok = _record(mini_repo, _base_record(binding), "record-sibling")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    blocked = _record(mini_repo, _base_record(
        binding, item_id="note-practice-bank#A3", artifact_sha256="c" * 64),
        "record-problem")
    assert blocked.returncode != 0
    assert "A3 is ambiguous or unsupported" in blocked.stdout + blocked.stderr
    data = json.loads(run_los(mini_repo, "practice-context", "note-practice-bank").stdout)
    assert [item["item_id"] for item in data["items"]] == [
        "note-practice-bank#A1", "note-practice-bank#A2"]
    assert data["items"][0]["checked"] is True
    assert any("A3" in line for line in data["diagnostics"])

    from learning_os.store.loading import load_repo
    from learning_os.store.practice import checked_practice_by_note

    checked = checked_practice_by_note(load_repo(mini_repo))
    assert [e.item.item_id for e in checked["note-practice-bank"]] == ["note-practice-bank#A1"]


def test_practice_context_places_items_and_skipped_entries_on_note_lines(mini_repo):
    """The app opens the note at an item's question without parsing Markdown.

    Core reports each item's 1-based file line and each diagnostic as a
    label, reason and line (UI audit PRA-04/PRA-05, 2026-12-05).
    """
    body = BANK_SOLUTION + "\n**A3. Unanswered and not marked open**\n"
    path = _note(mini_repo, "note-practice-bank", "exercise-bank", body)
    lines = path.read_text(encoding="utf-8").splitlines()
    data = json.loads(run_los(mini_repo, "practice-context", "note-practice-bank").stdout)
    placed = {item["label"]: item["line"] for item in data["items"]}
    assert lines[placed["A1"] - 1].startswith("**A1. What is 2+2?**")
    assert lines[placed["A2"] - 1].startswith("**A2. What is 3+3?**")
    [skipped] = data["skipped"]
    assert skipped["label"] == "A3" and skipped["reason"] == "labeled item has no details answer"
    assert lines[skipped["line"] - 1].startswith("**A3. Unanswered")
    assert data["diagnostics"] == ["A3: labeled item has no details answer"]


def test_cross_checked_and_unquoted_source_matched_are_refused(mini_repo):
    """Review 2026-11-23 P2: no self-attested comparison, no page-only proof."""
    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    crossed = _record(mini_repo, _base_record(
        None, new_status="cross-checked", method="independent-solve",
        comparison_sha256="e" * 64), "record-cross-checked")
    assert crossed.returncode != 0
    assert "cross-checked cannot be recorded" in crossed.stdout + crossed.stderr
    unquoted = {key: value for key, value in binding.items() if key != "quote"}
    paged = _record(mini_repo, _base_record(unquoted), "record-page-only")
    assert paged.returncode != 0
    assert "needs an excerpt of the official answer" in paged.stdout + paged.stderr
    assert not (mini_repo / "knowledge/practice-index.yaml").exists()

    # Rows written before these rules read unverified, never checked.
    assert _record(mini_repo, _base_record(binding), "record-quoted").returncode == 0
    path = mini_repo / "knowledge/practice-index.yaml"
    data = yaml.safe_load(path.read_text())
    row = data["items"][0]
    del row["verifications"][0]["source_binding"]["quote"]
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    first = json.loads(run_los(mini_repo, "practice-context", "note-practice-bank").stdout)["items"][0]
    assert first["checked"] is False and "no excerpt" in " ".join(first["ineligibility"])
    row["status"] = "cross-checked"
    row["verifications"].append({**row["verifications"][0], "method": "independent-solve",
                                 "source_binding": None, "comparison_sha256": "e" * 64})
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    first = json.loads(run_los(mini_repo, "practice-context", "note-practice-bank").stdout)["items"][0]
    assert first["checked"] is False
    assert "no stored independent comparison" in " ".join(first["ineligibility"])


def test_a_fabricated_stored_excerpt_reads_unverified(mini_repo):
    """Second review, 2026-11-23: read-back re-verifies the excerpt on the page."""
    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    assert _record(mini_repo, _base_record(binding), "record-before-edit").returncode == 0
    path = mini_repo / "knowledge/practice-index.yaml"
    data = yaml.safe_load(path.read_text())
    row = data["items"][0]
    fabricated = "This sentence was never printed in the book."
    row["source_bindings"][0]["quote"] = fabricated
    row["verifications"][0]["source_binding"]["quote"] = fabricated
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    first = json.loads(run_los(mini_repo, "practice-context", "note-practice-bank").stdout)["items"][0]
    assert first["checked"] is False and first["status"] == "unverified"
    assert "does not appear verbatim" in " ".join(first["ineligibility"])


def test_bindings_resolve_through_the_flat_alias_tree(mini_repo, tmp_path):
    """Live layout: materials/.flat/<source> is a symlink into the topic tree.

    Requiring the resolved file to stay under .flat refused every real
    material; Core's rule is that every hop stays inside materials/.
    """
    import os
    import shutil

    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    materials = mini_repo.parent / "materials"
    topic = materials / "mathematics" / "demo-book"
    topic.parent.mkdir(parents=True)
    shutil.move(str(materials / "source-demo-book"), str(topic))
    (materials / ".flat").mkdir()
    os.symlink("../mathematics/demo-book", materials / ".flat" / "source-demo-book")
    ok = _record(mini_repo, _base_record(binding), "record-through-flat")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    first = json.loads(run_los(mini_repo, "practice-context", "note-practice-bank").stdout)["items"][0]
    assert first["checked"] is True, first["ineligibility"]

    # An alias that leaves materials/ is refused, on write and on read.
    outside = tmp_path / "elsewhere"
    shutil.copytree(topic, outside)
    (materials / ".flat" / "source-demo-book").unlink()
    os.symlink(str(outside), materials / ".flat" / "source-demo-book")
    first = json.loads(run_los(mini_repo, "practice-context", "note-practice-bank").stdout)["items"][0]
    assert first["checked"] is False
    escaped = _record(mini_repo, _base_record(
        binding, item_id="note-practice-bank#A2"), "record-escaping-alias")
    assert escaped.returncode != 0


def test_practice_context_omits_stored_quote_and_round_trips_expected_old(mini_repo, tmp_path):
    import shutil

    path = _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    assert _record(mini_repo, _base_record(binding), "record-redact-init").returncode == 0
    raw_row = yaml.safe_load((mini_repo / "knowledge/practice-index.yaml").read_text())["items"][0]
    assert raw_row["source_bindings"][0]["quote"] == binding["quote"]

    ctx_out = run_los(
        mini_repo, "practice-context", "note-practice-bank",
        "--item-id", "note-practice-bank#A1")
    assert ctx_out.returncode == 0, ctx_out.stdout + ctx_out.stderr
    stored_row = json.loads(ctx_out.stdout)["items"][0]["stored_row"]
    assert stored_row is not None
    assert "quote" not in stored_row["source_bindings"][0]
    assert "quote" not in stored_row["verifications"][0]["source_binding"]

    path.write_text(path.read_text().replace("\n4\n", "\nFour\n"), encoding="utf-8")
    digest_after = _reviewed_digest("note-practice-bank#A1", path.read_text().split("\n---\n", 1)[1])

    # Clone identical starting state (including sibling materials/) so both accepted
    # forms of expected_old are proven against the exact same starting revision.
    clone_base = tmp_path / "same-start"
    shutil.copytree(mini_repo.parent, clone_base)
    clone_repo = clone_base / "repository"

    # A raw row with a different quote must still be rejected.
    wrong_quote_row = json.loads(json.dumps(raw_row))
    wrong_quote_row["source_bindings"][0]["quote"] = "tampered quote"
    wrong_quote = _record(
        mini_repo,
        _base_record(
            None, expected_old=wrong_quote_row, new_status="confirmed", method="explicit-review",
            artifact_sha256=digest_after),
        "record-wrong-quote-old",
    )
    assert wrong_quote.returncode != 0
    assert "expected old verification row no longer matches" in wrong_quote.stdout + wrong_quote.stderr

    # Accepted form 1: redacted stored_row from practice.context.
    redacted_ok = _record(
        mini_repo,
        _base_record(
            None, expected_old=stored_row, new_status="confirmed", method="explicit-review",
            artifact_sha256=digest_after),
        "record-redacted-old",
    )
    assert redacted_ok.returncode == 0, redacted_ok.stdout + redacted_ok.stderr

    # Accepted form 2: exact raw row straight from knowledge/practice-index.yaml.
    raw_ok = _record(
        clone_repo,
        _base_record(
            None, expected_old=raw_row, new_status="confirmed", method="explicit-review",
            artifact_sha256=digest_after),
        "record-raw-old",
    )
    assert raw_ok.returncode == 0, raw_ok.stdout + raw_ok.stderr


def test_unreadable_or_symlinked_sidecar_fails_cleanly(mini_repo, tmp_path):
    import os

    import pytest

    from learning_os.app.outcomes import classify, exit_for, refusal_from_failure
    from learning_os.derive.projection.atlas_boards import build_atlas_boards
    from learning_os.domain.failures import PracticeSidecarUnreadable, TransactionFailure
    from learning_os.store.loading import load_repo

    assert not issubclass(PracticeSidecarUnreadable, ValueError)
    assert not issubclass(PracticeSidecarUnreadable, TransactionFailure)
    assert classify(PracticeSidecarUnreadable("bad"), "cli") is not None
    assert exit_for(PracticeSidecarUnreadable("bad"), "cli") == 2
    assert refusal_from_failure(PracticeSidecarUnreadable("bad")) == ("VALIDATION_FAILED", False)

    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    assert _record(mini_repo, _base_record(binding), "record-before-corrupt").returncode == 0

    sidecar = mini_repo / "knowledge/practice-index.yaml"
    data = yaml.safe_load(sidecar.read_text(encoding="utf-8"))

    # Overlong quote violates maxLength schema: field & safe reason appear, secret excerpt never leaks.
    secret = "SECRET_EXCERPT_LEAK_GUARD_" + ("x" * 240)
    data["items"][0]["source_bindings"][0]["quote"] = secret
    data["items"][0]["verifications"][0]["source_binding"]["quote"] = secret
    sidecar.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    cli_res = run_los(mini_repo, "practice-context", "note-practice-bank")
    assert cli_res.returncode == 2
    assert "VALIDATION_FAILED" in cli_res.stderr
    assert "items.0.source_bindings.0.quote" in cli_res.stderr
    assert "exceeds maximum length" in cli_res.stderr
    assert "SECRET_EXCERPT_LEAK_GUARD" not in cli_res.stdout + cli_res.stderr

    gw_res = _record(
        mini_repo,
        _base_record(None, new_status="confirmed", method="explicit-review",
                     item_id="note-practice-bank#A2"),
        "gw-corrupt-sidecar",
    )
    assert gw_res.returncode == 2
    gw_json = json.loads(gw_res.stdout)
    assert gw_json["error"]["code"] == "VALIDATION_FAILED"
    assert gw_json["error"]["retryable"] is False
    assert "items.0.source_bindings.0.quote" in gw_json["error"]["message"]
    assert "exceeds maximum length" in gw_json["error"]["message"]
    assert "SECRET_EXCERPT_LEAK_GUARD" not in gw_res.stdout + gw_res.stderr

    with pytest.raises(PracticeSidecarUnreadable) as exc_info:
        build_atlas_boards(load_repo(mini_repo), {})
    assert "SECRET_EXCERPT_LEAK_GUARD" not in str(exc_info.value)

    # Malformed YAML near an excerpt also fails via PracticeSidecarUnreadable cleanly.
    sidecar.write_text(f"items: [\n  quote: {secret}\n", encoding="utf-8")
    malformed = run_los(mini_repo, "practice-context", "note-practice-bank")
    assert malformed.returncode == 2
    assert "practice-index unreadable" in malformed.stderr
    assert "SECRET_EXCERPT_LEAK_GUARD" not in malformed.stdout + malformed.stderr

    sidecar.unlink()
    outside = tmp_path / "external-sidecar.yaml"
    outside.write_text("items: []\n", encoding="utf-8")
    os.symlink(str(outside), sidecar)
    sym = run_los(mini_repo, "practice-context", "note-practice-bank")
    assert sym.returncode == 2
    assert "practice-index cannot be a symlink" in sym.stderr


def test_verified_binding_handles_dotted_dir_and_mismatched_file(mini_repo):
    from learning_os.store.loading import load_repo
    from learning_os.store.practice import verified_binding

    pdf = _pdf_bytes(QUOTE)
    materials = mini_repo.parent / "materials"
    dotted_dir = materials / "source-demo-book.v2"
    dotted_dir.mkdir(parents=True, exist_ok=True)
    dotted_pdf = dotted_dir / "book.pdf"
    dotted_pdf.write_bytes(pdf)
    binding = {
        "source_id": "source-demo-book",
        "material_relpath": "source-demo-book.v2/book.pdf",
        "file_sha256": hashlib.sha256(pdf).hexdigest(),
        "page": 1,
        "quote": QUOTE,
    }
    sources_path = mini_repo / "sources/sources.yaml"
    sources_data = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    sources_data["sources"][0]["material"] = "material://source-demo-book.v2"
    sources_path.write_text(yaml.safe_dump(sources_data, sort_keys=False), encoding="utf-8")
    assert verified_binding(load_repo(mini_repo), binding) is None

    # A registered source directory literally named packet.pdf resolves as a directory,
    # so bindings like packet.pdf/chapter.pdf remain accepted.
    packet_dir = materials / "packet.pdf"
    packet_dir.mkdir(parents=True, exist_ok=True)
    (packet_dir / "chapter.pdf").write_bytes(pdf)
    packet_binding = {
        **binding,
        "material_relpath": "packet.pdf/chapter.pdf",
    }
    sources_data["sources"][0]["material"] = "material://packet.pdf"
    sources_path.write_text(yaml.safe_dump(sources_data, sort_keys=False), encoding="utf-8")
    assert verified_binding(load_repo(mini_repo), packet_binding) is None

    (dotted_dir / "other.pdf").write_bytes(pdf)
    sources_data["sources"][0]["material"] = "material://source-demo-book.v2/other.pdf"
    sources_path.write_text(yaml.safe_dump(sources_data, sort_keys=False), encoding="utf-8")
    assert verified_binding(load_repo(mini_repo), binding) == "binding PDF does not match the registered source file"


def test_verified_page_returns_text_only_for_a_verified_binding(mini_repo):
    from learning_os.store.loading import load_repo
    from learning_os.store.practice import verified_binding, verified_page

    binding = _binding(mini_repo)
    repo = load_repo(mini_repo)
    text, problem = verified_page(repo, binding)
    assert problem is None and text is not None and QUOTE in text
    assert verified_binding(repo, binding) is None
    for bad, expected in (
        ({**binding, "source_id": "source-nobody"}, "unknown source"),
        ({**binding, "material_relpath": "source-demo-book/book.txt"}, "material PDF"),
        ({**binding, "file_sha256": "0" * 64}, "missing or its digest changed"),
        ({**binding, "page": 99}, "outside the pinned file"),
        ({**binding, "page": True}, "physical PDF page"),
    ):
        page_text, reason = verified_page(repo, bad)
        assert page_text is None and reason is not None and expected in reason


def test_extraction_balanced_details_fences_and_direct_offsets(mini_repo):
    from learning_os.domain.practice import content_sha256, extract_items

    # Bold-only-inside-<details> and bold-only-inside-fenced-code emit unsupported markup.
    inside_only = """\
Just narrative text.
<details><summary>Solution</summary>

**L1.** Hidden inside details only.
</details>

```markdown
**A1. Inside fence only**
<details><summary>Solution</summary>Fenced</details>
```
"""
    diag_only = extract_items("note-inside-only", "exercise-bank", inside_only)
    assert diag_only.items == []
    assert [(d.label, d.reason) for d in diag_only.diagnostics] == [(None, "unsupported markup")]

    # Inside-<details> bold labels neither duplicate nor shift outside skipped label lines.
    inside_dup = """\
**L1. Real outer unanswered**

**D6. Real question?**
<details><summary>Solution</summary>

**L1.** Comparison inside solution
**L1.** Repeated inside solution
</details>
"""
    dup_res = extract_items("note-inside-dup", "exercise-bank", inside_dup)
    assert [i.item_id for i in dup_res.items] == ["note-inside-dup#D6"]
    assert [(d.label, d.reason) for d in dup_res.diagnostics] == [("L1", "labeled item has no details answer")]
    assert dup_res.diagnostics[0].offset == inside_dup.index("**L1. Real outer unanswered**")

    # Nested closed <details> preserves full answer & nested bold stays excluded;
    # unclosed <details> in A1 stays malformed without hiding sibling A2;
    # fenced <details> inside question prompt is ignored cleanly.
    complex_bank = """\
**A1. Broken question?**
<details><summary>Solution</summary>
Unclosed outer answer
<details><summary>Inner</summary>**X1.** inner note</details>

**A2. Valid nested answer?**
```html
<details><summary>Solution</summary>Fake in code fence</details>
```
<details><summary>Solution</summary>
Outer start
<details><summary>Hint</summary>**H1.** inner bold</details>
Outer end
</details>
"""
    complex_res = extract_items("note-complex", "exercise-bank", complex_bank)
    assert [i.item_id for i in complex_res.items] == ["note-complex#A2"]
    assert [(d.label, d.reason) for d in complex_res.diagnostics] == [("A1", "malformed question or key")]
    assert complex_res.diagnostics[0].offset == complex_bank.index("**A1. Broken question?**")
    a2 = complex_res.items[0]
    assert "Outer start" in a2.solution and "Outer end" in a2.solution
    assert "<details><summary>Hint</summary>**H1.** inner bold</details>" in a2.solution
    assert "Fake in code fence" in a2.prompt
    assert content_sha256(a2.item_id, a2.prompt, a2.solution) == content_sha256("note-complex#A2", a2.prompt, a2.solution)


def test_practice_context_places_followup_f1_line_and_reads_note_once(mini_repo, monkeypatch):
    from pathlib import Path

    from learning_os.app.context import OpContext
    from learning_os.app.handlers.practice import practice_context
    from learning_os.domain.practice import content_sha256
    from learning_os.store.fingerprint import snapshot as _snapshot

    exam_with_f1_collision = """\
## Timed round

Intro prose list before follow-ups:
1. **Unrelated timed bullet one**

### Q1. Timed question one?

## Optional examiner follow-ups

1. **First follow-up without answer**
2. **Valid second follow-up?**

## Solutions and marking guide

### Q1. solution

Timed answer one.

## Follow-up solution sketches

2. Second follow-up sketch.
"""
    note_path = _note(mini_repo, "note-timed-f1", "mock-exam", exam_with_f1_collision)
    lines = note_path.read_text(encoding="utf-8").splitlines()
    snap = _snapshot(mini_repo)

    orig_read_text = Path.read_text
    note_reads = 0

    def counting_read_text(self, *args, **kwargs):
        nonlocal note_reads
        if self.resolve() == note_path.resolve():
            note_reads += 1
        return orig_read_text(self, *args, **kwargs)

    ctx = OpContext(
        root=mini_repo,
        operation="practice.context",
        channel="cli",
        invocation="porcelain",
        gateway=None,
    )
    ctx.repo()
    monkeypatch.setattr(Path, "read_text", counting_read_text)
    result = practice_context(ctx, {"note_id": "note-timed-f1", "expected_snapshot": snap}).payload
    # note.body already loaded by repo loader; note_context_entries reads note_path once total.
    assert note_reads == 1

    items_by_id = {item["item_id"]: item for item in result["items"]}
    assert lines[items_by_id["note-timed-f1#Q1"]["line"] - 1] == "### Q1. Timed question one?"
    assert lines[items_by_id["note-timed-f1#F2"]["line"] - 1] == "2. **Valid second follow-up?**"
    [skipped_f1] = result["skipped"]
    assert skipped_f1["label"] == "F1"
    assert skipped_f1["reason"] == "question with no keyed answer"
    assert lines[skipped_f1["line"] - 1] == "1. **First follow-up without answer**"

    # Invariance: standard BANK_SOLUTION digests match historical recipe.
    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    bank_res = json.loads(run_los(mini_repo, "practice-context", "note-practice-bank").stdout)
    assert bank_res["items"][0]["content_sha256"] == content_sha256(
        "note-practice-bank#A1", "**A1. What is 2+2?**", "4",
    )


def test_verification_hashes_and_quotes_one_read_of_the_pinned_bytes(
        mini_repo, monkeypatch):
    """The digest check and the quote extraction share one read (D11).

    Reproduces the closed gap deterministically: if verification hashed the
    file and then re-opened the path, a file swapped in between would be
    verified as one version and quoted as another. Here the path answers with
    different bytes on every read, so a second read would quote text that the
    digest never covered.
    """
    from learning_os.store import practice as practice_store
    from learning_os.store.loader import load_repo

    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)
    binding = _binding(mini_repo)
    honest = (mini_repo.parent / "materials" / "source-demo-book" / "book.pdf").read_bytes()
    impostor = _pdf_bytes("A sentence the reviewed digest never covered.")
    reads = []

    class _SwappingPath:
        def read_bytes(self):
            reads.append(1)
            return honest if len(reads) == 1 else impostor

    monkeypatch.setattr(practice_store, "material_file",
                        lambda repo, relative: _SwappingPath())
    problem = practice_store.verified_binding(load_repo(mini_repo), binding)
    assert problem is None, problem
    assert len(reads) == 1, f"verification read the pinned file {len(reads)} times"

    binding = dict(binding, quote="A sentence the reviewed digest never covered.")
    problem = practice_store.verified_binding(load_repo(mini_repo), binding)
    assert problem == "binding file is missing or its digest changed"
    assert len(reads) == 2


def test_callout_folds_match_details_hashes_with_code_table_and_quote():
    from learning_os.domain.practice import content_sha256, extract_items

    details_note = """\
**A1. Explain with code, table and quote.**
<details>
<summary>Solution</summary>
First line.

> Nested quote inside solution.

```python
def f(x):
    return x + 1
```

| col1 | col2 |
|---|---|
| a | b |
</details>

**A2. Short question.**
<details>
<summary>Answer</summary>
Exact answer.
</details>
"""
    callout_note = """\
**A1. Explain with code, table and quote.**

> [!success]- Solution
> First line.
>
> > Nested quote inside solution.
>
> ```python
> def f(x):
>     return x + 1
> ```
>
> | col1 | col2 |
> |---|---|
> | a | b |

**A2. Short question.**
> [!success]- Answer
> Exact answer.
"""
    mixed_note = """\
**A1. Explain with code, table and quote.**
<details>
<summary>Solution</summary>
First line.

> Nested quote inside solution.

```python
def f(x):
    return x + 1
```

| col1 | col2 |
|---|---|
| a | b |
</details>

**A2. Short question.**
> [!success]- Answer
> Exact answer.
"""
    ex_details = extract_items("note-folds", "exercise-bank", details_note)
    ex_callout = extract_items("note-folds", "exercise-bank", callout_note)
    ex_mixed = extract_items("note-folds", "exercise-bank", mixed_note)
    assert not ex_details.diagnostics
    assert not ex_callout.diagnostics
    assert not ex_mixed.diagnostics
    assert len(ex_details.items) == 2

    def hashes(ex):
        return [
            (
                item.item_id,
                item.prompt,
                item.solution,
                item.kind,
                content_sha256(item.item_id, item.prompt, item.solution),
            )
            for item in ex.items
        ]

    assert hashes(ex_callout) == hashes(ex_details)
    assert hashes(ex_mixed) == hashes(ex_details)

    # Diagnostic checks: bold label inside callout ignored, duplicate answer flagged, empty flagged.
    diag_note = """\
**A1. Two answers?**
<details>
<summary>Solution</summary>
First
</details>

> [!success]- Solution
> Second

**A2. Label inside callout:**

> [!success]- Solution
> > nested
> **L1. Inside solution**
> Done.

**A3. Empty callout:**
> [!success]- Solution
"""
    diag_ex = extract_items("note-diag", "exercise-bank", diag_note)
    reasons = {d.label: d.reason for d in diag_ex.diagnostics}
    assert reasons["A1"] == "multiple details answers"
    assert reasons["A3"] == "malformed question or key"
    assert [item.label for item in diag_ex.items] == ["A2"]


def test_practice_context_readable_mode_topics_lectures_and_note_fallback(mini_repo):
    from repo_builders import LOS, rich_fixture

    rich_fixture(mini_repo)
    _note(mini_repo, "note-practice-bank", "exercise-bank", BANK_SOLUTION)

    # 1. Topic name switches to readable list.
    topic_res = run_los(mini_repo, "practice-context", "Expected value", "--text")
    assert topic_res.returncode == 0, topic_res.stderr
    assert "Exercises on Expected value · concept-expected-value" in topic_res.stdout
    assert "Tasks that name it:" in topic_res.stdout
    assert "--text" in topic_res.stdout.splitlines()[-1]

    # 2. Lecture name lists its own collections and practice places.
    lec_res = run_los(mini_repo, "practice-context", "unit-demo-l01", "--text")
    assert lec_res.returncode == 0, lec_res.stderr
    assert "Exercises of Expected value · unit-demo-l01" in lec_res.stdout

    # 3. Note ID keeps today's JSON output even with --text.
    note_text = run_los(mini_repo, "practice-context", "note-practice-bank", "--text")
    note_json = run_los(mini_repo, "practice-context", "note-practice-bank", "--json")
    assert note_text.returncode == 0, note_text.stderr
    assert note_text.stdout == note_json.stdout
    assert json.loads(note_text.stdout)["contract"] == "practice-context-v1"

    # 4. Unknown query refuses with exit 2 and REPLIES 8 sentence.
    miss = run_los(mini_repo, "practice-context", "Zufallswald", "--text")
    assert miss.returncode == 2
    assert miss.stderr.strip() == (
        'No topic or lecture is called "Zufallswald". For words on a page: '
        '`material-search "Zufallswald" --also "the same in the other language" --text`'
    )

    # 5. Purity check passes under LOS_ARCH_RENDER_CHECK=1.
    pure = subprocess.run(
        [
            sys.executable, "-B", str(LOS), "--root", str(mini_repo),
            "practice-context", "Expected value", "--text",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "LOS_ARCH_RENDER_CHECK": "1"},
    )
    assert pure.returncode == 0, pure.stderr


@pytest.mark.full_repo
def test_real_repo_folds_and_practice_topic_queries(real_repo):
    from learning_os.domain.practice import content_sha256, extract_items

    practice_notes = [
        n for n in real_repo.notes.values()
        if n.meta.get("role") in ("exercise-bank", "mock-exam")
    ]
    assert len(practice_notes) == 59

    total = 0
    for note in practice_notes:
        orig = extract_items(note.id, note.meta.get("role"), note.body)
        total += len(orig.items)

        def to_callout(m):
            header = m.group(1)
            inner = m.group(2).strip("\r\n")
            quoted = "\n".join(f"> {line}" if line else ">" for line in inner.splitlines())
            return f"\n> [!success]- {header}\n{quoted}\n"

        converted = re.sub(
            r"\n*<details>\s*<summary>\s*(Solution|Answer)\s*</summary>\s*(.*?)</details>\s*",
            to_callout,
            note.body,
            flags=re.IGNORECASE | re.DOTALL,
        )
        fold_res = extract_items(note.id, note.meta.get("role"), converted)
        assert [
            (i.item_id, content_sha256(i.item_id, i.prompt, i.solution))
            for i in fold_res.items
        ] == [
            (i.item_id, content_sha256(i.item_id, i.prompt, i.solution))
            for i in orig.items
        ], note.id
    # 507 baseline tasks plus the 13 unlocked tasks of the two hand-folded
    # Betriebssysteme notes from the Step 2 data migration.
    assert total == 520

    mle = run_los(REPO_ROOT, "practice-context", "Maximum likelihood", "--text")
    assert mle.returncode == 0, mle.stderr
    assert "logistic regression" not in mle.stdout.lower()

    bp = run_los(
        REPO_ROOT, "practice-context", "Backpropagation",
        "--lecture", "unit-aml-l09", "--text",
    )
    assert bp.returncode == 0, bp.stderr
    other_hdr = "Other tasks of the open lecture, not sorted by topic. Read one before you offer it:"
    assert other_hdr in bp.stdout
    after_other = bp.stdout.split(other_hdr, 1)[1].split("Next:", 1)[0]
    assert "    C1:" in after_other
