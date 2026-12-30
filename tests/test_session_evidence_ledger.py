"""Tests for Milestone 4 hardened SessionEvidenceLedger & opt-in StudyBroker integration."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from learning_os.adapters.session_evidence_ledger import (
    DeliveryState,
    DetailLevel,
    SessionEvidenceLedger,
)
from learning_os.adapters.study_broker import StudyBroker

SHA_A = "sha256:" + "a" * 64
SHA_B = "sha256:" + "b" * 64
SHA_C = "sha256:" + "c" * 64


def _make_ledger(tmp_path: Path, *, session_id: str | None = None, reanchor: int = 10) -> SessionEvidenceLedger:
    return SessionEvidenceLedger(
        session_id=session_id or str(uuid.uuid4()),
        data_root=tmp_path,
        reanchor_turns=reanchor,
    )


def test_monotonic_detail_level_never_suppresses_higher_detail_read(tmp_path: Path) -> None:
    """Critique B fix: DISCOVERY_META card MUST NEVER suppress FULL card read."""
    ledger = _make_ledger(tmp_path)

    # Call 1: --explore memory delivers card-1 at DISCOVERY_META (no paraphrase)
    explore_payload = {
        "contract": "material-memory-explore-agent-v1",
        "sources": {"S1": {"material": "books/ml.pdf", "sha256": SHA_A, "title": "ML Book"}},
        "cards": [
            {"card": "card-1", "v": 1, "src": "S1", "pages": "pdf p. 489", "record_sha256": SHA_B},
        ],
    }
    out1 = ledger.apply_to_response(call_id="C01", command="material-search", payload=explore_payload)
    assert out1.deduped_items == 0
    assert ledger.inspect_state(("card", "card-1", "1"), SHA_B, DetailLevel.FULL) == DeliveryState.DELIVERED_LOWER_DETAIL

    # Call 2: material-cards requests FULL evidence (with paraphrase & pointers) -> MUST NOT BE SUPPRESSED!
    full_card_payload = {
        "contract": "material-cards-evidence-v1",
        "sources": {"S1": {"material": "books/ml.pdf", "file_sha256": SHA_A, "source_status": "ok"}},
        "results": [
            {
                "index": 0,
                "card": {
                    "card": "card-1", "version": 1, "src": "S1", "pages": "pdf p. 489",
                    "paraphrase": "FlashAttention uses SRAM tiling to avoid materializing the SxS HBM attention matrix and cuts memory traffic.",
                    "pointers": [{"page": 489, "kind": "application", "label": "Example 9.1 FlashAttention"}],
                    "record_sha256": SHA_B, "review": "unreviewed", "coverage_evidence": False,
                },
            }
        ],
    }
    out2 = ledger.apply_to_response(call_id="C02", command="material-cards", payload=full_card_payload)
    assert out2.changed_redeliveries == 0  # Same (material, sha256) across commands must NOT trigger false change!
    assert isinstance(out2.payload, dict)
    card2 = out2.payload["results"][0]["card"]
    assert "paraphrase" in card2 and "FlashAttention" in card2["paraphrase"]
    assert card2.get("ref") != "previously_delivered"

    # Call 3: duplicate FULL read of the exact same card/version/digest -> NOW safely deduplicated with reopen!
    out3 = ledger.apply_to_response(call_id="C03", command="material-cards", payload=full_card_payload)
    assert isinstance(out3.payload, dict)
    card3 = out3.payload["results"][0]["card"]
    assert card3["ref"] == "previously_delivered"
    assert card3["seen_in"] == "C02"
    assert card3["digest"] == SHA_B
    pin = card3["reopen"]
    assert pin["tool"] == "reopen"
    assert json.loads(ledger.reopen(pin["call_id"], pin["sha256"])) == card2
    full = {**full_card_payload, "contract": "material-cards-full-v1"}
    assert ledger.apply_to_response(call_id="C04", command="material-cards", payload=full).deduped_items == 0


def test_two_phase_commit_does_not_mark_truncated_items_delivered(tmp_path: Path) -> None:
    """Critique B fix: items cut off by max_chars MUST NOT be marked delivered."""
    ledger = _make_ledger(tmp_path)
    batch_payload = {
        "contract": "material-cards-evidence-v1",
        "sources": {"S1": {"material": "books/ddia.pdf", "file_sha256": SHA_A, "source_status": "ok"}},
        "results": [
            {
                "index": 0,
                "card": {
                    "card": "card-first", "version": 1, "src": "S1", "pages": "pdf p. 490",
                    "paraphrase": "Event time vs processing time windowing semantics for deterministic stream replay across restarts.",
                    "pointers": [], "record_sha256": SHA_B,
                },
            },
            {
                "index": 1,
                "card": {
                    "card": "card-second-truncated", "version": 1, "src": "S1", "pages": "pdf p. 495",
                    "paraphrase": "Stream-table enrichment with Change Data Capture local state avoids remote database round trips.",
                    "pointers": [], "record_sha256": SHA_C,
                },
            },
        ],
    }
    # The prefix of card-first survives, but its trailing fields do not.
    out1 = ledger.apply_to_response(
        call_id="C01", command="material-cards", payload=batch_payload, max_chars=430,
    )
    assert out1.was_truncated is True
    assert "card-first" in out1.displayed_text
    assert "card-second-truncated" not in out1.displayed_text
    assert out1.dropped_by_truncation >= 1

    # Neither item can be certified in an incomplete document.
    assert ledger.inspect_state(("card", "card-first", "1"), SHA_B, DetailLevel.FULL) == DeliveryState.NEVER_DELIVERED
    assert ledger.inspect_state(("card", "card-second-truncated", "1"), SHA_C, DetailLevel.FULL) == DeliveryState.NEVER_DELIVERED

    # A complete read delivers both.
    out2 = ledger.apply_to_response(call_id="C02", command="material-cards", payload=batch_payload)
    assert isinstance(out2.payload, dict)
    assert out2.payload == batch_payload
    assert "Change Data Capture" in out2.payload["results"][1]["card"]["paraphrase"]


def test_digest_mutation_forces_full_redelivery_with_changed_since(tmp_path: Path) -> None:
    ledger = _make_ledger(tmp_path)
    note_v1 = {
        "contract": "note-content", "note_id": "note-1", "offset": 0, "next_offset": None,
        "content_sha256": SHA_A,
        "content": "Version one of the canonical note with enough prose content to exceed deduplication threshold easily. " * 3,
    }
    note_v2 = {
        **note_v1, "content_sha256": SHA_B,
        "content": "Version two revised canonical note with updated derivations and new empirical evidence section content. " * 3,
    }
    out1 = ledger.apply_to_response(call_id="C01", command="note-read", payload=note_v1)
    assert out1.deduped_items == 0
    # Unchanged second read deduplicates with reopen
    out2 = ledger.apply_to_response(call_id="C02", command="note-read", payload=note_v1)
    assert isinstance(out2.payload, dict) and isinstance(out2.payload["content"], dict)
    assert out2.payload["content"]["seen_in"] == "C01"
    pin = out2.payload["content"]["reopen"]
    assert json.loads(ledger.reopen(pin["call_id"], pin["sha256"])) == note_v1["content"]
    # Mutated digest MUST redeliver in full with changed_since!
    out3 = ledger.apply_to_response(call_id="C03", command="note-read", payload=note_v2)
    assert out3.changed_redeliveries == 1
    assert isinstance(out3.payload, dict) and isinstance(out3.payload["content"], str)
    assert "Version two revised" in out3.payload["content"]
    assert out3.payload["changed_since"] == "C01"


def test_dossier_cross_unit_dedup_and_note_toc_dedup(tmp_path: Path) -> None:
    ledger = _make_ledger(tmp_path)
    shared_sm = "## Module Source Map\n" + ("- source-amls-ss26-lectures: Lectures 01-08 compilation & fusion.\n" * 6)
    d1 = {
        "contract": "unit-dossier", "unit_id": "unit-amls-l03", "module_id": "module-amls",
        "hashes": {"source-map": SHA_A},
        "content": "# Dossier L03\n\n## Unit Routes\nL03 algebraic rewrites.\n\n" + shared_sm,
    }
    d2 = {
        "contract": "unit-dossier", "unit_id": "unit-amls-l04", "module_id": "module-amls",
        "hashes": {"source-map": SHA_A},
        "content": "# Dossier L04\n\n## Unit Routes\nL04 SPOOF operator fusion.\n\n" + shared_sm,
    }
    r1 = ledger.apply_to_response(call_id="C11", command="dossier", payload=d1)
    r2 = ledger.apply_to_response(call_id="C12", command="dossier", payload=d2)
    assert r1.deduped_items == 0
    assert r2.deduped_items == 1
    assert isinstance(r2.payload, dict) and isinstance(r2.payload["content"], str)
    assert "L04 SPOOF operator fusion." in r2.payload["content"]
    assert "previously_delivered in C11" in r2.payload["content"]
    pin, _ = json.JSONDecoder().raw_decode(r2.payload["content"].split("reopen: ")[1])
    assert json.loads(ledger.reopen(pin["call_id"], pin["sha256"])) == shared_sm

    # Note section read follow-up deduplicates repeated inline TOC while delivering new section!
    toc_lines = [f"{i}:## Section {i} Title (L{i*10}-{i*10+9}, 900B)" for i in range(12)]
    n1 = {
        "contract": "note-section-read-v1", "note_id": "note-long", "content_sha256": SHA_A,
        "toc": toc_lines,
        "sections": [{"index": 2, "heading_path": "Sec 2", "section_sha256": SHA_B, "text": "Body of section 2." * 15}],
    }
    n2 = {
        "contract": "note-section-read-v1", "note_id": "note-long", "content_sha256": SHA_A,
        "toc": toc_lines,
        "sections": [{"index": 0, "heading_path": "Sec 0", "section_sha256": SHA_C, "text": "Body of section 0." * 15}],
    }
    ledger.apply_to_response(call_id="C20", command="note-read", payload=n1)
    out_n2 = ledger.apply_to_response(call_id="C21", command="note-read", payload=n2)
    assert isinstance(out_n2.payload, dict)
    assert "toc" not in out_n2.payload
    assert out_n2.payload["toc_ref"]["seen_in"] == "C20"
    pin = out_n2.payload["toc_ref"]["reopen"]
    assert json.loads(ledger.reopen(pin["call_id"], pin["sha256"])) == toc_lines
    complete = {**n1, "sections": [], "contract": "note-toc-v1", "toc": [*toc_lines, "more"]}
    assert ledger.apply_to_response(call_id="C22", command="note-read", payload=complete).payload == complete
    assert "Body of section 0." in out_n2.payload["sections"][0]["text"]


def test_reanchor_window_compaction_bypass_and_session_isolation(tmp_path: Path) -> None:
    # 1. Re-anchor turns & on_compaction()
    ledger = _make_ledger(tmp_path, reanchor=2)
    note = {
        "contract": "note-content", "note_id": "note-x", "offset": 0, "next_offset": None,
        "content_sha256": SHA_A, "content": "Substantive canonical note body text. " * 10,
    }
    ledger.apply_to_response(call_id="C01", command="note-read", payload=note)
    # Within reanchor=2 (turn 2 - turn 1 = 1 <= 2) -> deduped
    assert ledger.apply_to_response(call_id="C02", command="note-read", payload=note).deduped_items == 1
    # Advance past reanchor window (turns 3, 4 -> 4 - 1 = 3 > 2) -> auto-reanchored!
    ledger.apply_to_response(call_id="C03", command="status", payload={"ok": True})
    out_reanchor = ledger.apply_to_response(call_id="C04", command="note-read", payload=note)
    assert out_reanchor.deduped_items == 0
    assert isinstance(out_reanchor.payload, dict) and isinstance(out_reanchor.payload["content"], str)

    # bypass_dedup forces full redelivery immediately
    out_bypass = ledger.apply_to_response(
        call_id="C05", command="note-read", payload=note, bypass_dedup=True,
    )
    assert out_bypass.deduped_items == 0
    assert isinstance(out_bypass.payload, dict) and isinstance(out_bypass.payload["content"], str)

    # on_compaction() clears all entries
    cleared = ledger.on_compaction()
    assert cleared >= 1 and ledger.compaction_count == 1
    assert ledger.apply_to_response(call_id="C06", command="note-read", payload=note).deduped_items == 0

    # 2. Strict (session_id, data_root) isolation
    ledger_other = _make_ledger(tmp_path / "other_root")
    assert ledger_other.partition_key != ledger.partition_key
    assert ledger_other.inspect_state(("note", "note-x"), SHA_A, DetailLevel.FULL) == DeliveryState.NEVER_DELIVERED


def test_study_broker_opt_in_dedup_and_cleanup_on_close(mini_repo: Path) -> None:
    session_id = str(uuid.uuid4())
    note_payload = json.dumps({
        "contract": "note-content", "note_id": "note-demo", "offset": 0, "next_offset": None,
        "content_sha256": SHA_A, "content": "Substantive demo note content for broker testing. " * 8,
    })

    def fake_runner(_cmd: list[str], _cwd: Path, _env: dict[str, str], _stdin: str | None) -> tuple[int, str, str]:
        return 0, note_payload + "\n", ""

    # Default broker has session_dedup disabled
    broker_default = StudyBroker(mini_repo, session_id, runner=fake_runner)
    try:
        assert broker_default.evidence_ledger is None
        r1 = broker_default.handle_request({"tool": "los", "argv": ["note-read", "note-demo"]})
        r2 = broker_default.handle_request({"tool": "los", "argv": ["note-read", "note-demo"]})
        assert r1.stdout == r2.stdout
    finally:
        broker_default.close()

    # Opt-in broker enables in-memory dedup, compaction reset, and destroys state on close()
    broker_opt = StudyBroker(mini_repo, session_id, runner=fake_runner, session_dedup=True)
    try:
        assert broker_opt.evidence_ledger is not None
        r1 = broker_opt.handle_request({"tool": "los", "argv": ["note-read", "note-demo"]})
        r2 = broker_opt.handle_request({"tool": "los", "argv": ["note-read", "note-demo"]})
        assert r1.exit_code == 0 and r2.exit_code == 0
        assert len(r2.stdout) < len(r1.stdout)
        parsed2 = json.loads(r2.stdout)
        assert parsed2["content"]["seen_in"] == "C01"
        request = parsed2["content"]["reopen"]
        assert json.loads(broker_opt.handle_request(request).stdout) == json.loads(note_payload)["content"]
        assert broker_opt.handle_request({**request, "sha256": SHA_B}).exit_code != 0
        assert broker_opt.handle_request({**request, "call_id": "C02"}).exit_code != 0

        # Context compaction invalidates ledger -> next read delivers in full again
        assert broker_opt.notify_context_compaction() >= 1
        assert broker_opt.handle_request(request).exit_code != 0
        r3 = broker_opt.handle_request({"tool": "los", "argv": ["note-read", "note-demo"]})
        assert isinstance(json.loads(r3.stdout)["content"], str)
    finally:
        broker_opt.close()
    assert broker_opt.evidence_ledger is not None and broker_opt.evidence_ledger.entry_count() == 0


def test_windows_source_identity_and_bounds(tmp_path: Path) -> None:
    ledger = _make_ledger(tmp_path, reanchor=1000)
    note = {"contract": "note-content", "note_id": "n", "content_sha256": SHA_A,
            "offset": 4, "next_offset": 604, "content": "a" * 600}
    for i, patch in enumerate(({}, {"content": "a" * 601}, {"frontmatter_omitted": True},
                               {"content": "a" * 599 + "b"})):
        value = {**note, **patch}
        assert ledger.apply_to_response(call_id=f"C0{i}", command="note-read", payload=value).payload == value
    source = {"material": "A", "title": "book" * 100, "sha256": SHA_B}
    other = {**source, "material": "B"}
    for i, sources in enumerate(({"S1": source}, {"S1": other})):
        assert ledger.apply_to_response(call_id=f"C1{i}", command="material-search",
                                        payload={"sources": sources}).deduped_items == 0
    data = {"sources": {"S1": other, "S2": source}, "leads": [{"nested": {"src": "S2"}}]}
    out = ledger.apply_to_response(call_id="C12", command="material-search", payload=data)
    assert out.deduped_items == 2 and isinstance(out.payload, dict)
    assert out.payload["leads"] == data["leads"]
    assert out.payload["sources"]["S2"]["seen_in"] == "C10"
    assert out.payload["sources"]["S2"]["src"] == "S1"
    for i in range(300):
        ledger.apply_to_response(call_id=f"C{i+20}", command="note-read", payload={**note, "note_id": str(i)})
    assert ledger.entry_count() == 256
    enormous = {**note, "content": "z" * 2_097_153}
    for call in ("C321", "C322"):
        assert not ledger.apply_to_response(call_id=call, command="note-read", payload=enormous).deduped_items
