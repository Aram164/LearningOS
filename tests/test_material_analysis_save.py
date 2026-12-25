"""Durable source-analysis notes: exact bytes, honest bindings, safe replay.

The handler owns authorship/review defaults, preserves body bytes verbatim
(including leading whitespace, CRLF, and Unicode), replays identical
requests, and refuses id collisions, frozen-hash mismatches, resolved
bindings to unregistered sources, and resolved bindings whose material is
unobservable or unrelated to its source.
"""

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
    approved_v2_cli,
    approved_v2_envelope,
    file_sha256,
    run_v2_capability,
)

from learning_os.store.fingerprint import canonical_fingerprint
from learning_os.store.loader import load_repo
from learning_os.store.material_analysis import binding_consistent, observe_local_material

NOTE_ID = "note-analysis-demo-pp1-3"
NOTE_PATH = "knowledge/notes/mathematics/note-analysis-demo-pp1-3.md"
BODY = "  \n# Demo analysis — Schmælzung\n\nLine one.\r\nLine two without final newline"


def _binding(**overrides):
    binding = {
        "resolution": "unresolved",
        "material": "demo/deck.pdf",
        "recorded_source_digest": "ab" * 32,
        "inspected_range": {"start": 1, "end": 3},
        "frozen_input_sha256": hashlib.sha256(BODY.encode("utf-8")).hexdigest(),
        "frozen_input_bytes": len(BODY.encode("utf-8")),
    }
    binding.update(overrides)
    return binding


def _save(mini_repo, body: bytes, binding: dict, key: str, note_id: str = NOTE_ID,
          path: str = NOTE_PATH, title: str = "Demo analysis"):
    body_file = mini_repo / f"body-{key}.bin"
    body_file.write_bytes(body)
    return approved_v2_cli(
        mini_repo, "note-analysis-save-batch",
        "--bundle", json.dumps({"notes": [{
            "analysis": {"id": note_id, "title": title,
                         "path": path, "binding": binding},
            "body_file": str(body_file),
            "body_file_sha256": file_sha256(body_file),
        }]}),
        artifact_ids=[note_id], idempotency_key=key,
    )


def _note_bytes(mini_repo, path: str = NOTE_PATH) -> bytes:
    return (mini_repo / path).read_bytes()


def test_binding_rules_keep_resolutions_honest():
    base = {"material": "demo/deck.pdf", "recorded_source_digest": "ab" * 32,
            "inspected_range": {"start": 1, "end": 3},
            "frozen_input_sha256": "cd" * 32}
    assert binding_consistent({**base, "resolution": "resolved",
                               "source_id": "source-x",
                               "live_source_digest": "ab" * 32}) is None
    assert binding_consistent({**base, "resolution": "resolved",
                               "live_source_digest": "ab" * 32}) is not None
    assert binding_consistent({**base, "resolution": "resolved",
                               "source_id": "source-x"}) is not None
    assert binding_consistent({**base, "resolution": "resolved",
                               "source_id": "source-x",
                               "live_source_digest": "ef" * 32}) is not None
    assert binding_consistent({**base, "resolution": "stale",
                               "live_source_digest": "ef" * 32}) is None
    assert binding_consistent({**base, "resolution": "stale"}) is not None
    assert binding_consistent({**base, "resolution": "unavailable"}) is None
    assert binding_consistent({**base, "resolution": "unavailable",
                               "live_source_digest": "ab" * 32}) is not None
    assert binding_consistent({**base, "resolution": "unresolved"}) is None
    assert binding_consistent({**base, "resolution": "nope"}) is not None


def test_observe_local_material_reports_current_stale_missing(tmp_path):
    root = tmp_path / "materials"
    root.mkdir()
    target = root / "deck.pdf"
    target.write_bytes(b"v1")
    digest = hashlib.sha256(b"v1").hexdigest()
    assert observe_local_material(root, "deck.pdf", digest)["status"] == "current"
    target.write_bytes(b"v2")
    stale = observe_local_material(root, "deck.pdf", digest)
    assert stale["status"] == "stale"
    assert stale["live_digest"] == hashlib.sha256(b"v2").hexdigest()
    assert observe_local_material(root, "gone.pdf", digest)["status"] == "missing"
    assert observe_local_material(root, "../escape.pdf", digest)["status"] == "outside-boundary"
    assert observe_local_material(root, "/abs.pdf", digest)["status"] == "outside-boundary"


def test_save_preserves_bytes_and_sets_unreviewed_defaults(mini_repo):
    body = BODY.encode("utf-8")
    result = _save(mini_repo, body, _binding(), "save-new")
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True and payload["replayed"] is False
    raw = _note_bytes(mini_repo)
    assert raw.endswith(body)
    assert b"operator-drafted" in raw and b"unreviewed" in raw
    repo = load_repo(mini_repo)
    note = repo.notes[NOTE_ID]
    assert note.meta["role"] == "reference"
    assert note.meta["state"] == "rough"
    assert note.meta["authorship"] == "operator-drafted"
    assert note.meta["semantic_review"] == "unreviewed"
    # The loader strips leading whitespace and normalizes CRLF on read
    # (shared frontmatter behavior); the file bytes above are the
    # authoritative preserved body.
    assert note.body == BODY.replace("\r\n", "\n").lstrip()
    stored = note.meta["material_analysis"]["frozen_input_bytes"]
    assert raw[-stored:] == body


def test_identical_request_replays_without_a_second_write(mini_repo):
    body = BODY.encode("utf-8")
    first = _save(mini_repo, body, _binding(), "replay-first")
    assert first.returncode == 0, first.stdout + first.stderr
    before = _note_bytes(mini_repo)
    second = _save(mini_repo, body, _binding(), "replay-second")
    assert second.returncode == 0, second.stdout + second.stderr
    assert json.loads(second.stdout)["replayed"] is True
    assert _note_bytes(mini_repo) == before


def test_collision_with_different_analysis_refuses(mini_repo):
    body = BODY.encode("utf-8")
    first = _save(mini_repo, body, _binding(), "collision-first")
    assert first.returncode == 0, first.stdout + first.stderr
    before = _note_bytes(mini_repo)
    other = _save(mini_repo, body + b"\nchanged", _binding(), "collision-body")
    assert other.returncode != 0
    assert _note_bytes(mini_repo) == before
    retitled = _save(mini_repo, body, _binding(), "collision-title", title="Other")
    assert retitled.returncode != 0
    rebound = _save(mini_repo, body, _binding(resolution="stale",
                                              live_source_digest="ef" * 32),
                     "collision-binding")
    assert rebound.returncode != 0
    assert _note_bytes(mini_repo) == before


def test_existing_non_analysis_note_id_refuses(mini_repo):
    body = BODY.encode("utf-8")
    result = _save(mini_repo, body, _binding(), "collision-user-note",
                    note_id="note-demo",
                    path="knowledge/notes/mathematics/note-demo.md")
    assert result.returncode != 0


def test_frozen_hash_mismatch_and_self_promotion_refuse(mini_repo):
    body = BODY.encode("utf-8")
    tampered = _save(mini_repo, body, _binding(frozen_input_sha256="00" * 32),
                      "frozen-mismatch")
    assert tampered.returncode != 0
    assert not (mini_repo / NOTE_PATH).exists()
    shortened = _save(mini_repo, body, _binding(frozen_input_bytes=len(body) - 1),
                       "frozen-length")
    assert shortened.returncode != 0
    assert not (mini_repo / NOTE_PATH).exists()
    promoted_binding = {"id": NOTE_ID, "title": "Demo", "path": NOTE_PATH,
                        "binding": _binding(), "authorship": "user"}
    body_file = mini_repo / "body-promoted.bin"
    body_file.write_bytes(body)
    refused = approved_v2_cli(
        mini_repo, "note-analysis-save-batch",
        "--bundle", json.dumps({"notes": [{
            "analysis": promoted_binding,
            "body_file": str(body_file),
            "body_file_sha256": file_sha256(body_file),
        }]}),
        artifact_ids=[NOTE_ID], idempotency_key="self-promotion",
    )
    assert refused.returncode != 0
    assert not (mini_repo / NOTE_PATH).exists()


def test_binding_without_frozen_fields_is_a_typed_refusal(mini_repo):
    """A schema-valid binding that omits the frozen-input fields is refused by
    name, not a bare KeyError surfacing as INTERNAL_FAILURE, which operations
    must read as an ambiguous, possibly-committed write (synthetic authoring
    campaign D4)."""
    body = BODY.encode("utf-8")
    binding = _binding()
    del binding["frozen_input_sha256"], binding["frozen_input_bytes"]
    refused = _save(mini_repo, body, binding, "missing-frozen")
    assert refused.returncode != 0
    error = json.loads(refused.stdout)["error"]
    assert error["code"] != "INTERNAL_FAILURE", error
    assert "frozen_input_sha256" in error["message"]
    assert "frozen_input_bytes" in error["message"]
    assert not (mini_repo / NOTE_PATH).exists()


def _register_material(mini_repo, uri: str):
    path = mini_repo / "sources" / "sources.yaml"
    registry = yaml.safe_load(path.read_text(encoding="utf-8"))
    registry["sources"][0]["material"] = uri
    path.write_text(yaml.safe_dump(registry, sort_keys=False), encoding="utf-8")


def test_resolved_binding_requires_a_registered_source(mini_repo):
    body = BODY.encode("utf-8")
    digest = "ab" * 32
    unknown = _save(mini_repo, body,
                     _binding(resolution="resolved", source_id="source-nope",
                              live_source_digest=digest), "resolved-unknown")
    assert unknown.returncode != 0
    assert "not registered" in unknown.stdout
    assert not (mini_repo / NOTE_PATH).exists()


def test_resolved_binding_verifies_observed_registered_bytes(mini_repo):
    body = BODY.encode("utf-8")
    target = mini_repo.parent / "materials" / "demo" / "deck.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"observed deck bytes")
    digest = hashlib.sha256(b"observed deck bytes").hexdigest()

    def attempt(key: str, **overrides):
        return _save(mini_repo, body,
                      _binding(resolution="resolved", source_id="source-demo-book",
                               material="demo/deck.pdf",
                               recorded_source_digest=digest,
                               live_source_digest=digest, **overrides), key)

    # No registered material on the source: relationship unverifiable.
    refused = attempt("resolved-unregistered-material")
    assert refused.returncode != 0
    assert "registers no local material" in refused.stdout
    # Registered elsewhere: the bytes are real but not this source's.
    _register_material(mini_repo, "material://other/")
    refused = attempt("resolved-unrelated-material")
    assert refused.returncode != 0
    assert "not the source's registered file" in refused.stdout
    # Claimed digest differs from the observed bytes.
    _register_material(mini_repo, "material://demo/")
    refused = _save(mini_repo, body,
                     _binding(resolution="resolved", source_id="source-demo-book",
                              material="demo/deck.pdf",
                              recorded_source_digest="ab" * 32,
                              live_source_digest="ab" * 32), "resolved-drifted")
    assert refused.returncode != 0
    assert "not observable at its claimed live digest" in refused.stdout
    # Missing file with coherent digests: the false-resolved repro.
    target.unlink()
    refused = attempt("resolved-missing-file")
    assert refused.returncode != 0
    assert "does not resolve" in refused.stdout
    assert "materials-relative" in refused.stdout
    assert "(missing)" not in refused.stdout
    assert not (mini_repo / NOTE_PATH).exists()
    # Observed bytes under the registered root: accepted.
    target.write_bytes(b"observed deck bytes")
    known = attempt("resolved-known")
    assert known.returncode == 0, known.stdout + known.stderr
    assert load_repo(mini_repo).notes[NOTE_ID].meta[
        "material_analysis"]["source_id"] == "source-demo-book"


def test_dishonest_bindings_refuse(mini_repo):
    body = BODY.encode("utf-8")
    for key, binding in (
        ("stale-equal", _binding(resolution="stale", live_source_digest="ab" * 32)),
        ("unavailable-live", _binding(resolution="unavailable",
                                      live_source_digest="ab" * 32)),
        ("resolved-noid", _binding(resolution="resolved",
                                   live_source_digest="ab" * 32)),
    ):
        result = _save(mini_repo, body, binding, key)
        assert result.returncode != 0, key
    assert not (mini_repo / NOTE_PATH).exists()


# --------------------------------------------------------------------------
# Atomic batch saves: one snapshot, every item validated first, one receipt.
# --------------------------------------------------------------------------

def _binding_for(body: bytes, **overrides):
    binding = {
        "resolution": "unresolved",
        "material": "demo/deck.pdf",
        "recorded_source_digest": "ab" * 32,
        "inspected_range": {"start": 1, "end": 3},
        "frozen_input_sha256": hashlib.sha256(body).hexdigest(),
        "frozen_input_bytes": len(body),
    }
    binding.update(overrides)
    return binding


def _batch_entry(tag: str, text: str, **overrides):
    body = text.encode("utf-8")
    note_id = f"note-analysis-batch-{tag}"
    entry = {
        "body": body,
        "binding": _binding_for(body),
        "note_id": note_id,
        "path": f"knowledge/notes/mathematics/{note_id}.md",
        "title": f"Batch analysis {tag}",
    }
    entry.update(overrides)
    return entry


def _batch_notes(mini_repo, entries, key):
    notes = []
    for index, entry in enumerate(entries):
        body_file = mini_repo / f"batch-body-{key}-{index}.bin"
        body_file.write_bytes(entry["body"])
        analysis = {"id": entry["note_id"], "title": entry["title"],
                    "path": entry["path"], "binding": entry["binding"]}
        if "concepts" in entry:
            analysis["concepts"] = entry["concepts"]
        notes.append({
            "analysis": analysis,
            "body_file": str(body_file),
            "body_file_sha256": file_sha256(body_file),
        })
    return notes


def _save_batch(mini_repo, entries, key):
    notes = _batch_notes(mini_repo, entries, key)
    return approved_v2_cli(
        mini_repo, "note-analysis-save-batch",
        "--bundle", json.dumps({"notes": notes}),
        artifact_ids=[entry["note_id"] for entry in entries],
        idempotency_key=key,
    )


def _transactions(mini_repo):
    tx_dir = mini_repo / "operations" / "transactions"
    return sorted(tx_dir.glob("transaction-*.yaml")) if tx_dir.is_dir() else []


def test_batch_mixed_new_and_replayed_reports_one_receipt(mini_repo):
    replayed = _batch_entry("replay", "kept analysis")
    created = _batch_entry("created", "new analysis")
    first = _save(mini_repo, replayed["body"], replayed["binding"],
                   "batch-mixed-first", note_id=replayed["note_id"],
                   path=replayed["path"], title=replayed["title"])
    assert first.returncode == 0, first.stdout + first.stderr
    before = _transactions(mini_repo)
    result = _save_batch(mini_repo, [replayed, created], "batch-mixed")
    assert result.returncode == 0, result.stdout + result.stderr
    response = json.loads(result.stdout)
    assert response["ok"] is True and response["replayed"] is False
    assert response["result"]["created_note_ids"] == [created["note_id"]]
    assert response["result"]["replayed_note_ids"] == [replayed["note_id"]]
    assert response["result"]["note_paths"] == {
        replayed["note_id"]: replayed["path"],
        created["note_id"]: created["path"],
    }
    assert response["transaction_id"]
    assert (mini_repo / response["receipt_path"]).is_file()
    assert len(_transactions(mini_repo)) == len(before) + 1
    raw = (mini_repo / created["path"]).read_bytes()
    assert raw.endswith(created["body"])
    assert b"operator-drafted" in raw and b"unreviewed" in raw
    repo = load_repo(mini_repo)
    assert repo.notes[created["note_id"]].meta["role"] == "reference"
    assert repo.notes[replayed["note_id"]].meta["role"] == "reference"


def test_batch_one_bad_item_saves_none(mini_repo):
    good = _batch_entry("good", "good analysis")
    bad_body = b"bad analysis"
    bad = _batch_entry("bad", "bad analysis", binding=_binding_for(
        bad_body, frozen_input_sha256="00" * 32))
    result = _save_batch(mini_repo, [good, bad], "batch-one-bad")
    assert result.returncode != 0
    assert "batch item 1" in result.stdout
    assert not (mini_repo / good["path"]).exists()
    assert not (mini_repo / bad["path"]).exists()
    assert _transactions(mini_repo) == []


def test_batch_stale_source_bytes_refuse_the_whole_batch(mini_repo):
    _register_material(mini_repo, "material://demo/")
    target = mini_repo.parent / "materials" / "demo" / "deck.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"current deck bytes")
    good = _batch_entry("fresh", "fresh analysis")
    drifted_body = b"drifted analysis"
    drifted = _batch_entry("drifted", "drifted analysis", binding=_binding_for(
        drifted_body, resolution="resolved", source_id="source-demo-book",
        material="demo/deck.pdf", recorded_source_digest="ab" * 32,
        live_source_digest="ab" * 32))
    result = _save_batch(mini_repo, [good, drifted], "batch-stale")
    assert result.returncode != 0
    assert "not observable at its claimed live digest" in result.stdout
    assert not (mini_repo / good["path"]).exists()
    assert not (mini_repo / drifted["path"]).exists()
    assert _transactions(mini_repo) == []


def test_batch_duplicate_ids_refuse(mini_repo):
    entry = _batch_entry("dup", "duplicated analysis")
    identical = _save_batch(mini_repo, [entry, dict(entry)], "batch-dup-same")
    assert identical.returncode != 0
    assert "twice" in identical.stdout
    other_body = b"conflicting analysis"
    conflicting = _batch_entry("dup", "conflicting analysis", binding=_binding_for(
        other_body))
    refused = _save_batch(mini_repo, [entry, conflicting], "batch-dup-other")
    assert refused.returncode != 0
    assert "twice" in refused.stdout
    assert not (mini_repo / entry["path"]).exists()
    assert _transactions(mini_repo) == []


def test_batch_fully_replayed_makes_no_write(mini_repo):
    first_entry = _batch_entry("first", "first analysis")
    second_entry = _batch_entry("second", "second analysis")
    for key, entry in (("batch-replay-first-a", first_entry),
                       ("batch-replay-first-b", second_entry)):
        saved = _save(mini_repo, entry["body"], entry["binding"], key,
                       note_id=entry["note_id"], path=entry["path"],
                       title=entry["title"])
        assert saved.returncode == 0, saved.stdout + saved.stderr
    before_files = _transactions(mini_repo)
    before_bytes = {
        entry["note_id"]: (mini_repo / entry["path"]).read_bytes()
        for entry in (first_entry, second_entry)
    }
    result = _save_batch(mini_repo, [first_entry, second_entry],
                          "batch-replay-all")
    assert result.returncode == 0, result.stdout + result.stderr
    response = json.loads(result.stdout)
    assert response["ok"] is True and response["replayed"] is True
    assert response["result"]["created_note_ids"] == []
    assert response["result"]["replayed_note_ids"] == [
        first_entry["note_id"], second_entry["note_id"]]
    assert response["transaction_id"] is None
    assert _transactions(mini_repo) == before_files
    for entry in (first_entry, second_entry):
        assert (mini_repo / entry["path"]).read_bytes() == before_bytes[
            entry["note_id"]]


def test_batch_failed_transaction_writes_nothing(mini_repo, monkeypatch):
    from learning_os.app import pipeline as pipeline_module
    from learning_os.store.contracts.capability_catalog import command_definitions
    from learning_os.store.diagnostics import tracer as diag_tracer
    from learning_os.store.diagnostics.store import bind_store as _bind_diag_store

    entries = [_batch_entry("txa", "transaction analysis a"),
               _batch_entry("txb", "transaction analysis b")]
    notes = []
    for index, entry in enumerate(entries):
        body_file = mini_repo / f"batch-body-tx-{index}.bin"
        body_file.write_bytes(entry["body"])
        notes.append({
            "analysis": {"id": entry["note_id"], "title": entry["title"],
                         "path": entry["path"], "binding": entry["binding"]},
            "body_file": str(body_file),
            "body_file_sha256": file_sha256(body_file),
        })
    calls = []

    from learning_os.app.proposal import CommitOutcome

    def failing_commit(ctx, proposal):
        calls.append((dict(proposal.writes), {
            "capability": proposal.capability,
            "artifact_ids": list(proposal.artifact_ids)}))
        return CommitOutcome(2, ["simulated transaction failure"], {})

    monkeypatch.setattr(pipeline_module, "commit_proposal", failing_commit)
    envelope = approved_v2_envelope(
        mini_repo, capability="note.analysis.save_batch",
        payload={"bundle": {"notes": notes}},
        artifact_ids=[entry["note_id"] for entry in entries],
        idempotency_key="batch-tx-fail")
    _bind_diag_store(mini_repo)
    attempt = diag_tracer.begin_attempt(
        {"capability": "note.analysis.save_batch"})
    outcome = pipeline_module.run_gateway(
        mini_repo, envelope, requested="note.analysis.save_batch",
        definitions=command_definitions(mini_repo), attempt=attempt,
        replay_only=False)
    body = json.loads(outcome.stdout)
    assert outcome.exit_code == 2
    assert body["ok"] is False
    assert body["error"]["message"] == "simulated transaction failure"
    assert len(calls) == 1
    assert len(calls[0][0]) == 2
    assert calls[0][1]["capability"] == "note.analysis.save_batch"
    assert sorted(calls[0][1]["artifact_ids"]) == sorted(
        entry["note_id"] for entry in entries)
    for entry in entries:
        assert not (mini_repo / entry["path"]).exists()


def test_batch_bounds_refuse(mini_repo):
    empty = approved_v2_cli(
        mini_repo, "note-analysis-save-batch",
        "--bundle", json.dumps({"notes": []}),
        artifact_ids=["note-analysis-batch-empty"],
        idempotency_key="batch-empty",
    )
    assert empty.returncode != 0
    assert "invalid payload" in empty.stdout
    many = [_batch_entry(f"n{index}", f"analysis {index}") for index in range(21)]
    oversized = approved_v2_cli(
        mini_repo, "note-analysis-save-batch",
        "--bundle", json.dumps({"notes": _batch_notes(mini_repo, many, "many")}),
        artifact_ids=[entry["note_id"] for entry in many],
        idempotency_key="batch-oversized",
    )
    assert oversized.returncode != 0
    assert "invalid payload" in oversized.stdout
    assert _transactions(mini_repo) == []


def test_batch_handler_bounds_refuse_directly():
    from learning_os.app.handlers.note_analysis import _read_batch_items
    from learning_os.domain.failures import WriteRefused

    with pytest.raises(WriteRefused, match="non-empty notes list"):
        _read_batch_items({"notes": []})
    with pytest.raises(WriteRefused, match="at most 20 per batch"):
        _read_batch_items({"notes": [{}] * 21})


def test_batch_malformed_bundles_are_invalid_payloads(mini_repo):
    missing_notes = approved_v2_cli(
        mini_repo, "note-analysis-save-batch",
        "--bundle", json.dumps({}),
        artifact_ids=["note-analysis-batch-malformed"],
        idempotency_key="batch-no-notes",
    )
    assert missing_notes.returncode != 0
    assert "invalid payload" in missing_notes.stdout
    entry = _batch_entry("unbound", "unbound analysis")
    notes = _batch_notes(mini_repo, [entry], "unbound")
    del notes[0]["body_file_sha256"]
    unbound = approved_v2_cli(
        mini_repo, "note-analysis-save-batch",
        "--bundle", json.dumps({"notes": notes}),
        artifact_ids=[entry["note_id"]],
        idempotency_key="batch-unbound",
    )
    assert unbound.returncode != 0
    assert "invalid payload" in unbound.stdout
    untitled = _batch_entry("untitled", "untitled analysis")
    notes = _batch_notes(mini_repo, [untitled], "untitled")
    del notes[0]["analysis"]["title"]
    refused = approved_v2_cli(
        mini_repo, "note-analysis-save-batch",
        "--bundle", json.dumps({"notes": notes}),
        artifact_ids=[untitled["note_id"]],
        idempotency_key="batch-untitled",
    )
    assert refused.returncode != 0
    assert "invalid payload" in refused.stdout
    assert _transactions(mini_repo) == []


def test_batch_retry_returns_the_same_breakdown(mini_repo):
    replayed = _batch_entry("retry-kept", "kept analysis")
    created = _batch_entry("retry-new", "new analysis")
    saved = _save(mini_repo, replayed["body"], replayed["binding"],
                   "batch-retry-first", note_id=replayed["note_id"],
                   path=replayed["path"], title=replayed["title"])
    assert saved.returncode == 0, saved.stdout + saved.stderr
    entries = [replayed, created]
    envelope = approved_v2_envelope(
        mini_repo,
        capability="note.analysis.save_batch",
        payload={"bundle": {"notes": _batch_notes(mini_repo, entries, "retry")}},
        artifact_ids=[entry["note_id"] for entry in entries],
        idempotency_key="batch-retry-001",
    )
    first = run_v2_capability(mini_repo, envelope)
    assert first.returncode == 0, first.stdout + first.stderr
    first_response = json.loads(first.stdout)
    assert first_response["ok"] is True
    assert first_response["replayed"] is False
    receipts_before = _transactions(mini_repo)
    # The identical envelope bytes: rebuilding would mint a new intent now
    # that the snapshot and revisions have moved.
    second = run_v2_capability(mini_repo, envelope)
    assert second.returncode == 0, second.stdout + second.stderr
    second_response = json.loads(second.stdout)
    assert second_response["ok"] is True
    assert second_response["replayed"] is True
    assert second_response["transaction_id"] == first_response["transaction_id"]
    assert second_response["receipt_path"] == first_response["receipt_path"]
    assert second_response["result"]["created_note_ids"] == (
        first_response["result"]["created_note_ids"])
    assert second_response["result"]["replayed_note_ids"] == (
        first_response["result"]["replayed_note_ids"])
    assert second_response["result"]["note_paths"] == (
        first_response["result"]["note_paths"])
    assert _transactions(mini_repo) == receipts_before


def test_batch_shape_has_one_source_of_truth(repo_root):
    import los
    from learning_os.app.handlers import note_analysis as notes_handlers
    from learning_os.store.contracts import batch_notes
    from learning_os.store.contracts.payloads import (
        payload_fields,
        payload_schema,
        subparsers,
    )

    command_parser = subparsers(los.build_parser())["note-analysis-save-batch"]
    fresh = payload_schema("note.analysis.save_batch", repo_root)
    schema_path = (repo_root / "system/schema/capabilities"
                   / "note.analysis.save_batch.schema.json")
    on_disk = json.loads(schema_path.read_text(encoding="utf-8"))
    assert on_disk == fresh
    bundle_help = next(action.help for action in payload_fields(command_parser)
                       if action.dest == "bundle")
    assert on_disk["properties"]["bundle"] == {
        **batch_notes.bundle_schema(), "description": bundle_help}
    notes_schema = batch_notes.bundle_schema()["properties"]["notes"]
    assert notes_schema["minItems"] == batch_notes.BATCH_MIN_NOTES
    assert notes_schema["maxItems"] == batch_notes.BATCH_MAX_NOTES
    assert notes_handlers.ANALYSIS_FIELDS is batch_notes.ANALYSIS_FIELDS
    assert notes_handlers.BATCH_FIELDS is batch_notes.BATCH_FIELDS
    assert notes_handlers.BATCH_ITEM_FIELDS is batch_notes.BATCH_ITEM_FIELDS
    assert notes_handlers.BATCH_MIN_NOTES == batch_notes.BATCH_MIN_NOTES
    assert notes_handlers.BATCH_MAX_NOTES == batch_notes.BATCH_MAX_NOTES


# --------------------------------------------------------------------------
# Batch preparation: drafts in, staged bodies plus exact envelope out.
# --------------------------------------------------------------------------

def _draft(note_id: str, text: str, **overrides):
    entry = {
        "id": note_id,
        "title": f"Draft {note_id}",
        "path": f"knowledge/notes/mathematics/{note_id}.md",
        "binding": {
            "resolution": "unresolved",
            "material": "demo/deck.pdf",
            "recorded_source_digest": "ab" * 32,
            "inspected_range": {"start": 1, "end": 3},
        },
        "body": text,
    }
    entry.update(overrides)
    return entry


def _run_prepare(mini_repo, drafts_arg: str, out_dir, *, stdin_text=None):
    return subprocess.run(
        [sys.executable, str(LOS), "--root", str(mini_repo),
         "note-analysis-prepare", "--drafts", drafts_arg,
         "--out", str(out_dir)],
        input=stdin_text, capture_output=True, text=True, timeout=120,
    )


def _staged_bodies(out_dir):
    bodies = out_dir / "bodies"
    return sorted(bodies.glob("*.bin")) if bodies.is_dir() else []


def test_prepare_then_submit_round_trip(mini_repo, tmp_path):
    exact = "  \n# Prep analysis — Schmælzung\n\nLine one.\r\nLine two"
    drafts = {"notes": [
        _draft("note-analysis-prep-exact", exact),
        _draft("note-analysis-prep-plain", "plain body"),
    ]}
    drafts_file = tmp_path / "drafts.json"
    drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
    out = tmp_path / "staging"
    before = canonical_fingerprint(mini_repo)
    result = _run_prepare(mini_repo, str(drafts_file), out)
    assert result.returncode == 0, result.stderr
    assert canonical_fingerprint(mini_repo) == before
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert [row["predicted_new"] for row in report["notes"]] == [True, True]
    assert report["expected_snapshot"] == f"sha256:{before}"
    assert sorted(report["expected_revisions"]) == [
        "note-analysis-prep-exact", "note-analysis-prep-plain"]
    for draft in drafts["notes"]:
        staged = out / "bodies" / f"{draft['id']}.bin"
        assert staged.read_bytes() == draft["body"].encode("utf-8")
    envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
    assert envelope["capability"] == "note.analysis.save_batch"
    assert len(envelope["payload"]["bundle"]["notes"]) == 2
    for item in envelope["payload"]["bundle"]["notes"]:
        assert file_sha256(Path(item["body_file"])) == item["body_file_sha256"]
    submitted = run_v2_capability(mini_repo, envelope)
    assert submitted.returncode == 0, submitted.stdout + submitted.stderr
    response = json.loads(submitted.stdout)
    assert response["result"]["created_note_ids"] == [
        "note-analysis-prep-exact", "note-analysis-prep-plain"]
    raw = (mini_repo / "knowledge/notes/mathematics"
           / "note-analysis-prep-exact.md").read_bytes()
    assert raw.endswith(exact.encode("utf-8"))


def test_prepare_reads_drafts_from_stdin(mini_repo, tmp_path):
    drafts = {"notes": [_draft("note-analysis-prep-stdin", "piped body")]}
    out = tmp_path / "staging-stdin"
    result = _run_prepare(mini_repo, "-", out, stdin_text=json.dumps(drafts))
    assert result.returncode == 0, result.stderr
    assert (out / "bodies" / "note-analysis-prep-stdin.bin").read_bytes() == b"piped body"
    assert (out / "envelope.json").is_file()


def test_prepare_refuses_bad_drafts(mini_repo, tmp_path):
    frozen = _draft("note-analysis-prep-frozen", "body")
    frozen["binding"] = {**frozen["binding"], "frozen_input_sha256": "00" * 32,
                         "frozen_input_bytes": 4}
    dup = _draft("note-analysis-prep-dup", "body")
    untitled = _draft("note-analysis-prep-untitled", "body")
    del untitled["title"]
    strange = _draft("note-analysis-prep-strange", "body")
    strange["reader"] = "no such field"
    cases = [
        ("frozen", {"notes": [frozen]}, "must not precompute"),
        ("dup", {"notes": [dup, dict(dup)]}, "twice"),
        ("empty", {"notes": [_draft("note-analysis-prep-empty", "")]},
         "non-empty body"),
        ("untitled", {"notes": [untitled]}, "non-empty title"),
        ("strange", {"notes": [strange]}, "unknown fields"),
        ("empty-list", {"notes": []}, "non-empty notes list"),
    ]
    for key, drafts, message in cases:
        out = tmp_path / f"staging-{key}"
        drafts_file = tmp_path / f"drafts-{key}.json"
        drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
        result = _run_prepare(mini_repo, str(drafts_file), out)
        assert result.returncode != 0, key
        assert message in result.stderr, key
        assert _staged_bodies(out) == [], key
        assert not (out / "envelope.json").exists(), key
    many = {"notes": [_draft(f"note-analysis-prep-m{n}", "body")
                      for n in range(21)]}
    out = tmp_path / "staging-many"
    drafts_file = tmp_path / "drafts-many.json"
    drafts_file.write_text(json.dumps(many), encoding="utf-8")
    oversized = _run_prepare(mini_repo, str(drafts_file), out)
    assert oversized.returncode != 0
    assert "at most 20 per batch" in oversized.stderr
    yaml_file = tmp_path / "drafts.yaml"
    yaml_file.write_text("notes: []\n", encoding="utf-8")
    refused = _run_prepare(mini_repo, str(yaml_file), tmp_path / "staging-yaml")
    assert refused.returncode != 0
    assert "must be a UTF-8 JSON file" in refused.stderr
    broken_file = tmp_path / "drafts-broken.json"
    broken_file.write_text("{not json", encoding="utf-8")
    broken = _run_prepare(mini_repo, str(broken_file), tmp_path / "staging-broken")
    assert broken.returncode != 0


def test_prepare_detects_collisions_and_drift(mini_repo, tmp_path):
    body = BODY.encode("utf-8")
    first = _save(mini_repo, body, _binding(), "prepare-collision-first")
    assert first.returncode == 0, first.stdout + first.stderr
    clashing = _draft(NOTE_ID, "different body")
    drafts_file = tmp_path / "drafts-clash.json"
    drafts_file.write_text(json.dumps({"notes": [clashing]}), encoding="utf-8")
    out = tmp_path / "staging-clash"
    refused = _run_prepare(mini_repo, str(drafts_file), out)
    assert refused.returncode != 0
    assert "collides" in refused.stderr
    assert _staged_bodies(out) == []
    assert not (out / "envelope.json").exists()
    ghost = _draft("note-analysis-prep-ghost", "ghost body", binding={
        "resolution": "resolved", "source_id": "source-nope",
        "material": "demo/deck.pdf", "recorded_source_digest": "ab" * 32,
        "live_source_digest": "ab" * 32,
        "inspected_range": {"start": 1, "end": 3}})
    drafts_file = tmp_path / "drafts-ghost.json"
    drafts_file.write_text(json.dumps({"notes": [ghost]}), encoding="utf-8")
    unknown = _run_prepare(mini_repo, str(drafts_file), tmp_path / "staging-ghost")
    assert unknown.returncode != 0
    assert "not registered" in unknown.stderr


def test_prepare_predicts_replays_and_submits(mini_repo, tmp_path):
    kept = _draft("note-analysis-prep-kept", "kept body")
    kept_body = kept["body"].encode("utf-8")
    saved = _save(mini_repo, kept_body, _binding_for(kept_body), "prepare-replay-first",
                   note_id=kept["id"], path=kept["path"], title=kept["title"])
    assert saved.returncode == 0, saved.stdout + saved.stderr
    drafts = {"notes": [kept, _draft("note-analysis-prep-fresh", "fresh body")]}
    drafts_file = tmp_path / "drafts-replay.json"
    drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
    out = tmp_path / "staging-replay"
    result = _run_prepare(mini_repo, str(drafts_file), out)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert [row["predicted_new"] for row in report["notes"]] == [False, True]
    envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
    submitted = run_v2_capability(mini_repo, envelope)
    assert submitted.returncode == 0, submitted.stdout + submitted.stderr
    response = json.loads(submitted.stdout)
    assert response["result"]["created_note_ids"] == ["note-analysis-prep-fresh"]
    assert response["result"]["replayed_note_ids"] == ["note-analysis-prep-kept"]


def test_prepare_reprep_cleans_and_stays_outside(mini_repo, tmp_path):
    out = tmp_path / "staging-twice"
    first_drafts = {"notes": [_draft("note-analysis-prep-r1", "one"),
                              _draft("note-analysis-prep-r2", "two")]}
    first_file = tmp_path / "drafts-twice-1.json"
    first_file.write_text(json.dumps(first_drafts), encoding="utf-8")
    first = _run_prepare(mini_repo, str(first_file), out)
    assert first.returncode == 0, first.stderr
    assert len(_staged_bodies(out)) == 2
    second_drafts = {"notes": [_draft("note-analysis-prep-r1", "one")]}
    second_file = tmp_path / "drafts-twice-2.json"
    second_file.write_text(json.dumps(second_drafts), encoding="utf-8")
    second = _run_prepare(mini_repo, str(second_file), out)
    assert second.returncode == 0, second.stderr
    assert [path.name for path in _staged_bodies(out)] == [
        "note-analysis-prep-r1.bin"]
    inside = _run_prepare(mini_repo, str(second_file), mini_repo / "staging")
    assert inside.returncode != 0
    assert "outside the repository" in inside.stderr
    assert not (mini_repo / "staging").exists()


def _tree_bytes(directory):
    return {path.relative_to(directory).as_posix(): path.read_bytes()
            for path in sorted(directory.rglob("*")) if path.is_file()}


def test_prepare_refuses_a_staging_dir_it_does_not_own(mini_repo, tmp_path):
    """2D CL-16: refused staging leaves every caller-owned file in place."""
    drafts_file = tmp_path / "drafts-own.json"
    drafts_file.write_text(json.dumps(
        {"notes": [_draft("note-analysis-prep-own", "own")]}), encoding="utf-8")
    marker = ".learningos-note-analysis-stage.json"
    cases = {
        "bodies": {"bodies/keep.bin": b"caller bytes", "notes.txt": b"mine"},
        "plain": {"report.md": b"caller report"},
        "bad-mark": {marker: b'{"owner": "someone-else", "schema": 1}\n',
                     "bodies/keep.bin": b"caller bytes"},
        "garbled-mark": {marker: b"\xff not json",
                         "bodies/keep.bin": b"caller bytes"},
    }
    for key, files in cases.items():
        out = tmp_path / f"caller-{key}"
        for rel, data in files.items():
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            (out / rel).write_bytes(data)
        before = _tree_bytes(out)
        result = _run_prepare(mini_repo, str(drafts_file), out)
        assert result.returncode != 0, key
        assert "did not stage" in result.stderr, (key, result.stderr)
        assert _tree_bytes(out) == before, key
        assert not (out / "envelope.json").exists(), key
    # A mark reached through a symlink is no mark: O_NOFOLLOW refuses it.
    real_mark = tmp_path / "real-mark.json"
    real_mark.write_text('{"owner": "note.analysis.prepare", "schema": 1}\n',
                         encoding="utf-8")
    linked = tmp_path / "caller-linked-mark"
    (linked / "bodies").mkdir(parents=True)
    (linked / "bodies" / "keep.bin").write_bytes(b"caller bytes")
    (linked / marker).symlink_to(real_mark)
    refused = _run_prepare(mini_repo, str(drafts_file), linked)
    assert refused.returncode != 0
    assert "did not stage" in refused.stderr
    assert (linked / "bodies" / "keep.bin").read_bytes() == b"caller bytes"


def test_prepare_marks_new_and_empty_dirs_and_restages_only_its_own(mini_repo, tmp_path):
    """2D CL-16: a new or empty dir is claimed; only a claimed dir restages."""
    marker = ".learningos-note-analysis-stage.json"
    drafts_file = tmp_path / "drafts-mark.json"
    drafts_file.write_text(json.dumps(
        {"notes": [_draft("note-analysis-prep-mark", "mark")]}), encoding="utf-8")
    for out in (tmp_path / "fresh" / "nested", tmp_path / "empty"):
        if out.name == "empty":
            out.mkdir()
        first = _run_prepare(mini_repo, str(drafts_file), out)
        assert first.returncode == 0, first.stderr
        assert json.loads((out / marker).read_text(encoding="utf-8")) == {
            "owner": "note.analysis.prepare", "schema": 1}
        assert [p.name for p in _staged_bodies(out)] == ["note-analysis-prep-mark.bin"]
        (out / "bodies" / "stale.bin").write_bytes(b"left by an earlier prep")
        again = _run_prepare(mini_repo, str(drafts_file), out)
        assert again.returncode == 0, again.stderr
        assert [p.name for p in _staged_bodies(out)] == ["note-analysis-prep-mark.bin"]
        assert (out / marker).is_file()


# --------------------------------------------------------------------------
# Read-surface spellings: the boundary normalizes, storage stays canonical.
# --------------------------------------------------------------------------

def _resolved_draft_binding(material: str, recorded: str, live: str,
                            source_id: str = "source-demo-book") -> dict:
    return {
        "resolution": "resolved", "source_id": source_id,
        "material": material, "recorded_source_digest": recorded,
        "live_source_digest": live,
        "inspected_range": {"start": 1, "end": 3},
    }


def _observed_deck(mini_repo, relpath: str = "demo/deck.pdf") -> str:
    target = mini_repo.parent / "materials" / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"observed deck bytes")
    return hashlib.sha256(b"observed deck bytes").hexdigest()


def test_prepare_accepts_read_surface_spellings(mini_repo, tmp_path):
    """F8: material:// URIs, sha256:-prefixed digests, and materials/-prefixed
    paths normalize at the boundary: identical staging, replay, idempotency."""
    from learning_os.store.contracts.gateway import intent_sha256

    digest = _observed_deck(mini_repo)
    _register_material(mini_repo, "material://demo/")
    note_id = "note-analysis-prep-spellings"
    body_text = "spelling-invariant analysis body"
    variants = {
        "canonical": ("demo/deck.pdf", digest, digest),
        "uri": ("material://source-demo-book/deck.pdf", digest, digest),
        "prefixed": ("demo/deck.pdf", f"sha256:{digest}", f"sha256:{digest}"),
        "both": ("material://source-demo-book/deck.pdf",
                 f"sha256:{digest}", f"sha256:{digest}"),
        "materials-prefix": ("materials/demo/deck.pdf", digest, digest),
        "mixed": ("demo/deck.pdf", f"sha256:{digest}", digest),
    }
    out = tmp_path / "staging-spellings"
    staged: dict[str, tuple[bytes, dict, str, dict]] = {}
    for tag, (material, recorded, live) in variants.items():
        drafts = {"notes": [_draft(
            note_id, body_text,
            binding=_resolved_draft_binding(material, recorded, live))]}
        drafts_file = tmp_path / f"drafts-{tag}.json"
        drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
        result = _run_prepare(mini_repo, str(drafts_file), out)
        assert result.returncode == 0, f"{tag}: {result.stderr}"
        report = json.loads(result.stdout)
        assert ".venv/bin/python tools/los.py" in report["submit"], tag
        body_bytes = (out / "bodies" / f"{note_id}.bin").read_bytes()
        envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
        staged[tag] = (body_bytes, envelope["payload"],
                       intent_sha256(envelope), envelope)
    canonical_body, canonical_payload, canonical_intent, canonical_envelope = \
        staged["canonical"]
    for tag, (body_bytes, payload, intent, _envelope) in staged.items():
        assert body_bytes == canonical_body, tag
        assert payload == canonical_payload, tag
        assert intent == canonical_intent, tag
    first = run_v2_capability(mini_repo, canonical_envelope)
    assert first.returncode == 0, first.stdout + first.stderr
    first_response = json.loads(first.stdout)
    assert first_response["result"]["created_note_ids"] == [note_id]
    note_path = mini_repo / f"knowledge/notes/mathematics/{note_id}.md"
    before = note_path.read_bytes()
    stored = load_repo(mini_repo).notes[note_id].meta["material_analysis"]
    assert stored["material"] == "demo/deck.pdf"
    assert stored["recorded_source_digest"] == digest
    assert stored["live_source_digest"] == digest
    # The first submit moved the snapshot, so each remaining spelling is
    # re-prepped against current state, then replays without a second write.
    for tag in ("uri", "prefixed", "both", "materials-prefix", "mixed"):
        drafts_file = tmp_path / f"drafts-{tag}.json"
        result = _run_prepare(mini_repo, str(drafts_file), out)
        assert result.returncode == 0, f"{tag}: {result.stderr}"
        envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
        assert envelope["payload"] == canonical_payload, tag
        replayed = run_v2_capability(mini_repo, envelope)
        assert replayed.returncode == 0, f"{tag}: {replayed.stdout}"
        assert json.loads(replayed.stdout)["replayed"] is True, tag
        assert note_path.read_bytes() == before, tag
    resubmitted = run_v2_capability(mini_repo, canonical_envelope)
    assert resubmitted.returncode == 0, resubmitted.stdout + resubmitted.stderr
    assert json.loads(resubmitted.stdout)["transaction_id"] == \
        first_response["transaction_id"]


def test_prepare_resolves_id_style_uris_through_the_flat_alias_tree(
        mini_repo, tmp_path):
    """F8: with materials/.flat present, an id-style URI normalizes to the
    physical materials-relative path, not the alias path."""
    digest = _observed_deck(mini_repo)
    _register_material(mini_repo, "material://source-demo-book/")
    flat = mini_repo.parent / "materials" / ".flat"
    flat.mkdir()
    (flat / "source-demo-book").symlink_to(Path("..") / "demo")
    note_id = "note-analysis-prep-flat"
    drafts = {"notes": [_draft(
        note_id, "flat-tree analysis body",
        binding=_resolved_draft_binding(
            "material://source-demo-book/deck.pdf",
            f"sha256:{digest}", f"sha256:{digest}"))]}
    drafts_file = tmp_path / "drafts-flat.json"
    drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
    out = tmp_path / "staging-flat"
    result = _run_prepare(mini_repo, str(drafts_file), out)
    assert result.returncode == 0, result.stderr
    envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
    submitted = run_v2_capability(mini_repo, envelope)
    assert submitted.returncode == 0, submitted.stdout + submitted.stderr
    stored = load_repo(mini_repo).notes[note_id].meta["material_analysis"]
    assert stored["material"] == "demo/deck.pdf"
    assert stored["recorded_source_digest"] == digest
    assert stored["live_source_digest"] == digest


def test_prepare_with_wrong_bytes_still_refuses_as_stale(mini_repo, tmp_path):
    """F8: the stale diagnosis is kept for bytes that genuinely differ."""
    digest = _observed_deck(mini_repo)
    _register_material(mini_repo, "material://demo/")
    for tag, wrong in (("bare", "ab" * 32),
                       ("prefixed", "sha256:" + "ab" * 32)):
        assert wrong.removeprefix("sha256:") != digest
        drafts = {"notes": [_draft(
            f"note-analysis-prep-stale-{tag}", "stale body",
            binding=_resolved_draft_binding("demo/deck.pdf", wrong, wrong))]}
        drafts_file = tmp_path / f"drafts-stale-{tag}.json"
        drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
        refused = _run_prepare(mini_repo, str(drafts_file),
                               tmp_path / f"staging-stale-{tag}")
        assert refused.returncode != 0, tag
        assert "not observable at its claimed live digest (stale)" in refused.stderr, tag


def test_prepare_with_unresolvable_material_names_the_expected_form(
        mini_repo, tmp_path):
    """F8: a path that does not resolve says so; never '(missing)' or 'stale'."""
    digest = "ab" * 32
    _register_material(mini_repo, "material://demo/")
    cases = {
        "relpath": "demo/gone.pdf",
        "uri": "material://source-demo-book/gone.pdf",
        "outside": "/abs.pdf",
    }
    for tag, material in cases.items():
        drafts = {"notes": [_draft(
            f"note-analysis-prep-gone-{tag}", "gone body",
            binding=_resolved_draft_binding(material, digest, digest))]}
        drafts_file = tmp_path / f"drafts-gone-{tag}.json"
        drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
        refused = _run_prepare(mini_repo, str(drafts_file),
                               tmp_path / f"staging-gone-{tag}")
        assert refused.returncode != 0, tag
        assert "materials-relative" in refused.stderr, tag
        assert "(missing)" not in refused.stderr, tag
        assert "(stale)" not in refused.stderr, tag


def test_prepare_refuses_uri_authority_mismatch(mini_repo, tmp_path):
    """F8: a material:// authority must equal the binding's source_id."""
    digest = _observed_deck(mini_repo)
    _register_material(mini_repo, "material://demo/")
    other = {"notes": [_draft(
        "note-analysis-prep-authority", "authority body",
        binding=_resolved_draft_binding(
            "material://source-other/deck.pdf", digest, digest))]}
    other_file = tmp_path / "drafts-authority.json"
    other_file.write_text(json.dumps(other), encoding="utf-8")
    refused = _run_prepare(mini_repo, str(other_file),
                           tmp_path / "staging-authority")
    assert refused.returncode != 0
    assert "must equal binding.source_id" in refused.stderr
    orphan = _draft("note-analysis-prep-orphan-uri", "orphan body", binding={
        "resolution": "unresolved",
        "material": "material://source-demo-book/deck.pdf",
        "recorded_source_digest": digest,
        "inspected_range": {"start": 1, "end": 3}})
    orphan_file = tmp_path / "drafts-orphan.json"
    orphan_file.write_text(json.dumps({"notes": [orphan]}), encoding="utf-8")
    orphaned = _run_prepare(mini_repo, str(orphan_file),
                            tmp_path / "staging-orphan")
    assert orphaned.returncode != 0
    assert "no source_id" in orphaned.stderr


def test_prepare_refuses_malformed_digests(mini_repo, tmp_path):
    """F8: a malformed digest says so, on every resolution."""
    for tag, recorded, live in (("prefixed-garbage", "sha256:xyz", "sha256:xyz"),
                               ("bare-garbage", "xyz", "xyz"),
                               ("truncated", "ab" * 31, "ab" * 31)):
        drafts = {"notes": [_draft(
            f"note-analysis-prep-malformed-{tag}", "malformed body",
            binding={
                "resolution": "unresolved",
                "material": "demo/deck.pdf",
                "recorded_source_digest": recorded,
                "live_source_digest": live,
                "inspected_range": {"start": 1, "end": 3}})]}
        drafts_file = tmp_path / f"drafts-malformed-{tag}.json"
        drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
        refused = _run_prepare(mini_repo, str(drafts_file),
                               tmp_path / f"staging-malformed-{tag}")
        assert refused.returncode != 0, tag
        assert "malformed" in refused.stderr, tag
    prefixed = _draft("note-analysis-prep-prefixed-ok", "prefixed body", binding={
        "resolution": "unresolved",
        "material": "demo/deck.pdf",
        "recorded_source_digest": f"sha256:{'ab' * 32}",
        "inspected_range": {"start": 1, "end": 3}})
    prefixed_file = tmp_path / "drafts-prefixed-ok.json"
    prefixed_file.write_text(json.dumps({"notes": [prefixed]}), encoding="utf-8")
    accepted = _run_prepare(mini_repo, str(prefixed_file),
                            tmp_path / "staging-prefixed-ok")
    assert accepted.returncode == 0, accepted.stderr
    envelope = json.loads(
        (tmp_path / "staging-prefixed-ok" / "envelope.json").read_text(
            encoding="utf-8"))
    staged = envelope["payload"]["bundle"]["notes"][0]["analysis"]["binding"]
    assert staged["recorded_source_digest"] == "ab" * 32


# --------------------------------------------------------------------------
# F8 URI relocation: canonical recognition after the legacy guards (S11, (ao)).
#
# The material-uri kind identifies canonical spelling; it is not a safety
# validator. The legacy scheme, authority, path-safety, source-binding and
# missing-file guards run first with identical messages, and only then does
# the parsed canonical URI feed resolution. These tests pin the real
# helper's resolved and lexical paths, the legacy diagnostics, and the
# parser-return plumbing (via a canary: parse is the identity today).
# --------------------------------------------------------------------------

def _normalize_repo(tmp_path, sources, *, flat=False):
    """A minimal repo surface for ``_normalize_binding_material_uri``."""
    from types import SimpleNamespace

    los = tmp_path / "LearningOS"
    materials = los / "materials"
    materials.mkdir(parents=True, exist_ok=True)
    root = materials / ".flat" if flat else materials
    if flat:
        root.mkdir(exist_ok=True)
    return (SimpleNamespace(learningos_root=los, materials_root=root,
                            sources=dict(sources)), materials)


def test_uri_relocation_resolves_canonical_through_the_flat_tree(tmp_path):
    """F8: a canonical URI resolves through .flat to the physical path."""
    from learning_os.app.handlers.note_analysis import _normalize_binding_material_uri
    from learning_os.domain import ids

    uri = "material://source-x/deck.pdf"
    assert ids.is_valid("material-uri", uri)
    repo, materials = _normalize_repo(
        tmp_path, {"source-x": {"material": "material://source-x/"}},
        flat=True)
    (materials / "demo").mkdir()
    (materials / "demo" / "deck.pdf").write_bytes(b"deck")
    (materials / ".flat" / "source-x").symlink_to(Path("..") / "demo")
    binding = {"material": uri, "source_id": "source-x",
               "resolution": "resolved"}
    assert _normalize_binding_material_uri(repo, binding) == {
        **binding, "material": "demo/deck.pdf"}


def test_uri_relocation_falls_back_to_the_registered_folder(tmp_path):
    """F8: an unresolvable canonical URI normalizes lexically under the
    source's registered material folder (a registered file counts by its
    parent folder)."""
    from learning_os.app.handlers.note_analysis import _normalize_binding_material_uri

    repo, _ = _normalize_repo(
        tmp_path, {"source-x": {"material": "material://demo/"}})
    out = _normalize_binding_material_uri(
        repo, {"material": "material://source-x/deck.pdf",
               "source_id": "source-x"})
    assert out["material"] == "demo/deck.pdf"
    filed, _ = _normalize_repo(
        tmp_path, {"source-x": {"material": "material://demo/deck.pdf"}})
    out = _normalize_binding_material_uri(
        filed, {"material": "material://source-x/notes/ch1.md",
                "source_id": "source-x"})
    assert out["material"] == "demo/notes/ch1.md"


def test_uri_relocation_keeps_legacy_non_source_authorities(tmp_path):
    """F8: authorities outside the canonical kind skip canonical parsing
    and keep the legacy resolution path."""
    from learning_os.app.handlers.note_analysis import _normalize_binding_material_uri
    from learning_os.domain import ids

    assert not ids.is_valid("material-uri", "material://demo/deck.pdf")
    assert not ids.is_valid("material-uri", "material://Folder/book.pdf")
    repo, _ = _normalize_repo(
        tmp_path, {"demo": {"material": "material://demo/"}})
    out = _normalize_binding_material_uri(
        repo, {"material": "material://demo/deck.pdf", "source_id": "demo"})
    assert out["material"] == "demo/deck.pdf"
    foldered, _ = _normalize_repo(
        tmp_path, {"Folder": {"material": "material://Folder/book.pdf"}})
    out = _normalize_binding_material_uri(
        foldered, {"material": "material://Folder/book.pdf",
                   "source_id": "Folder"})
    assert out["material"] == "Folder/book.pdf"


def test_uri_relocation_unsafe_uris_refuse_before_recognition(tmp_path):
    """F8: '..' and backslash URIs keep the legacy safety diagnostic. The
    kind pattern itself is not a validator: it recognizes the '..' form,
    but the legacy guards run first."""
    from learning_os.app.handlers.note_analysis import _normalize_binding_material_uri
    from learning_os.domain import ids
    from learning_os.domain.failures import WriteRefused

    dotdot = "material://source-x/../escape.pdf"
    assert ids.is_valid("material-uri", dotdot)
    repo, _ = _normalize_repo(
        tmp_path, {"source-x": {"material": "material://demo/"}})
    with pytest.raises(WriteRefused) as excinfo:
        _normalize_binding_material_uri(
            repo, {"material": dotdot, "source_id": "source-x"})
    assert str(excinfo.value) == (
        f"binding.material is not a safe material:// URI: {dotdot!r} "
        "(expected material://SOURCE_ID/REL)")
    slashed = "material://source-x\\deck.pdf"
    with pytest.raises(WriteRefused) as excinfo:
        _normalize_binding_material_uri(
            repo, {"material": slashed, "source_id": "source-x"})
    assert str(excinfo.value) == (
        f"binding.material is not a safe material:// URI: {slashed!r} "
        "(expected material://SOURCE_ID/REL)")


def test_uri_relocation_missing_file_and_source_diagnostics(tmp_path):
    """F8: the no-file, no-source and authority-mismatch refusals keep
    their exact legacy messages."""
    from learning_os.app.handlers.note_analysis import _normalize_binding_material_uri
    from learning_os.domain.failures import WriteRefused

    repo, _ = _normalize_repo(
        tmp_path, {"source-x": {"material": "material://demo/"}})
    for material in ("material://source-x", "material://source-x/"):
        with pytest.raises(WriteRefused) as excinfo:
            _normalize_binding_material_uri(
                repo, {"material": material, "source_id": "source-x"})
        assert str(excinfo.value) == (
            f"binding.material names no file: {material!r} "
            "(expected material://SOURCE_ID/REL)")
    uri = "material://source-x/deck.pdf"
    with pytest.raises(WriteRefused) as excinfo:
        _normalize_binding_material_uri(repo, {"material": uri})
    assert str(excinfo.value) == (
        "binding.material is a material:// URI but the binding names no "
        "source_id; use the materials-relative path instead, or resolve "
        "against 'source-x'")
    with pytest.raises(WriteRefused) as excinfo:
        _normalize_binding_material_uri(
            repo, {"material": uri, "source_id": "source-other"})
    assert str(excinfo.value) == (
        "binding.material authority 'source-x' must equal "
        "binding.source_id 'source-other'")


def test_uri_relocation_source_without_registered_material(tmp_path):
    """F8: an unregistered source, or one registering no local material,
    keeps the exact legacy diagnostic echoing the input URI."""
    from learning_os.app.handlers.note_analysis import _normalize_binding_material_uri
    from learning_os.domain.failures import WriteRefused

    uri = "material://source-x/deck.pdf"
    expected = (
        "source 'source-x' registers no local material; cannot resolve "
        f"binding.material {uri!r}")
    for sources in ({}, {"source-x": {"title": "No material here"}}):
        repo, _ = _normalize_repo(tmp_path, sources)
        with pytest.raises(WriteRefused) as excinfo:
            _normalize_binding_material_uri(
                repo, {"material": uri, "source_id": "source-x"})
        assert str(excinfo.value) == expected


def test_uri_relocation_passes_non_uri_bindings_through(tmp_path):
    """F8: bindings that are not material:// URIs return unchanged."""
    from learning_os.app.handlers.note_analysis import _normalize_binding_material_uri

    repo, _ = _normalize_repo(tmp_path, {})
    for material in ("demo/deck.pdf", None, 123):
        binding = {"material": material}
        assert _normalize_binding_material_uri(repo, binding) is binding


def test_uri_relocation_parser_return_feeds_resolution(
        tmp_path, monkeypatch):
    """F8: the parsed URI — not the input spelling — feeds both the
    resolver input and the lexical fallback. ``is_valid`` delegates to
    ``parse``, so recognition is isolated while parse is mocked."""
    from learning_os.app.handlers import note_analysis as notes_handlers
    from learning_os.app.handlers.note_analysis import _normalize_binding_material_uri
    from learning_os.domain import ids

    canary = "material://source-x/canary/deep.pdf"
    seen = {}

    def fake_resolve(ref, *, resolution_root, boundary_root):
        seen["ref"] = ref
        raise FileNotFoundError(ref)

    monkeypatch.setattr(
        notes_handlers, "resolve_material_target", fake_resolve)
    monkeypatch.setattr(ids, "is_valid", lambda kind, value: True)
    monkeypatch.setattr(ids, "parse", lambda kind, value: canary)
    repo, _ = _normalize_repo(
        tmp_path, {"source-x": {"material": "material://demo/"}})
    out = _normalize_binding_material_uri(
        repo, {"material": "material://source-x/deck.pdf",
               "source_id": "source-x"})
    assert seen["ref"] == canary
    assert out["material"] == "demo/canary/deep.pdf"


def test_material_binding_under_source_authority_root_accepted(mini_repo: Path):
    """Defect C (material scope): note_analysis accepts a binding whose material
    lies under the source's material-URI authority root, not only under the
    registered file or folder. A material under another source's authority root
    is still refused.
    """
    body = BODY.encode("utf-8")
    _register_material(mini_repo, "material://source-demo-book/lecture-slides")

    materials = mini_repo.parent / "materials"
    older = materials / "source-demo-book" / "older-lecture-slides" / "deck.pdf"
    older.parent.mkdir(parents=True, exist_ok=True)
    older_bytes = b"older slides content for defect C"
    older.write_bytes(older_bytes)
    older_digest = hashlib.sha256(older_bytes).hexdigest()

    other = materials / "other-source" / "older-lecture-slides" / "deck.pdf"
    other.parent.mkdir(parents=True, exist_ok=True)
    other_bytes = b"other source slides content"
    other.write_bytes(other_bytes)
    other_digest = hashlib.sha256(other_bytes).hexdigest()

    # Binding under the source's authority root (older-lecture-slides next to lecture-slides):
    binding_ok = _binding(
        resolution="resolved",
        source_id="source-demo-book",
        material="source-demo-book/older-lecture-slides/deck.pdf",
        recorded_source_digest=older_digest,
        live_source_digest=older_digest,
    )
    res_ok = _save(mini_repo, body, binding_ok, "c1-authority-scope-ok")
    assert res_ok.returncode == 0, res_ok.stderr or res_ok.stdout
    assert json.loads(res_ok.stdout)["ok"] is True

    # Binding under a different source's authority root:
    binding_other = _binding(
        resolution="resolved",
        source_id="source-demo-book",
        material="other-source/older-lecture-slides/deck.pdf",
        recorded_source_digest=other_digest,
        live_source_digest=other_digest,
    )
    res_bad = _save(mini_repo, body, binding_other, "c1-authority-scope-bad")
    assert res_bad.returncode != 0
    assert "is not the source's registered file or under its registered directory" in (
        res_bad.stdout + res_bad.stderr
    )


# --------------------------------------------------------------------------
# R1: the staging dir is validated before a single staged byte is written,
# and the envelope is published atomically without following symlinks.
# --------------------------------------------------------------------------

def _first_staging(mini_repo, tmp_path, tag, notes):
    drafts = {"notes": notes}
    drafts_file = tmp_path / f"drafts-{tag}.json"
    drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
    out = tmp_path / f"staging-{tag}"
    result = _run_prepare(mini_repo, str(drafts_file), out)
    assert result.returncode == 0, result.stderr
    return drafts_file, out


def _staging_snapshot(out):
    """Every staging entry by kind, without following symlinks (R1)."""
    snap = {}
    for path in sorted(out.rglob("*")):
        rel = path.relative_to(out).as_posix()
        if path.is_symlink():
            snap[rel] = ("link", str(path.readlink()))
        elif path.is_file():
            snap[rel] = ("file", path.read_bytes())
        elif path.is_dir():
            snap[rel] = ("dir", None)
        else:
            snap[rel] = ("other", None)
    return snap


def test_prepare_refuses_symlinked_envelope_and_changes_nothing(mini_repo, tmp_path):
    """R1: a symlinked envelope refuses; protected target and staging kept."""
    _, out = _first_staging(
        mini_repo, tmp_path, "envlink",
        [_draft("note-analysis-prep-envlink", "kept body")])
    vault = tmp_path / "vault.txt"
    vault.write_bytes(b"do not touch")
    (out / "envelope.json").unlink()
    (out / "envelope.json").symlink_to(vault)
    before = _staging_snapshot(out)
    second_file = tmp_path / "drafts-envlink-2.json"
    second_file.write_text(json.dumps(
        {"notes": [_draft("note-analysis-prep-envlink", "kept body")]}),
        encoding="utf-8")
    refused = _run_prepare(mini_repo, str(second_file), out)
    assert refused.returncode != 0
    assert "symlink" in refused.stderr
    assert vault.read_bytes() == b"do not touch"
    assert (out / "envelope.json").is_symlink()
    assert _staging_snapshot(out) == before


def test_prepare_refuses_dangling_envelope_symlink(mini_repo, tmp_path):
    """R1: a dangling envelope symlink refuses; no destination is created."""
    _, out = _first_staging(
        mini_repo, tmp_path, "envdangle",
        [_draft("note-analysis-prep-envdangle", "kept body")])
    missing = out / "never-created.json"
    assert not missing.exists()
    (out / "envelope.json").unlink()
    (out / "envelope.json").symlink_to(missing)
    second_file = tmp_path / "drafts-envdangle-2.json"
    second_file.write_text(json.dumps(
        {"notes": [_draft("note-analysis-prep-envdangle", "kept body")]}),
        encoding="utf-8")
    before_dangle = _staging_snapshot(out)
    refused = _run_prepare(mini_repo, str(second_file), out)
    assert refused.returncode != 0
    assert "symlink" in refused.stderr
    assert not missing.exists()
    assert (out / "envelope.json").is_symlink()
    assert _staging_snapshot(out) == before_dangle


def test_prepare_refuses_envelope_directory_before_deleting_bodies(mini_repo, tmp_path):
    """R1: an envelope directory refuses; previously staged bodies kept."""
    _, out = _first_staging(
        mini_repo, tmp_path, "envdir",
        [_draft("note-analysis-prep-envdir", "kept body")])
    (out / "envelope.json").unlink()
    (out / "envelope.json").mkdir()
    before = _staging_snapshot(out)
    second_file = tmp_path / "drafts-envdir-2.json"
    second_file.write_text(json.dumps(
        {"notes": [_draft("note-analysis-prep-envdir", "kept body")]}),
        encoding="utf-8")
    refused = _run_prepare(mini_repo, str(second_file), out)
    assert refused.returncode != 0
    assert "regular file" in refused.stderr
    assert _staging_snapshot(out) == before


def test_prepare_failed_reprep_keeps_previous_staging(mini_repo, tmp_path):
    """R1: an invalid draft refuses without deleting previously staged bodies."""
    _, out = _first_staging(
        mini_repo, tmp_path, "restage",
        [_draft("note-analysis-prep-restage", "kept body")])
    before = _tree_bytes(out)
    ghost = _draft("note-analysis-prep-ghost", "ghost body", binding={
        "resolution": "resolved", "source_id": "source-nope",
        "material": "demo/deck.pdf", "recorded_source_digest": "ab" * 32,
        "live_source_digest": "ab" * 32,
        "inspected_range": {"start": 1, "end": 3}})
    ghost_file = tmp_path / "drafts-restage-ghost.json"
    ghost_file.write_text(json.dumps({"notes": [ghost]}), encoding="utf-8")
    refused = _run_prepare(mini_repo, str(ghost_file), out)
    assert refused.returncode != 0
    assert "not registered" in refused.stderr
    assert _tree_bytes(out) == before
    assert json.loads((out / "envelope.json").read_text(
        encoding="utf-8"))["capability"] == "note.analysis.save_batch"


def test_prepare_reprep_with_fewer_notes_refreshes_envelope(mini_repo, tmp_path):
    """R1: a valid smaller re-preparation removes obsolete bodies and envelope."""
    _, out = _first_staging(
        mini_repo, tmp_path, "reshrink",
        [_draft("note-analysis-prep-shrink-a", "one"),
         _draft("note-analysis-prep-shrink-b", "two")])
    assert len(_staged_bodies(out)) == 2
    second_file = tmp_path / "drafts-reshrink-2.json"
    second_file.write_text(json.dumps(
        {"notes": [_draft("note-analysis-prep-shrink-a", "one")]}),
        encoding="utf-8")
    result = _run_prepare(mini_repo, str(second_file), out)
    assert result.returncode == 0, result.stderr
    assert [path.name for path in _staged_bodies(out)] == [
        "note-analysis-prep-shrink-a.bin"]
    envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
    assert [row["note_id"] for row in
            json.loads(result.stdout)["notes"]] == ["note-analysis-prep-shrink-a"]
    assert len(envelope["payload"]["bundle"]["notes"]) == 1


# --------------------------------------------------------------------------
# Concept tagging (LG-04): canonical ids, honest replay, no silent retagging.
# --------------------------------------------------------------------------

def _refusal(result) -> str:
    """What a refused gesture said, wherever the gateway put it."""
    return result.stdout + result.stderr


def _tagged_save(mini_repo, key, concepts, *, body: bytes | None = None,
                 note_id=NOTE_ID, path=NOTE_PATH, title="Demo analysis"):
    body = BODY.encode("utf-8") if body is None else body
    body_file = mini_repo / f"tag-body-{key}.bin"
    body_file.write_bytes(body)
    analysis = {"id": note_id, "title": title, "path": path,
                "binding": _binding_for(body)}
    if concepts is not None:
        analysis["concepts"] = concepts
    return approved_v2_cli(
        mini_repo, "note-analysis-save-batch",
        "--bundle", json.dumps({"notes": [{
            "analysis": analysis,
            "body_file": str(body_file),
            "body_file_sha256": file_sha256(body_file),
        }]}),
        artifact_ids=[note_id], idempotency_key=key,
    )


def test_concepts_are_canonical_aliases_sorted_and_deduplicated(mini_repo):
    body = b"analysis of variance\n"
    result = _tagged_save(
        mini_repo, "tag-canonical",
        ["Varianz", "concept-expected-value", "Erwartungswert"], body=body)
    assert result.returncode == 0, result.stderr
    meta = load_repo(mini_repo).notes[NOTE_ID].meta
    # Two spellings of one concept collapse; the alias resolves to its id; the
    # stored list is ordered so two equivalent requests hash the same.
    assert meta["concepts"] == ["concept-expected-value", "concept-variance"]
    assert meta["material_analysis"]["frozen_input_sha256"] == hashlib.sha256(body).hexdigest()
    assert _note_bytes(mini_repo).endswith(body)


def test_untagged_analysis_stays_untagged(mini_repo):
    result = _tagged_save(mini_repo, "tag-none", None)
    assert result.returncode == 0, result.stderr
    assert "concepts" not in load_repo(mini_repo).notes[NOTE_ID].meta


def test_unknown_concept_refuses_and_writes_nothing(mini_repo):
    before = canonical_fingerprint(mini_repo)
    result = _tagged_save(mini_repo, "tag-unknown", ["concept-does-not-exist"])
    assert result.returncode == 2
    assert "unknown concept" in _refusal(result)
    assert canonical_fingerprint(mini_repo) == before
    assert not (mini_repo / NOTE_PATH).exists()


def test_repeated_spelling_refuses(mini_repo):
    result = _tagged_save(
        mini_repo, "tag-repeat", ["concept-variance", "Concept-Variance"])
    assert result.returncode == 2
    assert "repeat one spelling" in _refusal(result)
    assert not (mini_repo / NOTE_PATH).exists()


def test_ambiguous_alias_refuses_rather_than_guessing(mini_repo):
    registry = mini_repo / "knowledge" / "concepts.yaml"
    data = yaml.safe_load(registry.read_text(encoding="utf-8"))
    data["concepts"].append(
        {"id": "concept-variance-empirical", "label": "Empirical variance",
         "aliases": ["Varianz"]})
    registry.write_text(yaml.safe_dump(data), encoding="utf-8")
    result = _tagged_save(mini_repo, "tag-ambiguous", ["varianz"])
    assert result.returncode == 2
    assert "ambiguous" in _refusal(result)
    assert "concept-variance" in _refusal(result)


def test_replay_compares_only_the_concepts_the_request_supplied(mini_repo):
    body = b"replay body\n"
    first = _tagged_save(mini_repo, "tag-replay-1", ["concept-variance"], body=body)
    assert first.returncode == 0, first.stderr
    writes = len(_transactions(mini_repo))

    same = _tagged_save(mini_repo, "tag-replay-2",
                        ["concept-variance", "varianz"], body=body)
    assert same.returncode == 0, same.stderr
    assert json.loads(same.stdout)["replayed"] is True
    assert len(_transactions(mini_repo)) == writes

    silent = _tagged_save(mini_repo, "tag-replay-3", None, body=body)
    assert silent.returncode == 0, silent.stderr
    assert json.loads(silent.stdout)["replayed"] is True
    assert len(_transactions(mini_repo)) == writes

    changed = _tagged_save(mini_repo, "tag-replay-4",
                           ["concept-expected-value"], body=body)
    assert changed.returncode == 2
    assert "concept tags differ" in _refusal(changed)
    assert len(_transactions(mini_repo)) == writes
    assert load_repo(mini_repo).notes[NOTE_ID].meta["concepts"] == ["concept-variance"]


def test_batch_concepts_are_canonical_and_one_unknown_refuses_the_batch(mini_repo):
    tagged = _batch_entry("tagged", "tagged body",
                          concepts=["varianz", "concept-expected-value"])
    saved = _save_batch(mini_repo, [tagged], "batch-tag-ok")
    assert saved.returncode == 0, saved.stderr
    meta = load_repo(mini_repo).notes[tagged["note_id"]].meta
    assert meta["concepts"] == ["concept-expected-value", "concept-variance"]

    before = canonical_fingerprint(mini_repo)
    good = _batch_entry("good", "good body")
    bad = _batch_entry("bad", "bad body", concepts=["concept-nope"])
    refused = _save_batch(mini_repo, [good, bad], "batch-tag-refused")
    assert refused.returncode == 2
    assert "unknown concept" in _refusal(refused)
    assert canonical_fingerprint(mini_repo) == before
    assert not (mini_repo / good["path"]).exists()


def test_prepare_carries_canonical_concepts_into_the_envelope(mini_repo, tmp_path):
    drafts = {"notes": [_draft("note-analysis-prep-tag", "tagged prep body",
                               concepts=["Varianz"])]}
    drafts_file = tmp_path / "drafts.json"
    drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
    out = tmp_path / "staging"
    result = _run_prepare(mini_repo, str(drafts_file), out)
    assert result.returncode == 0, result.stderr
    envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
    analysis = envelope["payload"]["bundle"]["notes"][0]["analysis"]
    assert analysis["concepts"] == ["concept-variance"]
    submitted = run_v2_capability(mini_repo, envelope)
    assert submitted.returncode == 0, submitted.stdout + submitted.stderr
    assert load_repo(mini_repo).notes["note-analysis-prep-tag"].meta["concepts"] == [
        "concept-variance"]


def test_prepare_refuses_an_unknown_concept_before_staging(mini_repo, tmp_path):
    drafts = {"notes": [_draft("note-analysis-prep-bad", "body",
                               concepts=["concept-nope"])]}
    drafts_file = tmp_path / "drafts.json"
    drafts_file.write_text(json.dumps(drafts), encoding="utf-8")
    out = tmp_path / "staging"
    result = _run_prepare(mini_repo, str(drafts_file), out)
    assert result.returncode == 2
    assert "unknown concept" in _refusal(result)
    assert _staged_bodies(out) == []


def _revised_reference_note(mini_repo, concepts):
    """The stored note bytes with a ``concepts`` line added, body untouched."""
    raw = _note_bytes(mini_repo)
    assert raw.startswith(b"---\n")
    end = raw.index(b"\n---\n", 4)
    meta = yaml.safe_load(raw[4:end].decode("utf-8"))
    meta["concepts"] = concepts
    front = ("---\n" + yaml.safe_dump(meta, sort_keys=False,
                                      allow_unicode=True, width=100).rstrip()
             + "\n---\n\n")
    return front.encode("utf-8") + raw[end + 5:]


def test_revise_tags_a_reference_note_without_touching_its_frozen_bytes(
        mini_repo, tmp_path):
    from learning_os.derive.projection.concepts import build_backlinks_semantic

    body = b"revised-tag-body\n"
    saved = _tagged_save(mini_repo, "tag-revise-save", None, body=body)
    assert saved.returncode == 0, saved.stderr
    stored = load_repo(mini_repo).notes[NOTE_ID]
    before_binding = dict(stored.meta["material_analysis"])
    before_tail = _note_bytes(mini_repo)[-len(body):]

    revised = tmp_path / "revised.md"
    revised.write_bytes(_revised_reference_note(mini_repo, ["concept-variance"]))
    applied = approved_v2_cli(
        mini_repo, "note-revise", NOTE_ID, "--file", str(revised), "--approve",
        "--file-sha256", file_sha256(revised),
        artifact_ids=[NOTE_ID], idempotency_key="tag-revise")
    assert applied.returncode == 0, applied.stderr

    repo = load_repo(mini_repo)
    note = repo.notes[NOTE_ID]
    assert note.meta["concepts"] == ["concept-variance"]
    assert note.meta["material_analysis"] == before_binding
    assert _note_bytes(mini_repo)[-len(body):] == before_tail
    assert build_backlinks_semantic(repo)["concept_to_notes"][
        "concept-variance"] == [NOTE_ID]


def test_closed_note_analysis_save_refuses_naming_successor(mini_repo, tmp_path):
    """STEP-6 6.1: note.analysis.save is closed across CLI, gateway, and sealer."""
    cli = subprocess.run(
        [sys.executable, str(LOS), "--root", str(mini_repo), "note-analysis-save"],
        capture_output=True, text=True,
    )
    assert cli.returncode == 2
    assert "note-analysis-save-batch" in cli.stderr

    gw = subprocess.run(
        [sys.executable, str(LOS), "--root", str(mini_repo),
         "capability", "note.analysis.save", "--payload-file", str(tmp_path / "missing.json")],
        capture_output=True, text=True,
    )
    assert gw.returncode == 2
    assert "note.analysis.save_batch" in gw.stderr

    sealer = Path(__file__).resolve().parents[1] / "tools" / "seal_envelope.py"
    sealed = subprocess.run(
        [sys.executable, str(sealer), "--root", str(mini_repo),
         "--capability", "note.analysis.save", "--payload", "{}",
         "--key", "closed-test", "--request-id", "req-closed",
         "--guards", "auto", "--out", str(tmp_path / "out.json")],
        capture_output=True, text=True,
    )
    assert sealed.returncode == 2
    assert "note.analysis.save_batch" in sealed.stderr


def test_historical_note_analysis_save_receipts_stay_readable(repo_root):
    """Historical note.analysis.save receipts stay valid and readable after closing the op."""
    from learning_os.store.receipt_chain import load_receipts, receipt_shape_ok

    receipts, parse_errors = load_receipts(repo_root)
    assert parse_errors == []
    seen = [data for data in receipts if data.get("capability") == "note.analysis.save"]
    assert len(seen) >= 27
    assert all(receipt_shape_ok(data) and data.get("status") == "committed" for data in seen)
